"""Design tokens, WCAG AA accent calibration, and QSS theme compiler (`WieldTheme`).

Implements every semantic token from `docs/ui.md#tokens`, supports Light / Dark / System
switching via Qt 6.8+ `QGuiApplication.styleHints().setColorScheme(...)`, reads Windows DWM
`AccentColor` with cobalt-blue fallback, and compiles clean QSS so zero hardcoded color hexes
scatter into workbench or tool widgets.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QColor, QGuiApplication, QPalette
from PySide6.QtWidgets import QApplication, QStyleFactory

from wield.platform import WindowChromeBackend, create_window_chrome_backend
from wield.ui_kit.icons import clear_icon_cache

ThemeMode = Literal["system", "light", "dark"]
ResolvedTheme = Literal["light", "dark"]

DEFAULT_ACCENT_LIGHT = "#1D5FD6"  # Wield cobalt blue (contrast >= 5.7:1 on #FFFFFF)
DEFAULT_ACCENT_DARK = "#60A5FA"  # Wield cobalt blue lightened for dark mode (contrast >= 6.5:1 on #202020)

UI_FONT_FAMILY = '"Segoe UI Variable Text", "Segoe UI Variable", "Segoe UI", "Microsoft YaHei UI", sans-serif'
MONO_FONT_FAMILY = '"Cascadia Code", "Consolas", monospace'


def _parse_hex_rgb(hex_color: str) -> tuple[int, int, int]:
    cleaned = hex_color.strip().lstrip("#")
    if len(cleaned) == 3:
        cleaned = "".join(ch * 2 for ch in cleaned)
    if len(cleaned) != 6:
        raise ValueError(f"Expected #RRGGBB color, got {hex_color!r}")
    return int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16)


def _format_hex_rgb(r: int, g: int, b: int) -> str:
    return f"#{max(0, min(255, r)):02X}{max(0, min(255, g)):02X}{max(0, min(255, b)):02X}"


def _linearize_channel(channel_8bit: int) -> float:
    c = channel_8bit / 255.0
    if c <= 0.04045:
        return c / 12.92
    return float(((c + 0.055) / 1.055) ** 2.4)


def relative_luminance(hex_color: str) -> float:
    """Compute WCAG 2.1 relative luminance in `[0.0, 1.0]` for `#RRGGBB`."""
    r, g, b = _parse_hex_rgb(hex_color)
    return 0.2126 * _linearize_channel(r) + 0.7152 * _linearize_channel(g) + 0.0722 * _linearize_channel(b)


def contrast_ratio(fg_hex: str, bg_hex: str) -> float:
    """Compute WCAG 2.1 contrast ratio in `[1.0, 21.0]`."""
    l1 = relative_luminance(fg_hex)
    l2 = relative_luminance(bg_hex)
    lighter = max(l1, l2)
    darker = min(l1, l2)
    return (lighter + 0.05) / (darker + 0.05)


def _blend_rgb(rgb: tuple[int, int, int], target: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    return (
        round(rgb[0] + (target[0] - rgb[0]) * t),
        round(rgb[1] + (target[1] - rgb[1]) * t),
        round(rgb[2] + (target[2] - rgb[2]) * t),
    )


def calibrate_accent_for_wcag_aa(
    accent_hex: str,
    *,
    dark: bool,
    min_ratio: float = 4.5,
) -> str:
    """Adjust `accent_hex` luminance until it meets WCAG AA (`>= 4.5:1`) against theme surface."""
    surface_bg = "#202020" if dark else "#FFFFFF"
    try:
        rgb = _parse_hex_rgb(accent_hex)
    except ValueError:
        return DEFAULT_ACCENT_DARK if dark else DEFAULT_ACCENT_LIGHT

    if contrast_ratio(_format_hex_rgb(*rgb), surface_bg) >= min_ratio:
        return _format_hex_rgb(*rgb)

    target = (255, 255, 255) if dark else (0, 0, 0)
    lo, hi = 0.0, 1.0
    best = _format_hex_rgb(*target)
    for _ in range(18):
        mid = (lo + hi) / 2.0
        candidate = _format_hex_rgb(*_blend_rgb(rgb, target, mid))
        if contrast_ratio(candidate, surface_bg) >= min_ratio:
            best = candidate
            hi = mid
        else:
            lo = mid
    return best


def _derive_hover_pressed(hex_color: str, *, dark: bool) -> tuple[str, str]:
    rgb = _parse_hex_rgb(hex_color)
    if dark:
        hover = _format_hex_rgb(*_blend_rgb(rgb, (255, 255, 255), 0.14))
        pressed = _format_hex_rgb(*_blend_rgb(rgb, (0, 0, 0), 0.16))
    else:
        hover = _format_hex_rgb(*_blend_rgb(rgb, (0, 0, 0), 0.12))
        pressed = _format_hex_rgb(*_blend_rgb(rgb, (0, 0, 0), 0.24))
    return hover, pressed


def _rgba_from_hex(hex_color: str, alpha: float) -> str:
    r, g, b = _parse_hex_rgb(hex_color)
    return f"rgba({r}, {g}, {b}, {alpha:.2f})"


@dataclass(frozen=True, slots=True)
class WieldColorTokens:
    """Complete semantic color token set aligned with `docs/ui.md#tokens`."""

    resolved_theme: ResolvedTheme
    surface_backdrop: str
    surface_solid_backdrop: str
    surface_canvas: str
    surface_elevated: str
    surface_subtle: str
    surface_rail: str
    surface_sidebar: str
    surface_titlebar: str
    surface_statusbar: str
    text_primary: str
    text_secondary: str
    text_muted: str
    border_hairline: str
    border_strong: str
    status_ok: str
    status_warn: str
    status_err: str
    status_offline_lock: str
    status_offline_lock_bg: str
    status_offline_lock_border: str
    accent_primary: str
    accent_hover: str
    accent_pressed: str
    accent_subtle: str
    accent_text: str
    close_hover_bg: str
    close_hover_text: str

    def as_dict(self) -> dict[str, str]:
        """Return canonical dot-separated semantic token map from `docs/ui.md#tokens`."""
        return {
            "surface.backdrop": self.surface_backdrop,
            "surface.solidBackdrop": self.surface_solid_backdrop,
            "surface.canvas": self.surface_canvas,
            "surface.elevated": self.surface_elevated,
            "surface.subtle": self.surface_subtle,
            "surface.rail": self.surface_rail,
            "surface.sidebar": self.surface_sidebar,
            "surface.titlebar": self.surface_titlebar,
            "surface.statusbar": self.surface_statusbar,
            "text.primary": self.text_primary,
            "text.secondary": self.text_secondary,
            "text.muted": self.text_muted,
            "border.hairline": self.border_hairline,
            "border.strong": self.border_strong,
            "status.ok": self.status_ok,
            "status.warn": self.status_warn,
            "status.err": self.status_err,
            "status.offlineLock": self.status_offline_lock,
            "status.offlineLockBg": self.status_offline_lock_bg,
            "status.offlineLockBorder": self.status_offline_lock_border,
            "accent.primary": self.accent_primary,
            "accent.hover": self.accent_hover,
            "accent.pressed": self.accent_pressed,
            "accent.subtle": self.accent_subtle,
            "accent.text": self.accent_text,
        }


REQUIRED_SEMANTIC_TOKEN_KEYS: tuple[str, ...] = (
    "surface.backdrop",
    "surface.canvas",
    "surface.elevated",
    "surface.subtle",
    "text.primary",
    "text.secondary",
    "text.muted",
    "border.hairline",
    "status.ok",
    "status.warn",
    "status.err",
    "status.offlineLock",
    "accent.primary",
)


def build_color_tokens(
    resolved: ResolvedTheme,
    *,
    accent_hex: str | None = None,
    backdrop_enabled: bool = False,
    high_contrast: bool = False,
) -> WieldColorTokens:
    """Build calibrated `WieldColorTokens` for Light or Dark mode."""
    dark = resolved == "dark"
    raw_accent = accent_hex if accent_hex else (DEFAULT_ACCENT_DARK if dark else DEFAULT_ACCENT_LIGHT)
    accent_primary = calibrate_accent_for_wcag_aa(raw_accent, dark=dark)
    accent_hover, accent_pressed = _derive_hover_pressed(accent_primary, dark=dark)
    accent_text = "#FFFFFF" if contrast_ratio("#FFFFFF", accent_primary) >= 4.5 else "#111111"

    if dark:
        solid_backdrop = "#141414" if high_contrast else "#202020"
        surface_backdrop = "transparent" if (backdrop_enabled and not high_contrast) else solid_backdrop
        surface_canvas = "#1E1E1E" if high_contrast else "rgba(36, 36, 36, 0.72)"
        surface_elevated = "#2C2C2C"
        surface_subtle = "rgba(255, 255, 255, 0.05)"
        surface_rail = "#191919" if high_contrast else "rgba(24, 24, 24, 0.84)"
        surface_sidebar = "#222222" if high_contrast else "rgba(30, 30, 30, 0.80)"
        surface_titlebar = "#181818" if high_contrast else "rgba(24, 24, 24, 0.86)"
        surface_statusbar = "#181818" if high_contrast else "rgba(22, 22, 22, 0.90)"
        border_hairline = "#FFFFFF" if high_contrast else "rgba(255, 255, 255, 0.09)"
        border_strong = "#FFFFFF" if high_contrast else "rgba(255, 255, 255, 0.16)"
        offline_lock = "#2DD4BF"
        return WieldColorTokens(
            resolved_theme="dark",
            surface_backdrop=surface_backdrop,
            surface_solid_backdrop=solid_backdrop,
            surface_canvas=surface_canvas,
            surface_elevated=surface_elevated,
            surface_subtle=surface_subtle,
            surface_rail=surface_rail,
            surface_sidebar=surface_sidebar,
            surface_titlebar=surface_titlebar,
            surface_statusbar=surface_statusbar,
            text_primary="#F3F3F3",
            text_secondary="#B3B3B3",
            text_muted="#8A8A8A",
            border_hairline=border_hairline,
            border_strong=border_strong,
            status_ok="#6CCB5F",
            status_warn="#FCE100",
            status_err="#FF99A4",
            status_offline_lock=offline_lock,
            status_offline_lock_bg=_rgba_from_hex(offline_lock, 0.16),
            status_offline_lock_border=_rgba_from_hex(offline_lock, 0.55),
            accent_primary=accent_primary,
            accent_hover=accent_hover,
            accent_pressed=accent_pressed,
            accent_subtle=_rgba_from_hex(accent_primary, 0.18),
            accent_text=accent_text,
            close_hover_bg="#C42B1C",
            close_hover_text="#FFFFFF",
        )

    solid_backdrop = "#FFFFFF" if high_contrast else "#F3F3F3"
    surface_backdrop = "transparent" if (backdrop_enabled and not high_contrast) else solid_backdrop
    surface_canvas = "#FFFFFF" if high_contrast else "rgba(255, 255, 255, 0.72)"
    surface_elevated = "#FFFFFF"
    surface_subtle = "rgba(0, 0, 0, 0.04)"
    surface_rail = "#F5F5F5" if high_contrast else "rgba(238, 240, 244, 0.88)"
    surface_sidebar = "#FAFAFA" if high_contrast else "rgba(246, 247, 250, 0.84)"
    surface_titlebar = "#F0F0F0" if high_contrast else "rgba(243, 243, 243, 0.90)"
    surface_statusbar = "#F0F0F0" if high_contrast else "rgba(240, 242, 246, 0.92)"
    border_hairline = "#1A1A1A" if high_contrast else "rgba(0, 0, 0, 0.08)"
    border_strong = "#1A1A1A" if high_contrast else "rgba(0, 0, 0, 0.16)"
    offline_lock = "#0F766E"
    return WieldColorTokens(
        resolved_theme="light",
        surface_backdrop=surface_backdrop,
        surface_solid_backdrop=solid_backdrop,
        surface_canvas=surface_canvas,
        surface_elevated=surface_elevated,
        surface_subtle=surface_subtle,
        surface_rail=surface_rail,
        surface_sidebar=surface_sidebar,
        surface_titlebar=surface_titlebar,
        surface_statusbar=surface_statusbar,
        text_primary="#1A1A1A",
        text_secondary="#5C5C5C",
        text_muted="#767676",
        border_hairline=border_hairline,
        border_strong=border_strong,
        status_ok="#107C10",
        status_warn="#9D5D00",
        status_err="#C42B1C",
        status_offline_lock=offline_lock,
        status_offline_lock_bg=_rgba_from_hex(offline_lock, 0.12),
        status_offline_lock_border=_rgba_from_hex(offline_lock, 0.50),
        accent_primary=accent_primary,
        accent_hover=accent_hover,
        accent_pressed=accent_pressed,
        accent_subtle=_rgba_from_hex(accent_primary, 0.12),
        accent_text=accent_text,
        close_hover_bg="#C42B1C",
        close_hover_text="#FFFFFF",
    )


def compile_wield_qss(tokens: WieldColorTokens) -> str:
    """Compile semantic `WieldColorTokens` into global QSS for the 5-region native workbench."""
    t = tokens
    return f"""
