"""Qt stylesheet for the settings, history, onboarding and macro windows, built from theme tokens.

Applied per window (never globally) so system dialogs keep the native look.
"""

from __future__ import annotations

from PySide6.QtWidgets import QWidget

from hotkey_agent.ui import theme as th

SPACING = 12
MARGIN = 16


def _rgba(hex_value: str, alpha: int) -> str:
    c = th.qcolor(hex_value)
    return f"rgba({c.red()}, {c.green()}, {c.blue()}, {alpha})"


def app_stylesheet() -> str:
    return f"""
QWidget {{
    background-color: {th.SURFACE};
    color: {th.TEXT};
    font-family: "{th.FONT_FAMILY}", "{th.FONT_FALLBACK}";
    font-size: {th.FONT_SIZE}pt;
}}
QDialog, QStackedWidget, QStackedWidget > QWidget {{ background-color: {th.SURFACE}; }}
QLabel {{ background: transparent; }}
QLabel[role="muted"] {{ color: {th.TEXT_MUTED}; }}
QLabel[role="error"] {{ color: {th.ERROR}; }}
QLabel[role="success"] {{ color: {th.SUCCESS}; }}
QLabel[role="title"] {{ font-weight: 600; }}
QLabel[role="warning"] {{
    background-color: {_rgba(th.WARNING, 36)};
    color: {th.TEXT};
    border: 1px solid {th.WARNING};
    border-radius: {th.RADIUS_BUTTON}px;
    padding: 8px 12px;
}}
QToolTip {{
    background-color: {th.SURFACE_RAISED}; color: {th.TEXT};
    border: 1px solid {th.SURFACE_BORDER};
}}

QLineEdit, QPlainTextEdit, QTextEdit, QSpinBox, QDoubleSpinBox, QComboBox {{
    background-color: {th.SURFACE_RAISED};
    color: {th.TEXT};
    border: 1px solid {th.SURFACE_BORDER};
    border-radius: {th.RADIUS_BUTTON}px;
    padding: 6px 10px;
    selection-background-color: {th.ACCENT};
    selection-color: {th.TEXT};
}}
QPlainTextEdit, QTextEdit {{ border-radius: {th.RADIUS_INPUT}px; }}
QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus, QSpinBox:focus,
QDoubleSpinBox:focus, QComboBox:focus {{ border: 1px solid {th.ACCENT}; }}
QLineEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled {{
    color: {th.TEXT_MUTED};
}}
QComboBox QAbstractItemView {{
    background-color: {th.SURFACE_RAISED}; color: {th.TEXT};
    border: 1px solid {th.SURFACE_BORDER};
    selection-background-color: {th.ACCENT}; selection-color: {th.TEXT};
}}

QPushButton {{
    background-color: {th.SURFACE_RAISED};
    color: {th.TEXT};
    border: 1px solid {th.SURFACE_BORDER};
    border-radius: {th.RADIUS_BUTTON}px;
    padding: 7px 16px;
}}
QPushButton:hover {{ border-color: {th.ACCENT_SOFT}; }}
QPushButton:pressed {{ background-color: {th.SURFACE_BORDER}; }}
QPushButton:focus {{ border: 1px solid {th.ACCENT}; }}
QPushButton:disabled {{ color: {th.TEXT_MUTED}; border-color: {th.SURFACE_RAISED}; }}
QPushButton:default, QPushButton[primary="true"] {{
    background-color: {th.ACCENT};
    border: 1px solid {th.ACCENT};
    color: {th.TEXT};
}}
QPushButton:default:hover, QPushButton[primary="true"]:hover {{
    background-color: {th.ACCENT_HOVER}; border-color: {th.ACCENT_HOVER};
}}
QPushButton:default:disabled, QPushButton[primary="true"]:disabled {{
    background-color: {th.SURFACE_RAISED}; border-color: {th.SURFACE_BORDER}; color: {th.TEXT_MUTED};
}}

QCheckBox, QRadioButton {{ spacing: 8px; background: transparent; }}
QCheckBox::indicator {{
    width: 16px; height: 16px;
    border: 1px solid {th.SURFACE_BORDER}; border-radius: 5px;
    background-color: {th.SURFACE_RAISED};
}}
QCheckBox::indicator:hover {{ border-color: {th.ACCENT_SOFT}; }}
QCheckBox::indicator:checked {{ background-color: {th.ACCENT}; border-color: {th.ACCENT}; }}
QCheckBox::indicator:checked:hover {{ background-color: {th.ACCENT_HOVER}; }}
QRadioButton::indicator {{
    width: 16px; height: 16px;
    border: 1px solid {th.SURFACE_BORDER}; border-radius: 9px;
    background-color: {th.SURFACE_RAISED};
}}
QRadioButton::indicator:checked {{ background-color: {th.ACCENT}; border-color: {th.ACCENT}; }}

QListWidget, QListView, QTableView, QTreeView {{
    background-color: {th.SURFACE_RAISED};
    color: {th.TEXT};
    border: 1px solid {th.SURFACE_BORDER};
    border-radius: {th.RADIUS_INPUT}px;
    outline: 0;
    selection-background-color: {_rgba(th.ACCENT, 46)};
    selection-color: {th.TEXT};
    alternate-background-color: {th.SURFACE};
    gridline-color: {th.SURFACE_BORDER};
}}
QListWidget::item {{
    padding: 8px 12px;
    border-left: 3px solid transparent;
}}
QListWidget::item:hover {{ background-color: {_rgba(th.ACCENT, 22)}; }}
QListWidget::item:selected {{
    background-color: {_rgba(th.ACCENT, 46)};
    border-left: 3px solid {th.ACCENT};
    color: {th.TEXT};
}}
QTableView::item {{ padding: 4px 8px; }}
QTableView::item:selected {{ background-color: {_rgba(th.ACCENT, 60)}; }}
QHeaderView {{ background-color: {th.SURFACE_RAISED}; }}
QHeaderView::section {{
    background-color: {th.SURFACE_RAISED}; color: {th.TEXT_MUTED};
    border: none; border-bottom: 1px solid {th.SURFACE_BORDER};
    padding: 6px 8px;
}}

QGroupBox {{
    border: 1px solid {th.SURFACE_BORDER}; border-radius: {th.RADIUS_INPUT}px;
    margin-top: 12px; padding: 12px;
}}
QGroupBox::title {{ subcontrol-origin: margin; left: 12px; color: {th.TEXT_MUTED}; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: {th.SURFACE_BORDER}; border-radius: 4px; min-height: 24px; }}
QScrollBar::handle:vertical:hover {{ background: {th.TEXT_MUTED}; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px; }}
QScrollBar::handle:horizontal {{ background: {th.SURFACE_BORDER}; border-radius: 4px; min-width: 24px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QMenu {{ background-color: {th.SURFACE_RAISED}; border: 1px solid {th.SURFACE_BORDER}; }}
QMenu::item:selected {{ background-color: {th.ACCENT}; }}
"""


def apply(widget: QWidget) -> None:
    """Style one window (and its children) with the Claude palette."""
    widget.setStyleSheet(app_stylesheet())


def set_role(label: QWidget, role: str) -> None:
    """Tag a widget with a ``role`` property used by the stylesheet (muted/error/success/warning/title)."""
    label.setProperty("role", role)
    style = label.style()
    if style is not None:
        style.unpolish(label)
        style.polish(label)


def mark_primary(button: QWidget) -> None:
    button.setProperty("primary", "true")
