"""IPC between the GUI (server) and the MCP proxy (client) over a Windows named pipe (ARCHITECTURE.md §8).

Transport: `multiprocessing.connection` family AF_PIPE, address `\\\\.\\pipe\\hotkey-agent-<pid>-<hex>`,
authkey = 32 random bytes per run (HMAC challenge/response of multiprocessing.connection).
One connection per request: the client sends one JSON object, the server replies one JSON object, both
close. Messages are JSON over `send_bytes`/`recv_bytes`, never pickle, so a peer can never make the
other side unpickle anything.

Verified against CPython 3.12 `multiprocessing/connection.py`:
* `Listener.accept()` runs the authkey challenge on the accepting thread and `PipeListener.accept()`
  waits with INFINITE; `Listener.close()` only closes the queued pipe instances, not the one being
  waited on. So the server accepts WITHOUT authkey and authenticates on the per-connection worker
  thread (a stalled client cannot block the accept loop), and `stop()` unblocks `accept()` with dummy
  connections.
* `Client()` has no timeout (`PipeClient` retries a busy pipe for 20 s, the challenge has no timeout),
  so `ipc_request` connects on a helper thread and gives up after `CONNECT_TIMEOUT`.
* `ipc_request(..., cancel=event)` waits for the reply in short `poll()` slices and gives up as soon as
  the event is set (`IpcCancelled`); the server side keeps waiting and its late reply goes nowhere.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
from collections.abc import Callable
from multiprocessing.connection import Client, Connection, Listener, answer_challenge, deliver_challenge
from typing import Any

log = logging.getLogger(__name__)

ENV_ADDRESS = "HK_IPC_ADDRESS"
ENV_KEY = "HK_IPC_KEY"

# Client-side timeouts (seconds), §8. The app side never blocks longer than these.
CONNECT_TIMEOUT = 2.0
GATE_TIMEOUT = 600.0
CONFIRM_TIMEOUT = 300.0
ASK_TIMEOUT = 300.0
DEFAULT_TIMEOUT = 5.0
OP_TIMEOUTS: dict[str, float] = {"gate": GATE_TIMEOUT, "confirm": CONFIRM_TIMEOUT, "ask": ASK_TIMEOUT}

# Extra seconds the client waits beyond the op timeout, so the app's own (equal) limit answers first.
REPLY_GRACE = 5.0
# Server: how long a freshly authenticated connection may take to send its request.
REQUEST_READ_TIMEOUT = 10.0
MAX_MESSAGE_BYTES = 8 * 1024 * 1024


class IpcError(Exception):
    """Any IPC failure on the client side (connect, auth, timeout, bad reply). Callers fail closed."""


class IpcTimeout(IpcError):
    """No reply within the request timeout."""


class IpcCancelled(IpcError):
    """The caller's cancel event was set while waiting for the reply."""


# How often a cancellable wait re-checks its cancel event.
CANCEL_POLL_S = 0.1


def op_timeout(op: str) -> float:
    """Client-side timeout for an op (§8), including `REPLY_GRACE`."""
    return OP_TIMEOUTS.get(op, DEFAULT_TIMEOUT) + REPLY_GRACE


def _encode(msg: dict) -> bytes:
    return json.dumps(msg, ensure_ascii=False).encode("utf-8")


def _decode(data: bytes) -> dict:
    obj = json.loads(data.decode("utf-8"))
    if not isinstance(obj, dict):
        raise ValueError("message is not a JSON object")
    return obj