/* Wield Native Zero-WebView Fluent Theme ({t.resolved_theme}) */

QWidget {{
    font-family: {UI_FONT_FAMILY};
    font-size: 14px;
    color: {t.text_primary};
}}

QWidget#WieldRootSurface {{
    background-color: {t.surface_backdrop};
}}

QWidget#WieldRootSurface[backdropActive="false"] {{
    background-color: {t.surface_solid_backdrop};
}}

QWidget#WieldRootSurface[windowActive="false"] QLabel#WieldBrandTitle,
QWidget#WieldRootSurface[windowActive="false"] QLabel#WieldModuleTitle {{
    color: {t.text_muted};
}}

/* ---- 40px Custom Frameless Titlebar ---- */
QFrame#WieldTitleBar {{
    background-color: {t.surface_titlebar};
    border-bottom: 1px solid {t.border_hairline};
}}

QFrame#WieldTitleBar[privacyLock="true"] {{
    border-bottom: 1px solid {t.status_offline_lock_border};
}}

QLabel#WieldBrandTitle {{
    font-size: 13px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}

QLabel#WieldTitleDivider {{
    font-size: 13px;
    color: {t.text_muted};
    background: transparent;
}}

QLabel#WieldModuleTitle {{
    font-size: 13px;
    font-weight: 600;
    color: {t.text_secondary};
    background: transparent;
}}

