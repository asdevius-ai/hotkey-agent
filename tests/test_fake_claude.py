import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hotkey_agent.stream_protocol import (
    AssistantText,
    RateLimit,
    ResultEvent,
    StreamDecoder,
    SystemInit,
    ToolResult,
    ToolUse,
    UnknownEvent,
    encode_user_message,
)

FAKE = Path(__file__).parent / "fake_claude" / "fake_claude.py"
ARGV = [
    "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
    "--model", "haiku", "--tools", "", "--strict-mcp-config", "--mcp-config", "mcp.json",
    "--allowedTools", "mcp__hk__App", "mcp__hk__Snapshot", "mcp__hk__AskUser",
    "--permission-mode", "dontAsk", "--append-system-prompt-file", "system_prompt.txt",
    "--setting-sources", "project", "--no-session-persistence", "--disable-slash-commands",
]


def run_fake(messages: list[str], env: dict[str, str] | None = None, argv: list[str] | None = None,
             timeout: float = 30) -> tuple[int, list, bytes]:
    full_env = {**os.environ, **(env or {})}
    stdin = "".join(encode_user_message(m) for m in messages).encode("utf-8")
    proc = subprocess.run([sys.executable, str(FAKE), *(ARGV if argv is None else argv)], input=stdin,
                          capture_output=True, env=full_env, timeout=timeout)
    dec = StreamDecoder()
    evs = dec.feed(proc.stdout) + dec.flush()
    return proc.returncode, evs, proc.stdout


def kinds(evs: list) -> list[type]:
    return [type(e) for e in evs]


def test_answer_default_with_cyrillic_and_lf_only() -> None:
    code, evs, raw = run_fake(["Привіт, як справи?"])
    assert code == 0
    assert b"\r\n" not in raw
    assert kinds(evs) == [SystemInit, AssistantText, ResultEvent]
    init, text, res = evs
    assert init.model == "claude-haiku"
    assert init.mcp_servers == [{"name": "hk", "status": "connected"}]
    assert init.tools == ["mcp__hk__App", "mcp__hk__Snapshot", "mcp__hk__AskUser"]
    assert text.text == "Відповідь: Привіт, як справи?" and text.parent is None
    assert res.result == text.text and not res.is_error and res.subtype == "success"
    assert res.session_id == init.session_id
    assert res.num_turns == 1 and res.total_cost_usd and res.usage.output_tokens > 0
    assert "claude-haiku" in res.model_usage


def test_two_turns_cost_is_cumulative() -> None:
    code, evs, _ = run_fake(["один", "[scenario:answer] два"])
    assert code == 0
    results = [e for e in evs if isinstance(e, ResultEvent)]
    assert [r.result for r in results] == ["Відповідь: один", "Відповідь: два"]
    assert results[1].total_cost_usd > results[0].total_cost_usd
    assert sum(isinstance(e, SystemInit) for e in evs) == 1


def test_init_per_turn_option() -> None:
    _, evs, _ = run_fake(["a", "b"], env={"FAKE_CLAUDE_INIT_PER_TURN": "1"})
    assert sum(isinstance(e, SystemInit) for e in evs) == 3


def test_tools_scenario() -> None:
    code, evs, _ = run_fake(["[scenario:tools] відкрий блокнот"])
    assert code == 0
    assert kinds(evs) == [SystemInit, AssistantText, ToolUse, ToolResult, ToolUse, ToolResult,
                          AssistantText, ResultEvent]
    uses = [e for e in evs if isinstance(e, ToolUse)]
    results = [e for e in evs if isinstance(e, ToolResult)]
    assert [u.name for u in uses] == ["mcp__hk__App", "mcp__hk__Snapshot"]
    assert uses[0].input == {"mode": "launch", "name": "notepad"}
    assert [r.tool_use_id for r in results] == [u.id for u in uses]
    assert not any(r.is_error for r in results)
    assert evs[-1].num_turns == 3


