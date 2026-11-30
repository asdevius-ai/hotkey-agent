"""Input box + "Dynamic Island" window (ARCHITECTURE.md §14).

One frameless, translucent, always-on-top top-level window that is exactly the size of the painted
shape: the input field (phase INPUT) morphs into the island (RUNNING / QUESTION / CONFIRM / PAUSED /
DONE / ERROR) by animating geometry (slight OutBack spring), corner radius and a two-phase content
cross-fade. Colours, radii, font and timings come from :mod:`hotkey_agent.ui.theme`.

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
  thread. Consequence: no outer drop shadow or glow (those pixels would catch clicks); depth comes from
  a 1 px edge stroke instead, the focus ring is drawn on that edge.
* Focus: WS_EX_NOACTIVATE (``window_style.set_noactivate``) is applied when the native window is created
  and stays on, so clicks on the island never steal focus. Phases that need the keyboard (the input
  box; the answer field after the user clicks it) activate the window programmatically with
  ``window_style.force_foreground`` + ``activateWindow`` (MS docs: a WS_EX_NOACTIVATE window is
  activated with SetForegroundWindow / SetActiveWindow). The style is never removed because
  ``set_noactivate(hwnd, False)`` also strips WS_EX_TOOLWINDOW, which would give the box a taskbar /
  Alt+Tab entry. ``Qt.WindowDoesNotAcceptFocus`` is not used on the top-level: Qt maps it to the same
  style at creation but refuses ``requestActivate`` for such windows, which the input phase needs.
  When the keyboard phase ends, the previously active window gets the foreground back.
* Child-widget visibility is always set EXPLICITLY (``isHidden()``), never judged by ``isVisible()``:
  ``isVisible()`` is False for every child while the top-level is hidden, so a "hide what is visible"
  rule silently skipped the controls of the previous state whenever a state was laid out before the
  window was shown again (the stale "Зберегти як макрос" button and the input line edit, scrolled to
  its end so the prompt looked clipped on the left, reappeared on top of the running view). Hiding the
  window also resets every control and the shown view.
* Motion: everything runs on Qt's animation timer only while something moves (no idle timers except the
  1 s running timer / pause countdown tick). Reduce motion (Windows "Show animations" off) makes every
  duration 0 and the mascot a still pose.
* Mascot (:mod:`hotkey_agent.ui.mascot`): running / paused / done / error show the animated spark
  mascot in a ``MASCOT`` box. The frame clock (``anim.Loop``) runs only while it moves: always while
  running, for the short done / error reaction, and for the draining pause ring around it.
* Pause countdown: the island keeps ONE absolute deadline on its own monotonic clock (injectable for
  tests) and the pause length (``total`` = ``pause.auto_resume_seconds``). The ring fraction and the
  "Продовжу через N с" text are computed from it on every frame, the text FROM the shown ring value, so
  they can never disagree. The app repeats ``set_paused`` every 250 ms: a repeat with (almost) the same
  deadline changes nothing (no re-layout, no restart of the drain); a later deadline (the user moved the
  mouse again) eases the ring back up from what is on screen over ``RING_CATCHUP_S``.
* DONE clicks: a single click on the body (buttons and the text view take their own clicks) expands
  the full answer after ``styleHints().mouseDoubleClickInterval()``; a double click cancels that and
  emits ``open_history``. Expanded, the auto-hide timer is suspended; click / Esc / "Згорнути" collapse
  and restart it. The expanded height limit is ``max(cfg.max_height, EXPANDED_MAX_H)``.
* Win32 calls are made only on the real "windows" Qt platform (skipped under ``offscreen`` in tests).
"""

from __future__ import annotations

import enum
import logging
import math
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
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
from PySide6.QtWidgets import QAbstractButton, QGraphicsOpacityEffect, QLineEdit, QTextBrowser, QWidget

from hotkey_agent.config import IslandCfg
from hotkey_agent.i18n import t
from hotkey_agent.ui import anim, theme
from hotkey_agent.ui import mascot as mascot_mod

log = logging.getLogger(__name__)

Rect = tuple[int, int, int, int]   # (left, top, right, bottom), physical px, right/bottom exclusive

# ---- geometry (logical px) ----
PAD_X = 16
PAD_Y = 12
PAD_Y_COMPACT = 8       # one-glance states (running, paused)
ICON = 20
MASCOT = 30            # mascot box (running / paused / done / error)
GAP = 12
BTN_H = 28
BTN_GAP = 8
ROW_GAP = 8
TOP_MARGIN = 12
INPUT_H = 52
EDIT_H = 30
RUNNING_W = 360
COMPACT_H = 56
PAUSED_H = 56
PILL_PAD_X = 8
INPUT_RADIUS = float(theme.RADIUS_INPUT)
ISLAND_RADIUS = float(theme.RADIUS_ISLAND)
MIN_W = 160
MIN_H = 40
LEAVE_GRACE_S = 1.5
QUESTION_MAX_LINES = 3
CONFIRM_COLLAPSED_LINES = 2
DONE_MAX_LINES = 2
EXPANDED_MAX_H = 320    # expanded answer: height limit (at least the configured max height)
APPEAR_SCALE_W = 0.92   # first appearance grows from this fraction of the target size
APPEAR_SCALE_H = 0.7
ICON_POP_FROM = 0.8     # done / error icon pop-in scale
RING_CATCHUP_S = 0.35   # pause deadline extended: the ring eases back up over this time
DEADLINE_EPS_S = 0.05   # repeated set_paused: deadline changes below this are jitter, not an extension

# ---- colours: theme tokens only (contrast on SURFACE: TEXT ~16:1, TEXT_MUTED ~7:1; SURFACE on ACCENT ~5:1)
BG = theme.qcolor(theme.SURFACE, theme.SURFACE_ALPHA)
EDGE = theme.qcolor(theme.SURFACE_BORDER)
TEXT = theme.qcolor(theme.TEXT)
TEXT_MUTED = theme.qcolor(theme.TEXT_MUTED)
ACCENT = theme.qcolor(theme.ACCENT)
ACCENT_HOVER = theme.qcolor(theme.ACCENT_HOVER)
ACCENT_SOFT = theme.qcolor(theme.ACCENT_SOFT)
RAISED = theme.qcolor(theme.SURFACE_RAISED)
ON_COLOR = theme.qcolor(theme.SURFACE)          # text / glyphs on ACCENT and on status fills
WARNING = theme.qcolor(theme.WARNING)

FONT_FAMILIES = [theme.FONT_FAMILY, theme.FONT_FALLBACK]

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
    pill: bool = False     # drawn on a small rounded badge (model name)


@dataclass
class _View:
    kind: IslandState
    icon: str = ""
    icon_rect: QRect = field(default_factory=QRect)
    mood: str = ""         # icon "mascot": its mood
    texts: list[_Text] = field(default_factory=list)


