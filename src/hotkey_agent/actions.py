"""Local action executors (no LLM): hotkeys, launching apps, URLs, PowerShell, volume, media, window layout.

Contract (ARCHITECTURE.md §11). The `Action` dataclass and `execute()` signature are fixed by the
orchestrator. Low-level senders (`_send_input`, `_shell_execute`, `_run_powershell`, `_volume_*`,
`_show_window`, `_start_menu_shortcuts`) are module-level so tests can monkeypatch them.

Action.value by kind:
    hotkey      str   "ctrl+shift+esc", "win+d", "alt+f4" (keys joined by "+", case-insensitive)
    launch      str   program name ("Блокнот", "notepad", "calc.exe") or absolute path; optional
                      dict form {"target": str, "args": list[str]}
    url         str   http(s) URL only
    powershell  str   script text (run hidden, non-interactive, -NoProfile, timeout 30 s)
    volume      dict  {"op": "up"|"down"|"set"|"mute"|"unmute"|"toggle_mute", "percent"?: int, "steps"?: int}
    media       str   "play_pause" | "next" | "prev" | "stop"
    window      str   "minimize_all" | "snap_left" | "snap_right" | "maximize" | "minimize" | "restore"
    wait        float seconds to sleep (0..30), used between replayed macro steps
"""

from __future__ import annotations

import base64
import contextlib
import ctypes
import difflib
import gc
import logging
import os
import subprocess
import time
from collections.abc import Callable
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from hotkey_agent.i18n import t

log = logging.getLogger(__name__)

ActionKind = Literal["hotkey", "launch", "url", "powershell", "volume", "media", "window", "wait"]
ACTION_KINDS: tuple[str, ...] = (
    "hotkey", "launch", "url", "powershell", "volume", "media", "window", "wait",
)


@dataclass
class Action:
    kind: ActionKind
    value: Any = None
    meta: dict[str, Any] = field(default_factory=dict)  # free-form (e.g. source tool call), not executed

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"kind": self.kind, "value": self.value}
        if self.meta:
            d["meta"] = dict(self.meta)
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Action:
        kind = d.get("kind")
        if kind not in ACTION_KINDS:
            raise ValueError(f"unknown action kind: {kind!r}")
        return cls(kind=kind, value=d.get("value"), meta=dict(d.get("meta") or {}))


# ----------------------------------------------------------------------------------------------
# Win32 structures (SendInput)
# ----------------------------------------------------------------------------------------------

INPUT_KEYBOARD = 1
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
CREATE_NO_WINDOW = 0x08000000
POWERSHELL_TIMEOUT_S = 30
MAX_MESSAGE_CHARS = 300

ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = (
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    )


