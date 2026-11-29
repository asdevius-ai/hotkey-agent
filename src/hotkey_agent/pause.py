"""Pause state machine (ARCHITECTURE.md §10): pure logic, thread-safe, no Qt, no Win32.

States: IDLE (no task) -> RUNNING (begin_task) -> PAUSED (real user input) -> RUNNING (auto-resume
deadline passed, or resume_now) ... -> CANCELLED (cancel / kill-switch) -> IDLE (end_task).

Two clocks: the injectable `clock` drives the pause deadline (tests use a fake clock); the `timeout`
of `wait_allowed` is real time (time.monotonic), so a waiter never hangs if a fake clock stops. While
PAUSED a waiter re-checks at least every `POLL_S` seconds, so an advanced fake clock is noticed.

`on_change(state)` is called outside the lock on every state change (not on a mere deadline extension;
the UI reads `seconds_left()` for its countdown). Callback exceptions are logged and swallowed.
"""

from __future__ import annotations

import enum
import logging
import threading
import time
from collections.abc import Callable

log = logging.getLogger(__name__)

POLL_S = 0.1


class PauseState(enum.StrEnum):
    IDLE = "idle"
    RUNNING = "running"
    PAUSED = "paused"
    CANCELLED = "cancelled"


class PauseController:
    def __init__(self, auto_resume_s: float, clock: Callable[[], float] = time.monotonic,
                 on_change: Callable[[PauseState], None] | None = None) -> None:
        self.auto_resume_s = max(0.0, float(auto_resume_s))
        self._clock = clock
        self._on_change = on_change
        self._cond = threading.Condition()
        self._state = PauseState.IDLE
        self._deadline: float | None = None

    # ---- internals -----------------------------------------------------------------------------

    def _set(self, new: PauseState) -> PauseState | None:
        """Must hold the lock. Returns the new state if it changed (to notify after unlocking)."""
        if new == self._state:
            return None
        self._state = new
        if new != PauseState.PAUSED:
            self._deadline = None
        self._cond.notify_all()
        return new

    def _notify(self, changed: PauseState | None) -> None:
        if changed is None or self._on_change is None:
            return
        try:
            self._on_change(changed)
        except Exception:
            log.exception("pause on_change callback failed")

    def _tick_locked(self) -> PauseState | None:
        if (self._state == PauseState.PAUSED and self._deadline is not None
                and self._clock() >= self._deadline):
            return self._set(PauseState.RUNNING)
        return None

    # ---- public API ----------------------------------------------------------------------------

    @property
    def state(self) -> PauseState:
        with self._cond:
            return self._state

    def seconds_left(self) -> float:
        """Seconds until auto-resume while PAUSED, else 0."""
        with self._cond:
            if self._state != PauseState.PAUSED or self._deadline is None:
                return 0.0
            return max(0.0, self._deadline - self._clock())

    def begin_task(self) -> None:
        with self._cond:
            changed = self._set(PauseState.RUNNING)
        self._notify(changed)

    def end_task(self) -> None:
        with self._cond:
            changed = self._set(PauseState.IDLE)
        self._notify(changed)

    def on_real_input(self) -> None:
        """RUNNING -> PAUSED, or extend the deadline while PAUSED. No-op when IDLE / CANCELLED."""
        with self._cond:
            if self._state not in (PauseState.RUNNING, PauseState.PAUSED):
                return
            self._deadline = self._clock() + self.auto_resume_s
            changed = self._set(PauseState.PAUSED)
        self._notify(changed)

    def resume_now(self) -> None:
        with self._cond:
            changed = self._set(PauseState.RUNNING) if self._state == PauseState.PAUSED else None
        self._notify(changed)

    def cancel(self) -> None:
        """RUNNING / PAUSED -> CANCELLED; wakes every waiter with False. No-op when IDLE."""
        with self._cond:
            changed = None if self._state == PauseState.IDLE else self._set(PauseState.CANCELLED)
        self._notify(changed)

    def tick(self) -> None:
        """Auto-resume when the deadline has passed (call from a timer; wait_allowed also does it)."""
        with self._cond:
            changed = self._tick_locked()
        self._notify(changed)

    def wait_allowed(self, timeout: float | None = None) -> bool:
        """Block while PAUSED. True when RUNNING; False when IDLE, CANCELLED or the timeout expired."""
        end = None if timeout is None else time.monotonic() + max(0.0, timeout)
        while True:
            with self._cond:
                changed = self._tick_locked()
                state = self._state
                if state == PauseState.PAUSED:
                    slice_s = POLL_S
                    if self._deadline is not None:
                        slice_s = min(slice_s, max(0.0, self._deadline - self._clock()))
                    if end is not None:
                        remaining = end - time.monotonic()
                        if remaining <= 0:
                            state = None  # timed out while paused
                        else:
                            slice_s = min(slice_s, remaining)
                    if state is not None and changed is None:
                        self._cond.wait(max(slice_s, 0.001))
            self._notify(changed)
            if state == PauseState.RUNNING:
                return True
            if state != PauseState.PAUSED:
                return False