def test_tools_scenario_custom_calls_via_env() -> None:
    calls = [{"name": "Click", "arguments": {"loc": [1, 2]}}]
    _, evs, _ = run_fake(["x"], env={"FAKE_CLAUDE_SCENARIO": "tools", "FAKE_CLAUDE_TOOL_CALLS": json.dumps(calls)})
    [use] = [e for e in evs if isinstance(e, ToolUse)]
    assert use.name == "mcp__hk__Click" and use.input == {"loc": [1, 2]}


def test_question_scenario() -> None:
    _, evs, _ = run_fake(["[scenario:question] відкрий файл"])
    [use] = [e for e in evs if isinstance(e, ToolUse)]
    assert use.name == "mcp__hk__AskUser"
    assert use.input["question"] and use.input["options"] and use.input["allow_text"] is True
    [res] = [e for e in evs if isinstance(e, ToolResult)]
    assert res.content == "звіт.docx"
    assert evs[-1].result == "Відкриваю звіт.docx."


def test_error_scenarios() -> None:
    _, evs, _ = run_fake(["[scenario:error] x", "[scenario:error_exec] y"])
    results = [e for e in evs if isinstance(e, ResultEvent)]
    assert results[0].is_error and results[0].subtype == "success" and "API Error" in results[0].result
    assert results[1].is_error and results[1].subtype == "error_during_execution"
    assert results[1].result == "fake execution failure"


def test_crash_scenario_exit_code_and_partial_line() -> None:
    code, evs, raw = run_fake(["[scenario:crash] x", "never processed"])
    assert code == 3
    assert not raw.endswith(b"\n")
    assert kinds(evs) == [SystemInit, AssistantText, UnknownEvent]
    assert not any(isinstance(e, ResultEvent) for e in evs)


def test_slow_scenario_emits_steps_over_time() -> None:
    t0 = time.monotonic()
    code, evs, _ = run_fake(["[scenario:slow] x"], env={"FAKE_CLAUDE_SLOW_S": "0.5"})
    assert time.monotonic() - t0 >= 0.45
    assert code == 0
    assert sum(isinstance(e, ToolUse) for e in evs) == 5
    assert sum(isinstance(e, ToolResult) for e in evs) == 5
    assert isinstance(evs[-1], ResultEvent) and not evs[-1].is_error


def test_slow_scenario_streams_incrementally() -> None:
    env = {**os.environ, "FAKE_CLAUDE_SCENARIO": "slow", "FAKE_CLAUDE_SLOW_S": "3"}
    proc = subprocess.Popen([sys.executable, str(FAKE), *ARGV], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            env=env)
    try:
        assert proc.stdin and proc.stdout
        proc.stdin.write(encode_user_message("x").encode("utf-8"))
        proc.stdin.flush()
        dec = StreamDecoder()
        seen: list = []
        while not any(isinstance(e, ToolUse) for e in seen):
            chunk = proc.stdout.readline()
            assert chunk, "fake_claude closed stdout early"
            seen += dec.feed(chunk)
        assert proc.poll() is None  # first step arrived while the turn is still running
    finally:
        proc.kill()
        proc.wait(10)


@pytest.mark.parametrize(("status", "is_error"), [("allowed_warning", False), ("rejected", True)])
def test_rate_limit_scenario(status: str, is_error: bool) -> None:
    _, evs, _ = run_fake(["[scenario:rate_limit] x"], env={"FAKE_CLAUDE_RATE_LIMIT_STATUS": status})
    assert kinds(evs) == [SystemInit, RateLimit, AssistantText, ResultEvent]
    info = evs[1].info
    assert info["status"] == status and info["rateLimitType"] == "five_hour"
    assert isinstance(info["resetsAt"], int) and 0 <= info["utilization"] <= 1
    assert evs[-1].is_error is is_error


