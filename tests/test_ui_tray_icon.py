import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import math  # noqa: E402

import pytest  # noqa: E402
from PySide6.QtCore import QAbstractAnimation, QObject  # noqa: E402
from PySide6.QtWidgets import QApplication, QSystemTrayIcon  # noqa: E402

from hotkey_agent.i18n import t  # noqa: E402
from hotkey_agent.ui import theme  # noqa: E402
from hotkey_agent.ui.tray_icon import (  # noqa: E402
    TrayController,
    build_qicon,
    fit_tooltip,
    render_icon,
    ring_color,
)
from hotkey_agent.usage_meter import UsageSnapshot  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _ring_pixel(img, size, deg_from_top):
    """Pixel on the ring centre line at an angle clockwise from 12 o'clock."""
    thick = max(2.0, size * (0.25 if size <= 16 else 0.18))
    radius = size / 2 - thick / 2 - 0.5
    a = math.radians(deg_from_top)
    x = size / 2 + radius * math.sin(a)
    y = size / 2 - radius * math.cos(a)
    return img.pixelColor(int(x), int(y))


def _rgb(c):
    return (c.red(), c.green(), c.blue())


def _snap(percent, source="subscription", detail=""):
    return UsageSnapshot(percent=percent, used_text="42%", period="5h", source=source,
                         updated_at=None, detail=detail)


@pytest.mark.parametrize("size", [16, 24, 32])
def test_render_sizes(app, size):
    pm = render_icon(40, size)
    assert not pm.isNull() and pm.width() == size and pm.height() == size
    assert pm.toImage().hasAlphaChannel()


def test_dpr(app):
    pm = render_icon(40, 16, dpr=2.0)
    assert pm.width() == 32 and pm.devicePixelRatio() == 2.0


def _hex(h):
    c = theme.qcolor(h)
    return (c.red(), c.green(), c.blue())


@pytest.mark.parametrize(("percent", "expected"), [
    (10, theme.ACCENT), (59, theme.ACCENT), (60, theme.WARNING), (75, theme.WARNING),
    (84, theme.WARNING), (85, theme.ERROR), (95, theme.ERROR), (None, theme.TEXT_MUTED),
])
def test_ring_color_buckets(percent, expected):
    assert _rgb(ring_color(percent)) == _hex(expected)


@pytest.mark.parametrize("percent", [10, 50, 75, 95])
@pytest.mark.parametrize("size", [16, 24, 32])
def test_arc_color_matches_bucket(app, percent, size):
    c = _ring_pixel(render_icon(percent, size).toImage(), size, 10)
    assert _rgb(c) == _rgb(ring_color(percent))
    assert c.alpha() == 255


def test_arc_proportional(app):
    img = render_icon(25, 32).toImage()
    assert _rgb(_ring_pixel(img, 32, 45)) == _rgb(ring_color(25))
    assert _rgb(_ring_pixel(img, 32, 200)) != _rgb(ring_color(25))


def test_none_is_muted(app):
    c = _ring_pixel(render_icon(None, 32).toImage(), 32, 100)
    assert _rgb(c) == _hex(theme.TEXT_MUTED)


def test_transparent_corner(app):
    assert render_icon(50, 32).toImage().pixelColor(0, 0).alpha() == 0


def test_paused_and_busy_change_pixels(app):
    base = render_icon(50, 32).toImage()
    assert render_icon(50, 32, paused=True).toImage() != base
    assert render_icon(50, 32, busy=True).toImage() != base
    assert render_icon(50, 16, paused=True).toImage() != render_icon(50, 16).toImage()


def test_centre_disc_and_text_from_24(app):
    c16 = render_icon(50, 16).toImage().pixelColor(8, 8)
    assert _rgb(c16) == _hex(theme.SURFACE) and c16.alpha() == 255  # disc only, no text at 16 px
    img = render_icon(50, 32).toImage()
    assert any(img.pixelColor(x, y).alpha() > 0 for x in range(10, 22) for y in range(10, 22))


def test_build_qicon(app):
    sizes = {s.width() for s in build_qicon(30).availableSizes()}
    assert {16, 20, 24, 32, 40, 48} <= sizes