QLabel#WieldPrivacyBadge {{
    font-size: 12px;
    font-weight: 600;
    color: {t.status_offline_lock};
    background-color: {t.status_offline_lock_bg};
    border: 1px solid {t.status_offline_lock_border};
    border-radius: 4px;
    padding: 2px 8px;
}}

QToolButton#WieldIconButton,
QPushButton#WieldTitleActionButton {{
    background: transparent;
    color: {t.text_secondary};
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 4px 6px;
    font-size: 12px;
}}

QToolButton#WieldIconButton:hover,
QPushButton#WieldTitleActionButton:hover {{
    background-color: {t.surface_subtle};
    color: {t.text_primary};
}}

QToolButton#WieldIconButton:checked {{
    background-color: {t.accent_subtle};
    color: {t.accent_primary};
    border: 1px solid {t.border_hairline};
}}

QToolButton#WieldIconButton:disabled,
QPushButton#WieldTitleActionButton:disabled {{
    color: {t.text_muted};
}}

QToolButton#WieldIconButton:focus,
QPushButton#WieldTitleActionButton:focus,
QPushButton#WieldRailButton:focus,
QPushButton#WieldChromeButton:focus,
QPushButton#WieldCloseButton:focus,
QPushButton#WieldPrivacyLockButton:focus,
QPushButton#WieldPanicVramButton:focus,
QPushButton#WieldPrimaryButton:focus,
QPushButton#WieldSubtleButton:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}

