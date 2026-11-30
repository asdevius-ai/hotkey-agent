"""Dynamic tray icon (usage ring gauge) and the tray controller."""

from __future__ import annotations

import time

from PySide6.QtCore import QEasingCurve, QObject, QRectF, Qt, QVariantAnimation, Signal
from PySide6.QtGui import QAction, QColor, QFont, QGuiApplication, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

from hotkey_agent.i18n import t
from hotkey_agent.ui import theme
from hotkey_agent.usage_meter import UsageSnapshot, tooltip_text
from hotkey_agent.win32 import window_style

ICON_SIZES = (16, 20, 24, 32, 40, 48)
MAX_TOOLTIP_CHARS = 127  # Windows truncates NOTIFYICONDATA.szTip at 127 characters
TWEEN_MIN_FRAME_S = 0.05  # re-render the tray icon at most ~20 fps during the percent tween


def ring_color(percent: float | None) -> QColor:
    """Theme-based ring colour: accent below 60 %, warning 60-85 %, error from 85 %, muted when unknown."""
    if percent is None:
        return theme.qcolor(theme.TEXT_MUTED)
    if percent >= 85:
        return theme.qcolor(theme.ERROR)
    if percent >= 60:
        return theme.qcolor(theme.WARNING)
    return theme.qcolor(theme.ACCENT)


def render_icon(percent: float | None, size: int, paused: bool = False, busy: bool = False,
                dpr: float = 1.0) -> QPixmap:
    """Ring gauge: track + arc (starts at 12 o'clock, clockwise) proportional to ``percent``."""
    dpr = max(1.0, float(dpr))
    px = max(1, round(size * dpr))
    pm = QPixmap(px, px)
    pm.fill(Qt.GlobalColor.transparent)
    pm.setDevicePixelRatio(dpr)

    p = QPainter(pm)
    p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.TextAntialiasing)
    try:
        color = ring_color(percent)
        thick = max(2.0, size * (0.25 if size <= 16 else 0.18))
        margin = thick / 2 + 0.5
        rect = QRectF(margin, margin, size - 2 * margin, size - 2 * margin)

        # dark disc so the centre text reads on light and dark taskbars alike
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(theme.qcolor(theme.SURFACE))
        p.drawEllipse(QRectF(0.5, 0.5, size - 1.0, size - 1.0))

        pen = QPen(theme.qcolor(theme.SURFACE_BORDER), thick)
        pen.setCapStyle(Qt.PenCapStyle.FlatCap)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(rect)

        pen.setColor(color)
        p.setPen(pen)
        if percent is None:
            p.drawEllipse(rect)
        else:
            frac = min(max(float(percent), 0.0), 100.0) / 100.0
            if frac >= 0.999:
                p.drawEllipse(rect)
            elif frac > 0:
                p.drawArc(rect, 90 * 16, -round(frac * 360 * 16))

        if size >= 24:
            text = "?" if percent is None else str(round(min(max(percent, 0), 999)))
            _draw_center_text(p, text, size, thick)

        if paused:
            _draw_pause(p, size)
        if busy:
            _draw_busy(p, size)
    finally:
        p.end()
    return pm


def _draw_center_text(p: QPainter, text: str, size: int, thick: float) -> None:
    inner = size - 2 * (thick + 1.5)
    font = QFont()
    font.setBold(True)
    font.setPixelSize(max(6, round(inner * 0.8)))
    p.setFont(font)
    fm = p.fontMetrics()
    while font.pixelSize() > 6 and (fm.horizontalAdvance(text) > inner or fm.height() > inner * 1.15):
        font.setPixelSize(font.pixelSize() - 1)
        p.setFont(font)
        fm = p.fontMetrics()
    p.setPen(theme.qcolor(theme.TEXT))
    p.drawText(QRectF(0, 0, size, size), Qt.AlignmentFlag.AlignCenter, text)


def _draw_pause(p: QPainter, size: int) -> None:
    s = size * 0.46
    x0 = y0 = size - s
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(theme.qcolor(theme.SURFACE, 235))
    p.drawEllipse(QRectF(x0, y0, s, s))
    p.setBrush(theme.qcolor(theme.TEXT))
    bw = max(1.0, s * 0.16)
    bh = s * 0.5
    cx = x0 + s / 2
    cy = y0 + s / 2
    gap = bw * 0.7
    p.drawRect(QRectF(cx - gap / 2 - bw, cy - bh / 2, bw, bh))
    p.drawRect(QRectF(cx + gap / 2, cy - bh / 2, bw, bh))


def _draw_busy(p: QPainter, size: int) -> None:
    d = max(3.0, size * 0.3)
    p.setPen(QPen(theme.qcolor(theme.SURFACE), max(1.0, size / 24)))
    p.setBrush(theme.qcolor(theme.ACCENT))
    p.drawEllipse(QRectF(size - d, 0, d, d))


def _screen_dpr() -> float:
    screen = QGuiApplication.primaryScreen()
    return float(screen.devicePixelRatio()) if screen else 1.0


