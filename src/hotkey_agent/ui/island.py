"""Input box + "Dynamic Island" window (ARCHITECTURE.md §14).

One frameless, translucent, always-on-top top-level window that is exactly the size of the painted
shape: the input field (phase INPUT) morphs into the island (RUNNING / QUESTION / CONFIRM / PAUSED /
DONE / ERROR) by animating geometry, corner radius and a two-phase content cross-fade.

Design decisions (verified facts in brackets):

* Positioning: the anchor (top center of the work area of the monitor of the active window) is computed
  in PHYSICAL px with ``win32.monitors`` and converted to Qt LOGICAL coordinates with Qt 6's mapping
  ``logical = origin + (physical - origin) / dpr`` (``origin`` = the screen's top-left, which Qt keeps in
  native px). All geometry animation then happens in logical coordinates with ``setGeometry`` (no
  ``SetWindowPos`` fighting with Qt). ``interactive_rects()`` maps back to physical px the same way.
* Click-through outside the rounded shape: the window has no transparent margins. Qt makes a frameless
  window with an alpha channel a per-pixel-alpha layered window (qwindowsbackingstore.cpp: ``isLayered()
  && hasAlpha && hasNoNativeFrame`` -> ``UpdateLayeredWindowIndirect``) and Windows lets mouse messages
  through pixels whose alpha is 0 (MS docs "Layered Windows"), so the transparent corners pass clicks
  to the window below. WM_NCHITTEST/HTTRANSPARENT is NOT used: it only forwards to windows of the same
  thread. Consequence: no outer drop shadow (shadow pixels would catch clicks); depth comes from a
  subtle edge stroke instead.
* Focus: WS_EX_NOACTIVATE (``window_style.set_noactivate``) is applied when the native window is created
  and stays on, so clicks on the island never steal focus. Phases that need the keyboard (the input
  box; the answer field after the user clicks it) activate the window programmatically with
  ``window_style.force_foreground`` + ``activateWindow`` (MS docs: a WS_EX_NOACTIVATE window is
  activated with SetForegroundWindow / SetActiveWindow). The style is never removed because
  ``set_noactivate(hwnd, False)`` also strips WS_EX_TOOLWINDOW, which would give the box a taskbar /
  Alt+Tab entry. ``Qt.WindowDoesNotAcceptFocus`` is not used on the top-level: Qt maps it to the same
  style at creation but refuses ``requestActivate`` for such windows, which the input phase needs.
  When the keyboard phase ends, the previously active window gets the foreground back.
* Win32 calls are made only on the real "windows" Qt platform (skipped under ``offscreen`` in tests).
"""

from __future__ import annotations

import enum
import logging
import math
import sys
import threading
import time
from dataclasses import dataclass, field

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QEnterEvent,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPalette,
    QPen,
    QTextLayout,
    QTextOption,
)
from PySide6.QtWidgets import QAbstractButton, QGraphicsOpacityEffect, QLineEdit, QWidget

from hotkey_agent.config import IslandCfg
from hotkey_agent.i18n import t
from hotkey_agent.ui import anim

log = logging.getLogger(__name__)

Rect = tuple[int, int, int, int]   # (left, top, right, bottom), physical px, right/bottom exclusive

# ---- geometry (logical px) ----
PAD_X = 14
PAD_Y = 10
ICON = 20
GAP = 10
BTN_H = 28
BTN_GAP = 6
ROW_GAP = 8
TOP_MARGIN = 12
INPUT_H = 48
INPUT_RADIUS = 14.0
RUNNING_W = 340
COMPACT_H = 52
PAUSED_H = 56
EXPANDED_RADIUS = 18.0
MIN_W = 160
MIN_H = 40
LEAVE_GRACE_S = 1.5
QUESTION_MAX_LINES = 3
CONFIRM_COLLAPSED_LINES = 2
DONE_MAX_LINES = 2

# ---- colors (contrast on BG: TEXT ~18:1, TEXT_DIM ~9:1, ACCENT ~10:1) ----
BG = QColor(16, 16, 18, 238)
EDGE = QColor(255, 255, 255, 30)
TEXT = QColor(255, 255, 255)
TEXT_DIM = QColor(255, 255, 255, 178)
TRACK = QColor(255, 255, 255, 46)
ACCENT = QColor(0x4C, 0xC2, 0xFF)
ON_ACCENT = QColor(0x0B, 0x0B, 0x0C)
OK_COLOR = QColor(0x6C, 0xCB, 0x5F)
WARN_COLOR = QColor(0xFC, 0xE1, 0x00)
ERROR_COLOR = QColor(0xFF, 0x99, 0xA4)
BTN_BG = QColor(255, 255, 255, 30)
BTN_BG_HOVER = QColor(255, 255, 255, 52)
ACCENT_HOVER = QColor(0x7A, 0xD3, 0xFF)

FONT_FAMILIES = ["Segoe UI Variable Text", "Segoe UI"]

_ELLIPSIS = "…"


class IslandState(enum.Enum):
    HIDDEN = "hidden"
    INPUT = "input"
    RUNNING = "running"
    QUESTION = "question"
    CONFIRM = "confirm"
    PAUSED = "paused"
    DONE = "done"
    ERROR = "error"


# ---------------------------------------------------------------------------------------------- helpers

def _font(px: int, weight: QFont.Weight = QFont.Weight.Normal) -> QFont:
    f = QFont()
    f.setFamilies(FONT_FAMILIES)
    f.setPixelSize(px)
    f.setWeight(weight)
    return f


def wrap_lines(text: str, font: QFont, width: int) -> list[str]:
    """Word-wrap ``text`` (breaking inside long words when needed) into lines no wider than ``width``."""
    if width <= 0:
        return []
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
    out: list[str] = []
    for para in text.split("\n"):
        if not para.strip():
            continue
        layout = QTextLayout(para, font)
        opt = QTextOption()
        opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        layout.setTextOption(opt)
        u16 = para.encode("utf-16-le")   # QTextLayout offsets are UTF-16 code units
        layout.beginLayout()
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(width)
            start, length = line.textStart(), line.textLength()
            seg = u16[2 * start:2 * (start + length)].decode("utf-16-le", "ignore").strip()
            if seg:
                out.append(seg)
        layout.endLayout()
    return out


