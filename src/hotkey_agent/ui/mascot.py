"""The island mascot: an ORIGINAL procedural "spark" character, optionally replaced by user files.

Built-in mascot (default): a warm terracotta (``theme.ACCENT``) spark: a round core with seven soft,
rounded, slightly irregular rays and two cream (``theme.TEXT``) eyes. It is our own drawing (own ray
count, proportions and shapes, no wordmark); it is NOT Anthropic's logo or the Claude Code mascot artwork.

Moods (a tiny state machine: the mood plus the time it started, for one-shot reactions):

* ``working``  gentle breathing, slow ray rotation and wiggle, a blink every ~3-4 s
* ``thinking`` slower motion, the eyes look up and drift sideways
* ``idle``     very calm breathing and blinking
* ``paused``   still, eyes half closed, a WARNING ring around (optionally a draining countdown arc)
* ``done``     a happy double hop with a small twirl, eyes as ``^ ^`` arcs, then still
* ``error``    a short shake, eyes as ``x x``, body tinted toward ERROR, then still

``paint(painter, rect, t, mood)`` is a pure function of time (``t`` in seconds, any monotonic clock), so
it is deterministic and testable; ``animating(t)`` tells the caller whether frames still change (it only
needs a frame timer while that is true). ``still=True`` (Windows "Show animations" off) draws the settled
pose of the mood with no motion and no blinking.

User-supplied mascot (optional override, never shipped in the repo): files in
``%APPDATA%\\hotkey-agent\\mascot`` (``paths.app_dir() / "mascot"``):

* ``<mood>.gif`` / ``<mood>.webp`` (animated) or ``<mood>.apng`` / ``<mood>.png`` (Qt decodes APNG as
  its first frame only: Qt has no APNG animation support; verified ``QMovie.supportedFormats()`` =
  gif, webp, svg on PySide6), or a numbered PNG sequence ``<mood>_000.png``, ``<mood>_001.png`` ...
  played at :data:`SEQUENCE_FPS`;
* ``mascot.*`` (same forms) is used for every mood without its own file;
* anything missing or unreadable falls back to the built-in mascot.

Files are decoded lazily on first use with ``QImageReader`` (the decoder QMovie itself uses, read
frame by frame with ``nextImageDelay()``; no QMovie timers, the island's frame clock picks the frame),
pre-scaled to at most :data:`MAX_EDGE_PX` and cached. A bad file never raises: it is logged by file
NAME only and skipped.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QImageReader, QPainter, QPainterPath, QPen

from hotkey_agent.ui import theme

log = logging.getLogger(__name__)

MOODS = ("working", "thinking", "paused", "done", "error", "idle")
FALLBACK_STEM = "mascot"
ANIMATED_EXTS = ("gif", "webp", "apng", "png")
SEQUENCE_FPS = 16
MAX_FRAMES = 240
MAX_EDGE_PX = 128              # enough for a ~32 px logical box at 300 % scaling
MAX_FILE_BYTES = 16 * 1024 * 1024
DEFAULT_DELAY_MS = 100         # GIF frames with a 0 delay: what browsers do
MIN_DELAY_MS = 20

# ---- built-in spark geometry (fractions of the half size R of the box) --------------------------------
RAY_COUNT = 8
RAY_JITTER_DEG = (0.0, 5.0, -4.0, 3.0, -5.0, 4.0, -3.0, 6.0)     # irregular, hand-drawn feel
RAY_LENGTH = (1.0, 0.82, 0.94, 0.86, 0.98, 0.80, 0.93, 0.85)
RAY_BASE = (0.30, 0.26, 0.29, 0.25, 0.30, 0.26, 0.28, 0.25)      # full width where it leaves the core
RAY_TIP = 0.42                 # tip width as a fraction of the base width (soft, rounded taper)
CORE = 0.54
EYE_RX = 0.17                  # of the core radius
EYE_RY = 0.25
EYE_SPREAD = 0.37
PAUSED_BODY = 0.70             # the body shrinks inside the paused ring

# ---- timing (seconds) -------------------------------------------------------------------------------
BLINK_GRID_S = 3.6             # one blink per grid cell at a pseudo-random offset -> every ~3-4 s
BLINK_S = 0.16
DONE_REACTION_S = 0.8
ERROR_REACTION_S = 0.55
REACTION_S = {"done": DONE_REACTION_S, "error": ERROR_REACTION_S}

_ACCENT = theme.qcolor(theme.ACCENT)
_ACCENT_SOFT = theme.qcolor(theme.ACCENT_SOFT, 110)
_EYES = theme.qcolor(theme.TEXT)
_WARNING = theme.qcolor(theme.WARNING)
_WARNING_TRACK = theme.qcolor(theme.WARNING, 70)
_ERROR = theme.qcolor(theme.ERROR)
_MUTED = theme.qcolor(theme.TEXT_MUTED)


def _mix(a: QColor, b: QColor, k: float) -> QColor:
    c = QColor()
    c.setRgbF(a.redF() + (b.redF() - a.redF()) * k, a.greenF() + (b.greenF() - a.greenF()) * k,
              a.blueF() + (b.blueF() - a.blueF()) * k, a.alphaF() + (b.alphaF() - a.alphaF()) * k)
    return c


_BODY = {
    "paused": _mix(_ACCENT, _MUTED, 0.25),
    "error": _mix(_ACCENT, _ERROR, 0.6),
}


def user_mascot_dir() -> Path | None:
    """``%APPDATA%\\hotkey-agent\\mascot`` (it is never created here; missing -> built-in mascot)."""
    try:
        from hotkey_agent import paths
        return paths.app_dir() / "mascot"
    except Exception:  # the mascot must never break the island
        log.debug("mascot: app dir unavailable", exc_info=True)
        return None


# ============================================================================== user-supplied frames

@dataclass
class Frames:
    """A decoded animation: images plus per-frame delays (ms). One frame = a still image."""

    images: list[QImage]
    delays_ms: list[int]

    @property
    def total_ms(self) -> int:
        return sum(self.delays_ms)

    def index_at(self, elapsed_s: float) -> int:
        if len(self.images) <= 1:
            return 0
        pos = int(max(0.0, elapsed_s) * 1000) % max(1, self.total_ms)
        for i, d in enumerate(self.delays_ms):
            if pos < d:
                return i
            pos -= d
        return len(self.images) - 1


def _prescale(img: QImage) -> QImage:
    img = img.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    if max(img.width(), img.height()) > MAX_EDGE_PX:
        img = img.scaled(MAX_EDGE_PX, MAX_EDGE_PX, Qt.AspectRatioMode.KeepAspectRatio,
                         Qt.TransformationMode.SmoothTransformation)
    return img


def _decode(path: Path) -> Frames | None:
    """All frames of one image file (animated GIF / WebP, or a still image); None when unreadable."""
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            log.warning("mascot: %s is too large, ignored", path.name)
            return None
    except OSError:
        return None
    reader = QImageReader(str(path))
    reader.setDecideFormatFromContent(True)
    images: list[QImage] = []
    delays: list[int] = []
    while len(images) < MAX_FRAMES:
        img = reader.read()
        if img.isNull():
            break
        images.append(_prescale(img))
        d = reader.nextImageDelay()
        delays.append(max(MIN_DELAY_MS, d) if d > 0 else DEFAULT_DELAY_MS)
        if not reader.supportsAnimation() or not reader.canRead():
            break
    if not images:
        log.warning("mascot: cannot read %s, using the built-in mascot", path.name)
        return None
    return Frames(images, delays)


def _decode_sequence(paths: list[Path]) -> Frames | None:
    images: list[QImage] = []
    for p in paths[:MAX_FRAMES]:
        img = QImage(str(p))
        if img.isNull():
            log.warning("mascot: cannot read %s, using the built-in mascot", p.name)
            return None
        images.append(_prescale(img))
    if not images:
        return None
    delay = round(1000 / SEQUENCE_FPS)
    return Frames(images, [delay] * len(images))


class UserMascot:
    """Lazily loads and caches the user's mascot files per mood (with the documented fallbacks)."""

    def __init__(self, directory: Path | Callable[[], Path | None] | None) -> None:
        self._dir_src = directory
        self._dir: Path | None = None
        self._dir_resolved = False
        self._stems: dict[str, Frames | None] = {}

    def directory(self) -> Path | None:
        if not self._dir_resolved:
            self._dir_resolved = True
            src = self._dir_src
            try:
                d = src() if callable(src) else src
            except Exception:
                log.debug("mascot: directory lookup failed", exc_info=True)
                d = None
            self._dir = d if d is not None and d.is_dir() else None
        return self._dir

    def get(self, mood: str) -> Frames | None:
        """Frames for ``mood``: ``<mood>.*`` -> ``mascot.*`` -> None (use the built-in mascot)."""
        if self.directory() is None:
            return None
        frames = self._stem(mood)
        return frames if frames is not None else self._stem(FALLBACK_STEM)

    def _stem(self, stem: str) -> Frames | None:
        if stem not in self._stems:
            try:
                self._stems[stem] = self._load(stem)
            except Exception:  # a broken file must never break the island
                log.warning("mascot: failed to load %s.*", stem, exc_info=True)
                self._stems[stem] = None
        return self._stems[stem]

    def _load(self, stem: str) -> Frames | None:
        d = self.directory()
        if d is None:
            return None
        files = {p.name.lower(): p for p in d.iterdir() if p.is_file()}
        for ext in ANIMATED_EXTS:
            p = files.get(f"{stem}.{ext}")
            if p is not None:
                frames = _decode(p)
                if frames is not None:
                    return frames
        rx = re.compile(rf"^{re.escape(stem)}_(\d+)\.png$")
        seq = sorted(((int(m.group(1)), p) for name, p in files.items() if (m := rx.match(name))),
                     key=lambda x: x[0])
        if seq:
            return _decode_sequence([p for _, p in seq])
        return None


