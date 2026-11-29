"""Claude Code CLI processes (one per model), task lifecycle, crash restart and rotation (ARCHITECTURE §7).

Each model gets one long-lived ``claude -p`` process in streaming-input mode (stream-json on stdin and
stdout). One task runs at a time across all models. Events for the app/UI are delivered through the
``sink`` callback by ONE dispatcher thread, in the order the session state changed; the sink is never
called while the session lock is held, so it may call back into the manager (e.g. ``submit``).

Children are created with ``CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP`` and put into one Win32 Job
Object with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` (the handle stays open for the GUI's lifetime), so a
GUI crash leaves no orphaned claude / proxy / windows-mcp processes. To avoid a race where the child
spawns grandchildren before it is in the job, it is created suspended, assigned, then resumed.
"""

from __future__ import annotations

import collections
import contextlib
import ctypes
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

from hotkey_agent import paths, tool_policy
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
PROXY_COMMAND_ENV = "HK_PROXY_COMMAND"  # JSON list; overrides the proxy command (tests)
MCP_PREFIX = f"mcp__{tool_policy.MCP_SERVER_NAME}__"
# The product must use the subscription login only: these would switch the CLI to API-key / cloud billing.
STRIPPED_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX")
CHILD_ENV = {"MCP_TIMEOUT": "180000", "MCP_TOOL_TIMEOUT": "900000"}
SHORT_MAX = 200
STEP_MAX = 120
CRASH_WINDOW_S = 60.0
CRASH_LIMIT = 5  # more exits than this within CRASH_WINDOW_S -> stop restarting
STDERR_MAX_LINES = 500
STDERR_LINE_MAX = 200
_NAME_MAX = 60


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
    if found is None:
        raise FileNotFoundError(f"claude command not found: {Path(first).name}")
    if Path(found).suffix.lower() in (".cmd", ".bat"):
        log.warning("claude resolves to a %s shim (%s); a native claude.exe is preferred",
                    Path(found).suffix.lower(), Path(found).name)
    return [found, *rest]


def proxy_command() -> list[str]:
    """How claude starts our MCP proxy: frozen -> ``hk-mcp-proxy.exe`` next to the GUI exe, source ->
    ``[python, -m, hotkey_agent.mcp_proxy]``. Env ``HK_PROXY_COMMAND`` (JSON list) overrides (tests)."""
    override = os.environ.get(PROXY_COMMAND_ENV)
    if override:
        try:
            cmd = json.loads(override)
        except ValueError:
            cmd = None
        if isinstance(cmd, list) and cmd and all(isinstance(x, str) and x for x in cmd):
            return cmd
        log.warning("ignoring invalid %s", PROXY_COMMAND_ENV)
    if getattr(sys, "frozen", False):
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
    """``--allowedTools`` values: effective upstream tools plus our AskUser, as ``mcp__hk__<Tool>``."""
    tools = tool_policy.allowed_tools(cfg.tools.whitelist, cfg.tools.vision_fallback)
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
    """Environment for a claude child: inherited, minus API-key / cloud switches, plus MCP timeouts."""
    env = dict(os.environ if base is None else base)
    stripped = {k.upper() for k in STRIPPED_ENV}
    for key in list(env):
        if key.upper() in stripped:
            del env[key]
    env.update(CHILD_ENV)
    return env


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
    }
    key = simple.get(name)
    if key:
        return t(key)
    return t("step.generic", tool=_clip(name))


_SENTENCE_END = re.compile(r"[.!?…](?=\s|$)")


def first_sentence(text: str, limit: int = SHORT_MAX) -> str:
    """First sentence of the first non-empty line, at most ``limit`` characters."""
    s = ""
    for line in (text or "").strip().splitlines():
        if line.strip():
            s = " ".join(line.split())
            break
    m = _SENTENCE_END.search(s)
    if m:
        s = s[: m.end()]
    if len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


# ---------------------------------------------------------------------------------------------- Win32 job

