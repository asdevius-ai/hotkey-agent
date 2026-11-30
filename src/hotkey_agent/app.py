"""Application orchestration (owner: orchestrator).

Wires hotkeys -> island -> (macro | fast path | Claude via SessionManager + MCP proxy) -> history/usage/tray,
plus pause (low-level hooks + PauseController + AgentControl gate) and the kill-switch.

Threading rules: Qt objects are touched only on the GUI thread. Everything that may block (fast-path
matching, local actions, context gathering, macro replay, onboarding checks, autostart/admin changes,
update checks) runs on worker threads and comes back through `Bridge.call`.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sys
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QMessageBox

from hotkey_agent import actions, cdp, config, context, fast_path, macros, paths
from hotkey_agent.claude_session import Busy, SessionManager, route_model
from hotkey_agent.config import Config
from hotkey_agent.control import AgentControl
from hotkey_agent.events import (
    RateLimitInfo,
    SessionStatus,
    TaskConfirm,
    TaskFinished,
    TaskQuestion,
    TaskStarted,
    TaskStep,
)
from hotkey_agent.history import HistoryDB, HistoryRecord
from hotkey_agent.i18n import t
from hotkey_agent.ipc import IpcServer
from hotkey_agent.logging_setup import log_command, log_tool_call, purge_old_logs, setup_logging
from hotkey_agent.pause import PauseController, PauseState
from hotkey_agent.usage_meter import UsageMeter

log = logging.getLogger(__name__)

SHOW_INPUT = "show_input"
KILL_SWITCH = "kill_switch"


class Bridge(QObject):
    """Marshal callables and task events from any thread onto the GUI thread."""

    call = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.call.connect(lambda fn: fn(), Qt.ConnectionType.QueuedConnection)

    def run(self, fn: Callable[[], None]) -> None:
        self.call.emit(fn)


def run_in_thread(name: str, fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, name=name, daemon=True).start()


@dataclass
class _Running:
    task_id: str
    text: str                      # the raw command the user typed (never the composed prompt)
    model: str
    record_id: int | None
    started: float
    step: str = ""
    question_id: str | None = None
    confirm_id: str | None = None
    killed: bool = False           # kill-switch: keep the island hidden after the task ends


@dataclass
class _LastSuccess:
    text: str
    tool_calls: list[dict] = field(default_factory=list)


def _instance_name() -> str:
    user = os.environ.get("USERNAME", "user") + "|" + os.environ.get("USERDOMAIN", "")
    return "hotkey-agent-" + hashlib.sha256(user.encode("utf-8")).hexdigest()[:16]


class App(QObject):
    def __init__(self, qapp: QApplication, argv: list[str]) -> None:
        super().__init__()
        self.qapp = qapp
        self.argv = argv
        self.bridge = Bridge()
        self.cfg: Config = config.load_config()
        setup_logging(self.cfg.logging)
        purge_old_logs(self.cfg.logging.retention_days)

        self.history: HistoryDB | None = None
        if self.cfg.history.enabled:
            self.history = HistoryDB(paths.history_db_path())
            self.history.purge_older_than(self.cfg.history.retention_days)
        self.usage = UsageMeter(paths.usage_path(), self.cfg.usage)
        self.macro_store = macros.MacroStore()
        fast_path.ensure_user_rules_file()
        self.fast = fast_path.FastPath(paths.fast_path_rules_path())

        self.running: _Running | None = None
        self.last_success: _LastSuccess | None = None
        self.prev_hwnd: int | None = None
        self.stop_replay = threading.Event()
        self.agent_paused = False           # tray "Пауза"
        self.submit_gen = 0                 # bumped by kill-switch: stale submit workers are discarded
        self.submitting = False             # between Enter and the task start / local result
        self.replaying = False              # a replay macro is running on a worker thread
        self.replay_killed = False          # kill-switch fired during the replay: keep the island hidden
        self._replay_view: tuple[str, float] = ("", 0.0)   # island text + start of the running replay
        self.pending_session_restart = False  # settings changed while a task ran: restart after it ends
        self.session_restarting = False     # old session shutting down / new one starting (worker thread)
        self._quitting = False
        self.keys_for_island = False        # island expects typing: keyboard is not "intervention"
        self._windows: dict[str, object] = {}

        self.pause = PauseController(self.cfg.pause.auto_resume_seconds,
                                     on_change=lambda s: self.bridge.run(lambda: self._on_pause_state(s)))
        self.control = AgentControl(
            self.cfg, self.pause,
            on_question=lambda q: self.bridge.run(lambda: self._on_question(q)),
            on_confirm=lambda c: self.bridge.run(lambda: self._on_confirm(c)),
            on_tool_done=self._on_tool_done,
        )
        self.ipc = IpcServer(self.control.handle)
        self.ipc.start()
        self.session = self._new_session()

        self._build_ui()
        self._pause_timer = QTimer(self)
        self._pause_timer.setInterval(250)
        self._pause_timer.timeout.connect(self._pause_tick)
        self._setup_hotkeys()
        self._setup_hooks()
        self.session.start()
        self._refresh_tray()
        if not self.cfg.general.first_run_done:
            QTimer.singleShot(500, self.show_onboarding)
        if self.cfg.general.check_updates:
            QTimer.singleShot(30_000, lambda: self.check_updates(manual=False))

    # ------------------------------------------------------------------ setup
    def _new_session(self) -> SessionManager:
        return SessionManager(self.cfg, lambda ev: self.bridge.run(lambda: self._on_event(ev)),
                              self.ipc.address, self.ipc.authkey_hex)

    def _build_ui(self) -> None:
        from hotkey_agent.ui.edge_frame import EdgeFrame
        from hotkey_agent.ui.island import Island
        from hotkey_agent.ui.tray_icon import TrayController

        self.island = Island(self.cfg.island)
        self.island.submitted.connect(self.on_submit)
        self.island.answered.connect(self._on_answered)
        self.island.confirm_answered.connect(self._on_confirm_answered)
        self.island.resume_clicked.connect(self._on_island_resume)
        self.island.cancel_clicked.connect(lambda: self.stop_task("cancelled"))
        self.island.open_history.connect(self.show_history)
        self.island.save_macro.connect(lambda: self.offer_save_macro(""))

        self.edge = EdgeFrame()
        self.tray = TrayController()
        self.tray.show_input_requested.connect(self.show_input)
        self.tray.settings_requested.connect(self.show_settings)
        self.tray.history_requested.connect(lambda: self.show_history(None))
        self.tray.pause_toggled.connect(self._on_tray_pause)
        self.tray.logs_requested.connect(lambda: self._open_path(paths.logs_dir()))
        self.tray.quit_requested.connect(self.quit)
        self.tray.show()

    def _setup_hotkeys(self) -> None:
        from hotkey_agent.win32.hotkeys import HotkeyManager

        def on_trigger(name: str) -> None:  # hotkey thread
            if name == KILL_SWITCH:
                # Deny every further tool call and stop replays right now, without waiting for the GUI thread.
                self.submit_gen += 1
                self.stop_replay.set()
                self.replay_killed = True
                self.control.kill()
            self.bridge.run(lambda: self._on_hotkey(name))

        self.hotkeys = HotkeyManager(on_trigger)
        self._apply_hotkeys()

    def _apply_hotkeys(self) -> None:
        results = self.hotkeys.reregister_all({SHOW_INPUT: self.cfg.hotkeys.show_input,
                                               KILL_SWITCH: self.cfg.hotkeys.kill_switch})
        for ok, msg in results.values():
            if not ok:
                log.warning("hotkey registration failed")
                self.tray.show_message(t("common.app_name"), msg)

    def _setup_hooks(self) -> None:
        from hotkey_agent.win32.input_hooks import InputHookThread

        def ignore_point(x: int, y: int) -> bool:
            return any(left <= x < right and top <= y < bottom
                       for (left, top, right, bottom) in self.island.interactive_rects_snapshot())

        def on_real_input(_kind: str) -> None:  # dispatcher thread
            run = self.running
            if run is not None and (run.question_id or run.confirm_id):
                return  # the agent is already blocked on the user's answer; don't hide the prompt
            self.pause.on_real_input()

        self.hooks = InputHookThread(on_real_input, ignore_point=ignore_point,
                                     ignore_keyboard=lambda: self.keys_for_island)

    # ---------------------------------------------------------------- hotkeys
    def _on_hotkey(self, name: str) -> None:
        if name == KILL_SWITCH:
            self.kill_switch()
        elif name == SHOW_INPUT:
            self.show_input()

    def show_input(self) -> None:
        if self._busy():
            return  # one task at a time; the island already shows its progress
        if self.agent_paused:
            self.tray.show_message(t("common.app_name"), t("tray.menu.paused_hint"))
            return
        self._capture_foreground()
        recent = [r.prompt for r in self.history.list(limit=50)] if self.history else []
        self.island.show_input(list(reversed(recent)), self.prev_hwnd)

    def _busy(self) -> bool:
        return self.running is not None or self.submitting or self.replaying or self.session_restarting

    def _capture_foreground(self) -> None:
        try:
            from hotkey_agent.win32.monitors import foreground_window
            from hotkey_agent.win32.window_style import is_own_process_window

            hwnd = foreground_window()
            self.prev_hwnd = None if (not hwnd or is_own_process_window(hwnd)) else hwnd
        except Exception:  # noqa: BLE001
            self.prev_hwnd = None

    def kill_switch(self) -> None:
        self.submit_gen += 1
        self.submitting = False
        self.stop_replay.set()
        if self.replaying:
            self.replay_killed = True
        if self.running is not None:
            self.running.killed = True
            self.stop_task("killed")
        self.island.hide_animated()
        self._apply_pending_restart()   # no-op while a task / replay is still ending (applied there)

    # ------------------------------------------------------------- submission
    def on_submit(self, text: str) -> None:
        text = text.strip()
        if not text:
            self.island.hide_animated()
            return
        if self._busy():
            self.island.set_error(t("error.busy"))
            return
        if self.agent_paused:
            self.island.set_error(t("tray.menu.paused_hint"))
            return
        remember = macros.parse_remember_command(text)
        if remember:
            self.offer_save_macro(remember)
            return
        macro = self.macro_store.find_by_invocation(text)
        if macro is not None:
            self._run_macro(macro)
            return
        self._spawn_submit(text, "", use_fast_path=True)

    def _spawn_submit(self, text: str, extra: str, use_fast_path: bool) -> None:
        """Worker: fast-path match (optional), context gathering, then `_start_llm` on the GUI thread."""
        cfg_ctx, hwnd = self.cfg.context, self.prev_hwnd
        self.submitting = True
        gen = self.submit_gen

        def current() -> bool:
            return gen == self.submit_gen

        def finish(fn: Callable[[], None]) -> None:
            def gui() -> None:
                if not current():
                    return  # the kill-switch fired while we were working: drop the result
                self.submitting = False
                fn()
            self.bridge.run(gui)

        def work() -> None:
            match = None
            if use_fast_path:
                try:
                    match = self.fast.match(text)
                except Exception:  # noqa: BLE001
                    log.exception("fast path match failed")
            if match is not None:
                ok, msg = True, match.reply
                for act in match.actions:
                    if not current():
                        return
                    ok, m = actions.execute(act)
                    if not ok:
                        msg = m
                        break
                finish(lambda: self._local_done(text, ok, msg or match.reply))
                return
            time.sleep(0.08)  # the island has just returned focus to the previous window
            try:
                bundle = context.gather(cfg_ctx, hwnd)
                ctx_text = context.format_for_prompt(bundle)
            except Exception:  # noqa: BLE001
                ctx_text = ""
            finish(lambda: self._start_llm(text, ctx_text, extra))

        run_in_thread("submit", work)

    def _local_done(self, text: str, ok: bool, msg: str) -> None:
        self._apply_pending_restart()
        rec_id = self._add_history(text, msg, msg, "success" if ok else "error", "local", 0)
        if ok:
            self.island.set_done(msg, rec_id, False, msg)
        else:
            self.island.set_error(msg)

    def _start_llm(self, text: str, ctx_text: str, extra: str = "") -> None:
        if self.pending_session_restart:
            self._apply_pending_restart()   # never submit to a session whose config is outdated
        if self.running is not None or self.session_restarting or self.pending_session_restart:
            self.island.set_error(t("error.busy"))
            return
        model, body = route_model(text, self.cfg.general.default_model)
        prompt = body + (("\n\n" + extra) if extra else "") + (("\n\n" + ctx_text) if ctx_text else "")
        task_id = uuid.uuid4().hex[:12]
        rec_id = self._add_history(text, "", "", "stopped", model, 0)
        self.running = _Running(task_id, text, model, rec_id, time.monotonic(), t("step.thinking"))
        log_command(task_id, text, model)
        self.control.begin_task(task_id)
        self.pause.auto_resume_s = self.cfg.pause.auto_resume_seconds
        self.pause.begin_task()
        if self.cfg.pause.enabled:
            self.hooks.stop()
            self.hooks.start()   # re-armed per task: Windows may silently drop slow LL hooks
            self.hooks.start_watchdog()   # ... and kept alive while it runs (stopped by hooks.stop())
        if self.cfg.edge_frame.enabled:
            self.edge.show_frame()
        self.tray.set_busy(True)
        self.island.set_running(t("step.thinking"), model, self.running.started)
        try:
            self.session.submit(task_id, prompt, model)
        except Busy:
            self._finish_local_state()
            self.island.set_error(t("error.busy"))

    # ----------------------------------------------------------------- macros
    def _run_macro(self, m: macros.Macro) -> None:
        if m.kind != "replay":
            self._submit_llm_from_macro(m, "")
            return
        self.stop_replay.clear()
        self.replay_killed = False
        self.replaying = True
        self._replay_view = (t("macro.replaying", name=m.name), time.monotonic())
        self.island.set_running(self._replay_view[0], "local", self._replay_view[1])

        def work() -> None:
            res = macros.replay(m, should_stop=self._replay_should_stop)
            self.bridge.run(lambda: self._macro_done(m, res))

        run_in_thread("macro", work)

    def _replay_should_stop(self) -> bool:
        """Replay worker, before every step: holds while the tray pause is on, True after cancel / kill."""
        while self.agent_paused and not self.stop_replay.is_set():
            self.stop_replay.wait(0.1)
        return self.stop_replay.is_set()

    def _macro_done(self, m: macros.Macro, res: macros.ReplayResult) -> None:
        self.replaying = False
        self._apply_pending_restart()     # an LLM fallback below then gets error.busy until it is done
        if self.replay_killed:
            self.replay_killed = False
            self.island.hide_animated()   # kill-switch: no result, no fallback to the LLM
            return
        if res.ok:
            self.macro_store.record_use(m.name)
            self._local_done(m.command, True, res.message)
        elif res.stopped:
            self.island.set_error(res.message, stopped=True)
        elif res.steps_done == 0:
            self._submit_llm_from_macro(m, "")
        else:
            done = "; ".join(macros.describe_actions(m.actions[:res.steps_done]))
            self._submit_llm_from_macro(m, t("macro.steps_already_done", steps=done))

    def _submit_llm_from_macro(self, m: macros.Macro, extra: str) -> None:
        # Same path as a normal submit (context gathering on a worker), minus the fast path.
        self._spawn_submit(m.command, extra, use_fast_path=False)

    def offer_save_macro(self, suggested: str) -> None:
        from hotkey_agent.ui.macro_confirm import MacroSaveDialog

        last = self.last_success
        if last is None:
            self.island.set_error(t("macro.nothing_to_save"))
            return
        kind, acts = macros.classify(last.tool_calls)
        dlg = MacroSaveDialog(last.text, kind, acts, suggested)
        if dlg.exec():
            try:
                self.macro_store.save(macros.Macro(name=dlg.macro_name(), kind=kind, command=last.text,
                                                   actions=acts, created=datetime.now().isoformat()))
                self.island.set_done(t("macro.saved", name=dlg.macro_name()), None, False)
            except (OSError, ValueError) as e:
                QMessageBox.warning(None, t("common.app_name"), str(e))
        else:
            self.island.hide_animated()

    # ------------------------------------------------------------ task events
    def _on_event(self, ev: object) -> None:
        run = self.running
        if isinstance(ev, RateLimitInfo):
            self.usage.on_rate_limit(ev.info)
            self._refresh_tray()
        elif isinstance(ev, SessionStatus):
            if ev.state == "crashed":
                self.tray.show_message(t("common.app_name"), ev.detail or t("error.claude_restart_failed"))
        elif run is None or getattr(ev, "task_id", None) != run.task_id:
            return
        elif isinstance(ev, TaskStarted):
            pass
        elif isinstance(ev, TaskStep):
            run.step = ev.text
            if self.pause.state != PauseState.PAUSED:
                self.island.set_step(ev.text)
        elif isinstance(ev, TaskFinished):
            self._on_finished(run, ev)

    def _on_finished(self, run: _Running, ev: TaskFinished) -> None:
        self._finish_local_state()
        self.usage.record_result(ev.cost_usd, ev.usage)
        self._refresh_tray()
        if self.history is not None and run.record_id is not None:
            self.history.update(run.record_id, short=ev.short, full=ev.full, status=ev.status,
                                duration_ms=ev.duration_ms, input_tokens=ev.usage.input_tokens,
                                output_tokens=ev.usage.output_tokens, cost_usd=ev.cost_usd)
        if run.killed:
            self.island.hide_animated()
        elif ev.status == "success":
            self.last_success = _LastSuccess(run.text, list(ev.tool_calls))
            self.island.set_done(ev.short, run.record_id, bool(ev.tool_calls), ev.full)
        else:
            self.island.set_error(ev.short, stopped=ev.status == "stopped")

    def _finish_local_state(self) -> None:
        self.running = None
        self.keys_for_island = False
        self.control.end_task()
        self.pause.end_task()
        self._pause_timer.stop()
        self.hooks.stop()
        self.edge.hide_frame()
        self.tray.set_busy(False)
        self._apply_pending_restart()

    def _apply_pending_restart(self) -> None:
        """Start a deferred session restart once nothing uses the session (one restart at a time)."""
        if self.pending_session_restart and not (self.running is not None or self.submitting or self.replaying
                                                 or self.session_restarting):
            self.pending_session_restart = False
            self._restart_session()

    def _restart_session(self) -> None:
        """Replace the Claude session; blocking shutdown/start run on a worker, submits get error.busy."""
        old, new = self.session, self._new_session()
        self.session = new
        self.session_restarting = True

        def work() -> None:
            try:
                old.shutdown()
                if not self._quitting:
                    new.start()
            except Exception:  # noqa: BLE001
                log.exception("session restart failed")
            self.bridge.run(self._session_restarted)

        run_in_thread("session-restart", work)

    def _session_restarted(self) -> None:
        self.session_restarting = False
        if not self._quitting:
            self._apply_pending_restart()   # settings changed again while restarting

    def stop_task(self, reason: str) -> None:
        run = self.running
        if run is None:
            if self.replaying:
                self.stop_replay.set()   # island cancel button during a replay
            return
        self.control.kill()
        self.pause.cancel()
        self.session.cancel(run.task_id, reason)

    # -------------------------------------------------------- pause / answers
    def _on_pause_state(self, state: PauseState) -> None:
        if self.running is None:
            return
        if state == PauseState.PAUSED:
            self._show_paused()
            self._pause_timer.start()
        elif state == PauseState.RUNNING:
            self._pause_timer.stop()
            self.island.set_running(self.running.step, self.running.model, self.running.started)

    def _pause_tick(self) -> None:
        if self.agent_paused and self.running is not None:
            self.pause.on_real_input()   # tray pause holds the task until "Відновити"
        self.pause.tick()
        if self.pause.state == PauseState.PAUSED:
            self._show_paused()

    def _show_paused(self) -> None:
        if self.agent_paused:   # tray pause: no countdown, it only ends with an explicit resume
            self.island.set_paused(self.pause.seconds_left(), title=t("island.tray_paused"), countdown=False)
        else:
            # Repeated every pause tick: the island keeps one deadline and the full length (``total``), so the
            # ring and "Продовжу через N с" drain together and only rise again when the deadline moves.
            self.island.set_paused(self.pause.seconds_left(), total=self.pause.auto_resume_s)

    def _on_island_resume(self) -> None:
        if self.agent_paused:
            self._on_tray_pause(False)   # tray pause is only lifted by an explicit resume
        else:
            self.pause.resume_now()

    def _on_tray_pause(self, paused: bool) -> None:
        self.agent_paused = paused
        self.tray.set_paused(paused)
        if paused and self.running is not None:
            self.tray.show_message(t("common.app_name"), t("tray.menu.paused_hint"))
            self.pause.on_real_input()
            self._pause_timer.start()
        elif not paused and self.running is not None:
            self.pause.resume_now()
        elif self.replaying:   # the replay worker holds before its next step (_replay_should_stop)
            if paused:
                self.tray.show_message(t("common.app_name"), t("tray.menu.paused_hint"))
                self.island.set_paused(0.0, title=t("island.tray_paused"), countdown=False)
            else:
                self.island.set_running(self._replay_view[0], "local", self._replay_view[1])

    def _on_question(self, q: TaskQuestion) -> None:
        if self.running is None:
            self.control.answer_question(q.call_id, None)
            return
        self.running.question_id = q.call_id
        self.keys_for_island = bool(q.allow_text)
        self.island.set_question(q.question, list(q.options), q.allow_text)

    def _on_answered(self, answer: str) -> None:
        run = self.running
        if run and run.question_id:
            self.control.answer_question(run.question_id, answer)
            run.question_id = None
        self.keys_for_island = False

    def _on_confirm(self, c: TaskConfirm) -> None:
        if self.running is None:
            self.control.answer_confirm(c.call_id, False)
            return
        self.running.confirm_id = c.call_id
        self.island.set_confirm(c.summary)

    def _on_confirm_answered(self, allow: bool) -> None:
        run = self.running
        if run and run.confirm_id:
            self.control.answer_confirm(run.confirm_id, allow)
            run.confirm_id = None
        self.keys_for_island = False

    def _on_tool_done(self, info: dict) -> None:  # IPC thread
        log_tool_call(str(info.get("task_id") or ""), str(info.get("tool") or ""), dict(info.get("args") or {}),
                      info.get("ok"), info.get("duration_ms"))

    # --------------------------------------------------------------- history
    def _add_history(self, text: str, short: str, full: str, status: str, model: str, ms: int) -> int | None:
        if self.history is None:
            return None
        try:
            return self.history.add(HistoryRecord(prompt=text, short=short, full=full, status=status,
                                                  model=model, duration_ms=ms))
        except Exception:  # noqa: BLE001
            log.exception("history add failed")
            return None

    def show_history(self, record_id: int | None) -> None:
        if self.history is None:
            self.tray.show_message(t("common.app_name"), t("history.disabled"))
            return
        from hotkey_agent.ui.history_window import HistoryWindow

        win = self._windows.get("history")
        if win is None:
            win = HistoryWindow(self.history)
            win.repeat_requested.connect(self._repeat_from_history)
            self._windows["history"] = win
        win.refresh()
        if record_id is not None:
            win.select_record(record_id)
        win.show()
        win.raise_()
        win.activateWindow()

    def _repeat_from_history(self, text: str) -> None:
        win = self._windows.get("history")
        if win is not None:
            win.hide()
        if self._busy():
            self.island.set_error(t("error.busy"))
            return
        if self.agent_paused:
            self.island.set_error(t("tray.menu.paused_hint"))
            return

        def go() -> None:
            self._capture_foreground()   # same context target as show_input
            self.on_submit(text)

        QTimer.singleShot(200, go)       # let Windows hand focus back to the previous window

    # --------------------------------------------------------------- settings
    def show_settings(self) -> None:
        from hotkey_agent.ui.settings_window import SettingsWindow

        win = self._windows.get("settings")
        if win is not None:
            if not win.isVisible():
                win.load(self.cfg)   # a reused window shows the current config, not the last edit
            win.set_fast_rule_errors(self.fast.errors)
            win.show()
            win.raise_()
            win.activateWindow()
            return
        win = SettingsWindow(self.cfg, self.macro_store)
        win.saved.connect(self.apply_config)
        win.open_fast_rules.connect(lambda: self._open_path(paths.fast_path_rules_path()))
        win.reload_fast_rules.connect(lambda: (self.fast.reload(), win.set_fast_rule_errors(self.fast.errors)))
        win.clear_history.connect(lambda: self.history.clear() if self.history else None)
        win.open_logs.connect(lambda: self._open_path(paths.logs_dir()))
        win.check_updates_now.connect(lambda: self.check_updates(manual=True))
        win.launch_cdp_browser.connect(self.launch_cdp_browser)
        win.set_fast_rule_errors(self.fast.errors)
        self._windows["settings"] = win
        win.show()
        win.raise_()
        win.activateWindow()

    @staticmethod
    def admin_mode_allowed() -> bool:
        """Admin mode only for the installed build under Program Files (not user-writable), see README."""
        if not getattr(sys, "frozen", False):
            return False
        exe = Path(sys.executable).resolve()
        roots = [os.environ.get(k) for k in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)")]
        return any(r and exe.is_relative_to(Path(r).resolve()) for r in roots)

    def apply_config(self, new: Config) -> None:
        if new.general.admin_mode and not self.cfg.general.admin_mode and not self.admin_mode_allowed():
            new.general.admin_mode = False
            QMessageBox.warning(None, t("common.app_name"), t("settings.admin.not_allowed"))
        old, self.cfg = self.cfg, new
        config.save_config(new)
        setup_logging(new.logging)
        self.island.set_config(new.island)
        self.control.set_config(new)
        self.pause.auto_resume_s = new.pause.auto_resume_seconds
        if (old.hotkeys.show_input, old.hotkeys.kill_switch) != (new.hotkeys.show_input, new.hotkeys.kill_switch):
            self._apply_hotkeys()
        if new.history.enabled and self.history is None:
            self.history = HistoryDB(paths.history_db_path())
        elif not new.history.enabled and self.history is not None:
            self.history.close()
            self.history = None
        self.usage = UsageMeter(paths.usage_path(), new.usage)
        if (old.tools, old.cdp, old.general.claude_command, old.general.uvx_command, old.session) != (
                new.tools, new.cdp, new.general.claude_command, new.general.uvx_command, new.session):
            if self.running is not None or self.submitting or self.replaying or self.session_restarting:
                # applied when the task / replay / running restart ends: never two restart workers
                self.pending_session_restart = True
            else:
                self._restart_session()
        if (old.general.autostart, old.general.admin_mode) != (new.general.autostart, new.general.admin_mode):
            def work() -> None:
                from hotkey_agent import autostart

                try:
                    autostart.sync(new.general.autostart, new.general.admin_mode)
                except Exception as e:  # noqa: BLE001
                    msg = str(e)
                    self.bridge.run(lambda: self.tray.show_message(t("common.app_name"), msg))

            run_in_thread("autostart", work)
        self._refresh_tray()

    def launch_cdp_browser(self, browser: str) -> None:
        """Settings button (explicit user action only): start a browser with the CDP debug port, using the
        SAVED config; the blocking launch runs on a worker, the result goes to the tray."""
        if not self.cfg.cdp.enabled:
            self.tray.show_message(t("common.app_name"), t("settings.cdp.enable_first"))
            return
        cfg = self.cfg

        def work() -> None:
            try:
                _ok, msg = cdp.launch_with_debug_port(browser, cfg)
            except Exception:  # noqa: BLE001
                log.exception("cdp launch failed")
                msg = t("cdp.launch.failed", browser=cdp.browser_label(browser))
            self.bridge.run(lambda: self.tray.show_message(t("common.app_name"), msg))

        run_in_thread("cdp-launch", work)

    # ------------------------------------------------------------- onboarding
    def show_onboarding(self) -> None:
        from hotkey_agent.ui import onboarding

        dlg = onboarding.OnboardingDialog(self.cfg)

        def recheck() -> None:
            cfg = self.cfg
            run_in_thread("onboarding",
                          lambda: (lambda res: self.bridge.run(lambda: dlg.set_results(res)))(onboarding.run_all(cfg)))

        dlg.recheck_requested.connect(recheck)
        recheck()
        dlg.exec()
        if not self.cfg.general.first_run_done:
            self.cfg.general.first_run_done = True
            config.save_config(self.cfg)

    # ---------------------------------------------------------------- updates
    @staticmethod
    def updater_check() -> tuple[object | None, bool]:
        """(info, failed): info None and failed False means "up to date"."""
        from hotkey_agent import updater

        return updater.check_latest_ex(timeout=10)

    @staticmethod
    def update_error_text(exc: BaseException) -> str | None:
        """User-facing text for an updater error; None when nothing should be shown (cancelled)."""
        from hotkey_agent import updater

        if isinstance(exc, updater.DownloadCancelled):
            return None
        if isinstance(exc, updater.ChecksumError):
            return t("update.checksum_mismatch")
        return t("update.check_failed")

    def check_updates(self, manual: bool) -> None:
        try:
            from hotkey_agent import updater  # noqa: F401
        except ImportError:
            return

        def work() -> None:
            info, failed = self.updater_check()
            self.bridge.run(lambda: self._update_result(info, manual, failed))

        run_in_thread("update-check", work)

    def _update_result(self, info: object, manual: bool, failed: bool = False) -> None:
        if info is None:
            if manual:
                key = "update.check_failed" if failed else "update.up_to_date"
                self.tray.show_message(t("common.app_name"), t(key))
            return
        version = getattr(info, "version", "?")
        ans = QMessageBox.question(None, t("common.app_name"), t("update.download_question", version=version))
        if ans != QMessageBox.StandardButton.Yes:
            return
        from hotkey_agent import updater

        dest = Path(os.environ.get("USERPROFILE", str(paths.app_dir()))) / "Downloads"

        def work() -> None:
            try:
                path = updater.download(info, dest)
                self.bridge.run(lambda: (self.tray.show_message(t("common.app_name"), t("update.checksum_ok")),
                                         self._open_path(path.parent)))
            except Exception as e:  # noqa: BLE001
                log.warning("update download failed: %s", type(e).__name__)
                msg = self.update_error_text(e) if isinstance(e, (updater.UpdateError, OSError)) \
                    else t("update.check_failed")
                if msg is not None:
                    self.bridge.run(lambda: self.tray.show_message(t("common.app_name"), msg))

        run_in_thread("update-download", work)

    # ------------------------------------------------------------------ misc
    def _refresh_tray(self) -> None:
        try:
            self.tray.update_usage(self.usage.snapshot())
        except Exception:  # noqa: BLE001
            log.exception("tray update failed")

    @staticmethod
    def _open_path(p: Path) -> None:
        try:
            os.startfile(str(p))  # noqa: S606 - opens our own data folders/files in Explorer/editor
        except OSError:
            log.warning("cannot open %s", Path(p).name)

    def quit(self) -> None:
        self._quitting = True
        self.stop_replay.set()
        for fn in (self.hotkeys.stop, self.hooks.stop, self.session.shutdown, self.ipc.stop, self.edge.hide_frame,
                   self.tray.hide):
            try:
                fn()
            except Exception:  # noqa: BLE001
                log.exception("shutdown step failed")
        if self.history is not None:
            self.history.close()
        self.qapp.quit()


def run(argv: list[str]) -> int:
    from hotkey_agent import admin_task

    qapp = QApplication.instance() or QApplication(sys.argv[:1] + list(argv))
    qapp.setQuitOnLastWindowClosed(False)
    qapp.setApplicationName("hotkey-agent")

    name = _instance_name()
    sock = QLocalSocket()
    sock.connectToServer(name)
    if sock.waitForConnected(300):
        sock.write(b"show")
        sock.flush()
        sock.waitForBytesWritten(300)
        return 0
    cfg = config.load_config()
    # Relaunch elevated BEFORE taking the single-instance name, so the elevated child does not find us.
    if App.admin_mode_allowed() and admin_task.should_relaunch_elevated(cfg, argv) and admin_task.run_now():
        return 0

    server = QLocalServer()
    QLocalServer.removeServer(name)
    if not server.listen(name):
        log.warning("single-instance server could not listen")

    app = App(qapp, argv)

    def on_conn() -> None:
        c = server.nextPendingConnection()
        if c is not None:
            c.readyRead.connect(lambda: (c.readAll(), app.show_input()))

    server.newConnection.connect(on_conn)
    return qapp.exec()
