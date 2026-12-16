"""Categorized left navigation sidebar for Wield's Settings & About Center (`settings_center`).

Renders a calm, border-light vertical navigation list with neutral rounded tonal pills
and full keyboard accessibility (`Tab`, `Up`/`Down`, `Home`/`End`).
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QEvent, QObject, QSize, Qt, Signal
from PySide6.QtGui import QColor, QKeyEvent
from PySide6.QtWidgets import (
    QButtonGroup,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from wield.tools.settings_center import SETTINGS_CATEGORIES, SettingsCategoryId
from wield.ui_kit.icons import make_tinted_icon
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.widgets import make_theme_icon_resolver

_CATEGORY_ICON_MAP: dict[SettingsCategoryId, str] = {
    "appearance": "sidebar_left",
    "storage": "folder",
    "network": "shortcut",
    "sources": "download",
    "asr": "subtitle_studio",
    "llm": "vram",
    "logs": "terminal",
    "about": "wield_brand",
}


def _alpha_tint(color_str: str, alpha: float) -> str:
    color = QColor(color_str)
    if not color.isValid():
        return color_str
    return f"rgba({color.red()}, {color.green()}, {color.blue()}, {alpha:.3f})"


def _surface_hover(theme: WieldTheme) -> str:
    raw: object = getattr(theme.tokens, "surface_hover", None)
    if isinstance(raw, str) and raw:
        return raw
    return _alpha_tint(theme.tokens.text_primary, 0.06 if theme.is_dark else 0.045)


def _surface_selected(theme: WieldTheme) -> str:
    raw: object = getattr(theme.tokens, "surface_selected", None)
    if isinstance(raw, str) and raw:
        return raw
    return _alpha_tint(theme.tokens.text_primary, 0.10 if theme.is_dark else 0.075)


def _compile_sidebar_qss(theme: WieldTheme) -> str:
    t = theme.tokens
    hover_bg = _surface_hover(theme)
    selected_bg = _surface_selected(theme)
    checked_border = f"1px solid {t.border_hairline}" if theme.high_contrast else "none"
    return f"""
