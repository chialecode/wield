"""Unit and offscreen GUI tests for WieldTheme, TintedSvgIconEngine, and platform chrome math.

Note: `wield.ui_kit` imports `PySide6` and is imported lazily inside test functions so
pytest collection never loads `PySide6` before pure-Python tests run.
"""

from __future__ import annotations

import ast
import math
import os
from pathlib import Path
import re
import sys
from typing import cast

import pytest

from wield.platform import (
    HTBOTTOM,
    HTBOTTOMLEFT,
    HTBOTTOMRIGHT,
    HTCAPTION,
    HTCLIENT,
    HTLEFT,
    HTMAXBUTTON,
    HTRIGHT,
    HTTOP,
    HTTOPLEFT,
    HTTOPRIGHT,
    NullWindowChromeBackend,
    PhysicalRect,
    WindowsChromeBackend,
    compute_nccalcsize_client_rect,
    compute_nchittest,
    compute_win32_frame_thickness,
    pack_lparam_screen_pos,
    parse_dwm_accent_abgr,
    unpack_lparam_screen_pos,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
HEX_COLOR_RE = re.compile(r"#[0-9A-Fa-f]{6}\b")


class _StubChromeBackend(NullWindowChromeBackend):
    """Deterministic stub backend simulating Windows 11 with a custom DWM accent color."""

    def __init__(self, *, accent_hex: str | None = "#0078D4", win11: bool = True) -> None:
        self._accent_hex = accent_hex
        self._win11 = win11

    @property
    def is_windows_11(self) -> bool:
        return self._win11

    def read_system_accent_hex(self) -> str | None:
        return self._accent_hex


@pytest.fixture(scope="module")
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ.setdefault("WIELD_QUIET", "1")
    try:
        from PySide6.QtWidgets import QApplication
    except ImportError as exc:
        msg = str(exc)
        if sys.platform.startswith("linux") and ("libEGL.so.1" in msg or "libGL.so.1" in msg):
            pytest.skip(f"headless Linux runner lacks OpenGL/EGL shared library required by PySide6: {msg}")
        raise

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return cast(QApplication, app)


def test_color_tokens_cover_every_required_doc_token_in_light_and_dark() -> None:
    from wield.ui_kit.tokens import REQUIRED_SEMANTIC_TOKEN_KEYS, build_color_tokens

    light_solid = build_color_tokens("light", backdrop_enabled=False)
    light_mica = build_color_tokens("light", backdrop_enabled=True)
    dark_solid = build_color_tokens("dark", backdrop_enabled=False)
    dark_mica = build_color_tokens("dark", backdrop_enabled=True)

    for tokens in (light_solid, light_mica, dark_solid, dark_mica):
        mapping = tokens.as_dict()
        for key in REQUIRED_SEMANTIC_TOKEN_KEYS:
            assert key in mapping and mapping[key], f"Missing semantic token {key!r}"

    # Verify exact Apple macOS Sequoia Neutral Alabaster (Light) & Dark Graphite (Dark) docs/ui.md#tokens values
    assert light_solid.surface_backdrop == "#F5F5F7"
    assert light_mica.surface_backdrop == "transparent"
    assert light_solid.surface_titlebar == "#F5F5F7"
    assert light_solid.surface_statusbar == "#F5F5F7"
    assert light_solid.surface_rail == "#F2F2F4"
    assert light_solid.surface_rail_active == "#FFFFFF"
    assert light_solid.surface_sidebar == "#F6F6F8"
    assert light_solid.surface_canvas == "#FFFFFF"
    assert light_solid.surface_elevated == "#FFFFFF"
    assert light_solid.surface_card == "#FFFFFF"
    assert light_solid.surface_input == "#EFEFF2"
    assert light_solid.surface_input_hover == "#E8E8EC"
    assert light_solid.surface_input_focus == "#FFFFFF"
    assert light_solid.surface_control == "#FFFFFF"
    assert light_solid.surface_subtle == "rgba(0, 0, 0, 0.032)"
    assert light_solid.surface_hover == "rgba(0, 0, 0, 0.042)"
    assert light_solid.surface_selected == "rgba(0, 0, 0, 0.065)"
    assert light_solid.text_primary == "#1D1D1F"
    assert light_solid.text_secondary == "#515156"
    assert light_solid.text_muted == "#66666B"
    assert light_solid.border_hairline == "rgba(0, 0, 0, 0.06)"
    assert light_solid.border_subtle == "rgba(0, 0, 0, 0.08)"
    assert light_solid.border_control == "rgba(0, 0, 0, 0.11)"
    assert light_solid.border_control_bottom == "rgba(0, 0, 0, 0.17)"
    assert light_solid.border_hairline_solid == "#E5E5EA"
    assert light_solid.border_strong_solid == "#D1D1D6"
    assert light_solid.accent_soft == "#ECECEF"
    assert light_solid.accent_soft_hover == "#E4E4E8"
    assert light_solid.accent_cta_bg == "#1D1D1F"
    assert light_solid.accent_cta_text == "#FFFFFF"
    assert light_solid.status_ok == "#1E7E34"
    assert light_solid.status_ok_bg == "#EAF7EE"
    assert light_solid.status_warn == "#B25000"
    assert light_solid.status_warn_bg == "#FFF4E8"
    assert light_solid.status_err == "#D70015"
    assert light_solid.status_err_bg == "#FDECEC"
    assert light_solid.status_err_muted == "#D70015"
    assert light_solid.status_offline_lock == "#0F766E"
    assert light_solid.close_hover_bg == "#D70015"

    assert dark_solid.surface_backdrop == "#1C1C1E"
    assert dark_mica.surface_backdrop == "transparent"
    assert dark_solid.surface_titlebar == "#1C1C1E"
    assert dark_solid.surface_statusbar == "#1C1C1E"
    assert dark_solid.surface_rail == "#1C1C1E"
    assert dark_solid.surface_rail_active == "#2E2E32"
    assert dark_solid.surface_sidebar == "#1F1F22"
    assert dark_solid.surface_canvas == "#161618"
    assert dark_solid.surface_elevated == "#242426"
    assert dark_solid.surface_card == "#242426"
    assert dark_solid.surface_input == "#2C2C2E"
    assert dark_solid.surface_input_hover == "#363639"
    assert dark_solid.surface_control == "#2C2C2E"
    assert dark_solid.surface_control_hover == "#363639"
    assert dark_solid.surface_control_pressed == "#3F3F42"
    assert dark_solid.surface_subtle == "rgba(255, 255, 255, 0.04)"
    assert dark_solid.surface_hover == "rgba(255, 255, 255, 0.06)"
    assert dark_solid.surface_selected == "rgba(255, 255, 255, 0.10)"
    assert dark_solid.text_primary == "#F5F5F7"
    assert dark_solid.text_secondary == "#AEAEB2"
    assert dark_solid.text_muted == "#98989D"
    assert dark_solid.border_hairline == "rgba(255, 255, 255, 0.07)"
    assert dark_solid.border_subtle == "rgba(255, 255, 255, 0.08)"
    assert dark_solid.border_hairline_solid == "#2C2C2E"
    assert dark_solid.border_strong_solid == "#3A3A3C"
    assert dark_solid.accent_soft == "#2C2C2E"
    assert dark_solid.accent_soft_hover == "#363639"
    assert dark_solid.accent_cta_bg == "#F5F5F7"
    assert dark_solid.accent_cta_text == "#1D1D1F"
    assert dark_solid.status_ok == "#30D158"
    assert dark_solid.status_warn == "#FF9F0A"
    assert dark_solid.status_err == "#FF453A"
    assert dark_solid.status_err_muted == "#FF453A"
    assert dark_solid.status_offline_lock == "#2DD4BF"
    assert dark_solid.close_hover_bg == "#D70015"

    # High contrast solid hairlines stay sharp opaque monochrome
    light_hc = build_color_tokens("light", high_contrast=True)
    dark_hc = build_color_tokens("dark", high_contrast=True)
    assert light_hc.border_hairline_solid == "#111111"
    assert light_hc.border_strong_solid == "#111111"
    assert dark_hc.border_hairline_solid == "#FFFFFF"
    assert dark_hc.border_strong_solid == "#FFFFFF"


def test_text_and_calibrated_accent_meet_wcag_aa_and_aaa_targets() -> None:
    import colorsys

    from wield.ui_kit.tokens import (
        DEFAULT_ACCENT_DARK,
        DEFAULT_ACCENT_LIGHT,
        build_color_tokens,
        calibrate_accent_for_wcag_aa,
        contrast_ratio,
        temper_system_accent,
    )

    light = build_color_tokens("light")
    dark = build_color_tokens("dark")

    # docs/ui.md#tokens: primary text >= 7:1, secondary & muted & semantic statuses >= 4.5:1
    assert contrast_ratio(light.text_primary, light.surface_canvas) >= 7.0
    assert contrast_ratio(light.text_primary, light.surface_titlebar) >= 7.0
    assert contrast_ratio(light.text_secondary, light.surface_canvas) >= 4.5
    assert contrast_ratio(light.text_muted, light.surface_canvas) >= 4.5
    assert contrast_ratio(light.text_muted, light.surface_titlebar) >= 4.5
    assert contrast_ratio(dark.text_primary, dark.surface_canvas) >= 7.0
    assert contrast_ratio(dark.text_primary, dark.surface_card) >= 7.0
    assert contrast_ratio(dark.text_secondary, dark.surface_canvas) >= 4.5
    assert contrast_ratio(dark.text_secondary, dark.surface_card) >= 4.5
    assert contrast_ratio(dark.text_muted, dark.surface_card) >= 4.5
    assert contrast_ratio(light.status_ok, light.surface_canvas) >= 4.5
    assert contrast_ratio(light.status_warn, light.surface_canvas) >= 4.5
    assert contrast_ratio(light.status_err, light.surface_canvas) >= 4.5
    assert contrast_ratio(dark.status_ok, dark.surface_card) >= 4.5
    assert contrast_ratio(dark.status_warn, dark.surface_card) >= 4.5
    assert contrast_ratio(dark.status_err, dark.surface_card) >= 4.5
    assert contrast_ratio(light.accent_cta_text, light.accent_cta_bg) >= 4.5
    assert contrast_ratio(dark.accent_cta_text, dark.accent_cta_bg) >= 4.5
    assert contrast_ratio(light.accent_primary, light.accent_soft) >= 4.5
    assert contrast_ratio(light.text_primary, light.accent_soft) >= 7.0
    assert contrast_ratio(dark.text_primary, dark.accent_soft) >= 7.0

    # Extreme Windows DWM accents are tempered and calibrated to >= 4.5:1 in both Light & Dark
    for sample in ("#0078D4", "#FFFF99", "#0D1117", "#E81123", "#107C10", "#FFB900"):
        cal_light = calibrate_accent_for_wcag_aa(temper_system_accent(sample, dark=False), dark=False)
        cal_dark = calibrate_accent_for_wcag_aa(temper_system_accent(sample, dark=True), dark=True)
        assert contrast_ratio(cal_light, light.surface_canvas) >= 4.5
        assert contrast_ratio(cal_dark, dark.surface_card) >= 4.5
        custom_dark = build_color_tokens("dark", accent_hex=sample)
        assert contrast_ratio(custom_dark.accent_cta_text, custom_dark.accent_cta_bg) >= 4.5

    # Screaming crimson (#E81123) gets its chroma gently clamped when tempered
    tempered_red = temper_system_accent("#E81123", dark=False)
    r, g, b = int(tempered_red[1:3], 16), int(tempered_red[3:5], 16), int(tempered_red[5:7], 16)
    _, _, sat = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)
    assert sat <= 0.48, f"Expected tempered red saturation <= 0.48, got {sat:.2f}"

    # Sparing Apple System Blue defaults when no system accent exists
    assert light.accent_primary == DEFAULT_ACCENT_LIGHT == "#0066CC"
    assert dark.accent_primary == DEFAULT_ACCENT_DARK == "#409CFF"
    assert parse_dwm_accent_abgr(0xFFD47800) == "#0078D4"


