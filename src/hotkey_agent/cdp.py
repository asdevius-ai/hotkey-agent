"""Optional Chromium/Electron control through the DevTools protocol (CDP).

Off by default. Talks ONLY to 127.0.0.1. Stdlib only: urllib for the HTTP endpoints and a minimal
RFC 6455 WebSocket client (text frames, masked client frames, max message 8 MB).
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import socket
import struct
import subprocess
import time
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import urlparse
from urllib.request import ProxyHandler, Request, build_opener

from hotkey_agent.i18n import t
from hotkey_agent.paths import app_dir

log = logging.getLogger(__name__)

LOCAL_HOST = "127.0.0.1"
MAX_MESSAGE_BYTES = 8 * 1024 * 1024
PAGE_TEXT_MAX = 20000  # BrowserText never returns more characters than this
PAGE_TEXT_DEFAULT = 8000
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_BROWSER_EXES = {"chrome": "chrome.exe", "msedge": "msedge.exe", "brave": "brave.exe"}
BROWSERS: tuple[str, ...] = tuple(_BROWSER_EXES)  # ids accepted by launch_with_debug_port
# Only ordinary web pages / local files are ever listed or touched; chrome://, edge://, brave://,
# devtools://, chrome-extension://, view-source:, data:, javascript: ... targets are refused.
_ALLOWED_SCHEMES = frozenset({"http", "https", "file"})
ISOLATED_WORLD = "hotkey-agent"  # our checks run here: page scripts cannot override its JS globals


class CdpError(Exception):
    pass


# ---------------------------------------------------------------- config helpers

def is_enabled(cfg: Any) -> bool:
    return bool(getattr(getattr(cfg, "cdp", None), "enabled", False))


def _port(cfg: Any) -> int:
    port = getattr(cfg.cdp, "port", None)
    if isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 65535:
        raise CdpError(f"invalid CDP port: {port!r}")
    return port


def endpoint(cfg: Any) -> str:
    return f"http://{LOCAL_HOST}:{_port(cfg)}"


# ---------------------------------------------------------------- HTTP

def _http_get_json(cfg: Any, path: str, timeout: float) -> Any:
    opener = build_opener(ProxyHandler({}))  # never go through a proxy
    req = Request(endpoint(cfg) + path)
    with opener.open(req, timeout=timeout) as resp:
        data = resp.read(MAX_MESSAGE_BYTES + 1)
    if len(data) > MAX_MESSAGE_BYTES:
        raise CdpError("response too large")
    return json.loads(data.decode("utf-8"))


def is_allowed_target_url(url: Any) -> bool:
    """True for http(s):// and file:// pages and exactly about:blank; everything else is refused."""
    if not isinstance(url, str):
        return False
    if url == "about:blank":
        return True
    try:
        scheme = urlparse(url).scheme.lower()
    except ValueError:
        return False
    return scheme in _ALLOWED_SCHEMES


def _raw_targets(cfg: Any, timeout: float) -> list[dict]:
    """Page / webview targets with an allowed URL (the single filter for every Browser* operation)."""
    data = _http_get_json(cfg, "/json/list", timeout)
    if not isinstance(data, list):
        return []
    return [d for d in data if isinstance(d, dict) and d.get("type") in ("page", "webview")
            and is_allowed_target_url(d.get("url"))]


def list_targets(cfg: Any, timeout: float = 2) -> list[dict]:
    try:
        raw = _raw_targets(cfg, timeout)
    except (OSError, ValueError, CdpError) as exc:
        log.debug("cdp list_targets failed: %s", exc)
        return []
    out = []
    for d in raw:
        tid = d.get("id")
        if isinstance(tid, str) and _ID_RE.match(tid):
            out.append({"id": tid, "title": str(d.get("title", "")), "url": str(d.get("url", ""))})
    return out


# ---------------------------------------------------------------- WebSocket

def _check_ws_url(url: str, port: int) -> tuple[str, str]:
    p = urlparse(url)
    if p.scheme != "ws" or p.hostname not in (LOCAL_HOST, "localhost") or p.port != port:
        raise CdpError("refusing non-local websocket url")
    path = p.path or "/"
    if p.query:
        path += "?" + p.query
    return p.hostname, path


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise CdpError("connection closed")
        buf += chunk
    return bytes(buf)


