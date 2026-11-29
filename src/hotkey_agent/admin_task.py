"""Admin mode: a Task Scheduler task that starts the app with highest privileges without a UAC prompt.

The task ``hotkey-agent-admin`` (root folder) runs the app as the current user with the interactive token
and ``RunLevel=HighestAvailable``. Creating or deleting it needs elevation, so :func:`create` and
:func:`delete` run ``schtasks.exe`` through ``ShellExecuteExW`` with the ``runas`` verb (one UAC prompt),
or directly when this process is already elevated. Starting it (:func:`run_now`) is allowed for the task's
own user without elevation, which is how the app restarts itself elevated.

The task command always carries ``--no-relaunch``: if "highest available" is not elevated (a standard
user), the started instance must not try to relaunch itself again.

Blocking calls (:func:`create`, :func:`delete`, :func:`ensure`, :func:`cleanup_all`) can wait up to
two minutes for the UAC prompt: call them from a worker thread, never from the Qt GUI thread.

Win32 constants and struct layouts were checked against the Windows SDK 10.0.26100 headers
(``shellapi.h``, ``winnt.h``, ``secext.h``, ``winerror.h``, ``WinBase.h``, ``objbase.h``).
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import os
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from ctypes import wintypes
from dataclasses import dataclass
from typing import TYPE_CHECKING
from xml.sax.saxutils import escape

from hotkey_agent import autostart
from hotkey_agent.i18n import t

if TYPE_CHECKING:
    from hotkey_agent.config import Config

log = logging.getLogger(__name__)

TASK_NAME = "hotkey-agent-admin"
NO_RELAUNCH_FLAG = "--no-relaunch"
UNINSTALL_FLAG = "--uninstall-cleanup"
TASK_NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"
ELEVATED_TIMEOUT_S = 120.0
QUERY_TIMEOUT_S = 30.0
LOGON_DELAY = "PT5S"

# --- Win32 constants -------------------------------------------------------------------------------
CREATE_NO_WINDOW = 0x08000000
SEE_MASK_NOCLOSEPROCESS = 0x00000040
SEE_MASK_NOASYNC = 0x00000100
SW_HIDE = 0
TOKEN_QUERY = 0x0008
TOKEN_ELEVATION_CLASS = 20  # TOKEN_INFORMATION_CLASS.TokenElevation
NAME_SAM_COMPATIBLE = 2  # EXTENDED_NAME_FORMAT.NameSamCompatible (DOMAIN\user)
WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 258
WAIT_FAILED = 0xFFFFFFFF
ERROR_CANCELLED = 1223
COINIT_APARTMENTTHREADED = 0x2
COINIT_DISABLE_OLE1DDE = 0x4

HANDLE = ctypes.c_void_p


class SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = (
        ("cbSize", wintypes.DWORD),
        ("fMask", wintypes.ULONG),
        ("hwnd", ctypes.c_void_p),
        ("lpVerb", wintypes.LPCWSTR),
        ("lpFile", wintypes.LPCWSTR),
        ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR),
        ("nShow", ctypes.c_int),
        ("hInstApp", ctypes.c_void_p),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", wintypes.LPCWSTR),
        ("hkeyClass", ctypes.c_void_p),
        ("dwHotKey", wintypes.DWORD),
        ("hIconOrMonitor", HANDLE),  # union { hIcon; hMonitor; }
        ("hProcess", HANDLE),
    )


class TOKEN_ELEVATION(ctypes.Structure):
    _fields_ = (("TokenIsElevated", wintypes.DWORD),)


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
_shell32 = ctypes.WinDLL("shell32", use_last_error=True)
_secur32 = ctypes.WinDLL("secur32", use_last_error=True)
_ole32 = ctypes.WinDLL("ole32", use_last_error=True)

_GetCurrentProcess = _kernel32.GetCurrentProcess
_GetCurrentProcess.argtypes = ()
_GetCurrentProcess.restype = HANDLE

_CloseHandle = _kernel32.CloseHandle
_CloseHandle.argtypes = (HANDLE,)
_CloseHandle.restype = wintypes.BOOL

_WaitForSingleObject = _kernel32.WaitForSingleObject
_WaitForSingleObject.argtypes = (HANDLE, wintypes.DWORD)
_WaitForSingleObject.restype = wintypes.DWORD

_GetExitCodeProcess = _kernel32.GetExitCodeProcess
_GetExitCodeProcess.argtypes = (HANDLE, ctypes.POINTER(wintypes.DWORD))
_GetExitCodeProcess.restype = wintypes.BOOL

_GetSystemDirectoryW = _kernel32.GetSystemDirectoryW
_GetSystemDirectoryW.argtypes = (wintypes.LPWSTR, wintypes.UINT)
_GetSystemDirectoryW.restype = wintypes.UINT

_OpenProcessToken = _advapi32.OpenProcessToken
_OpenProcessToken.argtypes = (HANDLE, wintypes.DWORD, ctypes.POINTER(HANDLE))
_OpenProcessToken.restype = wintypes.BOOL

_GetTokenInformation = _advapi32.GetTokenInformation
_GetTokenInformation.argtypes = (HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                 ctypes.POINTER(wintypes.DWORD))
_GetTokenInformation.restype = wintypes.BOOL

_ShellExecuteExW = _shell32.ShellExecuteExW
_ShellExecuteExW.argtypes = (ctypes.POINTER(SHELLEXECUTEINFOW),)
_ShellExecuteExW.restype = wintypes.BOOL

_GetUserNameExW = _secur32.GetUserNameExW
_GetUserNameExW.argtypes = (ctypes.c_int, wintypes.LPWSTR, ctypes.POINTER(wintypes.ULONG))
_GetUserNameExW.restype = wintypes.BOOLEAN

_CoInitializeEx = _ole32.CoInitializeEx
_CoInitializeEx.argtypes = (ctypes.c_void_p, wintypes.DWORD)
_CoInitializeEx.restype = ctypes.c_long  # HRESULT

_CoUninitialize = _ole32.CoUninitialize
_CoUninitialize.argtypes = ()
_CoUninitialize.restype = None


# --- elevation / identity --------------------------------------------------------------------------
def is_elevated() -> bool:
    """True when this process token is elevated (TokenElevation)."""
    token = HANDLE()
    if not _OpenProcessToken(_GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
        log.warning("admin_task: OpenProcessToken failed (%d)", ctypes.get_last_error())
        return False
    try:
        elevation = TOKEN_ELEVATION()
        size = wintypes.DWORD(0)
        ok = _GetTokenInformation(token, TOKEN_ELEVATION_CLASS, ctypes.byref(elevation),
                                  ctypes.sizeof(elevation), ctypes.byref(size))
        if not ok:
            log.warning("admin_task: GetTokenInformation failed (%d)", ctypes.get_last_error())
            return False
        return bool(elevation.TokenIsElevated)
    finally:
        _CloseHandle(token)


def current_user() -> str:
    """``DOMAIN\\user`` of this process (resolved before elevation, so it is the real user)."""
    size = wintypes.ULONG(256)
    for _ in range(2):
        buf = ctypes.create_unicode_buffer(size.value)
        if _GetUserNameExW(NAME_SAM_COMPATIBLE, buf, ctypes.byref(size)):
            return buf.value
        size = wintypes.ULONG(max(size.value, 512) + 1)  # ERROR_MORE_DATA: size now holds the need
    domain = os.environ.get("USERDOMAIN", "")
    user = os.environ.get("USERNAME", "")
    return f"{domain}\\{user}" if domain else user


def schtasks_exe() -> str:
    buf = ctypes.create_unicode_buffer(260)
    n = _GetSystemDirectoryW(buf, len(buf))
    if 0 < n < len(buf):
        system_dir = buf.value
    else:
        system_dir = os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32")
    return os.path.join(system_dir, "schtasks.exe")


# --- task XML --------------------------------------------------------------------------------------
def task_command() -> list[str]:
    """What the task starts: the app plus ``--no-relaunch`` (no relaunch loop)."""
    return [*autostart.app_command(), NO_RELAUNCH_FLAG]


def build_task_xml(command: list[str], logon_trigger: bool, user_sid_or_name: str) -> str:
    """Task Scheduler 1.2 task definition (to be written as UTF-16 for ``schtasks /Create /XML``)."""
    if not command:
        raise ValueError("empty command")
    exe = command[0]
    args = subprocess.list2cmdline(command[1:])
    workdir = os.path.dirname(exe)
    user = escape(user_sid_or_name)
    if logon_trigger:
        # Child order is fixed by the schema: Enabled, UserId, Delay.
        triggers = (
            "  <Triggers>\n"
            "    <LogonTrigger>\n"
            "      <Enabled>true</Enabled>\n"
            f"      <UserId>{user}</UserId>\n"
            f"      <Delay>{LOGON_DELAY}</Delay>\n"
            "    </LogonTrigger>\n"
            "  </Triggers>\n"
        )
    else:
        triggers = "  <Triggers />\n"
    arguments = f"      <Arguments>{escape(args)}</Arguments>\n" if args else ""
    working = f"      <WorkingDirectory>{escape(workdir)}</WorkingDirectory>\n" if workdir else ""
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        f'<Task version="1.2" xmlns="{TASK_NS}">\n'
        "  <RegistrationInfo>\n"
        "    <Description>hotkey-agent (admin mode)</Description>\n"
        "  </RegistrationInfo>\n"
        f"{triggers}"
        "  <Principals>\n"
        '    <Principal id="Author">\n'
        f"      <UserId>{user}</UserId>\n"
        "      <LogonType>InteractiveToken</LogonType>\n"
        "      <RunLevel>HighestAvailable</RunLevel>\n"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Settings>\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <AllowHardTerminate>true</AllowHardTerminate>\n"
        "    <StartWhenAvailable>false</StartWhenAvailable>\n"
        "    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\n"
        "    <IdleSettings>\n"
        "      <StopOnIdleEnd>false</StopOnIdleEnd>\n"
        "      <RestartOnIdle>false</RestartOnIdle>\n"
        "    </IdleSettings>\n"
        "    <AllowStartOnDemand>true</AllowStartOnDemand>\n"
        "    <Enabled>true</Enabled>\n"
        "    <Hidden>false</Hidden>\n"
        "    <RunOnlyIfIdle>false</RunOnlyIfIdle>\n"
        "    <WakeToRun>false</WakeToRun>\n"
        "    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>\n"
        # Default 7 is BELOW_NORMAL; 4 = normal priority class for an interactive app (and its children).
        "    <Priority>4</Priority>\n"
        "  </Settings>\n"
        '  <Actions Context="Author">\n'
        "    <Exec>\n"
        f"      <Command>{escape(exe)}</Command>\n"
        f"{arguments}"
        f"{working}"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )


@dataclass
class TaskInfo:
    logon_trigger: bool
    command: str
    arguments: str


def _decode(data: bytes) -> str:
    """schtasks prints the XML in the console/ANSI code page despite the UTF-16 declaration."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", "replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    for codec in ("oem", "mbcs"):
        try:
            return data.decode(codec)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("latin-1")


