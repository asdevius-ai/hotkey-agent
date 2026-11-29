"""admin_task: task XML, schtasks command lines and the elevation wrapper with fake backends.

Safety: an autouse fixture replaces every path that could start schtasks.exe or ShellExecuteExW, so no
test can create a real task or show a UAC prompt. Only read-only token / user-name queries run for real.
"""

from __future__ import annotations

import ctypes
import os
import re
import subprocess
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from ctypes import wintypes
from pathlib import Path

import pytest

from hotkey_agent import admin_task, autostart
from hotkey_agent.config import Config
from hotkey_agent.i18n import t

NS = {"t": admin_task.TASK_NS}


class FakeBackend:
    def __init__(self, handle: int | None = 1234, error: int = 0, wait_result: int = 0,
                 exit_code: int | None = 0) -> None:
        self.handle = handle
        self.error = error
        self.wait_result = wait_result
        self._exit_code = exit_code
        self.calls: list[tuple] = []
        self.closed: list[int] = []

    def shell_execute_runas(self, file: str, params: str) -> tuple[int | None, int]:
        self.calls.append(("runas", file, params))
        return self.handle, self.error

    def wait(self, handle: int, timeout_ms: int) -> int:
        self.calls.append(("wait", handle, timeout_ms))
        return self.wait_result

    def exit_code(self, handle: int) -> int | None:
        return self._exit_code

    def close(self, handle: int) -> None:
        self.closed.append(handle)


