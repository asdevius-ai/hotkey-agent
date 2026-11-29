"""Unit tests for actions.execute: every low-level sender is monkeypatched (no real input, no launches)."""

from __future__ import annotations

import base64
import ctypes
import subprocess
from types import SimpleNamespace

import pytest

from hotkey_agent import actions
from hotkey_agent.actions import Action


@pytest.fixture
def keys(monkeypatch):
    sent: list[tuple[int, bool]] = []
    monkeypatch.setattr(actions, "_send_input", lambda events: sent.extend(events))
    return sent


@pytest.fixture
def shell(monkeypatch):
    calls: list[tuple[str, str | None]] = []

    def fake(target, args=None):
        calls.append((target, args))
        return True, ""

    monkeypatch.setattr(actions, "_shell_execute", fake)
    return calls


def test_input_struct_size():
    expected = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
    assert ctypes.sizeof(actions.INPUT) == expected
    assert ctypes.sizeof(actions.MOUSEINPUT) == (32 if ctypes.sizeof(ctypes.c_void_p) == 8 else 24)


def test_parse_hotkey():
    assert actions.parse_hotkey("ctrl+shift+esc") == [0x11, 0x10, 0x1B]
    assert actions.parse_hotkey("Win + D") == [0x5B, ord("D")]
    assert actions.parse_hotkey("alt+f4") == [0x12, 0x73]
    assert actions.parse_hotkey("win+left") == [0x5B, 0x25]


@pytest.mark.parametrize("bad", ["", "ctrl+", "ctrl+nonsense", "+", None, 5])
def test_parse_hotkey_invalid(bad):
    with pytest.raises(ValueError):
        actions.parse_hotkey(bad)


def test_extended_flags():
    for vk in (0x25, 0x26, 0x27, 0x28, 0x24, 0x23, 0x2D, 0x2E, 0x21, 0x22, 0x5B):
        assert actions.is_extended_key(vk)
    assert not actions.is_extended_key(0x11)
    inp = actions._make_key_input(0x25, True)
    assert inp.ki.dwFlags == actions.KEYEVENTF_EXTENDEDKEY | actions.KEYEVENTF_KEYUP
    assert actions._make_key_input(ord("A"), False).ki.dwFlags == 0


def test_hotkey_press_and_release_order(keys):
    ok, _ = actions.execute(Action("hotkey", "ctrl+shift+esc"))
    assert ok
    assert keys == [(0x11, False), (0x10, False), (0x1B, False), (0x1B, True), (0x10, True), (0x11, True)]


def test_hotkey_releases_on_error(monkeypatch):
    sent: list[tuple[int, bool]] = []

    def flaky(events):
        if events == [(0x1B, False)]:
            raise OSError("boom")
        sent.extend(events)

    monkeypatch.setattr(actions, "_send_input", flaky)
    ok, _ = actions.execute(Action("hotkey", "ctrl+shift+esc"))
    assert not ok
    assert sent == [(0x11, False), (0x10, False), (0x10, True), (0x11, True)]


def test_hotkey_invalid_value(keys):
    ok, _ = actions.execute(Action("hotkey", "ctrl+bogus"))
    assert not ok
    assert keys == []


def test_media_keys(keys):
    for value, vk in (("play_pause", 0xB3), ("next", 0xB0), ("prev", 0xB1), ("stop", 0xB2)):
        keys.clear()
        assert actions.execute(Action("media", value))[0]
        assert keys == [(vk, False), (vk, True)]
    assert not actions.execute(Action("media", "rewind"))[0]


def test_window_hotkeys_and_show(keys, monkeypatch):
    assert actions.execute(Action("window", "minimize_all"))[0]
    assert keys[:2] == [(0x5B, False), (ord("D"), False)]
    keys.clear()
    assert actions.execute(Action("window", "snap_right"))[0]
    assert keys[:2] == [(0x5B, False), (0x27, False)]
    shown: list[int] = []
    monkeypatch.setattr(actions, "_show_window", lambda cmd: shown.append(cmd) or True)
    for op in ("maximize", "minimize", "restore"):
        assert actions.execute(Action("window", op))[0]
    assert shown == [3, 6, 9]
    monkeypatch.setattr(actions, "_show_window", lambda cmd: False)
    assert not actions.execute(Action("window", "maximize"))[0]
    assert not actions.execute(Action("window", "nope"))[0]


