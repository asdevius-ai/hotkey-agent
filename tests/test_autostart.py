"""autostart: Run value via a fake winreg layer (the real Run key is never touched) and the sync matrix."""

from __future__ import annotations

import ctypes
import subprocess
import sys
from ctypes import wintypes
from pathlib import Path

import pytest

from hotkey_agent import admin_task, autostart


class _FakeKey:
    def __init__(self, store: dict[str, dict[str, object]], path: str) -> None:
        self.store = store
        self.path = path

    def __enter__(self) -> _FakeKey:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


class FakeWinreg:
    HKEY_CURRENT_USER = object()
    KEY_QUERY_VALUE = 0x0001
    KEY_SET_VALUE = 0x0002
    REG_SZ = 1

    def __init__(self) -> None:
        self.keys: dict[str, dict[str, object]] = {}
        self.writes: list[tuple[str, str, int, object]] = []

    def _check_root(self, root: object) -> None:
        assert root is self.HKEY_CURRENT_USER, "only HKCU may be used"

    def OpenKey(self, root: object, path: str, reserved: int = 0, access: int = 0) -> _FakeKey:
        self._check_root(root)
        if path not in self.keys:
            raise FileNotFoundError(path)
        return _FakeKey(self.keys, path)

    def CreateKeyEx(self, root: object, path: str, reserved: int = 0, access: int = 0) -> _FakeKey:
        self._check_root(root)
        self.keys.setdefault(path, {})
        return _FakeKey(self.keys, path)

    def QueryValueEx(self, key: _FakeKey, name: str) -> tuple[object, int]:
        values = key.store[key.path]
        if name not in values:
            raise FileNotFoundError(name)
        return values[name], self.REG_SZ

    def SetValueEx(self, key: _FakeKey, name: str, reserved: int, kind: int, value: object) -> None:
        self.writes.append((key.path, name, kind, value))
        key.store[key.path][name] = value

    def DeleteValue(self, key: _FakeKey, name: str) -> None:
        values = key.store[key.path]
        if name not in values:
            raise FileNotFoundError(name)
        del values[name]


@pytest.fixture
def fake_reg(monkeypatch: pytest.MonkeyPatch) -> FakeWinreg:
    reg = FakeWinreg()
    monkeypatch.setattr(autostart, "winreg", reg)
    return reg


def _argv(cmdline: str) -> list[str]:
    """Split like Windows does (CommandLineToArgvW), to check the quoting really round-trips."""
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32.CommandLineToArgvW.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int))
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel32.LocalFree.restype = ctypes.c_void_p
    n = ctypes.c_int(0)
    arr = shell32.CommandLineToArgvW(cmdline, ctypes.byref(n))
    try:
        return [arr[i] for i in range(n.value)]
    finally:
        kernel32.LocalFree(arr)


# --- app_command / command_line ---------------------------------------------------------------------
def test_app_command_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", r"C:\Program Files\hotkey-agent\hotkey-agent.exe")
    assert autostart.app_command() == [r"C:\Program Files\hotkey-agent\hotkey-agent.exe"]


