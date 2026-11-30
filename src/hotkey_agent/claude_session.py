"""Claude Code CLI processes (one per model), task lifecycle, crash restart and rotation (ARCHITECTURE §7).

Each model gets one long-lived ``claude -p`` process in streaming-input mode (stream-json on stdin and
stdout). One task runs at a time across all models. Events for the app/UI are delivered through the
``sink`` callback by ONE dispatcher thread, in the order the session state changed; the sink is never
called while the session lock is held, so it may call back into the manager (e.g. ``submit``).

Children are created with ``CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP`` and no Job Object. Every kill
(cancel, crash cleanup, rotation, shutdown) goes through ``procutil.kill_infra_tree``: only the agent's own
plumbing (claude, proxy, uv, python, windows-mcp, ...) is killed, never programs the agent opened for the
user (they are descendants of windows-mcp and may hold unsaved data). Because an exited process's
children cannot be found from its PID any more, each process keeps a snapshot of its infrastructure
descendants (taken at start, at each task begin and every ``INFRA_REFRESH_S``) for crash cleanup.

The child environment never carries ``ANTHROPIC_*`` / ``CLAUDE_CODE_USE_*`` or test overrides; claude's
stderr is logged (DEBUG) only with tool-call logging on, otherwise only counted.

Speed: a fresh process spends seconds connecting its MCP server (proxy -> windows-mcp) and has no prompt
cache. With ``session.warmup`` every process started without a user task waiting (app start, crash/cancel
restart, rotation) gets ONE hidden warm-up turn (:data:`WARMUP_PROMPT`). It never reaches the sink (no
TaskStarted/TaskFinished, so no history, no task count); its cost is absorbed into the cumulative-cost
baseline and only counted in :attr:`SessionManager.warmup_cost_usd`. A task submitted while the warm-up runs
is accepted at once (TaskStarted is posted) and its prompt is sent right after the warm-up result.
Rotation (after ``max_turns_per_process`` tasks or when the estimated context passed
``max_context_tokens``) starts the new process as a standby, warms it and swaps only when it is warm and idle.
Idle rotation is off by default (``idle_rotate_minutes = 0``).
"""

from __future__ import annotations

import collections
import contextlib
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psutil

from hotkey_agent import paths, procutil, tool_policy
from hotkey_agent.config import Config
from hotkey_agent.events import (
    RateLimitInfo,
    SessionStatus,
    TaskEvent,
    TaskFinished,
    TaskStarted,
    TaskStatus,
    TaskStep,
    TaskToolCall,
)
from hotkey_agent.i18n import t
from hotkey_agent.stream_protocol import (
    AssistantText,
    Event,
    RateLimit,
    ResultEvent,
    StreamDecoder,
    SystemInit,
    ToolResult,
    ToolUse,
    Usage,
    encode_user_message,
)
from hotkey_agent.system_prompt import write_system_prompt_file

log = logging.getLogger(__name__)

MCP_CONFIG_FILE = "mcp.json"
PROXY_COMMAND_ENV = "HK_PROXY_COMMAND"  # JSON list; overrides the proxy command (tests, never when frozen)
MCP_PREFIX = f"mcp__{tool_policy.MCP_SERVER_NAME}__"
# The product must use the subscription login only: every ANTHROPIC_* variable (API key, auth token, base
# URL, ...) and every CLAUDE_CODE_USE_* switch (Bedrock, Vertex, ...) would change login / billing / endpoint.
STRIPPED_ENV_PREFIXES = ("ANTHROPIC_", "CLAUDE_CODE_USE_")
# Test-only overrides must never reach the agent's processes (claude -> proxy -> windows-mcp).
STRIPPED_ENV = ("HK_TEST_MODE", "HK_TEST_CLIPBOARD_EXCLUDED", "HK_PROXY_COMMAND", "HK_UPSTREAM_COMMAND")
CHILD_ENV = {"MCP_TIMEOUT": "180000", "MCP_TOOL_TIMEOUT": "900000"}
INFRA_REFRESH_S = 5.0  # how often the infrastructure-children snapshot of a live claude is refreshed
SHORT_MAX = 200
STEP_MAX = 120
CRASH_WINDOW_S = 60.0
CRASH_LIMIT = 5  # more exits than this within CRASH_WINDOW_S -> stop restarting
STDERR_MAX_LINES = 500
STDERR_LINE_MAX = 200
_NAME_MAX = 60
# Hidden first turn of a fresh process: connects the MCP server and primes the prompt cache.
WARMUP_PROMPT = "Готовий? Це службова перевірка зв'язку: не викликай жодних інструментів, відповідай лише «ок»."
STANDBY_TIMEOUT_S = 240.0  # a rotation standby still warming after this long is dropped (MCP_TIMEOUT is 180 s)


class Busy(RuntimeError):
    """A task is already running (one task at a time)."""


# ---------------------------------------------------------------------------------------------- helpers


def route_model(text: str, default_model: str) -> tuple[str, str]:
    """``"!!x"`` -> ``("opus", "x")``, ``"!x"`` -> ``("sonnet", "x")``, else ``(default_model, text)``."""
    s = text.strip()
    if s.startswith("!!"):
        return "opus", s[2:].strip()
    if s.startswith("!"):
        return "sonnet", s[1:].strip()
    return default_model, s


def _which_prefer_exe(name: str) -> str | None:
    if not Path(name).suffix:
        exe = shutil.which(name + ".exe")
        if exe:
            return exe
    found = shutil.which(name)
    if found:
        return found
    if name == "claude":  # native installer location, in case it is not on PATH for a GUI process
        native = Path.home() / ".local" / "bin" / "claude.exe"
        if native.is_file():
            return str(native)
    return None