def test_compiled_qss_contains_semantic_tokens_and_privacy_lock_rules() -> None:
    from wield.ui_kit.tokens import build_color_tokens, compile_wield_qss

    for mode in ("light", "dark"):
        tokens = build_color_tokens(mode)
        qss = compile_wield_qss(tokens)
        assert tokens.text_primary in qss
        assert tokens.surface_canvas in qss
        assert tokens.surface_elevated in qss
        assert tokens.surface_hover in qss
        assert tokens.surface_selected in qss
        assert tokens.status_offline_lock in qss
        assert tokens.status_err_hover_bg in qss
        assert tokens.accent_primary in qss
        assert tokens.accent_soft in qss
        assert tokens.accent_cta_bg in qss
        assert tokens.border_hairline_solid in qss
        assert tokens.border_strong_solid in qss
        assert "QSplitter#WieldMainSplitter" in qss
        assert "#WieldDangerButton" in qss
        assert 'btnVariant="primary"' in qss
        assert 'btnVariant="secondary"' in qss
        assert 'btnVariant="tonal"' in qss
        assert 'btnVariant="ghost"' in qss
        assert 'btnVariant="danger"' in qss
        assert 'btnVariant="danger-ghost"' in qss
        assert 'wieldControl="true"' in qss
        assert "#WieldInfoTip" in qss
        assert "QWidget *" not in qss
        assert 'privacyLock="true"' in qss
        assert "Segoe UI Variable Text" in qss
        assert "Cascadia Code" in qss


