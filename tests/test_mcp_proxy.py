"""MCP proxy tests: the proxy runs as a real subprocess against tests/fake_windows_mcp.py, with a real
IpcServer + AgentControl in the test process. Never starts uvx / windows-mcp, never touches the desktop."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil
import pytest

from hotkey_agent.config import Config
from hotkey_agent.control import AgentControl
from hotkey_agent.events import TaskConfirm, TaskQuestion
from hotkey_agent.i18n import t
from hotkey_agent.ipc import IpcServer
from hotkey_agent.mcp_proxy import proxy as px
from hotkey_agent.mcp_proxy.upstream import upstream_env
from hotkey_agent.pause import PauseController

TESTS = Path(__file__).resolve().parent
FAKE_UPSTREAM = TESTS / "fake_windows_mcp.py"
FAKE_CLAUDE = TESTS / "fake_claude" / "fake_claude.py"
NO_WINDOW = 0x08000000


# ---- app side -------------------------------------------------------------------------------------


class App:
    def __init__(self) -> None:
        self.pause = PauseController(30.0)
        self.confirm_answer: bool | None = True
        self.question_answer: str | None = "так"
        self.confirms: list[TaskConfirm] = []
        self.questions: list[TaskQuestion] = []
        self.done: list[dict] = []
        self.ctl = AgentControl(Config(), self.pause, self._on_question, self._on_confirm, self.done.append,
                                gate_max_s=20, confirm_max_s=5, ask_max_s=5)
        self.server = IpcServer(self.ctl.handle)
        self.server.start()

    def _on_confirm(self, ev: TaskConfirm) -> None:
        self.confirms.append(ev)
        if self.confirm_answer is not None:
            self.ctl.answer_confirm(ev.call_id, self.confirm_answer)

    def _on_question(self, ev: TaskQuestion) -> None:
        self.questions.append(ev)
        self.ctl.answer_question(ev.call_id, self.question_answer)

    def close(self) -> None:
        self.ctl.kill()
        self.server.stop()


@pytest.fixture
def app():
    a = App()
    yield a
    a.close()


# ---- minimal JSON-RPC client ------------------------------------------------------------------------


class Rpc:
    def __init__(self, proc: subprocess.Popen) -> None:
        self.proc = proc
        self._cond = threading.Condition()
        self.responses: dict = {}
        self.notifications: list[dict] = []
        self.garbage: list[bytes] = []
        self._next = 0
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            try:
                msg = json.loads(line.decode("utf-8"))
            except ValueError:
                self.garbage.append(line)
                continue
            with self._cond:
                if "id" in msg and "method" not in msg:
                    self.responses[msg["id"]] = msg
                else:
                    self.notifications.append(msg)
                self._cond.notify_all()

    def send(self, msg: dict | bytes) -> None:
        assert self.proc.stdin is not None
        data = msg if isinstance(msg, bytes) else (json.dumps(msg, ensure_ascii=False) + "\n").encode()
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def start(self, method: str, params: dict | None = None):
        self._next += 1
        rid = f"r{self._next}"
        self.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        return rid

    def wait(self, rid, timeout: float = 15.0) -> dict | None:
        end = time.monotonic() + timeout
        with self._cond:
            while rid not in self.responses:
                left = end - time.monotonic()
                if left <= 0:
                    return None
                self._cond.wait(left)
            return self.responses[rid]

    def request(self, method: str, params: dict | None = None, timeout: float = 15.0) -> dict:
        msg = self.wait(self.start(method, params), timeout)
        assert msg is not None, f"no response to {method}"
        return msg

    def call(self, name: str, args: dict, timeout: float = 15.0) -> dict:
        msg = self.request("tools/call", {"name": name, "arguments": args}, timeout)
        assert "result" in msg, msg
        return msg["result"]

    def close(self) -> int:
        if self.proc.stdin:
            with contextlib.suppress(OSError):
                self.proc.stdin.close()
        try:
            return self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(5)
            raise


def text_of(result: dict) -> str:
    return "\n".join(b.get("text", "") for b in result.get("content", []) if b.get("type") == "text")


def echo(result: dict) -> dict:
    assert result.get("isError") is False, result
    return json.loads(text_of(result))


def proxy_env(app: App | None, tmp_path: Path, **extra: str) -> dict[str, str]:
    env = dict(os.environ)
    env.update({
        "HOTKEY_AGENT_HOME": str(tmp_path / "home"),
        "HK_TEST_MODE": "1",
        "HK_UPSTREAM_COMMAND": json.dumps([sys.executable, str(FAKE_UPSTREAM)]),
        "HK_TEST_CLIPBOARD_EXCLUDED": "0",
        "FAKE_WMCP_LOG": str(tmp_path / "upstream.log"),
        "HK_IPC_ADDRESS": app.server.address if app else r"\\.\pipe\hotkey-agent-none-0",
        "HK_IPC_KEY": app.server.authkey_hex if app else "00" * 32,
        "PYTHONIOENCODING": "utf-8",
    })
    env.update(extra)
    return env


@pytest.fixture
def spawn(tmp_path):
    rpcs: list[Rpc] = []

    def make(app: App | None, initialize: bool = True, **extra: str) -> Rpc:
        proc = subprocess.Popen([sys.executable, "-m", "hotkey_agent.mcp_proxy"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env=proxy_env(app, tmp_path, **extra), creationflags=NO_WINDOW)
        rpc = Rpc(proc)
        rpcs.append(rpc)
        if initialize:
            init = rpc.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {"roots": {}},
                                              "clientInfo": {"name": "test", "version": "0"}})
            assert "result" in init, init
            rpc.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            rpc.init_result = init["result"]
        return rpc

    yield make
    for rpc in rpcs:
        with contextlib.suppress(Exception):
            rpc.close()
        assert rpc.garbage == [], "proxy wrote non-JSON to stdout"


def upstream_calls(tmp_path: Path) -> list[dict]:
    path = tmp_path / "upstream.log"
    if not path.exists():
        return []
    msgs = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [m for m in msgs if m.get("method") == "tools/call"]


# ---- pure helpers -----------------------------------------------------------------------------------


def test_build_upstream_argv() -> None:
    argv = px.build_upstream_argv(["uvx-does-not-exist"], "0.9.0", ["Click", "Type"])
    assert argv == ["uvx-does-not-exist", "--python", "3.14", "--from", "windows-mcp==0.9.0", "windows-mcp",
                    "serve", "--no-control", "--tools", "Click,Type"]


def test_upstream_env_strips_ipc_secret() -> None:
    env = upstream_env({"HK_IPC_KEY": "secret", "HK_IPC_ADDRESS": "x", "PATH": "p"})
    assert "HK_IPC_KEY" not in env and "HK_IPC_ADDRESS" not in env
    assert env["ANONYMIZED_TELEMETRY"] == "false" and env["PATH"] == "p"


def test_parse_remote_config_validates() -> None:
    good = {"whitelist": ["Click"], "vision": False, "windows_mcp_version": "0.9.0", "uvx": ["uvx"]}
    assert px.parse_remote_config(good)["version"] == "0.9.0"
    assert px.parse_remote_config({**good, "windows_mcp_version": "0.9.0 --with evil"}) is None
    assert px.parse_remote_config({**good, "uvx": []}) is None
    assert px.parse_remote_config({**good, "whitelist": "Click"}) is None


def test_confirm_summary_has_full_command() -> None:
    cmd = "Remove-Item C:\\temp\\x.txt -Recurse; " + "x" * 500
    s = px.confirm_summary("PowerShell", {"command": cmd})
    assert s.startswith("PowerShell: ") and cmd in s
    assert px.confirm_summary("Process", {"mode": "kill", "name": "notepad"}).startswith("Process: ")


# ---- proxy subprocess -------------------------------------------------------------------------------


def test_initialize_and_tools_list(app: App, spawn) -> None:
    rpc = spawn(app)
    init = rpc.init_result
    assert init["serverInfo"]["name"] == "hk"
    assert set(init["capabilities"]) == {"tools"}  # resources/prompts of the upstream are not proxied
    assert init["protocolVersion"] == "2025-06-18"
    tools = rpc.request("tools/list")["result"]["tools"]
    names = {tool["name"] for tool in tools}
    assert names == {"Click", "Type", "PowerShell", "Snapshot", "Clipboard", "Process", "AskUser"}
    ask = next(tool for tool in tools if tool["name"] == "AskUser")
    assert ask["inputSchema"]["required"] == ["question"]
    assert set(ask["inputSchema"]["properties"]) == {"question", "options", "allow_text"}
    assert rpc.request("ping")["result"] == {}
    assert rpc.request("resources/list")["error"]["code"] == -32601


def test_not_allowed_tool_is_error(app: App, spawn, tmp_path) -> None:
    app.ctl.begin_task("t1")
    rpc = spawn(app)
    for name in ("Screenshot", "Registry", "Shell"):
        res = rpc.call(name, {})
        assert res["isError"] is True
        assert text_of(res) == t("error.tool_denied", tool=name)
    assert upstream_calls(tmp_path) == []


def test_allowed_call_forwarded_and_tool_done(app: App, spawn) -> None:
    app.ctl.begin_task("t1")
    rpc = spawn(app)
    body = echo(rpc.call("Click", {"loc": [10, 20], "button": "left"}))
    assert body == {"tool": "Click", "args": {"loc": [10, 20], "button": "left"}, "pid": body["pid"]}
    for _ in range(100):
        if app.done:
            break
        time.sleep(0.02)
    assert app.done and app.done[0]["tool"] == "Click" and app.done[0]["ok"] is True
    assert app.done[0]["task_id"] == "t1" and app.done[0]["summary"] == t("step.click")


def test_no_task_denies_gated_tools(app: App, spawn) -> None:
    rpc = spawn(app)
    res = rpc.call("Click", {"loc": [1, 1]})
    assert res["isError"] is True and "Немає активного завдання" in text_of(res)
    assert echo(rpc.call("Snapshot", {}))["tool"] == "Snapshot"  # not a PAUSE tool


def test_gate_blocks_while_paused_and_proceeds_after_resume(app: App, spawn, tmp_path) -> None:
    app.ctl.begin_task("t1")
    rpc = spawn(app)
    app.pause.on_real_input()
    rid = rpc.start("tools/call", {"name": "Type", "arguments": {"text": "привіт"}})
    assert rpc.wait(rid, 0.8) is None
    # other (non-gated) calls still run concurrently
    assert echo(rpc.call("Snapshot", {}))["tool"] == "Snapshot"
    assert [c["params"]["name"] for c in upstream_calls(tmp_path)] == ["Snapshot"]
    app.pause.resume_now()
    msg = rpc.wait(rid, 5)
    assert msg is not None
    assert echo(msg["result"])["args"] == {"text": "привіт"}


def test_kill_and_cancel_deny(app: App, spawn, tmp_path) -> None:
    app.ctl.begin_task("t1")
    rpc = spawn(app)
    app.pause.on_real_input()
    rid = rpc.start("tools/call", {"name": "Click", "arguments": {}})
    assert rpc.wait(rid, 0.5) is None
    app.ctl.kill()
    res = rpc.wait(rid, 5)["result"]
    assert res["isError"] is True and "аварійною клавішею" in text_of(res)
    app.ctl.begin_task("t2")
    app.pause.cancel()
    res = rpc.call("Click", {})
    assert res["isError"] is True and "Скасовано" in text_of(res)
    assert upstream_calls(tmp_path) == []


def test_destructive_powershell_confirm(app: App, spawn, tmp_path) -> None:
    app.ctl.begin_task("t1")
    rpc = spawn(app)
    cmd = "Remove-Item C:\\temp\\x.txt"
    app.confirm_answer = True
    assert echo(rpc.call("PowerShell", {"command": cmd}))["args"] == {"command": cmd}
    assert len(app.confirms) == 1
    assert app.confirms[0].tool == "PowerShell" and cmd in app.confirms[0].summary
    app.confirm_answer = False
    res = rpc.call("PowerShell", {"command": cmd})
    assert res["isError"] is True and "не підтверджено" in text_of(res)
    assert len(upstream_calls(tmp_path)) == 1
    # read-only command: no confirmation
    assert echo(rpc.call("PowerShell", {"command": "Get-Date"}))["tool"] == "PowerShell"
    assert len(app.confirms) == 2


def test_snapshot_vision_forced_off_and_save_path_stripped(app: App, spawn) -> None:
    rpc = spawn(app)
    body = echo(rpc.call("Snapshot", {"use_vision": True, "save_path": "C:\\x.png", "use_dom": True}))
    assert body["args"] == {"use_vision": False, "use_dom": True}


def test_clipboard_read_excluded(app: App, spawn, tmp_path) -> None:
    app.ctl.begin_task("t1")
    rpc = spawn(app, HK_TEST_CLIPBOARD_EXCLUDED="1")
    res = rpc.call("Clipboard", {"mode": "get"})
    assert res["isError"] is False
    assert text_of(res) == "Вміст буфера приховано (позначено як конфіденційний)"
    assert upstream_calls(tmp_path) == []
    assert echo(rpc.call("Clipboard", {"mode": "set", "text": "x"}))["args"]["mode"] == "set"


def test_clipboard_read_not_excluded(app: App, spawn) -> None:
    app.ctl.begin_task("t1")
    rpc = spawn(app, HK_TEST_CLIPBOARD_EXCLUDED="0")
    assert echo(rpc.call("Clipboard", {"mode": "get"}))["tool"] == "Clipboard"


def test_ipc_down_denies(app: App, spawn, tmp_path) -> None:
    app.ctl.begin_task("t1")
    rpc = spawn(app)
    app.server.stop()
    res = rpc.call("Click", {})
    assert res["isError"] is True and "Немає зв'язку" in text_of(res)
    assert rpc.call("AskUser", {"question": "Що?"})["isError"] is True
    assert upstream_calls(tmp_path) == []


def test_ipc_unreachable_from_start_runs_degraded(spawn, tmp_path) -> None:
    rpc = spawn(None)
    assert rpc.init_result["serverInfo"]["name"] == "hk"
    tools = rpc.request("tools/list")["result"]["tools"]
    assert [tool["name"] for tool in tools] == ["AskUser"]
    assert rpc.call("Snapshot", {})["isError"] is True
    assert not (tmp_path / "upstream.log").exists()


def test_upstream_crash_restarts_once(app: App, spawn) -> None:
    app.ctl.begin_task("t1")
    rpc = spawn(app, FAKE_WMCP_CRASH_TOOL="Process")
    pid1 = echo(rpc.call("Type", {"text": "a"}))["pid"]
    res = rpc.call("Process", {"mode": "list"})
    assert res["isError"] is True and "аварійно" in text_of(res)
    pid2 = echo(rpc.call("Type", {"text": "b"}))["pid"]
    assert pid2 != pid1
    assert not psutil.pid_exists(pid1) or psutil.Process(pid1).status() == psutil.STATUS_ZOMBIE
    assert rpc.call("Process", {"mode": "list"})["isError"] is True
    res = rpc.call("Type", {"text": "c"})
    assert res["isError"] is True and text_of(res) == t("error.windows_mcp_failed")
    tools = rpc.request("tools/list")["result"]["tools"]
    assert [tool["name"] for tool in tools] == ["AskUser"]


def test_upstream_error_and_server_requests(app: App, spawn) -> None:
    app.ctl.begin_task("t1")
    rpc = spawn(app, FAKE_WMCP_ERROR_TOOL="Type", FAKE_WMCP_SERVER_REQ="1")
    res = rpc.call("Type", {"text": "x"})
    assert res["isError"] is True and "fake failure" in text_of(res)
    body = echo(rpc.call("Click", {}))
    assert body["client_replies"] == {"ping": {}, "roots/list": {"roots": []}}


def test_ask_user(app: App, spawn) -> None:
    app.ctl.begin_task("t1")
    rpc = spawn(app)
    app.question_answer = "звіт.docx"
    res = rpc.call("AskUser", {"question": "Який файл?", "options": ["звіт.docx", "нотатки.txt"]})
    assert res == {"content": [{"type": "text", "text": "звіт.docx"}], "isError": False}
    q = app.questions[-1]
    assert q.options == ["звіт.docx", "нотатки.txt"] and q.allow_text is False
    app.question_answer = None
    res = rpc.call("AskUser", {"question": "Що?"})
    assert res["isError"] is True and text_of(res) == "Користувач не відповів"
    assert app.questions[-1].allow_text is True
    assert rpc.call("AskUser", {})["isError"] is True


def test_bad_input_lines(app: App, spawn) -> None:
    rpc = spawn(app)
    rpc.send(b"this is not json\n")
    rpc.send(b"[1, 2]\n")
    rpc.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": "zzz"}})
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and None not in rpc.responses:
        time.sleep(0.02)
    assert rpc.responses[None]["error"]["code"] in (-32700, -32600)
    assert rpc.request("ping")["result"] == {}
    res = rpc.request("tools/call", {"name": "Click", "arguments": "oops"})["result"]
    assert res["isError"] is True
    assert rpc.request("no/such/method")["error"]["code"] == -32601


def test_stdin_eof_shuts_down_and_kills_upstream(app: App, spawn) -> None:
    rpc = spawn(app)
    pid = echo(rpc.call("Snapshot", {}))["pid"]
    assert psutil.pid_exists(pid)
    t0 = time.monotonic()
    assert rpc.close() == 0
    assert time.monotonic() - t0 < 8
    for _ in range(50):
        if not psutil.pid_exists(pid):
            break
        time.sleep(0.05)
    assert not psutil.pid_exists(pid)


def test_end_to_end_with_fake_claude(app: App, tmp_path) -> None:
    app.ctl.begin_task("t1")
    env = proxy_env(app, tmp_path)
    mcp = {"mcpServers": {"hk": {"type": "stdio", "command": sys.executable,
                                 "args": ["-m", "hotkey_agent.mcp_proxy"],
                                 "env": {k: env[k] for k in (
                                     "HK_IPC_ADDRESS", "HK_IPC_KEY", "HK_TEST_MODE", "HK_UPSTREAM_COMMAND",
                                     "HK_TEST_CLIPBOARD_EXCLUDED", "HOTKEY_AGENT_HOME", "FAKE_WMCP_LOG")}}}}
    mcp_path = tmp_path / "mcp.json"
    mcp_path.write_text(json.dumps(mcp), encoding="utf-8")
    calls = [{"name": "Click", "arguments": {"loc": [5, 6]}},
             {"name": "Snapshot", "arguments": {"use_vision": True}}]
    cenv = dict(os.environ)
    cenv.update({"FAKE_CLAUDE_USE_MCP": "1", "FAKE_CLAUDE_SCENARIO": "tools",
                 "FAKE_CLAUDE_TOOL_CALLS": json.dumps(calls), "PYTHONIOENCODING": "utf-8"})
    argv = [sys.executable, str(FAKE_CLAUDE), "-p", "--input-format", "stream-json", "--output-format",
            "stream-json", "--verbose", "--model", "haiku", "--strict-mcp-config", "--mcp-config",
            str(mcp_path), "--allowedTools", "mcp__hk__Click", "mcp__hk__Snapshot",
            "--permission-mode", "dontAsk"]
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            env=cenv, creationflags=NO_WINDOW)
    try:
        line = {"type": "user", "message": {"role": "user", "content": "зроби"}, "parent_tool_use_id": None}
        out, _ = proc.communicate((json.dumps(line, ensure_ascii=False) + "\n").encode("utf-8"), timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
    events = [json.loads(x) for x in out.decode("utf-8").splitlines() if x.strip()]
    init = next(e for e in events if e.get("type") == "system" and e.get("subtype") == "init")
    assert "mcp__hk__AskUser" in init["tools"] and "mcp__hk__Click" in init["tools"]
    assert "mcp__hk__Screenshot" not in init["tools"]
    results = [b for e in events if e.get("type") == "user"
               for b in e["message"]["content"] if b.get("type") == "tool_result"]
    assert len(results) == 2
    click = json.loads(results[0]["content"])
    assert click["tool"] == "Click" and click["args"] == {"loc": [5, 6]}
    snap = json.loads(results[1]["content"])
    assert snap["args"] == {"use_vision": False}
    assert not any(r.get("is_error") for r in results)
    assert events[-1]["type"] == "result" and events[-1]["is_error"] is False
