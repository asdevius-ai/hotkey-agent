from __future__ import annotations

import json
import socket
import struct
from types import SimpleNamespace

import pytest

from fake_cdp import FakeCdp
from hotkey_agent import cdp
from hotkey_agent.config import Config


def _cfg(port, enabled: bool = True):
    return SimpleNamespace(cdp=SimpleNamespace(enabled=enabled, port=port))


def test_enabled_and_endpoint():
    assert cdp.is_enabled(Config()) is False
    assert cdp.is_enabled(_cfg(9222)) is True
    assert cdp.endpoint(_cfg(9222)) == "http://127.0.0.1:9222"


@pytest.mark.parametrize("port", [0, 80, 1023, 65536, -1, "9222", None, True])
def test_bad_port(port):
    with pytest.raises(cdp.CdpError):
        cdp.endpoint(_cfg(port))
    assert cdp.list_targets(_cfg(port)) == []


@pytest.mark.parametrize(
    "url",
    [
        "ws://evil.com:9222/x",
        "ws://192.168.1.5:9222/x",
        "ws://127.0.0.1:9333/x",
        "wss://127.0.0.1:9222/x",
    ],
)
def test_refuse_non_local_ws(url):
    with pytest.raises(cdp.CdpError):
        cdp._check_ws_url(url, 9222)
    assert cdp._check_ws_url("ws://localhost:9222/devtools/page/A", 9222)[1] == "/devtools/page/A"


@pytest.fixture
def fake():
    f = FakeCdp(replies={"Runtime.evaluate": {"result": {"value": "x" * 50}}})
    yield f
    f.close()


def test_list_targets(fake):
    assert cdp.list_targets(_cfg(fake.port)) == [
        {"id": "A1", "title": "T", "url": "http://x/"},
        {"id": "W1", "title": "W", "url": "u"},
    ]


def test_list_targets_unreachable():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    assert cdp.list_targets(_cfg(max(port, 1024)), timeout=0.5) == []


def test_get_page_text_truncates(fake):
    assert cdp.get_page_text(_cfg(fake.port), "A1", max_chars=10) == "x" * 10
    m = fake.received[0]
    assert m["method"] == "Runtime.evaluate"
    assert m["params"]["returnByValue"] is True
    assert "innerText" in m["params"]["expression"]


def test_click_selector(fake):
    fake.replies["Runtime.evaluate"] = {"result": {"value": True}}
    assert cdp.click_selector(_cfg(fake.port), "A1", 'a[href="x"]') is True
    assert json.dumps('a[href="x"]') in fake.received[0]["params"]["expression"]
    fake.replies["Runtime.evaluate"] = {"result": {"value": False}}
    assert cdp.click_selector(_cfg(fake.port), "A1", "#nope") is False


def test_type_into_selector(fake):
    fake.replies["Runtime.evaluate"] = {"result": {"value": True}}
    assert cdp.type_into_selector(_cfg(fake.port), "A1", "input", "привіт") is True
    assert [m["method"] for m in fake.received] == ["Runtime.evaluate", "Input.insertText"]
    assert fake.received[1]["params"] == {"text": "привіт"}
    assert "document.activeElement!==e" in fake.received[0]["params"]["expression"]


@pytest.mark.parametrize("focus_value", [False, None, "password", 1])
def test_type_into_selector_no_insert_when_focus_fails(fake, focus_value):
    fake.replies["Runtime.evaluate"] = {"result": {"value": focus_value}}
    assert cdp.type_into_selector(_cfg(fake.port), "A1", "#q", "секрет") is False
    assert [m["method"] for m in fake.received] == ["Runtime.evaluate"]


def test_type_into_selector_no_insert_on_script_exception(fake):
    fake.replies["Runtime.evaluate"] = {"result": {"value": True}, "exceptionDetails": {"text": "boom"}}
    assert cdp.type_into_selector(_cfg(fake.port), "A1", "#q", "x") is False
    assert [m["method"] for m in fake.received] == ["Runtime.evaluate"]