# ===================================================================================== built-in mascot

@dataclass
class _Pose:
    scale: float = 1.0
    rot: float = 0.0           # degrees
    wiggle: float = 0.0        # ray length modulation amplitude
    wiggle_t: float = 0.0
    dx: float = 0.0            # fractions of R
    dy: float = 0.0
    look_x: float = 0.0        # fractions of the core radius
    look_y: float = 0.0
    lid: float = 0.0           # 0 open .. 1 closed
    eyes: str = "open"         # open / happy / cross / half


def _hash01(k: int) -> float:
    v = math.sin(k * 12.9898 + 78.233) * 43758.5453
    return v - math.floor(v)


def blink_amount(t: float) -> float:
    """0 (open) .. 1 (closed): one quick blink per :data:`BLINK_GRID_S` cell at a pseudo-random offset."""
    k = math.floor(t / BLINK_GRID_S)
    start = k * BLINK_GRID_S + 0.4 + (BLINK_GRID_S - 0.4 - BLINK_S) * _hash01(k)
    x = (t - start) / BLINK_S
    return math.sin(math.pi * x) if 0.0 <= x <= 1.0 else 0.0


def _ease_out(x: float) -> float:
    x = min(1.0, max(0.0, x))
    return 1.0 - (1.0 - x) ** 3