def _mask(data: bytes, key: bytes) -> bytes:
    return bytes(b ^ key[i % 4] for i, b in enumerate(data))


class _WebSocket:
    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock

    @classmethod
    def connect(cls, url: str, port: int, timeout: float) -> _WebSocket:
        host, path = _check_ws_url(url, port)
        sock = socket.create_connection((LOCAL_HOST, port), timeout=timeout)
        try:
            key = base64.b64encode(os.urandom(16)).decode()
            req = (
                f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
                f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            )
            sock.sendall(req.encode("ascii"))
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = sock.recv(1)
                if not chunk:
                    raise CdpError("handshake failed")
                head += chunk
                if len(head) > 16384:
                    raise CdpError("handshake too large")
            lines = head.decode("latin-1").split("\r\n")
            if " 101" not in lines[0]:
                raise CdpError("handshake rejected")
            expected = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()
            hdrs = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    hdrs[k.strip().lower()] = v.strip()
            if hdrs.get("sec-websocket-accept") != expected:
                raise CdpError("bad websocket accept")
        except BaseException:
            sock.close()
            raise
        return cls(sock)

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._sock.close()

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        n = len(payload)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        key = os.urandom(4)
        self._sock.sendall(head + key + _mask(payload, key))

    def send_text(self, text: str) -> None:
        data = text.encode("utf-8")
        if len(data) > MAX_MESSAGE_BYTES:
            raise CdpError("message too large")
        self._send_frame(0x1, data)

    def recv_text(self) -> str:
        msg = bytearray()
        started = False
        while True:
            b1, b2 = _recv_exact(self._sock, 2)
            fin, opcode = bool(b1 & 0x80), b1 & 0x0F
            masked, n = bool(b2 & 0x80), b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", _recv_exact(self._sock, 2))[0]
            elif n == 127:
                n = struct.unpack(">Q", _recv_exact(self._sock, 8))[0]
            if n > MAX_MESSAGE_BYTES or len(msg) + n > MAX_MESSAGE_BYTES:
                raise CdpError("message too large")
            key = _recv_exact(self._sock, 4) if masked else b""
            payload = _recv_exact(self._sock, n)
            if masked:
                payload = _mask(payload, key)
            if opcode == 0x8:
                raise CdpError("connection closed by peer")
            if opcode == 0x9:
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x1 and not started:
                started = True
            elif not (opcode == 0x0 and started):
                raise CdpError("unsupported websocket frame")
            msg += payload
            if fin:
                return msg.decode("utf-8")


@contextlib.contextmanager
def _session(cfg: Any, target_id: str, timeout: float = 5) -> Iterator[Callable[[str, dict], dict]]:
    """One WebSocket connection to a target; yields ``command(method, params) -> result``."""
    if not isinstance(target_id, str) or not _ID_RE.match(target_id):
        raise CdpError("invalid target id")
    port = _port(cfg)
    target = next((d for d in _raw_targets(cfg, timeout) if d.get("id") == target_id), None)
    if target is None:
        raise CdpError("target not found")
    ws = _WebSocket.connect(str(target.get("webSocketDebuggerUrl", "")), port, timeout)
    counter = [0]

    def command(method: str, params: dict) -> dict:
        counter[0] += 1
        i = counter[0]
        ws.send_text(json.dumps({"id": i, "method": method, "params": params}))
        deadline = time.monotonic() + timeout
        while True:
            if time.monotonic() > deadline:
                raise CdpError("no reply in time")
            msg = json.loads(ws.recv_text())
            if not isinstance(msg, dict) or msg.get("id") != i:
                continue  # event or unrelated
            if "error" in msg:
                raise CdpError(str(msg["error"]))
            return msg.get("result") or {}

    try:
        yield command
    finally:
        ws.close()