def wrap_elide(text: str, font: QFont, width: int, max_lines: int) -> list[str]:
    """At most ``max_lines`` lines, each no wider than ``width``; the last one ends with "…" if cut."""
    if max_lines <= 0 or width <= 0:
        return []
    fm = QFontMetrics(font)
    lines = wrap_lines(text, font, width)
    if len(lines) <= max_lines:
        return [fm.elidedText(s, Qt.TextElideMode.ElideRight, width) for s in lines]
    head = [fm.elidedText(s, Qt.TextElideMode.ElideRight, width) for s in lines[:max_lines - 1]]
    rest = " ".join(lines[max_lines - 1:])
    last = fm.elidedText(rest, Qt.TextElideMode.ElideRight, width)
    if not last.endswith(_ELLIPSIS):
        last = fm.elidedText(rest + _ELLIPSIS, Qt.TextElideMode.ElideRight, width)
    return [*head, last]


def format_elapsed(seconds: float) -> str:
    """mm:ss (minutes keep counting past 59)."""
    s = max(0, int(seconds))
    m, s = divmod(s, 60)
    return f"{m:02d}:{s:02d}"


def countdown_seconds(seconds_left: float) -> int:
    return max(0, math.ceil(seconds_left - 1e-6))


def phys_to_logical(x: float, y: float, origin: tuple[int, int], scale: float) -> tuple[float, float]:
    """Qt 6 high-DPI mapping of a physical point on a screen whose native top-left is ``origin``."""
    ox, oy = origin
    return ox + (x - ox) / scale, oy + (y - oy) / scale


def logical_to_phys(x: float, y: float, origin: tuple[int, int], scale: float) -> tuple[int, int]:
    ox, oy = origin
    return ox + round((x - ox) * scale), oy + round((y - oy) * scale)


class HistoryBrowser:
    """Up/Down over previous commands (newest last). The typed draft is restored after the newest."""

    def __init__(self, entries: list[str] | None = None) -> None:
        self._entries = [e for e in (entries or []) if e and e.strip()]
        self._index = len(self._entries)
        self._draft = ""

    @property
    def index(self) -> int:
        return self._index

    def up(self, current: str) -> str | None:
        if self._index == 0:
            return None
        if self._index == len(self._entries):
            self._draft = current
        self._index -= 1
        return self._entries[self._index]

    def down(self, current: str) -> str | None:  # edits of recalled entries are not kept
        if self._index >= len(self._entries):
            return None
        self._index += 1
        if self._index == len(self._entries):
            return self._draft
        return self._entries[self._index]


# ------------------------------------------------------------------------------------------ layout data

@dataclass
class _Text:
    rect: QRect
    text: str
    font: QFont
    color: QColor
    align: Qt.AlignmentFlag = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
    key: str = ""          # "timer" / "countdown": text is computed at paint time


@dataclass
class _View:
    kind: IslandState
    icon: str = ""
    icon_rect: QRect = field(default_factory=QRect)
    texts: list[_Text] = field(default_factory=list)


@dataclass
class _Layout:
    size: QSize
    radius: float
    view: _View
    controls: list[tuple[QWidget, QRect]] = field(default_factory=list)


# --------------------------------------------------------------------------------------------- widgets

class PillButton(QAbstractButton):
    """Small painted button (no focus: clicking it never moves the keyboard focus)."""

    def __init__(self, text: str, font: QFont, parent: QWidget | None = None,
                 primary: bool = False, link: bool = False) -> None:
        super().__init__(parent)
        self.setText(text)
        self.setFont(font)
        self._primary = primary
        self._link = link
        self._fm = QFontMetrics(font)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.setAccessibleName(text)

    def sizeHint(self) -> QSize:
        return QSize(self._fm.horizontalAdvance(self.text()) + (12 if self._link else 24), BTN_H)

    def paintEvent(self, event: QPaintEvent) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        hover = self.underMouse() and self.isEnabled()
        if not self.isEnabled():
            p.setOpacity(0.5)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        if self._link:
            color = TEXT if hover else ACCENT
        else:
            bg = (ACCENT_HOVER if hover else ACCENT) if self._primary else (BTN_BG_HOVER if hover else BTN_BG)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(bg)
            rad = r.height() / 2
            p.drawRoundedRect(r, rad, rad)
            color = ON_ACCENT if self._primary else TEXT
        p.setPen(color)
        p.setFont(self.font())
        pad = 6 if self._link else 10
        text = self._fm.elidedText(self.text(), Qt.TextElideMode.ElideRight, max(0, self.width() - 2 * pad))
        p.drawText(self.rect().adjusted(pad, 0, -pad, 0), Qt.AlignmentFlag.AlignCenter, text)
        p.end()


_EDIT_QSS = ("QLineEdit { background: transparent; border: none; color: #ffffff; padding: 0px;"
             " selection-background-color: #4cc2ff; selection-color: #0b0b0c; }")
_ANSWER_QSS = ("QLineEdit { background: rgba(255,255,255,20); border: 1px solid rgba(255,255,255,46);"
               " border-radius: 8px; color: #ffffff; padding: 0px 8px;"
               " selection-background-color: #4cc2ff; selection-color: #0b0b0c; }")


def _style_edit(edit: QLineEdit, qss: str) -> None:
    edit.setFrame(False)
    edit.setStyleSheet(qss)
    pal = edit.palette()
    pal.setColor(QPalette.ColorRole.PlaceholderText, QColor(255, 255, 255, 120))
    edit.setPalette(pal)


# ---------------------------------------------------------------------------------------------- island

