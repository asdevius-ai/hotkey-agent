"""Monitor geometry and DPI (pure ctypes).

All rectangles are ``(left, top, right, bottom)`` in PHYSICAL pixels of the virtual screen (secondary
monitors left of / above the primary have negative coordinates). This holds only in a per-monitor
DPI-aware process; Qt 6 makes the GUI process per-monitor-v2 aware before any window exists, so do not
change the awareness here. In a DPI-unaware process (e.g. plain pytest) Windows returns virtualized
coordinates and GetDpiForMonitor reports 96.

Converting to Qt (logical px):
* ``scale`` == ``dpi / 96`` == ``QScreen.devicePixelRatio()`` (Qt 6 default rounding policy PassThrough).
* Qt keeps each screen's top-left origin in native pixels and scales only the offset inside the screen:
  ``logical = origin + (physical - origin) / scale`` with ``origin = (rect[0], rect[1])`` of that monitor;
  sizes: ``logical_size = physical_size / scale``.
* Alternatively position the window directly in physical pixels with ``SetWindowPos`` on its HWND
  (``int(widget.winId())``), which avoids the conversion entirely.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass

from hotkey_agent.win32 import api

Rect = tuple[int, int, int, int]


@dataclass
class MonitorInfo:
    handle: int
    rect: Rect        # full monitor, physical px
    work_rect: Rect   # without taskbar / app bars, physical px
    dpi: int          # effective DPI (96 = 100 %)
    scale: float      # dpi / 96
    primary: bool


def foreground_window() -> int:
    """HWND of the foreground window, 0 if none."""
    return int(api.GetForegroundWindow() or 0)


def _info(hmon: int | None) -> MonitorInfo | None:
    if not hmon:
        return None
    mi = api.MONITORINFO()
    mi.cbSize = ctypes.sizeof(api.MONITORINFO)
    if not api.GetMonitorInfoW(hmon, ctypes.byref(mi)):
        return None
    dpi = api.get_dpi_for_monitor(hmon) or api.USER_DEFAULT_SCREEN_DPI
    return MonitorInfo(
        handle=int(hmon),
        rect=mi.rcMonitor.as_tuple(),
        work_rect=mi.rcWork.as_tuple(),
        dpi=dpi,
        scale=dpi / api.USER_DEFAULT_SCREEN_DPI,
        primary=bool(mi.dwFlags & api.MONITORINFOF_PRIMARY),
    )


def _primary_or_raise() -> MonitorInfo:
    info = _info(api.MonitorFromPoint(api.POINT(0, 0), api.MONITOR_DEFAULTTOPRIMARY))
    if info is None:
        raise OSError(api.last_error(), "GetMonitorInfoW failed")
    return info


def monitor_for_window(hwnd: int) -> MonitorInfo:
    """Monitor with the largest overlap with ``hwnd`` (nearest one if none; primary for hwnd 0)."""
    hmon = api.MonitorFromWindow(hwnd, api.MONITOR_DEFAULTTONEAREST) if hwnd else None
    return _info(hmon) or _primary_or_raise()


def monitor_for_point(x: int, y: int) -> MonitorInfo:
    """Monitor containing the physical point (nearest one otherwise)."""
    hmon = api.MonitorFromPoint(api.POINT(int(x), int(y)), api.MONITOR_DEFAULTTONEAREST)
    return _info(hmon) or _primary_or_raise()


def all_monitors() -> list[MonitorInfo]:
    """All monitors in EnumDisplayMonitors order."""
    handles: list[int] = []

    def _cb(hmon: int, _hdc: int, _rect: object, _lparam: int) -> bool:
        if hmon:
            handles.append(int(hmon))
        return True

    proc = api.MONITORENUMPROC(_cb)  # referenced until EnumDisplayMonitors returns
    api.EnumDisplayMonitors(None, None, proc, 0)
    result = [m for m in (_info(h) for h in handles) if m is not None]
    return result or [_primary_or_raise()]


def top_center_position(mon: MonitorInfo, width_px: int, height_px: int,
                        margin_px: int = 12) -> tuple[int, int]:
    """Top-left (physical px) for a window centered horizontally in ``mon.work_rect`` near its top.

    Pure. ``width_px``/``height_px``/``margin_px`` are physical (multiply logical sizes by
    ``mon.scale``). The result is clamped so the window stays inside the work area when it fits.
    """
    left, top, right, bottom = mon.work_rect
    work_w, work_h = right - left, bottom - top
    x = left + (work_w - width_px) // 2
    y = top + margin_px
    x = max(left, min(x, right - width_px)) if width_px <= work_w else left
    y = max(top, min(y, bottom - height_px)) if height_px <= work_h else top
    return x, y
