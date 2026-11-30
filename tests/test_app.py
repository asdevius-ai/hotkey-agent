"""Headless integration test of app.App wiring with fake_claude (no real hotkeys, hooks, clipboard or desktop)."""

import os
import sys
import threading
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

FAKE = Path(__file__).resolve().parent / "fake_claude" / "fake_claude.py"


class FakeHotkeys:
    def __init__(self, on_trigger):
        self.on_trigger = on_trigger

    def reregister_all(self, mapping):
        return {k: (True, "") for k in mapping}

    def stop(self, timeout=0):
        pass


class FakeHooks:
    def __init__(self, on_real_input, *a, **k):
        self.on_real_input = on_real_input
        self.started = 0

    def start(self):
        self.started += 1
        return True

    def start_watchdog(self, *a, **k):
        self.watchdog = True

    def stop(self, timeout=0):
        self.watchdog = False


@pytest.fixture()
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("HOTKEY_AGENT_HOME", str(tmp_path))
    from hotkey_agent import config, context
    from hotkey_agent.win32 import hotkeys, input_hooks

    cfg = config.Config()
    cfg.general.claude_command = [sys.executable, str(FAKE)]
    cfg.general.first_run_done = True
    cfg.general.check_updates = False
    config.save_config(cfg)
    monkeypatch.setattr(hotkeys, "HotkeyManager", FakeHotkeys)
    monkeypatch.setattr(input_hooks, "InputHookThread", FakeHooks)
    monkeypatch.setattr(context, "gather", lambda c, h=None: context.ContextBundle(
        window_title=None, process_name=None, selected_text=None, clipboard=None, truncated=[], excluded=[]))
    from hotkey_agent.app import App

    qapp = QApplication.instance() or QApplication([])
    a = App(qapp, [])
    yield a
    a.quit()


def pump(pred, timeout=20.0):
    qapp = QApplication.instance()
    end = time.time() + timeout
    while time.time() < end:
        qapp.processEvents()
        if pred():
            return True
        time.sleep(0.02)
    return False


def test_llm_task_end_to_end(app):
    app.on_submit("скажи привіт")
    assert pump(lambda: app.running is not None)
    assert pump(lambda: app.running is None)
    recs = app.history.list()
    assert recs and recs[0].prompt == "скажи привіт" and recs[0].status == "success"
    assert app.last_success is not None
    assert app.island.state.name in ("DONE", "HIDDEN", "HIDING")


def test_kill_switch_stops_task(app, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "hang")
    app.session.shutdown()
    app.session = app._new_session()
    app.session.start()
    app.on_submit("довга задача")
    assert pump(lambda: app.running is not None)
    time.sleep(0.5)
    app.kill_switch()
    assert pump(lambda: app.running is None)
    assert app.history.list()[0].status == "stopped"


def test_kill_switch_during_context_gathering_cancels_start(app, monkeypatch):
    from hotkey_agent import context

    def slow_gather(c, h=None):
        time.sleep(0.5)
        return context.ContextBundle(None, None, None, None, [], [])

    monkeypatch.setattr(context, "gather", slow_gather)
    app.on_submit("щось зроби")
    assert app.submitting
    app.kill_switch()
    pump(lambda: False, timeout=1.5)
    assert app.running is None and not app.submitting
    assert app.history.list() == []


def test_pause_is_ignored_while_question_pending(app, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "hang")
    app.session.shutdown()
    app.session = app._new_session()
    app.session.start()
    app.on_submit("довга задача")
    assert pump(lambda: app.running is not None)
    calls = []
    monkeypatch.setattr(app.pause, "on_real_input", lambda: calls.append(1))
    app.running.question_id = "q1"
    app.hooks.on_real_input("mouse")       # user moves the mouse towards the question
    assert calls == []
    app.running.question_id = None
    app.hooks.on_real_input("mouse")
    assert calls == [1]
    app.kill_switch()
    assert pump(lambda: app.running is None)