QPushButton#WieldChromeButton,
QPushButton#WieldCloseButton {{
    background: transparent;
    color: {t.text_primary};
    border: none;
    border-radius: 0px;
}}

QPushButton#WieldChromeButton:hover,
QPushButton#WieldChromeButton[ncHovered="true"] {{
    background-color: {t.surface_subtle};
}}

QPushButton#WieldCloseButton:hover {{
    background-color: {t.close_hover_bg};
    color: {t.close_hover_text};
}}

/* ---- Region 1: 52px Left Icon Activity Rail ---- */
QFrame#WieldActivityRail {{
    background-color: {t.surface_rail};
    border-right: 1px solid {t.border_hairline};
}}

QFrame#WieldRailDivider {{
    background-color: {t.border_hairline};
    max-height: 1px;
    min-height: 1px;
}}

QPushButton#WieldRailButton {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: 8px;
    padding: 0px;
}}

QPushButton#WieldRailButton:hover {{
    background-color: {t.surface_subtle};
}}

QPushButton#WieldRailButton:checked {{
    background-color: {t.accent_subtle};
}}

/* ---- Regions 2, 3, 4, 5: Sidebars, Main Panel, Bottom Bar ---- */
QSplitter#WieldMainSplitter::handle {{
    background-color: {t.border_hairline};
    width: 1px;
}}