@pytest.mark.parametrize(
    ("url", "valid"),
    [
        ("https://github.com", True),
        ("http://example.com/a?b=1", True),
        ("  https://example.com  ", True),
        ("file:///C:/Windows/notepad.exe", False),
        ("javascript:alert(1)", False),
        ("ftp://example.com", False),
        ("https://", False),
        ("github.com", False),
        ("https://exa mple.com", False),
        ("", False),
        (None, False),
    ],
)
def test_validate_url(url, valid):
    assert (actions.validate_url(url) is not None) is valid


def test_url_action(shell):
    assert actions.execute(Action("url", "https://github.com"))[0]
    assert shell == [("https://github.com", None)]
    shell.clear()
    assert not actions.execute(Action("url", "file:///etc/passwd"))[0]
    assert shell == []


def test_launch_aliases():
    assert actions.resolve_launch_target("Блокнот") == "notepad.exe"
    assert actions.resolve_launch_target("  КАЛЬКУЛЯТОР ") == "calc.exe"
    assert actions.resolve_launch_target("провідник") == "explorer.exe"
    assert actions.resolve_launch_target("налаштування") == "ms-settings:"
    assert actions.resolve_launch_target("диспетчер завдань") == "taskmgr.exe"
    assert actions.resolve_launch_target("панель керування") == "control.exe"
    assert actions.resolve_launch_target("пейнт") == "mspaint.exe"
    assert actions.resolve_launch_target("термінал") == "wt.exe"
    assert actions.resolve_launch_target("командний рядок") == "cmd.exe"


def test_launch_resolution_chain(monkeypatch):
    monkeypatch.setattr(actions, "_app_path_lookup", lambda exe: "C:\\x\\" + exe if exe == "chrome.exe" else None)
    monkeypatch.setattr(actions, "_start_menu_shortcuts", lambda: [("my cool app", "C:\\sm\\My Cool App.lnk")])
    assert actions.resolve_launch_target("chrome") == "C:\\x\\chrome.exe"
    assert actions.resolve_launch_target("my cool app") == "C:\\sm\\My Cool App.lnk"
    assert actions.resolve_launch_target("cool") == "C:\\sm\\My Cool App.lnk"
    assert actions.resolve_launch_target("unknownthing") == "unknownthing"
    assert actions.resolve_launch_target("unknownthing", allow_raw=False) is None


def test_launch_action_and_args(shell, monkeypatch):
    monkeypatch.setattr(actions, "_start_menu_shortcuts", lambda: [])
    assert actions.execute(Action("launch", "блокнот"))[0]
    assert shell[-1] == ("notepad.exe", None)
    assert actions.execute(Action("launch", {"target": "notepad", "args": ["a b.txt", "x"]}))[0]
    assert shell[-1] == ("notepad.exe", '"a b.txt" x')
    assert not actions.execute(Action("launch", {"args": []}))[0]
    assert not actions.execute(Action("launch", ""))[0]


def test_launch_failure(monkeypatch):
    monkeypatch.setattr(actions, "_shell_execute", lambda target, args=None: (False, "code 2"))
    monkeypatch.setattr(actions, "_start_menu_shortcuts", lambda: [])
    ok, _ = actions.execute(Action("launch", "notepad"))
    assert not ok


def _completed(rc=0, out="", err=""):
    return SimpleNamespace(returncode=rc, stdout=out, stderr=err)


def test_powershell_runner(monkeypatch):
    seen: dict = {}

    def fake_run(args, **kw):
        seen["args"], seen["kw"] = args, kw
        return _completed(0, "hello\n")

    monkeypatch.setattr(subprocess, "run", fake_run)
    ok, msg = actions.execute(Action("powershell", "Write-Output hello"))
    assert (ok, msg) == (True, "hello")
    assert seen["args"] == [
        "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", "-",
    ]
    stdin = seen["kw"]["input"]
    assert stdin.isascii()
    b64 = stdin.split("FromBase64String('")[1].split("')")[0]
    assert base64.b64decode(b64).decode("utf-8") == "Write-Output hello"
    assert seen["kw"]["timeout"] == 30
    assert seen["kw"]["creationflags"] == 0x08000000


def test_powershell_failure_truncation_timeout(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _completed(1, "", "e" * 1000))
    ok, msg = actions.execute(Action("powershell", "x"))
    assert not ok
    assert 0 < len(msg) <= 300

    def timeout(*a, **k):
        raise subprocess.TimeoutExpired("powershell", 30)

    monkeypatch.setattr(subprocess, "run", timeout)
    assert actions.execute(Action("powershell", "x"))[0] is False

    def missing(*a, **k):
        raise FileNotFoundError("no powershell")

    monkeypatch.setattr(subprocess, "run", missing)
    assert actions.execute(Action("powershell", "x"))[0] is False
    assert actions.execute(Action("powershell", "  "))[0] is False


