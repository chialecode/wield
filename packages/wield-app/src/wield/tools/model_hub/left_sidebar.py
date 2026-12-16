"""Left sidebar for Wield's Model & Component Download Center (`model_hub`).

Provides:
- Borderless flat **"按应用筛选"** navigation (`全部资产` + dynamically discovered app/module entries
  derived from `ManagedAssetSpec.used_by_apps` and `APP_BUNDLES`)
- Borderless **"在线模型库"** entry (`Hugging Face 搜索`) for on-demand online model discovery
- Full Up/Down/Home/End keyboard navigation across all navigation entries
- Clean flat readiness & disk usage summary block (zero hardcoded per-app install button)
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QEvent, QObject, QSize, Qt, Signal
from PySide6.QtGui import QColor, QKeyEvent
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from wield.media.asset_catalog import app_display_name_zh
from wield.tools.model_hub.controller import HubSummary, format_bytes
from wield.ui_kit.icons import make_tinted_icon
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.tokens import MONO_FONT_FAMILY
from wield.ui_kit.widgets import WieldIconButton, repolish_widget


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


def _compile_left_sidebar_qss(theme: WieldTheme) -> str:
    t = theme.tokens
    hover_bg = _surface_hover(theme)
    selected_bg = _surface_selected(theme)
    checked_border = f"1px solid {t.border_hairline}" if theme.high_contrast else "none"
    return f"""
