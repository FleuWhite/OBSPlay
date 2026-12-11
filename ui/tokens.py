"""Design tokens shared by the overlays and the ordinary windows.

One palette for everything: before this the overlays used #4CAF50 and the
windows #76B900, so a "replay is on" state was two different greens depending
on where you looked.  Colour carries meaning here — lime is Instant Replay and
exports, coral is recording, amber needs attention — so keep it that way.
"""
from __future__ import annotations

from PyQt6.QtGui import QColor, QFont, QFontDatabase

# ── palette (hex, for stylesheets) ──────────────────────────────────────────
PANEL     = "#0F1115"   # overlay panels (painted with PANEL_ALPHA)
WINDOW    = "#0E1013"   # ordinary windows, player
SIDEBAR   = "#111317"
SURFACE   = "#16191E"   # cards
SURFACE_2 = "#1F232A"   # raised: menus, bulk bar, preview cards
KEYCAP    = "#22262C"

TEXT      = "#F2F4F5"
TEXT_2    = "#C9CED4"   # secondary labels on dark surfaces
TEXT_DIM  = "#A3A9B1"
TEXT_FAINT = "#7F8790"  # still 4.5:1 on SURFACE

LIME      = "#C6F432"   # Instant Replay, exports, primary actions
LIME_HOVER = "#D8FF5C"
ON_LIME   = "#0B0D10"
CORAL     = "#FF5C40"   # recording
CORAL_TEXT = "#FF8A73"
AMBER     = "#FFB53D"   # needs attention
AMBER_TEXT = "#D9C29A"
ON_AMBER  = "#1A1408"
NEUTRAL_FILL = "#9AA3AD"

PANEL_ALPHA = 232       # ≈ .91 — the game shows through just enough

RADIUS_CARD = 18
RADIUS_CTRL = 14


def qc(hex_color: str, alpha: int | None = None) -> QColor:
    c = QColor(hex_color)
    if alpha is not None:
        c.setAlpha(alpha)
    return c


def white(alpha: int) -> QColor:
    return QColor(255, 255, 255, alpha)


def mix(a: QColor, b: QColor, t: float) -> QColor:
    t = max(0.0, min(1.0, t))
    return QColor(
        round(a.red() + (b.red() - a.red()) * t),
        round(a.green() + (b.green() - a.green()) * t),
        round(a.blue() + (b.blue() - a.blue()) * t),
        round(a.alpha() + (b.alpha() - a.alpha()) * t),
    )


def rgba(hex_color: str, alpha: float) -> str:
    """Stylesheet rgba() from a hex token and a 0..1 alpha."""
    c = QColor(hex_color)
    return f"rgba({c.red()},{c.green()},{c.blue()},{alpha:g})"


# ── type ────────────────────────────────────────────────────────────────────
# Segoe UI Variable ships with Windows 11 and has proper optical sizes; plain
# Segoe UI is the fallback everywhere else.  Cascadia Mono comes with Windows
# Terminal; Consolas is always there.

_families: tuple[str, str] | None = None


def _resolve() -> tuple[str, str]:
    global _families
    if _families is None:
        have = set(QFontDatabase.families())
        ui = next((f for f in ("Segoe UI Variable Text", "Segoe UI") if f in have),
                  "Segoe UI")
        mono = next((f for f in ("Cascadia Mono", "Consolas") if f in have),
                    "Consolas")
        _families = (ui, mono)
    return _families


def ui_family() -> str:
    return _resolve()[0]


def mono_family() -> str:
    return _resolve()[1]


def weight(w: int) -> QFont.Weight:
    return {
        400: QFont.Weight.Normal,
        500: QFont.Weight.Medium,
        600: QFont.Weight.DemiBold,
        700: QFont.Weight.Bold,
    }.get(w, QFont.Weight.Normal)


def font(px: float, weight: QFont.Weight = QFont.Weight.Normal,
         mono: bool = False) -> QFont:
    f = QFont(mono_family() if mono else ui_family())
    f.setPixelSize(max(1, round(px)))
    f.setWeight(weight)
    if mono:
        f.setStyleHint(QFont.StyleHint.Monospace)
    return f


def css_font(px: float, weight: int = 400, mono: bool = False) -> str:
    fam = mono_family() if mono else ui_family()
    return f"font-family: '{fam}'; font-size: {max(1, round(px))}px; font-weight: {weight};"


def fmt_clock(seconds: float) -> str:
    """m:ss — buffer lengths, clip durations."""
    s = max(0, int(seconds))
    return f"{s // 60}:{s % 60:02d}"


def fmt_hms(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}"
