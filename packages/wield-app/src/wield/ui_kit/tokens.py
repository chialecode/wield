"""Pure-Python semantic design tokens, WCAG AA accent calibration, and QSS compiler.

Kept strictly free of `PySide6` imports so token calculations, contrast checks, and QSS
compilation can be imported and unit-tested on minimal headless Linux CI runners without
`libEGL.so.1` or any Qt GUI dependency.

Visual direction (`docs/ui.md#tokens`):
- Authentic Apple macOS Sequoia / Apple HIG calm, neutral, border-light desktop workbench.
- Light ("Apple Neutral Alabaster & Pure White"): true-neutral alabaster chrome (`#F5F5F7`),
  recessed activity rail (`#F2F2F4`) with crisp lifted `#FFFFFF` active pill, neutral sidebar
  (`#F6F6F8`), and pure crisp `#FFFFFF` content canvas & cards — zero Tailwind blue-slate cast.
- Dark ("Apple Dark Graphite"): true-neutral dark graphite chrome (`#1C1C1E`) with lifted
  `#2E2E32` active rail pill, `#1F1F22` sidebar, `#161618` canvas, and `#242426` floating cards
  with whisper-light `rgba(255, 255, 255, 0.08)` highlights — zero navy/obsidian blue tint.
- Crafted 4-tier button hierarchy (`primary` monochrome Apple ink pill, `secondary` NSButton bezel,
  `tonal` neutral graphite smoke pill, `ghost`, plus `danger` / `danger-ghost`).
- Sparing Apple System Blue (`#0066CC` light / `#409CFF` dark) reserved like jewelry for focus
  rings, checked checkboxes, scrubbers, and subtle links; Windows DWM accent following is opt-in
  (`follow_system_accent=False` by default) and chroma-clamped + WCAG AA calibrated when enabled.
"""

from __future__ import annotations

import colorsys
from dataclasses import dataclass
from typing import Literal

ThemeMode = Literal["system", "light", "dark"]
ResolvedTheme = Literal["light", "dark"]

DEFAULT_ACCENT_LIGHT = "#0066CC"  # Apple System Blue (5.57:1 on #FFFFFF; 5.11:1 on #F5F5F7)
DEFAULT_ACCENT_DARK = "#409CFF"  # Apple HIG Accessible Dark Blue (6.38:1 on #161618; 5.47:1 on #242426)
DEFAULT_ACCENT_DARK_CTA = "#F5F5F7"  # Apple Pro Monochrome Alabaster CTA fill in dark mode (15.46:1 with #1D1D1F)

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
    max_sat = (0.44 if dark else 0.46) if is_warm_red else (0.66 if dark else 0.62)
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
    """Adjust `accent_hex` luminance until it meets WCAG AA (`>= 4.5:1`) against elevated surface."""
    surface_bg = "#242426" if dark else "#FFFFFF"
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


def _calibrate_white_on_fill(hex_color: str, *, min_ratio: float = 4.5) -> str:
    """Darken `hex_color` just enough so `#FFFFFF` text on top meets WCAG AA (`>= 4.5:1`)."""
    rgb = _parse_hex_rgb(hex_color)
    if contrast_ratio("#FFFFFF", _format_hex_rgb(*rgb)) >= min_ratio:
        return _format_hex_rgb(*rgb)
    lo, hi = 0.0, 1.0
    best = "#1D1D1F"
    for _ in range(18):
        mid = (lo + hi) / 2.0
        candidate = _format_hex_rgb(*_blend_rgb(rgb, (0, 0, 0), mid))
        if contrast_ratio("#FFFFFF", candidate) >= min_ratio:
            best = candidate
            hi = mid
        else:
            lo = mid
    return best


