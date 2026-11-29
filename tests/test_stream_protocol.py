import json

import pytest

from hotkey_agent import events
from hotkey_agent.stream_protocol import (
    MAX_RAW_CHARS,
    AssistantText,
    RateLimit,
    ResultEvent,
    StreamDecoder,
    SystemInit,
    SystemOther,
    ToolResult,
    ToolUse,
    UnknownEvent,
    Usage,
    encode_user_message,
    parse_line,
    tool_result_text,
)


def line(obj: dict) -> str:
    return json.dumps(obj, ensure_ascii=False)


INIT = {
    "type": "system", "subtype": "init", "cwd": "C:\\work", "session_id": "s-1",
    "tools": ["mcp__hk__App", "mcp__hk__Click", 7], "mcp_servers": [{"name": "hk", "status": "connected"}, "x"],
    "model": "claude-haiku-4-5", "permissionMode": "dontAsk", "slash_commands": [], "apiKeySource": "none",
    "claude_code_version": "2.1.330", "output_style": "default", "uuid": "u",
}

RESULT_OK = {
    "type": "result", "subtype": "success", "is_error": False, "duration_ms": 2345, "duration_api_ms": 2000,
    "num_turns": 3, "result": "Готово.", "stop_reason": "end_turn", "session_id": "s-1",
    "total_cost_usd": 0.0123,
    "usage": {"input_tokens": 10, "cache_creation_input_tokens": 20, "cache_read_input_tokens": 30,
              "output_tokens": 40, "server_tool_use": {"web_search_requests": 0}, "service_tier": "standard"},
    "modelUsage": {"claude-haiku-4-5": {"inputTokens": 10, "outputTokens": 40, "costUSD": 0.0123}},
    "permission_denials": [], "uuid": "u",
}


def test_encode_user_message_shape_and_cyrillic_round_trip() -> None:
    text = "Відкрий Блокнот і напиши «привіт»\nдругий рядок \"лапки\" \\ слеш"
    out = encode_user_message(text)
    assert out.endswith("\n") and out.count("\n") == 1
    assert "Відкрий" in out  # not \u-escaped
    obj = json.loads(out)
    assert obj == {"type": "user", "message": {"role": "user", "content": text}, "parent_tool_use_id": None}
    out.encode("utf-8")


def test_encode_replaces_lone_surrogates() -> None:
    out = encode_user_message("a\ud800b")
    out.encode("utf-8")  # must not raise
    assert json.loads(out)["message"]["content"].startswith("a")


def test_system_init() -> None:
    [ev] = parse_line(line(INIT))
    assert ev == SystemInit(session_id="s-1", model="claude-haiku-4-5", tools=["mcp__hk__App", "mcp__hk__Click"],
                            mcp_servers=[{"name": "hk", "status": "connected"}], api_key_source="none")


@pytest.mark.parametrize(("value", "expected"), [
    ("ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY"), ("none", "none"), (None, None), (5, None), ("<absent>", None),
])
def test_system_init_api_key_source(value: object, expected: str | None) -> None:
    obj = dict(INIT)
    if value == "<absent>":
        del obj["apiKeySource"]
    else:
        obj["apiKeySource"] = value
    [ev] = parse_line(line(obj))
    assert isinstance(ev, SystemInit) and ev.api_key_source == expected


def test_permission_denied_is_system_other() -> None:
    obj = {"type": "system", "subtype": "permission_denied", "tool_name": "mcp__hk__Shell",
           "tool_use_id": "toolu_1", "decision_reason_type": "mode", "message": "Permission to use ... denied",
           "uuid": "u", "session_id": "s"}
    [ev] = parse_line(line(obj))
    assert ev == SystemOther(subtype="permission_denied", raw=obj)


@pytest.mark.parametrize("subtype", ["api_retry", "permission_denied", "compact_boundary", "hook_started"])
def test_system_other(subtype: str) -> None:
    obj = {"type": "system", "subtype": subtype, "attempt": 1, "session_id": "s"}
    [ev] = parse_line(line(obj))
    assert ev == SystemOther(subtype=subtype, raw=obj)


def test_system_without_subtype() -> None:
    [ev] = parse_line('{"type":"system"}')
    assert isinstance(ev, SystemOther) and ev.subtype == ""


def test_assistant_multi_block() -> None:
    obj = {"type": "assistant", "parent_tool_use_id": None, "session_id": "s", "message": {
        "id": "msg_1", "role": "assistant", "model": "m", "content": [
            {"type": "thinking", "thinking": "hmm", "signature": "x"},
            {"type": "text", "text": "Відкриваю"},
            {"type": "tool_use", "id": "toolu_1", "name": "mcp__hk__App", "input": {"mode": "launch"}},
            {"type": "tool_use", "id": "toolu_2", "name": "mcp__hk__Snapshot", "input": "bad"},
            {"type": "text", "text": ""},
            {"type": "redacted_thinking", "data": "zzz"},
            "junk",
        ]}}
    assert parse_line(line(obj)) == [
        AssistantText("Відкриваю"),
        ToolUse("toolu_1", "mcp__hk__App", {"mode": "launch"}),
        ToolUse("toolu_2", "mcp__hk__Snapshot", {}),
    ]


