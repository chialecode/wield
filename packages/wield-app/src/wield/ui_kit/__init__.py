"""Wield native zero-WebView UI kit (`WieldTheme`, `TintedSvgIconEngine`, `WieldFramelessChrome`).

Pure-Python token exports are available immediately without importing `PySide6`; Qt-backed
exports load lazily via PEP 562 `__getattr__` so headless environments without `libEGL.so.1`
can still import `wield.ui_kit.tokens` cleanly.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from wield.ui_kit.tokens import (
    DEFAULT_ACCENT_DARK,
    DEFAULT_ACCENT_DARK_CTA,
    DEFAULT_ACCENT_LIGHT,
    MONO_FONT_FAMILY,
    REQUIRED_SEMANTIC_TOKEN_KEYS,
    UI_FONT_FAMILY,
    ResolvedTheme,
    ThemeMode,
    WieldColorTokens,
    build_color_tokens,
    calibrate_accent_for_wcag_aa,
    compile_wield_qss,
    contrast_ratio,
    relative_luminance,
)

if TYPE_CHECKING:
    from wield.ui_kit.frameless import WieldFramelessChrome
    from wield.ui_kit.icons import (
        BUILTIN_ICON_PATHS,
        REQUIRED_ICON_NAMES,
        ColorResolver,
        IconCacheKey,
        IconCacheStats,
        TintedSvgIconEngine,
        build_svg_document,
        clear_icon_cache,
        icon_cache_keys,
        icon_cache_stats,
        make_tinted_icon,
        normalize_dpr,
        render_svg_pixmap,
    )
    from wield.ui_kit.theme import WieldTheme
    from wield.ui_kit.widgets import (
        ButtonSize,
        ButtonVariant,
        WieldActivityRailButton,
        WieldButton,
        WieldCard,
        WieldCheckBox,
        WieldComboBox,
        WieldDoubleSpinBox,
        WieldEmptyState,
        WieldIconButton,
        WieldInfoTip,
        WieldPaneHeader,
        WieldSpinBox,
        apply_button_variant,
        make_action_button,
        make_info_tip_button,
        make_theme_icon_resolver,
        parse_token_color,
        repolish_widget,
    )

_LAZY_EXPORTS: dict[str, str] = {
    "WieldFramelessChrome": "wield.ui_kit.frameless",
    "BUILTIN_ICON_PATHS": "wield.ui_kit.icons",
    "REQUIRED_ICON_NAMES": "wield.ui_kit.icons",
    "ColorResolver": "wield.ui_kit.icons",
    "IconCacheKey": "wield.ui_kit.icons",
    "IconCacheStats": "wield.ui_kit.icons",
    "TintedSvgIconEngine": "wield.ui_kit.icons",
    "build_svg_document": "wield.ui_kit.icons",
    "clear_icon_cache": "wield.ui_kit.icons",
    "icon_cache_keys": "wield.ui_kit.icons",
    "icon_cache_stats": "wield.ui_kit.icons",
    "make_tinted_icon": "wield.ui_kit.icons",
    "normalize_dpr": "wield.ui_kit.icons",
    "render_svg_pixmap": "wield.ui_kit.icons",
    "WieldTheme": "wield.ui_kit.theme",
    "ButtonSize": "wield.ui_kit.widgets",
    "ButtonVariant": "wield.ui_kit.widgets",
    "WieldActivityRailButton": "wield.ui_kit.widgets",
    "WieldButton": "wield.ui_kit.widgets",
    "WieldCard": "wield.ui_kit.widgets",
    "WieldCheckBox": "wield.ui_kit.widgets",
    "WieldComboBox": "wield.ui_kit.widgets",
    "WieldDoubleSpinBox": "wield.ui_kit.widgets",
    "WieldEmptyState": "wield.ui_kit.widgets",
    "WieldIconButton": "wield.ui_kit.widgets",
    "WieldInfoTip": "wield.ui_kit.widgets",
    "WieldPaneHeader": "wield.ui_kit.widgets",
    "WieldSpinBox": "wield.ui_kit.widgets",
    "apply_button_variant": "wield.ui_kit.widgets",
    "make_action_button": "wield.ui_kit.widgets",
    "make_info_tip_button": "wield.ui_kit.widgets",
    "make_theme_icon_resolver": "wield.ui_kit.widgets",
    "parse_token_color": "wield.ui_kit.widgets",
    "repolish_widget": "wield.ui_kit.widgets",
}


def __getattr__(name: str) -> Any:
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(module_name)
    value = getattr(module, name)
    globals()[name] = value
    return value


__all__ = [
    "BUILTIN_ICON_PATHS",
    "ButtonSize",
    "ButtonVariant",
    "ColorResolver",
    "DEFAULT_ACCENT_DARK",
    "DEFAULT_ACCENT_DARK_CTA",
    "DEFAULT_ACCENT_LIGHT",
    "IconCacheKey",
    "IconCacheStats",
    "MONO_FONT_FAMILY",
    "REQUIRED_ICON_NAMES",
    "REQUIRED_SEMANTIC_TOKEN_KEYS",
    "ResolvedTheme",
    "ThemeMode",
    "TintedSvgIconEngine",
    "UI_FONT_FAMILY",
    "WieldActivityRailButton",
    "WieldButton",
    "WieldCard",
    "WieldCheckBox",
    "WieldColorTokens",
    "WieldComboBox",
    "WieldDoubleSpinBox",
    "WieldEmptyState",
    "WieldFramelessChrome",
    "WieldIconButton",
    "WieldInfoTip",
    "WieldPaneHeader",
    "WieldSpinBox",
    "WieldTheme",
    "apply_button_variant",
    "build_color_tokens",
    "build_svg_document",
    "calibrate_accent_for_wcag_aa",
    "clear_icon_cache",
    "compile_wield_qss",
    "contrast_ratio",
    "icon_cache_keys",
    "icon_cache_stats",
    "make_action_button",
    "make_info_tip_button",
    "make_theme_icon_resolver",
    "make_tinted_icon",
    "normalize_dpr",
    "parse_token_color",
    "relative_luminance",
    "render_svg_pixmap",
    "repolish_widget",
]
