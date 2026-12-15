"""Palette-aware dark/light theme tokens and stylesheet helpers for the desktop UI."""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication, QWidget


@dataclass(frozen=True)
class UiTheme:
    """High-contrast semantic color tokens matched to the active Qt palette."""

    dark: bool

    # Text hierarchy
    text_primary: str
    text_secondary: str
    text_muted: str

    # Surfaces & callouts
    surface_bg: str
    surface_border: str

    # Neutral & info badges
    badge_neutral_fg: str
    badge_neutral_bg: str
    badge_neutral_border: str
    badge_info_fg: str
    badge_info_bg: str
    badge_info_border: str

    # Semantic badges (green / amber / red)
    badge_ok_fg: str
    badge_ok_bg: str
    badge_ok_border: str
    badge_warn_fg: str
    badge_warn_bg: str
    badge_warn_border: str
    badge_err_fg: str
    badge_err_bg: str
    badge_err_border: str

    # Worker cards
    card_idle_bg: str
    card_idle_border: str
    card_idle_title: str
    card_idle_status: str
    card_idle_elapsed: str
    card_active_bg: str
    card_active_border: str
    card_active_title: str
    card_active_status: str
    card_active_elapsed: str
    card_selected_border: str

    # Primary action button
    primary_btn_bg: str
    primary_btn_hover: str
    primary_btn_fg: str

    # Log level colors
    log_error: str
    log_warning: str
    log_debug: str

    # Existing HDF status foreground colors
    hdf_complete: str
    hdf_stale: str
    hdf_missing: str
    hdf_incomplete: str


LIGHT_THEME = UiTheme(
    dark=False,
    text_primary="#0f172a",
    text_secondary="#334155",
    text_muted="#475569",
    surface_bg="#f8fafc",
    surface_border="#cbd5e1",
    badge_neutral_fg="#334155",
    badge_neutral_bg="#f1f5f9",
    badge_neutral_border="#cbd5e1",
    badge_info_fg="#0c4a6e",
    badge_info_bg="#e0f2fe",
    badge_info_border="#7dd3fc",
    badge_ok_fg="#14532d",
    badge_ok_bg="#dcfce7",
    badge_ok_border="#86efac",
    badge_warn_fg="#78350f",
    badge_warn_bg="#fffbeb",
    badge_warn_border="#f59e0b",
    badge_err_fg="#7f1d1d",
    badge_err_bg="#fee2e2",
    badge_err_border="#fca5a5",
    card_idle_bg="#f8fafc",
    card_idle_border="#cbd5e1",
    card_idle_title="#0f172a",
    card_idle_status="#334155",
    card_idle_elapsed="#475569",
    card_active_bg="#f0f9ff",
    card_active_border="#38bdf8",
    card_active_title="#0c4a6e",
    card_active_status="#075985",
    card_active_elapsed="#0369a1",
    card_selected_border="#0284c7",
    primary_btn_bg="#0369a1",
    primary_btn_hover="#0284c7",
    primary_btn_fg="#ffffff",
    log_error="#b91c1c",
    log_warning="#b45309",
    log_debug="#475569",
    hdf_complete="#15803d",
    hdf_stale="#b45309",
    hdf_missing="#475569",
    hdf_incomplete="#b91c1c",
)

DARK_THEME = UiTheme(
    dark=True,
    text_primary="#f1f5f9",
    text_secondary="#cbd5e1",
    text_muted="#b6c2d2",
    surface_bg="#252b36",
    surface_border="#475569",
    badge_neutral_fg="#e2e8f0",
    badge_neutral_bg="#2d3748",
    badge_neutral_border="#475569",
    badge_info_fg="#bae6fd",
    badge_info_bg="#0c3547",
    badge_info_border="#0284c7",
    badge_ok_fg="#bbf7d0",
    badge_ok_bg="#143622",
    badge_ok_border="#22c55e",
    badge_warn_fg="#fde68a",
    badge_warn_bg="#3b2809",
    badge_warn_border="#d97706",
    badge_err_fg="#fecaca",
    badge_err_bg="#451a1a",
    badge_err_border="#ef4444",
    card_idle_bg="#252b36",
    card_idle_border="#475569",
    card_idle_title="#f8fafc",
    card_idle_status="#cbd5e1",
    card_idle_elapsed="#b6c2d2",
    card_active_bg="#0f2e42",
    card_active_border="#38bdf8",
    card_active_title="#f0f9ff",
    card_active_status="#bae6fd",
    card_active_elapsed="#7dd3fc",
    card_selected_border="#38bdf8",
    primary_btn_bg="#0369a1",
    primary_btn_hover="#0284c7",
    primary_btn_fg="#ffffff",
    log_error="#f87171",
    log_warning="#fbbf24",
    log_debug="#94a3b8",
    hdf_complete="#4ade80",
    hdf_stale="#fbbf24",
    hdf_missing="#cbd5e1",
    hdf_incomplete="#f87171",
)


def is_dark_palette(widget: QWidget | None = None) -> bool:
    """Return True when the active Qt palette uses a dark window background."""
    if widget is not None:
        palette = widget.palette()
    elif QApplication.instance() is not None:
        palette = QApplication.palette()
    else:
        return False

    window = palette.color(QPalette.ColorRole.Window)
    text = palette.color(QPalette.ColorRole.WindowText)
    return window.lightness() < text.lightness()


def current_theme(widget: QWidget | None = None, *, dark: bool | None = None) -> UiTheme:
    """Return the high-contrast UiTheme matching the active Qt palette."""
    use_dark = is_dark_palette(widget) if dark is None else dark
    return DARK_THEME if use_dark else LIGHT_THEME


def badge_stylesheet(
    *,
    fg: str,
    bg: str,
    border: str,
    padding: str = "2px 8px",
    bold: bool = True,
    font_size_px: int = 11,
) -> str:
    """Build a consistent pill/badge stylesheet."""
    weight = "font-weight: 600; " if bold else ""
    return (
        f"background-color: {bg}; color: {fg}; border: 1px solid {border}; "
        f"border-radius: 4px; padding: {padding}; {weight}font-size: {font_size_px}px;"
    )


def callout_stylesheet(
    theme: UiTheme,
    *,
    padding: str = "8px",
    font_size_px: int | None = None,
) -> str:
    """Build a readable neutral callout box stylesheet."""
    size = f" font-size: {font_size_px}px;" if font_size_px is not None else ""
    return (
        f"background-color: {theme.surface_bg}; border: 1px solid {theme.surface_border}; "
        f"border-radius: 4px; padding: {padding}; color: {theme.text_secondary};{size}"
    )