class Island(QWidget):
    """The input box and the Dynamic Island. All methods must be called on the GUI thread, except
    ``interactive_rects_snapshot()`` and ``has_focus()`` which are safe from any thread."""

    submitted = Signal(str)
    dismissed = Signal()
    answered = Signal(str)
    confirm_answered = Signal(bool)
    resume_clicked = Signal()
    cancel_clicked = Signal()
    open_history = Signal(int)
    save_macro = Signal()

    def __init__(self, cfg: IslandCfg | None = None, parent: QWidget | None = None) -> None:
        flags = (Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool
                 | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.NoDropShadowWindowHint)
        super().__init__(parent, flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setWindowTitle(t("common.app_name"))
        self.setMinimumSize(1, 1)
        self._cfg = cfg or IslandCfg()
        self._native = sys.platform == "win32" and QGuiApplication.platformName() == "windows"

        # fonts / pens (created once)
        self._f_main = _font(14)
        self._f_title = _font(14, QFont.Weight.DemiBold)
        self._f_small = _font(12)
        self._f_btn = _font(13, QFont.Weight.DemiBold)
        self._f_input = _font(15)
        self._fm_main = QFontMetrics(self._f_main)
        self._fm_small = QFontMetrics(self._f_small)
        self._lh = self._fm_main.lineSpacing()
        self._edge_pen = QPen(EDGE, 1.0)
        self._track_pen = QPen(TRACK, 2.4)
        self._accent_pen = QPen(ACCENT, 2.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        self._bg_brush = QBrush(BG)

        # state
        self._state = IslandState.HIDDEN
        self._step = ""
        self._model = ""
        self._started: float | None = None
        self._question = ""
        self._options: list[str] = []
        self._allow_text = False
        self._summary = ""
        self._expanded = False
        self._pause_deadline = 0.0
        self._pause_title: str | None = None   # None: t("island.user_interrupted")
        self._pause_countdown = True
        self._done_text = ""
        self._record_id: int | None = None
        self._offer_macro = False
        self._error_text = ""
        self._stopped = False
        self._history = HistoryBrowser()
        self._anchor: QPoint | None = None
        self._prev_fg = 0
        self._hovered = False
        self._focus = False
        self._was_active_in_input = False
        self._fading_from: IslandState | None = None
        self._auto_fade = False          # the running fade-out was started by the done/error timer
        self._auto_deadline: float | None = None
        self._effect: QGraphicsOpacityEffect | None = None
        self._spin_static = False

        # paint state
        self._layout: _Layout | None = None
        self._shown_view = _View(IslandState.HIDDEN)
        self._radius = INPUT_RADIUS
        self._content_opacity = 1.0
        self._visible_controls: list[QWidget] = []

        # thread-safe snapshot for the input hook thread
        self._rects_lock = threading.Lock()
        self._rects_cache: tuple[Rect, ...] = ()

        # children
        self._body = QWidget(self)
        self._body.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._edit = QLineEdit(self._body)
        self._edit.setFont(self._f_input)
        self._edit.setPlaceholderText(t("island.placeholder"))
        _style_edit(self._edit, _EDIT_QSS)
        self._edit.installEventFilter(self)
        self._answer = QLineEdit(self._body)
        self._answer.setFont(self._f_main)
        self._answer.setPlaceholderText(t("island.answer_placeholder"))
        _style_edit(self._answer, _ANSWER_QSS)
        self._answer.installEventFilter(self)
        self._btn_send = PillButton(t("island.button.send"), self._f_btn, self._body, primary=True)
        self._btn_yes = PillButton(t("island.button.yes"), self._f_btn, self._body, primary=True)
        self._btn_no = PillButton(t("island.button.no"), self._f_btn, self._body)
        self._btn_toggle = PillButton(t("island.show_full"), self._f_btn, self._body, link=True)
        self._btn_resume = PillButton(t("island.button.continue"), self._f_btn, self._body, primary=True)
        self._btn_cancel = PillButton(t("island.button.cancel"), self._f_btn, self._body)
        self._btn_macro = PillButton(t("island.button.save_macro"), self._f_btn, self._body)
        self._option_btns: list[PillButton] = []
        self._btn_send.clicked.connect(self._on_send)
        self._btn_yes.clicked.connect(lambda: self._on_confirm(True))
        self._btn_no.clicked.connect(lambda: self._on_confirm(False))
        self._btn_toggle.clicked.connect(self._on_toggle)
        self._btn_resume.clicked.connect(self._on_resume)
        self._btn_cancel.clicked.connect(self._on_cancel)
        self._btn_macro.clicked.connect(self._on_macro)
        self._all_controls: list[QWidget] = [self._edit, self._answer, self._btn_send, self._btn_yes,
                                             self._btn_no, self._btn_toggle, self._btn_resume,
                                             self._btn_cancel, self._btn_macro]
        for w in self._all_controls:
            w.hide()

        # animation / timers (idle when nothing moves)
        self._tween = anim.Tween(self, self._on_tween_step, self._on_tween_done)
        self._tw: dict = {}
        self._spinner = anim.Spinner(self, self._on_spin_frame)
        self._tick = QTimer(self)
        self._tick.setSingleShot(True)
        self._tick.timeout.connect(self._on_tick)
        self._auto = QTimer(self)
        self._auto.setSingleShot(True)
        self._auto.timeout.connect(self._on_auto_hide)

        if self._native:
            self._apply_native_style()

    # ================================================================================ public API (§14)

    @property
    def state(self) -> IslandState:
        return self._state

    def set_config(self, cfg: IslandCfg) -> None:
        self._cfg = cfg
        if self._state is not IslandState.HIDDEN:
            self._go(self._state)

    def show_input(self, history: list[str], hwnd: int | None = None) -> None:
        """Show the command box on the monitor of ``hwnd`` (the window active before the hotkey)."""
        prev = int(hwnd) if hwnd else (self._win32_foreground() if self._native else 0)
        if prev and self._native and self._is_own_window(prev):
            prev = self._prev_fg
        self._prev_fg = prev
        keep_text = self._state is IslandState.INPUT
        self._history = HistoryBrowser(history)
        if not keep_text:
            self._edit.clear()
        if not self.isVisible() or self._fading_from is not None or self._anchor is None:
            self._anchor = self._compute_anchor(prev)
        self._was_active_in_input = False
        self._go(IslandState.INPUT)
        self._activate_for_typing(self._edit, capture_prev=False)

    def set_running(self, step: str, model: str, started_monotonic: float) -> None:
        self._step = step
        self._model = model
        self._started = started_monotonic
        self._go(IslandState.RUNNING)

    def set_step(self, step: str) -> None:
        """Update the step text. Never leaves QUESTION / CONFIRM / PAUSED (use set_running for that)."""
        self._step = step
        if self._state is IslandState.RUNNING:
            self._go(IslandState.RUNNING)

    def set_question(self, text: str, options: list[str], allow_text: bool) -> None:
        self._question = text
        self._options = [o for o in options if o and o.strip()]
        self._allow_text = bool(allow_text) or not self._options
        self._answer.clear()
        self._go(IslandState.QUESTION)

    def set_confirm(self, summary: str) -> None:
        self._summary = summary
        self._expanded = False
        self._go(IslandState.CONFIRM)

    def set_paused(self, seconds_left: float, title: str | None = None, countdown: bool = True) -> None:
        """Pause view. ``title`` replaces "Ви втрутилися — пауза"; ``countdown=False`` hides the
        "Продовжу через N с" line (a tray pause does not auto-resume)."""
        self._pause_deadline = time.monotonic() + max(0.0, float(seconds_left))
        self._pause_title = title
        self._pause_countdown = bool(countdown)
        self._go(IslandState.PAUSED)

    def set_done(self, short: str, record_id: int | None, offer_macro: bool) -> None:
        self._done_text = short
        self._record_id = record_id
        self._offer_macro = bool(offer_macro)
        self._go(IslandState.DONE)
        self._arm_auto_hide(self._cfg.answer_seconds)

    def set_error(self, text: str, stopped: bool = False) -> None:
        self._error_text = text
        self._stopped = bool(stopped)
        self._go(IslandState.ERROR)
        self._arm_auto_hide(self._cfg.answer_seconds)

    def hide_animated(self) -> None:
        if self._state is IslandState.HIDDEN and (self._fading_from is not None or not self.isVisible()):
            return
        had_focus = self._focus
        self._fading_from = self._state
        self._state = IslandState.HIDDEN
        self._auto.stop()
        self._auto_deadline = None
        self._tick.stop()
        self._spinner.stop()
        if had_focus:
            self._restore_foreground()
        if not self.isVisible():
            self._finish_hide()
            return
        self._start_tween(rect_to=self.geometry(), opacity_to=0.0, crossfade=False,
                          ms=anim.duration(anim.FADE_OUT_MS), hide_at_end=True)

    def interactive_rects(self) -> list[QRect]:
        """Island rect in GLOBAL PHYSICAL px (empty when hidden). GUI thread only."""
        r = self._physical_rect()
        return [QRect(r[0], r[1], r[2] - r[0], r[3] - r[1])] if r else []

    def interactive_rects_snapshot(self) -> list[Rect]:
        """Thread-safe copy of ``interactive_rects()`` as ``(left, top, right, bottom)`` tuples (physical
        px, right/bottom exclusive), refreshed on every geometry / visibility / state change."""
        with self._rects_lock:
            return list(self._rects_cache)

    def has_focus(self) -> bool:
        """True while the island window is the active window (input phase, typing an answer).
        Thread-safe (plain bool updated on the GUI thread)."""
        return self._focus

    # ========================================================================================= layout

    def _max_w(self) -> int:
        return max(MIN_W, int(self._cfg.max_width))

    def _max_h(self) -> int:
        return max(MIN_H, int(self._cfg.max_height))

    def _build(self, state: IslandState) -> _Layout:
        builder = {
            IslandState.INPUT: self._build_input,
            IslandState.RUNNING: self._build_running,
            IslandState.QUESTION: self._build_question,
            IslandState.CONFIRM: self._build_confirm,
            IslandState.PAUSED: self._build_paused,
            IslandState.DONE: self._build_done,
            IslandState.ERROR: self._build_done,
        }[state]
        lay = builder(state)
        lay.size = QSize(min(lay.size.width(), self._max_w()), min(lay.size.height(), self._max_h()))
        lay.radius = min(lay.radius, lay.size.height() / 2)
        return lay

    def _icon_rect(self, h: int, top: int | None = None) -> QRect:
        y = (h - ICON) // 2 if top is None else top
        return QRect(PAD_X, y, ICON, ICON)

    def _build_input(self, state: IslandState) -> _Layout:
        w, h = self._max_w(), min(INPUT_H, self._max_h())
        x0 = PAD_X + ICON + GAP - 4
        view = _View(state, "input", self._icon_rect(h))
        edit_rect = QRect(x0, (h - 30) // 2, w - x0 - PAD_X, 30)
        return _Layout(QSize(w, h), INPUT_RADIUS, view, [(self._edit, edit_rect)])

    def _build_running(self, state: IslandState) -> _Layout:
        w, h = min(RUNNING_W, self._max_w()), min(COMPACT_H, self._max_h())
        x0 = PAD_X + ICON + GAP
        timer_w = self._fm_small.horizontalAdvance("00:00") + 4
        text_w = w - x0 - GAP - timer_w - PAD_X
        self._spin_static = anim.reduce_motion()
        view = _View(state, "dot" if self._spin_static else "spinner", self._icon_rect(h))
        step = self._fm_main.elidedText(self._step or t("island.state.running"),
                                        Qt.TextElideMode.ElideRight, max(0, text_w))
        if self._model:
            small_h = self._fm_small.lineSpacing()
            top = (h - self._lh - small_h) // 2
            view.texts.append(_Text(QRect(x0, top, text_w, self._lh), step, self._f_main, TEXT))
            model = self._fm_small.elidedText(t("island.model_label", model=self._model),
                                              Qt.TextElideMode.ElideRight, max(0, text_w))
            view.texts.append(_Text(QRect(x0, top + self._lh, text_w, small_h), model, self._f_small,
                                    TEXT_DIM))
        else:
            view.texts.append(_Text(QRect(x0, 0, text_w, h), step, self._f_main, TEXT))
        view.texts.append(_Text(QRect(w - PAD_X - timer_w, 0, timer_w, h), "", self._f_small, TEXT_DIM,
                                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, "timer"))
        return _Layout(QSize(w, h), h / 2, view)

    def _text_column(self, w: int) -> tuple[int, int]:
        x0 = PAD_X + ICON + GAP
        return x0, w - x0 - PAD_X

    def _build_question(self, state: IslandState) -> _Layout:
        w = self._max_w()
        x0, iw = self._text_column(w)
        rows = int(bool(self._options)) + int(self._allow_text)
        fixed = 2 * PAD_Y + rows * (BTN_H + ROW_GAP)
        max_lines = max(1, min(QUESTION_MAX_LINES, (self._max_h() - fixed) // self._lh))
        lines = wrap_elide(self._question, self._f_main, iw, max_lines) or [""]
        view = _View(state, "question", self._icon_rect(self._lh, PAD_Y + (self._lh - ICON) // 2))
        y = PAD_Y
        for line in lines:
            view.texts.append(_Text(QRect(x0, y, iw, self._lh), line, self._f_main, TEXT))
            y += self._lh
        controls: list[tuple[QWidget, QRect]] = []
        if self._options:
            y += ROW_GAP
            self._ensure_option_buttons(len(self._options))
            n = len(self._options)
            hints = [b.sizeHint().width() for b in self._option_btns[:n]]
            avail = iw - BTN_GAP * (n - 1)
            widths = hints if sum(hints) <= avail else [max(40, avail // n)] * n
            x = x0
            for btn, bw in zip(self._option_btns[:n], widths, strict=True):
                controls.append((btn, QRect(x, y, bw, BTN_H)))
                x += bw + BTN_GAP
            y += BTN_H
        if self._allow_text:
            y += ROW_GAP
            send_w = self._btn_send.sizeHint().width()
            controls.append((self._answer, QRect(x0, y, iw - send_w - BTN_GAP, BTN_H)))
            controls.append((self._btn_send, QRect(x0 + iw - send_w, y, send_w, BTN_H)))
            y += BTN_H
        h = y + PAD_Y
        return _Layout(QSize(w, h), EXPANDED_RADIUS, view, controls)

    def _ensure_option_buttons(self, n: int) -> None:
        for i, btn in enumerate(self._option_btns):
            if i < n:
                btn.setText(self._options[i])
                btn.setAccessibleName(self._options[i])
        while len(self._option_btns) < n:
            i = len(self._option_btns)
            btn = PillButton(self._options[i], self._f_btn, self._body)
            btn.clicked.connect(lambda _=False, b=btn: self._on_option(b.text()))
            btn.hide()
            self._option_btns.append(btn)
            self._all_controls.append(btn)

    def _build_confirm(self, state: IslandState) -> _Layout:
        w = self._max_w()
        x0, iw = self._text_column(w)
        fixed = 2 * PAD_Y + ROW_GAP + BTN_H
        fit = max(1, (self._max_h() - fixed) // self._lh)
        all_lines = wrap_lines(self._summary, self._f_main, iw)
        collapsed = min(CONFIRM_COLLAPSED_LINES, fit)
        can_expand = len(all_lines) > collapsed and fit > collapsed
        max_lines = fit if (self._expanded and can_expand) else collapsed
        lines = wrap_elide(self._summary, self._f_main, iw, max_lines) or [""]
        view = _View(state, "confirm", self._icon_rect(self._lh, PAD_Y + (self._lh - ICON) // 2))
        y = PAD_Y
        for line in lines:
            view.texts.append(_Text(QRect(x0, y, iw, self._lh), line, self._f_main, TEXT))
            y += self._lh
        y += ROW_GAP
        yes_w, no_w = self._btn_yes.sizeHint().width(), self._btn_no.sizeHint().width()
        yes_w = no_w = max(yes_w, no_w, 64)
        right = x0 + iw
        controls: list[tuple[QWidget, QRect]] = [
            (self._btn_yes, QRect(right - yes_w, y, yes_w, BTN_H)),
            (self._btn_no, QRect(right - yes_w - BTN_GAP - no_w, y, no_w, BTN_H)),
        ]
        if can_expand or self._expanded:
            self._btn_toggle.setText(t("island.show_less") if self._expanded else t("island.show_full"))
            tw = min(self._btn_toggle.sizeHint().width(), iw - yes_w - no_w - 2 * BTN_GAP)
            controls.append((self._btn_toggle, QRect(x0 - 6, y, max(0, tw), BTN_H)))
        h = y + BTN_H + PAD_Y
        return _Layout(QSize(w, h), EXPANDED_RADIUS, view, controls)

    def _build_paused(self, state: IslandState) -> _Layout:
        w, h = self._max_w(), min(PAUSED_H, self._max_h())
        x0 = PAD_X + ICON + GAP
        res_w, can_w = self._btn_resume.sizeHint().width(), self._btn_cancel.sizeHint().width()
        right = w - PAD_X
        by = (h - BTN_H) // 2
        controls: list[tuple[QWidget, QRect]] = [
            (self._btn_cancel, QRect(right - can_w, by, can_w, BTN_H)),
            (self._btn_resume, QRect(right - can_w - BTN_GAP - res_w, by, res_w, BTN_H)),
        ]
        text_w = max(0, right - can_w - BTN_GAP - res_w - GAP - x0)
        small_h = self._fm_small.lineSpacing() if self._pause_countdown else 0
        top = (h - self._lh - small_h) // 2
        view = _View(state, "pause", self._icon_rect(h))
        title = QFontMetrics(self._f_title).elidedText(self._pause_title or t("island.user_interrupted"),
                                                       Qt.TextElideMode.ElideRight, text_w)
        view.texts.append(_Text(QRect(x0, top, text_w, self._lh), title, self._f_title, TEXT))
        if self._pause_countdown:
            view.texts.append(_Text(QRect(x0, top + self._lh, text_w, small_h), "", self._f_small, TEXT_DIM,
                                    key="countdown"))
        return _Layout(QSize(w, h), h / 2, view, controls)

    def _build_done(self, state: IslandState) -> _Layout:
        w = self._max_w()
        x0, iw = self._text_column(w)
        controls: list[tuple[QWidget, QRect]] = []
        macro = state is IslandState.DONE and self._offer_macro
        macro_w = min(self._btn_macro.sizeHint().width(), iw // 2) if macro else 0
        text_w = iw - (macro_w + GAP if macro else 0)
        if state is IslandState.DONE:
            text, icon = (self._done_text or t("island.state.done")), "check"
        else:
            default = t("island.state.stopped") if self._stopped else t("island.state.error")
            text, icon = (self._error_text or default), ("stopped" if self._stopped else "error")
        lines = wrap_elide(text, self._f_main, text_w, DONE_MAX_LINES) or [""]
        h = max(COMPACT_H, 2 * PAD_Y + len(lines) * self._lh)
        view = _View(state, icon, self._icon_rect(h))
        y = (h - len(lines) * self._lh) // 2
        for line in lines:
            view.texts.append(_Text(QRect(x0, y, text_w, self._lh), line, self._f_main, TEXT))
            y += self._lh
        if macro:
            controls.append((self._btn_macro, QRect(x0 + iw - macro_w, (h - BTN_H) // 2, macro_w, BTN_H)))
        radius = h / 2 if len(lines) == 1 else EXPANDED_RADIUS + 4
        return _Layout(QSize(w, h), radius, view, controls)

    # ====================================================================================== transitions

    def _target_rect(self, size: QSize) -> QRect:
        if self._anchor is None:
            self._anchor = self._compute_anchor(self._win32_foreground() if self._native else 0)
        return QRect(self._anchor.x() - size.width() // 2, self._anchor.y(), size.width(), size.height())

    def _go(self, state: IslandState) -> None:
        """Lay out ``state`` and animate to it (morph from the current look, or appear)."""
        old_kind = self._shown_view.kind if self._layout is not None else IslandState.HIDDEN
        appearing = not self.isVisible() or self._fading_from is not None
        self._fading_from = None
        self._auto_fade = False
        self._state = state
        if state not in (IslandState.DONE, IslandState.ERROR):
            self._auto.stop()
            self._auto_deadline = None
        lay = self._build(state)
        self._layout = lay
        target = self._target_rect(lay.size)
        self.setCursor(Qt.CursorShape.PointingHandCursor if state is IslandState.DONE
                       and self._record_id is not None else Qt.CursorShape.ArrowCursor)
        for w, _ in lay.controls:
            w.setEnabled(True)
        if not self.isVisible():
            start = QRect(target)
            start.setWidth(max(1, round(target.width() * 0.9)))
            start.setHeight(max(1, round(target.height() * 0.85)))
            start.moveLeft(target.center().x() - start.width() // 2 + 1)
            self._radius = lay.radius
            self._apply_view(lay)
            self.setWindowOpacity(0.0)
            self.setGeometry(start)
            self.show()
            self._start_tween(rect_to=target, opacity_to=1.0, crossfade=False,
                              ms=anim.duration(anim.FADE_IN_MS))
        else:
            crossfade = old_kind is not state
            if not crossfade:
                self._apply_view(lay)
            if (crossfade or appearing or self._tween.running or target != self.geometry()
                    or self.windowOpacity() < 1.0):
                ms = anim.MORPH_MS if crossfade or appearing else anim.MORPH_MS // 2
                self._start_tween(rect_to=target, opacity_to=1.0, crossfade=crossfade,
                                  ms=anim.duration(ms))
            else:
                self._radius = lay.radius
        self._update_motion()
        self._update_rects()

    def _apply_view(self, lay: _Layout) -> None:
        self._shown_view = lay.view
        wanted = {id(w) for w, _ in lay.controls}
        for w in self._all_controls:
            if id(w) not in wanted and w.isVisible():
                w.hide()
        for w, r in lay.controls:
            w.setGeometry(r)
            w.show()
        self._visible_controls = [w for w, _ in lay.controls]
        if lay.view.kind is IslandState.INPUT:
            self._edit.setFocus(Qt.FocusReason.OtherFocusReason)   # effective once the window is active
        self.update()

    def _start_tween(self, *, rect_to: QRect, opacity_to: float, crossfade: bool, ms: int,
                     hide_at_end: bool = False) -> None:
        self._tween.stop()
        self._clear_effect()
        self._tw = {
            "rect_from": QRect(self.geometry()), "rect_to": QRect(rect_to),
            "r_from": self._radius, "r_to": self._layout.radius if self._layout else self._radius,
            "op_from": self.windowOpacity(), "op_to": opacity_to,
            "crossfade": crossfade, "swapped": not crossfade, "hide": hide_at_end,
        }
        if crossfade and ms > 0:
            self._effect = QGraphicsOpacityEffect(self._body)
            self._effect.setOpacity(1.0)
            self._body.setGraphicsEffect(self._effect)
        self._tween.start(ms)

    def _on_tween_step(self, tv: float) -> None:
        tw = self._tw
        if not tw:
            return
        rect = anim.lerp_rect(tw["rect_from"], tw["rect_to"], tv)
        if rect != self.geometry():
            self.setGeometry(rect)
        self._radius = anim.lerp(tw["r_from"], tw["r_to"], tv)
        op = anim.lerp(tw["op_from"], tw["op_to"], tv)
        if abs(op - self.windowOpacity()) > 1e-3:
            self.setWindowOpacity(op)
        if tw["crossfade"]:
            show_new, o = anim.crossfade(tv)
            if show_new and not tw["swapped"] and self._layout is not None:
                tw["swapped"] = True
                self._apply_view(self._layout)
            self._content_opacity = o
            eff = getattr(self, "_effect", None)
            if eff is not None:
                eff.setOpacity(o)
        self.update()

    def _on_tween_done(self) -> None:
        tw, self._tw = self._tw, {}
        self._clear_effect()
        self._content_opacity = 1.0
        if tw and tw.get("hide"):
            self._finish_hide()
            return
        if tw and not tw["swapped"] and self._layout is not None:
            self._apply_view(self._layout)
        if self._layout is not None:
            self._radius = self._layout.radius
        self.update()

    def _clear_effect(self) -> None:
        if getattr(self, "_effect", None) is not None:
            self._body.setGraphicsEffect(None)   # deletes the effect
            self._effect = None

    def _finish_hide(self) -> None:
        self._tween.stop()
        self._tw = {}
        self._clear_effect()
        self._fading_from = None
        self._auto_fade = False
        self._state = IslandState.HIDDEN
        self._focus = False
        self.hide()
        self.setWindowOpacity(1.0)
        self._update_rects()

    def _cancel_fade(self) -> None:
        """Hover during the auto fade-out brings the island back."""
        if self._fading_from is None:
            return
        state = self._fading_from
        self._fading_from = None
        self._auto_fade = False
        self._state = state
        self._start_tween(rect_to=self.geometry(), opacity_to=1.0, crossfade=False,
                          ms=anim.duration(anim.FADE_IN_MS))
        self._update_rects()

    # ================================================================================ timers / motion

    def _update_motion(self) -> None:
        running = self._state is IslandState.RUNNING and self.isVisible()
        if running and not self._spin_static:
            self._spinner.start()
        else:
            self._spinner.stop()
        self._arm_tick()

    def _arm_tick(self) -> None:
        now = time.monotonic()
        if not self.isVisible():
            self._tick.stop()
            return
        if self._state is IslandState.RUNNING and self._started is not None:
            elapsed_ms = int(max(0.0, now - self._started) * 1000)
            ms = 1000 - elapsed_ms % 1000
        elif self._state is IslandState.PAUSED and self._pause_countdown:
            left = self._pause_deadline - now
            if left <= 0:
                self._tick.stop()
                self._update_dynamic("countdown")
                return
            ms = int((left - math.floor(left)) * 1000) or 1000
        else:
            self._tick.stop()
            return
        self._tick.start(max(15, ms + 5))

    def _on_tick(self) -> None:
        self._update_dynamic("timer" if self._state is IslandState.RUNNING else "countdown")
        self._arm_tick()

    def _update_dynamic(self, key: str) -> None:
        for item in self._shown_view.texts:
            if item.key == key:
                self.update(item.rect)

    def _on_spin_frame(self) -> None:
        if self._shown_view.icon == "spinner":
            self.update(self._shown_view.icon_rect.adjusted(-2, -2, 2, 2))

    def _dynamic_text(self, key: str) -> str:
        if key == "timer":
            return format_elapsed(time.monotonic() - self._started) if self._started is not None else ""
        if key == "countdown":
            return t("island.countdown", seconds=countdown_seconds(self._pause_deadline - time.monotonic()))
        return ""

    def _arm_auto_hide(self, seconds: float) -> None:
        seconds = max(0.0, float(seconds))
        self._auto_deadline = time.monotonic() + seconds
        if self._hovered:
            self._auto.stop()
            return
        self._auto.start(int(seconds * 1000))

    def _on_auto_hide(self) -> None:
        if self._state not in (IslandState.DONE, IslandState.ERROR):
            return
        if self._hovered:
            return            # re-armed on leave
        self._auto_deadline = None
        self.hide_animated()
        self._auto_fade = self._fading_from is not None

    # =========================================================================================== events

    def enterEvent(self, event: QEnterEvent) -> None:
        self._hovered = True
        if self._auto_fade and self._fading_from in (IslandState.DONE, IslandState.ERROR):
            self._cancel_fade()
        if self._state in (IslandState.DONE, IslandState.ERROR):
            self._auto.stop()
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        self._hovered = False
        if self._state in (IslandState.DONE, IslandState.ERROR) and self._auto_deadline is not None:
            remaining = self._auto_deadline - time.monotonic()
            self._auto.start(int(max(LEAVE_GRACE_S, remaining) * 1000))
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if (event.button() == Qt.MouseButton.LeftButton and self._state is IslandState.DONE
                and self.rect().contains(event.position().toPoint())):
            rid = self._record_id
            if rid is not None:
                self.open_history.emit(int(rid))
                self.hide_animated()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape and self._state is IslandState.INPUT:
            self._dismiss()
            return
        super().keyPressEvent(event)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        et = event.type()
        if obj is self._edit and et == QEvent.Type.KeyPress:
            return self._input_key(event)  # type: ignore[arg-type]
        if obj is self._answer:
            if et == QEvent.Type.MouseButtonPress:
                self._activate_for_typing(self._answer, capture_prev=True)
            elif et == QEvent.Type.KeyPress:
                key = event.key()  # type: ignore[attr-defined]
                if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                    self._on_send()
                    return True
                if key == Qt.Key.Key_Escape:
                    self._answer.clearFocus()
                    self._restore_foreground()
                    return True
        return super().eventFilter(obj, event)

    def _input_key(self, event: QKeyEvent) -> bool:
        key = event.key()
        if self._state is not IslandState.INPUT:
            return False
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._submit()
            return True
        if key == Qt.Key.Key_Escape:
            self._dismiss()
            return True
        if key == Qt.Key.Key_Up:
            value = self._history.up(self._edit.text())
        elif key == Qt.Key.Key_Down:
            value = self._history.down(self._edit.text())
        else:
            return False
        if value is not None:
            self._edit.setText(value)
            self._edit.end(False)
        return True

    def changeEvent(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.ActivationChange:
            active = self.isActiveWindow()
            self._focus = active
            if self._state is IslandState.INPUT:
                if active:
                    self._was_active_in_input = True
                elif self._was_active_in_input:
                    self._dismiss(restore=False)   # the user clicked elsewhere
        super().changeEvent(event)

    def resizeEvent(self, event) -> None:
        self._body.setGeometry(self.rect())
        self._update_rects()
        super().resizeEvent(event)

    def moveEvent(self, event) -> None:
        self._update_rects()
        super().moveEvent(event)

    def showEvent(self, event) -> None:
        if self._native:
            self._apply_native_style()
        self._update_rects()
        super().showEvent(event)

    def hideEvent(self, event) -> None:
        self._spinner.stop()
        self._tick.stop()
        self._focus = False
        self._update_rects()
        super().hideEvent(event)

    # ========================================================================================= actions

    def _submit(self) -> None:
        text = self._edit.text().strip()
        if not text:
            return
        self._step = t("island.thinking")
        self._model = ""
        self._started = time.monotonic()
        self._go(IslandState.RUNNING)      # leave INPUT first: losing activation must not dismiss
        self._restore_foreground()
        self.submitted.emit(text)

    def _dismiss(self, restore: bool = True) -> None:
        if self._state is not IslandState.INPUT:
            return
        if not restore:
            self._focus = False
        self.hide_animated()
        self.dismissed.emit()

    def _back_to_running(self) -> None:
        if self._started is None:
            self._started = time.monotonic()
        self._go(IslandState.RUNNING)

    def _on_option(self, text: str) -> None:
        if self._state is not IslandState.QUESTION:
            return
        self._restore_foreground()
        self._back_to_running()
        self.answered.emit(text)

    def _on_send(self) -> None:
        if self._state is not IslandState.QUESTION:
            return
        text = self._answer.text().strip()
        if not text:
            return
        self._restore_foreground()
        self._back_to_running()
        self.answered.emit(text)

    def _on_confirm(self, allow: bool) -> None:
        if self._state is not IslandState.CONFIRM:
            return
        self._back_to_running()
        self.confirm_answered.emit(allow)

    def _on_toggle(self) -> None:
        if self._state is IslandState.CONFIRM:
            self._expanded = not self._expanded
            self._go(IslandState.CONFIRM)

    def _on_resume(self) -> None:
        if self._state is not IslandState.PAUSED:
            return
        self._back_to_running()
        self.resume_clicked.emit()

    def _on_cancel(self) -> None:
        if self._state is not IslandState.PAUSED:
            return
        self._btn_cancel.setEnabled(False)
        self._btn_resume.setEnabled(False)
        self.cancel_clicked.emit()

    def _on_macro(self) -> None:
        if self._state is not IslandState.DONE:
            return
        self._offer_macro = False
        self._go(IslandState.DONE)
        self.save_macro.emit()

    # =========================================================================================== paint

    def paintEvent(self, event: QPaintEvent) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        rad = max(0.0, min(self._radius, r.height() / 2, r.width() / 2))
        path = QPainterPath()
        path.addRoundedRect(r, rad, rad)
        p.fillPath(path, self._bg_brush)
        p.setPen(self._edge_pen)
        p.drawPath(path)
        p.setOpacity(self._content_opacity)
        self._paint_view(p, self._shown_view)
        p.end()

    def _paint_view(self, p: QPainter, view: _View) -> None:
        self._paint_icon(p, view.icon, view.icon_rect)
        for item in view.texts:
            text = self._dynamic_text(item.key) if item.key else item.text
            if not text:
                continue
            p.setFont(item.font)
            p.setPen(item.color)
            p.drawText(item.rect, int(item.align), text)

    def _paint_icon(self, p: QPainter, icon: str, rect: QRect) -> None:
        if not icon or rect.isNull():
            return
        rf = QRectF(rect).adjusted(2, 2, -2, -2)
        c = rf.center()
        p.save()
        if icon == "spinner":
            p.setPen(self._track_pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(rf)
            p.setPen(self._accent_pen)
            p.drawArc(rf, int(-self._spinner.angle * 16) + 90 * 16, -100 * 16)
        elif icon in ("dot", "input"):
            if icon == "dot":
                p.setPen(self._track_pen)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawEllipse(rf)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(ACCENT)
            p.drawEllipse(c, 4.0, 4.0)
        elif icon == "pause":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(WARN_COLOR)
            bw, bh = 4.0, rf.height() * 0.75
            p.drawRoundedRect(QRectF(c.x() - 5.5, c.y() - bh / 2, bw, bh), 1.5, 1.5)
            p.drawRoundedRect(QRectF(c.x() + 1.5, c.y() - bh / 2, bw, bh), 1.5, 1.5)
        elif icon == "check":
            p.setPen(QPen(OK_COLOR, 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                          Qt.PenJoinStyle.RoundJoin))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(rf)
            path = QPainterPath()
            path.moveTo(c.x() - 3.8, c.y() + 0.2)
            path.lineTo(c.x() - 1.0, c.y() + 3.0)
            path.lineTo(c.x() + 4.0, c.y() - 2.8)
            p.drawPath(path)
        elif icon in ("error", "confirm", "question"):
            color = {"error": ERROR_COLOR, "confirm": WARN_COLOR, "question": ACCENT}[icon]
            p.setPen(QPen(color, 2.0))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(rf)
            p.setPen(color)
            p.setFont(self._f_title)
            p.drawText(rf, int(Qt.AlignmentFlag.AlignCenter), "?" if icon == "question" else "!")
        elif icon == "stopped":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(TEXT_DIM)
            p.drawRoundedRect(QRectF(c.x() - 5, c.y() - 5, 10, 10), 2.5, 2.5)
        p.restore()

    # ====================================================================================== geometry

    def _update_rects(self) -> None:
        r = self._physical_rect()
        with self._rects_lock:
            self._rects_cache = (r,) if r else ()

    def _physical_rect(self) -> Rect | None:
        if not self.isVisible():
            return None
        g = self.geometry()
        scr = self.screen() or QGuiApplication.primaryScreen()
        if scr is None:
            return (g.left(), g.top(), g.left() + g.width(), g.top() + g.height())
        o = scr.geometry().topLeft()
        origin, dpr = (o.x(), o.y()), float(scr.devicePixelRatio() or 1.0)
        left, top = logical_to_phys(g.x(), g.y(), origin, dpr)
        right, bottom = logical_to_phys(g.x() + g.width(), g.y() + g.height(), origin, dpr)
        return (left, top, right, bottom)

    def _compute_anchor(self, hwnd: int) -> QPoint:
        """Top center (logical px) of the work area of the monitor showing ``hwnd``."""
        if self._native:
            try:
                from hotkey_agent.win32 import monitors
                mon = monitors.monitor_for_window(int(hwnd or 0))
                origin, scale = (mon.rect[0], mon.rect[1]), mon.scale or 1.0
                for scr in QGuiApplication.screens():
                    tl = scr.geometry().topLeft()
                    if (tl.x(), tl.y()) == origin:
                        scale = float(scr.devicePixelRatio() or scale)
                        break
                left, top, right, _bottom = mon.work_rect
                lx, ly = phys_to_logical(left, top, origin, scale)
                rx, _ = phys_to_logical(right, top, origin, scale)
                return QPoint(round((lx + rx) / 2), round(ly) + TOP_MARGIN)
            except Exception:  # never fail to show the box because of a monitor query
                log.warning("island: monitor lookup failed, using the primary screen", exc_info=True)
        scr = QGuiApplication.primaryScreen()
        ag = scr.availableGeometry() if scr is not None else QRect(0, 0, 1280, 720)
        return QPoint(ag.left() + ag.width() // 2, ag.top() + TOP_MARGIN)

    # ====================================================================================== win32 glue

    def _hwnd(self) -> int:
        return int(self.winId())

    def _apply_native_style(self) -> None:
        try:
            from hotkey_agent.win32 import window_style
            window_style.set_noactivate(self._hwnd(), True)
        except Exception:
            log.warning("island: could not apply WS_EX_NOACTIVATE", exc_info=True)

    def _win32_foreground(self) -> int:
        try:
            from hotkey_agent.win32 import monitors
            return monitors.foreground_window()
        except Exception:
            return 0

    def _is_own_window(self, hwnd: int) -> bool:
        try:
            from hotkey_agent.win32 import window_style
            return window_style.is_own_process_window(hwnd)
        except Exception:
            return False

    def _activate_for_typing(self, target: QLineEdit, capture_prev: bool) -> None:
        """Give the island the keyboard (input phase, or the user clicked the answer field)."""
        if self._native:
            try:
                from hotkey_agent.win32 import window_style
                hwnd = self._hwnd()
                if capture_prev:
                    fg = self._win32_foreground()
                    if fg and fg != hwnd and not self._is_own_window(fg):
                        self._prev_fg = fg
                if self._state is IslandState.INPUT:
                    window_style.set_topmost(hwnd)
                window_style.force_foreground(hwnd)
            except Exception:
                log.warning("island: could not activate the window", exc_info=True)
        self.activateWindow()
        target.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

    def _restore_foreground(self) -> None:
        """Hand the foreground back to the window that was active before we took the keyboard."""
        prev = self._prev_fg
        if not self._native or not prev:
            return
        try:
            from hotkey_agent.win32 import window_style
            hwnd = self._hwnd()
            if self._win32_foreground() == hwnd and prev != hwnd:
                window_style.force_foreground(prev)
        except Exception:
            log.warning("island: could not restore the foreground window", exc_info=True)