class Mascot:
    """The island mascot. GUI thread only (it paints)."""

    def __init__(self, user_dir: Path | Callable[[], Path | None] | None = None) -> None:
        self.mood = "idle"
        self.mood_since = 0.0
        self.user = UserMascot(user_dir)

    # ---- state machine -------------------------------------------------------------------------------
    def set_mood(self, mood: str, now: float) -> None:
        """Switch mood (restarts its one-shot reaction); the same mood again changes nothing."""
        if mood not in MOODS:
            mood = "idle"
        if mood != self.mood:
            self.mood = mood
            self.mood_since = now

    def animating(self, now: float, still: bool = False) -> bool:
        """True while frames still change (the caller runs its frame clock only then)."""
        if still:
            return False
        frames = self.user.get(self.mood)
        if frames is not None:
            return len(frames.images) > 1 and self.mood != "paused"
        if self.mood == "paused":
            return False
        reaction = REACTION_S.get(self.mood)
        if reaction is not None:
            return now - self.mood_since < reaction
        return True

    # ---- painting ------------------------------------------------------------------------------------
    def paint(self, painter: QPainter, rect: QRectF, t: float, mood: str, *, still: bool = False,
              ring: float | None = None) -> None:
        """Draw the mascot for ``mood`` at time ``t`` (s) into ``rect``. ``ring``: paused countdown
        fraction 1..0 (None: just the ring track)."""
        self.set_mood(mood, t)
        rect = QRectF(rect)
        if rect.width() <= 0 or rect.height() <= 0:
            return
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        try:
            body = rect
            if self.mood == "paused":
                self._paint_ring(painter, rect, ring)
                inset = rect.width() * (1.0 - PAUSED_BODY) / 2
                body = rect.adjusted(inset, inset, -inset, -inset)
            frames = self.user.get(self.mood)
            if frames is not None:
                self._paint_frames(painter, body, frames, 0.0 if still else t - self.mood_since)
            else:
                self._paint_spark(painter, body, self._pose(t, still))
        finally:
            painter.restore()

    def _pose(self, t: float, still: bool) -> _Pose:
        mood = self.mood
        age = math.inf if still else t - self.mood_since
        tt = 0.0 if still else t
        blink = 0.0 if still else blink_amount(t)
        two_pi = 2.0 * math.pi
        if mood == "working":
            return _Pose(scale=1.0 + 0.045 * math.sin(two_pi * tt / 2.2), rot=14.0 * tt, wiggle=0.06,
                         wiggle_t=tt, lid=blink)
        if mood == "thinking":
            return _Pose(scale=1.0 + 0.025 * math.sin(two_pi * tt / 3.0), rot=5.0 * tt, wiggle=0.03,
                         wiggle_t=tt, look_x=0.22 * math.sin(two_pi * tt / 2.8), look_y=-0.22,
                         lid=blink)
        if mood == "paused":
            return _Pose(eyes="half")
        if mood == "done":
            k = min(1.0, age / DONE_REACTION_S)
            hop = abs(math.sin(two_pi * k)) * (1.0 - 0.45 * k) if k < 1.0 else 0.0
            return _Pose(scale=1.0 + 0.05 * hop, rot=40.0 * _ease_out(k), dy=-0.2 * hop, eyes="happy")
        if mood == "error":
            k = min(1.0, age / ERROR_REACTION_S)
            shake = math.sin(two_pi * 7.0 * age) * (1.0 - k) if k < 1.0 else 0.0
            return _Pose(dx=0.12 * shake, eyes="cross")
        return _Pose(scale=1.0 + 0.02 * math.sin(two_pi * tt / 3.5), rot=3.0 * tt, lid=blink)   # idle

    def _paint_ring(self, p: QPainter, rect: QRectF, fraction: float | None) -> None:
        w = max(1.5, rect.width() * 0.07)
        r = rect.adjusted(w / 2, w / 2, -w / 2, -w / 2)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(_WARNING_TRACK, w))
        p.drawEllipse(r)
        if fraction is not None and fraction > 0.0:
            p.setPen(QPen(_WARNING, w, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawArc(r, 90 * 16, -round(min(1.0, fraction) * 360 * 16))

    def _paint_frames(self, p: QPainter, rect: QRectF, frames: Frames, elapsed: float) -> None:
        img = frames.images[frames.index_at(elapsed)]
        if img.isNull() or img.width() <= 0 or img.height() <= 0:
            return
        k = min(rect.width() / img.width(), rect.height() / img.height())
        w, h = img.width() * k, img.height() * k
        target = QRectF(rect.center().x() - w / 2, rect.center().y() - h / 2, w, h)
        p.drawImage(target, img)

    def _paint_spark(self, p: QPainter, rect: QRectF, pose: _Pose) -> None:
        big_r = min(rect.width(), rect.height()) / 2.0
        c = QPointF(rect.center().x() + pose.dx * big_r, rect.center().y() + pose.dy * big_r)
        s = big_r * pose.scale
        body = _BODY.get(self.mood, _ACCENT)
        rc = CORE * s
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(body)
        # rays: soft tapered petals with round tips, slightly irregular, gently wiggling
        for i in range(RAY_COUNT):
            ang = math.radians(-90.0 + i * 360.0 / RAY_COUNT + RAY_JITTER_DEG[i] + pose.rot)
            ux, uy = math.cos(ang), math.sin(ang)
            nx, ny = -uy, ux
            base_w = RAY_BASE[i] * s
            tip_r = base_w * RAY_TIP / 2
            wig = 1.0 + pose.wiggle * math.sin(2.0 * math.pi * pose.wiggle_t / 1.6 + i * 0.9)
            reach = max(rc, RAY_LENGTH[i] * s * wig - tip_r)
            b0 = rc * 0.6
            path = QPainterPath()
            path.moveTo(c.x() + ux * b0 + nx * base_w / 2, c.y() + uy * b0 + ny * base_w / 2)
            path.lineTo(c.x() + ux * reach + nx * tip_r, c.y() + uy * reach + ny * tip_r)
            path.lineTo(c.x() + ux * reach - nx * tip_r, c.y() + uy * reach - ny * tip_r)
            path.lineTo(c.x() + ux * b0 - nx * base_w / 2, c.y() + uy * b0 - ny * base_w / 2)
            path.closeSubpath()
            p.drawPath(path)
            p.drawEllipse(QPointF(c.x() + ux * reach, c.y() + uy * reach), tip_r, tip_r)
        p.drawEllipse(c, rc, rc)
        p.setBrush(_ACCENT_SOFT)                                  # soft warm highlight
        p.drawEllipse(QPointF(c.x() - rc * 0.32, c.y() - rc * 0.38), rc * 0.28, rc * 0.18)
        self._paint_eyes(p, c, rc, pose)

    def _paint_eyes(self, p: QPainter, c: QPointF, rc: float, pose: _Pose) -> None:
        rx, ry = max(0.9, EYE_RX * rc), max(1.2, EYE_RY * rc)
        cy = c.y() - 0.04 * rc + pose.look_y * rc
        stroke = max(1.1, 0.13 * rc)
        for side in (-1.0, 1.0):
            ex = c.x() + side * EYE_SPREAD * rc + pose.look_x * rc
            if pose.eyes == "happy":
                path = QPainterPath()
                path.moveTo(ex - rx * 1.35, cy + ry * 0.45)
                path.quadTo(ex, cy - ry * 1.4, ex + rx * 1.35, cy + ry * 0.45)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(_EYES, stroke, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawPath(path)
            elif pose.eyes == "cross":
                d = rx * 1.15
                p.setPen(QPen(_EYES, stroke, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawLine(QPointF(ex - d, cy - d), QPointF(ex + d, cy + d))
                p.drawLine(QPointF(ex - d, cy + d), QPointF(ex + d, cy - d))
            elif pose.eyes == "half":
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(_EYES)
                p.drawChord(QRectF(ex - rx * 1.1, cy - ry * 0.6, rx * 2.2, ry * 1.6), 0, -180 * 16)
            else:
                h = ry * (1.0 - min(1.0, pose.lid))
                if h < ry * 0.2:          # closed: a short lid line
                    p.setPen(QPen(_EYES, stroke * 0.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                    p.drawLine(QPointF(ex - rx, cy), QPointF(ex + rx, cy))
                else:
                    p.setPen(Qt.PenStyle.NoPen)
                    p.setBrush(_EYES)
                    p.drawEllipse(QPointF(ex, cy), rx, h)
