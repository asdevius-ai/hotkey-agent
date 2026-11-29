import threading
import time

import pytest

from hotkey_agent.config import Config
from hotkey_agent.control import AgentControl
from hotkey_agent.events import TaskConfirm, TaskQuestion
from hotkey_agent.pause import PauseController, PauseState


class Harness:
    def __init__(self, **kw) -> None:
        self.pause = PauseController(30.0)
        self.questions: list[TaskQuestion] = []
        self.confirms: list[TaskConfirm] = []
        self.done: list[dict] = []
        self.on_confirm_hook = None
        self.on_question_hook = None
        self.ctl = AgentControl(Config(), self.pause, self._q, self._c, self.done.append, **kw)

    def _q(self, ev: TaskQuestion) -> None:
        self.questions.append(ev)
        if self.on_question_hook:
            self.on_question_hook(ev)

    def _c(self, ev: TaskConfirm) -> None:
        self.confirms.append(ev)
        if self.on_confirm_hook:
            self.on_confirm_hook(ev)


def run_async(fn, *args):
    box: dict = {}
    th = threading.Thread(target=lambda: box.update(r=fn(*args)), daemon=True)
    th.start()
    return th, box


GATE = {"op": "gate", "call_id": "c1", "tool": "Click", "args": {"loc": [1, 2]}}


@pytest.fixture
def h() -> Harness:
    return Harness(gate_max_s=5, confirm_max_s=5, ask_max_s=5)


def test_no_task_denies_everything(h: Harness) -> None:
    assert h.ctl.handle(GATE) == {"allow": False, "reason": "no_task"}
    assert h.ctl.handle({"op": "confirm", "tool": "PowerShell", "summary": "x"}) == {"allow": False}
    assert h.ctl.handle({"op": "ask", "question": "Що?"}) == {"answer": None}
    assert h.confirms == [] and h.questions == []


def test_gate_allows_when_running(h: Harness) -> None:
    h.ctl.begin_task("t1")
    assert h.ctl.handle(GATE) == {"allow": True, "reason": ""}


def test_gate_not_allowed_tool(h: Harness) -> None:
    h.ctl.begin_task("t1")
    assert h.ctl.handle({**GATE, "tool": "Registry"})["reason"] == "not_allowed"
    assert h.ctl.handle({**GATE, "tool": None})["allow"] is False


def test_gate_blocks_while_paused_then_allows(h: Harness) -> None:
    h.ctl.begin_task("t1")
    h.pause.on_real_input()
    th, box = run_async(h.ctl.handle, GATE)
    time.sleep(0.3)
    assert th.is_alive()
    h.pause.resume_now()
    th.join(2)
    assert box["r"] == {"allow": True, "reason": ""}


def test_gate_kill_while_paused_denies(h: Harness) -> None:
    h.ctl.begin_task("t1")
    h.pause.on_real_input()
    th, box = run_async(h.ctl.handle, GATE)
    time.sleep(0.2)
    h.ctl.kill()
    th.join(2)
    assert box["r"] == {"allow": False, "reason": "killed"}
    assert h.ctl.handle(GATE)["reason"] == "killed"
    h.ctl.begin_task("t2")
    assert h.ctl.handle(GATE)["allow"] is True


def test_gate_cancelled_and_end_task(h: Harness) -> None:
    h.ctl.begin_task("t1")
    h.pause.cancel()
    assert h.ctl.handle(GATE) == {"allow": False, "reason": "cancelled"}
    h.ctl.begin_task("t2")
    h.pause.on_real_input()
    th, box = run_async(h.ctl.handle, GATE)
    time.sleep(0.2)
    h.ctl.end_task()
    th.join(2)
    assert box["r"] == {"allow": False, "reason": "no_task"}


def test_gate_pause_timeout() -> None:
    h = Harness(gate_max_s=0.3)
    h.ctl.begin_task("t1")
    h.pause.on_real_input()
    assert h.ctl.handle(GATE) == {"allow": False, "reason": "paused_timeout"}


def test_confirm_allow_and_deny(h: Harness) -> None:
    h.ctl.begin_task("t1")
    h.on_confirm_hook = lambda ev: h.ctl.answer_confirm(ev.call_id, True)
    msg = {"op": "confirm", "call_id": "p1", "tool": "PowerShell", "args": {}, "summary": "PowerShell: rm"}
    assert h.ctl.handle(msg) == {"allow": True}
    ev = h.confirms[-1]
    assert ev.task_id == "t1" and ev.tool == "PowerShell" and ev.summary == "PowerShell: rm"
    assert ev.call_id != "p1"  # app-side id
    h.on_confirm_hook = lambda ev: h.ctl.answer_confirm(ev.call_id, False)
    assert h.ctl.handle(msg) == {"allow": False}


def test_confirm_answered_later_from_other_thread(h: Harness) -> None:
    h.ctl.begin_task("t1")
    th, box = run_async(h.ctl.handle, {"op": "confirm", "tool": "Process", "summary": "kill"})
    for _ in range(50):
        if h.confirms:
            break
        time.sleep(0.02)
    h.ctl.answer_question(h.confirms[0].call_id, "так")  # wrong kind: ignored
    h.ctl.answer_confirm("unknown", True)  # unknown id: ignored
    time.sleep(0.1)
    assert th.is_alive()
    h.ctl.answer_confirm(h.confirms[0].call_id, True)
    th.join(2)
    assert box["r"] == {"allow": True}