def test_fast_path_runs_locally(app, monkeypatch):
    from hotkey_agent import actions

    done = []
    monkeypatch.setattr(actions, "execute", lambda a: (done.append(a.kind) or (True, "ok")))
    app.on_submit("гучніше")
    assert pump(lambda: bool(done))
    assert pump(lambda: bool(app.history.list()))
    assert app.history.list()[0].model == "local"
    assert app.running is None


# ---------------------------------------------------------------------------------- review fixes
def _start_hang(app, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "hang")
    app.session.shutdown()
    app.session = app._new_session()
    app.session.start()
    app.on_submit("довга задача")
    assert pump(lambda: app.running is not None)
    time.sleep(0.3)


def _kill_and_wait(app):
    app.kill_switch()
    assert pump(lambda: app.running is None)


def test_question_answer_routed_with_call_id(app, monkeypatch):
    from hotkey_agent.events import TaskQuestion

    _start_hang(app, monkeypatch)
    answers = []
    monkeypatch.setattr(app.control, "answer_question", lambda cid, ans: answers.append((cid, ans)))
    app._on_question(TaskQuestion(app.running.task_id, "call-7", "Який?", ["а", "б"], False))
    assert app.running.question_id == "call-7"
    app.island.answered.emit("б")
    assert answers == [("call-7", "б")]
    assert app.running.question_id is None
    _kill_and_wait(app)


def test_confirm_answer_routed_with_call_id(app, monkeypatch):
    from hotkey_agent.events import TaskConfirm

    _start_hang(app, monkeypatch)
    answers = []
    monkeypatch.setattr(app.control, "answer_confirm", lambda cid, allow: answers.append((cid, allow)))
    app._on_confirm(TaskConfirm(app.running.task_id, "call-9", "Shell", "щось небезпечне"))
    assert app.running.confirm_id == "call-9"
    app.island.confirm_answered.emit(False)
    assert answers == [("call-9", False)]
    assert app.running.confirm_id is None
    _kill_and_wait(app)


def test_cancel_button_stops_task(app, monkeypatch):
    _start_hang(app, monkeypatch)
    app.island.cancel_clicked.emit()
    assert pump(lambda: app.running is None)
    assert app.history.list()[0].status == "stopped"


def test_tray_pause_blocks_submits_and_holds_running_task(app, monkeypatch):
    from hotkey_agent.pause import PauseState

    app._on_tray_pause(True)
    app.on_submit("нове завдання")
    assert app.running is None and not app.submitting
    app._on_tray_pause(False)

    _start_hang(app, monkeypatch)
    app._on_tray_pause(True)
    assert app.pause.state == PauseState.PAUSED
    app.pause.auto_resume_s = 0.2
    time.sleep(0.3)
    app._pause_tick()
    app._pause_tick()
    assert app.pause.state == PauseState.PAUSED       # not auto-resumed while the tray pause is on
    app.island.resume_clicked.emit()                  # island "Продовжити" lifts the tray pause itself
    assert not app.agent_paused
    assert app.pause.state == PauseState.RUNNING
    _kill_and_wait(app)


def test_apply_config_during_task_defers_session_restart(app, monkeypatch):
    import copy

    _start_hang(app, monkeypatch)
    restarts = []
    monkeypatch.setattr(app, "_restart_session", lambda: restarts.append(1))
    new = copy.deepcopy(app.cfg)
    new.general.claude_command = [*new.general.claude_command, "--changed"]
    app.apply_config(new)
    assert restarts == [] and app.pending_session_restart
    _kill_and_wait(app)
    assert restarts == [1] and not app.pending_session_restart


def test_apply_config_when_idle_restarts_session_off_gui_thread(app, monkeypatch):
    import copy

    old = app.session
    threads = []
    real_shutdown = old.shutdown
    monkeypatch.setattr(old, "shutdown", lambda *a, **k: (threads.append(threading.current_thread()),
                                                          real_shutdown(*a, **k)))
    new = copy.deepcopy(app.cfg)
    new.general.claude_command = [*new.general.claude_command, "--changed"]
    app.apply_config(new)
    assert app.session is not old and app.session_restarting
    app.on_submit("щось")
    assert app.running is None and not app.submitting          # busy while restarting
    assert pump(lambda: not app.session_restarting)
    assert threads and threads[0] is not threading.main_thread()


