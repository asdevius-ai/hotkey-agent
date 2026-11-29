"""Monitor geometry: pure positioning math plus read-only queries of the real monitors."""

from hotkey_agent.win32 import monitors
from hotkey_agent.win32.monitors import MonitorInfo, top_center_position


def mon(work, rect=None, dpi=96, primary=True) -> MonitorInfo:
    return MonitorInfo(handle=1, rect=rect or work, work_rect=work, dpi=dpi, scale=dpi / 96, primary=primary)


def test_top_center_primary():
    m = mon((0, 0, 1920, 1040), rect=(0, 0, 1920, 1080))
    assert top_center_position(m, 420, 120) == (750, 12)
    assert top_center_position(m, 420, 120, margin_px=0) == (750, 0)


def test_top_center_negative_coordinates_left_and_above():
    left = mon((-2560, -200, 0, 1240), primary=False)
    assert top_center_position(left, 400, 100) == (-2560 + (2560 - 400) // 2, -188)
    above = mon((-500, -1080, 1420, 0), primary=False)
    assert top_center_position(above, 420, 120, margin_px=20) == (-500 + (1920 - 420) // 2, -1060)


def test_top_center_respects_work_area_top_taskbar():
    m = mon((0, 48, 1920, 1080), rect=(0, 0, 1920, 1080))  # taskbar at the top
    assert top_center_position(m, 420, 120)[1] == 60


def test_top_center_dpi_scaled_sizes():
    m = mon((3840, 0, 7680, 2100), rect=(3840, 0, 7680, 2160), dpi=144)
    assert m.scale == 1.5
    w, h, margin = round(420 * m.scale), round(120 * m.scale), round(12 * m.scale)
    assert top_center_position(m, w, h, margin) == (3840 + (3840 - 630) // 2, 18)


def test_top_center_clamps_oversized_and_tiny_work_area():
    m = mon((100, 100, 500, 400))
    assert top_center_position(m, 1000, 50) == (100, 112)
    assert top_center_position(m, 200, 290) == (200, 110)   # pushed up to stay inside
    assert top_center_position(m, 200, 1000) == (200, 100)


def _sane(m: MonitorInfo) -> None:
    left, top, right, bottom = m.rect
    assert right > left and bottom > top
    wl, wt, wr, wb = m.work_rect
    assert left <= wl < wr <= right and top <= wt < wb <= bottom
    assert 48 <= m.dpi <= 960
    assert abs(m.scale - m.dpi / 96) < 1e-9
    assert m.handle


def test_all_monitors_sane():
    mons = monitors.all_monitors()
    assert len(mons) >= 1
    for m in mons:
        _sane(m)
    assert sum(m.primary for m in mons) == 1
    primary = next(m for m in mons if m.primary)
    assert primary.rect[0] == 0 and primary.rect[1] == 0


def test_monitor_for_point_and_window():
    m = monitors.monitor_for_point(0, 0)
    _sane(m)
    assert m.primary
    far = monitors.monitor_for_point(-10**6, -10**6)  # nearest monitor
    _sane(far)
    assert monitors.monitor_for_window(0).primary
    hwnd = monitors.foreground_window()
    assert isinstance(hwnd, int)
    if hwnd:
        _sane(monitors.monitor_for_window(hwnd))
