"""Fake Chromium DevTools endpoint for tests: HTTP /json/list plus a WebSocket on one 127.0.0.1 port.

`replies` maps a CDP method to its result; a callable value gets the request message and returns the
result (lets a test answer different Runtime.evaluate expressions differently). Never touches a browser.

`Page.getFrameTree` (main frame of the connected target, with the target's URL) and
`Page.createIsolatedWorld` (context id `ISOLATED_CTX`) are answered by default; a reply callable can tell an
isolated-world evaluation (`params["contextId"] == ISOLATED_CTX`) from a main-world one.
"""

from __future__ import annotations

import base64
import hashlib
import json
import struct
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from hotkey_agent import cdp

ISOLATED_CTX = 7

# Targets of /json/list besides A1 / W1: privileged pages that must never be listed or touched.
PRIVILEGED = [
    ("C1", "page", "chrome://settings/"),
    ("E1", "page", "chrome-extension://abcdefghijklmnop/popup.html"),
    ("D1", "page", "devtools://devtools/bundled/inspector.html"),
    ("G1", "page", "edge://settings/"),
    ("B1", "page", "brave://wallet/"),
    ("V1", "page", "view-source:http://x/"),
]


class FakeCdp:
    """HTTP /json/list plus a WebSocket endpoint on one 127.0.0.1 port."""

    def __init__(self, ws_host="127.0.0.1", replies=None):
        self.received: list[dict] = []
        self.replies = replies or {}
        outer = self
        self.urls = {"A1": "http://x/", "W1": "about:blank", **{tid: url for tid, _k, url in PRIVILEGED}}

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                port = self.server.server_address[1]
                if self.path == "/json/list":
                    items = [
                        {"id": "A1", "type": "page", "title": "T", "url": "http://x/",
                         "webSocketDebuggerUrl": f"ws://{ws_host}:{port}/devtools/page/A1"},
                        {"id": "W1", "type": "webview", "title": "W", "url": "about:blank",
                         "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/page/W1"},
                        {"id": "S1", "type": "service_worker", "title": "", "url": ""},
                        *({"id": tid, "type": kind, "title": tid, "url": url,
                           "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/page/{tid}"}
                          for tid, kind, url in PRIVILEGED),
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
        target = h.path.rsplit("/", 1)[-1]
        defaults = {
            "Page.getFrameTree": {"frameTree": {"frame": {"id": "F-" + target, "url": self.urls.get(target, "")}}},
            "Page.createIsolatedWorld": {"executionContextId": ISOLATED_CTX},
        }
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
            result = self.replies.get(msg["method"], defaults.get(msg["method"], {}))
            if callable(result):
                result = result(msg)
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
