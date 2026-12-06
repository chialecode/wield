"""Left sidebar for Wield's Model & Component Download Center (`model_hub`).

Provides:
- Borderless flat category navigation rows with soft neutral tonal pills (including
  `Hugging Face 搜索` for on-demand online model discovery)
- Clean flat readiness & disk usage summary block
- One calm primary CTA button: `一键安装字幕工坊必备套件`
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

from wield.tools.model_hub.controller import (
    CATEGORY_ENTRIES,
    AssetCategory,
    HubSummary,
    format_bytes,
)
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


def _danger_text(theme: WieldTheme) -> str:
    raw: object = getattr(theme.tokens, "status_err_muted", None)
    if isinstance(raw, str) and raw:
        return raw
    return theme.tokens.status_err


def _danger_hover_bg(theme: WieldTheme) -> str:
    raw: object = getattr(theme.tokens, "status_err_hover_bg", None)
    if isinstance(raw, str) and raw:
        return raw
    return _alpha_tint(theme.tokens.status_err, 0.12 if theme.is_dark else 0.10)


def _compile_left_sidebar_qss(theme: WieldTheme) -> str:
    t = theme.tokens
    hover_bg = _surface_hover(theme)
    selected_bg = _surface_selected(theme)
    danger_fg = _danger_text(theme)
    danger_bg = _danger_hover_bg(theme)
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
QPushButton#ModelHubBundleBtn {{
    background-color: {t.accent_primary};
    color: {t.accent_text};
    border: none;
    border-radius: 8px;
    padding: 8px 12px;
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
    border: none;
}}
QPushButton#ModelHubBundleBtn[running="true"] {{
    background-color: {t.surface_subtle};
    color: {t.text_primary};
    border: none;
}}
QPushButton#ModelHubBundleBtn[running="true"]:hover {{
    background-color: {danger_bg};
    color: {danger_fg};
}}
QPushButton#ModelHubBundleBtn:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
"""


