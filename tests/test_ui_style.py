import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import re  # noqa: E402

from hotkey_agent.ui import style, theme  # noqa: E402


def test_stylesheet_uses_theme_tokens():
    css = style.app_stylesheet()
    for token in (theme.ACCENT, theme.ACCENT_HOVER, theme.SURFACE, theme.SURFACE_RAISED, theme.TEXT,
                  theme.TEXT_MUTED, theme.WARNING, theme.ERROR):
        assert token in css


def test_stylesheet_has_no_old_colours():
    css = style.app_stylesheet().lower()
    allowed = {c.lower() for c in (
        theme.ACCENT, theme.ACCENT_HOVER, theme.ACCENT_SOFT, theme.SURFACE, theme.SURFACE_RAISED,
        theme.SURFACE_BORDER, theme.TEXT, theme.TEXT_MUTED, theme.SUCCESS, theme.WARNING, theme.ERROR)}
    assert set(re.findall(r"#[0-9a-f]{6}", css)) <= allowed