QWidget#SettingsLeftSidebar {{
    background: transparent;
}}
QLabel#SettingsSidebarTitle {{
    font-size: 16px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
    padding: 4px 6px;
}}
QPushButton#SettingsCategoryNavBtn {{
    background: transparent;
    color: {t.text_secondary};
    border: none;
    border-radius: 8px;
    padding: 8px 12px;
    text-align: left;
    font-size: 13px;
    font-weight: 500;
}}
QPushButton#SettingsCategoryNavBtn:hover {{
    background-color: {hover_bg};
    color: {t.text_primary};
}}
QPushButton#SettingsCategoryNavBtn:checked {{
    background-color: {selected_bg};
    color: {t.text_primary};
    border: {checked_border};
    font-weight: 600;
}}
QPushButton#SettingsCategoryNavBtn:focus {{
    border: 2px solid {t.accent_primary};
    padding: 6px 10px;
    outline: none;
}}
"""


class SettingsCenterLeftSidebar(QWidget):
    """Borderless categorized navigation sidebar for `settings_center`."""

    category_selected = Signal(str)

    def __init__(self, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self._category_order: list[SettingsCategoryId] = []
        self._buttons: dict[SettingsCategoryId, QPushButton] = {}
        self._active_category: SettingsCategoryId = "appearance"

        self.setObjectName("SettingsLeftSidebar")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self._build_ui()
        self._apply_theme_qss()
        self._refresh_icons()
        self._theme.theme_changed.connect(self._on_theme_changed)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 18, 12, 16)
        root.setSpacing(12)

        self._title_label = QLabel("设置", self)
        self._title_label.setObjectName("SettingsSidebarTitle")
        self._title_label.setAccessibleName("设置导航标题")
        root.addWidget(self._title_label)

        nav_layout = QVBoxLayout()
        nav_layout.setContentsMargins(0, 0, 0, 0)
        nav_layout.setSpacing(4)

        self._button_group = QButtonGroup(self)
        self._button_group.setExclusive(True)

        for cat_id, label, subtitle in SETTINGS_CATEGORIES:
            btn = QPushButton(f"  {label}", self)
            btn.setObjectName("SettingsCategoryNavBtn")
            btn.setCheckable(True)
            btn.setMinimumSize(32, 38)
            btn.setIconSize(QSize(16, 16))
            btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            btn.setAccessibleName(f"设置分类：{label}")
            btn.setAccessibleDescription(subtitle)
            btn.setToolTip(subtitle)
            btn.clicked.connect(self._make_click_handler(cat_id))
            btn.toggled.connect(self._make_toggle_refresh(btn))
            btn.installEventFilter(self)

            self._button_group.addButton(btn)
            self._buttons[cat_id] = btn
            self._category_order.append(cat_id)
            nav_layout.addWidget(btn)

        root.addLayout(nav_layout)
        root.addStretch(1)

        self._buttons[self._active_category].setChecked(True)

    def _make_click_handler(self, category_id: SettingsCategoryId) -> Callable[[bool], None]:
        def _handle(_checked: bool = False) -> None:
            self.set_category(category_id, emit_signal=True)

        return _handle

    @staticmethod
    def _make_toggle_refresh(btn: QPushButton) -> Callable[[bool], None]:
        def _refresh(_checked: bool) -> None:
            btn.update()

        return _refresh

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.KeyPress and isinstance(event, QKeyEvent) and isinstance(watched, QPushButton):
            key = event.key()
            if key in (Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End):
                current_idx = self._index_for_button(watched)
                if current_idx is not None:
                    if key == Qt.Key.Key_Up:
                        target_idx = (current_idx - 1) % len(self._category_order)
                    elif key == Qt.Key.Key_Down:
                        target_idx = (current_idx + 1) % len(self._category_order)
                    elif key == Qt.Key.Key_Home:
                        target_idx = 0
                    else:
                        target_idx = len(self._category_order) - 1
                    target_cat = self._category_order[target_idx]
                    target_btn = self._buttons[target_cat]
                    target_btn.setFocus(Qt.FocusReason.ShortcutFocusReason)
                    self.set_category(target_cat, emit_signal=True)
                    return True
        return super().eventFilter(watched, event)

    def _index_for_button(self, button: QPushButton) -> int | None:
        for idx, cat_id in enumerate(self._category_order):
            if self._buttons[cat_id] is button:
                return idx
        return None

    @property
    def active_category(self) -> SettingsCategoryId:
        return self._active_category

    def category_button(self, category_id: SettingsCategoryId) -> QPushButton:
        return self._buttons[category_id]

    def set_category(self, category_id: SettingsCategoryId, *, emit_signal: bool = True) -> None:
        if category_id not in self._buttons:
            raise KeyError(f"Unknown settings category: {category_id!r}")
        btn = self._buttons[category_id]
        btn.blockSignals(True)
        btn.setChecked(True)
        btn.blockSignals(False)
        btn.update()

        changed = self._active_category != category_id
        self._active_category = category_id
        if emit_signal and changed:
            self.category_selected.emit(category_id)

    def _refresh_icons(self) -> None:
        for cat_id, btn in self._buttons.items():
            icon_name = _CATEGORY_ICON_MAP.get(cat_id, "settings_center")
            resolver = make_theme_icon_resolver(
                self._theme,
                normal_attr="text_secondary",
                active_attr="text_primary",
                checked_attr="text_primary",
                disabled_attr="text_muted",
                checked_getter=btn.isChecked,
            )
            btn.setIcon(make_tinted_icon(icon_name, resolver))
            btn.update()

    def _apply_theme_qss(self) -> None:
        self.setStyleSheet(_compile_sidebar_qss(self._theme))

    def _on_theme_changed(self, _resolved: str) -> None:
        self._apply_theme_qss()
        self._refresh_icons()


__all__ = ["SettingsCenterLeftSidebar"]
