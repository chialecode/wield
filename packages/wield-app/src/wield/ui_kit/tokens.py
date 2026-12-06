"""Pure-Python semantic design tokens, WCAG AA accent calibration, and QSS compiler.

Kept strictly free of `PySide6` imports so token calculations, contrast checks, and QSS
compilation can be imported and unit-tested on minimal headless Linux CI runners without
`libEGL.so.1` or any Qt GUI dependency.

Visual direction (`docs/ui.md#tokens`):
- Calm, minimal, border-light, neutral monochrome-first desktop workbench.
- Tonal surface layering (`rail` -> `sidebar` -> `canvas`) and generous spacing replace
  stacked `1px` wireframes.
- Restrained low-saturation slate-cobalt accent (`#3B66B8` light / `#6B92DC` dark) reserved
  for the primary CTA and slim playback progress bar; Windows DWM accent following is opt-in
  (`follow_system_accent=False` by default) and gently chroma-clamped when enabled.
"""

from __future__ import annotations

import colorsys
from dataclasses import dataclass
from typing import Literal

ThemeMode = Literal["system", "light", "dark"]
ResolvedTheme = Literal["light", "dark"]

DEFAULT_ACCENT_LIGHT = "#3B66B8"  # Restrained slate-cobalt (contrast ~5.56:1 on #FFFFFF)
DEFAULT_ACCENT_DARK = "#6B92DC"  # Restrained slate-cobalt for dark canvas (contrast ~5.93:1 on #141416)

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


def temper_system_accent(accent_hex: str, *, dark: bool) -> str:
    """Gently clamp extreme chroma/red saturation on user/system accent colors so UI stays calm."""
    try:
        r, g, b = _parse_hex_rgb(accent_hex)
    except ValueError:
        return DEFAULT_ACCENT_DARK if dark else DEFAULT_ACCENT_LIGHT

    h, lightness, sat = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)
    # Clamp screaming crimson/red/orange hues tighter than calm blues/teals.
    is_warm_red = h < 0.08 or h > 0.90
    max_sat = (0.44 if dark else 0.46) if is_warm_red else (0.62 if dark else 0.58)
    clamped_sat = min(sat, max_sat)
    if clamped_sat == sat:
        return _format_hex_rgb(r, g, b)

    nr, ng, nb = colorsys.hls_to_rgb(h, lightness, clamped_sat)
    return _format_hex_rgb(round(nr * 255.0), round(ng * 255.0), round(nb * 255.0))


