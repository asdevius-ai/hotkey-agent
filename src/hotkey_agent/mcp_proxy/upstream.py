"""Upstream Windows-MCP child process: spawn, JSON-RPC over stdio, crash detection, shutdown.

No Job Object and no whole-tree kill (ARCHITECTURE.md §1): programs the agent opens for the user are
descendants of windows-mcp and must survive. The upstream is stopped only with
`procutil.kill_infra_tree(pid)`, which kills uv/python/windows-mcp/powershell/conhost and never descends
into other programs. If the proxy itself dies without stdin EOF, the GUI-side cleanup of the claude process
(kill_infra_tree while claude lives, else its infrastructure snapshot) reaches the upstream.
Upstream stderr is dropped unless tool-call logging is on (then DEBUG); only a line counter and the last
exception class name are kept for the exit log line.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
from collections.abc import Callable
from typing import Any

from hotkey_agent import procutil

log = logging.getLogger(__name__)

CREATE_NO_WINDOW = 0x08000000

STDERR_LINE_MAX = 300
MAX_LINE_BYTES = 64 * 1024 * 1024


class UpstreamError(Exception):
    """The upstream process is not running, died, or did not answer in time."""


# The MCP Python SDK serializes responses as {"jsonrpc":"2.0","id":N,"result":...} (field order).
_HEAD_ID_RE = re.compile(rb'\s*\{\s*(?:"jsonrpc"\s*:\s*"2\.0"\s*,\s*)?"id"\s*:\s*(\d+)\s*[,}]')
_ERROR_CLASS_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]*(?:Error|Exception|Exit|Interrupt))\b")


def error_class(line: str) -> str | None:
    """Last exception class name mentioned in a stderr line (no message text), or None."""
    found = _ERROR_CLASS_RE.findall(line)
    return found[-1][:80] if found else None


# ---- the upstream process ----------------------------------------------------------------------


class _Slot:
    __slots__ = ("event", "response")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.response: dict | None = None


class Upstream:
    """One upstream MCP server process.

    `on_request(msg)` gets server->client requests (answer them with `respond`), `on_notification(msg)`
    gets notifications, `on_exit(self)` is called once when stdout reaches EOF (process gone).
    Callbacks run on the reader thread and must not block for long.
    """

    def __init__(self, argv: list[str], env: dict[str, str],
                 on_request: Callable[[dict], None], on_notification: Callable[[dict], None],
                 on_exit: Callable[[Upstream], None], *, log_stderr: bool = False) -> None:
        self.argv = list(argv)
        self.env = dict(env)
        # stderr may echo typed text / screen content: logged (DEBUG) only when tool-call logging is on.
        self.log_stderr = log_stderr
        self.stderr_lines = 0
        self.stderr_last_error: str | None = None  # exception class name only, never the message
        self._on_request = on_request
        self._on_notification = on_notification
        self._on_exit = on_exit
        self.proc: subprocess.Popen[bytes] | None = None
        self._write_lock = threading.Lock()
        self._lock = threading.Lock()
        self._pending: dict[int, _Slot] = {}
        self._next_id = 0
        self._infra: dict[int, Any] = {}  # pid -> psutil.Process seen while the root was alive
        self._dead = False
        self._closing = False
        self.initialized = False
        self.init_result: dict | None = None

    @property
    def pid(self) -> int | None:
        return self.proc.pid if self.proc is not None else None

    @property
    def alive(self) -> bool:
        return self.proc is not None and not self._dead

    def start(self) -> None:
        flags = CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            self.proc = subprocess.Popen(
                self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=self.env, creationflags=flags,
            )
        except (OSError, ValueError) as e:
            self._dead = True
            raise UpstreamError(f"cannot start upstream ({type(e).__name__})") from e
        log.info("upstream started pid=%s", self.proc.pid)
        threading.Thread(target=self._read_stdout, name="upstream-stdout", daemon=True).start()
        threading.Thread(target=self._read_stderr, name="upstream-stderr", daemon=True).start()

    # ---- I/O -----------------------------------------------------------------------------------

    def _send(self, msg: dict) -> None:
        if self.proc is None or self.proc.stdin is None or self._dead:
            raise UpstreamError("upstream not running")
        data = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            with self._write_lock:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
        except (OSError, ValueError) as e:
            raise UpstreamError(f"upstream write failed ({type(e).__name__})") from e

    def request(self, method: str, params: dict | None, timeout: float | None,
                on_id: Callable[[int], None] | None = None) -> dict:
        """Send a request; returns the whole response message (`result` or `error`).

        `on_id(upstream_id)` is called before sending (used to map client cancellations)."""
        if method == "tools/call":
            self.refresh_infra()
        slot = _Slot()
        with self._lock:
            if self._dead:
                raise UpstreamError("upstream not running")
            self._next_id += 1
            rid = self._next_id
            self._pending[rid] = slot
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        try:
            if on_id is not None:
                on_id(rid)
            self._send(msg)
            if not slot.event.wait(timeout):
                raise UpstreamError("upstream timeout")
        finally:
            with self._lock:
                self._pending.pop(rid, None)
        if slot.response is None:
            raise UpstreamError("upstream exited")
        return slot.response

    def notify(self, method: str, params: dict | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

    def respond(self, rid: Any, result: dict | None = None, error: dict | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": rid}
        if error is not None:
            msg["error"] = error
        else:
            msg["result"] = result if result is not None else {}
        with contextlib.suppress(UpstreamError):
            self._send(msg)

    def _read_stdout(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        out = self.proc.stdout
        try:
            while True:
                limit = MAX_LINE_BYTES
                line = out.readline(limit)
                if not line:
                    break
                if len(line) >= limit and not line.endswith(b"\n"):
                    self._oversized(line, out, limit)
                    continue
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line.decode("utf-8", "replace"))
                except ValueError:
                    log.warning("upstream wrote a non-JSON line (%d bytes)", len(line))
                    continue
                if isinstance(msg, dict):
                    self._dispatch(msg)
        except (OSError, ValueError) as e:
            log.warning("upstream stdout failed (%s)", type(e).__name__)
        finally:
            self._mark_dead()

    def _oversized(self, head: bytes, out: Any, limit: int) -> None:
        """A line longer than `limit`: skip the rest of it and fail its request at once (isError)."""
        while True:
            chunk = out.readline(limit)
            if not chunk or chunk.endswith(b"\n"):
                break
        m = _HEAD_ID_RE.match(head[:256])
        rid = int(m.group(1)) if m else None
        with self._lock:
            if rid is not None and rid in self._pending:
                slots = [self._pending[rid]]
            else:  # cannot tell which request it answers: fail all of them (fail closed)
                slots = list(self._pending.values())
        log.warning("upstream message over %d MB dropped; %d request(s) failed", limit // (1024 * 1024),
                    len(slots))
        for slot in slots:
            slot.response = {"error": {"code": -32000, "message": "response too large"}}
            slot.event.set()

    def _dispatch(self, msg: dict) -> None:
        if "method" in msg:
            try:
                if "id" in msg and msg["id"] is not None:
                    self._on_request(msg)
                else:
                    self._on_notification(msg)
            except Exception:
                log.exception("upstream message callback failed")
            return
        rid = msg.get("id")
        with self._lock:
            slot = self._pending.get(rid) if isinstance(rid, int) else None
        if slot is None:
            log.info("upstream response for unknown id ignored")
            return
        slot.response = msg
        slot.event.set()

    def _read_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        err = self.proc.stderr
        ulog = logging.getLogger(f"{__name__}.stderr")
        with contextlib.suppress(OSError, ValueError):
            for raw in err:
                text = raw.decode("utf-8", "replace").rstrip()
                if text and self.log_stderr:
                    shown = text if len(text) <= STDERR_LINE_MAX else text[:STDERR_LINE_MAX] + "..."
                    ulog.debug("%s", shown)
                cls = error_class(text)
                if cls:
                    self.stderr_last_error = cls
                self.stderr_lines += 1

    def _mark_dead(self) -> None:
        """Called once by the stdout reader at EOF."""
        with self._lock:
            self._dead = True
            pending = list(self._pending.values())
            self._pending.clear()
        for slot in pending:
            slot.event.set()  # response stays None -> UpstreamError("upstream exited")
        if self.proc is not None:
            with contextlib.suppress(Exception):
                self.proc.wait(timeout=2)
        code = self.proc.returncode if self.proc is not None else None
        if self._closing:
            log.info("upstream exited code=%s", code)
            return
        log.warning("upstream exited unexpectedly code=%s (stderr: %d lines, last error: %s)", code,
                    self.stderr_lines, self.stderr_last_error or "-")
        self._kill_now()  # stdout closed: whatever is left of the tree must not linger
        try:
            self._on_exit(self)
        except Exception:
            log.exception("upstream on_exit callback failed")

    # ---- shutdown ------------------------------------------------------------------------------

    def refresh_infra(self) -> None:
        """Remember the infrastructure descendants seen now (called before each request).

        Once the root (uvx) has exited its children cannot be found from its PID (psutil raises
        NoSuchProcess for an exited process even while our Popen handle is open), so cleanup after an
        unexpected exit works from this snapshot."""
        pid = self.pid
        if pid is None or self._dead:
            return
        try:
            found = procutil.infra_tree(pid)[1:]
        except Exception:
            return
        with self._lock:
            for p in found:
                self._infra.setdefault(p.pid, p)

    def _kill_now(self) -> None:
        """Kill the upstream and its infrastructure descendants only (never user programs)."""
        if self.proc is None:
            return
        try:
            procutil.kill_infra_tree(self.proc.pid)  # finds the children only while the root is alive
        except Exception as e:
            log.warning("kill_infra_tree failed (%s)", type(e).__name__)
        with self._lock:
            snapshot = list(self._infra.values())
        for p in snapshot:  # psutil.Process detects PID reuse (create time); all infra by construction
            try:
                if p.is_running():
                    procutil.kill_infra_tree(p.pid, timeout=0.5)
            except Exception as e:
                log.debug("snapshot kill failed (%s)", type(e).__name__)
        if self.proc.poll() is None:
            with contextlib.suppress(Exception):
                self.proc.kill()

    def close(self, grace: float = 1.0) -> None:
        """Close stdin, wait `grace` s, then kill_infra_tree (user programs survive). Idempotent."""
        self._closing = True
        proc = self.proc
        if proc is not None:
            with contextlib.suppress(Exception):
                if proc.stdin is not None:
                    proc.stdin.close()
            with contextlib.suppress(Exception):
                proc.wait(timeout=grace)
        self._kill_now()
        if proc is not None:
            with contextlib.suppress(Exception):
                proc.wait(timeout=2)
        with self._lock:
            self._dead = True
            pending = list(self._pending.values())
            self._pending.clear()
        for slot in pending:
            slot.event.set()


def upstream_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for windows-mcp: inherited, telemetry off, and WITHOUT the IPC secrets (the upstream
    runs model-chosen PowerShell; it must not be able to read the authkey)."""
    env = dict(os.environ if base is None else base)
    for key in list(env):
        if key.upper() in ("HK_IPC_ADDRESS", "HK_IPC_KEY"):
            env.pop(key)
    env["ANONYMIZED_TELEMETRY"] = "false"
    env.setdefault("PYTHONIOENCODING", "utf-8")
    return env
