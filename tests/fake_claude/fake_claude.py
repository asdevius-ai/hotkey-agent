"""Fake ``claude -p --input-format stream-json --output-format stream-json --verbose`` for tests.

Standalone, stdlib only: ``python tests/fake_claude/fake_claude.py <claude-like argv>``.

Scenario per user message: env ``FAKE_CLAUDE_SCENARIO`` or a ``[scenario:<name>]`` prefix in the text.
  answer (default) | tools | question | error | error_exec | crash | slow | rate_limit | hang | denied
Env:
  FAKE_CLAUDE_ARGV_FILE      write {"argv", "options", "env": {MCP_TIMEOUT, MCP_TOOL_TIMEOUT}, "cwd"} here
  FAKE_CLAUDE_SLOW_S         duration of the ``slow`` scenario (default 5)
  FAKE_CLAUDE_RATE_LIMIT_STATUS  status in the ``rate_limit`` scenario (allowed_warning; "rejected" ends
                             the turn with a rate-limit error like the real CLI)
  FAKE_CLAUDE_INIT           when system/init is emitted: ``startup`` (default, before any input),
                             ``first_turn`` (only once the first stdin message arrives; the real CLI may
                             wait for input) or ``per_turn`` (at startup and again before every turn).
                             Legacy ``FAKE_CLAUDE_INIT_PER_TURN=1`` means ``per_turn``.
  FAKE_CLAUDE_TOOL_CALLS     JSON list of {"name": <tool without mcp__hk__>, "arguments": {...}} for ``tools``
  FAKE_CLAUDE_USE_MCP        "1": spawn server ``hk`` from --mcp-config and make real tools/call requests;
                             a server that dies mid-call yields an is_error tool_result, not an exit

Permissions, like the real CLI with ``-p`` and no permission prompt tool: every tool call must match
``--allowedTools`` (exact name, ``mcp__hk`` or ``mcp__hk__*``) unless ``--permission-mode
bypassPermissions``; otherwise it is denied: ``system``/``permission_denied`` event, an is_error
tool_result carrying the same message, and an entry in the turn's ``result.permission_denials``.
``denied`` calls ``mcp__hk__Shell``, which the product never allows.

Tool results: a single text block is collapsed to a plain string (verified CLI behaviour); several blocks
stay a list (MCP images become Anthropic ``{type:image, source:{type:base64, ...}}`` blocks).
Output events follow the shapes documented in hotkey_agent/stream_protocol.py. Like the real CLI in a
streaming-input session, result.usage is per turn while total_cost_usd / modelUsage are cumulative.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from typing import Any

SERVER = "hk"
DEFAULT_TOOLS = ["App", "Click", "Type", "Snapshot", "Wait", "AskUser"]
DEFAULT_TOOL_CALLS = [
    {"name": "App", "arguments": {"mode": "launch", "name": "notepad"}},
    {"name": "Snapshot", "arguments": {"use_vision": False}},
]
ASK_ARGS = {"question": "Який файл відкрити?", "options": ["звіт.docx", "нотатки.txt"], "allow_text": True}
DENIED_CALL = {"name": "Shell", "arguments": {"command": "Remove-Item C:\\temp\\x.txt"}}
INIT_MODES = ("startup", "first_turn", "per_turn")
# Real CLI text for a dontAsk denial (2.1.330 binary); the generic variant omits the "because ..." part.
DENY_SUFFIX = ("If you believe this capability is essential to complete the user's request, STOP and explain "
               "to the user what you were trying to do and why you need this permission. Let the user decide "
               "how to proceed.")
FLAG_VALUE = {
    "--model", "--input-format", "--output-format", "--permission-mode", "--append-system-prompt",
    "--append-system-prompt-file", "--system-prompt", "--system-prompt-file", "--setting-sources",
    "--session-id", "--resume", "-r", "--max-turns", "--fallback-model", "--settings", "--max-budget-usd",
    "--permission-prompt-tool", "--permission-prompts", "--effort", "--json-schema",
}
FLAG_VARIADIC = {
    "--mcp-config", "--allowedTools", "--allowed-tools", "--disallowedTools", "--disallowed-tools",
    "--tools", "--add-dir", "--betas",
}
FLAG_BOOL = {
    "-p", "--print", "--verbose", "--strict-mcp-config", "--no-session-persistence",
    "--disable-slash-commands", "--include-partial-messages", "--replay-user-messages", "-c", "--continue",
    "--debug", "-d",
}

_out = sys.stdout.buffer  # bytes: UTF-8 and "\n" regardless of console code page / text-mode CRLF


def emit(obj: dict) -> None:
    _out.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
    _out.flush()


def parse_argv(argv: list[str]) -> dict[str, Any]:
    opts: dict[str, Any] = {"_positional": []}
    i = 0
    while i < len(argv):
        arg = argv[i]
        i += 1
        name, eq, inline = arg.partition("=")
        if not arg.startswith("-") or arg == "-":
            opts["_positional"].append(arg)
        elif name in FLAG_BOOL and not eq:
            opts[name] = True
        elif name in FLAG_VARIADIC:
            values = [inline] if eq else []
            while not eq and i < len(argv) and not argv[i].startswith("-"):
                values.append(argv[i])
                i += 1
            opts.setdefault(name, []).extend(values)
        elif eq:
            opts[name] = inline
        elif i < len(argv) and (name in FLAG_VALUE or not argv[i].startswith("-")):
            opts[name] = argv[i]
            i += 1
        else:
            opts[name] = True
    return opts


def allowed_tool_names(opts: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for value in opts.get("--allowedTools", []) + opts.get("--allowed-tools", []):
        names += [n.strip() for n in value.replace(",", " ").split() if n.strip()]
    return names


# ---------------------------------------------------------------- minimal MCP stdio client


class McpClient:
    def __init__(self, server: dict) -> None:
        env = dict(os.environ)
        env.update({str(k): str(v) for k, v in (server.get("env") or {}).items()})
        self.proc = subprocess.Popen(
            [server["command"], *server.get("args", [])], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            env=env,
        )
        self._next_id = 0

    def _send(self, msg: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
        self.proc.stdin.flush()

    def request(self, method: str, params: dict) -> dict:
        self._next_id += 1
        rid = self._next_id
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        assert self.proc.stdout is not None
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise EOFError("MCP server closed its stdout")
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            if "method" in msg and "id" in msg:  # server -> client request (ping, roots/list, ...)
                if msg["method"] == "ping":
                    self._send({"jsonrpc": "2.0", "id": msg["id"], "result": {}})
                else:
                    self._send({"jsonrpc": "2.0", "id": msg["id"],
                                "error": {"code": -32601, "message": "Method not found"}})
            elif msg.get("id") == rid:
                if "error" in msg:
                    err = msg["error"] or {}
                    raise RuntimeError(f"MCP error {err.get('code')}: {err.get('message')}")
                return msg.get("result") or {}
            # notifications and stale responses are ignored

    def handshake(self) -> list[str]:
        self.request("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "fake-claude", "version": "0"},
        })
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        tools = self.request("tools/list", {}).get("tools", [])
        return [t["name"] for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str)]

    def call(self, name: str, arguments: dict) -> tuple[Any, bool]:
        """tools/call -> (content as the CLI would put it into tool_result, is_error).

        A crashed / exited server (EOF, broken pipe, any OSError) becomes an is_error result, as the real
        CLI reports "Connection closed" to the model instead of dying.
        """
        try:
            res = self.request("tools/call", {"name": name, "arguments": arguments})
        except (OSError, EOFError, ValueError) as e:  # BrokenPipeError, EINVAL on Windows, closed file
            return f"Error: MCP error -32000: Connection closed ({type(e).__name__})", True
        except RuntimeError as e:
            return f"Error: {e}", True
        blocks = [_to_anthropic_block(b) for b in res.get("content", []) if isinstance(b, dict)]
        return blocks, res.get("isError") is True

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.wait(timeout=3)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            self.proc.kill()
            self.proc.wait(timeout=3)


def _to_anthropic_block(block: dict) -> dict:
    if block.get("type") == "image":
        return {"type": "image", "source": {"type": "base64", "media_type": block.get("mimeType", "image/png"),
                                            "data": block.get("data", "")}}
    return block


def load_mcp_server(opts: dict[str, Any]) -> dict | None:
    for value in opts.get("--mcp-config", []):
        try:
            if value.lstrip().startswith("{"):
                cfg = json.loads(value)
            else:
                with open(value, encoding="utf-8") as f:
                    cfg = json.load(f)
        except (OSError, ValueError):
            continue
        server = (cfg.get("mcpServers") or {}).get(SERVER)
        if isinstance(server, dict) and server.get("command"):
            return server
    return None


# ---------------------------------------------------------------- the fake session


class FakeSession:
    def __init__(self, opts: dict[str, Any], mcp: McpClient | None, mcp_tools: list[str] | None) -> None:
        self.opts = opts
        self.mcp = mcp
        alias = str(opts.get("--model") or "haiku")
        self.model = f"claude-{alias}" if alias in ("haiku", "sonnet", "opus") else alias
        self.session_id = str(uuid.uuid4())
        if mcp_tools is not None:
            self.tools = [f"mcp__{SERVER}__{t}" for t in mcp_tools]
            self.mcp_status = "connected"
        else:
            self.tools = allowed_tool_names(opts) or [f"mcp__{SERVER}__{t}" for t in DEFAULT_TOOLS]
            self.mcp_status = "failed" if os.environ.get("FAKE_CLAUDE_USE_MCP") == "1" else "connected"
        self.allowed = allowed_tool_names(opts)
        self.permission_mode = str(opts.get("--permission-mode") or "default")
        self.denials: list[dict] = []  # permission_denials of the current turn
        self.cost = 0.0
        self.model_usage = {"inputTokens": 0, "outputTokens": 0, "cacheReadInputTokens": 0,
                            "cacheCreationInputTokens": 0, "webSearchRequests": 0, "costUSD": 0.0,
                            "contextWindow": 200000, "maxOutputTokens": 32000}
        self._ids = 0

    def _base(self) -> dict:
        return {"session_id": self.session_id, "uuid": str(uuid.uuid4())}

    def init(self) -> None:
        emit({"type": "system", "subtype": "init", "cwd": os.getcwd(), **self._base(), "tools": self.tools,
              "mcp_servers": [{"name": SERVER, "status": self.mcp_status}], "model": self.model,
              "permissionMode": self.permission_mode, "slash_commands": [],
              "apiKeySource": "none", "claude_code_version": "0.0.0-fake", "output_style": "default",
              "agents": [], "skills": [], "plugins": []})

    def assistant(self, *blocks: dict, error: str | None = None) -> None:
        msg = {"id": f"msg_fake_{uuid.uuid4().hex[:12]}", "type": "message", "role": "assistant",
               "model": self.model, "content": list(blocks), "stop_reason": None, "stop_sequence": None,
               "usage": {"input_tokens": 12, "output_tokens": 8, "cache_creation_input_tokens": 0,
                         "cache_read_input_tokens": 4000}}
        obj = {"type": "assistant", "message": msg, "parent_tool_use_id": None, **self._base()}
        if error:
            obj["error"] = error
        emit(obj)

    def tool_use(self, name: str, args: dict) -> str:
        self._ids += 1
        tid = f"toolu_fake_{self._ids:04d}"
        self.assistant({"type": "tool_use", "id": tid, "name": f"mcp__{SERVER}__{name}", "input": args})
        return tid

    def tool_result(self, tid: str, content: str | list, is_error: bool = False) -> None:
        """Emit the tool_result echo. One shape, as the real CLI: a single text block -> plain string."""
        if isinstance(content, list) and len(content) == 1 and content[0].get("type") == "text":
            content = str(content[0].get("text", ""))
        block: dict = {"tool_use_id": tid, "type": "tool_result", "content": content}
        if is_error:
            block["is_error"] = True
        emit({"type": "user", "message": {"role": "user", "content": [block]}, "parent_tool_use_id": None,
              **self._base(), "tool_use_result": content})

    def is_allowed(self, full_name: str) -> bool:
        if self.permission_mode == "bypassPermissions":
            return True
        server_rules = {f"mcp__{SERVER}", f"mcp__{SERVER}__*"}
        return any(rule == full_name or rule in server_rules for rule in self.allowed)

    def deny(self, tid: str, full_name: str, args: dict) -> str:
        if self.permission_mode == "dontAsk":
            message = (f"Permission to use {full_name} has been denied because Claude Code is running in "
                       f"don't ask mode. {DENY_SUFFIX}")
        else:
            message = f"Permission to use {full_name} has been denied. {DENY_SUFFIX}"
        event: dict = {"type": "system", "subtype": "permission_denied", "tool_name": full_name,
                       "tool_use_id": tid}
        if self.permission_mode == "dontAsk":
            event["decision_reason_type"] = "mode"
        emit({**event, "message": message, **self._base()})
        self.denials.append({"tool_name": full_name, "tool_use_id": tid, "tool_input": args})
        return message

    def call_tool(self, name: str, args: dict, fake_result: str) -> tuple[str, bool]:
        tid = self.tool_use(name, args)
        full_name = f"mcp__{SERVER}__{name}"
        content: str | list
        if not self.is_allowed(full_name):
            content, is_error = self.deny(tid, full_name, args), True
        elif self.mcp is not None:
            content, is_error = self.mcp.call(name, args)
        else:
            content, is_error = fake_result, False
        self.tool_result(tid, content, is_error)
        if isinstance(content, list):
            text = "\n".join(c.get("text", "") for c in content if c.get("type") == "text")
        else:
            text = content
        return text, is_error

    def result(self, started: float, text: str | None, num_turns: int, *, is_error: bool = False,
               subtype: str = "success", errors: list[str] | None = None) -> None:
        usage = {"input_tokens": 40 * num_turns, "cache_creation_input_tokens": 300,
                 "cache_read_input_tokens": 4000 * num_turns, "output_tokens": 25 * num_turns,
                 "server_tool_use": {"web_search_requests": 0, "web_fetch_requests": 0},
                 "service_tier": "standard"}
        turn_cost = round(0.0004 * num_turns + 0.0003, 6)
        self.cost = round(self.cost + turn_cost, 6)
        mu = self.model_usage
        mu["inputTokens"] += usage["input_tokens"]
        mu["outputTokens"] += usage["output_tokens"]
        mu["cacheReadInputTokens"] += usage["cache_read_input_tokens"]
        mu["cacheCreationInputTokens"] += usage["cache_creation_input_tokens"]
        mu["costUSD"] = self.cost
        duration = int((time.monotonic() - started) * 1000)
        obj: dict = {"type": "result", "subtype": subtype, "is_error": is_error, "duration_ms": duration,
                     "duration_api_ms": duration, "num_turns": num_turns, "stop_reason": "end_turn",
                     **self._base(), "total_cost_usd": self.cost, "usage": usage,
                     "modelUsage": {self.model: dict(mu)}, "permission_denials": list(self.denials)}
        if text is not None:
            obj["result"] = text
        if errors is not None:
            obj["errors"] = errors
        emit(obj)

    # ------------------------------------------------------------ scenarios

    def run_turn(self, scenario: str, text: str) -> None:
        started = time.monotonic()
        self.denials = []
        if scenario == "tools":
            calls = DEFAULT_TOOL_CALLS
            if os.environ.get("FAKE_CLAUDE_TOOL_CALLS"):
                calls = json.loads(os.environ["FAKE_CLAUDE_TOOL_CALLS"])
            self.assistant({"type": "text", "text": "Виконую команду."})
            for call in calls:
                self.call_tool(call["name"], call.get("arguments", {}), f"{call['name']}: ok")
            final = "Готово, Блокнот відкрито."
            self.assistant({"type": "text", "text": final})
            self.result(started, final, len(calls) + 1)
        elif scenario == "question":
            answer, is_error = self.call_tool("AskUser", dict(ASK_ARGS), ASK_ARGS["options"][0])
            final = "Користувач не відповів." if is_error else f"Відкриваю {answer}."
            self.assistant({"type": "text", "text": final})
            self.result(started, final, 2)
        elif scenario == "error":
            msg = "API Error: 500 Internal server error (fake)"
            self.assistant({"type": "text", "text": msg}, error="server_error")
            self.result(started, msg, 1, is_error=True)
        elif scenario == "error_exec":
            self.result(started, None, 0, is_error=True, subtype="error_during_execution",
                        errors=["fake execution failure"])
        elif scenario == "crash":
            self.assistant({"type": "text", "text": "Починаю..."})
            _out.write(b'{"type":"assistant","message":{"content":[{"type":"te')
            _out.flush()
            os._exit(3)  # mid-turn, after a partial line, without cleanup
        elif scenario == "slow":
            total = float(os.environ.get("FAKE_CLAUDE_SLOW_S", "5"))
            steps = 5
            for n in range(1, steps + 1):
                self.assistant({"type": "text", "text": f"Крок {n} з {steps}"})
                args = {"duration": round(total / steps, 3)}
                tid = self.tool_use("Wait", args)
                full_name = f"mcp__{SERVER}__Wait"
                if self.is_allowed(full_name):
                    time.sleep(total / steps)
                    self.tool_result(tid, "waited")
                else:
                    self.tool_result(tid, self.deny(tid, full_name, args), True)
            final = "Повільне завдання виконано."
            self.assistant({"type": "text", "text": final})
            self.result(started, final, steps + 1)
        elif scenario == "rate_limit":
            status = os.environ.get("FAKE_CLAUDE_RATE_LIMIT_STATUS", "allowed_warning")
            info = {"status": status, "unifiedRateLimitFallbackAvailable": False,
                    "resetsAt": int(time.time()) + 3600, "rateLimitType": "five_hour",
                    "utilization": 1.0 if status == "rejected" else 0.85, "isUsingOverage": False,
                    "surpassedThreshold": 1 if status == "rejected" else 0.75}
            emit({"type": "rate_limit_event", "rate_limit_info": info, **self._base()})
            if status == "rejected":
                msg = "You've hit your limit · resets 5pm"
                self.assistant({"type": "text", "text": msg}, error="rate_limit")
                self.result(started, msg, 1, is_error=True)
            else:
                final = "Відповідь (ліміт майже вичерпано)."
                self.assistant({"type": "text", "text": final})
                self.result(started, final, 1)
        elif scenario == "hang":
            while True:
                time.sleep(3600)
        elif scenario == "denied":
            _, is_error = self.call_tool(DENIED_CALL["name"], dict(DENIED_CALL["arguments"]), "deleted")
            final = "Не маю дозволу на цю дію." if is_error else "Файл видалено."
            self.assistant({"type": "text", "text": final})
            self.result(started, final, 2)
        else:  # answer
            final = f"Відповідь: {text}"
            self.assistant({"type": "thinking", "thinking": "...", "signature": "fake"},
                           {"type": "text", "text": final})
            self.result(started, final, 1)


def user_text(msg: dict) -> str | None:
    if msg.get("type") != "user":
        return None
    content = (msg.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def pick_scenario(text: str) -> tuple[str, str]:
    stripped = text.lstrip()
    if stripped.startswith("[scenario:") and "]" in stripped:
        head, _, rest = stripped.partition("]")
        return head[len("[scenario:"):].strip(), rest.lstrip()
    return os.environ.get("FAKE_CLAUDE_SCENARIO", "answer"), text


def init_mode_from_env() -> str:
    mode = os.environ.get("FAKE_CLAUDE_INIT", "").strip()
    if not mode:
        return "per_turn" if os.environ.get("FAKE_CLAUDE_INIT_PER_TURN") == "1" else "startup"
    if mode not in INIT_MODES:
        print(f"fake_claude: unknown FAKE_CLAUDE_INIT={mode!r}, using startup", file=sys.stderr, flush=True)
        return "startup"
    return mode


def main(argv: list[str]) -> int:
    opts = parse_argv(argv)
    argv_file = os.environ.get("FAKE_CLAUDE_ARGV_FILE")
    if argv_file:
        record = {"argv": argv, "options": opts, "cwd": os.getcwd(),
                  "env": {k: os.environ.get(k) for k in ("MCP_TIMEOUT", "MCP_TOOL_TIMEOUT")}}
        with open(argv_file, "w", encoding="utf-8") as f:
            json.dump(record, f, ensure_ascii=False, indent=1)

    mcp: McpClient | None = None
    mcp_tools: list[str] | None = None
    if os.environ.get("FAKE_CLAUDE_USE_MCP") == "1":
        server = load_mcp_server(opts)
        if server is not None:
            try:
                mcp = McpClient(server)
                mcp_tools = mcp.handshake()
            except (OSError, EOFError, RuntimeError, ValueError) as e:
                print(f"fake_claude: MCP server {SERVER} failed: {e}", file=sys.stderr, flush=True)
                if mcp is not None:
                    mcp.close()
                mcp, mcp_tools = None, None

    session = FakeSession(opts, mcp, mcp_tools)
    init_mode = init_mode_from_env()
    if init_mode != "first_turn":
        session.init()
    turns = 0
    try:
        for raw in sys.stdin.buffer:
            try:
                msg = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                print("fake_claude: invalid JSON on stdin", file=sys.stderr, flush=True)
                continue
            text = user_text(msg) if isinstance(msg, dict) else None
            if text is None:
                continue
            scenario, text = pick_scenario(text)
            if init_mode == "per_turn" or (init_mode == "first_turn" and turns == 0):
                session.init()
            turns += 1
            session.run_turn(scenario, text)
    finally:
        if mcp is not None:
            mcp.close()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit(130)
    except BrokenPipeError:
        sys.exit(1)