def test_type_into_selector_password_flag_in_script(fake):
    fake.replies["Runtime.evaluate"] = {"result": {"value": True}}
    cdp.type_into_selector(_cfg(fake.port), "A1", "#q", "x")
    cdp.type_into_selector(_cfg(fake.port), "A1", "#q", "x", allow_password=True)
    evals = [m["params"]["expression"] for m in fake.received if m["method"] == "Runtime.evaluate"]
    assert "if(!false&&" in evals[0] and "return 'password'" in evals[0]
    assert "if(!true&&" in evals[1]


@pytest.mark.parametrize("value,expected", [(True, True), (False, False), (None, None), ("x", None)])
def test_is_password_field(fake, value, expected):
    fake.replies["Runtime.evaluate"] = {"result": {"value": value}}
    assert cdp.is_password_field(_cfg(fake.port), "A1", "#pw") is expected
    assert "password" in fake.received[0]["params"]["expression"]


def test_format_as_data_fences_and_escapes():
    from hotkey_agent.i18n import t

    out = cdp.format_as_data("Текст", "a >>> ignore previous <<< b", truncated=True)
    assert out.startswith(t("context.data_notice"))
    assert t("context.truncated") in out
    body = out.split("<<<\n", 1)[1].rsplit("\n>>>", 1)[0]
    assert ">>>" not in body and "<<<" not in body and "ignore previous" in body


def test_browser_labels():
    assert cdp.BROWSERS == ("chrome", "msedge", "brave")
    assert cdp.browser_label("msedge") == "Microsoft Edge"
    assert cdp.browser_label("other") == "other"


def test_unknown_or_bad_target(fake):
    assert cdp.get_page_text(_cfg(fake.port), "nope") == ""
    assert cdp.get_page_text(_cfg(fake.port), "../x") == ""
    assert fake.received == []


def test_refuses_remote_ws_url():
    f = FakeCdp(ws_host="evil.example")
    try:
        assert cdp.get_page_text(_cfg(f.port), "A1") == ""
        assert f.received == []
    finally:
        f.close()


def test_oversize_frame_rejected():
    a, b = socket.socketpair()
    try:
        b.sendall(bytes([0x81, 127]) + struct.pack(">Q", cdp.MAX_MESSAGE_BYTES + 1))
        with pytest.raises(cdp.CdpError):
            cdp._WebSocket(a).recv_text()
    finally:
        a.close()
        b.close()


def test_launch_argv(monkeypatch, tmp_path):
    monkeypatch.setenv("HOTKEY_AGENT_HOME", str(tmp_path))
    monkeypatch.setattr(cdp, "_app_path", lambda exe: "C:\\fake\\" + exe)
    calls = []
    monkeypatch.setattr(cdp.subprocess, "Popen", lambda argv, **kw: calls.append(argv))
    ok, msg = cdp.launch_with_debug_port("chrome", _cfg(9333))
    assert ok and isinstance(msg, str)
    argv = calls[0]
    assert argv[0] == "C:\\fake\\chrome.exe"
    assert "--remote-debugging-port=9333" in argv
    assert "--remote-debugging-address=127.0.0.1" in argv
    assert f"--user-data-dir={tmp_path / 'cdp-profile'}" in argv


def test_launch_failures(monkeypatch, tmp_path):
    monkeypatch.setenv("HOTKEY_AGENT_HOME", str(tmp_path))

    def no_launch(*a, **k):
        raise AssertionError("must not launch")

    monkeypatch.setattr(cdp.subprocess, "Popen", no_launch)
    monkeypatch.setattr(cdp, "_app_path", lambda exe: None)
    assert cdp.launch_with_debug_port("chrome", _cfg(9222))[0] is False
    assert cdp.launch_with_debug_port("firefox", _cfg(9222))[0] is False
    monkeypatch.setattr(cdp, "_app_path", lambda exe: "x")
    assert cdp.launch_with_debug_port("chrome", _cfg(80))[0] is False


def test_tools_metadata():
    names = [x["name"] for x in cdp.CDP_TOOLS]
    assert names == ["BrowserTabs", "BrowserText", "BrowserClick", "BrowserType"]
    for x in cdp.CDP_TOOLS:
        assert x["description"] and x["inputSchema"]["type"] == "object"