def test_hang_scenario_never_answers_and_can_be_killed() -> None:
    env = {**os.environ, "FAKE_CLAUDE_SCENARIO": "hang"}
    proc = subprocess.Popen([sys.executable, str(FAKE), *ARGV], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            env=env)
    try:
        assert proc.stdin and proc.stdout
        first = proc.stdout.readline()
        assert isinstance(StreamDecoder().feed(first)[0], SystemInit)
        proc.stdin.write(encode_user_message("x").encode("utf-8"))
        proc.stdin.close()  # even EOF does not end a hung turn
        time.sleep(0.5)
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait(10)
    assert proc.stdout.read() == b""


def test_stdin_eof_without_messages_exits_cleanly() -> None:
    code, evs, _ = run_fake([])
    assert code == 0
    assert kinds(evs) == [SystemInit]


def test_garbage_stdin_is_ignored() -> None:
    proc = subprocess.run([sys.executable, str(FAKE), *ARGV],
                          input=b"not json\n" + encode_user_message("ок").encode("utf-8"),
                          capture_output=True, timeout=30)
    assert proc.returncode == 0
    evs = StreamDecoder().feed(proc.stdout)
    assert kinds(evs) == [SystemInit, AssistantText, ResultEvent]


def test_argv_file_records_argv_options_and_env(tmp_path: Path) -> None:
    argv_file = tmp_path / "argv.json"
    code, _, _ = run_fake([], env={"FAKE_CLAUDE_ARGV_FILE": str(argv_file), "MCP_TIMEOUT": "180000",
                                   "MCP_TOOL_TIMEOUT": "900000"})
    assert code == 0
    rec = json.loads(argv_file.read_text(encoding="utf-8"))
    assert rec["argv"] == ARGV
    assert rec["env"] == {"MCP_TIMEOUT": "180000", "MCP_TOOL_TIMEOUT": "900000"}
    opts = rec["options"]
    assert opts["--model"] == "haiku"
    assert opts["--tools"] == [""]
    assert opts["--allowedTools"] == ["mcp__hk__App", "mcp__hk__Snapshot", "mcp__hk__AskUser"]
    assert opts["--mcp-config"] == ["mcp.json"]
    assert opts["--append-system-prompt-file"] == "system_prompt.txt"
    assert opts["-p"] is True and opts["--strict-mcp-config"] is True


def test_unknown_flags_and_equals_form(tmp_path: Path) -> None:
    argv_file = tmp_path / "argv.json"
    argv = ["-p", "--model=sonnet", "--some-new-flag", "v", "--another-bool", "--allowedTools=mcp__hk__Click",
            "--verbose"]
    code, evs, _ = run_fake(["x"], env={"FAKE_CLAUDE_ARGV_FILE": str(argv_file)}, argv=argv)
    assert code == 0
    assert evs[0].model == "claude-sonnet" and evs[0].tools == ["mcp__hk__Click"]
    opts = json.loads(argv_file.read_text(encoding="utf-8"))["options"]
    assert opts["--some-new-flag"] == "v" and opts["--another-bool"] is True


# ---------------------------------------------------------------- real MCP mode

TEST_MCP_SERVER = r'''
import json, os, sys

log = open(os.environ["TEST_MCP_LOG"], "a", encoding="utf-8")
out = sys.stdout.buffer

def send(obj):
    out.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
    out.flush()

for raw in sys.stdin.buffer:
    msg = json.loads(raw)
    log.write(json.dumps(msg, ensure_ascii=False) + "\n")
    log.flush()
    method, rid = msg.get("method"), msg.get("id")
    if method == "initialize":
        send({"jsonrpc": "2.0", "method": "notifications/message", "params": {"level": "info", "data": "hi"}})
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": msg["params"]["protocolVersion"],
              "capabilities": {"tools": {}}, "serverInfo": {"name": "test", "version": "1"}}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": "srv-ping", "method": "ping"})
        send({"jsonrpc": "2.0", "id": rid, "result": {"tools": [
            {"name": n, "inputSchema": {"type": "object"}} for n in ("App", "Snapshot", "AskUser")]}})
    elif method == "tools/call":
        name, args = msg["params"]["name"], msg["params"]["arguments"]
        if name == "AskUser":
            content = [{"type": "text", "text": "нотатки.txt"}]
        elif name == "Snapshot":
            content = [{"type": "text", "text": "tree"}, {"type": "image", "data": "AAAA", "mimeType": "image/png"}]
        else:
            content = [{"type": "text", "text": "called " + name + " " + json.dumps(args, ensure_ascii=False)}]
        send({"jsonrpc": "2.0", "id": rid, "result": {"content": content, "isError": name == "Snapshot"}})
'''


