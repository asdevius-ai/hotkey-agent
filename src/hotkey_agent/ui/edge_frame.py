"""Thin colored frame around the edges of every monitor while the agent controls the PC."""

from __future__ import annotations

import logging

from PySide6.QtCore import QEasingCurve, QRect, Qt, QVariantAnimation
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QScreen
from PySide6.QtWidgets import QWidget

from hotkey_agent.ui import theme
from hotkey_agent.win32 import window_style

log = logging.getLogger(__name__)

THICKNESS = 3  # logical px
DEFAULT_COLOR = theme.qcolor(theme.ACCENT)
PULSE_COLOR = theme.qcolor(theme.ACCENT_SOFT)


class _EdgeWindow(QWidget):
    def __init__(self, color: QColor) -> None:
        super().__init__(None)
        self._color = QColor(color)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.WindowTransparentForInput
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def set_color(self, color: QColor) -> None:
        self._color = QColor(color)
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.fillRect(self.rect(), self._color)
        p.end()

    def apply_native_style(self) -> None:
        if QGuiApplication.platformName() != "windows":
            return
        try:
            hwnd = int(self.winId())
            window_style.set_noactivate(hwnd, True)
            window_style.set_click_through(hwnd, True)
            window_style.set_topmost(hwnd)
        except Exception:  # noqa: BLE001
            log.exception("edge_frame: failed to apply native window style")


def _edge_rects(g: QRect, t: int) -> list[QRect]:
    w, h = g.width(), g.height()
    return [
        QRect(g.x(), g.y(), w, t),                  # top
        QRect(g.x(), g.y() + h - t, w, t),          # bottom
        QRect(g.x(), g.y() + t, t, h - 2 * t),      # left
        QRect(g.x() + w - t, g.y() + t, t, h - 2 * t),  # right
    ]


class EdgeFrame:
    def __init__(self, thickness: int = THICKNESS, color: QColor | None = None,
                 pulse: bool = True) -> None:
        self._thickness = max(1, int(thickness))
        self._color = QColor(color) if color is not None else QColor(DEFAULT_COLOR)
        self._pulse = pulse
        self._visible = False
        self._windows: dict[QScreen, list[_EdgeWindow]] = {}
        self._anim: QVariantAnimation | None = None
        self._connected_screens: set[QScreen] = set()
        app = QGuiApplication.instance()
        if app is not None:
            app.screenAdded.connect(self._on_screens_changed)
            app.screenRemoved.connect(self._on_screens_changed)

    # ---- public API ----
    @property
    def visible(self) -> bool:
        return self._visible

    def windows(self) -> list[QWidget]:
        return [w for ws in self._windows.values() for w in ws]

    def show_frame(self) -> None:
        self._visible = True
        self._sync()
        self._start_pulse()

    def hide_frame(self) -> None:
        self._visible = False
        self._stop_pulse()
        for w in self.windows():
            w.hide()

    def set_color(self, color: QColor) -> None:
        self._color = QColor(color)
        if self._anim is not None:  # restart so the pulse interpolates from the new base colour
            self._stop_pulse()
            self._start_pulse()
            return
        for w in self.windows():
            w.set_color(self._color)

    # ---- monitors ----
    def _on_screens_changed(self, *_args) -> None:
        if self._visible:
            self._sync()
        else:
            self._drop_all()

    def _on_geometry_changed(self, *_args) -> None:
        if self._visible:
            self._sync()

    def _drop_all(self) -> None:
        for ws in self._windows.values():
            for w in ws:
                w.hide()
                w.deleteLater()
        self._windows.clear()

    def _sync(self) -> None:
        screens = list(QGuiApplication.screens())
        for screen in list(self._windows):
            if screen not in screens:
                for w in self._windows.pop(screen):
                    w.hide()
                    w.deleteLater()
        for screen in screens:
            if screen not in self._connected_screens:
                self._connected_screens.add(screen)
                screen.geometryChanged.connect(self._on_geometry_changed)
            ws = self._windows.get(screen)
            if ws is None:
                ws = [_EdgeWindow(self._color) for _ in range(4)]
                self._windows[screen] = ws
            for w, rect in zip(ws, _edge_rects(screen.geometry(), self._thickness), strict=True):
                w.setGeometry(rect)
                if not w.isVisible():
                    w.show()
                    w.apply_native_style()
                w.setGeometry(rect)
                w.raise_()

    # ---- pulse ----
    def _start_pulse(self) -> None:
        if not self._pulse or self._anim is not None or _reduce_motion():
            return
        anim = QVariantAnimation()
        anim.setStartValue(QColor(self._color))
        anim.setKeyValueAt(0.5, QColor(PULSE_COLOR))
        anim.setEndValue(QColor(self._color))
        anim.setDuration(max(2 * theme.ANIM_PULSE_MS, 1))
        anim.setEasingCurve(QEasingCurve.Type.InOutSine)
        anim.setLoopCount(-1)
        anim.valueChanged.connect(self._set_pulse_color)
        anim.start()
        self._anim = anim

    def _stop_pulse(self) -> None:
        if self._anim is not None:
            self._anim.stop()
            self._anim = None
        self._set_pulse_color(self._color)

    def _set_pulse_color(self, value) -> None:
        c = QColor(value)
        for w in self.windows():
            w.set_color(c)


def _reduce_motion() -> bool:
    try:
        return window_style.reduce_motion_enabled()
    except Exception:  # noqa: BLE001
        return False