def known_claude_locations() -> list[Path]:
    """Standard install locations of the Claude Code CLI on Windows (native installer first)."""
    out: list[Path] = []
    home = os.environ.get("USERPROFILE")
    if home:
        out.append(Path(home) / ".local" / "bin" / "claude.exe")
    appdata = os.environ.get("APPDATA")
    if appdata:
        out.append(Path(appdata) / "npm" / "claude.cmd")
    return out


def resolve_claude_command(cfg: Config) -> list[str]:
    """``cfg.general.claude_command`` with argv[0] resolved to a full path (``.exe`` preferred).

    An argv[0] that is an existing file (e.g. ``sys.executable`` in tests) is used as is. A ``.cmd`` /
    ``.bat`` shim is allowed but logged. Raises :class:`FileNotFoundError` when nothing is found.
    """
    argv = list(cfg.general.claude_command)
    if not argv or not argv[0]:
        raise FileNotFoundError("claude command is empty")
    first, rest = argv[0], argv[1:]
    if Path(first).is_file():
        return [first, *rest]
    found = _which_prefer_exe(first)
    if found is None and first.lower() in ("claude", "claude.exe"):
        # The official native installer puts claude.exe in %USERPROFILE%\.local\bin but does not add it to
        # PATH; npm installs a shim in %APPDATA%\npm. Look there before giving up.
        for cand in known_claude_locations():
            if cand.is_file():
                found = str(cand)
                break
    if found is None:
        raise FileNotFoundError(f"claude command not found: {Path(first).name}")
    if Path(found).suffix.lower() in (".cmd", ".bat"):
        log.warning("claude resolves to a %s shim (%s); a native claude.exe is preferred",
                    Path(found).suffix.lower(), Path(found).name)
    return [found, *rest]


def proxy_command() -> list[str]:
    """How claude starts our MCP proxy: frozen -> ``hk-mcp-proxy.exe`` next to the GUI exe, source ->
    ``[python, -m, hotkey_agent.mcp_proxy]``. Env ``HK_PROXY_COMMAND`` (JSON list) overrides (tests;
    ignored in the frozen build)."""
    frozen = getattr(sys, "frozen", False)
    override = None if frozen else os.environ.get(PROXY_COMMAND_ENV)
    if override:
        try:
            cmd = json.loads(override)
        except ValueError:
            cmd = None
        if isinstance(cmd, list) and cmd and all(isinstance(x, str) and x for x in cmd):
            return cmd
        log.warning("ignoring invalid %s", PROXY_COMMAND_ENV)
    if frozen:
        return [str(Path(sys.executable).resolve().parent / "hk-mcp-proxy.exe")]
    return [sys.executable, "-m", "hotkey_agent.mcp_proxy"]


def _write_private(path: Path, text: str) -> None:
    """Atomic write meant for the current user only.

    The file lives in ``%APPDATA%\\hotkey-agent\\run``, whose ACL is inherited from the user profile
    (user, SYSTEM, Administrators); mode 0600 is the portable intent (on Windows it only affects the
    read-only bit). mcp.json holds the per-run IPC key: it is regenerated every run and deleted on shutdown.
    """
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        with contextlib.suppress(OSError):
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _file_identity(path: Path) -> tuple[int, int, int] | None:
    """(file id, mtime ns, size) of one concrete file version; every atomic rewrite creates a new file
    (os.replace), so two managers writing the same content still get different identities."""
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_ino, st.st_mtime_ns, st.st_size


def write_mcp_config(cfg: Config, ipc_address: str, ipc_authkey_hex: str) -> Path:
    """Write ``runtime_dir()/mcp.json`` with the single ``hk`` stdio server (our proxy)."""
    del cfg  # part of the contract; nothing in the config changes the server entry yet
    cmd = proxy_command()
    data = {"mcpServers": {tool_policy.MCP_SERVER_NAME: {
        "type": "stdio",
        "command": cmd[0],
        "args": cmd[1:],
        "env": {"HK_IPC_ADDRESS": ipc_address, "HK_IPC_KEY": ipc_authkey_hex, "PYTHONUTF8": "1"},
    }}}
    path = paths.runtime_dir() / MCP_CONFIG_FILE
    _write_private(path, json.dumps(data, ensure_ascii=False, indent=1))
    return path


def allowed_tool_names(cfg: Config) -> list[str]:
    """``--allowedTools`` values: effective upstream tools, the CDP tools (only when ``cfg.cdp.enabled``)
    and our AskUser, as ``mcp__hk__<Tool>``."""
    tools = tool_policy.agent_tools(cfg.tools.whitelist, cfg.tools.vision_fallback, bool(cfg.cdp.enabled))
    names = [tool_policy.claude_tool_name(x) for x in tools]
    ask = tool_policy.claude_tool_name(tool_policy.ASK_USER_TOOL)
    if ask not in names:
        names.append(ask)
    return names


def build_argv(cfg: Config, model: str, mcp_config_path: Path, system_prompt_path: Path) -> list[str]:
    """CLI flags for one agent process (WITHOUT the claude command itself, see resolve_claude_command).

    Never ``--dangerously-skip-permissions``, never ``--bare`` (it disables the subscription login).
    """
    return [
        "-p",
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--verbose",
        "--model", model,
        "--tools", "",
        "--strict-mcp-config",
        "--mcp-config", str(mcp_config_path),
        "--allowedTools", *allowed_tool_names(cfg),
        "--permission-mode", "dontAsk",
        "--append-system-prompt-file", str(system_prompt_path),
        "--setting-sources", "project",
        "--no-session-persistence",
        "--disable-slash-commands",
    ]