def test_widgets_and_workbench_contain_zero_hardcoded_hex_and_zero_direct_ctypes() -> None:
    app_src = REPO_ROOT / "packages" / "wield-app" / "src" / "wield"
    # Palette hex definitions live exclusively in ui_kit/tokens.py; widget/workbench files must have zero hexes.
    hex_allowlist = {app_src / "ui_kit" / "tokens.py"}
    no_hex_files = (
        app_src / "ui_kit" / "theme.py",
        app_src / "ui_kit" / "widgets.py",
        app_src / "ui_kit" / "frameless.py",
        app_src / "workbench" / "main_dock.py",
        app_src / "workbench" / "status_bar.py",
    )
    for py_file in no_hex_files:
        assert py_file not in hex_allowlist
        text = py_file.read_text(encoding="utf-8")
        assert HEX_COLOR_RE.findall(text) == [], f"Hardcoded hex color found in {py_file.name}"

    # Pure-Python tokens.py must never import PySide6 so Linux CI runs token/QSS tests without libEGL.so.1.
    tokens_tree = ast.parse((app_src / "ui_kit" / "tokens.py").read_text(encoding="utf-8"))
    for node in ast.walk(tokens_tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0].lower() != "pyside6"
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0].lower() != "pyside6"

    # REVIEW.md rule: ui_kit and workbench must never bypass wield.platform with direct ctypes/winreg
    for subdir in (app_src / "ui_kit", app_src / "workbench"):
        for py_file in sorted(subdir.glob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert alias.name.split(".")[0] not in {"ctypes", "winreg"}, f"{py_file.name}: {alias.name}"
                elif isinstance(node, ast.ImportFrom) and node.module:
                    assert node.module.split(".")[0] not in {"ctypes", "winreg"}, f"{py_file.name}: {node.module}"


def test_platform_nccalcsize_nchittest_and_negative_monitor_math() -> None:
    # Signed 16-bit multi-monitor negative X/Y coordinates roundtrip
    for pt in ((0, 0), (-1920, 0), (-1, -1), (3839, 2159)):
        assert unpack_lparam_screen_pos(pack_lparam_screen_pos(*pt)) == pt

    # Maximized WM_NCCALCSIZE inset by SM_CXSIZEFRAME + SM_CXPADDEDBORDER clamped to rcWork
    fx, fy = compute_win32_frame_thickness(6, 6, 6)
    assert (fx, fy) == (12, 12)
    mon = PhysicalRect(0, 0, 3840, 2160)
    work = PhysicalRect(0, 0, 3840, 2088)
    proposed = PhysicalRect(-12, -12, 3852, 2100)
    adjusted = compute_nccalcsize_client_rect(proposed, mon, work, is_maximized=True, frame_x=fx, frame_y=fy)
    assert adjusted == work

    # Auto-hide taskbar edge inset when rcWork == rcMonitor
    autohide = compute_nccalcsize_client_rect(
        PhysicalRect(-12, -12, 3852, 2172),
        mon,
        mon,
        is_maximized=True,
        frame_x=12,
        frame_y=12,
        auto_hide_edge="bottom",
        auto_hide_px=2,
    )
    assert autohide == PhysicalRect(0, 0, 3840, 2158)

    # WM_NCHITTEST DPR-scaled borders + HTMAXBUTTON (9) for Win11 Snap Layouts
    win_rect = PhysicalRect(200, 100, 1640, 1060)
    min_btn = PhysicalRect(1433, 100, 1502, 148)
    max_btn = PhysicalRect(1502, 100, 1571, 148)
    close_btn = PhysicalRect(1571, 100, 1640, 148)
    hit = lambda x, y, is_max=False: compute_nchittest(  # noqa: E731
        (x, y),
        win_rect,
        dpr=1.5,
        is_maximized=is_max,
        resize_border_logical=6.0,
        titlebar_height_logical=40.0,
        max_button_rect_phys=max_btn,
        interactive_rects_phys=(min_btn, close_btn),
    )
    assert hit(200, 100) == HTTOPLEFT
    assert hit(1639, 100) == HTTOPRIGHT
    assert hit(200, 1059) == HTBOTTOMLEFT
    assert hit(1639, 1059) == HTBOTTOMRIGHT
    assert hit(204, 500) == HTLEFT
    assert hit(1635, 500) == HTRIGHT
    assert hit(700, 104) == HTTOP
    assert hit(700, 1055) == HTBOTTOM
    assert hit(1536, 124) == HTMAXBUTTON == 9
    assert hit(1460, 124) == HTCLIENT
    assert hit(1600, 124) == HTCLIENT
    assert hit(600, 130) == HTCAPTION
    assert hit(600, 400) == HTCLIENT
    # When maximized, resize borders are disabled so top edge of max button still returns HTMAXBUTTON
    assert hit(1536, 100, is_max=True) == HTMAXBUTTON


def test_chrome_backend_graceful_fallback_on_null_and_win10() -> None:
    null_backend = NullWindowChromeBackend()
    assert null_backend.is_supported is False
    assert null_backend.is_windows_11 is False
    res = null_backend.apply_window_chrome(12345, dark=True, backdrop="mica_alt")
    assert res.applied is False
    assert res.backdrop_applied == "none"
    assert null_backend.set_child_window_rect(1, 2, 10, 20, 640, 360) is False

    # Simulated Windows 10 build (19045): is_windows_11 is False and invalid HWND degrades silently
    win10 = WindowsChromeBackend(bindings=None, build_number=19045)
    assert win10.is_windows_11 is False
    assert win10.apply_window_chrome(0, dark=True, backdrop="mica_alt").applied is False
    assert win10.set_child_window_rect(0, 0, 10, 20, 640, 360) is False
    assert win10.set_child_window_rect(100, 100, 10, 20, 640, 360) is False
    assert win10.set_child_window_rect(100, 200, 10, 20, 0, 360) is False


@pytest.mark.gui
def test_wield_theme_switches_modes_and_reads_system_accent(qapp, monkeypatch: pytest.MonkeyPatch) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QGuiApplication

    from wield.ui_kit.theme import DEFAULT_ACCENT_DARK, WieldTheme, contrast_ratio

    backend = _StubChromeBackend(accent_hex="#0078D4", win11=True)
    theme = WieldTheme(mode="dark", use_system_accent=True, chrome_backend=backend)
    observed: list[str] = []
    theme.theme_changed.connect(observed.append)

    recorded_schemes: list[Qt.ColorScheme] = []
    hints = QGuiApplication.styleHints()
    if hints is not None and hasattr(hints, "setColorScheme"):
        orig_setter = hints.setColorScheme

        def _spy_set_color_scheme(scheme: Qt.ColorScheme) -> None:
            recorded_schemes.append(scheme)
            orig_setter(scheme)

        monkeypatch.setattr(hints, "setColorScheme", _spy_set_color_scheme)

    qss_dark = theme.apply_to_application(qapp)
    assert theme.resolved_theme == "dark"
    assert theme.is_dark is True
    assert contrast_ratio(theme.tokens.accent_primary, "#202020") >= 4.5
    assert theme.tokens.text_primary == "#F5F5F7"
    assert qapp.styleSheet() == qss_dark

    resolved = theme.set_mode("light", app=qapp)
    assert resolved == "light"
    assert theme.is_dark is False
    assert theme.tokens.text_primary == "#1D1D1F"
    assert observed[-1] == "light"
    if hints is not None and hasattr(hints, "setColorScheme"):
        assert Qt.ColorScheme.Light in recorded_schemes

    theme.set_mode("dark", app=qapp)
    assert theme.is_dark is True
    assert observed[-1] == "dark"
    if hints is not None and hasattr(hints, "setColorScheme"):
        assert Qt.ColorScheme.Dark in recorded_schemes

    # Disable system accent -> falls back to Wield cobalt blue
    theme.set_use_system_accent(False, app=qapp)
    assert theme.tokens.accent_primary == DEFAULT_ACCENT_DARK

    # Switch to system mode cleanly without error
    sys_resolved = theme.set_mode("system", app=qapp)
    assert sys_resolved in ("light", "dark")
    if hints is not None and hasattr(hints, "setColorScheme"):
        assert recorded_schemes[-1] == Qt.ColorScheme.Unknown


@pytest.mark.gui
def test_default_theme_not_hijacked_by_bright_red_system_accent(qapp) -> None:
    from wield.core.config import WieldConfig
    from wield.ui_kit.theme import DEFAULT_ACCENT_DARK, DEFAULT_ACCENT_LIGHT, WieldTheme, contrast_ratio

    # Config defaults follow_system_accent to False so bright red Windows DWM accents never hijack UI
    assert WieldConfig().follow_system_accent is False

    red_backend = _StubChromeBackend(accent_hex="#E81123", win11=True)
    light_theme = WieldTheme(mode="light", chrome_backend=red_backend)
    assert light_theme.use_system_accent is False
    assert light_theme.tokens.accent_primary == DEFAULT_ACCENT_LIGHT
    assert light_theme.tokens.accent_primary != "#E81123"

    dark_theme = WieldTheme(mode="dark", chrome_backend=red_backend)
    assert dark_theme.use_system_accent is False
    assert dark_theme.tokens.accent_primary == DEFAULT_ACCENT_DARK

    # Opting into follow_system_accent applies a chroma-clamped, WCAG-AA-safe accent (never raw #E81123)
    light_theme.set_use_system_accent(True, app=qapp)
    assert light_theme.use_system_accent is True
    assert light_theme.tokens.accent_primary != "#E81123"
    assert light_theme.tokens.accent_primary != DEFAULT_ACCENT_LIGHT
    assert contrast_ratio(light_theme.tokens.accent_primary, "#FFFFFF") >= 4.5


@pytest.mark.gui
def test_tinted_svg_icon_engine_renders_all_required_icons_and_caches_by_dpr(qapp) -> None:
    from PySide6.QtCore import QSize
    from PySide6.QtGui import QIcon

    from wield.ui_kit.icons import (
        BUILTIN_ICON_PATHS,
        REQUIRED_ICON_NAMES,
        TintedSvgIconEngine,
        build_svg_document,
        clear_icon_cache,
        icon_cache_keys,
        icon_cache_stats,
        make_tinted_icon,
        render_svg_pixmap,
    )

    clear_icon_cache()
    assert icon_cache_stats().entries == 0

    # Every built-in icon (including LLM Hub additions) produces valid SVG 1.1
    # (zero <symbol>/<use>/rgba) and visible pixels.
    expected_new_icons = (
        "ai_workbench",
        "chat",
        "send",
        "stop",
        "copy",
        "check",
        "sparkles",
        "brain",
        "key",
        "sliders",
        "plus",
        "trash",
        "edit",
        "hard_drive",
        "pin",
        "server",
        "chevron_up",
        "info",
        "more_horizontal",
    )
    for icon_name in (*REQUIRED_ICON_NAMES, *expected_new_icons):
        assert icon_name in BUILTIN_ICON_PATHS

    for name in BUILTIN_ICON_PATHS:
        doc = build_svg_document(name, "#2DD4BF")
        assert "<symbol" not in doc and "<use" not in doc and "rgba(" not in doc.lower()
        pixmap = render_svg_pixmap(name, 20, "#2DD4BF", dpr=1.5)
        assert not pixmap.isNull(), f"Icon {name!r} rendered null pixmap"
        assert pixmap.width() == math.ceil(20 * 1.5)
        assert pixmap.height() == math.ceil(20 * 1.5)
        assert pixmap.devicePixelRatio() == pytest.approx(1.5)
        img = pixmap.toImage()
        has_visible_pixel = any(
            img.pixelColor(x, y).alpha() > 0 for y in range(img.height()) for x in range(img.width())
        )
        assert has_visible_pixel, f"Icon {name!r} rendered 0 visible pixels"

    # Cache hit & DPR key separation check across 100% / 125% / 150% / 175% / 200%
    clear_icon_cache()
    for dpr in (1.0, 1.25, 1.5, 1.75, 2.0):
        pm1 = render_svg_pixmap("subtitle_studio", 16, "#F3F3F3", dpr=dpr)
        pm2 = render_svg_pixmap("subtitle_studio", 16, "#F3F3F3", dpr=dpr)
        assert pm1.cacheKey() == pm2.cacheKey()
        assert pm1.width() == math.ceil(16 * dpr)
        assert pm1.devicePixelRatio() == pytest.approx(dpr)

    stats = icon_cache_stats()
    assert stats.entries == 5
    assert stats.misses == 5
    assert stats.hits == 5
    keys = icon_cache_keys()
    assert ("subtitle_studio", 16, "#f3f3f3", 1.5) in keys

    # Engine & QIcon integration
    engine = TintedSvgIconEngine("lock", "#0F766E", default_dpr=2.0)
    cloned = engine.clone()
    assert isinstance(cloned, TintedSvgIconEngine)
    icon = make_tinted_icon("lock", "#0F766E", default_dpr=2.0)
    pm = icon.pixmap(QSize(16, 16), QIcon.Mode.Normal, QIcon.State.Off)
    assert not pm.isNull()
    assert pm.width() == 32


@pytest.mark.gui
def test_apply_to_application_skips_redundant_set_style_and_qss_reapply(qapp, monkeypatch: pytest.MonkeyPatch) -> None:
    from PySide6.QtWidgets import QApplication, QStyleFactory

    from wield.ui_kit.theme import WieldTheme

    backend = _StubChromeBackend(accent_hex="#0078D4", win11=True)
    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=backend)
    theme.apply_to_application(qapp)

    set_style_calls: list[object] = []
    set_qss_calls: list[str] = []
    orig_set_style = QApplication.setStyle
    orig_set_qss = qapp.setStyleSheet

    def _spy_set_style(style_arg: object) -> object:
        set_style_calls.append(style_arg)
        return orig_set_style(style_arg)  # type: ignore[arg-type]

    def _spy_set_qss(qss: str) -> None:
        set_qss_calls.append(qss)
        orig_set_qss(qss)

    monkeypatch.setattr(QApplication, "setStyle", staticmethod(_spy_set_style))
    monkeypatch.setattr(qapp, "setStyleSheet", _spy_set_qss)

    # Identical re-application must skip both app.setStyle() and app.setStyleSheet()
    # even though Qt's QStyleSheetStyle proxy clears app.style().objectName().
    theme.apply_to_application(qapp)
    assert set_style_calls == []
    assert set_qss_calls == []

    # Switching Light <-> Dark updates QSS once per mode change without re-running app.setStyle()!
    theme.set_mode("light", app=qapp)
    assert set_style_calls == []
    assert len(set_qss_calls) == 1

    theme.set_mode("dark", app=qapp)
    assert set_style_calls == []
    assert len(set_qss_calls) == 2

    # Switching to a backend requesting a genuinely different available style still applies it cleanly.
    available = {k.lower() for k in QStyleFactory.keys()}
    if "windows11" in available and "fusion" in available:
        # Even if external code calls app.setStyle("Fusion") while QSS is non-empty,
        # apply_to_application() unwraps QStyleSheetStyle and detects the real underlying style.
        orig_set_style("Fusion")
        set_style_calls.clear()
        theme.apply_to_application(qapp)
        assert len(set_style_calls) == 1
        assert str(set_style_calls[0]).lower() == "windows11"

        set_style_calls.clear()
        win10_theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=_StubChromeBackend(win11=False))
        win10_theme.apply_to_application(qapp)
        assert len(set_style_calls) == 1
        assert str(set_style_calls[0]).lower() == "fusion"