_CREATE_SUSPENDED = 0x00000004
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9  # JobObjectExtendedLimitInformation
_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100
_THREAD_SUSPEND_RESUME = 0x0002
_RESUME_FAILED = 0xFFFFFFFF


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):  # noqa: N801 (Win32 name)
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),  # LARGE_INTEGER
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),  # DWORD
        ("MinimumWorkingSetSize", ctypes.c_size_t),  # SIZE_T
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),  # ULONG_PTR
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class IO_COUNTERS(ctypes.Structure):  # noqa: N801
    _fields_ = [(n, ctypes.c_uint64) for n in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):  # noqa: N801
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


_k32_lock = threading.Lock()
_k32_dll: Any = None
_job: int | None = None
_job_failed = False


def _kernel32() -> Any:
    global _k32_dll
    with _k32_lock:
        if _k32_dll is None:
            from ctypes import wintypes

            k = ctypes.WinDLL("kernel32", use_last_error=True)  # own instance: own argtypes
            k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            k.CreateJobObjectW.restype = wintypes.HANDLE
            k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                  wintypes.DWORD]
            k.SetInformationJobObject.restype = wintypes.BOOL
            k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            k.AssignProcessToJobObject.restype = wintypes.BOOL
            k.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
            k.IsProcessInJob.restype = wintypes.BOOL
            k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k.OpenProcess.restype = wintypes.HANDLE
            k.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k.OpenThread.restype = wintypes.HANDLE
            k.ResumeThread.argtypes = [wintypes.HANDLE]
            k.ResumeThread.restype = wintypes.DWORD
            k.CloseHandle.argtypes = [wintypes.HANDLE]
            k.CloseHandle.restype = wintypes.BOOL
            _k32_dll = k
        return _k32_dll


def job_handle() -> int | None:
    """The process-wide kill-on-close Job Object (created once, never closed), or None if unavailable."""
    global _job, _job_failed
    if sys.platform != "win32":
        return None
    k = _kernel32()
    with _k32_lock:
        if _job is not None or _job_failed:
            return _job
        h = k.CreateJobObjectW(None, None)
        if not h:
            _job_failed = True
            log.warning("CreateJobObjectW failed (error %d)", ctypes.get_last_error())
            return None
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k.SetInformationJobObject(h, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                                         ctypes.byref(info), ctypes.sizeof(info)):
            log.warning("SetInformationJobObject failed (error %d)", ctypes.get_last_error())
            k.CloseHandle(h)
            _job_failed = True
            return None
        _job = int(h)
        return _job


def _assign_to_job(job: int, pid: int) -> bool:
    k = _kernel32()
    hp = k.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
    if not hp:
        log.warning("OpenProcess for the job failed (error %d)", ctypes.get_last_error())
        return False
    try:
        if not k.AssignProcessToJobObject(job, hp):
            log.warning("AssignProcessToJobObject failed (error %d)", ctypes.get_last_error())
            return False
        return True
    finally:
        k.CloseHandle(hp)


def _resume_process(pid: int) -> bool:
    """Resume the threads of a process created with CREATE_SUSPENDED (documented OpenThread/ResumeThread)."""
    k = _kernel32()
    try:
        threads = psutil.Process(pid).threads()
    except psutil.Error:
        return False
    resumed = False
    for th in threads:
        ht = k.OpenThread(_THREAD_SUSPEND_RESUME, False, th.id)
        if not ht:
            continue
        try:
            if k.ResumeThread(ht) != _RESUME_FAILED:
                resumed = True
        finally:
            k.CloseHandle(ht)
    return resumed


def is_process_in_job(pid: int) -> bool:
    """Diagnostics/tests: is ``pid`` inside our job object."""
    job = job_handle()
    if job is None:
        return False
    from ctypes import wintypes

    k = _kernel32()
    hp = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not hp:
        return False
    try:
        result = wintypes.BOOL(False)
        return bool(k.IsProcessInJob(hp, job, ctypes.byref(result))) and bool(result.value)
    finally:
        k.CloseHandle(hp)


