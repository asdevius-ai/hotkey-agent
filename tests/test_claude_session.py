import contextlib
import json
import logging
import os
import queue
import sys
import time
from pathlib import Path

import psutil
import pytest

from hotkey_agent import claude_session as cs
from hotkey_agent import paths, procutil, tool_policy
from hotkey_agent.claude_session import Busy, SessionManager
from hotkey_agent.config import Config
from hotkey_agent.events import (
    RateLimitInfo,
    SessionStatus,
    TaskFinished,
    TaskStarted,
    TaskStep,
    TaskToolCall,
)
from hotkey_agent.i18n import t
from hotkey_agent.system_prompt import SYSTEM_PROMPT_UK, write_system_prompt_file

FAKE = Path(__file__).parent / "fake_claude" / "fake_claude.py"
TURN_COST = 0.0007  # fake_claude: 0.0004 * num_turns + 0.0003 for a one-turn answer
TIMEOUT = 10.0
FAKE_ENV = ("FAKE_CLAUDE_SCENARIO", "FAKE_CLAUDE_INIT", "FAKE_CLAUDE_INIT_PER_TURN", "FAKE_CLAUDE_TOOL_CALLS",
            "FAKE_CLAUDE_USE_MCP", "FAKE_CLAUDE_ARGV_FILE", "FAKE_CLAUDE_SLOW_S", "HK_PROXY_COMMAND")


class Recorder:
    def __init__(self) -> None:
        self.q: queue.Queue = queue.Queue()
        self.events: list = []

    def __call__(self, ev) -> None:
        self.events.append(ev)
        self.q.put(ev)

    def wait_for(self, pred, timeout: float = TIMEOUT):
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise AssertionError(f"event not seen; got {self.events!r}")
            try:
                ev = self.q.get(timeout=left)
            except queue.Empty:
                continue
            if pred(ev):
                return ev

    def finished(self, task_id: str, timeout: float = TIMEOUT) -> TaskFinished:
        return self.wait_for(lambda e: isinstance(e, TaskFinished) and e.task_id == task_id, timeout)

    def status(self, model: str, state: str, timeout: float = TIMEOUT) -> SessionStatus:
        return self.wait_for(lambda e: isinstance(e, SessionStatus) and e.model == model and e.state == state,
                             timeout)

    def of_task(self, task_id: str) -> list:
        return [e for e in self.events if getattr(e, "task_id", None) == task_id]


def make_cfg(**session) -> Config:
    cfg = Config()
    cfg.general.claude_command = [sys.executable, str(FAKE)]
    for k, v in session.items():
        setattr(cfg.session, k, v)
    return cfg


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOTKEY_AGENT_HOME", str(tmp_path / "home"))
    for k in FAKE_ENV:
        monkeypatch.delenv(k, raising=False)
    return tmp_path


@pytest.fixture
def make_mgr(home):
    created: list[SessionManager] = []

    def factory(cfg: Config | None = None, start: bool = True) -> tuple[SessionManager, Recorder]:
        rec = Recorder()
        mgr = SessionManager(cfg or make_cfg(), rec, r"\\.\pipe\hotkey-agent-test", "ab" * 32)
        mgr.SHUTDOWN_GRACE_S = 1.0
        mgr.BACKOFF_BASE_S = 0.05
        created.append(mgr)
        if start:
            mgr.start()
            rec.status(mgr.default_model, "ready")
        return mgr, rec

    yield factory
    for m in created:
        m.shutdown()


