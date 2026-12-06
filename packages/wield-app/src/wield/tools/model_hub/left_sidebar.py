"""Left sidebar for Wield's Model & Component Download Center (`model_hub`).

Provides:
- Category filter navigation (`全部资产`, `ASR 语音模型`, `VAD 语音活动检测`,
  `独立工具 (FFmpeg / mpv)`, `隔离运行环境 (envs/asr-*)`)
- Compact summary cards (ready count `X / Y 已就绪` and local disk usage in `<WIELD_MODELS_DIR>` & `bin/`)
- Primary quick action button: `一键安装字幕工坊必备套件`
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Qt, Signal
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

from wield.tools.model_hub.controller import (
    CATEGORY_ENTRIES,
    AssetCategory,
    HubSummary,
    format_bytes,
)
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.tokens import MONO_FONT_FAMILY
from wield.ui_kit.widgets import WieldCard, WieldIconButton, WieldPaneHeader, repolish_widget


def _compile_left_sidebar_qss(theme: WieldTheme) -> str:
    t = theme.tokens
    return f"""
QScrollArea#ModelHubLeftScroll {{
    background: transparent;
    border: none;
}}
QWidget#ModelHubLeftScrollBody {{
    background: transparent;
}}
QLabel#ModelHubGroupLabel {{
    font-size: 11px;
    font-weight: 600;
    color: {t.text_muted};
    background: transparent;
    padding: 2px 4px;
}}
QPushButton#ModelHubCategoryBtn {{
    background: transparent;
    color: {t.text_secondary};
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 6px 10px;
    text-align: left;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#ModelHubCategoryBtn:hover {{
    background-color: {t.surface_subtle};
    color: {t.text_primary};
}}
QPushButton#ModelHubCategoryBtn:checked {{
    background-color: {t.accent_subtle};
    color: {t.accent_primary};
    border: 1px solid {t.border_hairline};
    font-weight: 600;
}}
QPushButton#ModelHubCategoryBtn:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
QLabel#ModelHubStatValue {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 15px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#ModelHubStatValue[allReady="true"] {{
    color: {t.status_ok};
}}
QFrame#ModelHubCardDivider {{
    background-color: {t.border_hairline};
    min-height: 1px;
    max-height: 1px;
}}
QPushButton#ModelHubBundleBtn {{
    background-color: {t.accent_primary};
    color: {t.accent_text};
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 7px 10px;
    font-size: 12px;
    font-weight: 600;
}}
QPushButton#ModelHubBundleBtn:hover {{
    background-color: {t.accent_hover};
}}
QPushButton#ModelHubBundleBtn:pressed {{
    background-color: {t.accent_pressed};
}}
QPushButton#ModelHubBundleBtn:disabled {{
    background-color: {t.surface_subtle};
    color: {t.text_muted};
    border: 1px solid {t.border_hairline};
}}
QPushButton#ModelHubBundleBtn:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
QPushButton#ModelHubBundleBtn[running="true"] {{
    background-color: {t.surface_subtle};
    color: {t.status_err};
    border: 1px solid {t.status_err};
}}
"""


class ModelHubLeftSidebar(QWidget):
    """Category navigation, disk/readiness summary cards, and essential bundle CTA."""

    category_changed = Signal(str)
    install_essential_bundle_requested = Signal()
    cancel_bundle_requested = Signal()
    refresh_requested = Signal()

    def __init__(self, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self._active_category: AssetCategory = "all"
        self._bundle_running = False
        self._category_buttons: dict[AssetCategory, QPushButton] = {}
        self._category_labels: dict[AssetCategory, str] = {}

        self.setObjectName("ModelHubLeftSidebar")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self._build_ui()
        self._apply_theme_qss()
        self._theme.theme_changed.connect(self._on_theme_changed)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        header = WieldPaneHeader("模型与组件", parent=self)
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
        header.add_action_widget(self._refresh_btn)
        root.addWidget(header)

        scroll = QScrollArea(self)
        scroll.setObjectName("ModelHubLeftScroll")
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        body = QWidget(scroll)
        body.setObjectName("ModelHubLeftScrollBody")
        body.setMinimumWidth(0)
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(8, 10, 8, 12)
        body_layout.setSpacing(10)

        cat_heading = QLabel("资产分类", body)
        cat_heading.setObjectName("ModelHubGroupLabel")
        body_layout.addWidget(cat_heading)

        self._cat_group = QButtonGroup(self)
        self._cat_group.setExclusive(True)

        cat_container = QVBoxLayout()
        cat_container.setContentsMargins(0, 0, 0, 0)
        cat_container.setSpacing(4)

        for cat_key, label in CATEGORY_ENTRIES:
            btn = QPushButton(label, body)
            btn.setObjectName("ModelHubCategoryBtn")
            btn.setCheckable(True)
            btn.setMinimumSize(0, 34)
            btn.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            btn.setAccessibleName(f"筛选分类：{label}")
            btn.setToolTip(f"仅显示「{label}」")
            btn.clicked.connect(self._make_category_handler(cat_key))
            self._cat_group.addButton(btn)
            self._category_buttons[cat_key] = btn
            self._category_labels[cat_key] = label
            cat_container.addWidget(btn)

        self._category_buttons["all"].setChecked(True)
        body_layout.addLayout(cat_container)

        # Compact Summary Card
        summary_heading = QLabel("本地资产概览", body)
        summary_heading.setObjectName("ModelHubGroupLabel")
        body_layout.addWidget(summary_heading)

        summary_card = WieldCard(parent=body)
        summary_layout = QVBoxLayout(summary_card)
        summary_layout.setContentsMargins(12, 10, 12, 10)
        summary_layout.setSpacing(8)

        ready_row = QHBoxLayout()
        ready_row.setContentsMargins(0, 0, 0, 0)
        ready_title = QLabel("就绪状态", summary_card)
        ready_title.setObjectName("WieldSecondaryText")
        self._ready_value_label = QLabel("0 / 0 已就绪", summary_card)
        self._ready_value_label.setObjectName("ModelHubStatValue")
        self._ready_value_label.setProperty("allReady", False)
        self._ready_value_label.setAccessibleName("已就绪资产数量")
        ready_row.addWidget(ready_title)
        ready_row.addStretch(1)
        ready_row.addWidget(self._ready_value_label)
        summary_layout.addLayout(ready_row)

        divider = QFrame(summary_card)
        divider.setObjectName("ModelHubCardDivider")
        summary_layout.addWidget(divider)

        disk_row = QHBoxLayout()
        disk_row.setContentsMargins(0, 0, 0, 0)
        disk_title = QLabel("磁盘占用", summary_card)
        disk_title.setObjectName("WieldSecondaryText")
        self._disk_value_label = QLabel("0 B", summary_card)
        self._disk_value_label.setObjectName("ModelHubStatValue")
        self._disk_value_label.setAccessibleName("模型与工具目录本地磁盘占用")
        disk_row.addWidget(disk_title)
        disk_row.addStretch(1)
        disk_row.addWidget(self._disk_value_label)
        summary_layout.addLayout(disk_row)

        self._disk_hint_label = QLabel("模型目录与 bin/ 合计", summary_card)
        self._disk_hint_label.setObjectName("WieldMutedText")
        self._disk_hint_label.setWordWrap(True)
        summary_layout.addWidget(self._disk_hint_label)

        body_layout.addWidget(summary_card)

        # Quick Action Bundle Card
        bundle_card = WieldCard(parent=body)
        bundle_layout = QVBoxLayout(bundle_card)
        bundle_layout.setContentsMargins(12, 10, 12, 10)
        bundle_layout.setSpacing(8)

        bundle_title = QLabel("字幕工坊快速就绪", bundle_card)
        bundle_title.setObjectName("WieldPaneHeaderTitle")
        bundle_layout.addWidget(bundle_title)

        self._bundle_desc_label = QLabel(
            "按序安装 FFmpeg、mpv、Silero VAD、SenseVoice 与隔离 ASR 环境。",
            bundle_card,
        )
        self._bundle_desc_label.setObjectName("WieldMutedText")
        self._bundle_desc_label.setWordWrap(True)
        bundle_layout.addWidget(self._bundle_desc_label)

        self._bundle_btn = QPushButton("一键安装字幕工坊必备套件", bundle_card)
        self._bundle_btn.setObjectName("ModelHubBundleBtn")
        self._bundle_btn.setProperty("running", False)
        self._bundle_btn.setMinimumSize(0, 36)
        self._bundle_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._bundle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._bundle_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._bundle_btn.setAccessibleName("一键安装字幕工坊必备套件")
        self._bundle_btn.setToolTip("按序下载并校验字幕工坊所需的 5 项必备组件")
        self._bundle_btn.clicked.connect(self._on_bundle_clicked)
        bundle_layout.addWidget(self._bundle_btn)

        body_layout.addWidget(bundle_card)
        body_layout.addStretch(1)

        scroll.setWidget(body)
        root.addWidget(scroll, 1)

    @property
    def active_category(self) -> AssetCategory:
        return self._active_category

    @property
    def bundle_button(self) -> QPushButton:
        return self._bundle_btn

    @property
    def ready_value_label(self) -> QLabel:
        return self._ready_value_label

    @property
    def disk_value_label(self) -> QLabel:
        return self._disk_value_label

    def category_button(self, category: AssetCategory) -> QPushButton:
        return self._category_buttons[category]

    def set_category(self, category: AssetCategory) -> None:
        self._select_category(category)

    def _make_category_handler(self, category: AssetCategory) -> Callable[[bool], None]:
        def _handle(_checked: bool = False) -> None:
            self._select_category(category)

        return _handle

    def _select_category(self, category: AssetCategory) -> None:
        btn = self._category_buttons[category]
        btn.blockSignals(True)
        btn.setChecked(True)
        btn.blockSignals(False)
        changed = self._active_category != category
        self._active_category = category
        if changed:
            self.category_changed.emit(category)

    def _on_bundle_clicked(self) -> None:
        if self._bundle_running:
            self.cancel_bundle_requested.emit()
        else:
            self.install_essential_bundle_requested.emit()

    def update_summary(self, summary: HubSummary) -> None:
        """Refresh category counts, ready counter, disk usage, and bundle CTA state."""
        for cat_key, base_label in self._category_labels.items():
            count = summary.category_counts.get(cat_key, 0)
            btn = self._category_buttons[cat_key]
            btn.setText(f"{base_label} ({count})")

        self._ready_value_label.setText(f"{summary.ready_count} / {summary.total_count} 已就绪")
        all_ready = summary.total_count > 0 and summary.ready_count == summary.total_count
        self._ready_value_label.setProperty("allReady", all_ready)
        repolish_widget(self._ready_value_label)

        self._disk_value_label.setText(format_bytes(summary.disk_usage_bytes))
        self._disk_hint_label.setText(
            f"模型 {format_bytes(summary.models_bytes)} · 工具 {format_bytes(summary.bin_bytes)}"
        )
        self._disk_value_label.setToolTip(
            f"模型目录：{format_bytes(summary.models_bytes)}\n"
            f"工具目录 (bin/)：{format_bytes(summary.bin_bytes)}\n"
            f"隔离环境 (envs/)：{format_bytes(summary.envs_bytes)}"
        )

        self._bundle_running = summary.bundle_running
        self._bundle_btn.setProperty("running", summary.bundle_running)
        missing_n = len(summary.missing_essential_ids)

        if summary.bundle_running:
            self._bundle_btn.setEnabled(True)
            self._bundle_btn.setText("取消必备套件安装")
            self._bundle_btn.setAccessibleName("取消字幕工坊必备套件安装")
            self._bundle_btn.setToolTip("停止当前及后续排队中的必备组件下载（已下断点保留）")
        elif missing_n == 0:
            self._bundle_btn.setEnabled(False)
            self._bundle_btn.setText("字幕工坊必备套件已就绪")
            self._bundle_btn.setAccessibleName("字幕工坊必备套件已全部就绪")
            self._bundle_btn.setToolTip("FFmpeg、mpv、Silero VAD、SenseVoice 与隔离环境均已安装")
        elif summary.privacy_lock:
            self._bundle_btn.setEnabled(False)
            self._bundle_btn.setText("一键安装字幕工坊必备套件")
            self._bundle_btn.setAccessibleName("一键安装字幕工坊必备套件（纯离线锁已阻断）")
            self._bundle_btn.setToolTip("纯离线隐私锁已开启，已阻断外部模型与工具下载")
        else:
            self._bundle_btn.setEnabled(True)
            self._bundle_btn.setText("一键安装字幕工坊必备套件")
            self._bundle_btn.setAccessibleName(f"一键安装字幕工坊必备套件（缺少 {missing_n} 项）")
            missing_list = ", ".join(summary.missing_essential_ids)
            self._bundle_btn.setToolTip(f"按序安装缺失的 {missing_n} 项必备组件：{missing_list}")

        repolish_widget(self._bundle_btn)

    def _apply_theme_qss(self) -> None:
        self.setStyleSheet(_compile_left_sidebar_qss(self._theme))

    def _on_theme_changed(self, _resolved: str) -> None:
        self._apply_theme_qss()


__all__ = ["ModelHubLeftSidebar"]