@pytest.fixture
def mcp_env(tmp_path: Path) -> tuple[dict[str, str], Path, list[str]]:
    server = tmp_path / "test_mcp_server.py"
    server.write_text(TEST_MCP_SERVER, encoding="utf-8")
    log = tmp_path / "mcp_log.jsonl"
    cfg = {"mcpServers": {"hk": {"type": "stdio", "command": sys.executable, "args": [str(server)],
                                 "env": {"TEST_MCP_LOG": str(log)}}}}
    cfg_path = tmp_path / "mcp.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    argv = [a if a != "mcp.json" else str(cfg_path) for a in ARGV]
    return {"FAKE_CLAUDE_USE_MCP": "1"}, log, argv


def read_log(log: Path) -> list[dict]:
    return [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]


def test_mcp_mode_handshake_and_tools_call(mcp_env: tuple[dict[str, str], Path, list[str]]) -> None:
    env, log, argv = mcp_env
    code, evs, _ = run_fake(["[scenario:tools] go"], env=env, argv=argv)
    assert code == 0
    init = evs[0]
    assert isinstance(init, SystemInit)
    assert init.tools == ["mcp__hk__App", "mcp__hk__Snapshot", "mcp__hk__AskUser"]
    assert init.mcp_servers == [{"name": "hk", "status": "connected"}]
    results = [e for e in evs if isinstance(e, ToolResult)]
    assert results[0].content == 'called App {"mode": "launch", "name": "notepad"}' and not results[0].is_error
    assert results[1].content == "tree\n[image]" and results[1].is_error
    msgs = read_log(log)
    assert [m.get("method") for m in msgs] == [
        "initialize", "notifications/initialized", "tools/list", None, "tools/call", "tools/call"]
    assert msgs[3] == {"jsonrpc": "2.0", "id": "srv-ping", "result": {}}
    assert msgs[4]["params"] == {"name": "App", "arguments": {"mode": "launch", "name": "notepad"}}


def test_mcp_mode_question(mcp_env: tuple[dict[str, str], Path, list[str]]) -> None:
    env, log, argv = mcp_env
    code, evs, _ = run_fake(["[scenario:question] x"], env=env, argv=argv)
    assert code == 0
    [res] = [e for e in evs if isinstance(e, ToolResult)]
    assert res.content == "нотатки.txt"
    assert evs[-1].result == "Відкриваю нотатки.txt."
    calls = [m for m in read_log(log) if m.get("method") == "tools/call"]
    assert calls[0]["params"]["name"] == "AskUser"
    assert calls[0]["params"]["arguments"]["options"] == ["звіт.docx", "нотатки.txt"]


def test_mcp_mode_server_missing_reports_failed(tmp_path: Path) -> None:
    cfg = tmp_path / "mcp.json"
    cfg.write_text(json.dumps({"mcpServers": {"hk": {"command": str(tmp_path / "nope.exe"), "args": []}}}),
                   encoding="utf-8")
    argv = [a if a != "mcp.json" else str(cfg) for a in ARGV]
    code, evs, _ = run_fake(["x"], env={"FAKE_CLAUDE_USE_MCP": "1"}, argv=argv)
    assert code == 0
    assert evs[0].mcp_servers == [{"name": "hk", "status": "failed"}]