def test_fit_tooltip():
    assert fit_tooltip("a\nb") == "a\nb"
    out = fit_tooltip("title\n" + "x" * 60 + "\n" + "y" * 60 + "\nlast")
    assert len(out) <= 127 and out.startswith("title\n")
    assert len(fit_tooltip("z" * 500)) <= 127


def test_tooltip_contains_source(app):
    tray = TrayController()
    tray.update_usage(_snap(42))
    tip = tray.tooltip()
    assert len(tip) <= 127
    assert t("tray.tooltip.source_subscription") in tip
    tray.update_usage(_snap(42, source="own", detail="d" * 200))
    assert len(tray.tooltip()) <= 127


def test_menu_order_and_signals(app):
    tray = TrayController()
    acts = tray.menu.actions()
    texts = [a.text() for a in acts if not a.isSeparator()]
    assert texts == [t("tray.menu.settings"), t("tray.menu.history"), t("tray.menu.pause"),
                     t("tray.menu.logs"), t("tray.menu.quit")]
    assert acts[4].isSeparator()
    got = []
    tray.settings_requested.connect(lambda: got.append("settings"))
    tray.history_requested.connect(lambda: got.append("history"))
    tray.logs_requested.connect(lambda: got.append("logs"))
    tray.quit_requested.connect(lambda: got.append("quit"))
    tray.show_input_requested.connect(lambda: got.append("input"))
    for a in (acts[0], acts[1], acts[3], acts[5]):
        a.trigger()
    tray._on_activated(QSystemTrayIcon.ActivationReason.Trigger)
    tray._on_activated(QSystemTrayIcon.ActivationReason.Context)
    assert got == ["settings", "history", "logs", "quit", "input"]


def test_pause_toggle(app):
    tray = TrayController()
    vals = []
    tray.pause_toggled.connect(vals.append)
    assert tray.act_pause.isCheckable()
    tray.act_pause.trigger()
    assert vals == [True] and tray.act_pause.text() == t("tray.menu.resume")
    assert t("tray.tooltip.paused") in tray.tooltip()
    tray.act_pause.trigger()
    assert vals == [True, False] and tray.act_pause.text() == t("tray.menu.pause")
    tray.set_paused(True)  # external state: no signal
    assert vals == [True, False] and tray.act_pause.isChecked()
    tray.set_busy(True)


def test_tray_tween_reaches_final_value(app, monkeypatch):
    from PySide6.QtCore import QEventLoop, QTimer

    import hotkey_agent.ui.tray_icon as m
    monkeypatch.setattr(m, "_reduce_motion", lambda: False)
    tray = TrayController()
    tray._tween_ms = 60
    tray.update_usage(_snap(10))
    assert tray.displayed_percent() == 10  # first value is shown immediately
    tray.update_usage(_snap(90))
    assert tray._tween.state() == QAbstractAnimation.State.Running
    loop = QEventLoop()
    QTimer.singleShot(400, loop.quit)
    loop.exec()
    assert tray.displayed_percent() == 90 and tray._tween.state() != QAbstractAnimation.State.Running


def test_tray_no_tween_with_reduce_motion(app, monkeypatch):
    import hotkey_agent.ui.tray_icon as m
    monkeypatch.setattr(m, "_reduce_motion", lambda: True)
    tray = TrayController()
    tray.update_usage(_snap(10))
    tray.update_usage(_snap(90))
    assert tray._tween.state() != QAbstractAnimation.State.Running and tray.displayed_percent() == 90


@pytest.mark.parametrize("size", [16, 24, 32])
def test_track_is_light_on_dark_taskbar(app, size):
    img = render_icon(5, size).toImage()
    c = _ring_pixel(img, size, 200)          # far from the 5 % arc: track only
    assert min(c.red(), c.green(), c.blue()) > 0x20 + 40
    assert c.alpha() == 255


def test_update_usage_reuses_one_animation(app, monkeypatch):
    import hotkey_agent.ui.tray_icon as m
    monkeypatch.setattr(m, "_reduce_motion", lambda: False)
    tray = TrayController()
    tray.update_usage(_snap(10))
    n = len(tray.findChildren(QObject))
    for pct in (20, 30, 40, 50, 60):
        tray.update_usage(_snap(pct))
    assert len(tray.findChildren(QObject)) == n