class ModelHubLeftSidebar(QWidget):
    """Borderless category navigation, flat summary block, and calm essential bundle CTA."""

    category_changed = Signal(str)
    install_essential_bundle_requested = Signal()
    cancel_bundle_requested = Signal()
    refresh_requested = Signal()

    def __init__(self, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self._active_category: AssetCategory = "all"
        self._bundle_running = False
        self._category_order: list[AssetCategory] = []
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
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(10, 6, 10, 14)
        body_layout.setSpacing(12)

        # Borderless category list
        self._cat_group = QButtonGroup(self)
        self._cat_group.setExclusive(True)

        cat_container = QVBoxLayout()
        cat_container.setContentsMargins(0, 0, 0, 0)
        cat_container.setSpacing(3)

        for cat_key, label in CATEGORY_ENTRIES:
            if cat_key == "hf_search":
                cat_container.addSpacing(4)
                hf_divider = QFrame(body)
                hf_divider.setObjectName("ModelHubSectionDivider")
                cat_container.addWidget(hf_divider)
                cat_container.addSpacing(4)
                online_group = QLabel("在线模型库", body)
                online_group.setObjectName("ModelHubGroupLabel")
                cat_container.addWidget(online_group)

            btn = QPushButton(label, body)
            btn.setObjectName("ModelHubCategoryBtn")
            btn.setCheckable(True)
            btn.setMinimumSize(32, 36)
            btn.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            if cat_key == "hf_search":
                btn.setAccessibleName("Hugging Face 在线模型搜索")
                btn.setToolTip("搜索 Hugging Face 兼容 sherpa-onnx 的离线语音模型并按需下载")
                btn.setIconSize(QSize(15, 15))
            else:
                btn.setAccessibleName(f"筛选分类：{label}")
                btn.setToolTip(f"仅显示「{label}」")
            btn.clicked.connect(self._make_category_handler(cat_key))
            btn.installEventFilter(self)
            self._cat_group.addButton(btn)
            self._category_buttons[cat_key] = btn
            self._category_labels[cat_key] = label
            self._category_order.append(cat_key)
            cat_container.addWidget(btn)

        self._category_buttons["all"].setChecked(True)
        body_layout.addLayout(cat_container)

        divider_top = QFrame(body)
        divider_top.setObjectName("ModelHubSectionDivider")
        body_layout.addWidget(divider_top)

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

        divider_bottom = QFrame(body)
        divider_bottom.setObjectName("ModelHubSectionDivider")
        body_layout.addWidget(divider_bottom)

        # Single calm primary CTA (flat layout, no redundant outer box)
        cta_block = QWidget(body)
        cta_layout = QVBoxLayout(cta_block)
        cta_layout.setContentsMargins(4, 2, 4, 2)
        cta_layout.setSpacing(8)

        self._bundle_desc_label = QLabel(
            "按序安装 FFmpeg、mpv、Silero VAD、SenseVoice 与隔离 ASR 环境。",
            cta_block,
        )
        self._bundle_desc_label.setObjectName("ModelHubStatHint")
        self._bundle_desc_label.setWordWrap(True)
        cta_layout.addWidget(self._bundle_desc_label)

        self._bundle_btn = QPushButton("一键安装字幕工坊必备套件", cta_block)
        self._bundle_btn.setObjectName("ModelHubBundleBtn")
        self._bundle_btn.setProperty("running", False)
        self._bundle_btn.setMinimumSize(32, 36)
        self._bundle_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._bundle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._bundle_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._bundle_btn.setAccessibleName("一键安装字幕工坊必备套件")
        self._bundle_btn.setToolTip("按序下载并校验字幕工坊所需的 5 项必备组件")
        self._bundle_btn.clicked.connect(self._on_bundle_clicked)
        cta_layout.addWidget(self._bundle_btn)

        body_layout.addWidget(cta_block)
        body_layout.addStretch(1)

        scroll.setWidget(body)
        root.addWidget(scroll, 1)

        self._refresh_category_icons()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.KeyPress and isinstance(event, QKeyEvent) and isinstance(watched, QPushButton):
            key = event.key()
            if key in (Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End):
                idx = self._index_for_button(watched)
                if idx is not None:
                    if key == Qt.Key.Key_Up:
                        target_idx = (idx - 1) % len(self._category_order)
                    elif key == Qt.Key.Key_Down:
                        target_idx = (idx + 1) % len(self._category_order)
                    elif key == Qt.Key.Key_Home:
                        target_idx = 0
                    else:
                        target_idx = len(self._category_order) - 1
                    target_cat = self._category_order[target_idx]
                    self._category_buttons[target_cat].setFocus(Qt.FocusReason.ShortcutFocusReason)
                    self._select_category(target_cat)
                    return True
        return super().eventFilter(watched, event)

    def _index_for_button(self, button: QPushButton) -> int | None:
        for idx, cat_key in enumerate(self._category_order):
            if self._category_buttons[cat_key] is button:
                return idx
        return None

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
        self._refresh_category_icons()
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
            btn = self._category_buttons[cat_key]
            if cat_key == "hf_search":
                btn.setText(base_label)
            else:
                count = summary.category_counts.get(cat_key, 0)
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

    def _refresh_category_icons(self) -> None:
        hf_btn = self._category_buttons.get("hf_search")
        if hf_btn is not None:
            color = (
                self._theme.tokens.text_primary
                if self._active_category == "hf_search"
                else self._theme.tokens.text_secondary
            )
            hf_btn.setIcon(make_tinted_icon("search", color))

    def _apply_theme_qss(self) -> None:
        self.setStyleSheet(_compile_left_sidebar_qss(self._theme))
        self._refresh_category_icons()

    def _on_theme_changed(self, _resolved: str) -> None:
        self._apply_theme_qss()


__all__ = ["ModelHubLeftSidebar"]