def child_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for a claude child: inherited, minus every ``ANTHROPIC_*`` / ``CLAUDE_CODE_USE_*``
    variable and the test overrides, plus (only) our MCP timeouts. Names compare case-insensitively."""
    env = dict(os.environ if base is None else base)
    stripped = {k.upper() for k in STRIPPED_ENV}
    for key in list(env):
        upper = key.upper()
        if upper in stripped or upper.startswith(STRIPPED_ENV_PREFIXES) or upper in CHILD_ENV:
            del env[key]
    env.update(CHILD_ENV)
    return env


_ERROR_CLASS_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]*(?:Error|Exception))\b")


def error_class(line: str) -> str | None:
    """Last error class name mentioned in a stderr line (never the message text), or None."""
    found = _ERROR_CLASS_RE.findall(line)
    return found[-1][:80] if found else None


def _is_running(p: psutil.Process) -> bool:
    try:
        return p.is_running() and p.status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def short_tool_name(name: str) -> str:
    return name[len(MCP_PREFIX):] if name.startswith(MCP_PREFIX) else name


def _clip(value: Any, limit: int = _NAME_MAX) -> str:
    s = " ".join(str(value).split()) if value is not None else ""
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


def describe_tool_call(tool: str, args: dict) -> str:
    """Human-readable Ukrainian step text for a tool call (``mcp__hk__`` prefix optional)."""
    name = short_tool_name(tool)
    a = args if isinstance(args, dict) else {}
    if name == "App":
        mode = str(a.get("mode") or "launch").lower()
        if mode == "switch":
            return t("step.app_switch", name=_clip(a.get("name")))
        if mode == "resize":
            return t("step.app_resize")
        target = a.get("name") or (Path(str(a["executable"])).stem if a.get("executable") else "")
        return t("step.app_launch", name=_clip(target))
    if name == "Shortcut":
        return t("step.shortcut", keys=_clip(a.get("shortcut") or a.get("keys") or ""))
    simple = {
        "Click": "step.click", "Type": "step.type", "Scroll": "step.scroll", "Move": "step.move",
        "Wait": "step.wait", "WaitFor": "step.waitfor", "Snapshot": "step.snapshot",
        "Screenshot": "step.screenshot", "PowerShell": "step.powershell", "Clipboard": "step.clipboard",
        "Process": "step.process", "MultiSelect": "step.multiselect", "MultiEdit": "step.multiedit",
        "DisplayInventory": "step.display", tool_policy.ASK_USER_TOOL: "step.ask",
        "BrowserTabs": "cdp.step.tabs", "BrowserText": "cdp.step.text", "BrowserClick": "cdp.step.click",
        "BrowserType": "cdp.step.type",
    }
    key = simple.get(name)
    if key:
        return t(key)
    return t("step.generic", tool=_clip(name))


_SENTENCE_END = re.compile(r"[.!?…](?=\s|$)")


def first_sentence(text: str, limit: int = SHORT_MAX) -> str:
    """First sentence of the first non-empty line, at most ``limit`` characters (markdown markers removed)."""
    s = ""
    text = re.sub(r"(\*\*|__|`+|^#+\s*|^\s*[-*]\s+)", "", text or "", flags=re.MULTILINE)
    for line in text.strip().splitlines():
        if line.strip():
            s = " ".join(line.split())
            break
    m = _SENTENCE_END.search(s)
    if m:
        s = s[: m.end()]
    if len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


# ---------------------------------------------------------------------------------------------- spawn


def _popen(argv: list[str], env: dict[str, str], cwd: Path) -> subprocess.Popen:
    """Plain Popen: no console window, own process group, NO job object (ARCHITECTURE §1).

    A GUI crash closes our pipe ends; claude exits on stdin EOF and the proxy cleans up its upstream.
    """
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    return subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            cwd=str(cwd), env=env, creationflags=flags)


# ---------------------------------------------------------------------------------------------- process


class ClaudeProcess:
    """One ``claude -p`` child: stdin writer, stdout reader thread (StreamDecoder), stderr drain thread."""

    def __init__(self, model: str, argv: list[str], env: dict[str, str], cwd: Path,
                 on_events: Callable[[ClaudeProcess, list[Event]], None],
                 on_exit: Callable[[ClaudeProcess, int | None], None], *, log_stderr: bool = False) -> None:
        self.model = model
        self._argv = argv
        self._env = env
        self._cwd = cwd
        self._on_events = on_events
        self._on_exit = on_exit
        self._write_lock = threading.Lock()
        self.popen: subprocess.Popen | None = None
        self.pid = 0
        # stderr may contain prompt / tool text: logged (DEBUG) only with tool-call logging on.
        self.log_stderr = log_stderr
        self.stderr_lines = 0
        self.stderr_last_error: str | None = None  # exception class name only
        # Infrastructure descendants seen while claude was alive (pid -> Process). After claude exits its
        # children can no longer be found from its PID (psutil raises NoSuchProcess for an exited
        # process even while our Popen handle is open), so crash cleanup works from this snapshot.
        self._infra: dict[int, psutil.Process] = {}
        self._infra_lock = threading.Lock()
        self._exited = threading.Event()
        # Session-owned state (guarded by the SessionManager lock).
        self.tasks = 0  # tasks submitted to this process
        self.cost_baseline = 0.0  # last cumulative total_cost_usd seen
        self.last_used = time.monotonic()
        self.created = time.monotonic()
        self.expected_exit = False
        self.init_seen = False
        self.warming = False  # the hidden warm-up turn is in flight
        self.warm = False  # the warm-up turn has finished
        # Estimated context size: sum of per-turn input_tokens + cache_creation_input_tokens (new tokens written
        # to the conversation; cache reads are re-reads of what is already there).
        self.context_tokens = 0

    def start(self) -> None:
        self.popen = _popen(self._argv, self._env, self._cwd)
        self.pid = self.popen.pid
        log.info("claude[%s] started pid=%d", self.model, self.pid)
        self.refresh_infra()
        threading.Thread(target=self._read_stdout, name=f"claude-{self.model}-out", daemon=True).start()
        threading.Thread(target=self._read_stderr, name=f"claude-{self.model}-err", daemon=True).start()
        threading.Thread(target=self._watch_infra, name=f"claude-{self.model}-infra", daemon=True).start()

    # ---- infrastructure snapshot (crash cleanup) -----------------------------------------------

    def refresh_infra(self) -> None:
        """Add the current infrastructure descendants to the snapshot; forget the ones that ended."""
        if self._exited.is_set() or not self.pid:
            return
        try:
            found = procutil.infra_tree(self.pid)[1:]
        except Exception:  # psutil hiccup: keep the old snapshot
            return
        with self._infra_lock:
            for p in found:
                self._infra.setdefault(p.pid, p)
            for pid, p in list(self._infra.items()):
                if not _is_running(p):
                    del self._infra[pid]

    def _watch_infra(self) -> None:
        while not self._exited.wait(INFRA_REFRESH_S):
            self.refresh_infra()

    def _infra_snapshot(self) -> list[psutil.Process]:
        with self._infra_lock:
            return list(self._infra.values())

    def _kill_snapshot(self, procs: list[psutil.Process], timeout: float) -> None:
        """Kill leftovers of the snapshot and their infrastructure descendants (never user programs).

        `psutil.Process` objects detect PID reuse (create time), so a recycled PID is never touched."""
        alive = [p for p in procs if _is_running(p)]
        for p in alive:
            procutil.kill_infra_tree(p.pid, timeout=0)
        with contextlib.suppress(Exception):
            psutil.wait_procs(alive, timeout=timeout)

    def send(self, text: str) -> None:
        assert self.popen is not None and self.popen.stdin is not None
        data = encode_user_message(text).encode("utf-8")
        with self._write_lock:
            self.popen.stdin.write(data)
            self.popen.stdin.flush()

    def alive(self) -> bool:
        return self.popen is not None and self.popen.poll() is None

    def _read_stdout(self) -> None:
        assert self.popen is not None and self.popen.stdout is not None
        out = self.popen.stdout
        dec = StreamDecoder()
        try:
            while True:
                chunk = out.read1(65536)
                if not chunk:
                    break
                self._deliver(dec.feed(chunk))
            self._deliver(dec.flush())
        except (OSError, ValueError):
            pass  # pipe closed by kill()
        finally:
            with contextlib.suppress(OSError):
                out.close()
            rc: int | None
            try:
                rc = self.popen.wait(timeout=5)
            except subprocess.TimeoutExpired:  # stdout closed but process alive: not usable any more
                self.kill()
                rc = self.popen.poll()
            self._close_stdin()
            self._exited.set()
            # Crash cleanup: claude is gone, so its children cannot be found from its PID any more. Kill
            # what is left of the infrastructure snapshot taken while it was alive (never user programs).
            self._kill_snapshot(self._infra_snapshot(), timeout=1.0)
            try:
                self._on_exit(self, rc)
            except Exception:
                log.exception("claude[%s] exit handler failed", self.model)

    def _deliver(self, events: list[Event]) -> None:
        if not events:
            return
        try:
            self._on_events(self, events)
        except Exception:
            log.exception("claude[%s] event handler failed", self.model)

    def _read_stderr(self) -> None:
        assert self.popen is not None and self.popen.stderr is not None
        err = self.popen.stderr
        try:
            for raw in iter(err.readline, b""):
                count = self.stderr_lines + 1
                line = raw.decode("utf-8", "replace").rstrip()
                cls = error_class(line)
                if self.log_stderr and count <= STDERR_MAX_LINES and line:
                    shown = line if len(line) <= STDERR_LINE_MAX else line[:STDERR_LINE_MAX] + "..."
                    log.debug("claude[%s] stderr: %s", self.model, shown)
                elif self.log_stderr and count == STDERR_MAX_LINES + 1:
                    log.debug("claude[%s] stderr: further lines not logged", self.model)
                if cls:
                    self.stderr_last_error = cls
                self.stderr_lines = count
        except (OSError, ValueError):
            pass
        finally:
            with contextlib.suppress(OSError):
                err.close()

    def _close_stdin(self) -> None:
        if self.popen is not None and self.popen.stdin is not None:
            with self._write_lock, contextlib.suppress(OSError, ValueError):
                self.popen.stdin.close()

    def kill(self) -> None:
        """Kill this process and its infrastructure descendants now (user programs are left alone)."""
        if self.popen is None:
            return
        procutil.kill_infra_tree(self.pid)
        with contextlib.suppress(OSError):
            self.popen.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.popen.wait(timeout=3)
        self._close_stdin()

    def close(self, grace: float) -> None:
        """Graceful: close stdin, wait up to ``grace`` seconds, then kill whatever is left of the tree."""
        if self.popen is None:
            return
        self.refresh_infra()  # first: once claude exits its children cannot be found from its PID
        infra = self._infra_snapshot()
        self._close_stdin()
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.popen.wait(timeout=grace)
        procutil.kill_infra_tree(self.pid)  # still alive after the grace period
        self._kill_snapshot(infra, timeout=3)  # leftovers (all infrastructure by construction)
        with contextlib.suppress(OSError):
            self.popen.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.popen.wait(timeout=3)


# ---------------------------------------------------------------------------------------------- manager


@dataclass
class _Task:
    task_id: str
    model: str
    proc: ClaudeProcess
    started: float
    tool_calls: list[dict] = field(default_factory=list)
    pending: dict[str, int] = field(default_factory=dict)  # tool_use_id -> index in tool_calls
    cancelled: bool = False
    deferred: str | None = None  # prompt waiting for the process's warm-up turn to finish


_STOP = object()


class SessionManager:
    """claude processes per model, one task at a time, restart with backoff, rotation (ARCHITECTURE §7)."""

    SHUTDOWN_GRACE_S = 3.0
    MAINTENANCE_INTERVAL_S = 30.0
    BACKOFF_BASE_S = 1.0
    IDLE_UNIT_S = 60.0  # seconds per ``idle_rotate_minutes`` unit (tests shrink it)

    def __init__(self, cfg: Config, sink: Callable[[TaskEvent], None],
                 ipc_address: str, ipc_authkey_hex: str) -> None:
        self._cfg = cfg
        self._sink = sink
        self._ipc_address = ipc_address
        self._ipc_key = ipc_authkey_hex
        self._lock = threading.Lock()
        self._procs: dict[str, ClaudeProcess] = {}
        self._standby: dict[str, ClaudeProcess] = {}  # rotation replacements still warming up
        self._task: _Task | None = None
        self.warmups = 0  # finished warm-up turns (diagnostics / bench)
        self.warmup_cost_usd = 0.0  # their cost; never reported as a task
        self._exits: dict[str, collections.deque[float]] = collections.defaultdict(collections.deque)
        self._failures: dict[str, int] = collections.defaultdict(int)  # consecutive crashes (backoff)
        self._timers: dict[str, threading.Timer] = {}
        self._given_up: set[str] = set()
        self._closed = False
        self._started = False
        self._files_ready = False
        self._mcp_path: Path | None = None
        self._mcp_identity: tuple[int, int, int] | None = None  # the mcp.json THIS manager wrote
        self._prompt_path: Path | None = None
        self._queue: queue.SimpleQueue[Any] = queue.SimpleQueue()
        self._stop = threading.Event()
        self._dispatcher = threading.Thread(target=self._dispatch, name="session-sink", daemon=True)
        self._dispatcher.start()
        self._maintainer: threading.Thread | None = None

    # ------------------------------------------------------------------ public API

    @property
    def default_model(self) -> str:
        return self._cfg.general.default_model or "haiku"

    def start(self) -> None:
        """Write mcp.json and the system prompt file, pre-start the default model process."""
        with self._lock:
            if self._started or self._closed:
                return
            self._started = True
            self._ensure_files_locked()
            self._maintainer = threading.Thread(target=self._maintain, name="session-maint", daemon=True)
            self._maintainer.start()
            self._spawn_locked(self.default_model, warm=True)

    def submit(self, task_id: str, prompt: str, model: str) -> None:
        """Send ``prompt`` (already composed by the app) to the ``model`` process. Raises :class:`Busy`."""
        with self._lock:
            if self._closed:
                raise RuntimeError("session manager is shut down")
            if self._task is not None:
                raise Busy(t("error.busy"))
            self._ensure_files_locked()
            proc = self._procs.get(model)
            err = ""
            if proc is None:
                self._cancel_timer_locked(model)
                self._exits[model].clear()  # an explicit user action resets the crash window
                proc, err = self._spawn_locked(model)
            self._post(TaskStarted(task_id, model))
            if proc is None:
                self._post(TaskFinished(task_id, "error", err, err, model, 0, Usage(), None, []))
                return
            task = _Task(task_id, model, proc, time.monotonic())
            self._task = task
            proc.tasks += 1
            proc.last_used = time.monotonic()
            self._post(TaskStep(task_id, t("step.thinking")))
            if proc.warming:  # sent right after the warm-up result (see _on_warmup_result_locked)
                task.deferred = prompt
                return
        self._send_prompt(proc, prompt)

    def cancel(self, task_id: str, reason: str = "killed") -> None:
        """Kill the task's claude process and its infrastructure descendants (procutil.kill_infra_tree),
        emit TaskFinished(stopped), restart in the background. Programs opened for the user stay open."""
        with self._lock:
            task = self._task
            if task is None or task.task_id != task_id or task.cancelled:
                return
            task.cancelled = True  # further events of this task are dropped; submit stays Busy
            proc = task.proc
            proc.expected_exit = True
            if self._procs.get(proc.model) is proc:
                del self._procs[proc.model]
        proc.kill()
        with self._lock:
            if self._task is task:
                self._task = None
                short = t("error.killed") if reason == "killed" else t("error.cancelled")
                self._post(self._finished(task, "stopped", short, short))
            restart = not self._closed
        if restart:
            threading.Thread(target=self._restart, args=(proc.model,), name="session-restart",
                             daemon=True).start()

    def shutdown(self) -> None:
        """Close stdin of every process, wait up to SHUTDOWN_GRACE_S, kill the trees, delete mcp.json."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            timers = list(self._timers.values())
            self._timers.clear()
            procs = list(self._procs.values()) + list(self._standby.values())
            self._procs.clear()
            self._standby.clear()
            task = self._task
            if task is not None and not task.cancelled:
                self._task = None
                if task.proc not in procs:
                    procs.append(task.proc)
                self._post(self._finished(task, "stopped", t("error.cancelled"), t("error.cancelled")))
            for p in procs:
                p.expected_exit = True
            mcp_path, mcp_identity = self._mcp_path, self._mcp_identity
        self._stop.set()
        for tm in timers:
            tm.cancel()
        closers = [threading.Thread(target=p.close, args=(self.SHUTDOWN_GRACE_S,), daemon=True) for p in procs]
        for th in closers:
            th.start()
        for th in closers:
            th.join(self.SHUTDOWN_GRACE_S + 10)
        if mcp_path is not None and mcp_identity is not None and _file_identity(mcp_path) == mcp_identity:
            # Only the file this manager wrote: a replacement manager may already have written its own.
            with contextlib.suppress(OSError):
                mcp_path.unlink()
        self._queue.put(_STOP)
        if threading.current_thread() is not self._dispatcher:
            self._dispatcher.join(5)

    def process_pid(self, model: str) -> int | None:
        """PID of the live process for ``model`` (diagnostics / tests)."""
        with self._lock:
            proc = self._procs.get(model)
            return proc.pid if proc is not None else None

    def is_warm(self, model: str) -> bool:
        """True when the live process for ``model`` has finished its warm-up turn (diagnostics / bench)."""
        with self._lock:
            proc = self._procs.get(model)
            return proc is not None and proc.warm and not proc.warming

    # ------------------------------------------------------------------ internals

    def _post(self, ev: TaskEvent) -> None:
        self._queue.put(ev)

    def _dispatch(self) -> None:
        while True:
            ev = self._queue.get()
            if ev is _STOP:
                return
            try:
                self._sink(ev)
            except Exception:
                log.exception("session sink failed")

    def _ensure_files_locked(self) -> None:
        if self._files_ready:
            return
        self._mcp_path = write_mcp_config(self._cfg, self._ipc_address, self._ipc_key)
        self._mcp_identity = _file_identity(self._mcp_path)
        self._prompt_path = write_system_prompt_file()
        self._files_ready = True

    def _send_prompt(self, proc: ClaudeProcess, prompt: str) -> None:
        """Write a task prompt (never under the session lock: a long prompt may fill the pipe)."""
        proc.refresh_infra()  # task begin: the MCP proxy / windows-mcp tree is up by now
        try:
            proc.send(prompt)
        except (OSError, ValueError):
            log.warning("claude[%s] stdin write failed; treating as a crash", proc.model)
            proc.kill()  # the reader then reports the exit -> task error + restart

    def _warm_up_locked(self, proc: ClaudeProcess) -> None:
        """Send the hidden warm-up turn to a just started process (a short line: never blocks the pipe)."""
        proc.warming = True
        try:
            proc.send(WARMUP_PROMPT)
        except (OSError, ValueError):
            proc.warming = False  # the reader reports the exit
            log.info("claude[%s] warm-up not sent: stdin closed", proc.model)

    def _create_locked(self, model: str, warm: bool = False) -> tuple[ClaudeProcess | None, str]:
        assert self._mcp_path is not None and self._prompt_path is not None
        try:
            argv = [*resolve_claude_command(self._cfg),
                    *build_argv(self._cfg, model, self._mcp_path, self._prompt_path)]
            log_stderr = bool(self._cfg.logging.enabled and self._cfg.logging.log_tool_calls)
            proc = ClaudeProcess(model, argv, child_env(), paths.workspace_dir(), self._on_events,
                                 self._on_exit, log_stderr=log_stderr)
            proc.start()
        except FileNotFoundError:
            log.warning("claude command not found")
            return None, t("error.claude_not_found")
        except OSError as e:
            log.warning("starting claude[%s] failed: %s", model, type(e).__name__)
            return None, t("error.generic", message=type(e).__name__)
        if warm and self._cfg.session.warmup:
            self._warm_up_locked(proc)
        return proc, ""

    def _spawn_locked(self, model: str, warm: bool = False) -> tuple[ClaudeProcess | None, str]:
        """Start the process for ``model`` with status events; a failure is terminal (state crashed).

        ``warm``: no task is waiting for this process, so it gets the hidden warm-up turn."""
        self._post(SessionStatus(model, "starting", ""))
        proc, err = self._create_locked(model, warm=warm)
        if proc is None:
            self._given_up.add(model)
            self._post(SessionStatus(model, "crashed", err))
            return None, err
        self._procs[model] = proc
        self._given_up.discard(model)
        self._post(SessionStatus(model, "ready", ""))
        return proc, ""

    def _cancel_timer_locked(self, model: str) -> None:
        tm = self._timers.pop(model, None)
        if tm is not None:
            tm.cancel()

    def _restart(self, model: str) -> None:
        with self._lock:
            self._timers.pop(model, None)
            if self._closed or model in self._procs or model in self._given_up:
                return
            standby = self._standby.pop(model, None)
            if standby is not None:  # a rotation replacement is already running: use it
                self._procs[model] = standby
                self._post(SessionStatus(model, "ready", ""))
                return
            self._spawn_locked(model, warm=True)

    def _finished(self, task: _Task, status: TaskStatus, short: str, full: str,
                  usage: Usage | None = None, cost: float | None = None) -> TaskFinished:
        return TaskFinished(
            task_id=task.task_id, status=status, short=short, full=full, model=task.model,
            duration_ms=int((time.monotonic() - task.started) * 1000), usage=usage or Usage(),
            cost_usd=cost, tool_calls=[dict(c, args=dict(c["args"])) for c in task.tool_calls],
        )

    def _on_events(self, proc: ClaudeProcess, events: list[Event]) -> None:
        sends: list[tuple[ClaudeProcess, str]] = []
        with self._lock:
            for ev in events:
                self._handle_locked(proc, ev, sends)
        for target, prompt in sends:  # deferred prompts: off this reader thread and outside the lock
            threading.Thread(target=self._send_prompt, args=(target, prompt), name="session-send",
                             daemon=True).start()

    def _handle_locked(self, proc: ClaudeProcess, ev: Event, sends: list[tuple[ClaudeProcess, str]]) -> None:
        task = self._task if self._task is not None and self._task.proc is proc else None
        if task is not None and (task.cancelled or proc.warming):
            task = None  # while warming, every event belongs to the hidden warm-up turn
        if isinstance(ev, SystemInit):
            self._on_init_locked(proc, ev)
        elif isinstance(ev, RateLimit):
            self._post(RateLimitInfo(dict(ev.info)))
        elif isinstance(ev, ResultEvent):
            if proc.warming:
                self._on_warmup_result_locked(proc, ev, sends)
            else:
                self._on_result_locked(proc, task, ev)
        elif task is None:
            return
        elif isinstance(ev, ToolUse):
            name = short_tool_name(ev.name)
            args = dict(ev.input)
            task.pending[ev.id] = len(task.tool_calls)
            task.tool_calls.append({"tool": name, "args": args, "ok": None})
            self._post(TaskStep(task.task_id, describe_tool_call(name, args)))
            self._post(TaskToolCall(task.task_id, name, dict(args), None))
        elif isinstance(ev, ToolResult):
            idx = task.pending.pop(ev.tool_use_id, None)
            if idx is not None:
                call = task.tool_calls[idx]
                call["ok"] = not ev.is_error
                self._post(TaskToolCall(task.task_id, call["tool"], dict(call["args"]), call["ok"]))
        elif isinstance(ev, AssistantText) and ev.parent is None:
            step = first_sentence(ev.text, STEP_MAX)
            if step:
                self._post(TaskStep(task.task_id, step))
        # SystemOther (api_retry, permission_denied, ...) and UnknownEvent: nothing to show

    def _on_init_locked(self, proc: ClaudeProcess, ev: SystemInit) -> None:
        if proc.init_seen:
            return
        proc.init_seen = True
        details: list[str] = []
        if ev.api_key_source not in (None, "none"):
            log.warning("claude[%s] uses an API key source instead of the subscription login", proc.model)
            details.append(t("error.api_key_source", source=ev.api_key_source))
        for server in ev.mcp_servers:
            if server.get("name") == tool_policy.MCP_SERVER_NAME and server.get("status") == "failed":
                log.warning("claude[%s] reports MCP server %s failed", proc.model, tool_policy.MCP_SERVER_NAME)
                details.append(t("error.windows_mcp_failed"))
        if details:
            self._post(SessionStatus(proc.model, "ready", " ".join(details)))

    def _on_warmup_result_locked(self, proc: ClaudeProcess, ev: ResultEvent,
                                 sends: list[tuple[ClaudeProcess, str]]) -> None:
        """The hidden warm-up turn finished: absorb its cost, send a waiting task, finish a rotation."""
        proc.warming = False
        proc.warm = True
        if ev.total_cost_usd is not None:
            self.warmup_cost_usd += max(0.0, ev.total_cost_usd - proc.cost_baseline)
            proc.cost_baseline = ev.total_cost_usd
        proc.context_tokens += ev.usage.input_tokens + ev.usage.cache_creation_input_tokens
        self.warmups += 1
        self._failures[proc.model] = 0
        proc.last_used = time.monotonic()
        if ev.is_error or ev.subtype != "success":
            log.warning("claude[%s] warm-up turn failed (%s)", proc.model, ev.subtype or "error")
        else:
            log.info("claude[%s] pid=%d warm after %.1f s", proc.model, proc.pid, time.monotonic() - proc.created)
        task = self._task
        if task is not None and task.proc is proc and task.deferred is not None and not task.cancelled:
            sends.append((proc, task.deferred))
            task.deferred = None
        if self._standby.get(proc.model) is proc:
            self._try_swap_locked(proc.model)

    def _on_result_locked(self, proc: ClaudeProcess, task: _Task | None, ev: ResultEvent) -> None:
        cost: float | None = None
        if ev.total_cost_usd is not None:  # cumulative for the process -> per-task delta
            cost = max(0.0, ev.total_cost_usd - proc.cost_baseline)
            proc.cost_baseline = ev.total_cost_usd
        proc.context_tokens += ev.usage.input_tokens + ev.usage.cache_creation_input_tokens
        self._failures[proc.model] = 0  # the process works: reset the restart backoff
        proc.last_used = time.monotonic()
        if task is None:
            return
        failed = ev.is_error or ev.subtype != "success"
        full = (ev.result or "").strip()
        if not failed:
            status: TaskStatus = "success"
            short = first_sentence(full)
        else:
            status = "error"
            if not full:
                full = t("error.generic", message=ev.subtype or "error")
            lowered = full.lower()
            short = t("error.not_logged_in") if "not logged in" in lowered or "/login" in lowered \
                else first_sentence(full)
        self._task = None
        self._post(self._finished(task, status, short, full, ev.usage, cost))
        if self._procs.get(proc.model) is not proc:
            return
        if proc.model in self._standby:
            self._try_swap_locked(proc.model)  # a warm replacement waited for this task
        elif self._needs_rotation(proc):
            self._rotate_locked(proc)

    def _needs_rotation(self, proc: ClaudeProcess) -> bool:
        """Rotate after max_turns_per_process TASKS or once the estimated context passed max_context_tokens."""
        s = self._cfg.session
        return proc.tasks >= s.max_turns_per_process or (
            s.max_context_tokens > 0 and proc.context_tokens >= s.max_context_tokens)

    def _rotate_locked(self, old: ClaudeProcess) -> None:
        """Replace an idle process: start (and warm) the new one first, swap, then close the old one."""
        if self._closed or self._procs.get(old.model) is not old or old.model in self._standby:
            return
        if self._task is not None and self._task.proc is old:
            return
        new, _err = self._create_locked(old.model, warm=True)
        if new is None:
            log.warning("claude[%s] rotation skipped: new process did not start", old.model)
            return
        if new.warming:  # keep serving with the old process until the new one is warm
            log.info("claude[%s] rotation: warming pid %d (old pid %d)", old.model, new.pid, old.pid)
            self._standby[old.model] = new
            return
        self._swap_locked(old, new)

    def _try_swap_locked(self, model: str) -> None:
        """Finish a rotation once the standby is warm and the current process has no task."""
        new = self._standby.get(model)
        if new is None or new.warming or self._closed:
            return
        old = self._procs.get(model)
        if old is not None and self._task is not None and self._task.proc is old:
            return  # swapped when that task finishes
        del self._standby[model]
        if old is None:
            self._procs[model] = new
            return
        self._swap_locked(old, new)

    def _swap_locked(self, old: ClaudeProcess, new: ClaudeProcess) -> None:
        log.info("claude[%s] rotated pid %d -> %d", old.model, old.pid, new.pid)
        old.expected_exit = True
        self._procs[old.model] = new
        threading.Thread(target=old.close, args=(self.SHUTDOWN_GRACE_S,), name="session-close-old",
                         daemon=True).start()

    def _drop_standby_locked(self, model: str) -> None:
        proc = self._standby.pop(model, None)
        if proc is None:
            return
        proc.expected_exit = True
        threading.Thread(target=proc.close, args=(self.SHUTDOWN_GRACE_S,), name="session-close-standby",
                         daemon=True).start()

    def _retire_locked(self, proc: ClaudeProcess) -> None:
        """Close an idle lazily started process; it is started again on first use."""
        proc.expected_exit = True
        del self._procs[proc.model]
        threading.Thread(target=proc.close, args=(self.SHUTDOWN_GRACE_S,), name="session-close-idle",
                         daemon=True).start()

    def _on_exit(self, proc: ClaudeProcess, rc: int | None) -> None:
        with self._lock:
            if not proc.expected_exit and not self._closed and self._standby.get(proc.model) is proc:
                del self._standby[proc.model]  # a rotation replacement died: the old process keeps serving
                log.warning("claude[%s] standby pid=%d exited (code %s); rotation postponed", proc.model,
                            proc.pid, rc)
                return
            if proc.expected_exit or self._closed or self._procs.get(proc.model) is not proc:
                return
            model = proc.model
            del self._procs[model]
            log.warning("claude[%s] pid=%d exited unexpectedly (code %s; stderr: %d lines, last error: %s)",
                        model, proc.pid, rc, proc.stderr_lines, proc.stderr_last_error or "-")
            task = self._task if self._task is not None and self._task.proc is proc else None
            if task is not None and not task.cancelled:
                self._task = None
                msg = t("error.claude_crashed")
                self._post(self._finished(task, "error", msg, msg))
            standby = self._standby.pop(model, None)
            if standby is not None:  # a replacement is already running: no restart needed
                self._procs[model] = standby
                return
            now = time.monotonic()
            exits = self._exits[model]
            exits.append(now)
            while exits and now - exits[0] > CRASH_WINDOW_S:
                exits.popleft()
            if len(exits) > CRASH_LIMIT:
                log.warning("claude[%s] exited %d times within %d s; not restarting", model, len(exits),
                            int(CRASH_WINDOW_S))
                self._given_up.add(model)
                self._post(SessionStatus(model, "crashed", t("error.claude_restart_failed")))
                return
            n = self._failures[model]
            self._failures[model] = n + 1
            delay = min(self.BACKOFF_BASE_S * (2 ** n), float(self._cfg.session.restart_backoff_max_s))
            self._post(SessionStatus(model, "restarting", t("error.claude_crashed")))
            timer = threading.Timer(delay, self._restart, args=(model,))
            timer.daemon = True
            self._timers[model] = timer
            timer.start()

    def _maintain(self) -> None:
        while not self._stop.wait(self.MAINTENANCE_INTERVAL_S):
            with self._lock:
                if self._closed:
                    return
                now = time.monotonic()
                for model, standby in list(self._standby.items()):
                    if standby.warming and now - standby.created > STANDBY_TIMEOUT_S:
                        log.warning("claude[%s] standby did not warm up; rotation postponed", model)
                        self._drop_standby_locked(model)
                if self._cfg.session.idle_rotate_minutes <= 0:
                    continue  # idle rotation disabled (default): a warm process answers fastest
                idle_s = self._cfg.session.idle_rotate_minutes * self.IDLE_UNIT_S
                for proc in list(self._procs.values()):
                    busy = self._task is not None and self._task.proc is proc
                    if busy or proc.tasks == 0 or now - proc.last_used < idle_s:
                        continue
                    if proc.model == self.default_model:
                        self._rotate_locked(proc)
                    else:
                        self._retire_locked(proc)
