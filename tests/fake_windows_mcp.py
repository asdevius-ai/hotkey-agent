"""Fake Windows-MCP stdio server for proxy tests (stdlib only, never touches the desktop).

Tools: Click, Type, PowerShell, Snapshot, Clipboard, Process, Screenshot (any other name is answered the
same way). Every call returns one text block: JSON {"tool", "args", "pid"} (the arguments exactly as
received).
Env:
  FAKE_WMCP_CRASH_TOOL   exit(5) without answering when this tool is called
  FAKE_WMCP_ERROR_TOOL   answer this tool with a JSON-RPC error
  FAKE_WMCP_SERVER_REQ   "1": before answering a call, send ping + roots/list requests to the client and
                         put their replies into the result ("client_replies")
  FAKE_WMCP_LOG          append every received message (one JSON per line) to this file
  FAKE_WMCP_HUGE_TOOL    answer this tool with a result line of FAKE_WMCP_HUGE_BYTES (default 70 MB)
  FAKE_WMCP_STDERR       write this text (one line) to stderr at start
  FAKE_WMCP_SLOW_TOOL    answer this tool only after FAKE_WMCP_SLOW_S seconds (default 2); other messages
                         are still served meanwhile
  FAKE_WMCP_CANCEL       for a slow call cancelled with notifications/cancelled: "answer" (default) =
                         answer at once with error code 0 "Request cancelled" (what the MCP SDK does),
                         "ignore" = never answer it
"""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time

TOOLS = ["Click", "Type", "PowerShell", "Snapshot", "Clipboard", "Process", "Screenshot"]

_in = sys.stdin.buffer
_out = sys.stdout.buffer
_inbox: queue.Queue[dict | None] = queue.Queue()


def send(msg: dict) -> None:
    _out.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
    _out.flush()


def log(msg: dict) -> None:
    path = os.environ.get("FAKE_WMCP_LOG")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(msg, ensure_ascii=False) + "\n")


def _reader() -> None:
    while True:
        line = _in.readline()
        if not line:
            _inbox.put(None)
            return
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if isinstance(msg, dict):
            log(msg)
            _inbox.put(msg)


def read(timeout: float | None = None) -> dict | None:
    """Next message; None at EOF. Raises queue.Empty after `timeout`."""
    msg = _inbox.get(timeout=timeout)
    if msg is None:
        _inbox.put(None)  # stay at EOF
    return msg


def tool_spec(name: str) -> dict:
    return {"name": name, "description": f"fake {name}",
            "inputSchema": {"type": "object", "properties": {}}}


def ask_client(next_id: list[int]) -> dict:
    replies: dict = {}
    for method in ("ping", "roots/list"):
        next_id[0] += 1
        rid = f"srv-{next_id[0]}"
        send({"jsonrpc": "2.0", "id": rid, "method": method})
        while True:
            msg = read()
            if msg is None:
                sys.exit(0)
            if msg.get("id") == rid and "method" not in msg:
                replies[method] = msg.get("result", {"error": msg.get("error")})
                break
    return replies


def echo_result(rid, name, params: dict, extra: dict | None = None) -> dict:
    body: dict = {"tool": name, "args": params.get("arguments"), "pid": os.getpid()}
    body.update(extra or {})
    return {"jsonrpc": "2.0", "id": rid, "result": {
        "content": [{"type": "text", "text": json.dumps(body, ensure_ascii=False)}], "isError": False}}


def main() -> int:
    next_id = [0]
    slow: dict = {}   # rid -> (due monotonic, answer)
    if os.environ.get("FAKE_WMCP_STDERR"):
        sys.stderr.write(os.environ["FAKE_WMCP_STDERR"] + "\n")
        sys.stderr.flush()
    threading.Thread(target=_reader, daemon=True).start()
    while True:
        if slow:
            now = time.monotonic()
            for rid in [r for r, (due, _a) in slow.items() if due <= now]:
                send(slow.pop(rid)[1])
            timeout = max(0.0, min(due for due, _a in slow.values()) - now) if slow else None
        else:
            timeout = None
        try:
            msg = read(timeout)
        except queue.Empty:
            continue
        if msg is None:
            return 0
        method, rid = msg.get("method"), msg.get("id")
        params = msg.get("params") or {}
        if rid is None:
            if method == "notifications/cancelled" and params.get("requestId") in slow:
                slow.pop(params["requestId"])
                if os.environ.get("FAKE_WMCP_CANCEL", "answer") == "answer":
                    send({"jsonrpc": "2.0", "id": params["requestId"],
                          "error": {"code": 0, "message": "Request cancelled"}})
            continue  # notification
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": params.get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {"listChanged": True}, "resources": {}, "prompts": {}},
                "serverInfo": {"name": "fake-windows-mcp", "version": "9.9.9"},
                "instructions": "fake"}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": rid, "result": {"tools": [tool_spec(n) for n in TOOLS]}})
        elif method == "tools/call":
            name = params.get("name")
            if name == os.environ.get("FAKE_WMCP_CRASH_TOOL"):
                os._exit(5)
            if name == os.environ.get("FAKE_WMCP_ERROR_TOOL"):
                send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": "fake failure"}})
                continue
            if name == os.environ.get("FAKE_WMCP_HUGE_TOOL"):
                size = int(os.environ.get("FAKE_WMCP_HUGE_BYTES", str(70 * 1024 * 1024)))
                send({"jsonrpc": "2.0", "id": rid, "result": {
                    "content": [{"type": "text", "text": "x" * size}], "isError": False}})
                continue
            if name == os.environ.get("FAKE_WMCP_SLOW_TOOL"):
                due = time.monotonic() + float(os.environ.get("FAKE_WMCP_SLOW_S", "2"))
                slow[rid] = (due, echo_result(rid, name, params))
                continue
            extra = {"client_replies": ask_client(next_id)} if os.environ.get("FAKE_WMCP_SERVER_REQ") == "1" else None
            send(echo_result(rid, name, params, extra))
        elif method == "ping":
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
        else:
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "Method not found"}})


if __name__ == "__main__":
    sys.exit(main())