def test_app_command_source_prefers_pythonw(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delattr(sys, "frozen", raising=False)
    python = tmp_path / "python.exe"
    pythonw = tmp_path / "pythonw.exe"
    python.write_bytes(b"")
    monkeypatch.setattr(sys, "executable", str(python))
    assert autostart.app_command() == [str(python), "-m", "hotkey_agent"]
    pythonw.write_bytes(b"")
    assert autostart.app_command() == [str(pythonw), "-m", "hotkey_agent"]


def test_command_line_quotes_spaces(monkeypatch: pytest.MonkeyPatch) -> None:
    exe = r"C:\Program Files\hotkey agent\hotkey-agent.exe"
    monkeypatch.setattr(autostart, "app_command", lambda: [exe])
    line = autostart.command_line()
    assert line == f'"{exe}" --autostart'
    assert _argv(line) == [exe, "--autostart"]


def test_command_line_source_round_trips(monkeypatch: pytest.MonkeyPatch) -> None:
    cmd = [r"D:\Some Dev\.venv\Scripts\pythonw.exe", "-m", "hotkey_agent"]
    monkeypatch.setattr(autostart, "app_command", lambda: cmd)
    assert _argv(autostart.command_line()) == [*cmd, "--autostart"]
    assert autostart.command_line() == subprocess.list2cmdline([*cmd, "--autostart"])


# --- Run value ----------------------------------------------------------------------------------------
def test_enable_is_enabled_disable(fake_reg: FakeWinreg, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(autostart, "app_command", lambda: [r"C:\A B\hotkey-agent.exe"])
    assert autostart.is_enabled() is False
    autostart.disable()  # no value, no key: no error
    autostart.enable()
    assert autostart.is_enabled() is True
    assert fake_reg.writes == [(autostart.RUN_KEY, "hotkey-agent", FakeWinreg.REG_SZ,
                                r'"C:\A B\hotkey-agent.exe" --autostart')]
    assert autostart.read_value() == r'"C:\A B\hotkey-agent.exe" --autostart'
    autostart.disable()
    assert autostart.is_enabled() is False
    autostart.disable()  # idempotent


def test_enable_refreshes_moved_app(fake_reg: FakeWinreg, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(autostart, "app_command", lambda: [r"C:\old\hotkey-agent.exe"])
    autostart.enable()
    monkeypatch.setattr(autostart, "app_command", lambda: [r"C:\new\hotkey-agent.exe"])
    autostart.enable()
    assert autostart.read_value() == r"C:\new\hotkey-agent.exe --autostart"


def test_other_run_values_untouched(fake_reg: FakeWinreg) -> None:
    fake_reg.keys[autostart.RUN_KEY] = {"OtherApp": "other.exe"}
    autostart.enable()
    autostart.disable()
    assert fake_reg.keys[autostart.RUN_KEY] == {"OtherApp": "other.exe"}


def test_is_enabled_swallows_os_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> str | None:
        raise PermissionError("denied")

    monkeypatch.setattr(autostart, "read_value", boom)
    assert autostart.is_enabled() is False


# --- sync matrix ----------------------------------------------------------------------------------------
class TaskStub:
    def __init__(self, exists: bool = False, trigger: bool = False, create_ok: bool = True,
                 delete_ok: bool = True) -> None:
        self.exists = exists
        self.trigger = trigger
        self.create_ok = create_ok
        self.delete_ok = delete_ok
        self.calls: list[str] = []

    def ensure(self, logon_trigger: bool) -> tuple[bool, str]:
        self.calls.append(f"ensure({logon_trigger})")
        if self.exists and self.trigger == logon_trigger:
            return True, "ok"
        if not self.create_ok:
            return False, "cancelled"
        self.exists, self.trigger = True, logon_trigger
        return True, "ok"

    def task_exists(self) -> bool:
        return self.exists

    def delete(self) -> tuple[bool, str]:
        self.calls.append("delete")
        if not self.delete_ok:
            return False, "cancelled"
        self.exists = self.trigger = False
        return True, "ok"


@pytest.fixture
def stub(monkeypatch: pytest.MonkeyPatch, fake_reg: FakeWinreg) -> TaskStub:
    s = TaskStub()
    for name in ("ensure", "task_exists", "delete"):
        monkeypatch.setattr(admin_task, name, getattr(s, name))
    monkeypatch.setattr(autostart, "app_command", lambda: [r"C:\app\hotkey-agent.exe"])
    return s


def _active(s: TaskStub) -> list[str]:
    mechanisms = []
    if autostart.is_enabled():
        mechanisms.append("run")
    if s.exists and s.trigger:
        mechanisms.append("task-trigger")
    return mechanisms


@pytest.mark.parametrize("start_run", [False, True])
@pytest.mark.parametrize("start_task", [None, False, True])  # None = no task, else its trigger state
@pytest.mark.parametrize(("auto", "admin"), [(False, False), (True, False), (False, True), (True, True)])
def test_sync_matrix(stub: TaskStub, start_run: bool, start_task: bool | None, auto: bool,
                     admin: bool) -> None:
    if start_run:
        autostart.enable()
    if start_task is not None:
        stub.exists, stub.trigger = True, start_task
    autostart.sync(auto, admin)
    expected = []
    if auto:
        expected = ["task-trigger"] if admin else ["run"]
    assert _active(stub) == expected
    assert stub.exists == admin  # admin mode on <=> the task exists (without trigger when autostart off)


def test_sync_no_task_no_uac_when_admin_off(stub: TaskStub) -> None:
    autostart.sync(True, False)
    assert stub.calls == []  # nothing to delete -> no elevation attempt


def test_sync_falls_back_to_run_key_when_task_creation_cancelled(stub: TaskStub) -> None:
    stub.create_ok = False
    autostart.sync(True, True)
    assert _active(stub) == ["run"]
    autostart.sync(False, True)
    assert _active(stub) == []


def test_sync_delete_cancelled_keeps_run_state_consistent(stub: TaskStub) -> None:
    stub.exists, stub.trigger, stub.delete_ok = True, True, False
    autostart.sync(False, False)
    assert autostart.is_enabled() is False
    assert stub.calls == ["delete"]


def test_sync_swallows_registry_errors(stub: TaskStub, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(autostart, "enable", boom)
    autostart.sync(True, False)  # must not raise