@pytest.mark.gui
def test_crafted_controls_and_button_variants_render_across_theme_switches(qapp) -> None:
    from PySide6.QtWidgets import QVBoxLayout, QWidget

    from wield.ui_kit.theme import WieldTheme
    from wield.ui_kit.widgets import (
        WieldActivityRailButton,
        WieldCheckBox,
        WieldComboBox,
        WieldDoubleSpinBox,
        WieldInfoTip,
        WieldSpinBox,
        apply_button_variant,
        make_action_button,
        make_info_tip_button,
    )

    theme = WieldTheme(mode="light", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    theme.apply_to_application(qapp)

    host = QWidget()
    layout = QVBoxLayout(host)

    primary_btn = make_action_button("保存设置", variant="primary", icon_name="check", theme=theme, parent=host)
    secondary_btn = make_action_button("测试连通", variant="secondary", parent=host)
    tonal_btn = make_action_button(
        "润色翻译", variant="tonal", size="sm", icon_name="sparkles", theme=theme, parent=host
    )
    ghost_btn = make_action_button("刷新", variant="ghost", size="sm", icon_name="refresh", theme=theme, parent=host)
    danger_btn = make_action_button(
        "清除密钥", variant="danger-ghost", size="sm", icon_name="trash", theme=theme, parent=host
    )
    info_tip = make_info_tip_button("纯离线锁开启时仅允许回环流量。", theme=theme, parent=host)
    combo = WieldComboBox(theme=theme, parent=host)
    combo.addItems(["选项一", "选项二"])
    spin = WieldSpinBox(theme=theme, parent=host)
    spin.setRange(0, 100)
    spin.setValue(20)
    dspin = WieldDoubleSpinBox(theme=theme, parent=host)
    dspin.setRange(0.0, 2.0)
    dspin.setValue(0.6)
    chk_on = WieldCheckBox("启用流式输出", theme=theme, parent=host)
    chk_on.setChecked(True)
    chk_off = WieldCheckBox("禁用项", theme=theme, parent=host)
    chk_off.setChecked(False)
    rail_btn = WieldActivityRailButton("ai_workbench", "ai_workbench", theme=theme, title="大模型工作台", parent=host)
    rail_btn.setChecked(True)

    for w in (
        primary_btn,
        secondary_btn,
        tonal_btn,
        ghost_btn,
        danger_btn,
        info_tip,
        combo,
        spin,
        dspin,
        chk_on,
        chk_off,
        rail_btn,
    ):
        layout.addWidget(w)

    assert primary_btn.property("btnVariant") == "primary"
    assert tonal_btn.property("btnVariant") == "tonal"
    assert tonal_btn.property("btnSize") == "sm"
    assert isinstance(info_tip, WieldInfoTip)
    assert info_tip.width() == 22 and info_tip.height() == 22
    assert combo.property("wieldControl") is True
    assert spin.property("wieldControl") is True
    assert dspin.property("wieldControl") is True
    assert chk_on.property("wieldControl") is True

    apply_button_variant(secondary_btn, "tonal", size="lg")
    assert secondary_btn.property("btnVariant") == "tonal"
    assert secondary_btn.property("btnSize") == "lg"

    host.resize(320, 480)
    host.show()
    qapp.processEvents()
    pm_light = host.grab()
    assert not pm_light.isNull() and pm_light.width() > 0

    theme.set_mode("dark", app=qapp)
    qapp.processEvents()
    pm_dark = host.grab()
    assert not pm_dark.isNull() and pm_dark.width() > 0

    host.close()
    host.deleteLater()
