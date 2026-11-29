"""Small animation helpers for the island (Qt animation framework, no busy timers).

* :class:`Tween` drives a progress value 0..1 with an easing curve through ``QVariantAnimation``
  (Qt's unified animation timer, ~60 fps, runs only while an animation is running).
* :class:`Spinner` is a looping angle for the running indicator; it runs only while started.
* :func:`duration` maps a nominal duration to 0 when Windows "Show animations" is off
  (``window_style.reduce_motion_enabled()``); a 0 ms tween applies its end state synchronously.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable

from PySide6.QtCore import QEasingCurve, QObject, QRect, QVariantAnimation

log = logging.getLogger(__name__)

MORPH_MS = 280        # input box -> island, state -> state
FADE_IN_MS = 180      # first appearance
FADE_OUT_MS = 260     # hide_animated
SPIN_MS = 1000        # one indicator revolution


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


def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def lerp_rect(a: QRect, b: QRect, t: float) -> QRect:
    return QRect(round(lerp(a.x(), b.x(), t)), round(lerp(a.y(), b.y(), t)),
                 max(1, round(lerp(a.width(), b.width(), t))),
                 max(1, round(lerp(a.height(), b.height(), t))))


def crossfade(t: float) -> tuple[bool, float]:
    """Two-phase cross-fade: ``(show_new, opacity)``; old content fades out in the first half."""
    if t < 0.5:
        return False, max(0.0, 1.0 - 2.0 * t)
    return True, min(1.0, 2.0 * t - 1.0)


class Tween(QObject):
    """Progress 0..1 with easing. ``on_step(t)`` per frame, ``on_done()`` once at the end.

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
              easing: QEasingCurve.Type = QEasingCurve.Type.OutCubic) -> None:
        self.stop()
        if duration_ms <= 0:
            self._on_step(1.0)
            if self._on_done is not None:
                self._on_done()
            return
        self._active = True
        self._anim.setDuration(int(duration_ms))
        self._anim.setEasingCurve(easing)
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


class Spinner(QObject):
    """Looping angle in degrees; ``on_frame()`` is called on every animation frame while running."""

    def __init__(self, parent: QObject, on_frame: Callable[[], None]) -> None:
        super().__init__(parent)
        self.angle = 0.0
        self._on_frame = on_frame
        self._anim = QVariantAnimation(self)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(360.0)
        self._anim.setDuration(SPIN_MS)
        self._anim.setLoopCount(-1)
        self._anim.valueChanged.connect(self._value)

    @property
    def running(self) -> bool:
        return self._anim.state() == QVariantAnimation.State.Running

    def start(self) -> None:
        if not self.running:
            self._anim.start()

    def stop(self) -> None:
        if self._anim.state() != QVariantAnimation.State.Stopped:
            self._anim.stop()

    def _value(self, value: object) -> None:
        self.angle = float(value)  # type: ignore[arg-type]
        self._on_frame()