def _derive_hover_pressed(hex_color: str, *, dark: bool) -> tuple[str, str]:
    rgb = _parse_hex_rgb(hex_color)
    if dark:
        hover = _format_hex_rgb(*_blend_rgb(rgb, (255, 255, 255), 0.16))
        pressed = _format_hex_rgb(*_blend_rgb(rgb, (0, 0, 0), 0.18))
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
    surface_hover: str
    surface_selected: str
    surface_rail: str
    surface_rail_active: str
    surface_sidebar: str
    surface_titlebar: str
    surface_statusbar: str
    surface_video_stage: str
    text_primary: str
    text_secondary: str
    text_muted: str
    border_hairline: str
    border_subtle: str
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
    # Layered surface & crafted control tokens
    surface_card: str
    surface_input: str
    surface_input_hover: str
    surface_input_focus: str
    surface_control: str
    surface_control_hover: str
    surface_control_pressed: str
    border_control: str
    border_control_bottom: str
    accent_soft: str
    accent_soft_hover: str
    accent_soft_pressed: str
    accent_cta_bg: str
    accent_cta_hover: str
    accent_cta_pressed: str
    accent_cta_text: str
    accent_cta_border_bottom: str
    status_ok_bg: str
    status_warn_bg: str
    status_err_bg: str

    def as_dict(self) -> dict[str, str]:
        """Return canonical dot-separated semantic token map from `docs/ui.md#tokens`."""
        return {
            "surface.backdrop": self.surface_backdrop,
            "surface.solidBackdrop": self.surface_solid_backdrop,
            "surface.canvas": self.surface_canvas,
            "surface.elevated": self.surface_elevated,
            "surface.card": self.surface_card,
            "surface.input": self.surface_input,
            "surface.inputHover": self.surface_input_hover,
            "surface.inputFocus": self.surface_input_focus,
            "surface.control": self.surface_control,
            "surface.controlHover": self.surface_control_hover,
            "surface.controlPressed": self.surface_control_pressed,
            "surface.subtle": self.surface_subtle,
            "surface.hover": self.surface_hover,
            "surface.selected": self.surface_selected,
            "surface.rail": self.surface_rail,
            "surface.railActive": self.surface_rail_active,
            "surface.sidebar": self.surface_sidebar,
            "surface.titlebar": self.surface_titlebar,
            "surface.statusbar": self.surface_statusbar,
            "surface.videoStage": self.surface_video_stage,
            "text.primary": self.text_primary,
            "text.secondary": self.text_secondary,
            "text.muted": self.text_muted,
            "border.hairline": self.border_hairline,
            "border.subtle": self.border_subtle,
            "border.strong": self.border_strong,
            "border.control": self.border_control,
            "border.controlBottom": self.border_control_bottom,
            "border.hairlineSolid": self.border_hairline_solid,
            "border.strongSolid": self.border_strong_solid,
            "status.ok": self.status_ok,
            "status.okBg": self.status_ok_bg,
            "status.warn": self.status_warn,
            "status.warnBg": self.status_warn_bg,
            "status.err": self.status_err,
            "status.errBg": self.status_err_bg,
            "status.errMuted": self.status_err_muted,
            "status.errHoverBg": self.status_err_hover_bg,
            "status.offlineLock": self.status_offline_lock,
            "status.offlineLockBg": self.status_offline_lock_bg,
            "status.offlineLockBorder": self.status_offline_lock_border,
            "accent.primary": self.accent_primary,
            "accent.hover": self.accent_hover,
            "accent.pressed": self.accent_pressed,
            "accent.subtle": self.accent_subtle,
            "accent.soft": self.accent_soft,
            "accent.softHover": self.accent_soft_hover,
            "accent.softPressed": self.accent_soft_pressed,
            "accent.text": self.accent_text,
            "accent.ctaBg": self.accent_cta_bg,
            "accent.ctaHover": self.accent_cta_hover,
            "accent.ctaPressed": self.accent_cta_pressed,
            "accent.ctaText": self.accent_cta_text,
            "accent.ctaBorderBottom": self.accent_cta_border_bottom,
        }


REQUIRED_SEMANTIC_TOKEN_KEYS: tuple[str, ...] = (
    "surface.backdrop",
    "surface.canvas",
    "surface.elevated",
    "surface.card",
    "surface.input",
    "surface.control",
    "surface.subtle",
    "surface.hover",
    "surface.selected",
    "text.primary",
    "text.secondary",
    "text.muted",
    "border.hairline",
    "border.control",
    "status.ok",
    "status.warn",
    "status.err",
    "status.errMuted",
    "status.errHoverBg",
    "status.offlineLock",
    "accent.primary",
    "accent.soft",
    "accent.ctaBg",
)


