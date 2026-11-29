"""App side of the IPC protocol (ARCHITECTURE.md §8, §10a): gate / confirm / ask / tool_done / config.

`AgentControl.handle` is the `IpcServer` handler; it runs on IPC worker threads and may block (gate while
paused, confirm/ask until the user answers). Everything fails closed: no task, kill-switch, cancel,
timeout, a raising UI callback or a malformed message -> deny / `answer: None`.

Gate replies carry a machine-readable `reason` (the proxy turns it into a Ukrainian tool result):
`""` (allowed), `no_task`, `killed`, `cancelled`, `paused_timeout`, `not_allowed`, `task_changed`.

Callbacks (`on_question`, `on_confirm`, `on_tool_done`) are called from IPC threads; the UI must marshal
to the GUI thread itself. Confirm/ask get a NEW app-side `call_id` (proxies of several claude processes
may reuse ids); the UI answers with `answer_confirm` / `answer_question` using that id.
"""

from __future__ import annotations

import logging
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from hotkey_agent import tool_policy
from hotkey_agent.config import Config
from hotkey_agent.events import TaskConfirm, TaskQuestion
from hotkey_agent.pause import PauseController, PauseState

log = logging.getLogger(__name__)

GATE_MAX_S = 600.0
CONFIRM_MAX_S = 300.0
ASK_MAX_S = 300.0
MAX_TEXT = 4000
MAX_OPTIONS = 20


@dataclass
class _Pending:
    kind: Literal["confirm", "ask"]
    task_id: str
    event: threading.Event = field(default_factory=threading.Event)
    result: Any = None