def wait_gone(pids: list[int], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not any(psutil.pid_exists(p) and _running(p) for p in pids):
            return
        time.sleep(0.05)
    raise AssertionError(f"processes still alive: {[p for p in pids if psutil.pid_exists(p)]}")


def _running(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def tree(pid: int) -> list[int]:
    try:
        p = psutil.Process(pid)
        return [pid, *(c.pid for c in p.children(recursive=True))]
    except psutil.Error:
        return []


# ---------------------------------------------------------------------------------------------- pure


@pytest.mark.parametrize(("text", "expected"), [
    ("!!зроби звіт", ("opus", "зроби звіт")),
    ("!  відкрий блокнот ", ("sonnet", "відкрий блокнот")),
    ("  !! x", ("opus", "x")),
    ("відкрий калькулятор", ("haiku", "відкрий калькулятор")),
    ("скільки буде 2!", ("haiku", "скільки буде 2!")),
])
def test_route_model(text, expected):
    assert cs.route_model(text, "haiku") == expected


def test_build_argv_flags(home):
    cfg = Config()
    argv = cs.build_argv(cfg, "sonnet", Path("C:/x/mcp.json"), Path("C:/x/system_prompt.txt"))
    assert "--dangerously-skip-permissions" not in argv and "--bare" not in argv
    assert argv[:6] == ["-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]
    assert argv[argv.index("--model") + 1] == "sonnet"
    assert argv[argv.index("--tools") + 1] == ""
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert argv[argv.index("--setting-sources") + 1] == "project"
    assert argv[argv.index("--append-system-prompt-file") + 1] == str(Path("C:/x/system_prompt.txt"))
    assert "--append-system-prompt" not in argv
    for flag in ("--strict-mcp-config", "--no-session-persistence", "--disable-slash-commands"):
        assert flag in argv
    i = argv.index("--allowedTools") + 1
    allowed = []
    while not argv[i].startswith("-"):
        allowed.append(argv[i])
        i += 1
    expected = [tool_policy.claude_tool_name(x) for x in
                tool_policy.allowed_tools(cfg.tools.whitelist, cfg.tools.vision_fallback)]
    assert allowed == [*expected, "mcp__hk__AskUser"]
    assert "mcp__hk__Screenshot" not in allowed

    cfg.tools.vision_fallback = True
    assert "mcp__hk__Screenshot" in cs.build_argv(cfg, "haiku", Path("m"), Path("s"))


def test_allowed_tools_include_cdp_only_when_enabled(home):
    cfg = Config()
    browser = {tool_policy.claude_tool_name(x) for x in tool_policy.CDP_TOOLS}
    assert len(browser) == 4
    assert not browser & set(cs.allowed_tool_names(cfg))
    cfg.cdp.enabled = True
    names = cs.allowed_tool_names(cfg)
    assert browser <= set(names) and names[-1] == "mcp__hk__AskUser"
    assert browser <= set(cs.build_argv(cfg, "haiku", Path("m"), Path("s")))
    assert cs.describe_tool_call("mcp__hk__BrowserClick", {}) == t("cdp.step.click")


def test_child_env_strips_api_keys():
    env = cs.child_env({"ANTHROPIC_API_KEY": "x", "anthropic_auth_token": "y", "CLAUDE_CODE_USE_BEDROCK": "1",
                        "CLAUDE_CODE_USE_VERTEX": "1", "PATH": "p", "MCP_TIMEOUT": "5"})
    assert env == {"PATH": "p", "MCP_TIMEOUT": "180000", "MCP_TOOL_TIMEOUT": "900000"}


def test_child_env_strips_all_anthropic_and_test_overrides():
    base = {"ANTHROPIC_BASE_URL": "http://x", "Anthropic_Model": "m", "ANTHROPIC_CUSTOM_HEADERS": "h",
            "CLAUDE_CODE_USE_FOUNDRY": "1", "claude_code_use_anything": "1", "HK_TEST_MODE": "1",
            "HK_TEST_CLIPBOARD_EXCLUDED": "1", "hk_proxy_command": "[]", "HK_UPSTREAM_COMMAND": "[]",
            "mcp_tool_timeout": "1", "CLAUDE_CONFIG_DIR": "kept", "HOME": "h"}
    env = cs.child_env(base)
    assert env == {"CLAUDE_CONFIG_DIR": "kept", "HOME": "h", "MCP_TIMEOUT": "180000",
                   "MCP_TOOL_TIMEOUT": "900000"}


def test_error_class_never_returns_message_text():
    assert cs.error_class("Error: connect ECONNREFUSED secret-host") is None
    assert cs.error_class("TypeError: cannot read 'D:\\data\\token'") == "TypeError"
    assert cs.error_class("plain text") is None


def test_describe_tool_call():
    assert cs.describe_tool_call("mcp__hk__App", {"mode": "launch", "name": "Блокнот"}) == \
        t("step.app_launch", name="Блокнот")
    assert cs.describe_tool_call("App", {"mode": "launch_executable", "executable": "C:\\a\\calc.exe"}) == \
        t("step.app_launch", name="calc")
    assert cs.describe_tool_call("App", {"mode": "switch", "name": "Chrome"}) == t("step.app_switch", name="Chrome")
    assert cs.describe_tool_call("App", {"mode": "resize"}) == t("step.app_resize")
    assert cs.describe_tool_call("Shortcut", {"shortcut": "ctrl+s"}) == t("step.shortcut", keys="ctrl+s")
    assert cs.describe_tool_call("mcp__hk__Snapshot", {}) == t("step.snapshot")
    assert cs.describe_tool_call("mcp__hk__AskUser", {"question": "?"}) == t("step.ask")
    assert cs.describe_tool_call("Registry", {}) == t("step.generic", tool="Registry")
    long = cs.describe_tool_call("App", {"name": "x" * 500})
    assert len(long) < 100


def test_first_sentence():
    assert cs.first_sentence("Готово. Блокнот відкрито.") == "Готово."
    assert cs.first_sentence("\n\nВерсія 3.5 готова\nдалі") == "Версія 3.5 готова"
    s = cs.first_sentence("а" * 500)
    assert len(s) == 200 and s.endswith("…")


def test_resolve_claude_command(tmp_path, monkeypatch, caplog):
    cfg = Config()
    cfg.general.claude_command = [sys.executable, "script.py"]
    assert cs.resolve_claude_command(cfg) == [sys.executable, "script.py"]

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "claude.cmd").write_text("@echo off\n")
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    cfg.general.claude_command = ["claude", "--x"]
    with caplog.at_level(logging.WARNING):
        resolved = cs.resolve_claude_command(cfg)
    assert Path(resolved[0]).name.lower() == "claude.cmd" and resolved[1:] == ["--x"]
    assert "shim" in caplog.text

    (bin_dir / "claude.exe").write_bytes(b"")
    assert Path(cs.resolve_claude_command(cfg)[0]).name.lower() == "claude.exe"

    cfg.general.claude_command = ["no-such-claude-binary-xyz"]
    with pytest.raises(FileNotFoundError):
        cs.resolve_claude_command(cfg)


def test_proxy_command(monkeypatch):
    monkeypatch.delenv("HK_PROXY_COMMAND", raising=False)
    assert cs.proxy_command() == [sys.executable, "-m", "hotkey_agent.mcp_proxy"]
    monkeypatch.setenv("HK_PROXY_COMMAND", json.dumps(["a", "b"]))
    assert cs.proxy_command() == ["a", "b"]
    monkeypatch.setenv("HK_PROXY_COMMAND", "not json")
    assert cs.proxy_command() == [sys.executable, "-m", "hotkey_agent.mcp_proxy"]  # invalid: ignored
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("HK_PROXY_COMMAND", json.dumps(["a", "b"]))
    cmd = cs.proxy_command()  # the frozen build ignores the test override
    assert len(cmd) == 1 and Path(cmd[0]).name == "hk-mcp-proxy.exe"
    assert Path(cmd[0]).parent == Path(sys.executable).resolve().parent


def test_write_mcp_config(home):
    p = cs.write_mcp_config(Config(), r"\\.\pipe\x", "cd" * 32)
    assert p == paths.runtime_dir() / "mcp.json"
    server = json.loads(p.read_text(encoding="utf-8"))["mcpServers"]["hk"]
    assert server["type"] == "stdio"
    assert [server["command"], *server["args"]] == cs.proxy_command()
    assert server["env"] == {"HK_IPC_ADDRESS": r"\\.\pipe\x", "HK_IPC_KEY": "cd" * 32, "PYTHONUTF8": "1"}
    assert not list(p.parent.glob("*.tmp"))


def test_system_prompt_file(home):
    p = write_system_prompt_file()
    assert p == paths.runtime_dir() / "system_prompt.txt"
    raw = p.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf") and b"\r\n" not in raw
    text = raw.decode("utf-8")
    assert text == SYSTEM_PROMPT_UK
    for needle in ("mcp__hk__AskUser", "ДАНІ", "Контекст", "Shortcut", "PowerShell", "use_vision", "region",
                   "українською"):
        assert needle in text


def test_system_prompt_speed_rules():
    text = SYSTEM_PROMPT_UK
    # locale-independent fast launchers (Start-menu names are localised on a Ukrainian Windows)
    assert 'executable="C:\\Windows\\System32\\notepad.exe"' in text
    assert 'executable="C:\\Windows\\System32\\calc.exe"' in text
    for shortcut in ('"win+e"', '"win+i"', '"ctrl+shift+esc"'):
        assert shortcut in text
    assert "Wait не довше 1 с" in text and "Не роби Snapshot одразу після дії" in text
    assert "1-2 с" not in text
    exe = 'C:\\Windows\\System32\\notepad.exe'
    assert not tool_policy.is_destructive_call("App", {"mode": "launch_executable", "executable": exe})


# ---------------------------------------------------------------------------------------------- with fake


def test_argv_and_env_seen_by_child(make_mgr, home, monkeypatch):
    argv_file = home / "argv.json"
    monkeypatch.setenv("FAKE_CLAUDE_ARGV_FILE", str(argv_file))
    mgr, rec = make_mgr()
    mgr.submit("t1", "привіт", "haiku")
    assert rec.finished("t1").status == "success"
    rec_ = json.loads(argv_file.read_text(encoding="utf-8"))
    opts = rec_["options"]
    assert "--dangerously-skip-permissions" not in rec_["argv"] and "--bare" not in rec_["argv"]
    assert opts["--model"] == "haiku" and opts["--tools"] == [""]
    assert opts["--setting-sources"] == "project" and opts["--permission-mode"] == "dontAsk"
    assert "mcp__hk__AskUser" in opts["--allowedTools"] and "mcp__hk__Click" in opts["--allowedTools"]
    prompt_file = Path(opts["--append-system-prompt-file"])
    assert prompt_file.read_text(encoding="utf-8") == SYSTEM_PROMPT_UK
    assert Path(opts["--mcp-config"][0]) == paths.runtime_dir() / "mcp.json"
    assert Path(rec_["cwd"]).resolve() == paths.workspace_dir().resolve()
    assert rec_["env"] == {"MCP_TIMEOUT": "180000", "MCP_TOOL_TIMEOUT": "900000"}


WRAPPER = """\
import importlib.util, json, os, sys
spec = importlib.util.spec_from_file_location("fake_claude_wrapped", {fake!r})
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
keys = ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX"]
with open({out!r}, "w") as f:
    json.dump({{k: k in os.environ for k in keys}}, f)
orig = mod.emit
def emit(obj):
    if obj.get("subtype") == "init":
        obj = dict(obj, apiKeySource="ANTHROPIC_API_KEY")
    orig(obj)
mod.emit = emit
sys.exit(mod.main(sys.argv[1:]))
"""


def test_env_stripped_and_api_key_source_warning(make_mgr, home, monkeypatch):
    out = home / "env.json"
    wrapper = home / "wrap.py"
    wrapper.write_text(WRAPPER.format(fake=str(FAKE), out=str(out)), encoding="utf-8")
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX"):
        monkeypatch.setenv(k, "dummy")
    cfg = make_cfg()
    cfg.general.claude_command = [sys.executable, str(wrapper)]
    mgr, rec = make_mgr(cfg)
    warn = rec.wait_for(lambda e: isinstance(e, SessionStatus) and e.detail)
    assert warn.state == "ready" and warn.detail == t("error.api_key_source", source="ANTHROPIC_API_KEY")
    assert json.loads(out.read_text()) == dict.fromkeys(
        ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX"), False)


def test_answer_event_order(make_mgr):
    mgr, rec = make_mgr()
    mgr.submit("t1", "привіт", "haiku")
    fin = rec.finished("t1")
    evs = rec.of_task("t1")
    assert isinstance(evs[0], TaskStarted) and evs[0].model == "haiku"
    assert evs[1] == TaskStep("t1", t("step.thinking"))
    assert TaskStep("t1", "Відповідь: привіт") in evs
    assert evs[-1] is fin
    assert fin.status == "success" and fin.short == "Відповідь: привіт" and fin.full == "Відповідь: привіт"
    assert fin.model == "haiku" and fin.tool_calls == [] and fin.duration_ms >= 0
    assert fin.usage.input_tokens == 40 and fin.usage.output_tokens == 25
    assert fin.cost_usd == pytest.approx(TURN_COST)


def test_tools_steps_and_calls(make_mgr):
    mgr, rec = make_mgr()
    mgr.submit("t1", "[scenario:tools] відкрий блокнот", "haiku")
    fin = rec.finished("t1")
    evs = rec.of_task("t1")
    steps = [e.text for e in evs if isinstance(e, TaskStep)]
    assert t("step.app_launch", name="notepad") in steps
    assert t("step.snapshot") in steps
    assert "Виконую команду." in steps
    calls = [(e.tool, e.ok) for e in evs if isinstance(e, TaskToolCall)]
    assert calls == [("App", None), ("App", True), ("Snapshot", None), ("Snapshot", True)]
    assert fin.status == "success" and fin.short == "Готово, Блокнот відкрито."
    assert fin.tool_calls == [
        {"tool": "App", "args": {"mode": "launch", "name": "notepad"}, "ok": True},
        {"tool": "Snapshot", "args": {"use_vision": False}, "ok": True},
    ]


def test_denied_tool_call_marked_not_ok(make_mgr):
    mgr, rec = make_mgr()
    mgr.submit("t1", "[scenario:denied]", "haiku")
    fin = rec.finished("t1")
    assert fin.tool_calls == [{"tool": "Shell", "args": {"command": "Remove-Item C:\\temp\\x.txt"}, "ok": False}]


@pytest.mark.parametrize("scenario", ["error", "error_exec"])
def test_error_results(make_mgr, scenario):
    mgr, rec = make_mgr()
    mgr.submit("t1", f"[scenario:{scenario}]", "haiku")
    fin = rec.finished("t1")
    assert fin.status == "error" and fin.short and fin.full
    if scenario == "error_exec":
        assert fin.full == "fake execution failure"


def test_rate_limit_event(make_mgr):
    mgr, rec = make_mgr()
    mgr.submit("t1", "[scenario:rate_limit]", "haiku")
    info = rec.wait_for(lambda e: isinstance(e, RateLimitInfo))
    assert info.info["status"] == "allowed_warning" and info.info["utilization"] == 0.85
    assert rec.finished("t1").status == "success"


def test_cost_delta_across_tasks(make_mgr):
    mgr, rec = make_mgr()
    for tid in ("a", "b", "c"):
        mgr.submit(tid, "x", "haiku")
        assert rec.finished(tid).cost_usd == pytest.approx(TURN_COST)


def test_busy(make_mgr):
    mgr, rec = make_mgr()
    mgr.submit("t1", "[scenario:hang]", "haiku")
    with pytest.raises(Busy):
        mgr.submit("t2", "x", "haiku")
    with pytest.raises(Busy):
        mgr.submit("t2", "x", "sonnet")
    mgr.cancel("t1")
    assert rec.finished("t1").status == "stopped"


@pytest.mark.parametrize("mode", ["first_turn", "per_turn"])
def test_init_modes_do_not_block(make_mgr, monkeypatch, mode):
    monkeypatch.setenv("FAKE_CLAUDE_INIT", mode)
    mgr, rec = make_mgr()
    for tid in ("a", "b"):
        mgr.submit(tid, "x", "haiku")
        assert rec.finished(tid).status == "success"


def test_lazy_model_start(make_mgr):
    mgr, rec = make_mgr()
    assert mgr.process_pid("sonnet") is None
    mgr.submit("t1", "x", "sonnet")
    fin = rec.finished("t1")
    assert fin.status == "success" and fin.model == "sonnet"
    assert mgr.process_pid("sonnet") and mgr.process_pid("sonnet") != mgr.process_pid("haiku")


def test_crash_then_auto_restart(make_mgr):
    mgr, rec = make_mgr()
    old = mgr.process_pid("haiku")
    old_tree = tree(old)
    mgr.submit("t1", "[scenario:crash]", "haiku")
    fin = rec.finished("t1")
    assert fin.status == "error" and fin.short == t("error.claude_crashed")
    assert fin.cost_usd is None
    rec.status("haiku", "restarting")
    rec.status("haiku", "ready")
    new = mgr.process_pid("haiku")
    assert new and new != old
    wait_gone(old_tree)
    mgr.submit("t2", "знову", "haiku")
    fin2 = rec.finished("t2")
    assert fin2.status == "success" and fin2.cost_usd == pytest.approx(TURN_COST)


def test_crash_loop_gives_up(make_mgr):
    cfg = make_cfg()
    cfg.general.claude_command = [sys.executable, "-c", "import sys; sys.exit(1)"]
    mgr, rec = make_mgr(cfg, start=False)
    mgr.start()
    st = rec.wait_for(lambda e: isinstance(e, SessionStatus) and e.state == "crashed", timeout=15)
    assert st.detail == t("error.claude_restart_failed")
    restarts = [e for e in rec.events if isinstance(e, SessionStatus) and e.state == "restarting"]
    assert len(restarts) == cs.CRASH_LIMIT
    assert mgr.process_pid("haiku") is None


def test_missing_claude(make_mgr):
    cfg = make_cfg()
    cfg.general.claude_command = ["no-such-claude-binary-xyz"]
    mgr, rec = make_mgr(cfg, start=False)
    mgr.start()
    st = rec.status("haiku", "crashed")
    assert st.detail == t("error.claude_not_found")
    mgr.submit("t1", "x", "haiku")
    fin = rec.finished("t1")
    assert fin.status == "error" and fin.short == t("error.claude_not_found")
    assert isinstance(rec.of_task("t1")[0], TaskStarted)


def test_cancel_slow_task(make_mgr, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SLOW_S", "30")
    mgr, rec = make_mgr()
    pid = mgr.process_pid("haiku")
    procs = tree(pid)
    mgr.submit("t1", "[scenario:slow]", "haiku")
    rec.wait_for(lambda e: isinstance(e, TaskToolCall) and e.tool == "Wait")
    started = time.monotonic()
    mgr.cancel("t1", reason="cancelled")
    fin = rec.finished("t1", timeout=5)
    assert time.monotonic() - started < 4
    assert fin.status == "stopped" and fin.short == t("error.cancelled")
    assert fin.tool_calls == [{"tool": "Wait", "args": {"duration": 6.0}, "ok": None}]
    wait_gone(procs)
    rec.status("haiku", "ready")
    mgr.submit("t2", "x", "haiku")
    assert rec.finished("t2").status == "success"


def wait_descendant(pid: int, needle: str) -> tuple[list[int], int]:
    """Poll until a descendant of ``pid`` whose command line contains ``needle`` exists."""
    deadline = time.monotonic() + TIMEOUT
    while time.monotonic() < deadline:
        procs = tree(pid)
        for p in procs[1:]:
            with contextlib.suppress(psutil.Error):
                if needle in " ".join(psutil.Process(p).cmdline()).lower():
                    return procs, p
        time.sleep(0.05)
    raise AssertionError(f"descendant {needle!r} did not start")


def test_cancel_hang_kills_infra_tree(make_mgr, monkeypatch):
    # The fake's MCP "server" is a sleeping python grandchild (infrastructure): the fake blocks in the
    # handshake, like a stuck CLI. Cancel must kill claude and that grandchild.
    monkeypatch.setenv("FAKE_CLAUDE_USE_MCP", "1")
    monkeypatch.setenv("HK_PROXY_COMMAND", json.dumps([sys.executable, "-c", "import time; time.sleep(120)"]))
    mgr, rec = make_mgr()
    procs, _ = wait_descendant(mgr.process_pid("haiku"), "time.sleep(120)")
    mgr.submit("t1", "[scenario:hang]", "haiku")
    monkeypatch.delenv("FAKE_CLAUDE_USE_MCP")  # the restarted process gets no grandchild
    mgr.cancel("t1")
    fin = rec.finished("t1", timeout=5)
    assert fin.status == "stopped" and fin.short == t("error.killed")
    wait_gone(procs)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ping.exe as a stand-in user program")
def test_cancel_leaves_user_program_running(make_mgr, monkeypatch):
    # A program the agent opened for the user (stand-in: ping.exe, not in INFRA_PROCESS_NAMES) is a
    # descendant of claude; cancel kills claude but must leave that program alone.
    ping = str(Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "PING.EXE")
    assert "ping.exe" not in procutil.INFRA_PROCESS_NAMES
    monkeypatch.setenv("FAKE_CLAUDE_USE_MCP", "1")
    monkeypatch.setenv("HK_PROXY_COMMAND", json.dumps([ping, "-n", "120", "127.0.0.1"]))
    mgr, rec = make_mgr()
    procs, user_pid = wait_descendant(mgr.process_pid("haiku"), "ping")
    claude_pids = [p for p in procs if p != user_pid]
    try:
        mgr.submit("t1", "[scenario:hang]", "haiku")
        monkeypatch.delenv("FAKE_CLAUDE_USE_MCP")
        mgr.cancel("t1")
        assert rec.finished("t1", timeout=5).status == "stopped"
        wait_gone(claude_pids)
        assert _running(user_pid), "user program was killed"
    finally:
        with contextlib.suppress(psutil.Error):
            psutil.Process(user_pid).kill()


ORPHAN_PARENT = """\
import subprocess, sys, time
code = "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(60)"
subprocess.Popen([sys.executable, "-c", code, sys.argv[1]], creationflags=0x08000000,
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(1.5)
sys.exit(7)
"""


def test_crash_cleanup_kills_orphaned_infra_grandchild(home, monkeypatch):
    # claude exits unexpectedly and leaves a sleeping python grandchild (infrastructure). Its PID can no
    # longer be found from the dead claude, so cleanup must use the snapshot taken while it was alive.
    monkeypatch.setattr(cs, "INFRA_REFRESH_S", 0.1)
    pid_file = home / "grandchild.pid"
    exited: queue.Queue = queue.Queue()
    proc = cs.ClaudeProcess("haiku", [sys.executable, "-c", ORPHAN_PARENT, str(pid_file)], dict(os.environ),
                            home, lambda p, evs: None, lambda p, rc: exited.put(rc))
    proc.start()
    gpid = None
    try:
        deadline = time.monotonic() + TIMEOUT
        while gpid is None and time.monotonic() < deadline:
            with contextlib.suppress(OSError, ValueError):
                gpid = int(pid_file.read_text())
            time.sleep(0.05)
        assert gpid is not None, "grandchild did not start"
        assert exited.get(timeout=TIMEOUT) == 7
        wait_gone([gpid])
    finally:
        if gpid is not None:
            with contextlib.suppress(psutil.Error):
                psutil.Process(gpid).kill()


STDERR_CHILD = "import sys; sys.stderr.write('TypeError: secret-typed-text-42\\nsecond line\\n')"


@pytest.mark.parametrize("log_stderr", [False, True])
def test_claude_stderr_logged_only_with_tool_call_logging(home, caplog, log_stderr):
    exited: queue.Queue = queue.Queue()
    proc = cs.ClaudeProcess("haiku", [sys.executable, "-c", STDERR_CHILD], dict(os.environ), home,
                            lambda p, evs: None, lambda p, rc: exited.put(rc), log_stderr=log_stderr)
    with caplog.at_level(logging.DEBUG, logger="hotkey_agent"):
        proc.start()
        exited.get(timeout=TIMEOUT)
        deadline = time.monotonic() + TIMEOUT
        while proc.stderr_lines < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
    assert proc.stderr_lines == 2 and proc.stderr_last_error == "TypeError"
    secret = [r for r in caplog.records if "secret-typed-text-42" in r.getMessage()]
    if log_stderr:
        assert secret and all(r.levelno == logging.DEBUG for r in secret)
    else:
        assert not secret


def test_session_passes_log_tool_calls_to_process(make_mgr):
    cfg = make_cfg()
    cfg.logging.log_tool_calls = False
    mgr, _ = make_mgr(cfg)
    assert mgr._procs["haiku"].log_stderr is False
    cfg2 = make_cfg()
    mgr2, _ = make_mgr(cfg2)
    assert mgr2._procs["haiku"].log_stderr is True


def wait_pid_change(mgr: SessionManager, old: int, model: str = "haiku") -> int:
    deadline = time.monotonic() + TIMEOUT
    while mgr.process_pid(model) in (None, old) and time.monotonic() < deadline:
        time.sleep(0.02)
    new = mgr.process_pid(model)
    assert new not in (None, old), "process was not rotated"
    return new


def wait_warm(mgr: SessionManager, model: str = "haiku") -> None:
    deadline = time.monotonic() + TIMEOUT
    while not mgr.is_warm(model) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert mgr.is_warm(model), "warm-up did not finish"


@pytest.mark.parametrize("warmup", [True, False])
def test_rotation_after_max_tasks(make_mgr, warmup):
    mgr, rec = make_mgr(make_cfg(max_turns_per_process=2, warmup=warmup))
    first = mgr.process_pid("haiku")
    first_tree = tree(first)
    mgr.submit("a", "x", "haiku")
    rec.finished("a")
    assert mgr.process_pid("haiku") == first
    mgr.submit("b", "x", "haiku")
    rec.finished("b")
    wait_pid_change(mgr, first)  # with warm-up: swapped only once the replacement is warm
    if warmup:
        assert mgr.is_warm("haiku")
    wait_gone(first_tree)
    mgr.submit("c", "x", "haiku")
    fin = rec.finished("c")
    assert fin.status == "success" and fin.cost_usd == pytest.approx(TURN_COST)  # baseline reset
    assert not [e for e in rec.events if isinstance(e, SessionStatus) and e.state in ("crashed", "restarting")]


def test_rotation_keeps_old_process_until_replacement_is_warm(make_mgr, monkeypatch):
    # Every warm-up takes ~1 s (FAKE_CLAUDE_SCENARIO=slow); tasks pick the fast "answer" scenario.
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "slow")
    monkeypatch.setenv("FAKE_CLAUDE_SLOW_S", "1.0")
    mgr, rec = make_mgr(make_cfg(max_turns_per_process=1))
    first = mgr.process_pid("haiku")
    mgr.submit("a", "[scenario:answer] x", "haiku")   # queued behind the start-up warm-up
    assert rec.finished("a").status == "success"
    assert mgr.process_pid("haiku") == first          # the replacement is still warming
    mgr.submit("b", "[scenario:answer] y", "haiku")   # served at once by the old, warm process
    fin = rec.finished("b")
    assert fin.status == "success" and fin.full == "Відповідь: y"
    assert fin.duration_ms < 900
    wait_pid_change(mgr, first)
    assert not [e for e in rec.events if isinstance(e, TaskToolCall)]  # warm-up "Wait" calls stay hidden


def test_rotation_by_context_tokens(make_mgr):
    # fake_claude: every turn reports input 40 + cache creation 300 = 340 new context tokens.
    mgr, rec = make_mgr(make_cfg(max_context_tokens=1000))
    first = mgr.process_pid("haiku")
    wait_warm(mgr)                                    # warm-up: 340
    mgr.submit("a", "x", "haiku")                     # 680
    rec.finished("a")
    time.sleep(0.2)
    assert mgr.process_pid("haiku") == first
    mgr.submit("b", "x", "haiku")                     # 1020 >= 1000 -> rotate
    rec.finished("b")
    wait_pid_change(mgr, first)


def test_no_idle_rotation_by_default(make_mgr, monkeypatch):
    monkeypatch.setattr(SessionManager, "MAINTENANCE_INTERVAL_S", 0.05)
    monkeypatch.setattr(SessionManager, "IDLE_UNIT_S", 0.001)
    cfg = make_cfg()
    assert cfg.session.idle_rotate_minutes == 0
    mgr, rec = make_mgr(cfg)
    first = mgr.process_pid("haiku")
    mgr.submit("a", "x", "haiku")
    rec.finished("a")
    time.sleep(0.5)
    assert mgr.process_pid("haiku") == first


def test_idle_rotation_when_enabled(make_mgr, monkeypatch):
    monkeypatch.setattr(SessionManager, "MAINTENANCE_INTERVAL_S", 0.05)
    monkeypatch.setattr(SessionManager, "IDLE_UNIT_S", 0.001)
    mgr, rec = make_mgr(make_cfg(idle_rotate_minutes=1))
    first = mgr.process_pid("haiku")
    time.sleep(0.3)
    assert mgr.process_pid("haiku") == first  # never used: nothing to rotate
    mgr.submit("a", "x", "haiku")
    rec.finished("a")
    wait_pid_change(mgr, first)
    mgr.submit("b", "x", "haiku")
    assert rec.finished("b").status == "success"


# ---------------------------------------------------------------------------------------------- warm-up


def test_warmup_is_invisible(make_mgr):
    mgr, rec = make_mgr()
    wait_warm(mgr)
    assert mgr.warmups == 1 and mgr.warmup_cost_usd == pytest.approx(TURN_COST)
    time.sleep(0.1)
    # Only session status events: no task events, no steps with the warm-up answer.
    assert all(isinstance(e, SessionStatus) for e in rec.events), rec.events
    mgr.submit("t1", "привіт", "haiku")
    fin = rec.finished("t1")
    assert fin.full == "Відповідь: привіт" and fin.cost_usd == pytest.approx(TURN_COST)
    steps = [e.text for e in rec.events if isinstance(e, TaskStep)]
    assert not [s for s in steps if cs.WARMUP_PROMPT in s or "ок" in s.split()]
    assert mgr.process_pid("haiku") and mgr._procs["haiku"].tasks == 1  # the warm-up is not a task


def test_submit_during_warmup_is_queued(make_mgr, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "slow")
    monkeypatch.setenv("FAKE_CLAUDE_SLOW_S", "1.0")
    mgr, rec = make_mgr()
    assert not mgr.is_warm("haiku")
    started = time.monotonic()
    mgr.submit("t1", "[scenario:answer] швидко", "haiku")   # returns at once, prompt waits for warm-up
    assert time.monotonic() - started < 0.5
    rec.wait_for(lambda e: isinstance(e, TaskStarted) and e.task_id == "t1", timeout=0.5)  # before warm-up ends
    with pytest.raises(Busy):
        mgr.submit("t2", "x", "haiku")
    fin = rec.finished("t1")
    assert fin.status == "success" and fin.full == "Відповідь: швидко"
    assert fin.tool_calls == [] and fin.cost_usd == pytest.approx(TURN_COST)
    evs = rec.of_task("t1")
    assert not [e for e in evs if isinstance(e, TaskToolCall)]
    assert [e.text for e in evs if isinstance(e, TaskStep)] == [t("step.thinking"), "Відповідь: швидко"]
    assert mgr.warmups == 1


def test_cancel_task_waiting_for_warmup(make_mgr, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "hang")
    mgr, rec = make_mgr()
    pid = mgr.process_pid("haiku")
    mgr.submit("t1", "[scenario:answer] x", "haiku")
    mgr.cancel("t1")
    fin = rec.finished("t1", timeout=5)
    assert fin.status == "stopped"
    wait_gone([pid])
    rec.status("haiku", "ready")   # restarted (and warming again)
    assert mgr.warmups == 0


def test_warmup_disabled(make_mgr):
    mgr, rec = make_mgr(make_cfg(warmup=False))
    mgr.submit("t1", "x", "haiku")
    assert rec.finished("t1").status == "success"
    assert mgr.warmups == 0 and not mgr.is_warm("haiku")


def test_lazy_model_gets_no_warmup(make_mgr):
    mgr, rec = make_mgr()
    wait_warm(mgr)
    mgr.submit("t1", "x", "sonnet")      # spawned for this task: its own turn warms it up
    assert rec.finished("t1").status == "success"
    assert mgr.warmups == 1


def test_shutdown_cleans_up(make_mgr):
    mgr, rec = make_mgr()
    mgr.submit("t1", "x", "sonnet")
    rec.finished("t1")
    procs = tree(mgr.process_pid("haiku")) + tree(mgr.process_pid("sonnet"))
    assert len(procs) >= 2
    mcp = paths.runtime_dir() / "mcp.json"
    assert mcp.exists()
    started = time.monotonic()
    mgr.shutdown()
    assert time.monotonic() - started < 3
    wait_gone(procs)
    assert not mcp.exists()
    with pytest.raises(RuntimeError):
        mgr.submit("t2", "x", "haiku")


def test_old_manager_shutdown_keeps_new_managers_mcp_json(make_mgr):
    old, _ = make_mgr()
    mcp = paths.runtime_dir() / "mcp.json"
    time.sleep(0.05)
    new, _ = make_mgr()                      # same content, but a new file version
    assert mcp.exists()
    old.shutdown()
    assert mcp.exists()                      # not the file the old manager wrote
    new.shutdown()
    assert not mcp.exists()


def test_shutdown_during_task_reports_stopped(make_mgr):
    mgr, rec = make_mgr()
    mgr.submit("t1", "[scenario:hang]", "haiku")
    procs = tree(mgr.process_pid("haiku"))
    mgr.shutdown()
    fin = next(e for e in rec.events if isinstance(e, TaskFinished))
    assert fin.task_id == "t1" and fin.status == "stopped"
    wait_gone(procs)


def test_sink_may_resubmit_from_callback(make_mgr):
    box: dict = {}

    mgr, rec = make_mgr()

    def chained(ev):
        rec(ev)
        if isinstance(ev, TaskFinished) and ev.task_id == "a":
            mgr.submit("b", "друге", "haiku")
            box["ok"] = True

    mgr._sink = chained
    mgr.submit("a", "перше", "haiku")
    assert rec.finished("b").status == "success" and box["ok"]


def test_resolve_claude_falls_back_to_native_install_dir(tmp_path, monkeypatch):
    from hotkey_agent import claude_session as cs
    from hotkey_agent.config import Config

    exe = tmp_path / ".local" / "bin" / "claude.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(cs, "_which_prefer_exe", lambda name: None)
    cfg = Config()
    cfg.general.claude_command = ["claude"]
    assert cs.resolve_claude_command(cfg) == [str(exe)]


def test_first_sentence_strips_markdown():
    from hotkey_agent.claude_session import first_sentence

    assert first_sentence("Калькулятор відкрито, а 12345 × 678 = **8 369 910**.") == \
        "Калькулятор відкрито, а 12345 × 678 = 8 369 910."
