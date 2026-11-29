"""Claude Code stream-json protocol: encode user input lines, decode output lines into typed events.

Verified shapes (Claude Code 2.1.330: Agent SDK TypeScript reference, headless docs, and the object
literals / zod schemas inside the installed CLI binary). One JSON object per line, UTF-8, ``\\n``.

Input (``--input-format stream-json``)::

    {"type":"user","message":{"role":"user","content":"<text>"},"parent_tool_use_id":null}

Output (``--output-format stream-json --verbose``), by top-level ``type``:

* ``system`` / ``subtype:"init"``: ``session_id, cwd, model, tools: [str], mcp_servers: [{name, status,
  source?}], permissionMode, slash_commands, apiKeySource, claude_code_version, output_style, skills,
  plugins, plugin_errors?, mcp_server_errors?, capabilities?, uuid``.
* ``system`` / other subtypes (``api_retry`` {attempt, max_retries, retry_delay_ms, error_status, error},
  ``permission_denied`` {tool_name, tool_use_id, message}, ``compact_boundary``, ``status``,
  ``hook_started``/``hook_progress``/``hook_response``, ``plugin_install``, ``task_*``,
  ``model_refusal_fallback``, ...) -> :class:`SystemOther`.
* ``assistant``: ``message`` is an Anthropic ``BetaMessage`` whose ``content`` is a list of blocks
  (``text`` {text}, ``tool_use`` {id, name, input}, ``thinking`` {thinking, signature},
  ``redacted_thinking``); plus ``parent_tool_use_id`` (null at top level, else the Agent/Skill call id),
  ``session_id``, ``uuid``, optional ``error`` (``authentication_failed``, ``rate_limit``, ...).
* ``user``: echoes of tool results: ``message.content`` = list of ``tool_result`` blocks
  {tool_use_id, content, is_error?}; ``content`` is a string (claude collapses a single text block to a
  string) or a list of ``{type:"text",text}`` / ``{type:"image",source}`` blocks; ``is_error`` is only
  present when true. Subagent prompts arrive as ``user`` messages with string content (ignored here).
* ``result``: ``subtype`` ``success`` | ``error_max_turns`` | ``error_during_execution`` |
  ``error_max_budget_usd`` | ``error_max_structured_output_retries``; ``is_error, duration_ms,
  duration_api_ms, num_turns, session_id, stop_reason, total_cost_usd, usage {input_tokens,
  output_tokens, cache_creation_input_tokens, cache_read_input_tokens, ...}, modelUsage {<model>:
  {inputTokens, outputTokens, cacheReadInputTokens, cacheCreationInputTokens, webSearchRequests,
  costUSD, contextWindow, maxOutputTokens, ...}}, permission_denials``. ``result`` (text) exists only on
  ``success`` (which may still have ``is_error: true``, e.g. "Not logged in"); error subtypes carry
  ``errors: [str]`` instead. NOTE: in a streaming-input session ``usage`` is per turn, while
  ``total_cost_usd`` and ``modelUsage`` are CUMULATIVE across the turns of that process.
* ``rate_limit_event``: ``rate_limit_info`` {``status``: allowed | allowed_warning | rejected,
  ``resetsAt``?: unix epoch seconds (int), ``rateLimitType``?: five_hour | seven_day | seven_day_opus |
  seven_day_sonnet | seven_day_overage_included | overage, ``utilization``?: fraction of the limiting
  window used (usually 0..1, can exceed 1), ``unifiedRateLimitFallbackAvailable``?, ``overageStatus``?,
  ``overageResetsAt``?, ``overageDisabledReason``?, ``isUsingOverage``?, ``overageInUse``?,
  ``overageEnabled``?, ``surpassedThreshold``?, ``unifiedWindows``? {five_hour|seven_day|
  seven_day_overage_included: {utilization, resetsAt, status?, surpassedThreshold?}}, ``errorCode``?:
  credits_required, ...}; emitted when the info changes. Every field except ``status`` may be absent.
* anything else (``stream_event``, ``prompt_suggestion``, ...) -> :class:`UnknownEvent`, whose ``raw`` is
  cut to :data:`MAX_RAW_CHARS` characters. Consumers must never log raw events (they can hold user data).

``permission_denied`` (verified in the binary): ``{type:"system", subtype:"permission_denied", tool_name,
tool_use_id, agent_id?, decision_reason_type? ("mode" for dontAsk, "rule", "classifier", ...),
decision_reason_code?, decision_reason?, message, uuid, session_id}``; emitted when a call is auto-denied
without a prompt (dontAsk, deny rule, bare ``-p``). ``message`` is also the ``tool_result`` content
(``is_error: true``), and the turn's ``result.permission_denials`` lists ``{tool_name, tool_use_id,
tool_input}``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

MAX_LINE_BYTES = 10 * 1024 * 1024
MAX_RAW_CHARS = 2000  # UnknownEvent.raw is truncated to this many characters
_RAW_PREVIEW = 200


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0

    @classmethod
    def from_dict(cls, d: Any) -> Usage:
        if not isinstance(d, dict):
            return cls()
        return cls(
            input_tokens=_int(d.get("input_tokens")),
            output_tokens=_int(d.get("output_tokens")),
            cache_read_input_tokens=_int(d.get("cache_read_input_tokens")),
            cache_creation_input_tokens=_int(d.get("cache_creation_input_tokens")),
        )


@dataclass
class SystemInit:
    session_id: str
    model: str
    tools: list[str]
    mcp_servers: list[dict]
    # "none" with subscription (OAuth) login; another value (e.g. "ANTHROPIC_API_KEY") means an API key
    # overrides the subscription. None when the field is absent.
    api_key_source: str | None = None


@dataclass
class AssistantText:
    text: str
    parent: str | None = None


@dataclass
class ToolUse:
    id: str
    name: str
    input: dict
    parent: str | None = None


@dataclass
class ToolResult:
    tool_use_id: str
    content: str
    is_error: bool
    parent: str | None = None


@dataclass
class RateLimit:
    info: dict  # raw rate_limit_info, fields vary (see module docstring)


@dataclass
class ResultEvent:
    subtype: str
    is_error: bool
    result: str  # "" when absent; for error subtypes falls back to "; ".join(errors)
    duration_ms: int
    num_turns: int
    total_cost_usd: float | None  # cumulative for the process (streaming input)
    usage: Usage  # this turn only
    model_usage: dict  # cumulative per-model totals
    session_id: str = ""
    errors: list[str] = field(default_factory=list)


@dataclass
class SystemOther:
    subtype: str
    raw: dict


@dataclass
class UnknownEvent:
    raw: str  # at most MAX_RAW_CHARS characters; never log it

    def __post_init__(self) -> None:
        if len(self.raw) > MAX_RAW_CHARS:
            self.raw = self.raw[:MAX_RAW_CHARS]


Event = SystemInit | AssistantText | ToolUse | ToolResult | RateLimit | ResultEvent | SystemOther | UnknownEvent


def encode_user_message(text: str) -> str:
    """One stream-json input line (incl. trailing newline). Lone surrogates are replaced."""
    clean = text.encode("utf-8", "replace").decode("utf-8")
    msg = {"type": "user", "message": {"role": "user", "content": clean}, "parent_tool_use_id": None}
    return json.dumps(msg, ensure_ascii=False) + "\n"


def parse_line(line: str) -> list[Event]:
    """Parse one output line. Never raises; blank -> [], garbage / unknown types -> [UnknownEvent]."""
    try:
        stripped = line.strip()
        if not stripped:
            return []
        obj = json.loads(stripped)
        if not isinstance(obj, dict):
            return [UnknownEvent(line)]
        return _parse_obj(obj, line)
    except Exception:  # contract: never raise
        return [UnknownEvent(line)]


class StreamDecoder:
    """Incremental decoder for a byte stream (a child's stdout pipe).

    Handles lines split across reads, CRLF, invalid UTF-8 (replaced) and over-long lines: a line longer
    than ``max_line_bytes`` yields one ``UnknownEvent`` with a short preview and is otherwise dropped.
    """

    def __init__(self, max_line_bytes: int = MAX_LINE_BYTES) -> None:
        self._max = max_line_bytes
        self._buf = bytearray()
        self._scanned = 0  # bytes of _buf already known to contain no newline
        self._discarding = False  # inside an over-long line, dropping until the next newline

    def feed(self, data: bytes) -> list[Event]:
        events: list[Event] = []
        if not data:
            return events
        if self._discarding:
            nl = data.find(b"\n")
            if nl < 0:
                return events
            data = data[nl + 1 :]
            self._discarding = False
        self._buf += data
        start = 0
        while True:
            nl = self._buf.find(b"\n", max(start, self._scanned))
            if nl < 0:
                break
            events.extend(self._line(bytes(self._buf[start:nl])))
            start = nl + 1
            self._scanned = start
        if start:
            del self._buf[:start]
        self._scanned = len(self._buf)
        if len(self._buf) > self._max:
            events.append(_too_long(bytes(self._buf[:_RAW_PREVIEW])))
            self._buf.clear()
            self._scanned = 0
            self._discarding = True
        return events

    def flush(self) -> list[Event]:
        """Call at EOF: parses a trailing line that had no newline (e.g. the child crashed mid-line)."""
        rest = bytes(self._buf)
        self._buf.clear()
        self._scanned = 0
        self._discarding = False
        return self._line(rest) if rest else []

    def _line(self, raw: bytes) -> list[Event]:
        if len(raw) > self._max:
            return [_too_long(raw[:_RAW_PREVIEW])]
        if raw.endswith(b"\r"):
            raw = raw[:-1]
        return parse_line(raw.decode("utf-8", "replace"))


def _too_long(preview: bytes) -> UnknownEvent:
    return UnknownEvent(f"<line too long> {preview.decode('utf-8', 'replace')}...")


def _int(v: Any) -> int:
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v == v and abs(v) != float("inf"):
        return int(v)
    return 0


def _float_or_none(v: Any) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, int | float):
        return float(v)
    return None


def _str(v: Any) -> str:
    return v if isinstance(v, str) else ""


def _parent(obj: dict) -> str | None:
    p = obj.get("parent_tool_use_id")
    return p if isinstance(p, str) and p else None


def _parse_obj(obj: dict, line: str) -> list[Event]:
    kind = obj.get("type")
    if kind == "system":
        subtype = _str(obj.get("subtype"))
        if subtype == "init":
            tools = obj.get("tools")
            servers = obj.get("mcp_servers")
            return [SystemInit(
                session_id=_str(obj.get("session_id")),
                model=_str(obj.get("model")),
                tools=[t for t in tools if isinstance(t, str)] if isinstance(tools, list) else [],
                mcp_servers=[s for s in servers if isinstance(s, dict)] if isinstance(servers, list) else [],
                api_key_source=obj["apiKeySource"] if isinstance(obj.get("apiKeySource"), str) else None,
            )]
        return [SystemOther(subtype=subtype, raw=obj)]
    if kind == "assistant":
        return _parse_assistant(obj)
    if kind == "user":
        return _parse_user(obj)
    if kind == "result":
        return [_parse_result(obj)]
    if kind == "rate_limit_event":
        info = obj.get("rate_limit_info")
        return [RateLimit(info=info if isinstance(info, dict) else {})]
    return [UnknownEvent(line)]


def _parse_assistant(obj: dict) -> list[Event]:
    parent = _parent(obj)
    message = obj.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return [AssistantText(content, parent)] if content else []
    if not isinstance(content, list):
        return []
    events: list[Event] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text = _str(block.get("text"))
            if text:
                events.append(AssistantText(text, parent))
        elif btype == "tool_use":
            inp = block.get("input")
            events.append(ToolUse(
                id=_str(block.get("id")),
                name=_str(block.get("name")),
                input=inp if isinstance(inp, dict) else {},
                parent=parent,
            ))
        # thinking / redacted_thinking / other blocks carry nothing the app shows
    return events


def _parse_user(obj: dict) -> list[Event]:
    parent = _parent(obj)
    message = obj.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return []
    events: list[Event] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "tool_result":
            events.append(ToolResult(
                tool_use_id=_str(block.get("tool_use_id")),
                content=tool_result_text(block.get("content")),
                is_error=block.get("is_error") is True,
                parent=parent,
            ))
    return events


def tool_result_text(content: Any) -> str:
    """Flatten tool_result content (public API: the session layer reuses it).

    Strings as is (the CLI collapses a single text block to a plain string), text blocks joined by
    newlines, images -> ``"[image]"``, other blocks -> ``"[<type>]"``, anything else -> JSON.
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                itype = item.get("type")
                if itype == "text":
                    parts.append(_str(item.get("text")))
                elif itype == "image":
                    parts.append("[image]")
                else:
                    parts.append(f"[{itype if isinstance(itype, str) else 'content'}]")
        return "\n".join(parts)
    try:
        return json.dumps(content, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(content)


def _parse_result(obj: dict) -> ResultEvent:
    errors_raw = obj.get("errors")
    errors = [e for e in errors_raw if isinstance(e, str)] if isinstance(errors_raw, list) else []
    result = obj.get("result")
    if not isinstance(result, str):
        result = "; ".join(errors)
    model_usage = obj.get("modelUsage")
    return ResultEvent(
        subtype=_str(obj.get("subtype")),
        is_error=obj.get("is_error") is True,
        result=result,
        duration_ms=_int(obj.get("duration_ms")),
        num_turns=_int(obj.get("num_turns")),
        total_cost_usd=_float_or_none(obj.get("total_cost_usd")),
        usage=Usage.from_dict(obj.get("usage")),
        model_usage=model_usage if isinstance(model_usage, dict) else {},
        session_id=_str(obj.get("session_id")),
        errors=errors,
    )