@dataclass
class _Layout:
    size: QSize
    radius: float
    view: _View
    controls: list[tuple[QWidget, QRect]] = field(default_factory=list)


# --------------------------------------------------------------------------------------------- widgets

class PillButton(QAbstractButton):
    """Small painted button (no focus: clicking it never moves the keyboard focus). Hover and press
    blend the colours over ``theme.ANIM_BUTTON_MS``."""

    def __init__(self, text: str, font: QFont, parent: QWidget | None = None,
                 primary: bool = False, link: bool = False) -> None:
        super().__init__(parent)
        self.setText(text)
        self.setFont(font)
        self._primary = primary
        self._link = link
        self._fm = QFontMetrics(font)
        if link:   # text only, no background
            self._bg = self._bg_hover = QColor(Qt.GlobalColor.transparent)
            self._fg, self._fg_hover = ACCENT, TEXT
        elif primary:
            self._bg, self._bg_hover, self._fg, self._fg_hover = ACCENT, ACCENT_HOVER, ON_COLOR, ON_COLOR
        else:      # secondary: raised fill + 1 px edge (the fill alone is too close to the surface)
            self._bg, self._bg_hover, self._fg, self._fg_hover = RAISED, EDGE, TEXT, TEXT
        self._border_pen = QPen(EDGE, 1.0) if not (primary or link) else None
        if primary and not link:   # lighter (not darker) states keep SURFACE text readable
            self._bg_hover = anim.lerp_color(ACCENT, ACCENT_SOFT, 0.35)
            self._bg_pressed = anim.lerp_color(ACCENT, ACCENT_SOFT, 0.15)
        else:
            self._bg_pressed = QColor(self._bg_hover).darker(115)
        self._mix_bg, self._mix_bg2, self._mix_fg = QColor(), QColor(), QColor()   # reused per paint
        self._hover = anim.Blend(self, self.update)
        self._press = anim.Blend(self, self.update)
        self.pressed.connect(self._on_pressed)
        self.released.connect(self._on_released)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.setAccessibleName(text)

    def sizeHint(self) -> QSize:
        return QSize(self._fm.horizontalAdvance(self.text()) + (12 if self._link else 28), BTN_H)

    def _on_pressed(self) -> None:
        self._press.to(1.0, anim.duration(anim.BUTTON_MS // 2))

    def _on_released(self) -> None:
        self._press.to(0.0, anim.duration(anim.BUTTON_MS))

    def enterEvent(self, event: QEnterEvent) -> None:
        self._hover.to(1.0, anim.duration(anim.BUTTON_MS))
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        self._hover.to(0.0, anim.duration(anim.BUTTON_MS))
        super().leaveEvent(event)

    def hideEvent(self, event) -> None:
        self._hover.set_now(0.0)     # never reappear in a stale hover / pressed look
        self._press.set_now(0.0)
        super().hideEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        enabled = self.isEnabled()
        h = self._hover.value if enabled else 0.0
        if not enabled:
            p.setOpacity(0.5)
        fg = anim.lerp_color(self._fg, self._fg_hover, h, self._mix_fg)
        if not self._link:
            bg = anim.lerp_color(self._bg, self._bg_hover, h, self._mix_bg)
            if self._press.value > 0.0:
                bg = anim.lerp_color(bg, self._bg_pressed, self._press.value, self._mix_bg2)
            r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            rad = min(float(theme.RADIUS_BUTTON), r.height() / 2)
            if self._border_pen is not None:
                p.setPen(self._border_pen)
            else:
                p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(bg)
            p.drawRoundedRect(r, rad, rad)
        p.setPen(fg)
        p.setFont(self.font())
        pad = 6 if self._link else 12
        text = self._fm.elidedText(self.text(), Qt.TextElideMode.ElideRight, max(0, self.width() - 2 * pad))
        p.drawText(self.rect().adjusted(pad, 0, -pad, 0), Qt.AlignmentFlag.AlignCenter, text)
        p.end()


def _edit_qss() -> str:
    return (f"QLineEdit {{ background: transparent; border: none; color: {theme.TEXT}; padding: 0px;"
            f" selection-background-color: {theme.ACCENT}; selection-color: {theme.SURFACE}; }}")


def _answer_qss() -> str:
    radius = min(theme.RADIUS_BUTTON, BTN_H // 2)
    return (f"QLineEdit {{ background: {theme.SURFACE_RAISED}; border: 1px solid {theme.SURFACE_BORDER};"
            f" border-radius: {radius}px; color: {theme.TEXT}; padding: 0px 10px;"
            f" selection-background-color: {theme.ACCENT}; selection-color: {theme.SURFACE}; }}"
            f" QLineEdit:focus {{ border: 1px solid {theme.ACCENT}; }}")


def _full_view_qss() -> str:
    return (f"QTextBrowser {{ background: transparent; border: none; color: {theme.TEXT}; padding: 0px;"
            f" selection-background-color: {theme.ACCENT}; selection-color: {theme.SURFACE}; }}"
            f" QScrollBar:vertical {{ background: transparent; width: 6px; margin: 0px; }}"
            f" QScrollBar::handle:vertical {{ background: {theme.SURFACE_BORDER}; border-radius: 3px;"
            f" min-height: 24px; }}"
            f" QScrollBar::handle:vertical:hover {{ background: {theme.TEXT_MUTED}; }}"
            f" QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0px; }}"
            f" QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}")


def _style_edit(edit: QLineEdit, qss: str) -> None:
    edit.setFrame(False)
    edit.setStyleSheet(qss)
    pal = edit.palette()
    pal.setColor(QPalette.ColorRole.PlaceholderText, TEXT_MUTED)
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

    def __init__(self, cfg: IslandCfg | None = None, parent: QWidget | None = None, *,
                 clock: Callable[[], float] = time.monotonic) -> None:
        flags = (Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool
                 | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.NoDropShadowWindowHint)
        super().__init__(parent, flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setWindowTitle(t("common.app_name"))
        self.setMinimumSize(1, 1)
        self._cfg = cfg or IslandCfg()
        self._native = sys.platform == "win32" and QGuiApplication.platformName() == "windows"

        # fonts / metrics / pens / brushes (created once, reused every frame)
        self._f_main = _font(14)
        self._f_title = _font(14, QFont.Weight.DemiBold)
        self._f_small = _font(12)
        self._f_btn = _font(13, QFont.Weight.DemiBold)
        self._f_input = _font(15)
        self._f_glyph = _font(13, QFont.Weight.Bold)
        self._fm_main = QFontMetrics(self._f_main)
        self._fm_title = QFontMetrics(self._f_title)
        self._fm_small = QFontMetrics(self._f_small)
        self._lh = self._fm_main.lineSpacing()
        self._bg_brush = QBrush(BG)
        self._edge_pen = QPen(EDGE, 1.0)
        self._focus_pen = QPen(ACCENT, 1.0)
        self._glyph_pen = QPen(ON_COLOR, 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                               Qt.PenJoinStyle.RoundJoin)
        self._question_pen = QPen(ACCENT, 2.0)
        self._tri_pen = QPen(WARNING, 2.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                             Qt.PenJoinStyle.RoundJoin)
        self._halo_brush = QBrush(theme.qcolor(theme.ACCENT_SOFT, 70))
        self._pill_pen = QPen(EDGE, 1.0)
        self._pill_brush = QBrush(RAISED)
        self._status_brushes = {"accent": QBrush(ACCENT), "warning": QBrush(WARNING),
                                "on": QBrush(ON_COLOR)}
        # the mascot (built-in procedural spark; optional user files, looked up lazily on first paint)
        self._mascot = mascot_mod.Mascot(lambda: mascot_mod.user_mascot_dir())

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
        self._clock = clock                # pause deadline / ring / countdown text (tests inject a fake)
        self._pause_deadline = 0.0
        self._pause_total = 1.0
        self._ring_from = 1.0              # ring value on screen when the deadline was extended
        self._ring_t0: float | None = None  # start of that ease back up (None: ring == target)
        self._pause_title: str | None = None   # None: t("island.user_interrupted")
        self._pause_countdown = True
        self._done_text = ""
        self._done_full = ""
        self._done_expanded = False
        self._done_truncated = False     # the collapsed answer did not show all of its text
        self._dbl_consumed = False       # the release that ends a double click is not a single click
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
        self._static = False             # reduce motion: static indicator, no loop

        # paint state
        self._layout: _Layout | None = None
        self._shown_view = _View(IslandState.HIDDEN)
        self._radius = INPUT_RADIUS
        self._content_opacity = 1.0
        self._icon_scale = 1.0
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
        _style_edit(self._edit, _edit_qss())
        self._edit.installEventFilter(self)
        self._answer = QLineEdit(self._body)
        self._answer.setFont(self._f_main)
        self._answer.setPlaceholderText(t("island.answer_placeholder"))
        _style_edit(self._answer, _answer_qss())
        self._answer.installEventFilter(self)
        self._btn_send = PillButton(t("island.button.send"), self._f_btn, self._body, primary=True)
        self._btn_yes = PillButton(t("island.button.yes"), self._f_btn, self._body, primary=True)
        self._btn_no = PillButton(t("island.button.no"), self._f_btn, self._body)
        self._btn_toggle = PillButton(t("island.show_full"), self._f_btn, self._body, link=True)
        self._btn_resume = PillButton(t("island.button.continue"), self._f_btn, self._body, primary=True)
        self._btn_cancel = PillButton(t("island.button.cancel"), self._f_btn, self._body)
        self._btn_macro = PillButton(t("island.button.save_macro"), self._f_btn, self._body)
        self._full_view = QTextBrowser(self._body)      # expanded answer: plain text, selectable
        self._full_view.setFont(self._f_main)
        self._full_view.setFrameShape(QTextBrowser.Shape.NoFrame)
        self._full_view.setOpenLinks(False)
        self._full_view.setOpenExternalLinks(False)
        self._full_view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._full_view.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse
                                                | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        self._full_view.setStyleSheet(_full_view_qss())
        self._full_view.document().setDocumentMargin(0)
        self._full_view.installEventFilter(self)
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
                                             self._btn_cancel, self._btn_macro, self._full_view]
        for w in self._all_controls:
            w.hide()

        # animation / timers (idle when nothing moves)
        self._tween = anim.Tween(self, self._on_tween_step, self._on_tween_done)
        self._tw: dict = {}
        self._pop = anim.Tween(self, self._on_pop_step)
        self._loop = anim.Loop(self, anim.PULSE_MS, self._on_loop_frame)
        self._tick = QTimer(self)
        self._tick.setSingleShot(True)
        self._tick.timeout.connect(self._on_tick)
        self._auto = QTimer(self)
        self._auto.setSingleShot(True)
        self._auto.timeout.connect(self._on_auto_hide)
        self._click = QTimer(self)        # DONE: a single click waits out the double-click interval
        self._click.setSingleShot(True)
        self._click.timeout.connect(self._on_single_click)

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
        self._swap_view_now()   # the edit must exist (and take focus) at once: no keystroke may be lost
        self._activate_for_typing(self._edit, capture_prev=False)

    def _swap_view_now(self) -> None:
        """Skip the old view's fade-out: show the laid-out view immediately (it fades in from 0)."""
        lay = self._layout
        if lay is None or self._shown_view is lay.view:
            return
        if self._tw:
            self._tw["swapped"] = True
            if self._tw.get("fade"):
                self._tw["cf_from"] = max(self._tw["cf_from"], 0.5)
                self._content_opacity = 0.0
                if self._effect is not None:
                    self._effect.setOpacity(0.0)
        self._apply_view(lay)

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

    def set_paused(self, seconds_left: float, title: str | None = None, countdown: bool = True,
                   total: float | None = None) -> None:
        """Pause view. ``title`` replaces "Ви втрутилися — пауза"; ``countdown=False`` hides the
        "Продовжу через N с" line and the draining ring (a tray pause does not auto-resume).
        ``total``: the full pause length (the ring is ``seconds_left / total``); without it the longest
        ``seconds_left`` seen in this pause is used. Safe to call repeatedly (see the module docstring)."""
        now = self._clock()
        left = max(0.0, float(seconds_left))
        countdown = bool(countdown)
        deadline = now + left
        same = (self._state is IslandState.PAUSED and self.isVisible() and self._fading_from is None
                and title == self._pause_title and countdown == self._pause_countdown)
        if total is not None and float(total) > 0:
            new_total = float(total)
        elif same:
            new_total = self._pause_total
        else:
            new_total = left
        new_total = max(new_total, left, 1e-3)
        if not same:
            self._pause_deadline = deadline
            self._pause_total = new_total
            self._ring_t0 = None
            self._pause_title = title
            self._pause_countdown = countdown
            self._go(IslandState.PAUSED)
            return
        # Same pause view again (the app's 250 ms tick, or the user extended the pause): keep the layout.
        if self._layout is not None:
            for w, _ in self._layout.controls:
                w.setEnabled(True)            # as a fresh pause view (_go) would
        if abs(deadline - self._pause_deadline) < DEADLINE_EPS_S and new_total == self._pause_total:
            return
        shown = self._ring_value(now)
        extended = deadline > self._pause_deadline + DEADLINE_EPS_S
        self._pause_deadline = deadline
        self._pause_total = new_total
        self._static = anim.reduce_motion()
        if extended and countdown and not self._static:
            self._ring_from = shown
            self._ring_t0 = now
        elif self._static:
            self._ring_t0 = None    # reduce motion: the new value at once (an ease in progress continues)
        self._update_motion()
        self._update_dynamic("countdown")
        self._update_icon()

    def set_done(self, short: str, record_id: int | None, offer_macro: bool, full: str = "") -> None:
        """Result view. ``full``: the whole answer, shown when the user clicks the island (expand);
        a double click emits ``open_history(record_id)``."""
        self._done_text = short
        self._done_full = full or ""
        self._record_id = record_id
        self._offer_macro = bool(offer_macro)
        self._done_expanded = False
        self._dbl_consumed = False
        self._click.stop()
        self._full_view.setPlainText(self._expand_text())
        self._go(IslandState.DONE)
        self._arm_auto_hide(self._cfg.answer_seconds)

    @property
    def expanded(self) -> bool:
        """True while the DONE view shows the full answer."""
        return self._state is IslandState.DONE and self._done_expanded

    def set_expanded(self, on: bool) -> None:
        """Expand / collapse the DONE view (click, the "Згорнути" link, Esc). Expanded suspends the
        auto-hide timer; collapsing restarts it."""
        on = bool(on) and self._can_expand()
        if self._state is not IslandState.DONE or on == self._done_expanded:
            return
        self._done_expanded = on
        self._click.stop()
        if on:
            self._auto.stop()
            self._auto_deadline = None
        self._go(IslandState.DONE, morph=True)
        if not on:
            self._arm_auto_hide(self._cfg.answer_seconds)

    def set_error(self, text: str, stopped: bool = False) -> None:
        self._error_text = text
        self._stopped = bool(stopped)
        self._go(IslandState.ERROR)
        self._arm_auto_hide(self._cfg.answer_seconds)

    def hide_animated(self) -> None:
        """Fade out with a slight slide up, then hide."""
        if self._state is IslandState.HIDDEN and (self._fading_from is not None or not self.isVisible()):
            return
        had_focus = self._focus
        self._fading_from = self._state
        self._state = IslandState.HIDDEN
        self._auto.stop()
        self._auto_deadline = None
        self._click.stop()
        self._tick.stop()
        self._loop.stop()
        if had_focus:
            self._restore_foreground()
        if not self.isVisible():
            self._finish_hide()
            return
        self._start_tween(rect_to=self.geometry().translated(0, -anim.HIDE_SLIDE_PX), opacity_to=0.0,
                          crossfade=False, ms=anim.duration(anim.HIDE_MS), hide_at_end=True)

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

    def _expanded_max_h(self) -> int:
        return max(self._max_h(), EXPANDED_MAX_H)

    def _limit_h(self, state: IslandState) -> int:
        return self._expanded_max_h() if state is IslandState.DONE and self._done_expanded else self._max_h()

    def _expand_text(self) -> str:
        return (self._done_full or self._done_text).strip()

    def _can_expand(self) -> bool:
        """Only when expanding shows more: a longer full answer, or a short one cut to two lines."""
        full = self._done_full.strip()
        return bool(full and full != self._done_text.strip()) or self._done_truncated

    def _mascot_mood(self, state: IslandState) -> str:
        if state is IslandState.RUNNING:
            thinking = self._step in (t("island.thinking"), t("step.thinking"))
            return "thinking" if thinking else "working"
        return {IslandState.PAUSED: "paused", IslandState.DONE: "done",
                IslandState.ERROR: "error"}.get(state, "idle")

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
        lay.size = QSize(min(lay.size.width(), self._max_w()),
                         min(lay.size.height(), self._limit_h(state)))
        lay.radius = min(lay.radius, lay.size.height() / 2)
        return lay

    def _icon_rect(self, h: int, top: int | None = None, size: int = ICON) -> QRect:
        y = (h - size) // 2 if top is None else top
        return QRect(PAD_X, y, size, size)

    def _text_column(self, w: int, icon: int = ICON) -> tuple[int, int]:
        x0 = PAD_X + icon + GAP
        return x0, w - x0 - PAD_X

    def _elide(self, text: str, fm: QFontMetrics, width: int) -> str:
        return fm.elidedText(text, Qt.TextElideMode.ElideRight, max(0, width))

    def _build_input(self, state: IslandState) -> _Layout:
        w, h = self._max_w(), min(INPUT_H, self._max_h())
        x0 = PAD_X + ICON + GAP - 2
        view = _View(state, "input", self._icon_rect(h))
        edit_rect = QRect(x0, (h - EDIT_H) // 2, w - x0 - PAD_X, EDIT_H)
        return _Layout(QSize(w, h), INPUT_RADIUS, view, [(self._edit, edit_rect)])

    def _build_running(self, state: IslandState) -> _Layout:
        """Row 1: the current step (elided at the right). Row 2: model pill + elapsed timer, both in
        the small font on one shared row rect so their baselines match."""
        w = min(RUNNING_W, self._max_w())
        x0, text_w = self._text_column(w, MASCOT)
        row2_h = max(self._fm_small.lineSpacing(), self._fm_small.height() + 4)
        content = self._lh + 2 + row2_h
        h = max(COMPACT_H, content + 2 * PAD_Y_COMPACT)
        top = (min(h, self._max_h()) - content) // 2
        view = _View(state, "mascot", self._icon_rect(min(h, self._max_h()), size=MASCOT),
                     mood=self._mascot_mood(state))
        step = self._elide(self._step or t("island.state.running"), self._fm_main, text_w)
        view.texts.append(_Text(QRect(x0, top, text_w, self._lh), step, self._f_main, TEXT))
        y2 = top + self._lh + 2
        x = x0
        if self._model:
            pill_w = min(self._fm_small.horizontalAdvance(self._model) + 2 * PILL_PAD_X, text_w // 2)
            label = self._elide(self._model, self._fm_small, pill_w - 2 * PILL_PAD_X)
            view.texts.append(_Text(QRect(x, y2, pill_w, row2_h), label, self._f_small, TEXT_MUTED,
                                    Qt.AlignmentFlag.AlignCenter, pill=True))
            x += pill_w + BTN_GAP
        timer_w = max(0, min(x0 + text_w - x, self._fm_small.horizontalAdvance("000:00") + 4))
        view.texts.append(_Text(QRect(x, y2, timer_w, row2_h), "", self._f_small, TEXT_MUTED,
                                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, "timer"))
        return _Layout(QSize(w, h), ISLAND_RADIUS, view)

    def _build_question(self, state: IslandState) -> _Layout:
        w = self._max_w()
        x0, iw = self._text_column(w)
        rows = int(bool(self._options)) + int(self._allow_text)
        # a low max height cannot hold option buttons AND the answer field on separate rows:
        # then they share one row (options left, answer + send right)
        one_row = rows == 2 and 2 * PAD_Y + self._lh + 2 * (BTN_H + ROW_GAP) > self._max_h()
        if one_row:
            rows = 1
        fixed = 2 * PAD_Y + rows * (BTN_H + ROW_GAP)
        max_lines = max(1, min(QUESTION_MAX_LINES, (self._max_h() - fixed) // self._lh))
        lines = wrap_elide(self._question, self._f_main, iw, max_lines) or [""]
        view = _View(state, "question", self._icon_rect(self._lh, PAD_Y + (self._lh - ICON) // 2))
        y = PAD_Y
        for line in lines:
            view.texts.append(_Text(QRect(x0, y, iw, self._lh), line, self._f_main, TEXT))
            y += self._lh
        controls: list[tuple[QWidget, QRect]] = []
        send_w = self._btn_send.sizeHint().width()
        if self._options:
            y += ROW_GAP
            self._ensure_option_buttons(len(self._options))
            n = len(self._options)
            hints = [b.sizeHint().width() for b in self._option_btns[:n]]
            if one_row:
                answer_min = min(140, iw // 3)
                avail = iw - send_w - answer_min - BTN_GAP * (n + 1)
                widths = hints if sum(hints) <= avail else [max(1, avail // n)] * n
            else:
                avail = iw - BTN_GAP * (n - 1)
                widths = hints if sum(hints) <= avail else [max(40, avail // n)] * n
            x = x0
            for btn, bw in zip(self._option_btns[:n], widths, strict=True):
                controls.append((btn, QRect(x, y, bw, BTN_H)))
                x += bw + BTN_GAP
            if one_row:
                controls.append((self._answer, QRect(x, y, x0 + iw - send_w - BTN_GAP - x, BTN_H)))
                controls.append((self._btn_send, QRect(x0 + iw - send_w, y, send_w, BTN_H)))
            y += BTN_H
        if self._allow_text and not one_row:
            y += ROW_GAP
            controls.append((self._answer, QRect(x0, y, iw - send_w - BTN_GAP, BTN_H)))
            controls.append((self._btn_send, QRect(x0 + iw - send_w, y, send_w, BTN_H)))
            y += BTN_H
        h = y + PAD_Y
        return _Layout(QSize(w, h), ISLAND_RADIUS, view, controls)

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
        return _Layout(QSize(w, h), ISLAND_RADIUS, view, controls)

    def _build_paused(self, state: IslandState) -> _Layout:
        w, h = self._max_w(), min(PAUSED_H, self._max_h())
        x0 = PAD_X + MASCOT + GAP
        res_w, can_w = self._btn_resume.sizeHint().width(), self._btn_cancel.sizeHint().width()
        right = w - PAD_X
        full_title = self._pause_title or t("island.user_interrupted")
        small_h = self._fm_small.lineSpacing() if self._pause_countdown else 0
        # Compact: text and buttons on one row. When the title does not fit there but a second row fits
        # the max height, the buttons go under the text (right aligned) instead of eliding the title.
        stacked_h = 2 * PAD_Y + self._lh + small_h + ROW_GAP + BTN_H
        one_row_text_w = right - x0 - GAP - BTN_GAP - res_w - can_w
        if (self._fm_title.horizontalAdvance(full_title) > one_row_text_w
                and stacked_h <= self._max_h()):
            h = stacked_h
            text_w = right - x0
            if res_w + can_w > text_w - BTN_GAP:     # very narrow: shrink the buttons to the column
                res_w = max(1, (text_w - BTN_GAP) * res_w // (res_w + can_w))
                can_w = max(1, text_w - BTN_GAP - res_w)
            by = PAD_Y + self._lh + small_h + ROW_GAP
            controls: list[tuple[QWidget, QRect]] = [
                (self._btn_cancel, QRect(right - can_w, by, can_w, BTN_H)),
                (self._btn_resume, QRect(right - can_w - BTN_GAP - res_w, by, res_w, BTN_H)),
            ]
            top = PAD_Y
            view = _View(state, "mascot", self._icon_rect(self._lh, max(4, PAD_Y + (self._lh - MASCOT) // 2),
                                                          MASCOT), mood="paused")
            title = self._elide(full_title, self._fm_title, text_w)
            view.texts.append(_Text(QRect(x0, top, text_w, self._lh), title, self._f_title, TEXT))
            if self._pause_countdown:
                view.texts.append(_Text(QRect(x0, top + self._lh, text_w, small_h), "", self._f_small,
                                        TEXT_MUTED, key="countdown"))
            return _Layout(QSize(w, h), ISLAND_RADIUS, view, controls)
        min_text = min(100, (right - x0) // 3)
        avail = right - x0 - GAP - BTN_GAP - min_text
        if res_w + can_w > avail:       # narrow island: the buttons shrink (labels elide), text keeps room
            res_w = max(1, avail * res_w // (res_w + can_w))
            can_w = max(1, avail - res_w)
        by = (h - BTN_H) // 2
        controls = [
            (self._btn_cancel, QRect(right - can_w, by, can_w, BTN_H)),
            (self._btn_resume, QRect(right - can_w - BTN_GAP - res_w, by, res_w, BTN_H)),
        ]
        text_w = max(0, right - can_w - BTN_GAP - res_w - GAP - x0)
        top = (h - self._lh - small_h) // 2
        view = _View(state, "mascot", self._icon_rect(h, size=MASCOT), mood="paused")
        title = self._elide(full_title, self._fm_title, text_w)
        view.texts.append(_Text(QRect(x0, top, text_w, self._lh), title, self._f_title, TEXT))
        if self._pause_countdown:
            view.texts.append(_Text(QRect(x0, top + self._lh, text_w, small_h), "", self._f_small,
                                    TEXT_MUTED, key="countdown"))
        return _Layout(QSize(w, h), ISLAND_RADIUS, view, controls)

    def _build_done(self, state: IslandState) -> _Layout:
        if state is IslandState.DONE and self._done_expanded:
            return self._build_expanded(state)
        w = self._max_w()
        x0, iw = self._text_column(w, MASCOT)
        controls: list[tuple[QWidget, QRect]] = []
        macro = state is IslandState.DONE and self._offer_macro
        macro_w = min(self._btn_macro.sizeHint().width(), iw // 2) if macro else 0
        text_w = iw - (macro_w + GAP if macro else 0)
        if state is IslandState.DONE:
            text = self._done_text or t("island.state.done")
        else:
            default = t("island.state.stopped") if self._stopped else t("island.state.error")
            text = self._error_text or default
        lines = wrap_elide(text, self._f_main, text_w, DONE_MAX_LINES) or [""]
        if state is IslandState.DONE:
            self._done_truncated = (len(wrap_lines(text, self._f_main, text_w)) > DONE_MAX_LINES
                                    or (lines[-1].endswith(_ELLIPSIS) and not text.endswith(_ELLIPSIS)))
        h = max(COMPACT_H, 2 * PAD_Y + len(lines) * self._lh)
        view = _View(state, "mascot", self._icon_rect(h, size=MASCOT), mood=self._mascot_mood(state))
        y = (h - len(lines) * self._lh) // 2
        for line in lines:
            view.texts.append(_Text(QRect(x0, y, text_w, self._lh), line, self._f_main, TEXT))
            y += self._lh
        if macro:
            controls.append((self._btn_macro, QRect(x0 + iw - macro_w, (h - BTN_H) // 2, macro_w, BTN_H)))
        return _Layout(QSize(w, h), ISLAND_RADIUS, view, controls)

    def _build_expanded(self, state: IslandState) -> _Layout:
        """Full answer: a scrollable, selectable text view (height up to ``_expanded_max_h()``), then a
        row with the "Згорнути" link and, when offered, "Зберегти як макрос"."""
        w = self._max_w()
        x0, iw = self._text_column(w, MASCOT)
        bottom = ROW_GAP + BTN_H
        avail = max(self._lh, self._expanded_max_h() - 2 * PAD_Y - bottom)
        doc = self._full_view.document()
        doc.setTextWidth(iw)
        doc_h = math.ceil(doc.size().height())
        if doc_h > avail:                    # the scroll bar takes width: measure the wrapped text again
            doc.setTextWidth(max(1, iw - 8))
            doc_h = math.ceil(doc.size().height())
        body_h = max(min(doc_h, avail), MASCOT, self._lh)
        h = 2 * PAD_Y + body_h + bottom
        view = _View(state, "mascot", self._icon_rect(h, top=PAD_Y, size=MASCOT), mood="done")
        controls: list[tuple[QWidget, QRect]] = [(self._full_view, QRect(x0, PAD_Y, iw, body_h))]
        by = PAD_Y + body_h + ROW_GAP
        macro_w = 0
        if self._offer_macro:
            macro_w = min(self._btn_macro.sizeHint().width(), iw // 2)
            controls.append((self._btn_macro, QRect(x0 + iw - macro_w, by, macro_w, BTN_H)))
        self._btn_toggle.setText(t("island.show_less"))
        tw = min(self._btn_toggle.sizeHint().width(), iw - macro_w - (BTN_GAP if macro_w else 0))
        controls.append((self._btn_toggle, QRect(x0 - 6, by, max(0, tw), BTN_H)))
        return _Layout(QSize(w, h), ISLAND_RADIUS, view, controls)

    # ====================================================================================== transitions

    def _target_rect(self, size: QSize) -> QRect:
        if self._anchor is None:
            self._anchor = self._compute_anchor(self._win32_foreground() if self._native else 0)
        return QRect(self._anchor.x() - size.width() // 2, self._anchor.y(), size.width(), size.height())

    def _go(self, state: IslandState, morph: bool = False) -> None:
        """Lay out ``state`` and animate to it (morph from the current look, or appear). ``morph``:
        same state, new shape (expand / collapse): spring + content cross-fade like a state change."""
        shown_kind = self._shown_view.kind
        appearing = not self.isVisible() or self._fading_from is not None
        self._fading_from = None
        self._auto_fade = False
        self._state = state
        self._static = anim.reduce_motion()
        if state not in (IslandState.DONE, IslandState.ERROR):
            self._auto.stop()
            self._auto_deadline = None
        if state is not IslandState.DONE:
            self._done_expanded = False
            self._click.stop()
        lay = self._build(state)
        self._layout = lay
        target = self._target_rect(lay.size)
        clickable = state is IslandState.DONE and (self._record_id is not None or self._can_expand())
        self.setCursor(Qt.CursorShape.PointingHandCursor if clickable else Qt.CursorShape.ArrowCursor)
        for w, _ in lay.controls:
            w.setEnabled(True)
        if not self.isVisible():
            start = QRect(0, 0, max(1, round(target.width() * APPEAR_SCALE_W)),
                          max(1, round(target.height() * APPEAR_SCALE_H)))
            start.moveTo(target.x() + (target.width() - start.width()) // 2, target.y())
            self._radius = lay.radius
            self._content_opacity = 1.0
            self._apply_view(lay)
            self.setWindowOpacity(0.0)
            self.setGeometry(start)
            self.show()
            self._start_tween(rect_to=target, opacity_to=1.0, crossfade=False,
                              ms=anim.duration(anim.MORPH_MS), spring=True, fade_fast=True)
        else:
            crossfade = shown_kind is not state or morph
            if not crossfade:
                self._apply_view(lay)
            if (crossfade or appearing or self._tween.running or target != self.geometry()
                    or self.windowOpacity() < 1.0):
                big = crossfade or appearing
                self._start_tween(rect_to=target, opacity_to=1.0, crossfade=crossfade,
                                  ms=anim.duration(anim.MORPH_MS if big else anim.STATE_MS), spring=big)
            else:
                self._radius = lay.radius
        self._update_motion()
        self._update_rects()

    def _apply_view(self, lay: _Layout) -> None:
        """Show exactly the controls of ``lay`` (explicitly: see the module docstring) and its painting."""
        prev_kind = self._shown_view.kind
        self._shown_view = lay.view
        wanted = {id(w) for w, _ in lay.controls}
        for w in self._all_controls:
            if id(w) not in wanted and not w.isHidden():
                w.hide()
        for w, r in lay.controls:
            if w.geometry() != r:
                w.setGeometry(r)
            if w.isHidden():
                w.show()
        self._visible_controls = [w for w, _ in lay.controls]
        kind = lay.view.kind
        if kind is IslandState.INPUT:
            self._edit.setFocus(Qt.FocusReason.OtherFocusReason)   # effective once the window is active
        if lay.view.icon == "mascot":
            self._mascot.set_mood(lay.view.mood, time.monotonic())  # starts done / error reactions
            if self._loop_wanted():
                self._loop.start()
        if kind is not prev_kind:
            if kind in (IslandState.DONE, IslandState.ERROR):
                self._icon_scale = ICON_POP_FROM
                self._pop.start(anim.duration(anim.STATE_MS))
            else:
                self._pop.stop()
                self._icon_scale = 1.0
        self.update()

    def _start_tween(self, *, rect_to: QRect, opacity_to: float, crossfade: bool, ms: int,
                     hide_at_end: bool = False, spring: bool = False, fade_fast: bool = False) -> None:
        """One tween drives geometry (spring or ease-out), window opacity and the content fade.

        ``crossfade``: old content fades out, the view swaps, new content fades in (over
        ``theme.ANIM_STATE_MS``, faster than the geometry). A cross-fade continues from the current
        content opacity, so an interrupted transition never flashes. ``hide_at_end``: freeze the content
        and hide the window when done.
        """
        self._tween.stop()
        o = self._content_opacity
        fade_in_only = not crossfade and not hide_at_end and o < 0.999
        if crossfade:
            cf_from, swapped = anim.crossfade_start(o), False
        elif fade_in_only:
            cf_from, swapped = 0.5 + o / 2.0, True     # new content still fading in: keep going
        else:
            cf_from, swapped = 1.0, True
        if not hide_at_end:
            self._clear_effect()
            if not (crossfade or fade_in_only):
                self._content_opacity = 1.0
        self._tw = {
            "rect_from": QRect(self.geometry()), "rect_to": QRect(rect_to),
            "r_from": self._radius, "r_to": self._layout.radius if self._layout else self._radius,
            "op_from": self.windowOpacity(), "op_to": opacity_to,
            "op_ratio": 2.0 if fade_fast else 1.0,
            "fade": crossfade or fade_in_only, "cf_from": cf_from,
            "cf_ratio": max(1.0, ms / anim.STATE_MS) if anim.STATE_MS > 0 else 1.0,
            "swapped": swapped, "hide": hide_at_end, "spring": spring,
        }
        has_children = bool(self._visible_controls) or bool(self._layout and self._layout.controls)
        if (crossfade or fade_in_only) and ms > 0 and has_children:
            self._effect = QGraphicsOpacityEffect(self._body)
            self._effect.setOpacity(o)
            self._body.setGraphicsEffect(self._effect)
        self._tween.start(ms)

    def _interp_rect(self, a: QRect, b: QRect, g: float) -> QRect:
        """Size follows the (possibly overshooting) curve, capped at the configured maximum; the
        horizontal centre and the top edge never overshoot, so the shape stays anchored."""
        gc = anim.clamp01(g)
        w = min(self._max_w(), max(1, round(anim.lerp(a.width(), b.width(), g))))
        cap_h = max(self._max_h(), a.height(), b.height())     # expanded answers may be taller
        h = min(cap_h, max(1, round(anim.lerp(a.height(), b.height(), g))))
        cx = anim.lerp(a.x() + a.width() / 2.0, b.x() + b.width() / 2.0, gc)
        top = anim.lerp(a.y(), b.y(), gc)
        return QRect(round(cx - w / 2.0), round(top), w, h)

    def _on_tween_step(self, tv: float) -> None:
        tw = self._tw
        if not tw:
            return
        g = anim.spring(tv) if tw["spring"] else anim.ease_out(tv)
        rect = tw["rect_to"] if tv >= 1.0 else self._interp_rect(tw["rect_from"], tw["rect_to"], g)
        if rect != self.geometry():
            self.setGeometry(rect)
        self._radius = anim.lerp(tw["r_from"], tw["r_to"], anim.clamp01(g))
        op = anim.lerp(tw["op_from"], tw["op_to"], anim.ease_out(min(1.0, tv * tw["op_ratio"])))
        if abs(op - self.windowOpacity()) > 1e-3 or tv >= 1.0:
            self.setWindowOpacity(anim.clamp01(op))
        if tw["fade"]:
            ct = tw["cf_from"] + (1.0 - tw["cf_from"]) * min(1.0, tv * tw["cf_ratio"])
            show_new, o = anim.crossfade(ct)
            if show_new and not tw["swapped"] and self._layout is not None:
                tw["swapped"] = True
                self._apply_view(self._layout)
            self._content_opacity = o
            if self._effect is not None:
                self._effect.setOpacity(o)
        self.update()

    def _on_tween_done(self) -> None:
        tw, self._tw = self._tw, {}
        if tw and tw.get("hide"):
            self._finish_hide()
            return
        self._clear_effect()
        self._content_opacity = 1.0
        if self._layout is not None:
            if self._shown_view is not self._layout.view:   # invariant: the end state shows the layout
                self._apply_view(self._layout)
            self._radius = self._layout.radius
        self.update()

    def _clear_effect(self) -> None:
        if self._effect is not None:
            self._body.setGraphicsEffect(None)   # deletes the effect
            self._effect = None

    def _finish_hide(self) -> None:
        self._tween.stop()
        self._tw = {}
        self._pop.stop()
        self._icon_scale = 1.0
        self._loop.stop()
        self._tick.stop()
        self._fading_from = None
        self._auto_fade = False
        self._state = IslandState.HIDDEN
        self._done_expanded = False
        self._click.stop()
        self._focus = False
        self.hide()
        self._clear_effect()
        self._content_opacity = 1.0
        for w in self._all_controls:       # reset explicitly: nothing may survive into the next show
            if not w.isHidden():
                w.hide()
        self._visible_controls = []
        self._shown_view = _View(IslandState.HIDDEN)
        self._layout = None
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
        if self._layout is not None and self._shown_view is not self._layout.view:
            self._apply_view(self._layout)
        self._content_opacity = 1.0
        target = self._target_rect(self._layout.size) if self._layout is not None else self.geometry()
        self._start_tween(rect_to=target, opacity_to=1.0, crossfade=False,
                          ms=anim.duration(anim.STATE_MS))
        self._update_motion()
        self._update_rects()

    # ================================================================================ timers / motion

    def _loop_wanted(self) -> bool:
        """The frame clock runs only while something moves: the mascot (running; the short done /
        error reaction; an animated user mascot) or the draining pause ring."""
        if not self.isVisible() or self._static:
            return False
        if self._state is IslandState.PAUSED:
            return self._pause_countdown and self._pause_deadline > self._clock()
        if self._state in (IslandState.RUNNING, IslandState.DONE, IslandState.ERROR):
            return self._mascot.animating(time.monotonic())
        return False

    def _update_motion(self) -> None:
        if self._loop_wanted():
            self._loop.start()
        else:
            self._loop.stop()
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
            left = self._pause_seconds_shown(self._clock())
            if left <= 0:
                self._tick.stop()
                self._update_dynamic("countdown")
                self._update_icon()
                return
            ms = int((left - math.floor(left)) * 1000) or 1000
        else:
            self._tick.stop()
            return
        self._tick.start(max(15, ms + 5))

    def _on_tick(self) -> None:
        if self._state is IslandState.RUNNING:
            self._update_dynamic("timer")
        else:
            self._update_dynamic("countdown")
            if not self._loop.running:
                self._update_icon()          # reduce motion: the ring steps once a second
        self._arm_tick()

    def _update_dynamic(self, key: str) -> None:
        for item in self._shown_view.texts:
            if item.key == key:
                self.update(item.rect)

    def _update_icon(self) -> None:
        r = self._shown_view.icon_rect
        if not r.isNull():
            self.update(r.adjusted(-6, -6, 6, 6))

    def _on_loop_frame(self) -> None:
        if self._shown_view.icon == "mascot":
            self._update_icon()
        if self._state is IslandState.PAUSED and self._ring_t0 is not None:
            self._update_dynamic("countdown")   # the text follows the ring while it eases back up
        if not self._loop_wanted():          # reaction finished / countdown over: final still frame
            self._loop.stop()
            self._update_icon()

    def _on_pop_step(self, tv: float) -> None:
        self._icon_scale = anim.lerp(ICON_POP_FROM, 1.0, anim.pop(tv))
        self._update_icon()

    def _ring_value(self, now: float) -> float:
        """The pause ring on screen at ``now``: the deadline's fraction, or, right after the deadline
        was extended, an ease from the value that was shown then towards it (never a jump)."""
        target = anim.clamp01((self._pause_deadline - now) / self._pause_total)
        t0 = self._ring_t0
        if t0 is None:
            return target
        k = (now - t0) / RING_CATCHUP_S
        if k >= 1.0 or k < 0.0:
            self._ring_t0 = None
            return target
        return anim.clamp01(anim.lerp(self._ring_from, target, anim.ease_out(k)))

    def _pause_fraction(self) -> float:
        return self._ring_value(self._clock())

    def _pause_seconds_shown(self, now: float) -> float:
        """Seconds the countdown text stands for: derived from the shown ring, so the two always agree."""
        return self._ring_value(now) * self._pause_total

    def _dynamic_text(self, key: str) -> str:
        if key == "timer":
            return format_elapsed(time.monotonic() - self._started) if self._started is not None else ""
        if key == "countdown":
            return t("island.countdown", seconds=countdown_seconds(self._pause_seconds_shown(self._clock())))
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
        if self._hovered or self.expanded:
            return            # re-armed on leave / on collapse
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

    def mousePressEvent(self, event: QMouseEvent) -> None:
        self._dbl_consumed = False     # a plain press starts a new click (the 2nd press of a pair is a
        super().mousePressEvent(event)  # MouseButtonDblClick event instead)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        """DONE: a single click on the body (not on a button / the text view, those take their own
        clicks) toggles the full answer after the double-click interval; a double click cancels it."""
        if (event.button() == Qt.MouseButton.LeftButton and self._state is IslandState.DONE
                and self.rect().contains(event.position().toPoint())):
            if self._dbl_consumed:
                self._dbl_consumed = False
            elif self._can_expand() or self._done_expanded:
                self._click.start(max(1, QGuiApplication.styleHints().mouseDoubleClickInterval()))
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._state is IslandState.DONE:
            self._click.stop()                      # no expand for the first click of the pair
            self._dbl_consumed = True
            rid = self._record_id
            if rid is not None:
                self.open_history.emit(int(rid))
                self.hide_animated()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def _on_single_click(self) -> None:
        if self._state is IslandState.DONE:
            self.set_expanded(not self._done_expanded)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape and self._state is IslandState.INPUT:
            self._dismiss()
            return
        if event.key() == Qt.Key.Key_Escape and self.expanded:
            self.set_expanded(False)
            return
        super().keyPressEvent(event)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        et = event.type()
        if obj is self._edit and et == QEvent.Type.KeyPress:
            return self._input_key(event)  # type: ignore[arg-type]
        if (obj is self._full_view and et == QEvent.Type.KeyPress
                and event.key() == Qt.Key.Key_Escape and self.expanded):  # type: ignore[attr-defined]
            self.set_expanded(False)
            return True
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
            if self._shown_view.kind is IslandState.INPUT:
                self.update()                 # focus ring on the edge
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
        self._loop.stop()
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
        self._edit.setCursorPosition(0)    # the fading-out prompt shows its start, never its clipped tail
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
        elif self._state is IslandState.DONE:
            self.set_expanded(False)            # the link reads "Згорнути" in the expanded answer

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
        ring = self._shown_view.kind is IslandState.INPUT and self._focus
        p.strokePath(path, self._focus_pen if ring else self._edge_pen)
        p.setOpacity(self._content_opacity)
        self._paint_view(p, self._shown_view, event.rect())
        p.end()

    def _paint_view(self, p: QPainter, view: _View, dirty: QRect | None = None) -> None:
        """``dirty``: only items intersecting it are drawn (pulse frames repaint just the icon)."""
        if dirty is None or dirty.intersects(view.icon_rect.adjusted(-6, -6, 6, 6)):
            if view.icon == "mascot":
                self._paint_mascot(p, view)
            else:
                self._paint_icon(p, view.icon, view.icon_rect)
        for item in view.texts:
            if dirty is not None and not dirty.intersects(item.rect):
                continue
            if item.key:          # changes at most once a second: elide at paint time
                text = QFontMetrics(item.font).elidedText(self._dynamic_text(item.key),
                                                          Qt.TextElideMode.ElideRight, item.rect.width())
            else:
                text = item.text
            if not text:
                continue
            if item.pill:
                pr = QRectF(item.rect).adjusted(0.5, 0.5, -0.5, -0.5)
                p.setPen(self._pill_pen)
                p.setBrush(self._pill_brush)
                p.drawRoundedRect(pr, pr.height() / 2, pr.height() / 2)
            p.setFont(item.font)
            p.setPen(item.color)
            p.drawText(item.rect, int(item.align), text)

    def _paint_mascot(self, p: QPainter, view: _View) -> None:
        """The mascot in its view's mood; the done / error pop-in scales it; the paused countdown is the
        ring around it. Reduce motion: the settled still pose."""
        rect = QRectF(view.icon_rect)
        if rect.isEmpty():
            return
        p.save()
        if view.mood in ("done", "error") and self._icon_scale != 1.0:
            c = rect.center()
            p.translate(c)
            p.scale(self._icon_scale, self._icon_scale)
            p.translate(-c)
        ring = None
        if view.mood == "paused" and self._pause_countdown:
            ring = self._pause_fraction()
        self._mascot.paint(p, rect, time.monotonic(), view.mood, still=self._static, ring=ring)
        p.restore()

    def _paint_icon(self, p: QPainter, icon: str, rect: QRect) -> None:
        if not icon or rect.isNull():
            return
        rf = QRectF(rect).adjusted(1, 1, -1, -1)
        c = rf.center()
        b = self._status_brushes
        p.save()
        if icon == "input":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(self._halo_brush)
            p.drawEllipse(c, 7.5, 7.5)
            p.setBrush(b["accent"])
            p.drawEllipse(c, 4.0, 4.0)
        elif icon == "confirm":
            tri = QPainterPath()
            tri.moveTo(c.x(), rf.top() + 1.5)
            tri.lineTo(rf.right() - 0.5, rf.bottom() - 1.5)
            tri.lineTo(rf.left() + 0.5, rf.bottom() - 1.5)
            tri.closeSubpath()
            p.setPen(self._tri_pen)              # round joins soften the corners
            p.setBrush(b["warning"])
            p.drawPath(tri)
            p.setPen(self._glyph_pen)
            p.drawLine(QPointF(c.x(), c.y() - 2.0), QPointF(c.x(), c.y() + 2.0))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(b["on"])
            p.drawEllipse(QPointF(c.x(), c.y() + 5.0), 1.2, 1.2)
        elif icon == "question":
            p.setPen(self._question_pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(rf.adjusted(1, 1, -1, -1))
            p.setPen(ACCENT)
            p.setFont(self._f_glyph)
            p.drawText(rf, int(Qt.AlignmentFlag.AlignCenter), "?")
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