def test_kill_during_macro_replay_keeps_island_hidden(app, monkeypatch):
    from hotkey_agent import macros

    errors = []
    monkeypatch.setattr(app.island, "set_error", lambda *a, **k: errors.append(a))
    started = threading.Event()

    def fake_replay(m, execute=None, should_stop=None):
        started.set()
        while not should_stop():
            time.sleep(0.01)
        return macros.ReplayResult(False, "stopped", 0, stopped=True)

    monkeypatch.setattr(macros, "replay", fake_replay)
    m = macros.Macro(name="m", kind="replay", command="виконай макрос")
    app._run_macro(m)
    assert app.replaying
    assert started.wait(2)
    app.on_submit("ще одне")
    assert errors and not app.submitting                       # replay counts as busy
    errors.clear()
    app.kill_switch()
    assert pump(lambda: not app.replaying)
    assert errors == [] and app.running is None and not app.submitting
    assert app.island.state.name in ("HIDDEN", "HIDING")


def test_cancel_button_stops_replay(app, monkeypatch):
    from hotkey_agent import macros

    def fake_replay(m, execute=None, should_stop=None):
        while not should_stop():
            time.sleep(0.01)
        return macros.ReplayResult(False, "stopped", 0, stopped=True)

    monkeypatch.setattr(macros, "replay", fake_replay)
    app._run_macro(macros.Macro(name="m", kind="replay", command="c"))
    app.island.cancel_clicked.emit()
    assert app.stop_replay.is_set()
    assert pump(lambda: not app.replaying)
    assert app.running is None


def test_update_error_mapping(app, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from hotkey_agent import updater
    from hotkey_agent.i18n import t

    assert app.update_error_text(updater.ChecksumError("x")) == t("update.checksum_mismatch")
    assert app.update_error_text(updater.DownloadCancelled("x")) is None
    assert app.update_error_text(updater.UpdateError("boom")) == t("update.check_failed")
    assert app.update_error_text(OSError("disk")) == t("update.check_failed")

    shown = []
    monkeypatch.setattr(app.tray, "show_message", lambda title, msg: shown.append(msg))
    app._update_result(None, True, True)
    app._update_result(None, True, False)
    app._update_result(None, False, True)                      # silent background check
    assert shown == [t("update.check_failed"), t("update.up_to_date")]

    shown.clear()
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes))
    info = updater.UpdateInfo("9.9.9", "https://github.com/x", None, None, None, "")
    for exc in (updater.ChecksumError("sha"), updater.DownloadCancelled("c"), updater.UpdateError("net")):
        monkeypatch.setattr(updater, "download", lambda *a, _e=exc, **k: (_ for _ in ()).throw(_e))
        app._update_result(info, True)
        pump(lambda: False, timeout=0.4)
    assert shown == [t("update.checksum_mismatch"), t("update.check_failed")]


def test_history_repeat_respects_busy_and_captures_foreground(app, monkeypatch):
    submitted = []
    monkeypatch.setattr(app, "on_submit", lambda text: submitted.append(text))
    captured = []
    monkeypatch.setattr(app, "_capture_foreground", lambda: captured.append(1))
    app.submitting = True
    app._repeat_from_history("повтори")
    pump(lambda: False, timeout=0.4)
    assert submitted == []
    app.submitting = False
    app._repeat_from_history("повтори")
    assert pump(lambda: bool(submitted))
    assert submitted == ["повтори"] and captured == [1]


def test_tray_pause_shows_title_without_countdown(app, monkeypatch):
    from hotkey_agent.i18n import t

    calls = []
    monkeypatch.setattr(app.island, "set_paused", lambda *a, **k: calls.append((a, k)))
    _start_hang(app, monkeypatch)
    app.pause.on_real_input()                 # ordinary user-input pause: default view with countdown
    assert pump(lambda: bool(calls))
    assert calls[-1][1] == {"total": app.pause.auto_resume_s}   # ring drains over the whole pause
    calls.clear()
    app._on_tray_pause(True)
    app._pause_tick()
    assert calls and all(k == {"title": t("island.tray_paused"), "countdown": False} for _a, k in calls)
    app._on_tray_pause(False)
    _kill_and_wait(app)