def build_color_tokens(
    resolved: ResolvedTheme,
    *,
    accent_hex: str | None = None,
    backdrop_enabled: bool = False,
    high_contrast: bool = False,
) -> WieldColorTokens:
    """Build calibrated Apple macOS Sequoia neutral `WieldColorTokens` for Light or Dark mode."""
    dark = resolved == "dark"
    is_custom_accent = bool(accent_hex)
    if accent_hex:
        tempered = temper_system_accent(accent_hex, dark=dark)
        accent_primary = calibrate_accent_for_wcag_aa(tempered, dark=dark)
    else:
        default_raw = DEFAULT_ACCENT_DARK if dark else DEFAULT_ACCENT_LIGHT
        tempered = default_raw
        accent_primary = calibrate_accent_for_wcag_aa(default_raw, dark=dark)

    if dark:
        # Dark mode: Apple macOS Dark Graphite (true neutral graphite, zero navy cast)
        accent_soft = "#2C2C2E"
        accent_soft_hover = "#363639"
        accent_soft_pressed = "#404044"

        if not is_custom_accent:
            accent_hover = "#6BB3FF"
            accent_pressed = "#0A84FF"
            accent_cta_bg = DEFAULT_ACCENT_DARK_CTA
            accent_cta_hover = "#FFFFFF"
            accent_cta_pressed = "#E2E2E6"
            accent_cta_border_bottom = "#D1D1D6"
            accent_cta_text = "#1D1D1F"
        else:
            accent_hover, accent_pressed = _derive_hover_pressed(accent_primary, dark=True)
            accent_cta_bg = _calibrate_white_on_fill(tempered)
            cta_rgb = _parse_hex_rgb(accent_cta_bg)
            accent_cta_hover = _format_hex_rgb(*_blend_rgb(cta_rgb, (255, 255, 255), 0.12))
            accent_cta_pressed = _format_hex_rgb(*_blend_rgb(cta_rgb, (0, 0, 0), 0.16))
            accent_cta_border_bottom = _format_hex_rgb(*_blend_rgb(cta_rgb, (0, 0, 0), 0.28))
            accent_cta_text = "#FFFFFF" if contrast_ratio("#FFFFFF", accent_cta_bg) >= 4.5 else "#111113"

        accent_text = "#FFFFFF" if contrast_ratio("#FFFFFF", accent_primary) >= 4.5 else "#111113"

        solid_backdrop = "#121214" if high_contrast else "#1C1C1E"
        surface_backdrop = "transparent" if (backdrop_enabled and not high_contrast) else solid_backdrop
        surface_rail = "#121214" if high_contrast else "#1C1C1E"
        surface_rail_active = "#323236" if high_contrast else "#2E2E32"
        surface_sidebar = "#161618" if high_contrast else "#1F1F22"
        surface_canvas = "#101012" if high_contrast else "#161618"
        surface_elevated = "#242426"
        surface_card = "#242426"
        surface_input = "#2C2C2E"
        surface_input_hover = "#363639"
        surface_input_focus = "#222225"
        surface_control = "#2C2C2E"
        surface_control_hover = "#363639"
        surface_control_pressed = "#3F3F42"
        surface_titlebar = "#121214" if high_contrast else "#1C1C1E"
        surface_statusbar = "#121214" if high_contrast else "#1C1C1E"
        surface_subtle = "rgba(255, 255, 255, 0.04)"
        surface_hover = "rgba(255, 255, 255, 0.06)"
        surface_selected = "rgba(255, 255, 255, 0.10)"
        border_hairline = "#FFFFFF" if high_contrast else "rgba(255, 255, 255, 0.07)"
        border_subtle = "#FFFFFF" if high_contrast else "rgba(255, 255, 255, 0.08)"
        border_strong = "#FFFFFF" if high_contrast else "rgba(255, 255, 255, 0.14)"
        border_control = "#FFFFFF" if high_contrast else "rgba(255, 255, 255, 0.10)"
        border_control_bottom = "#FFFFFF" if high_contrast else "rgba(0, 0, 0, 0.42)"
        border_hairline_solid = "#FFFFFF" if high_contrast else "#2C2C2E"
        border_strong_solid = "#FFFFFF" if high_contrast else "#3A3A3C"
        status_ok = "#30D158"
        status_warn = "#FF9F0A"
        status_err = "#FF453A"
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
            surface_rail_active=surface_rail_active,
            surface_sidebar=surface_sidebar,
            surface_titlebar=surface_titlebar,
            surface_statusbar=surface_statusbar,
            surface_video_stage="#0C0C0E",
            text_primary="#F5F5F7",
            text_secondary="#AEAEB2",
            text_muted="#98989D",
            border_hairline=border_hairline,
            border_subtle=border_subtle,
            border_strong=border_strong,
            border_hairline_solid=border_hairline_solid,
            border_strong_solid=border_strong_solid,
            status_ok=status_ok,
            status_warn=status_warn,
            status_err=status_err,
            status_err_muted=status_err,
            status_err_hover_bg=_rgba_from_hex(status_err, 0.16),
            status_offline_lock=offline_lock,
            status_offline_lock_bg=_rgba_from_hex(offline_lock, 0.14),
            status_offline_lock_border=_rgba_from_hex(offline_lock, 0.34),
            accent_primary=accent_primary,
            accent_hover=accent_hover,
            accent_pressed=accent_pressed,
            accent_subtle=_rgba_from_hex(accent_primary, 0.14),
            accent_text=accent_text,
            close_hover_bg="#D70015",
            close_hover_text="#FFFFFF",
            surface_card=surface_card,
            surface_input=surface_input,
            surface_input_hover=surface_input_hover,
            surface_input_focus=surface_input_focus,
            surface_control=surface_control,
            surface_control_hover=surface_control_hover,
            surface_control_pressed=surface_control_pressed,
            border_control=border_control,
            border_control_bottom=border_control_bottom,
            accent_soft=accent_soft,
            accent_soft_hover=accent_soft_hover,
            accent_soft_pressed=accent_soft_pressed,
            accent_cta_bg=accent_cta_bg,
            accent_cta_hover=accent_cta_hover,
            accent_cta_pressed=accent_cta_pressed,
            accent_cta_text=accent_cta_text,
            accent_cta_border_bottom=accent_cta_border_bottom,
            status_ok_bg=_rgba_from_hex(status_ok, 0.14),
            status_warn_bg=_rgba_from_hex(status_warn, 0.14),
            status_err_bg=_rgba_from_hex(status_err, 0.15),
        )

    # Light mode: Apple macOS Sequoia Neutral Alabaster & Pure White (zero blue-slate cast)
    accent_soft = "#ECECEF"
    accent_soft_hover = "#E4E4E8"
    accent_soft_pressed = "#DADAE0"
    accent_text = "#FFFFFF" if contrast_ratio("#FFFFFF", accent_primary) >= 4.5 else "#1D1D1F"

    if not is_custom_accent:
        accent_hover = "#0055B3"
        accent_pressed = "#004499"
        accent_cta_bg = "#1D1D1F"
        accent_cta_hover = "#333336"
        accent_cta_pressed = "#000000"
        accent_cta_text = "#FFFFFF"
        accent_cta_border_bottom = "#000000"
    else:
        accent_hover, accent_pressed = _derive_hover_pressed(accent_primary, dark=False)
        accent_cta_bg = accent_primary
        accent_cta_hover = accent_hover
        accent_cta_pressed = accent_pressed
        accent_cta_text = accent_text
        accent_cta_border_bottom = accent_pressed

    solid_backdrop = "#FFFFFF" if high_contrast else "#F5F5F7"
    surface_backdrop = "transparent" if (backdrop_enabled and not high_contrast) else solid_backdrop
    surface_rail = "#FFFFFF" if high_contrast else "#F2F2F4"
    surface_rail_active = "#FFFFFF"
    surface_sidebar = "#FFFFFF" if high_contrast else "#F6F6F8"
    surface_canvas = "#FFFFFF"
    surface_elevated = "#FFFFFF"
    surface_card = "#FFFFFF"
    surface_input = "#EFEFF2"
    surface_input_hover = "#E8E8EC"
    surface_input_focus = "#FFFFFF"
    surface_control = "#FFFFFF"
    surface_control_hover = "#F8F8FA"
    surface_control_pressed = "#ECECF0"
    surface_titlebar = "#FFFFFF" if high_contrast else "#F5F5F7"
    surface_statusbar = "#FFFFFF" if high_contrast else "#F5F5F7"
    surface_subtle = "rgba(0, 0, 0, 0.032)"
    surface_hover = "rgba(0, 0, 0, 0.042)"
    surface_selected = "rgba(0, 0, 0, 0.065)"
    border_hairline = "#111111" if high_contrast else "rgba(0, 0, 0, 0.06)"
    border_subtle = "#111111" if high_contrast else "rgba(0, 0, 0, 0.08)"
    border_strong = "#111111" if high_contrast else "rgba(0, 0, 0, 0.14)"
    border_control = "#111111" if high_contrast else "rgba(0, 0, 0, 0.11)"
    border_control_bottom = "#111111" if high_contrast else "rgba(0, 0, 0, 0.17)"
    border_hairline_solid = "#111111" if high_contrast else "#E5E5EA"
    border_strong_solid = "#111111" if high_contrast else "#D1D1D6"
    status_ok = "#1E7E34"
    status_warn = "#B25000"
    status_err = "#D70015"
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
        surface_rail_active=surface_rail_active,
        surface_sidebar=surface_sidebar,
        surface_titlebar=surface_titlebar,
        surface_statusbar=surface_statusbar,
        surface_video_stage="#111113",
        text_primary="#1D1D1F",
        text_secondary="#515156",
        text_muted="#66666B",
        border_hairline=border_hairline,
        border_subtle=border_subtle,
        border_strong=border_strong,
        border_hairline_solid=border_hairline_solid,
        border_strong_solid=border_strong_solid,
        status_ok=status_ok,
        status_warn=status_warn,
        status_err=status_err,
        status_err_muted=status_err,
        status_err_hover_bg=_rgba_from_hex(status_err, 0.10),
        status_offline_lock=offline_lock,
        status_offline_lock_bg=_rgba_from_hex(offline_lock, 0.10),
        status_offline_lock_border=_rgba_from_hex(offline_lock, 0.28),
        accent_primary=accent_primary,
        accent_hover=accent_hover,
        accent_pressed=accent_pressed,
        accent_subtle=_rgba_from_hex(accent_primary, 0.10),
        accent_text=accent_text,
        close_hover_bg="#D70015",
        close_hover_text="#FFFFFF",
        surface_card=surface_card,
        surface_input=surface_input,
        surface_input_hover=surface_input_hover,
        surface_input_focus=surface_input_focus,
        surface_control=surface_control,
        surface_control_hover=surface_control_hover,
        surface_control_pressed=surface_control_pressed,
        border_control=border_control,
        border_control_bottom=border_control_bottom,
        accent_soft=accent_soft,
        accent_soft_hover=accent_soft_hover,
        accent_soft_pressed=accent_soft_pressed,
        accent_cta_bg=accent_cta_bg,
        accent_cta_hover=accent_cta_hover,
        accent_cta_pressed=accent_cta_pressed,
        accent_cta_text=accent_cta_text,
        accent_cta_border_bottom=accent_cta_border_bottom,
        status_ok_bg="#EAF7EE",
        status_warn_bg="#FFF4E8",
        status_err_bg="#FDECEC",
    )