def build_qicon(percent: float | None, paused: bool = False, busy: bool = False) -> QIcon:
    icon = QIcon()
    dpr = _screen_dpr()
    for size in ICON_SIZES:
        icon.addPixmap(render_icon(percent, size, paused, busy, dpr))
    return icon


def fit_tooltip(text: str, limit: int = MAX_TOOLTIP_CHARS) -> str:
    """Keep whole leading lines while they fit; hard-truncate with an ellipsis if line 1 alone is too long."""
    if len(text) <= limit:
        return text
    kept: list[str] = []
    total = 0
    for line in text.split("\n"):
        add = len(line) + (1 if kept else 0)
        if total + add > limit:
            break
        kept.append(line)
        total += add
    if kept:
        return "\n".join(kept)
    return text[: limit - 1] + "…"


class TrayController(QObject):
    settings_requested = Signal()
    history_requested = Signal()
    pause_toggled = Signal(bool)
    logs_requested = Signal()
    quit_requested = Signal()
    show_input_requested = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._percent: float | None = None
        self._snapshot: UsageSnapshot | None = None
        self._paused = False
        self._busy = False
        self._shown: float | None = None  # percent currently drawn (tweens towards self._percent)
        self._tween_ms = theme.ANIM_TRAY_MS
        self._tween: QVariantAnimation | None = None
        self._last_frame = 0.0

        self.tray = QSystemTrayIcon(self)
        self.menu = QMenu()
        self.act_settings = self.menu.addAction(t("tray.menu.settings"))
        self.act_history = self.menu.addAction(t("tray.menu.history"))
        self.act_pause = QAction(t("tray.menu.pause"), self.menu)
        self.act_pause.setCheckable(True)
        self.menu.addAction(self.act_pause)
        self.act_logs = self.menu.addAction(t("tray.menu.logs"))
        self.menu.addSeparator()
        self.act_quit = self.menu.addAction(t("tray.menu.quit"))

        self.act_settings.triggered.connect(self.settings_requested)
        self.act_history.triggered.connect(self.history_requested)
        self.act_logs.triggered.connect(self.logs_requested)
        self.act_quit.triggered.connect(self.quit_requested)
        self.act_pause.toggled.connect(self._on_pause_toggled)

        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self._on_activated)
        self._refresh()

    # ---- public API ----
    def show(self) -> None:
        self.tray.show()

    def hide(self) -> None:
        self.tray.hide()

    def update_usage(self, snapshot: UsageSnapshot) -> None:
        self._snapshot = snapshot
        self._percent = snapshot.percent
        self._start_tween(self._percent)
        self._refresh()

    def set_paused(self, paused: bool) -> None:
        """Reflect the pause state (does not emit pause_toggled)."""
        self._paused = bool(paused)
        was = self.act_pause.blockSignals(True)
        self.act_pause.setChecked(self._paused)
        self.act_pause.blockSignals(was)
        self._refresh()

    def set_busy(self, busy: bool) -> None:
        self._busy = bool(busy)
        self._refresh()

    def show_message(self, title: str, text: str) -> None:
        self.tray.showMessage(title, text, QSystemTrayIcon.MessageIcon.Warning, 6000)

    def tooltip(self) -> str:
        return self.tray.toolTip()

    def displayed_percent(self) -> float | None:
        return self._shown

    # ---- internals ----
    def _start_tween(self, target: float | None) -> None:
        if self._tween is not None:
            self._tween.stop()
            self._tween = None
        start = self._shown
        if start is None or target is None or start == target or self._tween_ms <= 0 or _reduce_motion():
            self._shown = target
            return
        anim = QVariantAnimation(self)
        anim.setStartValue(float(start))
        anim.setEndValue(float(target))
        anim.setDuration(self._tween_ms)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.valueChanged.connect(self._on_tween_value)
        anim.finished.connect(self._on_tween_finished)
        self._tween = anim
        self._last_frame = 0.0
        anim.start()

    def _on_tween_value(self, value) -> None:
        self._shown = float(value)
        now = time.monotonic()
        if now - self._last_frame >= TWEEN_MIN_FRAME_S:
            self._last_frame = now
            self._refresh()

    def _on_tween_finished(self) -> None:
        self._shown = self._percent
        self._tween = None
        self._refresh()

    def _on_pause_toggled(self, checked: bool) -> None:
        self._paused = bool(checked)
        self._refresh()
        self.pause_toggled.emit(self._paused)

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.show_input_requested.emit()

    def _refresh(self) -> None:
        self.act_pause.setText(t("tray.menu.resume") if self._paused else t("tray.menu.pause"))
        self.tray.setIcon(build_qicon(self._shown, self._paused, self._busy))
        text = tooltip_text(self._snapshot) if self._snapshot is not None else t("tray.tooltip.title")
        if self._paused:
            lines = text.split("\n")
            lines.insert(1, t("tray.tooltip.paused"))
            text = "\n".join(lines)
        self.tray.setToolTip(fit_tooltip(text))


def _reduce_motion() -> bool:
    try:
        return window_style.reduce_motion_enabled()
    except Exception:  # noqa: BLE001
        return False