def kill_process_tree(pid: int, timeout: float = 3.0, extra: list[psutil.Process] | None = None) -> None:
    """Kill ``pid`` and all its descendants (children first), plus ``extra`` (an earlier snapshot)."""
    procs: list[psutil.Process] = list(extra or [])
    try:
        parent = psutil.Process(pid)
    except psutil.Error:
        parent = None
    if parent is not None:
        with contextlib.suppress(psutil.Error):
            procs.extend(parent.children(recursive=True))
        procs.append(parent)
    seen: set[int] = set()
    unique: list[psutil.Process] = []
    for p in procs:
        if p.pid not in seen:
            seen.add(p.pid)
            unique.append(p)
    for p in unique:
        with contextlib.suppress(psutil.Error):
            p.kill()
    with contextlib.suppress(psutil.Error):
        psutil.wait_procs(unique, timeout=timeout)


def _popen(argv: list[str], env: dict[str, str], cwd: Path) -> subprocess.Popen:
    flags = 0
    job = None
    if sys.platform == "win32":
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        job = job_handle()
        if job is not None:
            flags |= _CREATE_SUSPENDED
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            cwd=str(cwd), env=env, creationflags=flags)
    if job is not None:
        try:
            _assign_to_job(job, proc.pid)
        finally:
            if not _resume_process(proc.pid):
                with contextlib.suppress(OSError):
                    proc.kill()
                proc.wait(timeout=5)
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    with contextlib.suppress(OSError):
                        pipe.close()  # type: ignore[union-attr]
                raise OSError("could not resume the claude process")
    return proc


# ---------------------------------------------------------------------------------------------- process


class ClaudeProcess:
    """One ``claude -p`` child: stdin writer, stdout reader thread (StreamDecoder), stderr drain thread."""

    def __init__(self, model: str, argv: list[str], env: dict[str, str], cwd: Path,
                 on_events: Callable[[ClaudeProcess, list[Event]], None],
                 on_exit: Callable[[ClaudeProcess, int | None], None]) -> None:
        self.model = model
        self._argv = argv
        self._env = env
        self._cwd = cwd
        self._on_events = on_events
        self._on_exit = on_exit
        self._write_lock = threading.Lock()
        self.popen: subprocess.Popen | None = None
        self.pid = 0
        # Session-owned state (guarded by the SessionManager lock).
        self.tasks = 0  # tasks submitted to this process
        self.cost_baseline = 0.0  # last cumulative total_cost_usd seen
        self.last_used = time.monotonic()
        self.expected_exit = False
        self.init_seen = False

    def start(self) -> None:
        self.popen = _popen(self._argv, self._env, self._cwd)
        self.pid = self.popen.pid
        log.info("claude[%s] started pid=%d", self.model, self.pid)
        threading.Thread(target=self._read_stdout, name=f"claude-{self.model}-out", daemon=True).start()
        threading.Thread(target=self._read_stderr, name=f"claude-{self.model}-err", daemon=True).start()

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
        count = 0
        try:
            for raw in iter(err.readline, b""):
                count += 1
                if count <= STDERR_MAX_LINES:
                    line = raw.decode("utf-8", "replace").rstrip()
                    if len(line) > STDERR_LINE_MAX:
                        line = line[:STDERR_LINE_MAX] + "..."
                    if line:
                        log.info("claude[%s] stderr: %s", self.model, line)
                elif count == STDERR_MAX_LINES + 1:
                    log.info("claude[%s] stderr: further lines not logged", self.model)
        except (OSError, ValueError):
            pass
        finally:
            with contextlib.suppress(OSError):
                err.close()

    def _close_stdin(self) -> None:
        if self.popen is not None and self.popen.stdin is not None:
            with self._write_lock, contextlib.suppress(OSError, ValueError):
                self.popen.stdin.close()

    def _snapshot_children(self) -> list[psutil.Process]:
        try:
            return psutil.Process(self.pid).children(recursive=True)
        except psutil.Error:
            return []

    def kill(self) -> None:
        """Kill the whole tree now (the job is shared, so TerminateJobObject is not an option)."""
        if self.popen is None:
            return
        kill_process_tree(self.pid)
        with contextlib.suppress(OSError):
            self.popen.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.popen.wait(timeout=3)
        self._close_stdin()

    def close(self, grace: float) -> None:
        """Graceful: close stdin, wait up to ``grace`` seconds, then kill whatever is left of the tree."""
        if self.popen is None:
            return
        kids = self._snapshot_children()
        self._close_stdin()
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.popen.wait(timeout=grace)
        kill_process_tree(self.pid, extra=kids)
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