def calibrate_accent_for_wcag_aa(
    accent_hex: str,
    *,
    dark: bool,
    min_ratio: float = 4.5,
) -> str:
    """Adjust `accent_hex` luminance until it meets WCAG AA (`>= 4.5:1`) against theme surface."""
    surface_bg = "#222226" if dark else "#FFFFFF"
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
        hover = _format_hex_rgb(*_blend_rgb(rgb, (255, 255, 255), 0.12))
        pressed = _format_hex_rgb(*_blend_rgb(rgb, (0, 0, 0), 0.14))
    else:
        hover = _format_hex_rgb(*_blend_rgb(rgb, (0, 0, 0), 0.10))
        pressed = _format_hex_rgb(*_blend_rgb(rgb, (0, 0, 0), 0.20))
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
    surface_hover: str
    surface_selected: str
    surface_rail: str
    surface_sidebar: str
    surface_titlebar: str
    surface_statusbar: str
    surface_video_stage: str
    text_primary: str
    text_secondary: str
    text_muted: str
    border_hairline: str
    border_strong: str
    border_hairline_solid: str
    border_strong_solid: str
    status_ok: str
    status_warn: str
    status_err: str
    status_err_muted: str
    status_err_hover_bg: str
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
            "surface.hover": self.surface_hover,
            "surface.selected": self.surface_selected,
            "surface.rail": self.surface_rail,
            "surface.sidebar": self.surface_sidebar,
            "surface.titlebar": self.surface_titlebar,
            "surface.statusbar": self.surface_statusbar,
            "surface.videoStage": self.surface_video_stage,
            "text.primary": self.text_primary,
            "text.secondary": self.text_secondary,
            "text.muted": self.text_muted,
            "border.hairline": self.border_hairline,
            "border.strong": self.border_strong,
            "border.hairlineSolid": self.border_hairline_solid,
            "border.strongSolid": self.border_strong_solid,
            "status.ok": self.status_ok,
            "status.warn": self.status_warn,
            "status.err": self.status_err,
            "status.errMuted": self.status_err_muted,
            "status.errHoverBg": self.status_err_hover_bg,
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
    "surface.hover",
    "surface.selected",
    "text.primary",
    "text.secondary",
    "text.muted",
    "border.hairline",
    "status.ok",
    "status.warn",
    "status.err",
    "status.errMuted",
    "status.errHoverBg",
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
    """Build calibrated calm neutral-first `WieldColorTokens` for Light or Dark mode."""
    dark = resolved == "dark"
    if accent_hex:
        tempered = temper_system_accent(accent_hex, dark=dark)
        accent_primary = calibrate_accent_for_wcag_aa(tempered, dark=dark)
    else:
        default_raw = DEFAULT_ACCENT_DARK if dark else DEFAULT_ACCENT_LIGHT
        accent_primary = calibrate_accent_for_wcag_aa(default_raw, dark=dark)

    accent_hover, accent_pressed = _derive_hover_pressed(accent_primary, dark=dark)
    accent_text = "#FFFFFF" if contrast_ratio("#FFFFFF", accent_primary) >= 4.5 else "#111111"

    if dark:
        solid_backdrop = "#101012" if high_contrast else "#141416"
        surface_backdrop = "transparent" if (backdrop_enabled and not high_contrast) else solid_backdrop
        surface_rail = "#121214" if high_contrast else "#161618"
        surface_sidebar = "#18181B" if high_contrast else "#1B1B1E"
        surface_canvas = "#101012" if high_contrast else "#141416"
        surface_elevated = "#222226"
        surface_titlebar = "#121214" if high_contrast else "#161618"
        surface_statusbar = "#121214" if high_contrast else "#161618"
        surface_subtle = "rgba(255, 255, 255, 0.04)"
        surface_hover = "rgba(255, 255, 255, 0.06)"
        surface_selected = "rgba(255, 255, 255, 0.10)"
        border_hairline = "#FFFFFF" if high_contrast else "rgba(255, 255, 255, 0.06)"
        border_strong = "#FFFFFF" if high_contrast else "rgba(255, 255, 255, 0.13)"
        border_hairline_solid = "#FFFFFF" if high_contrast else "#252529"
        border_strong_solid = "#FFFFFF" if high_contrast else "#3A3A40"
        status_err = "#D48A8A"
        offline_lock = "#2DD4BF"
        return WieldColorTokens(
            resolved_theme="dark",
            surface_backdrop=surface_backdrop,
            surface_solid_backdrop=solid_backdrop,
            surface_canvas=surface_canvas,
            surface_elevated=surface_elevated,
            surface_subtle=surface_subtle,
            surface_hover=surface_hover,
            surface_selected=surface_selected,
            surface_rail=surface_rail,
            surface_sidebar=surface_sidebar,
            surface_titlebar=surface_titlebar,
            surface_statusbar=surface_statusbar,
            surface_video_stage="#0E0E10",
            text_primary="#F3F3F3",
            text_secondary="#A1A1AA",
            text_muted="#82828E",
            border_hairline=border_hairline,
            border_strong=border_strong,
            border_hairline_solid=border_hairline_solid,
            border_strong_solid=border_strong_solid,
            status_ok="#6CCB5F",
            status_warn="#E5B84B",
            status_err=status_err,
            status_err_muted=status_err,
            status_err_hover_bg=_rgba_from_hex(status_err, 0.14),
            status_offline_lock=offline_lock,
            status_offline_lock_bg=_rgba_from_hex(offline_lock, 0.14),
            status_offline_lock_border=_rgba_from_hex(offline_lock, 0.36),
            accent_primary=accent_primary,
            accent_hover=accent_hover,
            accent_pressed=accent_pressed,
            accent_subtle=_rgba_from_hex(accent_primary, 0.15),
            accent_text=accent_text,
            close_hover_bg="#C94A4A",
            close_hover_text="#FFFFFF",
        )

    solid_backdrop = "#FFFFFF" if high_contrast else "#F5F5F6"
    surface_backdrop = "transparent" if (backdrop_enabled and not high_contrast) else solid_backdrop
    surface_rail = "#F5F5F6"
    surface_sidebar = "#FFFFFF" if high_contrast else "#FAFAFB"
    surface_canvas = "#FFFFFF"
    surface_elevated = "#FFFFFF"
    surface_titlebar = "#F5F5F6"
    surface_statusbar = "#F5F5F6"
    surface_subtle = "rgba(0, 0, 0, 0.035)"
    surface_hover = "rgba(0, 0, 0, 0.045)"
    surface_selected = "rgba(0, 0, 0, 0.075)"
    border_hairline = "#1A1A1A" if high_contrast else "rgba(0, 0, 0, 0.06)"
    border_strong = "#1A1A1A" if high_contrast else "rgba(0, 0, 0, 0.13)"
    border_hairline_solid = "#111111" if high_contrast else "#EBEBEF"
    border_strong_solid = "#111111" if high_contrast else "#D6D6DE"
    status_err = "#B35656"
    offline_lock = "#0F766E"
    return WieldColorTokens(
        resolved_theme="light",
        surface_backdrop=surface_backdrop,
        surface_solid_backdrop=solid_backdrop,
        surface_canvas=surface_canvas,
        surface_elevated=surface_elevated,
        surface_subtle=surface_subtle,
        surface_hover=surface_hover,
        surface_selected=surface_selected,
        surface_rail=surface_rail,
        surface_sidebar=surface_sidebar,
        surface_titlebar=surface_titlebar,
        surface_statusbar=surface_statusbar,
        surface_video_stage="#111113",
        text_primary="#1A1A1A",
        text_secondary="#5C5C5C",
        text_muted="#767676",
        border_hairline=border_hairline,
        border_strong=border_strong,
        border_hairline_solid=border_hairline_solid,
        border_strong_solid=border_strong_solid,
        status_ok="#107C10",
        status_warn="#9D5D00",
        status_err=status_err,
        status_err_muted=status_err,
        status_err_hover_bg=_rgba_from_hex(status_err, 0.10),
        status_offline_lock=offline_lock,
        status_offline_lock_bg=_rgba_from_hex(offline_lock, 0.10),
        status_offline_lock_border=_rgba_from_hex(offline_lock, 0.30),
        accent_primary=accent_primary,
        accent_hover=accent_hover,
        accent_pressed=accent_pressed,
        accent_subtle=_rgba_from_hex(accent_primary, 0.12),
        accent_text=accent_text,
        close_hover_bg="#C94A4A",
        close_hover_text="#FFFFFF",
    )