QWidget#ModelHubLeftSidebar {{
    background: transparent;
}}
QScrollArea#ModelHubLeftScroll {{
    background: transparent;
    border: none;
}}
QWidget#ModelHubLeftScrollBody {{
    background: transparent;
}}
QLabel#ModelHubSidebarTitle {{
    font-size: 16px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#ModelHubGroupLabel {{
    font-size: 11px;
    font-weight: 600;
    color: {t.text_muted};
    background: transparent;
    padding: 2px 6px;
}}
QPushButton#ModelHubCategoryBtn {{
    background: transparent;
    color: {t.text_secondary};
    border: none;
    border-radius: 8px;
    padding: 7px 12px;
    text-align: left;
    font-size: 13px;
    font-weight: 500;
}}
QPushButton#ModelHubCategoryBtn:hover {{
    background-color: {hover_bg};
    color: {t.text_primary};
}}
QPushButton#ModelHubCategoryBtn:checked {{
    background-color: {selected_bg};
    color: {t.text_primary};
    border: {checked_border};
    font-weight: 600;
}}
QPushButton#ModelHubCategoryBtn:focus {{
    border: 2px solid {t.accent_primary};
    padding: 5px 10px;
    outline: none;
}}
QFrame#ModelHubSectionDivider {{
    background-color: {t.border_hairline};
    min-height: 1px;
    max-height: 1px;
}}
QLabel#ModelHubStatLabel {{
    font-size: 12px;
    color: {t.text_muted};
    background: transparent;
}}
QLabel#ModelHubStatValue {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 13px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#ModelHubStatValue[allReady="true"] {{
    color: {t.status_ok};
}}
QLabel#ModelHubStatHint {{
    font-size: 11px;
    color: {t.text_muted};
    background: transparent;
}}
"""


class ModelHubLeftSidebar(QWidget):
    """Borderless dynamic per-app filter navigation, HF Search entry, and flat summary block."""

    nav_changed = Signal(str)
    app_filter_changed = Signal(str)
    hf_search_requested = Signal()
    refresh_requested = Signal()

    def __init__(self, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self._active_nav: str = "all"
        self._discovered_apps: tuple[str, ...] = ()
        self._nav_order: list[str] = []
        self._nav_buttons: dict[str, QPushButton] = {}
        self._dynamic_app_buttons: dict[str, QPushButton] = {}

        self.setObjectName("ModelHubLeftSidebar")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self._build_ui()
        self._apply_theme_qss()
        self._theme.theme_changed.connect(self._on_theme_changed)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Calm borderless top header
        header = QWidget(self)
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(16, 16, 10, 8)
        header_layout.setSpacing(6)

        title = QLabel("模型与组件", header)
        title.setObjectName("ModelHubSidebarTitle")
        header_layout.addWidget(title, 1)

        self._refresh_btn = WieldIconButton(
            "refresh",
            theme=self._theme,
            accessible_name="刷新资产状态",
            tooltip="重新扫描本地模型与组件目录",
            icon_size=15,
            min_hit_size=32,
            parent=header,
        )
        self._refresh_btn.clicked.connect(self.refresh_requested.emit)
        header_layout.addWidget(self._refresh_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addWidget(header)

        scroll = QScrollArea(self)
        scroll.setObjectName("ModelHubLeftScroll")
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        body = QWidget(scroll)
        body.setObjectName("ModelHubLeftScrollBody")
        body.setMinimumWidth(0)
        self._scroll_body = body
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(10, 6, 10, 14)
        body_layout.setSpacing(12)

        # Exclusive nav button group across all app entries + HF Search
        self._nav_group = QButtonGroup(self)
        self._nav_group.setExclusive(True)

        # Section 1: 按应用筛选 (全部资产 + dynamically rendered app buttons)
        app_section = QVBoxLayout()
        app_section.setContentsMargins(0, 0, 0, 0)
        app_section.setSpacing(3)

        app_group_label = QLabel("按应用筛选", body)
        app_group_label.setObjectName("ModelHubGroupLabel")
        app_section.addWidget(app_group_label)

        self._all_btn = self._create_nav_button(
            "all",
            label="全部资产",
            accessible_name="按应用筛选：全部资产",
            tooltip="显示全部应用的模型、工具与隔离运行环境",
            parent=body,
        )
        self._all_btn.setChecked(True)
        app_section.addWidget(self._all_btn)

        self._dynamic_apps_layout = QVBoxLayout()
        self._dynamic_apps_layout.setContentsMargins(0, 0, 0, 0)
        self._dynamic_apps_layout.setSpacing(3)
        app_section.addLayout(self._dynamic_apps_layout)

        body_layout.addLayout(app_section)

        # Subtle divider between app filter and online hub
        hf_divider = QFrame(body)
        hf_divider.setObjectName("ModelHubSectionDivider")
        body_layout.addWidget(hf_divider)

        # Section 2: 在线模型库 (Hugging Face 搜索)
        online_section = QVBoxLayout()
        online_section.setContentsMargins(0, 0, 0, 0)
        online_section.setSpacing(3)

        online_group_label = QLabel("在线模型库", body)
        online_group_label.setObjectName("ModelHubGroupLabel")
        online_section.addWidget(online_group_label)

        self._hf_btn = self._create_nav_button(
            "hf_search",
            label="Hugging Face 搜索",
            accessible_name="Hugging Face 在线模型搜索",
            tooltip="搜索 Hugging Face 大语言模型（GGUF）与离线语音模型并按需下载",
            parent=body,
        )
        self._hf_btn.setIconSize(QSize(15, 15))
        online_section.addWidget(self._hf_btn)

        body_layout.addLayout(online_section)

        divider_summary = QFrame(body)
        divider_summary.setObjectName("ModelHubSectionDivider")
        body_layout.addWidget(divider_summary)

        # Clean flat summary block (quiet typography, zero nested box borders)
        summary_block = QWidget(body)
        summary_layout = QVBoxLayout(summary_block)
        summary_layout.setContentsMargins(6, 2, 6, 2)
        summary_layout.setSpacing(6)

        ready_row = QHBoxLayout()
        ready_row.setContentsMargins(0, 0, 0, 0)
        ready_title = QLabel("就绪状态", summary_block)
        ready_title.setObjectName("ModelHubStatLabel")
        self._ready_value_label = QLabel("0 / 0 已就绪", summary_block)
        self._ready_value_label.setObjectName("ModelHubStatValue")
        self._ready_value_label.setProperty("allReady", False)
        self._ready_value_label.setAccessibleName("已就绪资产数量")
        ready_row.addWidget(ready_title)
        ready_row.addStretch(1)
        ready_row.addWidget(self._ready_value_label)
        summary_layout.addLayout(ready_row)

        disk_row = QHBoxLayout()
        disk_row.setContentsMargins(0, 0, 0, 0)
        disk_title = QLabel("磁盘占用", summary_block)
        disk_title.setObjectName("ModelHubStatLabel")
        self._disk_value_label = QLabel("0 B", summary_block)
        self._disk_value_label.setObjectName("ModelHubStatValue")
        self._disk_value_label.setAccessibleName("模型与工具目录本地磁盘占用")
        disk_row.addWidget(disk_title)
        disk_row.addStretch(1)
        disk_row.addWidget(self._disk_value_label)
        summary_layout.addLayout(disk_row)

        self._disk_hint_label = QLabel("模型 0 B · 工具 0 B", summary_block)
        self._disk_hint_label.setObjectName("ModelHubStatHint")
        self._disk_hint_label.setWordWrap(True)
        summary_layout.addWidget(self._disk_hint_label)

        body_layout.addWidget(summary_block)
        body_layout.addStretch(1)

        scroll.setWidget(body)
        root.addWidget(scroll, 1)

        self._nav_order = ["all", "hf_search"]
        self._refresh_nav_icons()

    def _create_nav_button(
        self,
        nav_key: str,
        *,
        label: str,
        accessible_name: str,
        tooltip: str,
        parent: QWidget,
    ) -> QPushButton:
        btn = QPushButton(label, parent)
        btn.setObjectName("ModelHubCategoryBtn")
        btn.setCheckable(True)
        btn.setMinimumSize(32, 36)
        btn.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        btn.setAccessibleName(accessible_name)
        btn.setToolTip(tooltip)
        btn.clicked.connect(self._make_nav_handler(nav_key))
        btn.installEventFilter(self)
        self._nav_group.addButton(btn)
        self._nav_buttons[nav_key] = btn
        return btn

    def _rebuild_app_buttons(self, discovered_apps: tuple[str, ...]) -> None:
        if discovered_apps == self._discovered_apps:
            return

        for app_id, btn in list(self._dynamic_app_buttons.items()):
            self._nav_group.removeButton(btn)
            self._nav_buttons.pop(app_id, None)
            self._dynamic_apps_layout.removeWidget(btn)
            btn.removeEventFilter(self)
            btn.hide()
            btn.setParent(None)
            btn.deleteLater()
        self._dynamic_app_buttons.clear()

        for app_id in discovered_apps:
            label = app_display_name_zh(app_id)
            btn = self._create_nav_button(
                app_id,
                label=label,
                accessible_name=f"按应用筛选：{label}",
                tooltip=f"仅显示「{label}」所需的模型、工具与运行环境",
                parent=self._scroll_body,
            )
            self._dynamic_app_buttons[app_id] = btn
            self._dynamic_apps_layout.addWidget(btn)

        self._discovered_apps = discovered_apps
        self._nav_order = ["all", *discovered_apps, "hf_search"]

        if self._active_nav not in self._nav_buttons:
            self._active_nav = "all"
        active_btn = self._nav_buttons[self._active_nav]
        active_btn.blockSignals(True)
        active_btn.setChecked(True)
        active_btn.blockSignals(False)
        self._refresh_nav_icons()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.KeyPress and isinstance(event, QKeyEvent) and isinstance(watched, QPushButton):
            key = event.key()
            if key in (Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End) and self._nav_order:
                idx = self._index_for_button(watched)
                if idx is not None:
                    if key == Qt.Key.Key_Up:
                        target_idx = (idx - 1) % len(self._nav_order)
                    elif key == Qt.Key.Key_Down:
                        target_idx = (idx + 1) % len(self._nav_order)
                    elif key == Qt.Key.Key_Home:
                        target_idx = 0
                    else:
                        target_idx = len(self._nav_order) - 1
                    target_key = self._nav_order[target_idx]
                    self._nav_buttons[target_key].setFocus(Qt.FocusReason.ShortcutFocusReason)
                    self._select_nav(target_key)
                    return True
        return super().eventFilter(watched, event)

    def _index_for_button(self, button: QPushButton) -> int | None:
        for idx, nav_key in enumerate(self._nav_order):
            if self._nav_buttons.get(nav_key) is button:
                return idx
        return None

    @property
    def active_nav(self) -> str:
        return self._active_nav

    @property
    def active_app_id(self) -> str:
        return self._active_nav if self._active_nav != "hf_search" else "all"

    @property
    def discovered_apps(self) -> tuple[str, ...]:
        return self._discovered_apps

    @property
    def hf_search_button(self) -> QPushButton:
        return self._hf_btn

    @property
    def ready_value_label(self) -> QLabel:
        return self._ready_value_label

    @property
    def disk_value_label(self) -> QLabel:
        return self._disk_value_label

    def app_nav_keys(self) -> tuple[str, ...]:
        return ("all", *self._discovered_apps)

    def nav_button(self, key: str) -> QPushButton:
        return self._nav_buttons[key]

    def app_button(self, app_id: str) -> QPushButton:
        return self._nav_buttons[app_id]

    def set_active_nav(self, key: str, *, emit_signal: bool = True) -> None:
        self._select_nav(key, emit_signal=emit_signal)

    def _make_nav_handler(self, nav_key: str) -> Callable[[bool], None]:
        def _handle(_checked: bool = False) -> None:
            self._select_nav(nav_key)

        return _handle

    def _select_nav(self, nav_key: str, *, emit_signal: bool = True) -> None:
        btn = self._nav_buttons[nav_key]
        btn.blockSignals(True)
        btn.setChecked(True)
        btn.blockSignals(False)
        changed = self._active_nav != nav_key
        self._active_nav = nav_key
        self._refresh_nav_icons()
        if changed and emit_signal:
            self.nav_changed.emit(nav_key)
            if nav_key == "hf_search":
                self.hf_search_requested.emit()
            else:
                self.app_filter_changed.emit(nav_key)

    def update_summary(self, summary: HubSummary) -> None:
        """Sync dynamic app entries, asset counts, ready counter, and disk usage."""
        self._rebuild_app_buttons(summary.discovered_apps)

        all_count = summary.app_counts.get("all", summary.total_count)
        self._all_btn.setText(f"全部资产 ({all_count})")

        for app_id, btn in self._dynamic_app_buttons.items():
            label = app_display_name_zh(app_id)
            count = summary.app_counts.get(app_id, 0)
            btn.setText(f"{label} ({count})")

        self._hf_btn.setText("Hugging Face 搜索")

        self._ready_value_label.setText(f"{summary.ready_count} / {summary.total_count} 已就绪")
        all_ready = summary.total_count > 0 and summary.ready_count == summary.total_count
        self._ready_value_label.setProperty("allReady", all_ready)
        repolish_widget(self._ready_value_label)

        self._disk_value_label.setText(format_bytes(summary.disk_usage_bytes))
        disk_hint = f"模型 {format_bytes(summary.models_bytes)} · 工具 {format_bytes(summary.bin_bytes)}"
        if summary.mounted_llm_count > 0:
            disk_hint = f"{disk_hint} · 外部挂载 {summary.mounted_llm_count} 个"
        self._disk_hint_label.setText(disk_hint)
        self._disk_value_label.setToolTip(
            f"模型目录：{format_bytes(summary.models_bytes)}\n"
            f"工具目录 (bin/)：{format_bytes(summary.bin_bytes)}\n"
            f"隔离环境 (envs/)：{format_bytes(summary.envs_bytes)}"
            + (
                f"\n只读外部挂载：{summary.readonly_mount_count} 个目录（{summary.mounted_llm_count} 个 GGUF）"
                if summary.readonly_mount_count > 0
                else ""
            )
        )

    def _refresh_nav_icons(self) -> None:
        color = (
            self._theme.tokens.text_primary if self._active_nav == "hf_search" else self._theme.tokens.text_secondary
        )
        self._hf_btn.setIcon(make_tinted_icon("search", color))

    def _apply_theme_qss(self) -> None:
        self.setStyleSheet(_compile_left_sidebar_qss(self._theme))
        self._refresh_nav_icons()

    def _on_theme_changed(self, _resolved: str) -> None:
        self._apply_theme_qss()


__all__ = ["ModelHubLeftSidebar"]
