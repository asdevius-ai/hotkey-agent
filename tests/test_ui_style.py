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


def _lum(hex_value):
    def ch(v):
        v /= 255
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    c = theme.qcolor(hex_value)
    return 0.2126 * ch(c.red()) + 0.7152 * ch(c.green()) + 0.0722 * ch(c.blue())


def contrast(a, b):
    hi, lo = sorted((_lum(a), _lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_text_on_accent_has_contrast():
    assert contrast(theme.SURFACE, theme.ACCENT) >= 4.5
    assert contrast(theme.SURFACE, theme.ACCENT_SOFT) >= 4.5


def test_accent_backgrounds_use_surface_foreground():
    css = style.app_stylesheet()
    for sel in ('QPushButton[primary="true"] {', "QListWidget::item:selected {"):
        i = css.index(sel)
        block = css[i:css.index("}", i)]
        assert f"color: {theme.SURFACE}" in block
    assert f"selection-background-color: {theme.ACCENT};\n    selection-color: {theme.SURFACE}" in css


def test_no_default_selector():
    assert ":default" not in style.app_stylesheet()
    assert 'QPushButton[primary="true"]' in style.app_stylesheet()
