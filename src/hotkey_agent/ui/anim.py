"""Small animation helpers for the island (Qt animation framework, no busy timers).

* :class:`Tween` drives a LINEAR progress value 0..1 through ``QVariantAnimation`` (Qt's unified
  animation timer, ~60 fps, active only while an animation runs); callers shape it with :func:`spring`,
  :func:`ease_out` or :func:`pop` so one tween can drive several curves (geometry spring, content fade).
* :class:`Loop` is a repeating phase 0..1 (running indicator pulse, smooth pause countdown ring); it
  runs only while started.
* :class:`Blend` animates one scalar toward a target (button hover / press colour transitions).
* :func:`duration` maps a nominal duration to 0 when Windows "Show animations" is off
  (``window_style.reduce_motion_enabled()``); a 0 ms tween / blend applies its end state synchronously.

Durations come from :mod:`hotkey_agent.ui.theme`.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable

from PySide6.QtCore import QEasingCurve, QObject, QRect, QVariantAnimation
from PySide6.QtGui import QColor

from hotkey_agent.ui import theme

log = logging.getLogger(__name__)

MORPH_MS = theme.ANIM_MORPH_MS     # input box -> island geometry morph, appearing
STATE_MS = theme.ANIM_STATE_MS     # content cross-fade between states, icon pop-in
HIDE_MS = theme.ANIM_HIDE_MS       # fade + slide up
BUTTON_MS = theme.ANIM_BUTTON_MS   # hover / press colour transitions
PULSE_MS = theme.ANIM_PULSE_MS     # running indicator period
FADE_IN_MS = MORPH_MS              # first appearance (kept name)
FADE_OUT_MS = HIDE_MS              # hide_animated (kept name)

SPRING_OVERSHOOT = 0.9             # OutBack overshoot: ~2 % past the target, a slight spring
HIDE_SLIDE_PX = 8                  # hide: slide up by this many logical px while fading

_SPRING = QEasingCurve(QEasingCurve.Type.OutBack)
_SPRING.setOvershoot(SPRING_OVERSHOOT)
_POP = QEasingCurve(QEasingCurve.Type.OutBack)   # default overshoot (1.70158): a visible pop
_OUT = QEasingCurve(QEasingCurve.Type.OutCubic)


def reduce_motion() -> bool:
    """True when the user turned animations off in Windows (queried each time, it is cheap)."""
    if sys.platform != "win32":
        return False
    try:
        from hotkey_agent.win32 import window_style
        return bool(window_style.reduce_motion_enabled())
    except Exception:  # a styling query must never break the UI
        log.debug("anim: reduce_motion query failed", exc_info=True)
        return False


def duration(ms: int) -> int:
    """``ms`` or 0 when reduce motion is on."""
    return 0 if reduce_motion() else max(0, int(ms))


def clamp01(t: float) -> float:
    return 0.0 if t < 0.0 else 1.0 if t > 1.0 else t


def spring(t: float) -> float:
    """Slight spring (may exceed 1.0 briefly) for geometry."""
    return _SPRING.valueForProgress(clamp01(t))


def pop(t: float) -> float:
    """Stronger overshoot for small things (icon pop-in)."""
    return _POP.valueForProgress(clamp01(t))


def ease_out(t: float) -> float:
    return _OUT.valueForProgress(clamp01(t))


def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def lerp_rect(a: QRect, b: QRect, t: float) -> QRect:
    return QRect(round(lerp(a.x(), b.x(), t)), round(lerp(a.y(), b.y(), t)),
                 max(1, round(lerp(a.width(), b.width(), t))),
                 max(1, round(lerp(a.height(), b.height(), t))))


def lerp_color(a: QColor, b: QColor, t: float, out: QColor | None = None) -> QColor:
    """Blend two colours (including alpha); writes into ``out`` when given (no allocation)."""
    t = clamp01(t)
    c = out if out is not None else QColor()
    c.setRgbF(lerp(a.redF(), b.redF(), t), lerp(a.greenF(), b.greenF(), t),
              lerp(a.blueF(), b.blueF(), t), lerp(a.alphaF(), b.alphaF(), t))
    return c


def crossfade(t: float) -> tuple[bool, float]:
    """Two-phase cross-fade: ``(show_new, opacity)``; old content fades out in the first half."""
    if t < 0.5:
        return False, max(0.0, 1.0 - 2.0 * t)
    return True, min(1.0, 2.0 * t - 1.0)


def crossfade_start(opacity: float) -> float:
    """Progress at which a new :func:`crossfade` continues smoothly from the current content
    ``opacity`` (content that is half faded out or still fading in fades out from where it is instead
    of jumping back to full opacity first)."""
    return (1.0 - clamp01(opacity)) / 2.0


class Tween(QObject):
    """Progress 0..1 (linear by default). ``on_step(t)`` per frame, ``on_done()`` once at the end.

    ``stop()`` cancels without calling ``on_done``. A duration of 0 calls ``on_step(1.0)`` and
    ``on_done()`` synchronously (reduce motion, hidden window).
    """

    def __init__(self, parent: QObject, on_step: Callable[[float], None],
                 on_done: Callable[[], None] | None = None) -> None:
        super().__init__(parent)
        self._on_step = on_step
        self._on_done = on_done
        self._anim = QVariantAnimation(self)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.valueChanged.connect(self._value)
        self._anim.finished.connect(self._finished)
        self._active = False

    @property
    def running(self) -> bool:
        return self._active

    def start(self, duration_ms: int,
              easing: QEasingCurve.Type = QEasingCurve.Type.Linear) -> None:
        self.stop()
        if duration_ms <= 0:
            self._on_step(1.0)
            if self._on_done is not None:
                self._on_done()
            return
        # Configure while inactive: setDuration()/setEasingCurve() on a finished animation re-emit
        # valueChanged for the old current time (= the END value). Handled while active, that spurious
        # 1.0 used to snap every transition to its end state for one frame before it started.
        self._anim.setDuration(int(duration_ms))
        self._anim.setEasingCurve(easing)
        self._active = True
        self._anim.start()

    def stop(self) -> None:
        self._active = False
        if self._anim.state() != QVariantAnimation.State.Stopped:
            self._anim.stop()

    def finish(self) -> None:
        """Jump to the end state now (calls on_step(1.0) and on_done)."""
        if not self._active:
            return
        self.stop()
        self._on_step(1.0)
        if self._on_done is not None:
            self._on_done()

    def _value(self, value: object) -> None:
        if self._active:
            self._on_step(float(value))  # type: ignore[arg-type]

    def _finished(self) -> None:
        if not self._active:
            return
        self._active = False
        self._on_step(1.0)
        if self._on_done is not None:
            self._on_done()


class Loop(QObject):
    """Repeating phase 0..1 with period ``period_ms``; ``on_frame()`` is called on every frame while
    running. Nothing ticks while it is stopped."""

    def __init__(self, parent: QObject, period_ms: int, on_frame: Callable[[], None]) -> None:
        super().__init__(parent)
        self.phase = 0.0
        self._on_frame = on_frame
        self._anim = QVariantAnimation(self)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.setDuration(max(1, int(period_ms)))
        self._anim.setLoopCount(-1)
        self._anim.valueChanged.connect(self._value)

    @property
    def running(self) -> bool:
        return self._anim.state() == QVariantAnimation.State.Running

    def start(self) -> None:
        if not self.running:
            self.phase = 0.0
            self._anim.start()

    def stop(self) -> None:
        if self._anim.state() != QVariantAnimation.State.Stopped:
            self._anim.stop()
        self.phase = 0.0

    def _value(self, value: object) -> None:
        if not self.running:
            return
        self.phase = float(value)  # type: ignore[arg-type]
        self._on_frame()


class Blend(QObject):
    """A scalar that eases toward a target (``to``); ``on_frame()`` after every change."""

    def __init__(self, parent: QObject, on_frame: Callable[[], None], value: float = 0.0) -> None:
        super().__init__(parent)
        self.value = float(value)
        self.target = float(value)
        self._on_frame = on_frame
        self._anim = QVariantAnimation(self)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.valueChanged.connect(self._value)
        self._anim.finished.connect(self._finished)
        self._active = False

    @property
    def running(self) -> bool:
        return self._active

    def to(self, target: float, ms: int) -> None:
        target = float(target)
        if target == self.target and (self._active or self.value == target):
            return
        self.target = target
        self._active = False
        if self._anim.state() != QVariantAnimation.State.Stopped:
            self._anim.stop()
        if ms <= 0 or self.value == target:
            self.value = target
            self._on_frame()
            return
        self._anim.setStartValue(self.value)
        self._anim.setEndValue(target)
        self._anim.setDuration(int(ms))
        self._active = True
        self._anim.start()

    def set_now(self, value: float) -> None:
        """Jump without animating (e.g. a hidden widget)."""
        self._active = False
        if self._anim.state() != QVariantAnimation.State.Stopped:
            self._anim.stop()
        self.value = self.target = float(value)

    def _value(self, value: object) -> None:
        if not self._active:
            return
        self.value = float(value)  # type: ignore[arg-type]
        self._on_frame()

    def _finished(self) -> None:
        if self._active:
            self._active = False
            self.value = self.target
            self._on_frame()
