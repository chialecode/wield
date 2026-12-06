"""Right sidebar Inspector & Storage Root card for Model & Component Download Center (`model_hub`).

Provides:
- Selected asset Inspector: description, official download URL (read-only selectable),
  SHA-256 checksum, resolved local path, editable custom download URL override
  (`WieldConfig.custom_download_urls[asset_id]`, blank = official source per DEC-019) + save/reset
- Storage root card: displays `<WIELD_MODELS_DIR>` (`paths.models`) with
  "更改模型存储目录（支持非系统盘）..." picker saving to `WieldConfig.models_dir`
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from wield.tools.model_hub.controller import AssetItemState, license_pill_text, status_pill_text
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.tokens import MONO_FONT_FAMILY
from wield.ui_kit.widgets import WieldCard, WieldPaneHeader, repolish_widget


def _compile_right_sidebar_qss(theme: WieldTheme) -> str:
    t = theme.tokens
    return f"""
QScrollArea#ModelHubRightScroll {{
    background: transparent;
    border: none;
}}
QWidget#ModelHubRightScrollBody {{
    background: transparent;
}}
QLabel#ModelHubInspectorTitle {{
    font-size: 14px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#ModelHubFieldLabel {{
    font-size: 11px;
    font-weight: 600;
    color: {t.text_muted};
    background: transparent;
}}
QLineEdit#ModelHubReadOnlyInput {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 11px;
    color: {t.text_secondary};
    background-color: {t.surface_subtle};
    border: 1px solid {t.border_hairline};
    border-radius: 6px;
    padding: 5px 8px;
}}
QLineEdit#ModelHubEditableInput {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 12px;
    color: {t.text_primary};
    background-color: {t.surface_canvas};
    border: 1px solid {t.border_strong};
    border-radius: 6px;
    padding: 5px 8px;
}}
QLineEdit#ModelHubEditableInput:focus {{
    border: 2px solid {t.accent_primary};
}}
QLabel#ModelHubFeedback {{
    font-size: 11px;
    color: {t.text_secondary};
    background: transparent;
}}
QLabel#ModelHubFeedback[tone="ok"] {{
    color: {t.status_ok};
}}
QLabel#ModelHubFeedback[tone="err"] {{
    color: {t.status_err};
}}
QFrame#ModelHubInspectorDivider {{
    background-color: {t.border_hairline};
    min-height: 1px;
    max-height: 1px;
}}
QPushButton#ModelHubInspectorPrimary {{
    background-color: {t.accent_primary};
    color: {t.accent_text};
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 5px 10px;
    font-size: 12px;
    font-weight: 600;
}}
QPushButton#ModelHubInspectorPrimary:hover {{
    background-color: {t.accent_hover};
}}
QPushButton#ModelHubInspectorPrimary:pressed {{
    background-color: {t.accent_pressed};
}}
QPushButton#ModelHubInspectorSubtle {{
    background-color: {t.surface_subtle};
    color: {t.text_primary};
    border: 1px solid {t.border_hairline};
    border-radius: 6px;
    padding: 5px 10px;
    font-size: 12px;
}}
QPushButton#ModelHubInspectorSubtle:hover {{
    border: 1px solid {t.border_strong};
}}
QPushButton#ModelHubInspectorSubtle:disabled {{
    color: {t.text_muted};
}}
QPushButton#ModelHubInspectorPrimary:focus,
QPushButton#ModelHubInspectorSubtle:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
"""


def _make_readonly_field(accessible_name: str, parent: QWidget) -> QLineEdit:
    field = QLineEdit(parent)
    field.setObjectName("ModelHubReadOnlyInput")
    field.setReadOnly(True)
    field.setMinimumSize(0, 30)
    field.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    field.setAccessibleName(accessible_name)
    return field


def _make_btn(
    label: str,
    *,
    object_name: str,
    accessible_name: str,
    tooltip: str,
    parent: QWidget,
) -> QPushButton:
    btn = QPushButton(label, parent)
    btn.setObjectName(object_name)
    btn.setMinimumSize(32, 32)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
    btn.setAccessibleName(accessible_name)
    btn.setAccessibleDescription(tooltip)
    btn.setToolTip(tooltip)
    return btn


class ModelHubRightSidebar(QWidget):
    """Asset detail inspector, custom URL override form, and `<WIELD_MODELS_DIR>` storage card."""

    custom_url_saved = Signal(str, str)
    custom_url_reset = Signal(str)
    clear_manual_tool_path_requested = Signal(str)
    change_models_dir_requested = Signal()
    reset_models_dir_requested = Signal()
    open_models_dir_requested = Signal()

    def __init__(self, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self._current_asset_id: str | None = None

        self.setObjectName("ModelHubRightSidebar")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self._build_ui()
        self._apply_theme_qss()
        self._theme.theme_changed.connect(self._on_theme_changed)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        header = WieldPaneHeader("资产检视器与存储", parent=self)
        root.addWidget(header)

        scroll = QScrollArea(self)
        scroll.setObjectName("ModelHubRightScroll")
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        body = QWidget(scroll)
        body.setObjectName("ModelHubRightScrollBody")
        body.setMinimumWidth(0)
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(10, 10, 10, 14)
        body_layout.setSpacing(12)

        # ---- Card 1: Selected Asset Inspector ----
        inspector = WieldCard(parent=body)
        inspector.setMinimumWidth(0)
        insp_layout = QVBoxLayout(inspector)
        insp_layout.setContentsMargins(12, 12, 12, 12)
        insp_layout.setSpacing(8)

        self._asset_title_label = QLabel("未选择资产", inspector)
        self._asset_title_label.setObjectName("ModelHubInspectorTitle")
        self._asset_title_label.setWordWrap(True)
        self._asset_title_label.setMinimumWidth(0)
        insp_layout.addWidget(self._asset_title_label)

        self._asset_id_label = QLabel("", inspector)
        self._asset_id_label.setObjectName("WieldMonoText")
        self._asset_id_label.setWordWrap(True)
        self._asset_id_label.setMinimumWidth(0)
        insp_layout.addWidget(self._asset_id_label)

        self._asset_desc_label = QLabel(
            "在中间列表点击任意资产卡片以查看官方下载源、SHA-256 校验和与自定义覆写。", inspector
        )
        self._asset_desc_label.setObjectName("WieldSecondaryText")
        self._asset_desc_label.setWordWrap(True)
        self._asset_desc_label.setMinimumWidth(0)
        insp_layout.addWidget(self._asset_desc_label)

        insp_layout.addWidget(self._field_label("官方下载源（只读可复制）", inspector))
        self._official_url_field = _make_readonly_field("官方下载源 URL", inspector)
        insp_layout.addWidget(self._official_url_field)

        insp_layout.addWidget(self._field_label("SHA-256 校验和", inspector))
        self._sha256_field = _make_readonly_field("SHA-256 校验和", inspector)
        insp_layout.addWidget(self._sha256_field)

        insp_layout.addWidget(self._field_label("解析本地路径", inspector))
        self._local_path_field = _make_readonly_field("资产本地路径", inspector)
        insp_layout.addWidget(self._local_path_field)

        self._clear_manual_btn = _make_btn(
            "清除手动本地路径",
            object_name="ModelHubInspectorSubtle",
            accessible_name="清除当前二进制工具的手动路径覆写",
            tooltip="移除手动指定的本机路径并恢复由 Wield 托管解析",
            parent=inspector,
        )
        self._clear_manual_btn.setVisible(False)
        self._clear_manual_btn.clicked.connect(self._on_clear_manual_clicked)
        insp_layout.addWidget(self._clear_manual_btn)

        divider = QFrame(inspector)
        divider.setObjectName("ModelHubInspectorDivider")
        insp_layout.addWidget(divider)

        insp_layout.addWidget(self._field_label("自定义下载 URL 覆写（留空直连官方源，DEC-019）", inspector))
        self._custom_url_input = QLineEdit(inspector)
        self._custom_url_input.setObjectName("ModelHubEditableInput")
        self._custom_url_input.setMinimumSize(0, 32)
        self._custom_url_input.setPlaceholderText("留空使用默认官方源（https://...）")
        self._custom_url_input.setAccessibleName("自定义下载 URL 覆写")
        insp_layout.addWidget(self._custom_url_input)

        self._url_feedback_label = QLabel("", inspector)
        self._url_feedback_label.setObjectName("ModelHubFeedback")
        self._url_feedback_label.setWordWrap(True)
        self._url_feedback_label.setVisible(False)
        insp_layout.addWidget(self._url_feedback_label)

        url_btn_row = QHBoxLayout()
        url_btn_row.setContentsMargins(0, 0, 0, 0)
        url_btn_row.setSpacing(8)

        self._save_url_btn = _make_btn(
            "保存覆写",
            object_name="ModelHubInspectorPrimary",
            accessible_name="保存自定义下载 URL 覆写",
            tooltip="将自定义下载 URL 保存到 config.toml（留空则恢复官方源）",
            parent=inspector,
        )
        self._save_url_btn.clicked.connect(self._on_save_url_clicked)
        url_btn_row.addWidget(self._save_url_btn)

        self._reset_url_btn = _make_btn(
            "恢复官方源",
            object_name="ModelHubInspectorSubtle",
            accessible_name="重置为默认官方源",
            tooltip="清空自定义下载 URL 并恢复直连官方源",
            parent=inspector,
        )
        self._reset_url_btn.clicked.connect(self._on_reset_url_clicked)
        url_btn_row.addWidget(self._reset_url_btn)
        url_btn_row.addStretch(1)
        insp_layout.addLayout(url_btn_row)

        body_layout.addWidget(inspector)

        # ---- Card 2: Storage Root (<WIELD_MODELS_DIR>) ----
        storage_card = WieldCard(parent=body)
        storage_card.setMinimumWidth(0)
        stor_layout = QVBoxLayout(storage_card)
        stor_layout.setContentsMargins(12, 12, 12, 12)
        stor_layout.setSpacing(8)

        stor_title = QLabel("模型存储目录 (<WIELD_MODELS_DIR>)", storage_card)
        stor_title.setObjectName("ModelHubInspectorTitle")
        stor_title.setWordWrap(True)
        stor_title.setMinimumWidth(0)
        stor_layout.addWidget(stor_title)

        self._models_dir_field = _make_readonly_field("当前模型存储目录", storage_card)
        stor_layout.addWidget(self._models_dir_field)

        stor_note = QLabel(
            "支持将模型权重存放至非系统盘目录；更改后自动持久化到 config.toml 并刷新就绪状态。",
            storage_card,
        )
        stor_note.setObjectName("WieldMutedText")
        stor_note.setWordWrap(True)
        stor_layout.addWidget(stor_note)

        self._change_models_dir_btn = _make_btn(
            "更改模型存储目录（支持非系统盘）...",
            object_name="ModelHubInspectorPrimary",
            accessible_name="更改模型存储目录",
            tooltip="选择新的本地或非系统盘目录保存全部 AI 模型权重",
            parent=storage_card,
        )
        self._change_models_dir_btn.clicked.connect(self.change_models_dir_requested.emit)
        stor_layout.addWidget(self._change_models_dir_btn)

        stor_sub_row = QHBoxLayout()
        stor_sub_row.setContentsMargins(0, 0, 0, 0)
        stor_sub_row.setSpacing(8)

        self._open_models_dir_btn = _make_btn(
            "打开目录",
            object_name="ModelHubInspectorSubtle",
            accessible_name="打开模型存储目录",
            tooltip="在系统文件管理器中打开当前模型目录",
            parent=storage_card,
        )
        self._open_models_dir_btn.clicked.connect(self.open_models_dir_requested.emit)
        stor_sub_row.addWidget(self._open_models_dir_btn)

        self._reset_models_dir_btn = _make_btn(
            "恢复默认目录",
            object_name="ModelHubInspectorSubtle",
            accessible_name="恢复通道默认模型目录",
            tooltip="清空自定义 models_dir 覆写并恢复当前通道默认目录",
            parent=storage_card,
        )
        self._reset_models_dir_btn.clicked.connect(self.reset_models_dir_requested.emit)
        stor_sub_row.addWidget(self._reset_models_dir_btn)
        stor_sub_row.addStretch(1)
        stor_layout.addLayout(stor_sub_row)

        body_layout.addWidget(storage_card)
        body_layout.addStretch(1)

        scroll.setWidget(body)
        root.addWidget(scroll, 1)

    @staticmethod
    def _field_label(text: str, parent: QWidget) -> QLabel:
        lbl = QLabel(text, parent)
        lbl.setObjectName("ModelHubFieldLabel")
        lbl.setWordWrap(True)
        return lbl

    @property
    def official_url_field(self) -> QLineEdit:
        return self._official_url_field

    @property
    def sha256_field(self) -> QLineEdit:
        return self._sha256_field

    @property
    def local_path_field(self) -> QLineEdit:
        return self._local_path_field

    @property
    def custom_url_input(self) -> QLineEdit:
        return self._custom_url_input

    @property
    def save_url_button(self) -> QPushButton:
        return self._save_url_btn

    @property
    def reset_url_button(self) -> QPushButton:
        return self._reset_url_btn

    @property
    def models_dir_field(self) -> QLineEdit:
        return self._models_dir_field

    @property
    def change_models_dir_button(self) -> QPushButton:
        return self._change_models_dir_btn

    @property
    def reset_models_dir_button(self) -> QPushButton:
        return self._reset_models_dir_btn

    @property
    def url_feedback_label(self) -> QLabel:
        return self._url_feedback_label

    def set_asset(self, state: AssetItemState | None) -> None:
        if state is None:
            self._current_asset_id = None
            self._asset_title_label.setText("未选择资产")
            self._asset_id_label.setText("")
            self._asset_desc_label.setText("请选择左侧或列表中的资产以查看详情。")
            self._official_url_field.setText("")
            self._sha256_field.setText("")
            self._local_path_field.setText("")
            self._custom_url_input.setText("")
            self._save_url_btn.setEnabled(False)
            self._reset_url_btn.setEnabled(False)
            self._clear_manual_btn.setVisible(False)
            return

        spec = state.spec
        switching_asset = self._current_asset_id != spec.asset_id
        self._current_asset_id = spec.asset_id

        self._asset_title_label.setText(spec.display_name)
        self._asset_id_label.setText(
            f"{spec.asset_id} · {status_pill_text(state.progress.status)} · {license_pill_text(spec)}"
        )
        self._asset_desc_label.setText(spec.description)

        self._official_url_field.setText(spec.official_url)
        self._official_url_field.setCursorPosition(0)
        self._sha256_field.setText(spec.sha256 or "（uv 隔离环境由官方 PyPI 包索引校验）")
        self._sha256_field.setCursorPosition(0)

        local_display = state.local_path
        if state.is_readonly:
            local_display = f"{local_display} [只读挂载]"
        elif state.is_manual_override:
            local_display = f"{local_display} [手动路径]"
        self._local_path_field.setText(local_display)
        self._local_path_field.setCursorPosition(0)

        self._clear_manual_btn.setVisible(state.is_manual_override)

        # Avoid clobbering unsaved user keystrokes on live progress ticks for the same asset.
        if switching_asset or not self._custom_url_input.hasFocus():
            self._custom_url_input.setText(state.custom_url)
        if switching_asset:
            self._url_feedback_label.setVisible(False)

        self._save_url_btn.setEnabled(True)
        self._reset_url_btn.setEnabled(bool(state.custom_url) or bool(self._custom_url_input.text().strip()))

    def set_models_dir(self, models_path: Path, *, has_custom_override: bool) -> None:
        self._models_dir_field.setText(str(models_path))
        self._models_dir_field.setCursorPosition(0)
        self._reset_models_dir_btn.setEnabled(has_custom_override)

    def show_url_feedback(self, message: str, *, error: bool = False) -> None:
        self._url_feedback_label.setText(message)
        self._url_feedback_label.setProperty("tone", "err" if error else "ok")
        self._url_feedback_label.setVisible(bool(message.strip()))
        repolish_widget(self._url_feedback_label)

    def _on_save_url_clicked(self) -> None:
        if self._current_asset_id is None:
            return
        self.custom_url_saved.emit(self._current_asset_id, self._custom_url_input.text().strip())

    def _on_reset_url_clicked(self) -> None:
        if self._current_asset_id is None:
            return
        self._custom_url_input.setText("")
        self.custom_url_reset.emit(self._current_asset_id)

    def _on_clear_manual_clicked(self) -> None:
        if self._current_asset_id is None:
            return
        self.clear_manual_tool_path_requested.emit(self._current_asset_id)

    def _apply_theme_qss(self) -> None:
        self.setStyleSheet(_compile_right_sidebar_qss(self._theme))

    def _on_theme_changed(self, _resolved: str) -> None:
        self._apply_theme_qss()


__all__ = ["ModelHubRightSidebar"]