def _isolated_context(command: Callable[[str, dict], dict]) -> int:
    """Create our isolated world in the target's main frame and return its execution context id.

    The DOM is shared with the page, but JS globals and prototypes are not: a page that overrides
    ``document.querySelector``, ``HTMLElement.prototype.focus`` or the ``activeElement`` / ``type`` getters
    in its own world cannot change what our checks see. The frame URL is re-checked here (the target may
    have navigated to a chrome:// page since it was listed)."""
    tree = command("Page.getFrameTree", {}).get("frameTree")
    frame = tree.get("frame") if isinstance(tree, dict) else None
    frame_id = frame.get("id") if isinstance(frame, dict) else None
    if not isinstance(frame_id, str) or not frame_id:
        raise CdpError("no main frame")
    if not is_allowed_target_url(frame.get("url")):
        raise CdpError("refusing target url")
    ctx = command("Page.createIsolatedWorld", {"frameId": frame_id, "worldName": ISOLATED_WORLD})
    ctx_id = ctx.get("executionContextId")
    if isinstance(ctx_id, bool) or not isinstance(ctx_id, int):
        raise CdpError("no isolated context")
    return ctx_id


def _evaluate(command: Callable[[str, dict], dict], ctx_id: int, expression: str) -> Any:
    res = command("Runtime.evaluate", {"expression": expression, "contextId": ctx_id, "returnByValue": True})
    if "exceptionDetails" in res:
        raise CdpError("script exception")
    return (res.get("result") or {}).get("value")


def _eval_value(cfg: Any, target_id: str, expression: str) -> Any:
    """Evaluate in our isolated world of the target's main frame (never in the page's own world)."""
    with _session(cfg, target_id) as command:
        return _evaluate(command, _isolated_context(command), expression)


# ---------------------------------------------------------------- operations

def get_page_text(cfg: Any, target_id: str, max_chars: int = 8000) -> str:
    try:
        val = _eval_value(cfg, target_id, "document.body ? document.body.innerText : ''")
    except (OSError, ValueError, CdpError) as exc:
        log.debug("cdp get_page_text failed: %s", exc)
        return ""
    return val[: max(0, max_chars)] if isinstance(val, str) else ""


def click_selector(cfg: Any, target_id: str, css_selector: str) -> bool:
    expr = (
        f"(()=>{{const e=document.querySelector({json.dumps(css_selector)});"
        "if(!e)return false;e.click();return true}})()"
    )
    try:
        return _eval_value(cfg, target_id, expr) is True
    except (OSError, ValueError, CdpError) as exc:
        log.debug("cdp click_selector failed: %s", exc)
        return False


# JS predicate: element `e` is a password field (type=password or an autocomplete password hint).
_IS_PASSWORD_JS = (
    "(e instanceof HTMLInputElement&&(String(e.type).toLowerCase()==='password'"
    "||/password/i.test(String(e.autocomplete||''))))"
)


def is_password_field(cfg: Any, target_id: str, css_selector: str) -> bool | None:
    """True / False for the element matched by the selector; None when unknown (no element, error)."""
    expr = (
        f"(()=>{{const e=document.querySelector({json.dumps(css_selector)});"
        f"if(!e)return null;return {_IS_PASSWORD_JS}}})()"
    )
    try:
        val = _eval_value(cfg, target_id, expr)
    except (OSError, ValueError, CdpError) as exc:
        log.debug("cdp is_password_field failed: %s", exc)
        return None
    return val if isinstance(val, bool) else None


def type_into_selector(cfg: Any, target_id: str, css_selector: str, text: str,
                       allow_password: bool = False) -> bool:
    """Focus the element, then insert the text. Nothing is inserted unless the element really got the
    focus; a password field is refused unless ``allow_password`` (checked in the same step as the focus,
    so a page that swaps the field in between cannot get the text)."""
    focus = (
        f"(()=>{{const e=document.querySelector({json.dumps(css_selector)});"
        "if(!e)return false;e.focus();if(document.activeElement!==e)return false;"
        f"if(!{json.dumps(bool(allow_password))}&&{_IS_PASSWORD_JS})return 'password';return true}})()"
    )
    try:
        with _session(cfg, target_id) as command:
            if _evaluate(command, _isolated_context(command), focus) is not True:
                return False
            command("Input.insertText", {"text": text})
    except (OSError, ValueError, CdpError) as exc:
        log.debug("cdp type_into_selector failed: %s", exc)
        return False
    return True