QSplitter#WieldMainSplitter::handle:hover {{
    background-color: {t.accent_primary};
}}

QFrame#WieldLeftSidebar {{
    background-color: {t.surface_sidebar};
    border-right: 1px solid {t.border_hairline};
}}

QFrame#WieldRightSidebar {{
    background-color: {t.surface_sidebar};
    border-left: 1px solid {t.border_hairline};
}}

QFrame#WieldMainPanel {{
    background-color: {t.surface_canvas};
}}

QFrame#WieldBottomBar {{
    background-color: {t.surface_elevated};
    border-top: 1px solid {t.border_hairline};
}}

QFrame#WieldPaneHeader {{
    background: transparent;
    border-bottom: 1px solid {t.border_hairline};
}}

QLabel#WieldPaneHeaderTitle {{
    font-size: 12px;
    font-weight: 600;
    color: {t.text_secondary};
    background: transparent;
}}

/* ---- Cards, Buttons, Empty States ---- */
QFrame#WieldCard {{
    background-color: {t.surface_elevated};
    border: 1px solid {t.border_hairline};
    border-radius: 8px;
}}

QFrame#WieldSubtlePanel {{
    background-color: {t.surface_subtle};
    border: 1px solid {t.border_hairline};
    border-radius: 8px;
}}

QLabel#WieldSectionTitle {{
    font-size: 16px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}

QLabel#WieldSecondaryText {{
    font-size: 13px;
    color: {t.text_secondary};
    background: transparent;
}}

QLabel#WieldMutedText {{
    font-size: 12px;
    color: {t.text_muted};
    background: transparent;
}}

QLabel#WieldMonoText {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 12px;
    color: {t.text_secondary};
    background: transparent;
}}

QPushButton#WieldPrimaryButton {{
    background-color: {t.accent_primary};
    color: {t.accent_text};
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 6px 14px;
    font-size: 13px;
    font-weight: 600;
}}

QPushButton#WieldPrimaryButton:hover {{
    background-color: {t.accent_hover};
}}

QPushButton#WieldPrimaryButton:pressed {{
    background-color: {t.accent_pressed};
}}

QPushButton#WieldSubtleButton {{
    background-color: {t.surface_subtle};
    color: {t.text_primary};
    border: 1px solid {t.border_hairline};
    border-radius: 6px;
    padding: 6px 12px;
    font-size: 13px;
}}

