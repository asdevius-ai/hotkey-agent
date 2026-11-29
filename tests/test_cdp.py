from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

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


class _Fake:
    """HTTP /json/list plus a WebSocket endpoint on one 127.0.0.1 port."""

    def __init__(self, ws_host="127.0.0.1", replies=None):
        self.received: list[dict] = []
        self.replies = replies or {}
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                port = self.server.server_address[1]
                if self.path == "/json/list":
                    items = [
                        {"id": "A1", "type": "page", "title": "T", "url": "http://x/",
                         "webSocketDebuggerUrl": f"ws://{ws_host}:{port}/devtools/page/A1"},
                        {"id": "W1", "type": "webview", "title": "W", "url": "u",
                         "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/page/W1"},
                        {"id": "S1", "type": "service_worker", "title": "", "url": ""},
                    ]
                    body = json.dumps(items).encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path.startswith("/devtools/page/"):
                    outer._ws(self)

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def _ws(self, h):
        key = h.headers["Sec-WebSocket-Key"]
        acc = base64.b64encode(hashlib.sha1((key + cdp._WS_GUID).encode()).digest()).decode()
        h.wfile.write(
            (
                "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {acc}\r\n\r\n"
            ).encode()
        )
        h.wfile.flush()
        sock = h.connection
        while True:
            try:
                _b1, b2 = cdp._recv_exact(sock, 2)
            except (cdp.CdpError, OSError):
                return
            assert b2 & 0x80, "client frames must be masked"
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", cdp._recv_exact(sock, 2))[0]
            key4 = cdp._recv_exact(sock, 4)
            msg = json.loads(cdp._mask(cdp._recv_exact(sock, n), key4))
            self.received.append(msg)
            self._send(sock, json.dumps({"method": "Some.event", "params": {}}))
            result = self.replies.get(msg["method"], {})
            self._send(sock, json.dumps({"id": msg["id"], "result": result}))

    @staticmethod
    def _send(sock, text):
        data = text.encode()
        head = bytes([0x81])
        if len(data) < 126:
            head += bytes([len(data)])
        else:
            head += bytes([126]) + struct.pack(">H", len(data))
        sock.sendall(head + data)

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def fake():
    f = _Fake(replies={"Runtime.evaluate": {"result": {"value": "x" * 50}}})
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


def test_unknown_or_bad_target(fake):
    assert cdp.get_page_text(_cfg(fake.port), "nope") == ""
    assert cdp.get_page_text(_cfg(fake.port), "../x") == ""
    assert fake.received == []


def test_refuses_remote_ws_url():
    f = _Fake(ws_host="evil.example")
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