def compile_wield_qss(tokens: WieldColorTokens) -> str:
    """Compile semantic `WieldColorTokens` into airy, border-light global QSS.

    Strictly avoids broad descendant selectors (`QWidget *` / universal rules) to comply
    with POC-2 Law #1 on streaming message feeds.
    """
    t = tokens
    return f"""
/* Wield Native Zero-WebView Apple macOS Sequoia Neutral Theme ({t.resolved_theme}) */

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

/* ---- 40px Custom Frameless Titlebar (seamless Layer 0 chrome, zero divider wall) ---- */
QFrame#WieldTitleBar {{
    background-color: {t.surface_titlebar};
    border: none;
}}

QFrame#WieldTitleBar[privacyLock="true"] {{
    border-bottom: 1px solid {t.status_offline_lock_border};
}}

QLabel#WieldBrandTitle {{
    font-size: 13px;
    font-weight: 700;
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
    font-size: 11px;
    font-weight: 600;
    color: {t.status_offline_lock};
    background-color: {t.status_offline_lock_bg};
    border: 1px solid {t.status_offline_lock_border};
    border-radius: 10px;
    padding: 2px 10px;
}}

QToolButton#WieldIconButton,
QPushButton#WieldTitleActionButton {{
    background: transparent;
    color: {t.text_secondary};
    border: 1px solid transparent;
    border-radius: 8px;
    padding: 4px 6px;
    font-size: 12px;
    font-weight: 500;
}}

QToolButton#WieldIconButton:hover,
QPushButton#WieldTitleActionButton:hover {{
    background-color: {t.surface_hover};
    color: {t.text_primary};
}}

QToolButton#WieldIconButton:pressed,
QPushButton#WieldTitleActionButton:pressed {{
    background-color: {t.surface_selected};
    color: {t.text_primary};
}}

QToolButton#WieldIconButton:checked {{
    background-color: {t.surface_selected};
    color: {t.text_primary};
    border: 1px solid transparent;
}}

QToolButton#WieldIconButton:disabled,
QPushButton#WieldTitleActionButton:disabled {{
    color: {t.text_muted};
}}

QToolButton#WieldInfoTip {{
    background: transparent;
    color: {t.text_muted};
    border: 1px solid transparent;
    border-radius: 11px;
    padding: 0px;
}}

QToolButton#WieldInfoTip:hover {{
    background-color: {t.surface_hover};
    color: {t.text_primary};
}}

QToolButton#WieldInfoTip:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}

QToolButton#WieldDangerIconButton,
QPushButton#WieldDangerButton {{
    background: transparent;
    color: {t.text_secondary};
    border: 1px solid transparent;
    border-radius: 8px;
    padding: 5px 10px;
    font-size: 13px;
    font-weight: 500;
}}

QToolButton#WieldDangerIconButton:hover,
QPushButton#WieldDangerButton:hover {{
    background-color: {t.status_err_hover_bg};
    color: {t.status_err};
    border: 1px solid transparent;
}}

QToolButton#WieldDangerIconButton:disabled,
QPushButton#WieldDangerButton:disabled {{
    color: {t.text_muted};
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

/* ---- Region 1: 52px Left Icon Activity Rail (Apple neutral chrome + crisp lifted active pill) ---- */
QFrame#WieldActivityRail {{
    background-color: {t.surface_rail};
    border: none;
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
    background-color: {t.surface_hover};
}}

QPushButton#WieldRailButton:checked,
QPushButton#WieldRailButton:checked:hover {{
    background-color: {t.surface_rail_active};
    border: 1px solid {t.border_subtle};
}}

/* ---- Regions 2, 3, 4, 5: Tonal Plane Separation (zero harsh wireframe dividers) ---- */
QWidget#WieldBodyRow,
QSplitter#WieldMainSplitter {{
    background-color: {t.surface_rail};
}}

QWidget#WieldCenterContainer {{
    background-color: {t.surface_canvas};
}}

QSplitter#WieldMainSplitter::handle {{
    background-color: {t.surface_sidebar};
    width: 2px;
}}

QSplitter#WieldMainSplitter::handle:hover {{
    background-color: {t.border_strong_solid};
}}

QFrame#WieldLeftSidebar {{
    background-color: {t.surface_sidebar};
    border: none;
    border-top-left-radius: 10px;
}}

QFrame#WieldRightSidebar {{
    background-color: {t.surface_sidebar};
    border: none;
}}

QFrame#WieldMainPanel {{
    background-color: {t.surface_canvas};
    border: none;
}}

QFrame#WieldMainPanel[leftEdgeRounded="true"] {{
    border-top-left-radius: 10px;
}}

QFrame#WieldBottomBar {{
    background-color: {t.surface_canvas};
    border-top: 1px solid {t.border_hairline_solid};
}}

QFrame#WieldPaneHeader {{
    background: transparent;
    border: none;
}}

QLabel#WieldPaneHeaderTitle {{
    font-size: 13px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}

/* ---- Surfaces, Typography & Cards ---- */
QFrame#WieldCard {{
    background-color: {t.surface_card};
    border: 1px solid {t.border_subtle};
    border-radius: 12px;
}}

QFrame#WieldSubtlePanel {{
    background-color: {t.surface_subtle};
    border: none;
    border-radius: 10px;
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

/* ---- Crafted 4-Tier (+ Danger) Button System (dynamic `btnVariant` + `btnSize`) ---- */

/* Tier 1: Primary CTA (Apple Pro Monochrome ink pill + subtle tactile bevel) */
QPushButton#WieldPrimaryButton,
QPushButton[btnVariant="primary"],
QToolButton[btnVariant="primary"] {{
    background-color: {t.accent_cta_bg};
    color: {t.accent_cta_text};
    border: 1px solid {t.accent_cta_bg};
    border-bottom: 1px solid {t.accent_cta_border_bottom};
    border-radius: 8px;
    padding: 6px 15px;
    min-height: 20px;
    font-size: 13px;
    font-weight: 600;
}}

QPushButton#WieldPrimaryButton:hover,
QPushButton[btnVariant="primary"]:hover,
QToolButton[btnVariant="primary"]:hover {{
    background-color: {t.accent_cta_hover};
    border-color: {t.accent_cta_hover};
    border-bottom-color: {t.accent_cta_border_bottom};
}}

QPushButton#WieldPrimaryButton:pressed,
QPushButton[btnVariant="primary"]:pressed,
QToolButton[btnVariant="primary"]:pressed {{
    background-color: {t.accent_cta_pressed};
    border-color: {t.accent_cta_pressed};
}}

QPushButton#WieldPrimaryButton:disabled,
QPushButton[btnVariant="primary"]:disabled,
QToolButton[btnVariant="primary"]:disabled {{
    background-color: {t.surface_hover};
    color: {t.text_muted};
    border: 1px solid {t.border_hairline};
}}

/* Tier 2: Secondary Elevated (authentic macOS NSButton bezel + micro-depth) */
QPushButton#WieldSubtleButton,
QPushButton[btnVariant="secondary"],
QToolButton[btnVariant="secondary"] {{
    background-color: {t.surface_control};
    color: {t.text_primary};
    border: 1px solid {t.border_control};
    border-bottom: 1px solid {t.border_control_bottom};
    border-radius: 8px;
    padding: 6px 13px;
    min-height: 20px;
    font-size: 13px;
    font-weight: 500;
}}

QPushButton#WieldSubtleButton:hover,
QPushButton[btnVariant="secondary"]:hover,
QToolButton[btnVariant="secondary"]:hover {{
    background-color: {t.surface_control_hover};
    border-color: {t.border_strong};
    border-bottom-color: {t.border_control_bottom};
}}

QPushButton#WieldSubtleButton:pressed,
QPushButton[btnVariant="secondary"]:pressed,
QToolButton[btnVariant="secondary"]:pressed {{
    background-color: {t.surface_control_pressed};
    border-color: {t.border_control};
}}

QPushButton[btnVariant="secondary"]:checked,
QToolButton[btnVariant="secondary"]:checked {{
    background-color: {t.accent_soft};
    color: {t.text_primary};
    border: 1px solid {t.border_control};
    font-weight: 600;
}}

QPushButton#WieldSubtleButton:disabled,
QPushButton[btnVariant="secondary"]:disabled,
QToolButton[btnVariant="secondary"]:disabled {{
    background-color: {t.surface_subtle};
    color: {t.text_muted};
    border: 1px solid {t.border_hairline};
}}

/* Tier 3: Tonal Neutral Graphite Pill (borderless calm highlight for secondary actions) */
QPushButton[btnVariant="tonal"],
QToolButton[btnVariant="tonal"] {{
    background-color: {t.accent_soft};
    color: {t.text_primary};
    border: 1px solid transparent;
    border-radius: 8px;
    padding: 6px 13px;
    min-height: 20px;
    font-size: 13px;
    font-weight: 600;
}}

QPushButton[btnVariant="tonal"]:hover,
QToolButton[btnVariant="tonal"]:hover {{
    background-color: {t.accent_soft_hover};
}}

QPushButton[btnVariant="tonal"]:pressed,
QToolButton[btnVariant="tonal"]:pressed {{
    background-color: {t.accent_soft_pressed};
}}

QPushButton[btnVariant="tonal"]:disabled,
QToolButton[btnVariant="tonal"]:disabled {{
    background-color: {t.surface_subtle};
    color: {t.text_muted};
}}

/* Tier 4: Ghost Quiet Action (transparent at rest, crisp rounded tonal pill on hover) */
QPushButton[btnVariant="ghost"],
QToolButton[btnVariant="ghost"] {{
    background: transparent;
    color: {t.text_secondary};
    border: 1px solid transparent;
    border-radius: 8px;
    padding: 5px 10px;
    min-height: 20px;
    font-size: 13px;
    font-weight: 500;
}}

QPushButton[btnVariant="ghost"]:hover,
QToolButton[btnVariant="ghost"]:hover {{
    background-color: {t.surface_hover};
    color: {t.text_primary};
}}

QPushButton[btnVariant="ghost"]:pressed,
QToolButton[btnVariant="ghost"]:pressed {{
    background-color: {t.surface_selected};
    color: {t.text_primary};
}}

QPushButton[btnVariant="ghost"]:checked,
QToolButton[btnVariant="ghost"]:checked {{
    background-color: {t.accent_soft};
    color: {t.text_primary};
    font-weight: 600;
}}

QPushButton[btnVariant="ghost"]:disabled,
QToolButton[btnVariant="ghost"]:disabled {{
    background: transparent;
    color: {t.text_muted};
}}

/* Tier 5a: Danger Solid-Tinted (explicit destructive confirmation) */
QPushButton[btnVariant="danger"],
QToolButton[btnVariant="danger"] {{
    background-color: {t.status_err_bg};
    color: {t.status_err};
    border: 1px solid {t.status_err_hover_bg};
    border-radius: 8px;
    padding: 6px 13px;
    min-height: 20px;
    font-size: 13px;
    font-weight: 600;
}}

QPushButton[btnVariant="danger"]:hover,
QToolButton[btnVariant="danger"]:hover {{
    background-color: {t.close_hover_bg};
    color: {t.close_hover_text};
    border-color: {t.close_hover_bg};
}}

QPushButton[btnVariant="danger"]:pressed,
QToolButton[btnVariant="danger"]:pressed {{
    background-color: {t.close_hover_bg};
    color: {t.close_hover_text};
}}

QPushButton[btnVariant="danger"]:disabled,
QToolButton[btnVariant="danger"]:disabled {{
    background-color: {t.surface_subtle};
    color: {t.text_muted};
    border-color: {t.border_hairline};
}}

/* Tier 5b: Danger Ghost (calm transparent at rest, crimson rose pill on hover) */
QPushButton[btnVariant="danger-ghost"],
QToolButton[btnVariant="danger-ghost"] {{
    background: transparent;
    color: {t.text_secondary};
    border: 1px solid transparent;
    border-radius: 8px;
    padding: 5px 10px;
    min-height: 20px;
    font-size: 13px;
    font-weight: 500;
}}

QPushButton[btnVariant="danger-ghost"]:hover,
QToolButton[btnVariant="danger-ghost"]:hover {{
    background-color: {t.status_err_hover_bg};
    color: {t.status_err};
}}

QPushButton[btnVariant="danger-ghost"]:pressed,
QToolButton[btnVariant="danger-ghost"]:pressed {{
    background-color: {t.status_err_hover_bg};
    color: {t.status_err};
}}

QPushButton[btnVariant="danger-ghost"]:disabled,
QToolButton[btnVariant="danger-ghost"]:disabled {{
    background: transparent;
    color: {t.text_muted};
}}

/* Button Size Modifiers */
QPushButton[btnSize="sm"],
QToolButton[btnSize="sm"] {{
    padding: 4px 10px;
    min-height: 18px;
    font-size: 12px;
    border-radius: 7px;
}}

QPushButton[btnSize="lg"],
QToolButton[btnSize="lg"] {{
    padding: 8px 18px;
    min-height: 22px;
    font-size: 13px;
    border-radius: 9px;
}}

/* Accessible Keyboard Focus Rings (`docs/ui.md#accessibility`) */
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
QPushButton#WieldSubtleButton:focus,
QPushButton[btnVariant="primary"]:focus,
QPushButton[btnVariant="secondary"]:focus,
QPushButton[btnVariant="tonal"]:focus,
QPushButton[btnVariant="ghost"]:focus,
QPushButton[btnVariant="danger"]:focus,
QPushButton[btnVariant="danger-ghost"]:focus,
QToolButton[btnVariant="primary"]:focus,
QToolButton[btnVariant="secondary"]:focus,
QToolButton[btnVariant="tonal"]:focus,
QToolButton[btnVariant="ghost"]:focus,
QToolButton[btnVariant="danger"]:focus,
QToolButton[btnVariant="danger-ghost"]:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}

/* ---- Unified Crafted Form Controls (`wieldControl="true"`) ---- */
QLineEdit[wieldControl="true"],
QComboBox[wieldControl="true"],
QSpinBox[wieldControl="true"],
QDoubleSpinBox[wieldControl="true"] {{
    background-color: {t.surface_input};
    color: {t.text_primary};
    border: 1px solid {t.border_hairline};
    border-radius: 8px;
    padding: 6px 10px;
    min-height: 20px;
    font-size: 13px;
}}

QLineEdit[wieldControl="true"]:hover,
QComboBox[wieldControl="true"]:hover,
QSpinBox[wieldControl="true"]:hover,
QDoubleSpinBox[wieldControl="true"]:hover {{
    background-color: {t.surface_input_hover};
    border-color: {t.border_control};
}}

QLineEdit[wieldControl="true"]:focus,
QComboBox[wieldControl="true"]:focus,
QSpinBox[wieldControl="true"]:focus,
QDoubleSpinBox[wieldControl="true"]:focus {{
    background-color: {t.surface_input_focus};
    border: 2px solid {t.accent_primary};
    padding: 5px 9px;
}}

QLineEdit[wieldControl="true"]:disabled,
QComboBox[wieldControl="true"]:disabled,
QSpinBox[wieldControl="true"]:disabled,
QDoubleSpinBox[wieldControl="true"]:disabled {{
    background-color: {t.surface_subtle};
    color: {t.text_muted};
    border-color: {t.border_hairline};
}}

QComboBox[wieldControl="true"] {{
    padding-right: 28px;
}}

QComboBox[wieldControl="true"]::drop-down {{
    border: none;
    background: transparent;
    width: 24px;
}}

QComboBox[wieldControl="true"]::down-arrow {{
    image: none;
    width: 0px;
    height: 0px;
}}

QComboBox[wieldControl="true"] QAbstractItemView {{
    background-color: {t.surface_elevated};
    color: {t.text_primary};
    border: 1px solid {t.border_control};
    border-radius: 10px;
    padding: 4px;
    selection-background-color: {t.accent_soft};
    selection-color: {t.text_primary};
    outline: none;
}}

QSpinBox[wieldControl="true"],
QDoubleSpinBox[wieldControl="true"] {{
    padding-right: 26px;
}}

QSpinBox[wieldControl="true"]::up-button,
QSpinBox[wieldControl="true"]::down-button,
QDoubleSpinBox[wieldControl="true"]::up-button,
QDoubleSpinBox[wieldControl="true"]::down-button {{
    border: none;
    background: transparent;
    width: 22px;
}}

QSpinBox[wieldControl="true"]::up-arrow,
QSpinBox[wieldControl="true"]::down-arrow,
QDoubleSpinBox[wieldControl="true"]::up-arrow,
QDoubleSpinBox[wieldControl="true"]::down-arrow {{
    image: none;
    width: 0px;
    height: 0px;
}}

QCheckBox[wieldControl="true"] {{
    spacing: 10px;
    font-size: 13px;
    color: {t.text_primary};
    background: transparent;
}}

QCheckBox[wieldControl="true"]::indicator {{
    width: 18px;
    height: 18px;
    background: transparent;
    border: none;
}}

QCheckBox[wieldControl="true"]:disabled {{
    color: {t.text_muted};
}}

QCheckBox[wieldControl="true"]:focus {{
    outline: 2px solid {t.accent_primary};
}}

/* ---- 28px Global Status Bar (airy seamless Layer 0 chrome, sleek pill badges) ---- */
QFrame#WieldStatusBar {{
    background-color: {t.surface_statusbar};
    border: none;
}}

QFrame#WieldStatusBar[privacyLock="true"] {{
    background-color: {t.status_offline_lock_bg};
    border-top: 1px solid {t.status_offline_lock_border};
}}

QFrame#WieldStatusSep {{
    background-color: {t.border_hairline};
    max-width: 1px;
    min-width: 1px;
    margin: 9px 1px;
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
QLabel#WieldStatusMetricLabel,
QLabel#WieldStatusVramLabel {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 12px;
    color: {t.text_secondary};
    background: transparent;
}}

QLabel#WieldStatusMetricLabel[metricLevel="warn"],
QLabel#WieldStatusVramLabel[vramLevel="warn"] {{
    color: {t.status_warn};
    font-weight: 600;
}}

QLabel#WieldStatusMetricLabel[metricLevel="err"],
QLabel#WieldStatusVramLabel[vramLevel="err"] {{
    color: {t.status_err};
    font-weight: 600;
}}

QPushButton#WieldPrivacyLockButton {{
    background: transparent;
    color: {t.text_secondary};
    border: 1px solid transparent;
    border-radius: 10px;
    padding: 1px 9px;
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
    border: 1px solid {t.status_offline_lock_border};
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
    border: 1px solid transparent;
    border-radius: 10px;
    padding: 1px 9px;
    font-size: 12px;
    font-weight: 500;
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
    background-color: {t.accent_soft};
    color: {t.text_primary};
    border: 1px solid {t.border_hairline};
    font-weight: 600;
}}

/* ---- Ultra-Slim Floating Scrollbars, Menus & Tooltips ---- */
QScrollBar:vertical {{
    background: transparent;
    width: 6px;
    margin: 2px 1px;
}}

QScrollBar::handle:vertical {{
    background: {t.border_strong};
    border-radius: 3px;
    min-height: 28px;
}}

QScrollBar::handle:vertical:hover {{
    background: {t.text_muted};
}}

QScrollBar::add-line:vertical,
QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical,
QScrollBar::sub-page:vertical {{
    background: transparent;
    height: 0px;
}}

QScrollBar:horizontal {{
    background: transparent;
    height: 6px;
    margin: 1px 2px;
}}

QScrollBar::handle:horizontal {{
    background: {t.border_strong};
    border-radius: 3px;
    min-width: 28px;
}}

QScrollBar::handle:horizontal:hover {{
    background: {t.text_muted};
}}

QScrollBar::add-line:horizontal,
QScrollBar::sub-line:horizontal,
QScrollBar::add-page:horizontal,
QScrollBar::sub-page:horizontal {{
    background: transparent;
    width: 0px;
}}

QMenu {{
    background-color: {t.surface_elevated};
    color: {t.text_primary};
    border: 1px solid {t.border_control};
    border-radius: 10px;
    padding: 5px;
}}

QMenu::item {{
    padding: 6px 14px;
    border-radius: 6px;
    font-size: 13px;
}}

QMenu::item:selected {{
    background-color: {t.accent_soft};
    color: {t.text_primary};
}}

QMenu::separator {{
    height: 1px;
    background-color: {t.border_hairline_solid};
    margin: 5px 8px;
}}

QToolTip {{
    background-color: {t.surface_elevated};
    color: {t.text_primary};
    border: 1px solid {t.border_control};
    border-radius: 8px;
    padding: 6px 10px;
    font-size: 12px;
}}
"""