@pytest.fixture(autouse=True)
def no_real_schtasks(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Block real schtasks / UAC; record direct runs (default: task missing)."""
    calls: list[list[str]] = []

    def fake_direct(args: Sequence[str], timeout: float) -> tuple[int | None, bytes]:
        calls.append(list(args))
        return 1, b"ERROR: not found"

    class Forbidden:
        def shell_execute_runas(self, file: str, params: str) -> tuple[int | None, int]:
            raise AssertionError("UAC must never be triggered by tests")

    monkeypatch.setattr(admin_task, "_run_direct", fake_direct)
    monkeypatch.setattr(admin_task, "_backend", Forbidden())
    monkeypatch.setattr(autostart, "winreg", None)  # any real registry use fails loudly
    return calls


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    cmd = [r"C:\Program Files\hotkey agent\hotkey-agent.exe"]
    monkeypatch.setattr(autostart, "app_command", lambda: list(cmd))
    return cmd


def _parse(xml: str) -> ET.Element:
    assert xml.startswith('<?xml version="1.0" encoding="UTF-16"?>')
    body = re.sub(r"^<\?xml[^>]*\?>", "", xml)
    return ET.fromstring(body)


def _argv(cmdline: str) -> list[str]:
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32.CommandLineToArgvW.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int))
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel32.LocalFree.restype = ctypes.c_void_p
    n = ctypes.c_int(0)
    arr = shell32.CommandLineToArgvW("x.exe " + cmdline, ctypes.byref(n))
    try:
        return [arr[i] for i in range(1, n.value)]
    finally:
        kernel32.LocalFree(arr)


# --- XML -----------------------------------------------------------------------------------------------
def test_xml_principal_and_settings() -> None:
    root = _parse(admin_task.build_task_xml([r"C:\app\hotkey-agent.exe", "--no-relaunch"], False,
                                            "PC\\user"))
    assert root.tag == f"{{{admin_task.TASK_NS}}}Task"
    assert root.get("version") == "1.2"
    p = root.find("t:Principals/t:Principal", NS)
    assert p is not None
    assert p.findtext("t:UserId", None, NS) == "PC\\user"
    assert p.findtext("t:LogonType", None, NS) == "InteractiveToken"
    assert p.findtext("t:RunLevel", None, NS) == "HighestAvailable"
    s = root.find("t:Settings", NS)
    assert s is not None
    expected = {
        "MultipleInstancesPolicy": "IgnoreNew",
        "DisallowStartIfOnBatteries": "false",
        "StopIfGoingOnBatteries": "false",
        "ExecutionTimeLimit": "PT0S",
        "AllowHardTerminate": "true",
        "Hidden": "false",
        "Enabled": "true",
        "AllowStartOnDemand": "true",
        "Priority": "4",
    }
    for tag, value in expected.items():
        assert s.findtext(f"t:{tag}", None, NS) == value, tag
    assert root.find("t:Actions", NS).get("Context") == "Author"


def test_xml_without_logon_trigger() -> None:
    root = _parse(admin_task.build_task_xml([r"C:\app\a.exe"], False, "PC\\user"))
    triggers = root.find("t:Triggers", NS)
    assert triggers is not None and len(triggers) == 0
    assert root.find(".//t:LogonTrigger", NS) is None


def test_xml_with_logon_trigger_for_this_user() -> None:
    root = _parse(admin_task.build_task_xml([r"C:\app\a.exe"], True, "PC\\user"))
    trig = root.find("t:Triggers/t:LogonTrigger", NS)
    assert trig is not None
    assert [child.tag.split("}")[1] for child in trig] == ["Enabled", "UserId", "Delay"]  # schema order
    assert trig.findtext("t:Enabled", None, NS) == "true"
    assert trig.findtext("t:UserId", None, NS) == "PC\\user"
    assert trig.findtext("t:Delay", None, NS) == "PT5S"


def test_xml_escaping_paths_spaces_quotes_and_markup() -> None:
    exe = r"C:\Program Files\R&D <tools>\hotkey-agent.exe"
    args = ["-m", "hotkey_agent", r"C:\dir with space\x", 'say "hi"', "a&b", "--no-relaunch"]
    xml = admin_task.build_task_xml([exe, *args], True, "ДОМЕН\\Користувач & Co")
    root = _parse(xml)
    ex = root.find("t:Actions/t:Exec", NS)
    assert ex.findtext("t:Command", None, NS) == exe
    arguments = ex.findtext("t:Arguments", None, NS)
    assert arguments == subprocess.list2cmdline(args)
    assert _argv(arguments) == args  # Windows parses it back to the same argv
    assert ex.findtext("t:WorkingDirectory", None, NS) == r"C:\Program Files\R&D <tools>"
    assert root.find("t:Principals/t:Principal", NS).findtext("t:UserId", None, NS) == "ДОМЕН\\Користувач & Co"


def test_xml_exec_child_order_and_no_arguments() -> None:
    root = _parse(admin_task.build_task_xml([r"C:\app\a.exe"], False, "u"))
    ex = root.find("t:Actions/t:Exec", NS)
    assert [c.tag.split("}")[1] for c in ex] == ["Command", "WorkingDirectory"]


def test_xml_empty_command_rejected() -> None:
    with pytest.raises(ValueError):
        admin_task.build_task_xml([], False, "u")


def test_task_command_adds_no_relaunch(app: list[str]) -> None:
    assert admin_task.task_command() == [*app, "--no-relaunch"]


# --- parsing schtasks /Query /XML output ----------------------------------------------------------------
def test_parse_round_trip_and_ansi_output(app: list[str]) -> None:
    xml = admin_task.build_task_xml(admin_task.task_command(), True, "PC\\user")
    # schtasks prints CRLF-CR line ends in the console code page despite the UTF-16 declaration
    raw = xml.replace("\n", "\r\r\n").encode("utf-8")
    info = admin_task.parse_task_xml(admin_task._decode(raw))
    assert info == admin_task.TaskInfo(True, app[0], "--no-relaunch")
    assert admin_task.is_current(info, True)
    assert not admin_task.is_current(info, False)
    utf16 = admin_task._decode(xml.encode("utf-16"))
    assert admin_task.parse_task_xml(utf16) == info


def test_parse_garbage() -> None:
    assert admin_task.parse_task_xml("not xml") is None
    assert admin_task.parse_task_xml(f'<Task xmlns="{admin_task.TASK_NS}"/>') is None


def test_is_current_detects_moved_app(app: list[str]) -> None:
    info = admin_task.TaskInfo(False, r"C:\old\hotkey-agent.exe", "--no-relaunch")
    assert not admin_task.is_current(info, False)
    quoted = admin_task.TaskInfo(False, f'"{app[0]}"', "--no-relaunch")
    assert admin_task.is_current(quoted, False)
    mangled = admin_task.TaskInfo(False, app[0].replace("agent", "agent").upper(), "--no-relaunch")
    assert admin_task.is_current(mangled, False)


def test_is_current_tolerates_codepage_mixup(monkeypatch: pytest.MonkeyPatch) -> None:
    exe = r"D:\Програми\hk\hotkey-agent.exe"
    monkeypatch.setattr(autostart, "app_command", lambda: [exe])
    shown = exe.encode("cp1251").decode("cp866")  # same bytes, wrong single-byte code page
    assert admin_task.is_current(admin_task.TaskInfo(False, shown, "--no-relaunch"), False)


# --- schtasks command lines -----------------------------------------------------------------------------
def test_schtasks_args() -> None:
    assert admin_task.query_args() == ["/Query", "/TN", "hotkey-agent-admin", "/XML"]
    assert admin_task.create_args(r"C:\T\a b.xml") == ["/Create", "/TN", "hotkey-agent-admin", "/XML",
                                                       r"C:\T\a b.xml", "/F"]
    assert admin_task.delete_args() == ["/Delete", "/TN", "hotkey-agent-admin", "/F"]
    assert admin_task.run_args() == ["/Run", "/TN", "hotkey-agent-admin"]
    assert subprocess.list2cmdline(admin_task.create_args(r"C:\T\a b.xml")) == (
        r'/Create /TN hotkey-agent-admin /XML "C:\T\a b.xml" /F')


def test_schtasks_exe_is_system32() -> None:
    exe = admin_task.schtasks_exe()
    assert exe.lower().endswith(r"\system32\schtasks.exe")
    assert os.path.isfile(exe)


def test_task_exists_and_run_now_use_direct(no_real_schtasks: list[list[str]],
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    assert admin_task.task_exists() is False
    assert admin_task.run_now() is False
    monkeypatch.setattr(admin_task, "_run_direct", lambda args, timeout: (0, b""))
    assert admin_task.task_exists() is True
    assert admin_task.run_now() is True
    assert no_real_schtasks == [admin_task.query_args(), admin_task.run_args()]


def test_real_direct_runner_uses_no_window(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        seen["argv"], seen["kwargs"] = argv, kwargs
        return subprocess.CompletedProcess(argv, 0, b"out", b"")

    monkeypatch.undo()  # restore the real _run_direct, then stub subprocess.run under it
    monkeypatch.setattr(admin_task.subprocess, "run", fake_run)
    code, out = admin_task._run_direct(admin_task.query_args(), 5)
    assert (code, out) == (0, b"out")
    assert seen["argv"][0].lower().endswith("schtasks.exe")
    assert seen["argv"][1:] == admin_task.query_args()
    assert seen["kwargs"]["creationflags"] & admin_task.CREATE_NO_WINDOW
    assert seen["kwargs"]["timeout"] == 5


# --- ShellExecuteEx wrapper ---------------------------------------------------------------------------
def test_shellexecuteinfo_layout() -> None:
    expected = 112 if ctypes.sizeof(ctypes.c_void_p) == 8 else 60
    assert ctypes.sizeof(admin_task.SHELLEXECUTEINFOW) == expected


def test_run_elevated_success(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeBackend(exit_code=0)
    monkeypatch.setattr(admin_task, "_backend", fake)
    assert admin_task.run_elevated(r"C:\W\schtasks.exe", "/Delete /TN x /F") == (0, 0)
    assert fake.calls[0] == ("runas", r"C:\W\schtasks.exe", "/Delete /TN x /F")
    assert fake.calls[1] == ("wait", 1234, 120_000)
    assert fake.closed == [1234]


def test_run_elevated_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeBackend(handle=None, error=admin_task.ERROR_CANCELLED)
    monkeypatch.setattr(admin_task, "_backend", fake)
    assert admin_task.run_elevated("x.exe", "") == (None, 1223)
    assert fake.closed == []


def test_run_elevated_timeout_closes_handle(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeBackend(wait_result=admin_task.WAIT_TIMEOUT)
    monkeypatch.setattr(admin_task, "_backend", fake)
    assert admin_task.run_elevated("x.exe", "", timeout_s=1) == (None, admin_task.WAIT_TIMEOUT)
    assert fake.closed == [1234]


def test_run_elevated_nonzero_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(admin_task, "_backend", FakeBackend(exit_code=1))
    assert admin_task.run_elevated("x.exe", "") == (1, 0)


# --- create / delete ----------------------------------------------------------------------------------
@pytest.fixture
def not_elevated(monkeypatch: pytest.MonkeyPatch, app: list[str]) -> None:
    monkeypatch.setattr(admin_task, "is_elevated", lambda: False)
    monkeypatch.setattr(admin_task, "current_user", lambda: "PC\\user")


def test_create_via_uac_writes_utf16_and_removes_temp(monkeypatch: pytest.MonkeyPatch,
                                                      not_elevated: None) -> None:
    seen: dict = {}

    class Capturing(FakeBackend):
        def shell_execute_runas(self, file: str, params: str) -> tuple[int | None, int]:
            seen["file"], seen["params"] = file, params
            path = _argv(params)[4]
            seen["path"] = path
            seen["raw"] = Path(path).read_bytes()
            return super().shell_execute_runas(file, params)

    monkeypatch.setattr(admin_task, "_backend", Capturing(exit_code=0))
    ok, message = admin_task.create(logon_trigger=True)
    assert (ok, message) == (True, t("settings.admin.created"))
    assert seen["file"].lower().endswith("schtasks.exe")
    args = _argv(seen["params"])
    assert args[:4] == ["/Create", "/TN", "hotkey-agent-admin", "/XML"] and args[5:] == ["/F"]
    assert seen["raw"].startswith(b"\xff\xfe")  # UTF-16 LE with BOM, as the declaration says
    root = _parse(seen["raw"].decode("utf-16").replace("\r\n", "\n"))
    assert root.find("t:Triggers/t:LogonTrigger", NS) is not None
    assert root.find("t:Actions/t:Exec", NS).findtext("t:Arguments", None, NS) == "--no-relaunch"
    assert not os.path.exists(seen["path"])


def test_create_uac_cancelled(monkeypatch: pytest.MonkeyPatch, not_elevated: None) -> None:
    created: list[str] = []
    real_mkstemp = admin_task.tempfile.mkstemp

    def spy_mkstemp(**kwargs: str) -> tuple[int, str]:
        fd, path = real_mkstemp(**kwargs)
        created.append(path)
        return fd, path

    monkeypatch.setattr(admin_task.tempfile, "mkstemp", spy_mkstemp)
    monkeypatch.setattr(admin_task, "_backend", FakeBackend(handle=None, error=1223))
    assert admin_task.create(False) == (False, t("settings.admin.uac_cancelled"))
    assert created and not os.path.exists(created[0])


def test_create_schtasks_failure(monkeypatch: pytest.MonkeyPatch, not_elevated: None) -> None:
    monkeypatch.setattr(admin_task, "_backend", FakeBackend(exit_code=1))
    ok, message = admin_task.create(False)
    assert not ok
    assert message == t("settings.admin.create_failed", detail="schtasks exit code 1")


def test_delete_via_uac(monkeypatch: pytest.MonkeyPatch, not_elevated: None) -> None:
    fake = FakeBackend(exit_code=0)
    monkeypatch.setattr(admin_task, "_backend", fake)
    assert admin_task.delete() == (True, t("settings.admin.deleted"))
    assert fake.calls[0][2] == "/Delete /TN hotkey-agent-admin /F"
    monkeypatch.setattr(admin_task, "_backend", FakeBackend(handle=None, error=1223))
    assert admin_task.delete() == (False, t("settings.admin.uac_cancelled"))
    monkeypatch.setattr(admin_task, "_backend", FakeBackend(wait_result=admin_task.WAIT_TIMEOUT))
    assert admin_task.delete() == (False, t("settings.admin.delete_failed", detail="timeout"))


def test_elevated_runs_schtasks_directly(monkeypatch: pytest.MonkeyPatch, app: list[str]) -> None:
    calls: list[list[str]] = []

    def direct(args: Sequence[str], timeout: float) -> tuple[int | None, bytes]:
        calls.append(list(args))
        return (0, b"SUCCESS") if args[0] == "/Delete" else (1, b"ERROR: Access is denied.\r\n")

    monkeypatch.setattr(admin_task, "is_elevated", lambda: True)
    monkeypatch.setattr(admin_task, "current_user", lambda: "PC\\user")
    monkeypatch.setattr(admin_task, "_run_direct", direct)
    assert admin_task.delete() == (True, t("settings.admin.deleted"))
    ok, message = admin_task.create(False)
    assert not ok
    assert message == t("settings.admin.create_failed",
                        detail="schtasks exit code 1: ERROR: Access is denied.")
    assert [c[0] for c in calls] == ["/Delete", "/Create"]


# --- ensure / relaunch / cleanup / CLI ----------------------------------------------------------------
def test_ensure_skips_uac_when_current(monkeypatch: pytest.MonkeyPatch, app: list[str]) -> None:
    created: list[bool] = []
    monkeypatch.setattr(admin_task, "create", lambda trig: (created.append(trig), (True, "c"))[1])
    monkeypatch.setattr(admin_task, "query_task",
                        lambda: admin_task.TaskInfo(True, app[0], "--no-relaunch"))
    assert admin_task.ensure(True)[0] is True and created == []
    assert admin_task.ensure(False) == (True, "c") and created == [False]
    monkeypatch.setattr(admin_task, "query_task", lambda: None)
    admin_task.ensure(True)
    assert created == [False, True]


@pytest.mark.parametrize(("admin", "elevated", "exists", "argv", "expected"), [
    (True, False, True, [], True),
    (False, False, True, [], False),
    (True, True, True, [], False),
    (True, False, False, [], False),
    (True, False, True, ["--no-relaunch"], False),
    (True, False, True, ["--autostart"], True),
])
def test_should_relaunch_elevated(monkeypatch: pytest.MonkeyPatch, admin: bool, elevated: bool,
                                  exists: bool, argv: list[str], expected: bool) -> None:
    cfg = Config()
    cfg.general.admin_mode = admin
    monkeypatch.setattr(admin_task, "is_elevated", lambda: elevated)
    monkeypatch.setattr(admin_task, "task_exists", lambda: exists)
    assert admin_task.should_relaunch_elevated(cfg, argv) is expected


def test_cleanup_all(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    monkeypatch.setattr(autostart, "disable", lambda: events.append("run-off"))
    monkeypatch.setattr(admin_task, "delete", lambda: (events.append("delete"), (True, ""))[1])
    monkeypatch.setattr(admin_task, "task_exists", lambda: False)
    admin_task.cleanup_all()
    assert events == ["run-off"]  # no task -> no UAC prompt
    monkeypatch.setattr(admin_task, "task_exists", lambda: True)
    admin_task.cleanup_all()
    assert events == ["run-off", "run-off", "delete"]


def test_cleanup_all_survives_registry_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(autostart, "disable", boom)
    monkeypatch.setattr(admin_task, "task_exists", lambda: False)
    admin_task.cleanup_all()


def test_handle_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    monkeypatch.setattr(admin_task, "cleanup_all", lambda: calls.append(1))
    assert admin_task.handle_cli([]) is None
    assert admin_task.handle_cli(["--autostart"]) is None
    assert calls == []
    assert admin_task.handle_cli(["--uninstall-cleanup"]) == 0
    assert calls == [1]


# --- real read-only Win32 queries -----------------------------------------------------------------------
def test_is_elevated_returns_bool() -> None:
    assert isinstance(admin_task.is_elevated(), bool)


def test_current_user_has_name() -> None:
    name = admin_task.current_user()
    assert isinstance(name, str) and name.strip()