def compile_wield_qss(tokens: WieldColorTokens) -> str:
    """Compile semantic `WieldColorTokens` into calm, border-light global QSS for the 5-region workbench."""
    t = tokens
    return f"""
/* Wield Native Zero-WebView Calm Neutral Theme ({t.resolved_theme}) */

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

/* ---- 40px Custom Frameless Titlebar (minimal, border-light) ---- */
QFrame#WieldTitleBar {{
    background-color: {t.surface_titlebar};
    border-bottom: 1px solid {t.border_hairline_solid};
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
    font-weight: 500;
    color: {t.text_secondary};
    background: transparent;
}}

QLabel#WieldPrivacyBadge {{
    font-size: 12px;
    font-weight: 600;
    color: {t.status_offline_lock};
    background-color: {t.status_offline_lock_bg};
    border: none;
    border-radius: 5px;
    padding: 2px 8px;
}}

QToolButton#WieldIconButton,
QPushButton#WieldTitleActionButton {{
    background: transparent;
    color: {t.text_secondary};
    border: none;
    border-radius: 7px;
    padding: 4px 6px;
    font-size: 12px;
}}

QToolButton#WieldIconButton:hover,
QPushButton#WieldTitleActionButton:hover {{
    background-color: {t.surface_hover};
    color: {t.text_primary};
}}

QToolButton#WieldIconButton:checked {{
    background-color: {t.surface_selected};
    color: {t.text_primary};
    border: none;
}}

QToolButton#WieldIconButton:disabled,
QPushButton#WieldTitleActionButton:disabled {{
    color: {t.text_muted};
}}

QToolButton#WieldDangerIconButton,
QPushButton#WieldDangerButton {{
    background: transparent;
    color: {t.text_secondary};
    border: none;
    border-radius: 7px;
    padding: 4px 8px;
    font-size: 13px;
}}

QToolButton#WieldDangerIconButton:hover,
QPushButton#WieldDangerButton:hover {{
    background-color: {t.status_err_hover_bg};
    color: {t.status_err};
    border: none;
}}

QToolButton#WieldDangerIconButton:disabled,
QPushButton#WieldDangerButton:disabled {{
    color: {t.text_muted};
}}

QToolButton#WieldIconButton:focus,
QToolButton#WieldDangerIconButton:focus,
QPushButton#WieldDangerButton:focus,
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
    background-color: {t.surface_hover};
}}

QPushButton#WieldCloseButton:hover {{
    background-color: {t.close_hover_bg};
    color: {t.close_hover_text};
}}

/* ---- Region 1: 52px Left Icon Activity Rail (neutral monochrome pill) ---- */
QFrame#WieldActivityRail {{
    background-color: {t.surface_rail};
    border-right: 1px solid {t.border_hairline_solid};
}}

QFrame#WieldRailDivider {{
    background-color: {t.border_hairline};
    max-height: 1px;
    min-height: 1px;
}}

QPushButton#WieldRailButton {{
    background: transparent;
    border: none;
    border-radius: 10px;
    padding: 0px;
}}

QPushButton#WieldRailButton:hover {{
    background-color: {t.surface_hover};
}}

QPushButton#WieldRailButton:checked {{
    background-color: {t.surface_selected};
    border: none;
}}

/* ---- Regions 2, 3, 4, 5: Sidebars, Main Panel, Bottom Bar ---- */
QWidget#WieldBodyRow,
QWidget#WieldCenterContainer,
QSplitter#WieldMainSplitter {{
    background-color: {t.surface_canvas};
}}

QSplitter#WieldMainSplitter::handle {{
    background-color: {t.border_hairline_solid};
    width: 1px;
}}

QSplitter#WieldMainSplitter::handle:hover {{
    background-color: {t.border_strong_solid};
}}

QFrame#WieldLeftSidebar {{
    background-color: {t.surface_sidebar};
    border: none;
}}

QFrame#WieldRightSidebar {{
    background-color: {t.surface_sidebar};
    border: none;
}}

QFrame#WieldMainPanel {{
    background-color: {t.surface_canvas};
}}

QFrame#WieldBottomBar {{
    background-color: {t.surface_canvas};
    border-top: 1px solid {t.border_hairline_solid};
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
    border-radius: 10px;
}}

QFrame#WieldSubtlePanel {{
    background-color: {t.surface_subtle};
    border: none;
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
    border: none;
    border-radius: 7px;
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
    border: none;
    border-radius: 7px;
    padding: 6px 12px;
    font-size: 13px;
}}

QPushButton#WieldSubtleButton:hover {{
    background-color: {t.surface_hover};
}}

QPushButton#WieldSubtleButton:disabled {{
    color: {t.text_muted};
}}

/* ---- 28px Global Status Bar (quiet, borderless) ---- */
QFrame#WieldStatusBar {{
    background-color: {t.surface_statusbar};
    border-top: 1px solid {t.border_hairline_solid};
}}

QFrame#WieldStatusBar[privacyLock="true"] {{
    background-color: {t.status_offline_lock_bg};
    border-top: 1px solid {t.status_offline_lock_border};
}}

QFrame#WieldStatusSep {{
    background-color: {t.border_hairline};
    max-width: 1px;
    min-width: 1px;
    margin: 6px 2px;
}}

QLabel#WieldStatusGateway {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 12px;
    font-weight: 500;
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
    background: transparent;
    color: {t.text_secondary};
    border: none;
    border-radius: 5px;
    padding: 1px 8px;
    font-size: 12px;
    font-weight: 500;
}}

QPushButton#WieldPrivacyLockButton:hover {{
    color: {t.text_primary};
    background-color: {t.surface_hover};
}}

QPushButton#WieldPrivacyLockButton[privacyLock="true"] {{
    background-color: {t.status_offline_lock_bg};
    color: {t.status_offline_lock};
    border: none;
    font-weight: 600;
}}

QProgressBar#WieldVramBar {{
    background-color: {t.surface_selected};
    border: none;
    border-radius: 3px;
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
    background: transparent;
    color: {t.text_secondary};
    border: none;
    border-radius: 5px;
    padding: 1px 7px;
    font-size: 12px;
}}

QPushButton#WieldPanicVramButton:hover {{
    color: {t.status_err};
    background-color: {t.status_err_hover_bg};
}}

QPushButton#WieldStatusJobsButton:hover {{
    color: {t.text_primary};
    background-color: {t.surface_hover};
}}

QPushButton#WieldStatusJobsButton[hasActiveJobs="true"] {{
    background-color: {t.surface_selected};
    color: {t.text_primary};
    border: none;
    font-weight: 600;
}}

QToolButton#WieldStatusPaneButton {{
    background: transparent;
    border: none;
    border-radius: 5px;
    padding: 1px;
}}

QToolButton#WieldStatusPaneButton:hover {{
    background-color: {t.surface_hover};
}}

QToolButton#WieldStatusPaneButton:checked {{
    background-color: {t.surface_selected};
}}

/* ---- Scrollbars, Menus & Tooltips ---- */
QScrollBar:vertical {{
    background: transparent;
    width: 7px;
    margin: 2px;
}}

QScrollBar::handle:vertical {{
    background: {t.border_strong};
    border-radius: 3px;
    min-height: 28px;
}}

QScrollBar::add-line:vertical,
QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical,
QScrollBar::sub-page:vertical {{
    background: transparent;
    height: 0px;
}}

QMenu {{
    background-color: {t.surface_elevated};
    color: {t.text_primary};
    border: 1px solid {t.border_hairline};
    border-radius: 8px;
    padding: 4px;
}}

QMenu::item {{
    padding: 6px 14px;
    border-radius: 5px;
}}

QMenu::item:selected {{
    background-color: {t.surface_selected};
    color: {t.text_primary};
}}

QMenu::separator {{
    height: 1px;
    background-color: {t.border_hairline_solid};
    margin: 4px 8px;
}}

QToolTip {{
    background-color: {t.surface_elevated};
    color: {t.text_primary};
    border: 1px solid {t.border_hairline};
    border-radius: 6px;
    padding: 4px 8px;
    font-size: 12px;
}}
"""