def test_confirm_timeout_and_kill(h: Harness) -> None:
    h2 = Harness(confirm_max_s=0.2)
    h2.ctl.begin_task("t1")
    assert h2.ctl.handle({"op": "confirm", "tool": "PowerShell", "summary": "x"}) == {"allow": False}

    h.ctl.begin_task("t1")
    th, box = run_async(h.ctl.handle, {"op": "confirm", "tool": "PowerShell", "summary": "x"})
    time.sleep(0.2)
    h.ctl.kill()
    th.join(2)
    assert box["r"] == {"allow": False}


def test_confirm_callback_raises_denies(h: Harness) -> None:
    h.ctl.begin_task("t1")

    def boom(ev):
        raise RuntimeError("ui gone")

    h.on_confirm_hook = boom
    assert h.ctl.handle({"op": "confirm", "tool": "PowerShell", "summary": "x"}) == {"allow": False}


def test_ask_answer_and_none(h: Harness) -> None:
    h.ctl.begin_task("t1")
    h.on_question_hook = lambda ev: h.ctl.answer_question(ev.call_id, "звіт.docx")
    msg = {"op": "ask", "call_id": "a", "question": "Який файл?", "options": ["звіт.docx", 5, ""],
           "allow_text": False}
    assert h.ctl.handle(msg) == {"answer": "звіт.docx"}
    q = h.questions[-1]
    assert q.options == ["звіт.docx"] and q.allow_text is False and q.question == "Який файл?"
    h.on_question_hook = lambda ev: h.ctl.answer_question(ev.call_id, None)
    assert h.ctl.handle(msg) == {"answer": None}
    # no options -> free text must be allowed
    h.on_question_hook = lambda ev: h.ctl.answer_question(ev.call_id, "ок")
    assert h.ctl.handle({"op": "ask", "question": "Що?", "allow_text": False}) == {"answer": "ок"}
    assert h.questions[-1].allow_text is True
    assert h.ctl.handle({"op": "ask", "question": ""}) == {"answer": None}


def test_ask_woken_by_end_task(h: Harness) -> None:
    h.ctl.begin_task("t1")
    th, box = run_async(h.ctl.handle, {"op": "ask", "question": "Що?"})
    time.sleep(0.2)
    h.ctl.end_task()
    th.join(2)
    assert box["r"] == {"answer": None}


def test_tool_done_never_raises(h: Harness) -> None:
    h.ctl.begin_task("t1")
    msg = {"op": "tool_done", "call_id": "c", "tool": "Click", "args": {}, "ok": True, "duration_ms": 5,
           "summary": "Клацаю"}
    assert h.ctl.handle(msg) == {}
    assert h.done[-1]["tool"] == "Click" and h.done[-1]["task_id"] == "t1" and "op" not in h.done[-1]

    def boom(info):
        raise RuntimeError("x")

    h.ctl._on_tool_done = boom
    assert h.ctl.handle(msg) == {}


def test_config_and_unknown_op(h: Harness) -> None:
    cfg = h.ctl.handle({"op": "config"})
    assert cfg["vision"] is False
    assert cfg["windows_mcp_version"] == "0.9.0"
    assert cfg["uvx"] == ["uvx"]
    assert "Click" in cfg["whitelist"]
    assert "error" in h.ctl.handle({"op": "nope"})
    assert "error" in h.ctl.handle({})


def test_cdp_tools_gated_only_when_enabled(h: Harness) -> None:
    h.ctl.begin_task("t1")
    msg = {"op": "gate", "call_id": "c1", "tool": "BrowserClick", "args": {}}
    assert h.ctl.handle(msg) == {"allow": False, "reason": "not_allowed"}
    assert h.ctl.handle({"op": "config"})["cdp"] == {"enabled": False, "port": 9222}
    cfg = Config()
    cfg.cdp.enabled = True
    cfg.cdp.port = 9333
    h.ctl.set_config(cfg)
    assert h.ctl.handle(msg) == {"allow": True, "reason": ""}
    assert h.ctl.handle({"op": "config"})["cdp"] == {"enabled": True, "port": 9333}
    h.pause.on_real_input()
    th, box = run_async(h.ctl.handle, msg)
    th.join(0.3)
    assert th.is_alive()                      # blocked while paused, like any PAUSE tool
    h.pause.resume_now()
    th.join(3)
    assert box["r"] == {"allow": True, "reason": ""}


def test_kill_state_resets_on_begin(h: Harness) -> None:
    h.ctl.kill()
    assert h.pause.state == PauseState.IDLE
    h.ctl.begin_task("t1")
    assert h.pause.state == PauseState.RUNNING
    assert h.ctl.task_id == "t1"


def test_confirm_auto_allowed_when_disabled_in_settings():
    from hotkey_agent.config import Config
    from hotkey_agent.control import AgentControl
    from hotkey_agent.pause import PauseController

    cfg = Config()
    cfg.tools.confirm_destructive = False
    asked = []
    c = AgentControl(cfg, PauseController(4), on_question=asked.append, on_confirm=asked.append,
                     on_tool_done=lambda d: None)
    msg = {"op": "confirm", "call_id": "x", "tool": "PowerShell", "args": {"command": "rm x"}, "summary": "s"}
    assert c.handle(msg) == {"allow": False}      # no task bound
    c.begin_task("t1")
    assert c.handle(msg) == {"allow": True} and asked == []
