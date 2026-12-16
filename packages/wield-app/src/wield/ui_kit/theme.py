"""Qt runtime theme engine (`WieldTheme`) backed by pure-Python `wield.ui_kit.tokens`.

Implements Light / Dark / System switching via Qt 6.8+ `QGuiApplication.styleHints().setColorScheme(...)`,
reads optional Windows DWM `AccentColor` with Apple macOS Sequoia neutral palette + sparing Apple System Blue
micro-accent fallback, and compiles clean QSS so zero hardcoded color hexes scatter into workbench or tool widgets.
"""

from __future__ import annotations

from collections.abc import Mapping

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QColor, QGuiApplication, QPalette
from PySide6.QtWidgets import QApplication, QProxyStyle, QStyle, QStyleFactory

from wield.platform import WindowChromeBackend, create_window_chrome_backend
from wield.ui_kit.icons import clear_icon_cache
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
    temper_system_accent,
)

__all__ = [
    "DEFAULT_ACCENT_DARK",
    "DEFAULT_ACCENT_DARK_CTA",
    "DEFAULT_ACCENT_LIGHT",
    "MONO_FONT_FAMILY",
    "REQUIRED_SEMANTIC_TOKEN_KEYS",
    "ResolvedTheme",
    "ThemeMode",
    "UI_FONT_FAMILY",
    "WieldColorTokens",
    "WieldTheme",
    "build_color_tokens",
    "calibrate_accent_for_wcag_aa",
    "compile_wield_qss",
    "contrast_ratio",
    "relative_luminance",
    "temper_system_accent",
]


_APP_APPLIED_STYLE_PROP = "_wield_applied_qt_style"


def _effective_style_name(style: QStyle | None) -> str:
    """Resolve underlying Qt style name even when wrapped in `QProxyStyle` or `QStyleSheetStyle`."""
    seen: set[int] = set()
    cur: QStyle | None = style
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        name = cur.objectName().strip().lower()
        if name:
            return name
        if isinstance(cur, QProxyStyle):
            base = cur.baseStyle()
            if base is not None and id(base) not in seen:
                cur = base
                continue
        child_style = next(
            (child for child in cur.children() if isinstance(child, QStyle) and id(child) not in seen),
            None,
        )
        if child_style is not None:
            cur = child_style
            continue
        break
    return ""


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
        use_system_accent: bool = False,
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
        """Configure whether `accent.primary` follows Windows DWM AccentColor or Wield Apple System Blue."""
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
        desired_style: str | None = None
        if self._chrome_backend.is_windows_11 and "windows11" in available:
            desired_style = available["windows11"]
        elif "fusion" in available:
            desired_style = available["fusion"]
        if desired_style is not None:
            desired_lower = desired_style.lower()
            current_name = _effective_style_name(app.style())
            recorded_name = str(app.property(_APP_APPLIED_STYLE_PROP) or "").lower()
            already_applied = current_name == desired_lower or (current_name == "" and recorded_name == desired_lower)
            if not already_applied:
                app.setStyle(desired_style)
            if recorded_name != desired_lower:
                app.setProperty(_APP_APPLIED_STYLE_PROP, desired_lower)

        self._sync_qt_color_scheme(self._mode)
        palette = _build_qt_palette(self._tokens)
        if app.palette() != palette:
            app.setPalette(palette)
        if app.styleSheet() != self._compiled_qss:
            app.setStyleSheet(self._compiled_qss)
        return self._compiled_qss