def test_assistant_nested_parent_and_empty() -> None:
    obj = {"type": "assistant", "parent_tool_use_id": "toolu_agent", "message": {"content": [
        {"type": "text", "text": "sub"}]}}
    assert parse_line(line(obj)) == [AssistantText("sub", parent="toolu_agent")]
    assert parse_line(line({"type": "assistant", "message": {"content": []}})) == []
    assert parse_line(line({"type": "assistant"})) == []


@pytest.mark.parametrize(("content", "expected"), [
    ("plain", "plain"),
    ([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}], "a\nb"),
    ([{"type": "text", "text": "shot"}, {"type": "image", "source": {"type": "base64", "data": "..."}}],
     "shot\n[image]"),
    ([{"type": "resource_link", "uri": "file:///x"}], "[resource_link]"),
    (None, ""),
    ({"k": "в"}, '{"k": "в"}'),
])
def test_tool_result_content_variants(content: object, expected: str) -> None:
    block = {"type": "tool_result", "tool_use_id": "toolu_1"}
    if content is not None:
        block["content"] = content
    obj = {"type": "user", "parent_tool_use_id": None, "message": {"role": "user", "content": [block]}}
    assert parse_line(line(obj)) == [ToolResult("toolu_1", expected, False)]


def test_tool_result_error_parent_and_multiple() -> None:
    obj = {"type": "user", "parent_tool_use_id": "toolu_p", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "a", "content": "Error: x", "is_error": True},
        {"type": "text", "text": "ignored"},
        {"type": "tool_result", "tool_use_id": "b", "content": "ok"},
    ]}}
    assert parse_line(line(obj)) == [
        ToolResult("a", "Error: x", True, parent="toolu_p"),
        ToolResult("b", "ok", False, parent="toolu_p"),
    ]


def test_user_prompt_message_ignored() -> None:
    obj = {"type": "user", "parent_tool_use_id": "toolu_agent", "message": {"role": "user", "content": "do x"}}
    assert parse_line(line(obj)) == []


def test_result_success() -> None:
    [ev] = parse_line(line(RESULT_OK))
    assert ev == ResultEvent(
        subtype="success", is_error=False, result="Готово.", duration_ms=2345, num_turns=3,
        total_cost_usd=0.0123, usage=Usage(10, 40, 30, 20),
        model_usage=RESULT_OK["modelUsage"], session_id="s-1", errors=[],
    )


def test_result_error_without_result_text() -> None:
    obj = {"type": "result", "subtype": "error_during_execution", "duration_ms": 0, "duration_api_ms": 0,
           "is_error": True, "num_turns": 0, "stop_reason": None, "session_id": "s", "total_cost_usd": 0,
           "usage": {"input_tokens": 0, "output_tokens": 0}, "modelUsage": {}, "permission_denials": [],
           "errors": ["boom", "bang"]}
    [ev] = parse_line(line(obj))
    assert isinstance(ev, ResultEvent)
    assert ev.is_error and ev.subtype == "error_during_execution"
    assert ev.result == "boom; bang" and ev.errors == ["boom", "bang"]
    assert ev.total_cost_usd == 0.0 and ev.usage == Usage()


def test_result_minimal_and_bad_types() -> None:
    [ev] = parse_line('{"type":"result","usage":"x","total_cost_usd":"1","duration_ms":1.9,"is_error":1}')
    assert isinstance(ev, ResultEvent)
    assert ev.result == "" and ev.usage == Usage() and ev.total_cost_usd is None
    assert ev.duration_ms == 1 and ev.is_error is False and ev.model_usage == {}


def test_rate_limit_event() -> None:
    info = {"status": "allowed_warning", "resetsAt": 1764435600, "rateLimitType": "five_hour",
            "utilization": 0.91, "unifiedRateLimitFallbackAvailable": False, "isUsingOverage": False}
    [ev] = parse_line(line({"type": "rate_limit_event", "rate_limit_info": info, "uuid": "u", "session_id": "s"}))
    assert ev == RateLimit(info=info)
    [ev2] = parse_line('{"type":"rate_limit_event"}')
    assert ev2 == RateLimit(info={})


@pytest.mark.parametrize("raw", [
    "not json", "{", "[1,2]", '"str"', "42", "null", '{"type":"stream_event","event":{}}',
    '{"no_type":1}', '{"type":"prompt_suggestion","suggestion":"x"}', "[" * 100000 + "]" * 100000,
])
def test_garbage_is_unknown(raw: str) -> None:
    [ev] = parse_line(raw)
    assert isinstance(ev, UnknownEvent)
    assert ev.raw == raw[:MAX_RAW_CHARS]