class AgentControl:
    def __init__(self, cfg: Config, pause: PauseController,
                 on_question: Callable[[TaskQuestion], None],
                 on_confirm: Callable[[TaskConfirm], None],
                 on_tool_done: Callable[[dict], None],
                 *, gate_max_s: float = GATE_MAX_S, confirm_max_s: float = CONFIRM_MAX_S,
                 ask_max_s: float = ASK_MAX_S) -> None:
        self._cfg = cfg
        self._pause = pause
        self._on_question = on_question
        self._on_confirm = on_confirm
        self._on_tool_done = on_tool_done
        self._gate_max_s = gate_max_s
        self._confirm_max_s = confirm_max_s
        self._ask_max_s = ask_max_s
        self._lock = threading.Lock()
        self._task_id: str | None = None
        self._killed = False
        self._pending: dict[str, _Pending] = {}

    # ---- task binding --------------------------------------------------------------------------

    @property
    def task_id(self) -> str | None:
        with self._lock:
            return self._task_id

    def set_config(self, cfg: Config) -> None:
        """Use a new config for later `config` / gate checks (settings changed)."""
        with self._lock:
            self._cfg = cfg

    def begin_task(self, task_id: str) -> None:
        with self._lock:
            stale = self._take_pending_locked()
            self._task_id = task_id
            self._killed = False
        self._wake(stale)
        self._pause.begin_task()

    def end_task(self) -> None:
        with self._lock:
            stale = self._take_pending_locked()
            self._task_id = None
        self._wake(stale)
        self._pause.end_task()

    def kill(self) -> None:
        """Kill-switch: deny everything until the next begin_task, wake every waiter."""
        with self._lock:
            self._killed = True
            stale = self._take_pending_locked()
        self._wake(stale)
        self._pause.cancel()

    def answer_question(self, call_id: str, answer: str | None) -> None:
        self._answer(call_id, "ask", answer if isinstance(answer, str) else None)

    def answer_confirm(self, call_id: str, allow: bool) -> None:
        self._answer(call_id, "confirm", allow is True)

    # ---- internals -----------------------------------------------------------------------------

    def _take_pending_locked(self) -> list[_Pending]:
        stale = list(self._pending.values())
        self._pending.clear()
        return stale

    @staticmethod
    def _wake(pending: list[_Pending]) -> None:
        for p in pending:
            p.result = None  # confirm -> deny, ask -> None
            p.event.set()

    def _answer(self, call_id: str, kind: str, value: Any) -> None:
        with self._lock:
            p = self._pending.get(call_id)
            if p is None or p.kind != kind:
                log.info("answer for unknown or finished call ignored")
                return
            p.result = value
            p.event.set()

    def _active(self) -> tuple[str | None, str]:
        """(task_id, deny_reason). deny_reason "" means a task is active and not killed/cancelled."""
        with self._lock:
            task_id, killed = self._task_id, self._killed
        if task_id is None:
            return None, "no_task"
        if killed:
            return task_id, "killed"
        if self._pause.state == PauseState.CANCELLED:
            return task_id, "cancelled"
        return task_id, ""

    def _still_current(self, task_id: str) -> str:
        cur, reason = self._active()
        if reason:
            return reason
        return "" if cur == task_id else "task_changed"

    # ---- IPC handler ---------------------------------------------------------------------------

    def handle(self, msg: dict) -> dict:
        op = msg.get("op") if isinstance(msg, dict) else None
        if op == "gate":
            return self._gate(msg)
        if op == "confirm":
            if not getattr(self._cfg.tools, "confirm_destructive", True):
                # The user turned confirmations off in the settings: allow while a task is bound. Pause and the
                # kill-switch still apply (the proxy re-runs the gate after confirm).
                return {"allow": self.task_id is not None}
            return self._confirm(msg)
        if op == "ask":
            return self._ask(msg)
        if op == "tool_done":
            return self._tool_done(msg)
        if op == "config":
            return self._config()
        return {"error": "unknown op"}

    def _gate(self, msg: dict) -> dict:
        tool = msg.get("tool")
        with self._lock:
            cfg = self._cfg
        allowed = tool_policy.agent_tools(cfg.tools.whitelist, cfg.tools.vision_fallback, bool(cfg.cdp.enabled))
        if not isinstance(tool, str) or tool not in allowed:
            return {"allow": False, "reason": "not_allowed"}
        task_id, reason = self._active()
        if reason or task_id is None:
            return {"allow": False, "reason": reason or "no_task"}
        if not self._pause.wait_allowed(timeout=self._gate_max_s):
            reason = self._still_current(task_id)
            if not reason:
                state = self._pause.state
                reason = "paused_timeout" if state == PauseState.PAUSED else "cancelled"
            return {"allow": False, "reason": reason}
        reason = self._still_current(task_id)
        if reason:
            return {"allow": False, "reason": reason}
        return {"allow": True, "reason": ""}

    def _wait_user(self, kind: Literal["confirm", "ask"], task_id: str, emit: Callable[[str], None],
                   timeout: float) -> Any:
        call_id = uuid.uuid4().hex
        p = _Pending(kind, task_id)
        with self._lock:
            if self._task_id != task_id or self._killed:
                return None
            self._pending[call_id] = p
        try:
            try:
                emit(call_id)
            except Exception:
                log.exception("%s callback failed", kind)
                return None
            if not p.event.wait(timeout):
                log.info("%s not answered in time", kind)
                return None
            if self._still_current(task_id):
                return None
            return p.result
        finally:
            with self._lock:
                self._pending.pop(call_id, None)

    def _confirm(self, msg: dict) -> dict:
        task_id, reason = self._active()
        if reason or task_id is None:
            return {"allow": False}
        tool = str(msg.get("tool") or "")[:100]
        summary = str(msg.get("summary") or tool)[:MAX_TEXT]
        result = self._wait_user(
            "confirm", task_id,
            lambda cid: self._on_confirm(TaskConfirm(task_id=task_id, call_id=cid, tool=tool, summary=summary)),
            self._confirm_max_s,
        )
        return {"allow": result is True}

    def _ask(self, msg: dict) -> dict:
        task_id, reason = self._active()
        question = msg.get("question")
        if reason or task_id is None or not isinstance(question, str) or not question.strip():
            return {"answer": None}
        raw_options = msg.get("options")
        options = ([str(o)[:200] for o in raw_options if isinstance(o, str) and o.strip()][:MAX_OPTIONS]
                   if isinstance(raw_options, list) else [])
        allow_text = msg.get("allow_text") is True or not options
        result = self._wait_user(
            "ask", task_id,
            lambda cid: self._on_question(TaskQuestion(task_id=task_id, call_id=cid,
                                                       question=question[:MAX_TEXT], options=options,
                                                       allow_text=allow_text)),
            self._ask_max_s,
        )
        return {"answer": result if isinstance(result, str) else None}

    def _tool_done(self, msg: dict) -> dict:
        try:
            info = dict(msg)
            info.pop("op", None)
            info["task_id"] = self.task_id
            self._on_tool_done(info)
        except Exception:
            log.exception("tool_done callback failed")
        return {}

    def _config(self) -> dict:
        with self._lock:
            cfg = self._cfg
        return {
            "whitelist": list(cfg.tools.whitelist),
            "vision": bool(cfg.tools.vision_fallback),
            "windows_mcp_version": cfg.tools.windows_mcp_version,
            "uvx": list(cfg.general.uvx_command),
            "cdp": {"enabled": bool(cfg.cdp.enabled), "port": int(cfg.cdp.port)},
        }
