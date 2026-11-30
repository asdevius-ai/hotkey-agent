import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QColor, QGuiApplication  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from hotkey_agent.ui.edge_frame import THICKNESS, EdgeFrame  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_windows_cover_every_screen_edge(app):
    ef = EdgeFrame(pulse=False)
    ef.show_frame()
    wins = ef.windows()
    screens = QGuiApplication.screens()
    assert len(wins) == 4 * len(screens)
    for w in wins:
        flags = w.windowFlags()
        assert flags & Qt.WindowType.WindowTransparentForInput
        assert flags & Qt.WindowType.WindowStaysOnTopHint
        assert flags & Qt.WindowType.Tool
        assert flags & Qt.WindowType.FramelessWindowHint
        assert w.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        assert w.isVisible()
    for s in screens:
        g = s.geometry()
        rects = [w.geometry() for w in wins if g.contains(w.geometry())]
        assert len(rects) == 4
        assert any(r.y() == g.y() and r.width() == g.width() and r.height() == THICKNESS for r in rects)
        assert any(r.bottom() == g.bottom() and r.width() == g.width() for r in rects)
        assert any(r.x() == g.x() and r.width() == THICKNESS for r in rects)
        assert any(r.right() == g.right() and r.width() == THICKNESS for r in rects)
    ef.hide_frame()


def test_show_hide_and_color(app):
    ef = EdgeFrame(pulse=False)
    assert not ef.visible
    ef.show_frame()
    assert ef.visible and all(w.isVisible() for w in ef.windows())
    ef.set_color(QColor(255, 0, 0))
    assert all(w._color == QColor(255, 0, 0) for w in ef.windows())
    ef.hide_frame()
    assert not ef.visible and not any(w.isVisible() for w in ef.windows())
    ef.show_frame()
    assert all(w.isVisible() for w in ef.windows())
    ef.hide_frame()


def test_pulse_respects_reduce_motion(app, monkeypatch):
    import hotkey_agent.ui.edge_frame as m
    monkeypatch.setattr(m, "_reduce_motion", lambda: True)
    ef = EdgeFrame(pulse=True)
    ef.show_frame()
    assert ef._anim is None
    ef.hide_frame()
    monkeypatch.setattr(m, "_reduce_motion", lambda: False)
    ef.show_frame()
    assert ef._anim is not None
    ef.hide_frame()
    assert ef._anim is None


def test_screen_change_resyncs(app):
    ef = EdgeFrame(pulse=False)
    ef.show_frame()
    n = len(ef.windows())
    ef._on_screens_changed()
    assert len(ef.windows()) == n
    ef.hide_frame()


def test_default_color_is_accent(app):
    from hotkey_agent.ui import theme
    ef = EdgeFrame(pulse=False)
    ef.show_frame()
    assert all(w._color == QColor(theme.ACCENT) for w in ef.windows())
    ef.hide_frame()


def test_pulse_moves_between_accent_and_soft(app, monkeypatch):
    import hotkey_agent.ui.edge_frame as m
    from hotkey_agent.ui import theme
    monkeypatch.setattr(m, "_reduce_motion", lambda: False)
    ef = EdgeFrame(pulse=True)
    ef.show_frame()
    assert ef._anim is not None
    ef._anim.setCurrentTime(theme.ANIM_PULSE_MS)  # half way: ACCENT_SOFT
    assert ef.windows()[0]._color == QColor(theme.ACCENT_SOFT)
    ef.hide_frame()
    assert ef._anim is None