def test_cdp_launch_from_settings_runs_on_worker(app, monkeypatch):
    import copy

    from hotkey_agent import cdp
    from hotkey_agent.i18n import t

    shown = []
    monkeypatch.setattr(app.tray, "show_message", lambda title, msg: shown.append(msg))
    launched = []

    def fake_launch(browser, cfg):
        launched.append((browser, cfg.cdp.port, threading.current_thread()))
        return True, "запущено"

    monkeypatch.setattr(cdp, "launch_with_debug_port", fake_launch)
    app.show_settings()
    win = app._windows["settings"]
    app.launch_cdp_browser("chrome")          # CDP disabled in the saved config: nothing is started
    assert launched == [] and shown == [t("settings.cdp.enable_first")]
    shown.clear()

    restarts = []
    monkeypatch.setattr(app, "_restart_session", lambda: restarts.append(1))
    new = copy.deepcopy(app.cfg)
    new.cdp.enabled = True
    new.cdp.port = 9333
    app.apply_config(new)
    assert restarts == [1]                    # --allowedTools / proxy tool set depend on cdp
    win.cdp_enabled.setChecked(True)
    win.launch_cdp_browser.emit("msedge")     # the settings button signal
    assert pump(lambda: bool(shown))
    assert shown == ["запущено"]
    assert launched[0][:2] == ("msedge", 9333) and launched[0][2] is not threading.main_thread()

    shown.clear()
    monkeypatch.setattr(cdp, "launch_with_debug_port", lambda b, c: (_ for _ in ()).throw(RuntimeError("x")))
    app.launch_cdp_browser("brave")
    assert pump(lambda: bool(shown))
    assert shown == [t("cdp.launch.failed", browser="Brave")]
    win.hide()


def test_settings_window_is_reused(app):
    app.show_settings()
    first = app._windows["settings"]
    app.show_settings()
    assert app._windows["settings"] is first
    first.hide()


# ------------------------------------------------------------------------------- final review fixes
def _changed_cfg(app):
    import copy

    new = copy.deepcopy(app.cfg)
    new.general.claude_command = [*new.general.claude_command, f"--changed{len(new.general.claude_command)}"]
    return new


def _count_restarts(app, monkeypatch, real: bool):
    calls = []
    orig = app._restart_session

    def spy():
        calls.append(1)
        if real:
            orig()

    monkeypatch.setattr(app, "_restart_session", spy)
    return calls


def test_second_restart_during_restarting_is_serialized(app, monkeypatch):
    calls = _count_restarts(app, monkeypatch, real=True)
    app.apply_config(_changed_cfg(app))
    assert calls == [1] and app.session_restarting
    app.apply_config(_changed_cfg(app))           # still restarting: no second worker, only pending
    assert calls == [1] and app.pending_session_restart
    assert pump(lambda: len(calls) == 2)          # applied in _session_restarted
    assert not app.pending_session_restart
    assert pump(lambda: not app.session_restarting)
    assert calls == [1, 1]


def test_pending_restart_applied_after_kill_during_submit(app, monkeypatch):
    from hotkey_agent import context

    monkeypatch.setattr(context, "gather", lambda c, h=None: (time.sleep(0.5),
                                                               context.ContextBundle(None, None, None, None, [],
                                                                                     []))[1])
    calls = _count_restarts(app, monkeypatch, real=False)
    app.on_submit("щось зроби")
    assert app.submitting
    app.apply_config(_changed_cfg(app))
    assert calls == [] and app.pending_session_restart
    app.kill_switch()
    assert calls == [1] and not app.pending_session_restart
    pump(lambda: False, timeout=1.0)
    assert app.running is None


def _blocking_replay(steps):
    from hotkey_agent import macros

    def fake_replay(m, execute=None, should_stop=None):
        for i in range(3):
            if should_stop():
                return macros.ReplayResult(False, "stopped", i, stopped=True)
            steps.append(i)
            time.sleep(0.05)
        return macros.ReplayResult(True, "готово", 3)

    return fake_replay