# ---------------------------------------------------------------- tool output as data

DATA_OPEN = "<<<"
DATA_CLOSE = ">>>"


def format_as_data(label: str, text: str, truncated: bool = False) -> str:
    """Page-controlled text for the model, fenced and marked as DATA (same notice as the context block)."""
    body = text.replace(DATA_OPEN, "<<​<").replace(DATA_CLOSE, ">>​>")
    mark = f" {t('context.truncated')}" if truncated else ""
    return f"{t('context.data_notice')}\n\n{label}{mark}:\n{DATA_OPEN}\n{body}\n{DATA_CLOSE}"


# ---------------------------------------------------------------- launching

def _app_path(exe: str) -> str | None:
    """Look up an executable in the App Paths registry keys."""
    try:
        import winreg
    except ImportError:
        return None
    sub = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, sub) as key:
                value, _ = winreg.QueryValueEx(key, "")
        except OSError:
            continue
        if isinstance(value, str) and os.path.isfile(value):
            return value
    return None


def build_launch_argv(exe_path: str, cfg: Any) -> list[str]:
    return [
        exe_path,
        f"--remote-debugging-port={_port(cfg)}",
        f"--remote-debugging-address={LOCAL_HOST}",
        f"--user-data-dir={app_dir() / 'cdp-profile'}",
    ]


def browser_label(browser: str) -> str:
    """Display name of a browser id from BROWSERS (the id itself when unknown)."""
    key = str(browser).lower()
    return t(f"cdp.browser.{key}") if key in _BROWSER_EXES else str(browser)


def launch_with_debug_port(browser: str, cfg: Any) -> tuple[bool, str]:
    """Start a browser with a debug port. Call ONLY from an explicit user action in settings."""
    exe = _BROWSER_EXES.get(str(browser).lower())
    if exe is None:
        return False, t("cdp.launch.unknown_browser")
    name = browser_label(browser)
    try:
        port = _port(cfg)
    except CdpError:
        return False, t("cdp.launch.bad_port")
    path = _app_path(exe)
    if not path:
        return False, t("cdp.launch.not_found", browser=name)
    try:
        argv = build_launch_argv(path, cfg)
        subprocess.Popen(argv, close_fds=True)
    except (OSError, ValueError) as exc:
        log.warning("cdp launch failed: %s", type(exc).__name__)
        return False, t("cdp.launch.failed", browser=name)
    return True, t("cdp.launch.ok", browser=name, port=port)


# ---------------------------------------------------------------- MCP tool metadata

_TARGET = {"type": "string", "description": "id вкладки з BrowserTabs"}

CDP_TOOLS: list[dict] = [
    {
        "name": "BrowserTabs",
        "description": (
            "Показати відкриті вкладки браузера (id, заголовок, адреса). "
            "Працює лише з браузером, запущеним з портом налагодження."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "BrowserText",
        "description": "Отримати видимий текст вкладки браузера за її id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_id": _TARGET,
                "max_chars": {"type": "integer", "minimum": 1, "maximum": PAGE_TEXT_MAX,
                              "default": PAGE_TEXT_DEFAULT},
            },
            "required": ["target_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "BrowserClick",
        "description": "Клікнути елемент вкладки браузера за CSS-селектором.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_id": _TARGET,
                "css_selector": {"type": "string", "description": "CSS-селектор елемента"},
            },
            "required": ["target_id", "css_selector"],
            "additionalProperties": False,
        },
    },
    {
        "name": "BrowserType",
        "description": "Ввести текст в елемент вкладки браузера (за CSS-селектором).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_id": _TARGET,
                "css_selector": {"type": "string", "description": "CSS-селектор поля вводу"},
                "text": {"type": "string", "description": "Текст для введення"},
            },
            "required": ["target_id", "css_selector", "text"],
            "additionalProperties": False,
        },
    },
]