class FakeVolume:
    def __init__(self, level=0.5, muted=False):
        self.level, self.muted = level, muted

    def install(self, monkeypatch):
        monkeypatch.setattr(actions, "_volume_get", lambda: self.level)
        monkeypatch.setattr(actions, "_volume_set", self._set)
        monkeypatch.setattr(actions, "_volume_get_mute", lambda: self.muted)
        monkeypatch.setattr(actions, "_volume_set_mute", self._set_mute)

    def _set(self, v):
        self.level = max(0.0, min(1.0, v))

    def _set_mute(self, m):
        self.muted = m


def test_volume_routing(monkeypatch, keys):
    vol = FakeVolume(0.5)
    vol.install(monkeypatch)
    assert actions.execute(Action("volume", {"op": "up"}))[0]
    assert vol.level == pytest.approx(0.6)
    assert actions.execute(Action("volume", {"op": "down", "steps": 2}))[0]
    assert vol.level == pytest.approx(0.4)
    assert actions.execute(Action("volume", {"op": "set", "percent": 30}))[0]
    assert vol.level == pytest.approx(0.3)
    assert actions.execute(Action("volume", {"op": "set", "percent": 500}))[0]
    assert vol.level == 1.0
    assert actions.execute(Action("volume", {"op": "mute"}))[0] and vol.muted
    assert actions.execute(Action("volume", {"op": "unmute"}))[0] and not vol.muted
    assert actions.execute(Action("volume", {"op": "toggle_mute"}))[0] and vol.muted
    assert actions.execute(Action("volume", {"op": "toggle_mute"}))[0] and not vol.muted
    assert keys == []  # COM path used, no key presses


def test_volume_bad_values(monkeypatch, keys):
    FakeVolume().install(monkeypatch)
    assert not actions.execute(Action("volume", {"op": "set"}))[0]
    assert not actions.execute(Action("volume", {"op": "set", "percent": "abc"}))[0]
    assert not actions.execute(Action("volume", {"op": "explode"}))[0]
    assert not actions.execute(Action("volume", 42))[0]


def test_volume_falls_back_to_keys(monkeypatch, keys):
    def broken(*a, **k):
        raise OSError("no audio device")

    monkeypatch.setattr(actions, "_volume_get", broken)
    monkeypatch.setattr(actions, "_volume_set", broken)
    monkeypatch.setattr(actions, "_volume_get_mute", broken)
    monkeypatch.setattr(actions, "_volume_set_mute", broken)
    assert actions.execute(Action("volume", {"op": "up"}))[0]
    assert (0xAF, False) in keys and keys.count((0xAF, False)) == 5
    keys.clear()
    assert actions.execute(Action("volume", {"op": "down"}))[0]
    assert (0xAE, False) in keys
    keys.clear()
    assert actions.execute(Action("volume", {"op": "mute"}))[0]
    assert keys == [(0xAD, False), (0xAD, True)]
    assert not actions.execute(Action("volume", {"op": "set", "percent": 20}))[0]


def test_execute_never_raises(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(actions, "_send_input", boom)
    monkeypatch.setattr(actions, "_shell_execute", boom)
    monkeypatch.setattr(actions, "_run_powershell", boom)
    monkeypatch.setattr(actions, "_volume_get", boom)
    monkeypatch.setattr(actions, "_start_menu_shortcuts", boom)
    for kind, value in [
        ("hotkey", "win+d"), ("launch", "x"), ("url", "https://a.b"), ("powershell", "1"),
        ("volume", {"op": "up"}), ("media", "next"), ("window", "snap_left"),
        ("hotkey", None), ("launch", None), ("window", None),
    ]:
        ok, msg = actions.execute(Action(kind, value))  # type: ignore[arg-type]
        assert ok is False or ok is True
        assert isinstance(msg, str)
    ok, msg = actions.execute(Action("nonsense", "x"))  # type: ignore[arg-type]
    assert ok is False
    assert actions.execute(None)[0] is False  # type: ignore[arg-type]


def test_wait_action(monkeypatch) -> None:
    from hotkey_agent import actions as a

    slept = []
    monkeypatch.setattr(a.time, "sleep", lambda s: slept.append(s))
    assert a.execute(a.Action("wait", 1.5)) == (True, "")
    assert slept == [1.5]
    assert a.execute(a.Action("wait", 99))[0] is False
    assert a.execute(a.Action("wait", "x"))[0] is False
    assert a.Action.from_dict({"kind": "wait", "value": 2}).kind == "wait"