class KEYBDINPUT(ctypes.Structure):
    _fields_ = (
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    )


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = (("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD))


class _INPUTUnion(ctypes.Union):
    _fields_ = (("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT))


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = (("type", wintypes.DWORD), ("u", _INPUTUnion))


# ----------------------------------------------------------------------------------------------
# Hotkey parsing
# ----------------------------------------------------------------------------------------------

VK_SHIFT, VK_CONTROL, VK_MENU, VK_LWIN = 0x10, 0x11, 0x12, 0x5B
VK_VOLUME_MUTE, VK_VOLUME_DOWN, VK_VOLUME_UP = 0xAD, 0xAE, 0xAF
VK_MEDIA_NEXT_TRACK, VK_MEDIA_PREV_TRACK, VK_MEDIA_STOP, VK_MEDIA_PLAY_PAUSE = 0xB0, 0xB1, 0xB2, 0xB3

_KEY_ALIASES: dict[str, int] = {
    "ctrl": VK_CONTROL, "control": VK_CONTROL,
    "shift": VK_SHIFT,
    "alt": VK_MENU, "menu": VK_MENU,
    "win": VK_LWIN, "windows": VK_LWIN, "meta": VK_LWIN, "super": VK_LWIN, "cmd": VK_LWIN,
    "esc": 0x1B, "escape": 0x1B,
    "enter": 0x0D, "return": 0x0D,
    "tab": 0x09, "space": 0x20, "spacebar": 0x20,
    "backspace": 0x08, "bksp": 0x08,
    "delete": 0x2E, "del": 0x2E,
    "insert": 0x2D, "ins": 0x2D,
    "home": 0x24, "end": 0x23,
    "pageup": 0x21, "pgup": 0x21, "pagedown": 0x22, "pgdn": 0x22, "pgdown": 0x22,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "printscreen": 0x2C, "prtsc": 0x2C, "prtscn": 0x2C, "snapshot": 0x2C,
    "capslock": 0x14, "numlock": 0x90, "scrolllock": 0x91, "pause": 0x13,
    "plus": 0xBB, "minus": 0xBD, "comma": 0xBC, "period": 0xBE,
    "volumeup": VK_VOLUME_UP, "volumedown": VK_VOLUME_DOWN, "volumemute": VK_VOLUME_MUTE,
    "playpause": VK_MEDIA_PLAY_PAUSE, "nexttrack": VK_MEDIA_NEXT_TRACK, "prevtrack": VK_MEDIA_PREV_TRACK,
}
_KEY_ALIASES.update({f"f{n}": 0x70 + n - 1 for n in range(1, 25)})
_KEY_ALIASES.update({chr(c + 32): c for c in range(ord("A"), ord("Z") + 1)})  # VK of a letter is its capital
_KEY_ALIASES.update({chr(c): c for c in range(ord("0"), ord("9") + 1)})

# Keys that need KEYEVENTF_EXTENDEDKEY (arrows, navigation block, Win keys, PrintScreen, NumLock).
_EXTENDED_VKS = frozenset({0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2C, 0x2D, 0x2E, 0x5B, 0x5C, 0x90})


def parse_hotkey(spec: str) -> list[int]:
    """'ctrl+shift+esc' -> [VK_CONTROL, VK_SHIFT, VK_ESCAPE]. Raises ValueError on bad input."""
    if not isinstance(spec, str) or not spec.strip():
        raise ValueError("empty hotkey")
    vks: list[int] = []
    for raw in spec.split("+"):
        name = raw.strip().casefold()
        if not name:
            raise ValueError(f"empty key in hotkey {spec!r}")
        vk = _KEY_ALIASES.get(name)
        if vk is None:
            raise ValueError(f"unknown key {raw.strip()!r}")
        vks.append(vk)
    return vks


def is_extended_key(vk: int) -> bool:
    return vk in _EXTENDED_VKS


def _make_key_input(vk: int, key_up: bool, scan: int = 0) -> INPUT:
    flags = 0
    if is_extended_key(vk):
        flags |= KEYEVENTF_EXTENDEDKEY
    if key_up:
        flags |= KEYEVENTF_KEYUP
    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    inp.ki = KEYBDINPUT(vk, scan, flags, 0, 0)
    return inp


def _send_input(events: list[tuple[int, bool]]) -> None:
    """Send keyboard events [(vk, key_up), ...] through SendInput. Raises OSError on failure."""
    if not events:
        return
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
    user32.SendInput.restype = wintypes.UINT
    user32.MapVirtualKeyW.argtypes = (wintypes.UINT, wintypes.UINT)
    user32.MapVirtualKeyW.restype = wintypes.UINT
    arr = (INPUT * len(events))(*[_make_key_input(vk, up, user32.MapVirtualKeyW(vk, 0)) for vk, up in events])
    sent = user32.SendInput(len(events), arr, ctypes.sizeof(INPUT))
    if sent != len(events):
        raise ctypes.WinError(ctypes.get_last_error())


def _press_keys(vks: list[int]) -> None:
    """Press keys in order, release in reverse order (also when sending fails half-way)."""
    pressed: list[int] = []
    try:
        for vk in vks:
            _send_input([(vk, False)])
            pressed.append(vk)
    finally:
        for vk in reversed(pressed):
            with contextlib.suppress(Exception):
                _send_input([(vk, True)])


# ----------------------------------------------------------------------------------------------
# launch
# ----------------------------------------------------------------------------------------------

# alias (casefolded) -> executable / URI handed to ShellExecute as is
_LAUNCH_ALIASES: dict[str, str] = {
    "блокнот": "notepad.exe", "notepad": "notepad.exe",
    "калькулятор": "calc.exe", "calculator": "calc.exe", "calc": "calc.exe",
    "провідник": "explorer.exe", "explorer": "explorer.exe", "файловий провідник": "explorer.exe",
    "параметри": "ms-settings:", "налаштування": "ms-settings:", "settings": "ms-settings:",
    "диспетчер завдань": "taskmgr.exe", "task manager": "taskmgr.exe", "taskmgr": "taskmgr.exe",
    "панель керування": "control.exe", "control panel": "control.exe", "control": "control.exe",
    "paint": "mspaint.exe", "пейнт": "mspaint.exe", "mspaint": "mspaint.exe",
    "термінал": "wt.exe", "terminal": "wt.exe", "windows terminal": "wt.exe",
    "командний рядок": "cmd.exe", "cmd": "cmd.exe",
}
# alias (casefolded) -> App Paths executable name
_APP_PATH_ALIASES: dict[str, str] = {
    "chrome": "chrome.exe", "google chrome": "chrome.exe", "хром": "chrome.exe",
    "edge": "msedge.exe", "microsoft edge": "msedge.exe", "едж": "msedge.exe",
    "firefox": "firefox.exe", "фаєрфокс": "firefox.exe", "файрфокс": "firefox.exe",
    "telegram": "Telegram.exe", "телеграм": "Telegram.exe",
    "spotify": "Spotify.exe", "спотіфай": "Spotify.exe",
    "code": "Code.exe", "vscode": "Code.exe", "vs code": "Code.exe", "visual studio code": "Code.exe",
}
_APP_PATHS_KEY = r"Software\Microsoft\Windows\CurrentVersion\App Paths"


def _norm_name(name: str) -> str:
    return " ".join(str(name).casefold().split())


def _app_path_lookup(exe: str) -> str | None:
    """Look the executable up in HKCU/HKLM App Paths. Returns an existing path or None."""
    try:
        import winreg
    except ImportError:  # pragma: no cover - non-Windows
        return None
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, rf"{_APP_PATHS_KEY}\{exe}") as key:
                value, _ = winreg.QueryValueEx(key, "")
        except OSError:
            continue
        path = os.path.expandvars(str(value).strip().strip('"'))
        if path and Path(path).exists():
            return path
    return None


_SHORTCUT_CACHE: tuple[float, list[tuple[str, str]]] | None = None


def _start_menu_shortcuts() -> list[tuple[str, str]]:
    """[(casefolded name without extension, absolute .lnk path)] from both Start menu folders (cached 60 s)."""
    global _SHORTCUT_CACHE
    now = time.monotonic()
    if _SHORTCUT_CACHE and now - _SHORTCUT_CACHE[0] < 60:
        return _SHORTCUT_CACHE[1]
    roots = []
    for env in ("APPDATA", "PROGRAMDATA"):
        base = os.environ.get(env)
        if base:
            roots.append(Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
    found: list[tuple[str, str]] = []
    for root in roots:
        try:
            found.extend((lnk.stem.casefold(), str(lnk)) for lnk in root.rglob("*.lnk"))
        except OSError:
            continue
    _SHORTCUT_CACHE = (now, found)
    return found


def _find_shortcut(name: str) -> str | None:
    wanted = _norm_name(name)
    if len(wanted) < 2:
        return None
    items = [
        (stem, path)
        for stem, path in _start_menu_shortcuts()
        if not any(bad in stem for bad in ("uninstall", "видалити", "remove"))
    ]
    for stem, path in items:
        if stem == wanted:
            return path
    for stem, path in items:
        if stem.startswith(wanted):
            return path
    if len(wanted) >= 4:
        for stem, path in items:
            if wanted in stem:
                return path
        best = difflib.get_close_matches(wanted, [s for s, _ in items], n=1, cutoff=0.8)
        if best:
            return next(path for stem, path in items if stem == best[0])
    return None


def resolve_launch_target(name: str, allow_raw: bool = True) -> str | None:
    """Map a friendly name to something ShellExecute can open.

    Order: absolute path, built-in aliases, App Paths registry, Start-menu shortcut, and (only when
    `allow_raw`) the name itself (e.g. 'calc.exe', resolved through PATH by the shell).
    """
    raw = str(name or "").strip().strip('"')
    if not raw:
        return None
    key = _norm_name(raw)
    if os.path.isabs(raw) and Path(raw).exists():
        return raw
    if key in _LAUNCH_ALIASES:
        return _LAUNCH_ALIASES[key]
    exe = _APP_PATH_ALIASES.get(key) or (raw if key.endswith(".exe") else None)
    if exe:
        found = _app_path_lookup(exe)
        if found:
            return found
    link = _find_shortcut(raw)
    if link:
        return link
    return raw if allow_raw else None


def _shell_execute(target: str, args: str | None = None) -> tuple[bool, str]:
    """ShellExecuteW(open). Returns (ok, detail)."""
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.ShellExecuteW.argtypes = (
        wintypes.HWND,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_int,
    )
    shell32.ShellExecuteW.restype = ctypes.c_void_p
    rc = shell32.ShellExecuteW(None, "open", target, args or None, None, 1) or 0
    if rc <= 32:
        return False, f"ShellExecute code {rc}"
    return True, ""


def _short(text: str, limit: int = MAX_MESSAGE_CHARS) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _do_launch(value: Any) -> tuple[bool, str]:
    args: list[str] = []
    if isinstance(value, dict):
        target = value.get("target")
        raw_args = value.get("args") or []
        if isinstance(raw_args, str):
            raw_args = [raw_args]
        args = [str(a) for a in raw_args]
    else:
        target = value
    if not isinstance(target, str) or not target.strip():
        return False, t("fast.error_bad_value")
    display = target.strip()
    resolved = resolve_launch_target(display) or display
    ok, detail = _shell_execute(resolved, subprocess.list2cmdline(args) if args else None)
    if not ok:
        log.info("launch failed: %s (%s)", display, detail)
        return False, t("fast.error_launch", name=display)
    return True, t("fast.opened_app", name=display)


# ----------------------------------------------------------------------------------------------
# url
# ----------------------------------------------------------------------------------------------


def validate_url(url: Any) -> str | None:
    """Return the cleaned URL when it is a plain http(s) URL, else None."""
    if not isinstance(url, str):
        return None
    cleaned = url.strip()
    if not cleaned or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        return None
    try:
        parsed = urlparse(cleaned)
        host = parsed.hostname
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not host:
        return None
    return cleaned


def _do_url(value: Any) -> tuple[bool, str]:
    url = validate_url(value)
    if url is None:
        return False, t("fast.error_url")
    ok, detail = _shell_execute(url)
    if not ok:
        log.info("open url failed: %s", detail)
        return False, t("fast.error_url")
    return True, t("fast.opened_url")


# ----------------------------------------------------------------------------------------------
# powershell
# ----------------------------------------------------------------------------------------------

_PS_ARGS = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", "-"]


def _ps_stdin(script: str) -> str:
    """ASCII-only stdin: powershell.exe decodes piped stdin in the OEM code page, so ship the script as base64."""
    b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
    return (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
        f"Invoke-Expression ([System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{b64}')))\n"
    )


def _run_powershell(script: str, timeout: float = POWERSHELL_TIMEOUT_S) -> tuple[bool, str]:
    """Run a script (stdin) hidden. Returns (returncode == 0, short stdout/stderr)."""
    try:
        proc = subprocess.run(
            _PS_ARGS,
            input=_ps_stdin(script),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return False, t("fast.error_timeout")
    except OSError as exc:
        return False, _short(str(exc))
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    text = out if proc.returncode == 0 and out else (err or out)
    return proc.returncode == 0, _short(text) if text else t("fast.powershell_done")


def _do_powershell(value: Any) -> tuple[bool, str]:
    if not isinstance(value, str) or not value.strip():
        return False, t("fast.error_bad_value")
    return _run_powershell(value)


# ----------------------------------------------------------------------------------------------
# volume (Core Audio via comtypes, key presses as a fallback)
# ----------------------------------------------------------------------------------------------

VOLUME_STEP = 0.10  # one "step" of up/down = 10 %
_VOLUME_OPS = ("up", "down", "set", "mute", "unmute", "toggle_mute")


def _with_endpoint(fn: Callable[[Any], Any]) -> Any:
    """Run fn(IAudioEndpointVolume) on the default render device. Raises on any COM failure."""
    from ctypes import POINTER, c_float, c_uint
    from ctypes.wintypes import BOOL, DWORD

    import comtypes
    from comtypes import COMMETHOD, GUID, HRESULT, IUnknown

    class IAudioEndpointVolume(IUnknown):
        _iid_ = GUID("{5CDF2C82-841E-4546-9722-0CF74078229A}")
        _methods_ = (
            COMMETHOD([], HRESULT, "RegisterControlChangeNotify", (["in"], ctypes.c_void_p, "pNotify")),
            COMMETHOD([], HRESULT, "UnregisterControlChangeNotify", (["in"], ctypes.c_void_p, "pNotify")),
            COMMETHOD([], HRESULT, "GetChannelCount", (["out"], POINTER(c_uint), "pnChannelCount")),
            COMMETHOD(
                [], HRESULT, "SetMasterVolumeLevel",
                (["in"], c_float, "fLevelDB"), (["in"], POINTER(GUID), "pguidEventContext"),
            ),
            COMMETHOD(
                [], HRESULT, "SetMasterVolumeLevelScalar",
                (["in"], c_float, "fLevel"), (["in"], POINTER(GUID), "pguidEventContext"),
            ),
            COMMETHOD([], HRESULT, "GetMasterVolumeLevel", (["out"], POINTER(c_float), "pfLevelDB")),
            COMMETHOD([], HRESULT, "GetMasterVolumeLevelScalar", (["out"], POINTER(c_float), "pfLevel")),
            COMMETHOD(
                [], HRESULT, "SetChannelVolumeLevel",
                (["in"], c_uint, "nChannel"), (["in"], c_float, "fLevelDB"),
                (["in"], POINTER(GUID), "pguidEventContext"),
            ),
            COMMETHOD(
                [], HRESULT, "SetChannelVolumeLevelScalar",
                (["in"], c_uint, "nChannel"), (["in"], c_float, "fLevel"),
                (["in"], POINTER(GUID), "pguidEventContext"),
            ),
            COMMETHOD(
                [], HRESULT, "GetChannelVolumeLevel",
                (["in"], c_uint, "nChannel"), (["out"], POINTER(c_float), "pfLevelDB"),
            ),
            COMMETHOD(
                [], HRESULT, "GetChannelVolumeLevelScalar",
                (["in"], c_uint, "nChannel"), (["out"], POINTER(c_float), "pfLevel"),
            ),
            COMMETHOD(
                [], HRESULT, "SetMute", (["in"], BOOL, "bMute"), (["in"], POINTER(GUID), "pguidEventContext")
            ),
            COMMETHOD([], HRESULT, "GetMute", (["out"], POINTER(BOOL), "pbMute")),
            COMMETHOD(
                [], HRESULT, "GetVolumeStepInfo",
                (["out"], POINTER(c_uint), "pnStep"), (["out"], POINTER(c_uint), "pnStepCount"),
            ),
            COMMETHOD([], HRESULT, "VolumeStepUp", (["in"], POINTER(GUID), "pguidEventContext")),
            COMMETHOD([], HRESULT, "VolumeStepDown", (["in"], POINTER(GUID), "pguidEventContext")),
            COMMETHOD([], HRESULT, "QueryHardwareSupport", (["out"], POINTER(DWORD), "pdwHardwareSupportMask")),
            COMMETHOD(
                [], HRESULT, "GetVolumeRange",
                (["out"], POINTER(c_float), "pfLevelMinDB"), (["out"], POINTER(c_float), "pfLevelMaxDB"),
                (["out"], POINTER(c_float), "pfVolumeIncrementDB"),
            ),
        )

    class IMMDevice(IUnknown):
        _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
        _methods_ = (
            COMMETHOD(
                [], HRESULT, "Activate",
                (["in"], POINTER(GUID), "iid"), (["in"], DWORD, "dwClsCtx"),
                (["in"], POINTER(DWORD), "pActivationParams"),
                (["out"], POINTER(POINTER(IUnknown)), "ppInterface"),
            ),
        )

    class IMMDeviceEnumerator(IUnknown):
        _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
        _methods_ = (
            COMMETHOD(
                [], HRESULT, "EnumAudioEndpoints",
                (["in"], DWORD, "dataFlow"), (["in"], DWORD, "dwStateMask"),
                (["out"], POINTER(ctypes.c_void_p), "ppDevices"),
            ),
            COMMETHOD(
                [], HRESULT, "GetDefaultAudioEndpoint",
                (["in"], DWORD, "dataFlow"), (["in"], DWORD, "role"),
                (["out"], POINTER(POINTER(IMMDevice)), "ppDevice"),
            ),
        )

    clsid = GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
    initialized = False
    try:
        comtypes.CoInitialize()
        initialized = True
    except OSError:
        pass
    try:
        enumerator = comtypes.CoCreateInstance(clsid, IMMDeviceEnumerator, comtypes.CLSCTX_INPROC_SERVER)
        device = enumerator.GetDefaultAudioEndpoint(0, 1)  # eRender, eMultimedia
        iface = device.Activate(IAudioEndpointVolume._iid_, comtypes.CLSCTX_ALL, None)
        endpoint = iface.QueryInterface(IAudioEndpointVolume)
        return fn(endpoint)
    finally:
        enumerator = device = iface = endpoint = None  # noqa: F841  (release COM refs before uninit)
        if initialized:
            with contextlib.suppress(Exception):
                gc.collect()
                comtypes.CoUninitialize()


def _volume_get() -> float:
    """Master volume as 0..1."""
    return float(_with_endpoint(lambda ep: ep.GetMasterVolumeLevelScalar()))


def _volume_set(level: float) -> None:
    level = max(0.0, min(1.0, float(level)))
    _with_endpoint(lambda ep: ep.SetMasterVolumeLevelScalar(level, None))


def _volume_get_mute() -> bool:
    return bool(_with_endpoint(lambda ep: ep.GetMute()))


def _volume_set_mute(mute: bool) -> None:
    _with_endpoint(lambda ep: ep.SetMute(1 if mute else 0, None))


def _clamp_int(value: Any, lo: int, hi: int, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, number))


def _press_key_repeat(vk: int, times: int) -> None:
    for _ in range(max(1, times)):
        _press_keys([vk])


def _volume_via_keys(op: str, steps: int) -> tuple[bool, str]:
    if op == "up":
        _press_key_repeat(VK_VOLUME_UP, steps * 5)  # one key press = 2 %
        return True, t("fast.volume_up")
    if op == "down":
        _press_key_repeat(VK_VOLUME_DOWN, steps * 5)
        return True, t("fast.volume_down")
    if op in ("mute", "unmute", "toggle_mute"):
        # Without COM the mute state is unknown: the key toggles.
        _press_keys([VK_VOLUME_MUTE])
        return True, t("fast.unmute") if op == "unmute" else t("fast.mute")
    return False, t("fast.error_bad_value")


def _do_volume(value: Any) -> tuple[bool, str]:
    if isinstance(value, str):
        value = {"op": value}
    if not isinstance(value, dict):
        return False, t("fast.error_bad_value")
    op = str(value.get("op", "")).strip().casefold()
    if op not in _VOLUME_OPS:
        return False, t("fast.error_bad_value")
    steps = _clamp_int(value.get("steps"), 1, 20, 1)
    percent = -1
    if op == "set":
        percent = _clamp_int(value.get("percent"), 0, 100, -1)
        if percent < 0:
            return False, t("fast.error_bad_value")
    try:
        if op == "up":
            _volume_set(_volume_get() + VOLUME_STEP * steps)
            return True, t("fast.volume_up")
        if op == "down":
            _volume_set(_volume_get() - VOLUME_STEP * steps)
            return True, t("fast.volume_down")
        if op == "set":
            _volume_set(percent / 100)
            return True, t("fast.volume_set", percent=percent)
        if op == "mute":
            _volume_set_mute(True)
            return True, t("fast.mute")
        if op == "unmute":
            _volume_set_mute(False)
            return True, t("fast.unmute")
        muted = not _volume_get_mute()
        _volume_set_mute(muted)
        return True, t("fast.mute") if muted else t("fast.unmute")
    except Exception as exc:
        log.info("core audio failed (%s), falling back to volume keys", type(exc).__name__)
    if op == "set":
        return False, t("fast.error_volume")
    return _volume_via_keys(op, steps)


# ----------------------------------------------------------------------------------------------
# media, window, hotkey
# ----------------------------------------------------------------------------------------------

_MEDIA = {
    "play_pause": (VK_MEDIA_PLAY_PAUSE, "fast.media_play_pause"),
    "next": (VK_MEDIA_NEXT_TRACK, "fast.media_next"),
    "prev": (VK_MEDIA_PREV_TRACK, "fast.media_prev"),
    "stop": (VK_MEDIA_STOP, "fast.media_stop"),
}

_SW_MAXIMIZE, _SW_MINIMIZE, _SW_RESTORE = 3, 6, 9
_WINDOW_SHOW = {"maximize": _SW_MAXIMIZE, "minimize": _SW_MINIMIZE, "restore": _SW_RESTORE}
_WINDOW_HOTKEYS = {
    "minimize_all": ("win+d", "fast.minimize_all"),
    "snap_left": ("win+left", "fast.snap_left"),
    "snap_right": ("win+right", "fast.snap_right"),
}


def _show_window(cmd: int) -> bool:
    """ShowWindow(foreground window, cmd). False when there is no foreground window."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
    user32.ShowWindow.restype = wintypes.BOOL
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return False
    user32.ShowWindow(hwnd, cmd)
    return True


def _do_media(value: Any) -> tuple[bool, str]:
    entry = _MEDIA.get(str(value).strip().casefold())
    if entry is None:
        return False, t("fast.error_bad_value")
    _press_keys([entry[0]])
    return True, t(entry[1])


def _do_window(value: Any) -> tuple[bool, str]:
    op = str(value).strip().casefold()
    if op in _WINDOW_HOTKEYS:
        spec, key = _WINDOW_HOTKEYS[op]
        _press_keys(parse_hotkey(spec))
        return True, t(key)
    if op in _WINDOW_SHOW:
        if not _show_window(_WINDOW_SHOW[op]):
            return False, t("fast.error_no_window")
        return True, t(f"fast.window_{op}")
    return False, t("fast.error_bad_value")


def _do_hotkey(value: Any) -> tuple[bool, str]:
    try:
        vks = parse_hotkey(value)
    except ValueError:
        return False, t("fast.error_hotkey", keys=str(value))
    _press_keys(vks)
    return True, t("fast.hotkey_sent", keys=str(value).strip())


MAX_WAIT_S = 30.0


def _do_wait(value: Any) -> tuple[bool, str]:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return False, t("fast.error_bad_value")
    if not 0 <= seconds <= MAX_WAIT_S:
        return False, t("fast.error_bad_value")
    time.sleep(seconds)
    return True, ""


_HANDLERS: dict[str, Callable[[Any], tuple[bool, str]]] = {
    "wait": _do_wait,
    "hotkey": _do_hotkey,
    "launch": _do_launch,
    "url": _do_url,
    "powershell": _do_powershell,
    "volume": _do_volume,
    "media": _do_media,
    "window": _do_window,
}


def execute(action: Action) -> tuple[bool, str]:
    """Run one action. Returns (ok, message). Never raises."""
    try:
        handler = _HANDLERS.get(getattr(action, "kind", None))
        if handler is None:
            return False, t("fast.error_bad_value")
        return handler(action.value)
    except Exception as exc:
        log.warning("action %s failed: %s", getattr(action, "kind", "?"), type(exc).__name__)
        return False, t("fast.error", detail=_short(str(exc), 120))