QPushButton#WieldSubtleButton:hover {{
    border: 1px solid {t.border_strong};
}}

/* ---- 28px Global Status Bar ---- */
QFrame#WieldStatusBar {{
    background-color: {t.surface_statusbar};
    border-top: 1px solid {t.border_hairline};
}}

QFrame#WieldStatusBar[privacyLock="true"] {{
    background-color: {t.status_offline_lock_bg};
    border-top: 1px solid {t.status_offline_lock_border};
}}

QFrame#WieldStatusSep {{
    background-color: {t.border_hairline};
    max-width: 1px;
    min-width: 1px;
    margin: 5px 2px;
}}

QLabel#WieldStatusGateway {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 12px;
    font-weight: 600;
    color: {t.text_secondary};
    background: transparent;
}}

QLabel#WieldStatusGateway[gatewayState="online"] {{
    color: {t.status_ok};
}}

QLabel#WieldStatusGateway[gatewayState="connecting"] {{
    color: {t.status_warn};
}}

QLabel#WieldStatusGateway[gatewayState="error"] {{
    color: {t.status_err};
}}

QLabel#WieldStatusModel,
QLabel#WieldStatusVramLabel {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 12px;
    color: {t.text_secondary};
    background: transparent;
}}

QLabel#WieldStatusVramLabel[vramLevel="warn"] {{
    color: {t.status_warn};
    font-weight: 600;
}}

QLabel#WieldStatusVramLabel[vramLevel="err"] {{
    color: {t.status_err};
    font-weight: 600;
}}

QPushButton#WieldPrivacyLockButton {{
    background-color: {t.surface_subtle};
    color: {t.text_secondary};
    border: 1px solid {t.border_hairline};
    border-radius: 4px;
    padding: 1px 8px;
    font-size: 12px;
    font-weight: 600;
}}

QPushButton#WieldPrivacyLockButton:hover {{
    color: {t.text_primary};
    border: 1px solid {t.border_strong};
}}

QPushButton#WieldPrivacyLockButton[privacyLock="true"] {{
    background-color: {t.status_offline_lock_bg};
    color: {t.status_offline_lock};
    border: 1px solid {t.status_offline_lock_border};
}}

QProgressBar#WieldVramBar {{
    background-color: {t.surface_subtle};
    border: 1px solid {t.border_hairline};
    border-radius: 4px;
    text-align: center;
}}

QProgressBar#WieldVramBar::chunk {{
    background-color: {t.status_ok};
    border-radius: 3px;
}}

QProgressBar#WieldVramBar[vramLevel="warn"]::chunk {{
    background-color: {t.status_warn};
}}

QProgressBar#WieldVramBar[vramLevel="err"]::chunk {{
    background-color: {t.status_err};
}}

QPushButton#WieldPanicVramButton,
QPushButton#WieldStatusJobsButton {{
    background-color: transparent;
    color: {t.text_secondary};
    border: 1px solid {t.border_hairline};
    border-radius: 4px;
    padding: 1px 7px;
    font-size: 12px;
}}

QPushButton#WieldPanicVramButton:hover {{
    color: {t.status_err};
    border: 1px solid {t.status_err};
    background-color: {t.surface_subtle};
}}

QPushButton#WieldStatusJobsButton:hover {{
    color: {t.text_primary};
    border: 1px solid {t.border_strong};
    background-color: {t.surface_subtle};
}}

QPushButton#WieldStatusJobsButton[hasActiveJobs="true"] {{
    background-color: {t.accent_subtle};
    color: {t.accent_primary};
    border: 1px solid {t.accent_primary};
}}

QToolButton#WieldStatusPaneButton {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: 4px;
    padding: 1px;
}}

QToolButton#WieldStatusPaneButton:hover {{
    background-color: {t.surface_subtle};
}}

QToolButton#WieldStatusPaneButton:checked {{
    background-color: {t.accent_subtle};
}}

