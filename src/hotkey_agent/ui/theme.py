"""Shared visual tokens (owner: orchestrator). Claude-inspired palette for every window, the tray and the frame.

All UI modules take colours, radii, fonts and animation timings from here so the look stays consistent.
"""

from __future__ import annotations

from PySide6.QtGui import QColor

# --- palette (Claude brand-inspired) ---------------------------------------------------------------
ACCENT = "#D97757"          # terracotta / coral: primary accent, running indicator, primary buttons
ACCENT_HOVER = "#C6613F"
ACCENT_SOFT = "#E8A68D"     # light tint for glows, focus rings
SURFACE = "#1F1E1D"         # island / window background
SURFACE_RAISED = "#262624"  # buttons, inputs, cards on the surface
SURFACE_BORDER = "#3A3937"  # 1 px edge stroke
TEXT = "#FAF9F5"            # primary text (cream)
TEXT_MUTED = "#B0AEA5"      # secondary text: model, timer, hints
SUCCESS = "#7FB77E"         # done
WARNING = "#E3B341"         # paused / confirm
ERROR = "#E5604D"           # error / stopped

SURFACE_ALPHA = 245         # island background opacity (0..255)

# --- shape & type ------------------------------------------------------------------------------------
RADIUS_ISLAND = 22
RADIUS_BUTTON = 12
RADIUS_INPUT = 14
FONT_FAMILY = "Segoe UI Variable Text"
FONT_FALLBACK = "Segoe UI"
FONT_SIZE = 10              # pt
FONT_SIZE_SMALL = 8.5

# --- motion (ms; all become 0 when Windows "show animations" is off) -----------------------------
ANIM_MORPH_MS = 320         # input -> island geometry morph (OutBack-like spring)
ANIM_STATE_MS = 220         # cross-fade between island states
ANIM_HIDE_MS = 240          # fade + slide up on hide
ANIM_BUTTON_MS = 120        # hover / press transitions
ANIM_PULSE_MS = 1400        # running indicator pulse period
ANIM_TRAY_MS = 400          # tray ring percent tween


def qcolor(hex_value: str, alpha: int | None = None) -> QColor:
    c = QColor(hex_value)
    if alpha is not None:
        c.setAlpha(alpha)
    return c