class IpcServer:
    """Named-pipe server. `handler(msg) -> reply` runs on a worker thread per connection."""

    def __init__(self, handler: Callable[[dict], dict]) -> None:
        self._handler = handler
        self.address: str = rf"\\.\pipe\hotkey-agent-{os.getpid()}-{os.urandom(8).hex()}"
        self._authkey = os.urandom(32)
        self.authkey_hex: str = self._authkey.hex()
        self._listener: Listener | None = None
        self._thread: threading.Thread | None = None
        self._stopping = threading.Event()
        self._lock = threading.Lock()

    def start(self) -> None:
        with self._lock:
            if self._listener is not None:
                return
            # No authkey here on purpose: authentication happens on the worker thread (see module doc).
            self._listener = Listener(self.address, family="AF_PIPE")
            self._stopping.clear()
            self._thread = threading.Thread(target=self._accept_loop, name="ipc-accept", daemon=True)
            self._thread.start()
        log.info("IPC server started")

    def stop(self) -> None:
        with self._lock:
            listener, thread = self._listener, self._thread
            self._listener, self._thread = None, None
        if listener is None:
            return
        self._stopping.set()
        # Unblock accept(): it waits with INFINITE on one pipe instance; a dummy client may land on the
        # spare queued instance first, so try a few times.
        for _ in range(5):
            if thread is None or not thread.is_alive():
                break
            with contextlib.suppress(Exception):
                conn = _connect(self.address, None, 0.5)
                conn.close()
            if thread is not None:
                thread.join(0.2)
        with contextlib.suppress(Exception):
            listener.close()
        if thread is not None:
            thread.join(1.0)
        log.info("IPC server stopped")

    def _accept_loop(self) -> None:
        while not self._stopping.is_set():
            listener = self._listener
            if listener is None:
                break
            try:
                conn = listener.accept()
            except Exception as e:
                if self._stopping.is_set():
                    break
                log.warning("IPC accept failed (%s)", type(e).__name__)
                self._stopping.wait(0.05)
                continue
            if self._stopping.is_set():
                with contextlib.suppress(Exception):
                    conn.close()
                break
            threading.Thread(target=self._serve, args=(conn,), name="ipc-conn", daemon=True).start()

    def _serve(self, conn: Connection) -> None:
        try:
            try:
                deliver_challenge(conn, self._authkey)
                answer_challenge(conn, self._authkey)
            except Exception as e:
                log.warning("IPC client rejected (%s)", type(e).__name__)
                return
            if not conn.poll(REQUEST_READ_TIMEOUT):
                log.warning("IPC client sent no request")
                return
            try:
                msg = _decode(conn.recv_bytes(MAX_MESSAGE_BYTES))
            except Exception as e:
                log.warning("IPC bad request (%s)", type(e).__name__)
                self._reply(conn, {"error": "bad request"})
                return
            try:
                reply = self._handler(msg)
                if not isinstance(reply, dict):
                    raise TypeError("handler reply is not a dict")
                data = _encode(reply)
            except Exception as e:
                log.exception("IPC handler failed for op=%s", str(msg.get("op"))[:40])
                data = _encode({"error": f"{type(e).__name__}: {e}"[:500]})
            with contextlib.suppress(Exception):
                conn.send_bytes(data)
        except Exception as e:  # never let a connection kill anything
            log.warning("IPC connection failed (%s)", type(e).__name__)
        finally:
            with contextlib.suppress(Exception):
                conn.close()

    @staticmethod
    def _reply(conn: Connection, reply: dict) -> None:
        with contextlib.suppress(Exception):
            conn.send_bytes(_encode(reply))


def _connect(address: str, authkey: bytes | None, timeout: float) -> Connection:
    """Client() with a real timeout: runs on a helper thread; a late connection is closed."""
    box: dict[str, Any] = {}
    done = threading.Event()
    abandoned = threading.Event()

    def work() -> None:
        try:
            c = Client(address, family="AF_PIPE", authkey=authkey)
        except BaseException as e:  # reported to the caller
            box["error"] = e
        else:
            box["conn"] = c
            if abandoned.is_set():
                with contextlib.suppress(Exception):
                    c.close()
        finally:
            done.set()

    threading.Thread(target=work, name="ipc-connect", daemon=True).start()
    if not done.wait(timeout):
        abandoned.set()
        if done.is_set() and "conn" in box:  # finished between wait() and set()
            with contextlib.suppress(Exception):
                box["conn"].close()
        raise IpcError("connect timeout")
    if "error" in box:
        raise IpcError(f"connect failed ({type(box['error']).__name__})") from box["error"]
    return box["conn"]


def _wait_reply(conn: Connection, deadline: float, cancel: threading.Event | None) -> None:
    while True:
        if cancel is not None and cancel.is_set():
            raise IpcCancelled("cancelled")
        left = deadline - time.monotonic()
        if left <= 0:
            raise IpcTimeout("reply timeout")
        if conn.poll(min(left, CANCEL_POLL_S) if cancel is not None else left):
            return


def ipc_request(address: str, authkey_hex: str, msg: dict, timeout: float,
                cancel: threading.Event | None = None) -> dict:
    """Send one request, wait up to `timeout` s for the reply. Raises IpcError on any failure
    (`IpcTimeout` when no reply came in time, `IpcCancelled` when `cancel` was set meanwhile)."""
    if not address or not authkey_hex:
        raise IpcError("IPC not configured")
    try:
        key = bytes.fromhex(authkey_hex)
    except ValueError as e:
        raise IpcError("bad IPC key") from e
    if timeout <= 0:
        raise IpcTimeout("no time left")
    if cancel is not None and cancel.is_set():
        raise IpcCancelled("cancelled")
    deadline = time.monotonic() + timeout
    conn = _connect(address, key, min(CONNECT_TIMEOUT, timeout))
    try:
        try:
            conn.send_bytes(_encode(msg))
            _wait_reply(conn, deadline, cancel)
            reply = _decode(conn.recv_bytes(MAX_MESSAGE_BYTES))
            if "error" in reply:
                raise IpcError("server error")
        except IpcError:
            raise
        except Exception as e:
            raise IpcError(f"IPC failed ({type(e).__name__})") from e
        return reply
    finally:
        with contextlib.suppress(Exception):
            conn.close()
