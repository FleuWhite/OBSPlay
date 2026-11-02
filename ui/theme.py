"""Shared styling for OBSPlay's ordinary (non-overlay) windows.

The settings window paints its own cards, nav and controls (ui.controls);
what is left here is the plumbing: inputs, buttons, scrollbars, the wizard.

Colours come from ui.tokens so the settings window, the wizard and the
overlays all speak the same palette.
"""
from ui import tokens as _T

ACCENT = _T.LIME
ACCENT_HOVER = _T.LIME_HOVER
BG = _T.WINDOW
SURFACE = _T.SURFACE
BORDER = "#2A2E35"
TEXT = _T.TEXT
TEXT_DIM = _T.TEXT_DIM
ERROR = "#FF7A62"
_F = "'Segoe UI Variable Text', 'Segoe UI', sans-serif"

STYLESHEET = f"""
QDialog, QWidget#root {{
    background: {BG};
    color: {TEXT};
    font-family: {_F};
}}
QLabel {{
    color: {TEXT};
    font-size: 13px;
    background: transparent;
}}
QLabel#title {{
    font-size: 26px;
    font-weight: 600;
}}
QLabel#subtitle, QLabel#hint {{
    color: {TEXT_DIM};
    font-size: 12px;
}}
QLabel#error {{
    color: {ERROR};
    font-size: 12px;
}}
QLineEdit, QComboBox, QSpinBox {{
    background: rgba(255,255,255,10);
    border: 1px solid {BORDER};
    border-radius: 10px;
    padding: 8px 10px;
    color: {TEXT};
    font-size: 13px;
    selection-background-color: {ACCENT};
    selection-color: {_T.ON_LIME};
}}
QLineEdit:hover, QSpinBox:hover {{ border-color: rgba(255,255,255,46); }}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus {{ border-color: rgba(198,244,50,140); }}
QComboBox::drop-down {{ border: none; width: 24px; }}
QComboBox QAbstractItemView {{
    background: {_T.SURFACE_2};
    border: 1px solid {BORDER};
    color: {TEXT};
    selection-background-color: rgba(198,244,50,40);
    selection-color: {TEXT};
    outline: none;
    padding: 4px;
}}
QSpinBox::up-button, QSpinBox::down-button {{ width: 16px; border: none; }}
QSpinBox {{ min-height: 20px; }}
QPushButton {{
    background: rgba(255,255,255,13);
    border: 1px solid rgba(255,255,255,30);
    border-radius: 11px;
    padding: 9px 18px;
    color: {TEXT};
    font-size: 13px;
}}
QPushButton:hover {{ background: rgba(255,255,255,24); border-color: rgba(255,255,255,46); }}
QPushButton:disabled {{ color: {TEXT_DIM}; border-color: {BORDER}; }}
QPushButton#primary {{
    background: {ACCENT};
    border: none;
    color: {_T.ON_LIME};
    font-weight: 600;
}}
QPushButton#primary:hover {{ background: {ACCENT_HOVER}; }}
QPushButton#primary:disabled {{ background: {BORDER}; color: {TEXT_DIM}; }}
QCheckBox {{ color: {TEXT}; font-size: 13px; spacing: 10px; }}
QCheckBox::indicator {{
    width: 18px; height: 18px;
    border: 1px solid rgba(255,255,255,46);
    border-radius: 5px;
    background: rgba(255,255,255,10);
}}
QCheckBox::indicator:checked {{
    background: {ACCENT};
    border-color: {ACCENT};
}}
QProgressBar {{
    background: rgba(255,255,255,18);
    border: none;
    border-radius: 3px;
    height: 6px;
    text-align: center;
    color: transparent;
}}
QProgressBar::chunk {{ background: {ACCENT}; border-radius: 3px; }}
QTabWidget::pane {{ border: 1px solid {BORDER}; border-radius: 8px; top: -1px; }}
QTabBar::tab {{
    background: transparent;
    color: {TEXT_DIM};
    padding: 8px 16px;
    border-bottom: 2px solid transparent;
}}
QTabBar::tab:selected {{ color: {TEXT}; border-bottom-color: {ACCENT}; }}
QScrollArea {{ border: none; background: transparent; }}
QScrollBar:vertical {{ background: transparent; width: 8px; margin: 4px 2px; }}
QScrollBar::handle:vertical {{ background: rgba(255,255,255,40); border-radius: 3px; min-height: 30px; }}
QScrollBar::handle:vertical:hover {{ background: rgba(255,255,255,70); }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
"""