def parse_task_xml(text: str) -> TaskInfo | None:
    """Trigger and Exec of a task definition; None when it does not parse."""
    body = re.sub(r"^\s*<\?xml[^>]*\?>", "", text.lstrip("\ufeff"), count=1)
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return None
    ns = {"t": TASK_NS}
    exec_el = root.find("t:Actions/t:Exec", ns)
    if exec_el is None:
        return None
    return TaskInfo(
        logon_trigger=root.find("t:Triggers/t:LogonTrigger", ns) is not None,
        command=(exec_el.findtext("t:Command", "", ns) or "").strip(),
        arguments=(exec_el.findtext("t:Arguments", "", ns) or "").strip(),
    )


# --- schtasks runners ------------------------------------------------------------------------------
def query_args() -> list[str]:
    return ["/Query", "/TN", TASK_NAME, "/XML"]


def create_args(xml_path: str) -> list[str]:
    return ["/Create", "/TN", TASK_NAME, "/XML", xml_path, "/F"]


def delete_args() -> list[str]:
    return ["/Delete", "/TN", TASK_NAME, "/F"]


def run_args() -> list[str]:
    return ["/Run", "/TN", TASK_NAME]


def _run_direct(args: Sequence[str], timeout: float) -> tuple[int | None, bytes]:
    """schtasks without elevation prompt; (exit code or None on failure/timeout, stdout+stderr)."""
    try:
        proc = subprocess.run([schtasks_exe(), *args], capture_output=True, timeout=timeout,
                              creationflags=CREATE_NO_WINDOW, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:  # subprocess.run kills the child on timeout
        log.warning("admin_task: schtasks %s timed out", args[0])
        return None, b""
    except OSError as exc:
        log.warning("admin_task: cannot run schtasks: %s", exc)
        return None, b""
    return proc.returncode, proc.stdout + proc.stderr


class _ShellBackend:
    """Thin ctypes layer under :func:`run_elevated` (replaced by a fake in tests)."""

    def shell_execute_runas(self, file: str, params: str) -> tuple[int | None, int]:
        """(process handle or None, GetLastError)."""
        hr = _CoInitializeEx(None, COINIT_APARTMENTTHREADED | COINIT_DISABLE_OLE1DDE)
        try:
            sei = SHELLEXECUTEINFOW()
            sei.cbSize = ctypes.sizeof(SHELLEXECUTEINFOW)
            sei.fMask = SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NOASYNC
            sei.lpVerb = "runas"
            sei.lpFile = file
            sei.lpParameters = params
            sei.nShow = SW_HIDE
            if not _ShellExecuteExW(ctypes.byref(sei)):
                return None, ctypes.get_last_error()
            return sei.hProcess, 0
        finally:
            if hr >= 0:  # S_OK / S_FALSE must be balanced; RPC_E_CHANGED_MODE (<0) must not
                _CoUninitialize()

    def wait(self, handle: int, timeout_ms: int) -> int:
        return _WaitForSingleObject(handle, timeout_ms)

    def exit_code(self, handle: int) -> int | None:
        code = wintypes.DWORD(0)
        if not _GetExitCodeProcess(handle, ctypes.byref(code)):
            return None
        return code.value

    def close(self, handle: int) -> None:
        _CloseHandle(handle)


_backend = _ShellBackend()


def run_elevated(file: str, params: str, timeout_s: float = ELEVATED_TIMEOUT_S) -> tuple[int | None, int]:
    """Start ``file`` elevated (UAC) and wait. Returns (exit code or None, Win32 error).

    Error is ERROR_CANCELLED when the user declined the UAC prompt, WAIT_TIMEOUT when the process did
    not finish in time (it keeps running; an elevated process cannot be killed from here).
    """
    handle, error = _backend.shell_execute_runas(file, params)
    if handle is None:
        return None, error or 1
    try:
        state = _backend.wait(handle, int(timeout_s * 1000))
        if state == WAIT_TIMEOUT:
            return None, WAIT_TIMEOUT
        if state != WAIT_OBJECT_0:
            return None, ctypes.get_last_error() or 1
        code = _backend.exit_code(handle)
        return code, 0 if code is not None else (ctypes.get_last_error() or 1)
    finally:
        _backend.close(handle)


def _run_privileged(args: Sequence[str]) -> tuple[int | None, int, str]:
    """(exit code, Win32 error, output text). Directly when elevated, else through UAC."""
    if is_elevated():
        code, out = _run_direct(args, ELEVATED_TIMEOUT_S)
        return code, 0 if code is not None else 1, _decode(out).strip()
    code, error = run_elevated(schtasks_exe(), subprocess.list2cmdline(list(args)))
    return code, error, ""


def _outcome(code: int | None, error: int, output: str, ok_key: str, fail_key: str) -> tuple[bool, str]:
    if error == ERROR_CANCELLED:
        return False, t("settings.admin.uac_cancelled")
    if code == 0:
        return True, t(ok_key)
    if code is not None:
        first = output.splitlines()[0].strip() if output else ""
        detail = f"schtasks exit code {code}" + (f": {first[:200]}" if first else "")
    elif error == WAIT_TIMEOUT:
        detail = "timeout"
    else:
        detail = f"error {error}"
    return False, t(fail_key, detail=detail)


# --- public API ------------------------------------------------------------------------------------
def query_task() -> TaskInfo | None:
    """Parsed definition of the task, or None when it does not exist (or cannot be read)."""
    code, out = _run_direct(query_args(), QUERY_TIMEOUT_S)
    if code != 0:
        return None
    info = parse_task_xml(_decode(out))
    return info if info is not None else TaskInfo(logon_trigger=False, command="", arguments="")


def task_exists() -> bool:
    code, _out = _run_direct(query_args(), QUERY_TIMEOUT_S)
    return code == 0


def create(logon_trigger: bool) -> tuple[bool, str]:
    """Create or replace the task (one UAC prompt unless already elevated). Blocks up to 120 s."""
    xml = build_task_xml(task_command(), logon_trigger, current_user())
    try:
        fd, path = tempfile.mkstemp(prefix="hk-task-", suffix=".xml")
    except OSError as exc:
        return False, t("settings.admin.create_failed", detail=str(exc.strerror or exc))
    try:
        with os.fdopen(fd, "w", encoding="utf-16", newline="\r\n") as fh:
            fh.write(xml)
        code, error, output = _run_privileged(create_args(path))
    finally:
        with contextlib.suppress(OSError):
            os.remove(path)
    ok, message = _outcome(code, error, output, "settings.admin.created", "settings.admin.create_failed")
    log.info("admin_task: create(logon_trigger=%s) -> %s", logon_trigger, "ok" if ok else message)
    return ok, message


def delete() -> tuple[bool, str]:
    """Delete the task (one UAC prompt unless already elevated). Blocks up to 120 s."""
    code, error, output = _run_privileged(delete_args())
    ok, message = _outcome(code, error, output, "settings.admin.deleted", "settings.admin.delete_failed")
    log.info("admin_task: delete -> %s", "ok" if ok else message)
    return ok, message


def _loose(text: str) -> str:
    """Comparison key that survives a code-page mix-up in schtasks output (non-ASCII -> '?')."""
    return "".join(c if ord(c) < 128 else "?" for c in text.strip().strip('"')).lower()


def is_current(info: TaskInfo, logon_trigger: bool) -> bool:
    """True when the existing task already starts this app the expected way."""
    command = task_command()
    return (info.logon_trigger == logon_trigger
            and _loose(info.command) == _loose(command[0])
            and _loose(info.arguments) == _loose(subprocess.list2cmdline(command[1:])))


def ensure(logon_trigger: bool) -> tuple[bool, str]:
    """Create the task unless an up-to-date one exists (then no UAC prompt). Blocks up to 120 s."""
    info = query_task()
    if info is not None and is_current(info, logon_trigger):
        return True, t("settings.admin.created")
    return create(logon_trigger)


def run_now() -> bool:
    """Start the task now (allowed for the task's user without elevation)."""
    code, _out = _run_direct(run_args(), QUERY_TIMEOUT_S)
    return code == 0


def should_relaunch_elevated(cfg: Config, argv: Sequence[str] | None = None) -> bool:
    """Admin mode on, not elevated, not started with ``--no-relaunch``, and the task exists."""
    if not cfg.general.admin_mode:
        return False
    args = sys.argv[1:] if argv is None else list(argv)
    if NO_RELAUNCH_FLAG in args:
        return False
    if is_elevated():
        return False
    return task_exists()


def cleanup_all() -> None:
    """Uninstall path: remove the Run value and delete the task (UAC only when the task exists)."""
    try:
        autostart.disable()
    except OSError as exc:
        log.warning("admin_task: cleanup cannot remove Run value: %s", exc)
    if task_exists():
        ok, message = delete()
        if not ok:
            log.warning("admin_task: cleanup cannot delete task: %s", message)


def handle_cli(argv: Sequence[str]) -> int | None:
    """Handle maintenance flags before the GUI starts; None when argv has none of them."""
    if UNINSTALL_FLAG in argv:
        cleanup_all()
        return 0
    return None


if __name__ == "__main__":
    result = handle_cli(sys.argv[1:])
    if result is None:
        print(f"usage: python -m hotkey_agent.admin_task {UNINSTALL_FLAG}", file=sys.stderr)
        result = 2
    sys.exit(result)