def test_unknown_raw_truncated_to_2000_chars() -> None:
    assert MAX_RAW_CHARS == 2000
    big = '{"type":"stream_event","event":{"delta":"' + "ж" * 5000 + '"}}'
    [ev] = parse_line(big)
    assert isinstance(ev, UnknownEvent) and ev.raw == big[:2000] and len(ev.raw) == 2000
    assert UnknownEvent("x" * 2001).raw == "x" * 2000
    assert UnknownEvent("short").raw == "short"
    dec = StreamDecoder()
    [ev2] = dec.feed(("{" * 3000 + "\n").encode("utf-8"))
    assert isinstance(ev2, UnknownEvent) and len(ev2.raw) == 2000


def test_tool_result_text_is_public() -> None:
    assert tool_result_text("plain") == "plain"
    assert tool_result_text([{"type": "text", "text": "a"}, {"type": "image", "source": {}}]) == "a\n[image]"
    assert tool_result_text(None) == ""


def test_blank_lines() -> None:
    assert parse_line("") == []
    assert parse_line("  \r\n") == []


def test_decoder_partial_lines_and_crlf() -> None:
    data = (line(INIT) + "\r\n" + line(RESULT_OK) + "\n").encode("utf-8")
    dec = StreamDecoder()
    got: list = []
    for i in range(0, len(data), 7):  # splits inside multi-byte UTF-8 characters too
        got += dec.feed(data[i:i + 7])
    got += dec.flush()
    assert [type(e) for e in got] == [SystemInit, ResultEvent]
    assert got[1].result == "Готово."


def test_decoder_invalid_utf8_replaced() -> None:
    dec = StreamDecoder()
    raw = b'{"type":"assistant","message":{"content":[{"type":"text","text":"a\xff\xfeb"}]}}\n'
    [ev] = dec.feed(raw)
    assert ev == AssistantText("a\ufffd\ufffdb")


def test_decoder_flush_partial_tail() -> None:
    dec = StreamDecoder()
    assert dec.feed(b'{"type":"assistant","mess') == []
    [ev] = dec.flush()
    assert isinstance(ev, UnknownEvent) and ev.raw.startswith('{"type":"assistant"')
    assert dec.flush() == []


def test_decoder_empty_feed_and_blank_lines() -> None:
    dec = StreamDecoder()
    assert dec.feed(b"") == []
    assert dec.feed(b"\n\r\n  \n") == []


def test_decoder_too_long_line_streamed() -> None:
    dec = StreamDecoder(max_line_bytes=1000)
    events = dec.feed(b'{"type":"x","pad":"' + b"a" * 600)
    assert events == []
    events = dec.feed(b"a" * 600)
    assert len(events) == 1 and isinstance(events[0], UnknownEvent)
    assert events[0].raw.startswith("<line too long>")
    assert len(events[0].raw) < 300
    assert dec.feed(b"b" * 5000) == []  # still discarding the same line
    tail = dec.feed(b'"}\n' + line(RESULT_OK).encode("utf-8") + b"\n")
    assert [type(e) for e in tail] == [ResultEvent]


def test_decoder_too_long_line_in_one_chunk() -> None:
    dec = StreamDecoder(max_line_bytes=100)
    events = dec.feed(b"x" * 500 + b"\n" + b'{"type":"rate_limit_event","rate_limit_info":{}}\n')
    assert isinstance(events[0], UnknownEvent) and events[0].raw.startswith("<line too long>")
    assert events[1] == RateLimit(info={})


def test_decoder_default_cap_is_10mb() -> None:
    dec = StreamDecoder()
    big = b"z" * (10 * 1024 * 1024 + 1)
    [ev] = dec.feed(big)
    assert isinstance(ev, UnknownEvent)
    assert dec.feed(b"\n") == []


def test_decoder_many_small_feeds_without_newline_is_linear() -> None:
    dec = StreamDecoder()
    payload = '{"type":"assistant","message":{"content":[{"type":"text","text":"' + "й" * 50000 + '"}]}}\n'
    data = payload.encode("utf-8")
    got: list = []
    for i in range(0, len(data), 64):
        got += dec.feed(data[i:i + 64])
    assert got == [AssistantText("й" * 50000)]


def test_task_events_union() -> None:
    ev = events.TaskFinished("t1", "success", "ok", "ok!", "haiku", 10, Usage(), None, [])
    assert isinstance(ev, events.TaskEvent)
    for e in (events.TaskQuestion("t", "c", "q?", ["a"], True), events.TaskConfirm("t", "c", "PowerShell", "s"),
              events.TaskPaused("t", 3.5), events.TaskResumed("t"), events.RateLimitInfo({}),
              events.SessionStatus("haiku", "ready", ""), events.TaskToolCall("t", "App", {}, None),
              events.TaskStep("t", "крок"), events.TaskStarted("t", "haiku")):
        assert isinstance(e, events.TaskEvent)