def test_pending_restart_applied_after_killed_replay(app, monkeypatch):
    from hotkey_agent import macros

    started = threading.Event()

    def fake_replay(m, execute=None, should_stop=None):
        started.set()
        while not should_stop():
            time.sleep(0.01)
        return macros.ReplayResult(False, "stopped", 0, stopped=True)

    monkeypatch.setattr(macros, "replay", fake_replay)
    calls = _count_restarts(app, monkeypatch, real=False)
    app._run_macro(macros.Macro(name="m", kind="replay", command="c"))
    assert started.wait(2)
    app.apply_config(_changed_cfg(app))
    assert calls == [] and app.pending_session_restart
    app.kill_switch()
    assert pump(lambda: not app.replaying)
    assert calls == [1] and not app.pending_session_restart


def test_pending_restart_applied_after_stopped_replay(app, monkeypatch):
    from hotkey_agent import macros

    monkeypatch.setattr(macros, "replay", lambda m, execute=None, should_stop=None:
                        macros.ReplayResult(False, "stopped", 1, stopped=True))
    calls = _count_restarts(app, monkeypatch, real=False)
    app.pending_session_restart = True
    app._run_macro(macros.Macro(name="m", kind="replay", command="c"))
    assert pump(lambda: not app.replaying)
    assert calls == [1]


def test_start_llm_refuses_and_triggers_pending_restart(app, monkeypatch):
    from hotkey_agent.i18n import t

    errors = []
    monkeypatch.setattr(app.island, "set_error", lambda *a, **k: errors.append(a[0]))
    calls = _count_restarts(app, monkeypatch, real=True)
    old = app.session
    submitted = []
    monkeypatch.setattr(old, "submit", lambda *a: submitted.append(a))
    app.pending_session_restart = True
    app._start_llm("привіт", "")
    assert calls == [1] and errors == [t("error.busy")] and submitted == [] and app.running is None
    assert app.session is not old and not app.pending_session_restart
    assert pump(lambda: not app.session_restarting)


def test_tray_pause_holds_replay_and_kill_stops_it(app, monkeypatch):
    from hotkey_agent import macros

    steps = []
    monkeypatch.setattr(macros, "replay", _blocking_replay(steps))
    paused = []
    monkeypatch.setattr(app.island, "set_paused", lambda *a, **k: paused.append(k))
    app._run_macro(macros.Macro(name="m", kind="replay", command="c"))
    app._on_tray_pause(True)
    assert paused and paused[-1]["countdown"] is False
    pump(lambda: False, timeout=0.6)
    held = len(steps)
    assert held <= 1                              # at most the step that was already running
    pump(lambda: False, timeout=0.4)
    assert len(steps) == held and app.replaying   # held while the tray pause is on
    app._on_tray_pause(False)
    assert pump(lambda: not app.replaying)
    assert steps == [0, 1, 2]

    steps.clear()
    app._on_tray_pause(True)
    app._run_macro(macros.Macro(name="m", kind="replay", command="c"))
    pump(lambda: False, timeout=0.4)
    assert steps == [] and app.replaying
    app.kill_switch()                             # kill ends the hold: stopped, no step ran
    assert pump(lambda: not app.replaying)
    assert steps == []
    app._on_tray_pause(False)


def test_reused_settings_window_refreshes_errors_and_config(app, monkeypatch):
    app.show_settings()
    win = app._windows["settings"]
    win.hide()
    seen, loaded = [], []
    monkeypatch.setattr(win, "set_fast_rule_errors", lambda errs: seen.append(list(errs)))
    monkeypatch.setattr(win, "load", lambda cfg: loaded.append(cfg))
    monkeypatch.setattr(app.fast, "errors", ["рядок 3: погане правило"])
    app.show_settings()
    assert seen == [["рядок 3: погане правило"]] and loaded == [app.cfg]
    win.hide()


def test_updater_check_uses_public_check_latest_ex(app, monkeypatch):
    from hotkey_agent import updater

    monkeypatch.setattr(updater, "check_latest_ex", lambda timeout=10: (None, True))
    assert app.updater_check() == (None, True)