_STOP = object()


class SessionManager:
    """claude processes per model, one task at a time, restart with backoff, rotation (ARCHITECTURE §7)."""

    SHUTDOWN_GRACE_S = 3.0
    MAINTENANCE_INTERVAL_S = 30.0
    BACKOFF_BASE_S = 1.0

    def __init__(self, cfg: Config, sink: Callable[[TaskEvent], None],
                 ipc_address: str, ipc_authkey_hex: str) -> None:
        self._cfg = cfg
        self._sink = sink
        self._ipc_address = ipc_address
        self._ipc_key = ipc_authkey_hex
        self._lock = threading.Lock()
        self._procs: dict[str, ClaudeProcess] = {}
        self._task: _Task | None = None
        self._exits: dict[str, collections.deque[float]] = collections.defaultdict(collections.deque)
        self._failures: dict[str, int] = collections.defaultdict(int)  # consecutive crashes (backoff)
        self._timers: dict[str, threading.Timer] = {}
        self._given_up: set[str] = set()
        self._closed = False
        self._started = False
        self._files_ready = False
        self._mcp_path: Path | None = None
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
            self._spawn_locked(self.default_model)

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
            self._task = _Task(task_id, model, proc, time.monotonic())
            proc.tasks += 1
            proc.last_used = time.monotonic()
            self._post(TaskStep(task_id, t("step.thinking")))
        try:
            proc.send(prompt)
        except (OSError, ValueError):
            log.warning("claude[%s] stdin write failed; treating as a crash", model)
            proc.kill()  # the reader then reports the exit -> task error + restart

    def cancel(self, task_id: str, reason: str = "killed") -> None:
        """Kill the running task's process tree, emit TaskFinished(stopped), restart in the background."""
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
            procs = list(self._procs.values())
            self._procs.clear()
            task = self._task
            if task is not None and not task.cancelled:
                self._task = None
                if task.proc not in procs:
                    procs.append(task.proc)
                self._post(self._finished(task, "stopped", t("error.cancelled"), t("error.cancelled")))
            for p in procs:
                p.expected_exit = True
            mcp_path = self._mcp_path
        self._stop.set()
        for tm in timers:
            tm.cancel()
        closers = [threading.Thread(target=p.close, args=(self.SHUTDOWN_GRACE_S,), daemon=True) for p in procs]
        for th in closers:
            th.start()
        for th in closers:
            th.join(self.SHUTDOWN_GRACE_S + 10)
        if mcp_path is not None:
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
        self._prompt_path = write_system_prompt_file()
        self._files_ready = True

    def _create_locked(self, model: str) -> tuple[ClaudeProcess | None, str]:
        assert self._mcp_path is not None and self._prompt_path is not None
        try:
            argv = [*resolve_claude_command(self._cfg),
                    *build_argv(self._cfg, model, self._mcp_path, self._prompt_path)]
            proc = ClaudeProcess(model, argv, child_env(), paths.workspace_dir(), self._on_events,
                                 self._on_exit)
            proc.start()
        except FileNotFoundError:
            log.warning("claude command not found")
            return None, t("error.claude_not_found")
        except OSError as e:
            log.warning("starting claude[%s] failed: %s", model, type(e).__name__)
            return None, t("error.generic", message=type(e).__name__)
        return proc, ""

    def _spawn_locked(self, model: str) -> tuple[ClaudeProcess | None, str]:
        """Start the process for ``model`` with status events; a failure is terminal (state crashed)."""
        self._post(SessionStatus(model, "starting", ""))
        proc, err = self._create_locked(model)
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
            self._spawn_locked(model)

    def _finished(self, task: _Task, status: TaskStatus, short: str, full: str,
                  usage: Usage | None = None, cost: float | None = None) -> TaskFinished:
        return TaskFinished(
            task_id=task.task_id, status=status, short=short, full=full, model=task.model,
            duration_ms=int((time.monotonic() - task.started) * 1000), usage=usage or Usage(),
            cost_usd=cost, tool_calls=[dict(c, args=dict(c["args"])) for c in task.tool_calls],
        )

    def _on_events(self, proc: ClaudeProcess, events: list[Event]) -> None:
        with self._lock:
            for ev in events:
                self._handle_locked(proc, ev)

    def _handle_locked(self, proc: ClaudeProcess, ev: Event) -> None:
        task = self._task if self._task is not None and self._task.proc is proc else None
        if task is not None and task.cancelled:
            task = None
        if isinstance(ev, SystemInit):
            self._on_init_locked(proc, ev)
        elif isinstance(ev, RateLimit):
            self._post(RateLimitInfo(dict(ev.info)))
        elif isinstance(ev, ResultEvent):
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

    def _on_result_locked(self, proc: ClaudeProcess, task: _Task | None, ev: ResultEvent) -> None:
        cost: float | None = None
        if ev.total_cost_usd is not None:  # cumulative for the process -> per-task delta
            cost = max(0.0, ev.total_cost_usd - proc.cost_baseline)
            proc.cost_baseline = ev.total_cost_usd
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
        if proc.tasks >= self._cfg.session.max_turns_per_process:
            self._rotate_locked(proc)

    def _rotate_locked(self, old: ClaudeProcess) -> None:
        """Replace an idle process: start the new one first, then close the old one in the background."""
        if self._closed or self._procs.get(old.model) is not old:
            return
        if self._task is not None and self._task.proc is old:
            return
        new, _err = self._create_locked(old.model)
        if new is None:
            log.warning("claude[%s] rotation skipped: new process did not start", old.model)
            return
        log.info("claude[%s] rotated pid %d -> %d", old.model, old.pid, new.pid)
        old.expected_exit = True
        self._procs[old.model] = new
        threading.Thread(target=old.close, args=(self.SHUTDOWN_GRACE_S,), name="session-close-old",
                         daemon=True).start()

    def _retire_locked(self, proc: ClaudeProcess) -> None:
        """Close an idle lazily started process; it is started again on first use."""
        proc.expected_exit = True
        del self._procs[proc.model]
        threading.Thread(target=proc.close, args=(self.SHUTDOWN_GRACE_S,), name="session-close-idle",
                         daemon=True).start()

    def _on_exit(self, proc: ClaudeProcess, rc: int | None) -> None:
        with self._lock:
            if proc.expected_exit or self._closed or self._procs.get(proc.model) is not proc:
                return
            model = proc.model
            del self._procs[model]
            log.warning("claude[%s] pid=%d exited unexpectedly (code %s)", model, proc.pid, rc)
            task = self._task if self._task is not None and self._task.proc is proc else None
            if task is not None and not task.cancelled:
                self._task = None
                msg = t("error.claude_crashed")
                self._post(self._finished(task, "error", msg, msg))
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
                idle_s = self._cfg.session.idle_rotate_minutes * 60
                now = time.monotonic()
                for proc in list(self._procs.values()):
                    busy = self._task is not None and self._task.proc is proc
                    if busy or proc.tasks == 0 or now - proc.last_used < idle_s:
                        continue
                    if proc.model == self.default_model:
                        self._rotate_locked(proc)
                    else:
                        self._retire_locked(proc)