/* ---- Scrollbars & Inputs ---- */
QScrollBar:vertical {{
    background: transparent;
    width: 8px;
    margin: 2px;
}}

QScrollBar::handle:vertical {{
    background: {t.border_strong};
    border-radius: 4px;
    min-height: 28px;
}}

QScrollBar::add-line:vertical,
QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical,
QScrollBar::sub-page:vertical {{
    background: transparent;
    height: 0px;
}}

QToolTip {{
    background-color: {t.surface_elevated};
    color: {t.text_primary};
    border: 1px solid {t.border_strong};
    border-radius: 6px;
    padding: 4px 8px;
    font-size: 12px;
}}
"""


def _build_qt_palette(tokens: WieldColorTokens) -> QPalette:
    palette = QPalette()
    bg = QColor(tokens.surface_solid_backdrop)
    base = QColor(tokens.surface_elevated)
    text = QColor(tokens.text_primary)
    muted = QColor(tokens.text_muted)
    accent = QColor(tokens.accent_primary)
    accent_text = QColor(tokens.accent_text)

    palette.setColor(QPalette.ColorRole.Window, bg)
    palette.setColor(QPalette.ColorRole.WindowText, text)
    palette.setColor(QPalette.ColorRole.Base, base)
    palette.setColor(QPalette.ColorRole.AlternateBase, bg)
    palette.setColor(QPalette.ColorRole.ToolTipBase, base)
    palette.setColor(QPalette.ColorRole.ToolTipText, text)
    palette.setColor(QPalette.ColorRole.Text, text)
    palette.setColor(QPalette.ColorRole.Button, base)
    palette.setColor(QPalette.ColorRole.ButtonText, text)
    palette.setColor(QPalette.ColorRole.Highlight, accent)
    palette.setColor(QPalette.ColorRole.HighlightedText, accent_text)
    palette.setColor(QPalette.ColorRole.PlaceholderText, muted)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, muted)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, muted)
    return palette


def _detect_system_resolved_theme() -> ResolvedTheme:
    hints = QGuiApplication.styleHints()
    if hints is not None:
        scheme = hints.colorScheme()
        if scheme == Qt.ColorScheme.Dark:
            return "dark"
        if scheme == Qt.ColorScheme.Light:
            return "light"
    return "dark"


class WieldTheme(QObject):
    """Central MIT semantic theme engine managing tokens, Qt color scheme, and compiled QSS."""

    theme_changed = Signal(str)

    def __init__(
        self,
        *,
        mode: ThemeMode = "system",
        use_system_accent: bool = True,
        accent_override: str | None = None,
        backdrop_enabled: bool = False,
        chrome_backend: WindowChromeBackend | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._chrome_backend = chrome_backend if chrome_backend is not None else create_window_chrome_backend()
        self._mode: ThemeMode = mode
        self._use_system_accent = use_system_accent
        self._accent_override = accent_override
        self._backdrop_enabled = backdrop_enabled
        self._high_contrast = self._chrome_backend.is_high_contrast()
        self._reduced_motion = self._chrome_backend.prefers_reduced_motion()
        self._resolved: ResolvedTheme = self._resolve_mode(mode)
        self._tokens: WieldColorTokens = self._compute_tokens()
        self._compiled_qss: str = compile_wield_qss(self._tokens)

    @property
    def mode(self) -> ThemeMode:
        return self._mode

    @property
    def resolved_theme(self) -> ResolvedTheme:
        return self._resolved

    @property
    def is_dark(self) -> bool:
        return self._resolved == "dark"

    @property
    def tokens(self) -> WieldColorTokens:
        return self._tokens

    @property
    def token_map(self) -> Mapping[str, str]:
        return self._tokens.as_dict()

    @property
    def backdrop_enabled(self) -> bool:
        return self._backdrop_enabled

    @property
    def high_contrast(self) -> bool:
        return self._high_contrast

    @property
    def reduced_motion(self) -> bool:
        return self._reduced_motion

    @property
    def use_system_accent(self) -> bool:
        return self._use_system_accent

    def _resolve_mode(self, mode: ThemeMode) -> ResolvedTheme:
        if mode == "light":
            return "light"
        if mode == "dark":
            return "dark"
        return _detect_system_resolved_theme()

    def _effective_raw_accent(self) -> str | None:
        if self._accent_override:
            return self._accent_override
        if self._use_system_accent:
            return self._chrome_backend.read_system_accent_hex()
        return None

    def _compute_tokens(self) -> WieldColorTokens:
        return build_color_tokens(
            self._resolved,
            accent_hex=self._effective_raw_accent(),
            backdrop_enabled=self._backdrop_enabled,
            high_contrast=self._high_contrast,
        )

    def compile_qss(self) -> str:
        """Return the compiled QSS stylesheet for the active token set."""
        return self._compiled_qss

    def _sync_qt_color_scheme(self, mode: ThemeMode) -> None:
        hints = QGuiApplication.styleHints()
        if hints is None:
            return
        setter = getattr(hints, "setColorScheme", None)
        if setter is None:
            return
        scheme_map = {
            "system": Qt.ColorScheme.Unknown,
            "light": Qt.ColorScheme.Light,
            "dark": Qt.ColorScheme.Dark,
        }
        setter(scheme_map[mode])

    def _rebuild_and_notify(self, *, app: QApplication | None = None, clear_icons: bool = True) -> None:
        self._tokens = self._compute_tokens()
        self._compiled_qss = compile_wield_qss(self._tokens)
        if clear_icons:
            clear_icon_cache()
        if app is not None:
            self.apply_to_application(app)
        self.theme_changed.emit(self._resolved)

    def set_mode(self, mode: ThemeMode, *, app: QApplication | None = None) -> ResolvedTheme:
        """Switch between `system`, `light`, and `dark` with zero flicker and QSS refresh."""
        if mode not in ("system", "light", "dark"):
            raise ValueError(f"Unsupported theme mode: {mode!r}")
        self._mode = mode
        self._sync_qt_color_scheme(mode)
        self._resolved = self._resolve_mode(mode)
        target_app = app
        if target_app is None:
            inst = QApplication.instance()
            if isinstance(inst, QApplication):
                target_app = inst
        self._rebuild_and_notify(app=target_app, clear_icons=True)
        return self._resolved

    def set_backdrop_enabled(self, enabled: bool, *, app: QApplication | None = None) -> None:
        """Toggle transparent backdrop surface (Win11 Mica Alt/Mica) vs solid Win10/offscreen fallback."""
        if self._backdrop_enabled == enabled:
            return
        self._backdrop_enabled = enabled
        target_app = app
        if target_app is None:
            inst = QApplication.instance()
            if isinstance(inst, QApplication):
                target_app = inst
        self._rebuild_and_notify(app=target_app, clear_icons=False)

    def set_use_system_accent(
        self,
        enabled: bool,
        *,
        accent_override: str | None = None,
        app: QApplication | None = None,
    ) -> None:
        """Configure whether `accent.primary` follows Windows DWM AccentColor or Wield cobalt blue."""
        self._use_system_accent = enabled
        self._accent_override = accent_override
        target_app = app
        if target_app is None:
            inst = QApplication.instance()
            if isinstance(inst, QApplication):
                target_app = inst
        self._rebuild_and_notify(app=target_app, clear_icons=True)

    def apply_to_application(self, app: QApplication) -> str:
        """Configure Qt style (`windows11` on Win11, `Fusion` fallback), color scheme, palette, and QSS."""
        available = {k.lower(): k for k in QStyleFactory.keys()}
        if self._chrome_backend.is_windows_11 and "windows11" in available:
            app.setStyle(available["windows11"])
        elif "fusion" in available:
            app.setStyle(available["fusion"])

        self._sync_qt_color_scheme(self._mode)
        app.setPalette(_build_qt_palette(self._tokens))
        app.setStyleSheet(self._compiled_qss)
        return self._compiled_qss
