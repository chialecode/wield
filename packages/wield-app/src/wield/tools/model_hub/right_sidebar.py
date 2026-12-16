"""Right sidebar Inspector, Hugging Face File Tree Viewer & Storage Root panel for `model_hub`.

Clean flat layout separated by gentle whitespace & typography rather than nested bordered boxes:
- Mode 0 (`asset`): Selected managed/custom asset inspector with applicable apps (`适用应用`),
  Hugging Face repo slug, Official URL, Active Resolved URL (reflecting `HF_ENDPOINT` / override),
  per-file or single SHA-256 summary, Local Path, and editable custom download URL override (DEC-019)
- Mode 1 (`hf_search`): Selected Hugging Face search result inspector with author/license, detected
  `sherpa-onnx` engine compatibility, scrollable runtime file tree list (filename + size + LFS
  SHA-256 badge), total download size, live progress bar + cancel, and primary CTA `下载到模型目录`
- Shared Storage Root block at bottom: `<WIELD_MODELS_DIR>` selector supporting non-system drives
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from wield.media.asset_catalog import get_install_recipe
from wield.sdk.model_types import (
    AssetDownloadProgress,
    AssetInstallStatus,
    AssetKind,
    ExternalModelMount,
    GgufQuantVariant,
    HfRepoFileEntry,
)
from wield.tools.model_hub.controller import (
    LLM_READY_STATUS_HINT_ZH,
    AssetItemState,
    HfRepoInspectState,
    asset_capability_zh,
    asset_display_title,
    engine_display_name,
    format_bytes,
    format_count,
    format_scene_tags_zh,
    format_speed,
    format_used_by_apps_zh,
    is_companion_aligner_engine,
    license_pill_text,
    status_pill_text,
)
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.tokens import MONO_FONT_FAMILY
from wield.ui_kit.widgets import repolish_widget

InspectorMode = Literal["asset", "hf_search"]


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


def _compile_right_sidebar_qss(theme: WieldTheme) -> str:
    t = theme.tokens
    hover_bg = _surface_hover(theme)
    selected_bg = _surface_selected(theme)
    danger_fg = _danger_text(theme)
    danger_bg = _danger_hover_bg(theme)
    hc_border = f"1px solid {t.border_hairline}" if theme.high_contrast else "none"
    input_rest_border = f"1px solid {t.border_strong}" if theme.high_contrast else "1px solid transparent"

    return f"""
QWidget#ModelHubRightSidebar {{
    background: transparent;
}}
QScrollArea#ModelHubRightScroll {{
    background: transparent;
    border: none;
}}
QWidget#ModelHubRightScrollBody {{
    background: transparent;
}}
QLabel#ModelHubRightHeaderTitle {{
    font-size: 16px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#ModelHubInspectorTitle {{
    font-size: 14px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#ModelHubHfInspectorRepo {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 13px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#ModelHubSectionHeading {{
    font-size: 13px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#ModelHubFieldLabel {{
    font-size: 11px;
    font-weight: 500;
    color: {t.text_muted};
    background: transparent;
}}
QLabel#ModelHubHfEngineReadout {{
    font-size: 12px;
    font-weight: 600;
    color: {t.text_secondary};
    background: transparent;
}}
QLabel#ModelHubHfEngineReadout[tone="ok"] {{
    color: {t.status_ok};
}}
QLabel#ModelHubHfEngineReadout[tone="muted"] {{
    color: {t.text_muted};
}}
QLabel#ModelHubHfLicenseNotice {{
    font-size: 11px;
    font-weight: 600;
    color: {t.text_secondary};
    background: transparent;
}}
QLabel#ModelHubHfLicenseNotice[tone="ok"] {{
    color: {t.status_ok};
}}
QLabel#ModelHubHfLicenseNotice[tone="warn"] {{
    color: {t.status_warn};
}}
QComboBox#ModelHubQuantCombo {{
    background-color: {t.surface_subtle};
    color: {t.text_primary};
    border: {input_rest_border};
    border-radius: 8px;
    padding: 6px 10px;
    font-size: 12px;
    font-weight: 500;
}}
QComboBox#ModelHubQuantCombo:hover {{
    background-color: {hover_bg};
}}
QComboBox#ModelHubQuantCombo:focus {{
    border: 2px solid {t.accent_primary};
}}
QComboBox#ModelHubQuantCombo::drop-down {{
    border: none;
    width: 18px;
}}
QComboBox#ModelHubQuantCombo QAbstractItemView {{
    background-color: {t.surface_elevated};
    color: {t.text_primary};
    border: 1px solid {t.border_hairline};
    border-radius: 8px;
    selection-background-color: {selected_bg};
    selection-color: {t.text_primary};
}}
QFrame#ModelHubMountRow {{
    background-color: {t.surface_subtle};
    border: {hc_border};
    border-radius: 8px;
}}
QLabel#ModelHubMountTitle {{
    font-size: 12px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#ModelHubMountBadge {{
    font-size: 11px;
    font-weight: 500;
    color: {t.status_ok};
    background: transparent;
}}
QLabel#ModelHubMountPath {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 10px;
    color: {t.text_muted};
    background: transparent;
}}
QLineEdit#ModelHubReadOnlyInput {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 11px;
    color: {t.text_secondary};
    background-color: {t.surface_subtle};
    border: {hc_border};
    border-radius: 8px;
    padding: 6px 10px;
}}
QLineEdit#ModelHubEditableInput {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 12px;
    color: {t.text_primary};
    background-color: {t.surface_subtle};
    border: {input_rest_border};
    border-radius: 8px;
    padding: 6px 10px;
}}
QLineEdit#ModelHubEditableInput:hover {{
    background-color: {hover_bg};
}}
QLineEdit#ModelHubEditableInput:focus {{
    background-color: {t.surface_elevated};
    border: 2px solid {t.accent_primary};
    padding: 5px 9px;
}}
QListWidget#ModelHubHfFileList {{
    background-color: {t.surface_subtle};
    border: {hc_border};
    border-radius: 8px;
    padding: 4px;
    outline: none;
}}
QListWidget#ModelHubHfFileList::item {{
    background: transparent;
    border: none;
    border-radius: 6px;
    padding: 2px 4px;
}}
QListWidget#ModelHubHfFileList::item:hover {{
    background-color: {hover_bg};
}}
QLabel#ModelHubHfFileName {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 11px;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#ModelHubHfFileMeta {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 10px;
    color: {t.text_muted};
    background: transparent;
}}
QLabel#ModelHubHfShaBadge {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 10px;
    font-weight: 600;
    color: {t.status_ok};
    background: transparent;
}}
QProgressBar#ModelHubInspectorProgress {{
    background-color: {selected_bg};
    border: none;
    border-radius: 2px;
}}
QProgressBar#ModelHubInspectorProgress::chunk {{
    background-color: {t.accent_primary};
    border-radius: 2px;
}}
QProgressBar#ModelHubInspectorProgress[tone="warn"]::chunk {{
    background-color: {t.status_warn};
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
    color: {danger_fg};
}}
QLabel#ModelHubFeedback[tone="lock"] {{
    color: {t.status_offline_lock};
}}
QFrame#ModelHubInspectorDivider {{
    background-color: {t.border_hairline};
    min-height: 1px;
    max-height: 1px;
}}
QPushButton#ModelHubHfPrimaryBtn {{
    background-color: {t.accent_primary};
    color: {t.accent_text};
    border: none;
    border-radius: 8px;
    padding: 7px 14px;
    font-size: 12px;
    font-weight: 600;
}}
QPushButton#ModelHubHfPrimaryBtn:hover {{
    background-color: {t.accent_hover};
}}
QPushButton#ModelHubHfPrimaryBtn:pressed {{
    background-color: {t.accent_pressed};
}}
QPushButton#ModelHubHfPrimaryBtn:disabled {{
    background-color: {t.surface_subtle};
    color: {t.text_muted};
    border: none;
}}
QPushButton#ModelHubInspectorTonal {{
    background-color: {t.surface_subtle};
    color: {t.text_primary};
    border: {hc_border};
    border-radius: 8px;
    padding: 6px 12px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#ModelHubInspectorTonal:hover {{
    background-color: {selected_bg};
}}
QPushButton#ModelHubInspectorTonal:pressed {{
    background-color: {selected_bg};
}}
QPushButton#ModelHubInspectorTonal:disabled {{
    color: {t.text_muted};
}}
QPushButton#ModelHubInspectorGhost {{
    background: transparent;
    color: {t.text_secondary};
    border: none;
    border-radius: 8px;
    padding: 6px 10px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#ModelHubInspectorGhost:hover {{
    background-color: {hover_bg};
    color: {t.text_primary};
}}
QPushButton#ModelHubInspectorGhost:pressed {{
    background-color: {selected_bg};
}}
QPushButton#ModelHubInspectorGhost:disabled {{
    color: {t.text_muted};
    background: transparent;
}}
QPushButton#ModelHubInspectorDanger {{
    background: transparent;
    color: {t.text_secondary};
    border: none;
    border-radius: 8px;
    padding: 6px 10px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#ModelHubInspectorDanger:hover {{
    background-color: {danger_bg};
    color: {danger_fg};
}}
QPushButton#ModelHubInspectorDanger:disabled {{
    color: {t.text_muted};
    background: transparent;
}}
QPushButton#ModelHubHfPrimaryBtn:focus,
QPushButton#ModelHubInspectorTonal:focus,
QPushButton#ModelHubInspectorGhost:focus,
QPushButton#ModelHubInspectorDanger:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
"""


def _make_readonly_field(accessible_name: str, parent: QWidget) -> QLineEdit:
    field = QLineEdit(parent)
    field.setObjectName("ModelHubReadOnlyInput")
    field.setReadOnly(True)
    field.setMinimumSize(0, 32)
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


class _HfFileRowWidget(QWidget):
    """Single compact row inside the HF runtime file tree inspector."""

    def __init__(self, entry: HfRepoFileEntry, *, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(3)

        name_lbl = QLabel(entry.path, self)
        name_lbl.setObjectName("ModelHubHfFileName")
        name_lbl.setWordWrap(True)
        name_lbl.setMinimumHeight(16)
        name_lbl.setToolTip(entry.path)
        layout.addWidget(name_lbl)

        meta_row = QHBoxLayout()
        meta_row.setContentsMargins(0, 0, 0, 0)
        meta_row.setSpacing(8)

        size_lbl = QLabel(format_bytes(entry.size_bytes) if entry.size_bytes > 0 else "大小待确定", self)
        size_lbl.setObjectName("ModelHubHfFileMeta")
        size_lbl.setMinimumHeight(15)
        meta_row.addWidget(size_lbl)

        meta_row.addStretch(1)

        if entry.sha256:
            sha_lbl = QLabel(f"LFS · SHA-256 {entry.sha256[:8]}…", self)
            sha_lbl.setObjectName("ModelHubHfShaBadge")
            sha_lbl.setMinimumHeight(15)
            sha_lbl.setToolTip(f"LFS SHA-256: {entry.sha256}")
            meta_row.addWidget(sha_lbl)
        elif entry.lfs:
            lfs_lbl = QLabel("LFS", self)
            lfs_lbl.setObjectName("ModelHubHfFileMeta")
            lfs_lbl.setMinimumHeight(15)
            meta_row.addWidget(lfs_lbl)
        else:
            git_lbl = QLabel("Git 文件", self)
            git_lbl.setObjectName("ModelHubHfFileMeta")
            git_lbl.setMinimumHeight(15)
            meta_row.addWidget(git_lbl)

        layout.addLayout(meta_row)


class _ReadonlyMountRowWidget(QFrame):
    """Compact row representing one read-only external GGUF directory mount."""

    remove_requested = Signal(str)

    def __init__(self, mount: ExternalModelMount, *, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._mount = mount
        self.setObjectName("ModelHubMountRow")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(4)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(6)

        title = QLabel(mount.label or mount.mount_id, self)
        title.setObjectName("ModelHubMountTitle")
        title.setWordWrap(True)
        title.setMinimumWidth(0)
        top_row.addWidget(title, 1)

        self._remove_btn = _make_btn(
            "移除挂载",
            object_name="ModelHubInspectorDanger",
            accessible_name=f"移除只读挂载 {mount.label or mount.mount_id}",
            tooltip="仅从 Wield 配置移除索引，绝不删除磁盘上的原始 GGUF 文件",
            parent=self,
        )
        self._remove_btn.clicked.connect(lambda _checked=False: self.remove_requested.emit(self._mount.mount_id))
        top_row.addWidget(self._remove_btn, 0)
        layout.addLayout(top_row)

        badge_text = f"只读外部目录 · 发现 {mount.discovered_count} 个 GGUF"
        if mount.total_size_bytes > 0:
            badge_text = f"{badge_text} · {format_bytes(mount.total_size_bytes)}"
        badge = QLabel(badge_text, self)
        badge.setObjectName("ModelHubMountBadge")
        badge.setWordWrap(True)
        layout.addWidget(badge)

        path_lbl = QLabel(mount.path, self)
        path_lbl.setObjectName("ModelHubMountPath")
        path_lbl.setWordWrap(True)
        path_lbl.setToolTip(mount.path)
        layout.addWidget(path_lbl)

    @property
    def remove_button(self) -> QPushButton:
        return self._remove_btn


class ModelHubRightSidebar(QWidget):
    """Flat asset detail inspector, HF file-tree & GGUF quant inspector, storage root & readonly mounts."""

    custom_url_saved = Signal(str, str)
    custom_url_reset = Signal(str)
    clear_manual_tool_path_requested = Signal(str)
    change_models_dir_requested = Signal()
    reset_models_dir_requested = Signal()
    open_models_dir_requested = Signal()

    add_readonly_mount_requested = Signal()
    remove_readonly_mount_requested = Signal(str)

    hf_download_requested = Signal(str)
    hf_cancel_requested = Signal(str)
    hf_quant_selected = Signal(str, str)

    def __init__(self, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self._inspector_mode: InspectorMode = "asset"
        self._current_asset_id: str | None = None
        self._current_hf_repo_id: str | None = None
        self._current_hf_state: HfRepoInspectState | None = None
        self._current_gguf_variants: tuple[GgufQuantVariant, ...] = ()
        self._selected_quant_label: str = ""
        self._last_hf_download_progress: AssetDownloadProgress | None = None
        self._last_hf_is_installed: bool = False
        self._last_hf_privacy_lock: bool = False
        self._mount_rows: dict[str, _ReadonlyMountRowWidget] = {}

        self.setObjectName("ModelHubRightSidebar")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self._build_ui()
        self._apply_theme_qss()
        self._theme.theme_changed.connect(self._on_theme_changed)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Clean borderless header
        header = QWidget(self)
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(16, 16, 16, 6)
        header_layout.setSpacing(6)

        self._header_title = QLabel("资产详情与存储", header)
        self._header_title.setObjectName("ModelHubRightHeaderTitle")
        header_layout.addWidget(self._header_title, 1)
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
        body_layout.setContentsMargins(16, 8, 16, 18)
        body_layout.setSpacing(14)

        # ---- Top Section: Stacked Managed Asset Inspector vs HF Repo Tree Inspector ----
        self._inspector_stack = QStackedWidget(body)
        self._inspector_stack.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._asset_inspector_page = self._build_asset_inspector_page(self._inspector_stack)
        self._hf_inspector_page = self._build_hf_inspector_page(self._inspector_stack)
        self._inspector_stack.addWidget(self._asset_inspector_page)
        self._inspector_stack.addWidget(self._hf_inspector_page)
        self._inspector_stack.setCurrentIndex(0)
        body_layout.addWidget(self._inspector_stack)

        # Single subtle hairline separator between inspector and storage block
        divider = QFrame(body)
        divider.setObjectName("ModelHubInspectorDivider")
        body_layout.addWidget(divider)

        # ---- Flat Section 2: Storage Root (<WIELD_MODELS_DIR>) ----
        stor_section = QVBoxLayout()
        stor_section.setContentsMargins(0, 0, 0, 0)
        stor_section.setSpacing(8)

        stor_title = QLabel("模型存储目录（非系统盘）", body)
        stor_title.setObjectName("ModelHubSectionHeading")
        stor_title.setWordWrap(True)
        stor_title.setMinimumWidth(0)
        stor_section.addWidget(stor_title)

        self._models_dir_field = _make_readonly_field("当前模型存储目录", body)
        stor_section.addWidget(self._models_dir_field)

        stor_note = QLabel(
            "支持将模型权重存放至非系统盘目录；更改后自动写入 config.toml 并刷新就绪状态。",
            body,
        )
        stor_note.setObjectName("WieldMutedText")
        stor_note.setWordWrap(True)
        stor_section.addWidget(stor_note)

        self._change_models_dir_btn = _make_btn(
            "更改模型存储目录...",
            object_name="ModelHubInspectorTonal",
            accessible_name="更改模型存储目录",
            tooltip="选择新的本地或非系统盘目录保存全部 AI 模型权重",
            parent=body,
        )
        self._change_models_dir_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._change_models_dir_btn.clicked.connect(self.change_models_dir_requested.emit)
        stor_section.addWidget(self._change_models_dir_btn)

        stor_sub_row = QHBoxLayout()
        stor_sub_row.setContentsMargins(0, 0, 0, 0)
        stor_sub_row.setSpacing(6)

        self._open_models_dir_btn = _make_btn(
            "打开目录",
            object_name="ModelHubInspectorGhost",
            accessible_name="打开模型存储目录",
            tooltip="在系统文件管理器中打开当前模型目录",
            parent=body,
        )
        self._open_models_dir_btn.clicked.connect(self.open_models_dir_requested.emit)
        stor_sub_row.addWidget(self._open_models_dir_btn)

        self._reset_models_dir_btn = _make_btn(
            "恢复默认目录",
            object_name="ModelHubInspectorGhost",
            accessible_name="恢复通道默认模型目录",
            tooltip="清空自定义 models_dir 覆写并恢复当前通道默认目录",
            parent=body,
        )
        self._reset_models_dir_btn.clicked.connect(self.reset_models_dir_requested.emit)
        stor_sub_row.addWidget(self._reset_models_dir_btn)
        stor_sub_row.addStretch(1)
        stor_section.addLayout(stor_sub_row)

        body_layout.addLayout(stor_section)

        # ---- Flat Section 3: Read-Only External Local Model Mounts (DEC-011 / DEC-028) ----
        mount_divider = QFrame(body)
        mount_divider.setObjectName("ModelHubInspectorDivider")
        body_layout.addWidget(mount_divider)

        mount_section = QVBoxLayout()
        mount_section.setContentsMargins(0, 0, 0, 0)
        mount_section.setSpacing(8)

        mount_title = QLabel("只读挂载本地模型目录", body)
        mount_title.setObjectName("ModelHubSectionHeading")
        mount_title.setWordWrap(True)
        mount_title.setMinimumWidth(0)
        mount_section.addWidget(mount_title)

        mount_note = QLabel(
            "零拷贝扫描 Ollama / LM Studio / 自定义目录中的 .gguf 权重（只读外部目录）；"
            "移除挂载仅删除索引，绝不触碰磁盘原文件。",
            body,
        )
        mount_note.setObjectName("WieldMutedText")
        mount_note.setWordWrap(True)
        mount_section.addWidget(mount_note)

        self._add_mount_btn = _make_btn(
            "挂载本地 GGUF 目录...",
            object_name="ModelHubInspectorTonal",
            accessible_name="只读挂载本地 GGUF 模型目录",
            tooltip="选择本机已有 Ollama / LM Studio / GGUF 目录进行只读扫描挂载（绝不修改或删除原文件）",
            parent=body,
        )
        self._add_mount_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._add_mount_btn.clicked.connect(self.add_readonly_mount_requested.emit)
        mount_section.addWidget(self._add_mount_btn)

        self._mount_feedback_label = QLabel("", body)
        self._mount_feedback_label.setObjectName("ModelHubFeedback")
        self._mount_feedback_label.setWordWrap(True)
        self._mount_feedback_label.setVisible(False)
        mount_section.addWidget(self._mount_feedback_label)

        self._mounts_empty_label = QLabel("尚未挂载外部本地模型目录。", body)
        self._mounts_empty_label.setObjectName("ModelHubFieldLabel")
        self._mounts_empty_label.setWordWrap(True)
        mount_section.addWidget(self._mounts_empty_label)

        self._mounts_list_layout = QVBoxLayout()
        self._mounts_list_layout.setContentsMargins(0, 0, 0, 0)
        self._mounts_list_layout.setSpacing(6)
        mount_section.addLayout(self._mounts_list_layout)

        body_layout.addLayout(mount_section)
        body_layout.addStretch(1)

        scroll.setWidget(body)
        root.addWidget(scroll, 1)

    def _build_asset_inspector_page(self, parent: QWidget) -> QWidget:
        page = QWidget(parent)
        insp_section = QVBoxLayout(page)
        insp_section.setContentsMargins(0, 0, 0, 0)
        insp_section.setSpacing(8)

        self._asset_title_label = QLabel("未选择资产", page)
        self._asset_title_label.setObjectName("ModelHubInspectorTitle")
        self._asset_title_label.setWordWrap(True)
        self._asset_title_label.setMinimumWidth(0)
        insp_section.addWidget(self._asset_title_label)

        self._asset_id_label = QLabel("", page)
        self._asset_id_label.setObjectName("WieldMonoText")
        self._asset_id_label.setWordWrap(True)
        self._asset_id_label.setMinimumWidth(0)
        insp_section.addWidget(self._asset_id_label)

        self._asset_desc_label = QLabel(
            "在中间列表点击任意资产卡片以查看官方下载源、SHA-256 校验和与自定义覆写。",
            page,
        )
        self._asset_desc_label.setObjectName("WieldSecondaryText")
        self._asset_desc_label.setWordWrap(True)
        self._asset_desc_label.setMinimumWidth(0)
        insp_section.addWidget(self._asset_desc_label)

        insp_section.addSpacing(2)

        self._used_by_apps_label = self._field_label("适用应用", page)
        self._used_by_apps_field = _make_readonly_field("适用应用模块", page)
        insp_section.addWidget(self._used_by_apps_label)
        insp_section.addWidget(self._used_by_apps_field)

        self._hf_repo_label = self._field_label("Hugging Face 仓库", page)
        self._hf_repo_field = _make_readonly_field("Hugging Face 仓库标识", page)
        self._hf_repo_label.setVisible(False)
        self._hf_repo_field.setVisible(False)
        insp_section.addWidget(self._hf_repo_label)
        insp_section.addWidget(self._hf_repo_field)

        insp_section.addWidget(self._field_label("官方下载源（只读可复制）", page))
        self._official_url_field = _make_readonly_field("官方下载源 URL", page)
        insp_section.addWidget(self._official_url_field)

        self._effective_url_label = self._field_label("当前生效地址（遵循 HF_ENDPOINT / 覆写）", page)
        self._effective_url_field = _make_readonly_field("当前生效下载源 URL", page)
        insp_section.addWidget(self._effective_url_label)
        insp_section.addWidget(self._effective_url_field)

        insp_section.addWidget(self._field_label("SHA-256 校验与文件摘要", page))
        self._sha256_field = _make_readonly_field("SHA-256 校验和", page)
        insp_section.addWidget(self._sha256_field)

        insp_section.addWidget(self._field_label("解析本地路径", page))
        self._local_path_field = _make_readonly_field("资产本地路径", page)
        insp_section.addWidget(self._local_path_field)

        self._clear_manual_btn = _make_btn(
            "清除手动本地路径",
            object_name="ModelHubInspectorGhost",
            accessible_name="清除当前二进制工具的手动路径覆写",
            tooltip="移除手动指定的本机路径并恢复由 Wield 托管解析",
            parent=page,
        )
        self._clear_manual_btn.setVisible(False)
        self._clear_manual_btn.clicked.connect(self._on_clear_manual_clicked)
        insp_section.addWidget(self._clear_manual_btn, 0, Qt.AlignmentFlag.AlignLeft)

        insp_section.addSpacing(4)
        insp_section.addWidget(self._field_label("自定义下载 URL 覆写（留空直连官方源，DEC-019）", page))
        self._custom_url_input = QLineEdit(page)
        self._custom_url_input.setObjectName("ModelHubEditableInput")
        self._custom_url_input.setMinimumSize(0, 34)
        self._custom_url_input.setPlaceholderText("留空使用默认官方源（https://...）")
        self._custom_url_input.setAccessibleName("自定义下载 URL 覆写")
        insp_section.addWidget(self._custom_url_input)

        self._url_feedback_label = QLabel("", page)
        self._url_feedback_label.setObjectName("ModelHubFeedback")
        self._url_feedback_label.setWordWrap(True)
        self._url_feedback_label.setVisible(False)
        insp_section.addWidget(self._url_feedback_label)

        url_btn_row = QHBoxLayout()
        url_btn_row.setContentsMargins(0, 2, 0, 0)
        url_btn_row.setSpacing(6)

        self._save_url_btn = _make_btn(
            "保存覆写",
            object_name="ModelHubInspectorTonal",
            accessible_name="保存自定义下载 URL 覆写",
            tooltip="将自定义下载 URL 保存到 config.toml（留空则恢复官方源）",
            parent=page,
        )
        self._save_url_btn.clicked.connect(self._on_save_url_clicked)
        url_btn_row.addWidget(self._save_url_btn)

        self._reset_url_btn = _make_btn(
            "恢复官方源",
            object_name="ModelHubInspectorGhost",
            accessible_name="重置为默认官方源",
            tooltip="清空自定义下载 URL 并恢复直连官方源",
            parent=page,
        )
        self._reset_url_btn.clicked.connect(self._on_reset_url_clicked)
        url_btn_row.addWidget(self._reset_url_btn)
        url_btn_row.addStretch(1)
        insp_section.addLayout(url_btn_row)

        return page

    def _build_hf_inspector_page(self, parent: QWidget) -> QWidget:
        page = QWidget(parent)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        self._hf_repo_title_label = QLabel("未选择 Hugging Face 模型", page)
        self._hf_repo_title_label.setObjectName("ModelHubHfInspectorRepo")
        self._hf_repo_title_label.setWordWrap(True)
        self._hf_repo_title_label.setMinimumWidth(0)
        layout.addWidget(self._hf_repo_title_label)

        self._hf_meta_label = QLabel(
            "在中间搜索结果中点击任意模型卡片，以查看运行时文件清单、总大小、许可与兼容引擎。",
            page,
        )
        self._hf_meta_label.setObjectName("WieldSecondaryText")
        self._hf_meta_label.setWordWrap(True)
        self._hf_meta_label.setMinimumWidth(0)
        layout.addWidget(self._hf_meta_label)

        self._hf_engine_label = QLabel("", page)
        self._hf_engine_label.setObjectName("ModelHubHfEngineReadout")
        self._hf_engine_label.setWordWrap(True)
        self._hf_engine_label.setVisible(False)
        layout.addWidget(self._hf_engine_label)

        # GGUF quantization variant picker & license notice (visible only for GGUF repos)
        self._hf_gguf_picker_box = QWidget(page)
        picker_layout = QVBoxLayout(self._hf_gguf_picker_box)
        picker_layout.setContentsMargins(0, 2, 0, 2)
        picker_layout.setSpacing(6)

        self._hf_license_notice_label = QLabel("", self._hf_gguf_picker_box)
        self._hf_license_notice_label.setObjectName("ModelHubHfLicenseNotice")
        self._hf_license_notice_label.setWordWrap(True)
        picker_layout.addWidget(self._hf_license_notice_label)

        picker_layout.addWidget(
            self._field_label("选择量化版本（优先推荐 Q4_K_M / Q5_K_M / Q8_0）", self._hf_gguf_picker_box)
        )

        self._hf_quant_combo = QComboBox(self._hf_gguf_picker_box)
        self._hf_quant_combo.setObjectName("ModelHubQuantCombo")
        self._hf_quant_combo.setMinimumSize(64, 34)
        self._hf_quant_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._hf_quant_combo.setMinimumContentsLength(6)
        self._hf_quant_combo.setAccessibleName("选择 GGUF 量化版本")
        self._hf_quant_combo.setToolTip("选择需要下载的 GGUF 量化版本（分片模型将自动成组下载与校验）")
        self._hf_quant_combo.currentIndexChanged.connect(self._on_hf_quant_combo_changed)
        picker_layout.addWidget(self._hf_quant_combo)

        self._hf_quant_detail_label = QLabel("", self._hf_gguf_picker_box)
        self._hf_quant_detail_label.setObjectName("ModelHubFieldLabel")
        self._hf_quant_detail_label.setWordWrap(True)
        picker_layout.addWidget(self._hf_quant_detail_label)

        self._hf_gguf_picker_box.setVisible(False)
        layout.addWidget(self._hf_gguf_picker_box)

        self._hf_size_label = QLabel("", page)
        self._hf_size_label.setObjectName("ModelHubFieldLabel")
        self._hf_size_label.setWordWrap(True)
        self._hf_size_label.setVisible(False)
        layout.addWidget(self._hf_size_label)

        self._hf_files_heading = self._field_label("运行时文件树（已自动过滤 FP32 与示例音频）", page)
        layout.addWidget(self._hf_files_heading)

        self._hf_file_list = QListWidget(page)
        self._hf_file_list.setObjectName("ModelHubHfFileList")
        self._hf_file_list.setFrameShape(QFrame.Shape.NoFrame)
        self._hf_file_list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self._hf_file_list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._hf_file_list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._hf_file_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._hf_file_list.setMinimumHeight(130)
        self._hf_file_list.setMaximumHeight(240)
        self._hf_file_list.setAccessibleName("Hugging Face 运行时文件清单")
        layout.addWidget(self._hf_file_list)

        # Live download progress inside inspector
        self._hf_progress_box = QWidget(page)
        prog_layout = QVBoxLayout(self._hf_progress_box)
        prog_layout.setContentsMargins(0, 2, 0, 2)
        prog_layout.setSpacing(4)

        self._hf_progress_bar = QProgressBar(self._hf_progress_box)
        self._hf_progress_bar.setObjectName("ModelHubInspectorProgress")
        self._hf_progress_bar.setFixedHeight(4)
        self._hf_progress_bar.setTextVisible(False)
        self._hf_progress_bar.setRange(0, 1000)
        self._hf_progress_bar.setAccessibleName("仓库文件下载进度")
        prog_layout.addWidget(self._hf_progress_bar)

        self._hf_progress_readout = QLabel("", self._hf_progress_box)
        self._hf_progress_readout.setObjectName("WieldMonoText")
        self._hf_progress_readout.setWordWrap(True)
        prog_layout.addWidget(self._hf_progress_readout)

        self._hf_progress_box.setVisible(False)
        layout.addWidget(self._hf_progress_box)

        self._hf_feedback_label = QLabel("", page)
        self._hf_feedback_label.setObjectName("ModelHubFeedback")
        self._hf_feedback_label.setWordWrap(True)
        self._hf_feedback_label.setVisible(False)
        layout.addWidget(self._hf_feedback_label)

        cta_row = QHBoxLayout()
        cta_row.setContentsMargins(0, 4, 0, 0)
        cta_row.setSpacing(6)

        self._hf_download_btn = _make_btn(
            "下载到模型目录",
            object_name="ModelHubHfPrimaryBtn",
            accessible_name="下载选中的 Hugging Face 模型到模型目录",
            tooltip="逐文件断点下载上方运行时文件，完成 LFS SHA-256 校验后自动注册到模型目录",
            parent=page,
        )
        self._hf_download_btn.setMinimumHeight(36)
        self._hf_download_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._hf_download_btn.setEnabled(False)
        self._hf_download_btn.clicked.connect(self._on_hf_download_clicked)
        cta_row.addWidget(self._hf_download_btn, 1)

        self._hf_cancel_btn = _make_btn(
            "取消",
            object_name="ModelHubInspectorDanger",
            accessible_name="取消当前 Hugging Face 模型下载",
            tooltip="中止下载并保留断点文件",
            parent=page,
        )
        self._hf_cancel_btn.setMinimumHeight(36)
        self._hf_cancel_btn.setVisible(False)
        self._hf_cancel_btn.clicked.connect(self._on_hf_cancel_clicked)
        cta_row.addWidget(self._hf_cancel_btn, 0)

        layout.addLayout(cta_row)
        return page

    @staticmethod
    def _field_label(text: str, parent: QWidget) -> QLabel:
        lbl = QLabel(text, parent)
        lbl.setObjectName("ModelHubFieldLabel")
        lbl.setWordWrap(True)
        return lbl

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def inspector_mode(self) -> InspectorMode:
        return self._inspector_mode

    @property
    def used_by_apps_field(self) -> QLineEdit:
        return self._used_by_apps_field

    @property
    def hf_repo_field(self) -> QLineEdit:
        return self._hf_repo_field

    @property
    def official_url_field(self) -> QLineEdit:
        return self._official_url_field

    @property
    def effective_url_field(self) -> QLineEdit:
        return self._effective_url_field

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

    @property
    def hf_repo_title_label(self) -> QLabel:
        return self._hf_repo_title_label

    @property
    def hf_engine_label(self) -> QLabel:
        return self._hf_engine_label

    @property
    def hf_size_label(self) -> QLabel:
        return self._hf_size_label

    @property
    def hf_file_list_widget(self) -> QListWidget:
        return self._hf_file_list

    @property
    def hf_download_button(self) -> QPushButton:
        return self._hf_download_btn

    @property
    def hf_cancel_button(self) -> QPushButton:
        return self._hf_cancel_btn

    @property
    def hf_progress_bar(self) -> QProgressBar:
        return self._hf_progress_bar

    @property
    def hf_quant_combo(self) -> QComboBox:
        return self._hf_quant_combo

    @property
    def hf_license_notice_label(self) -> QLabel:
        return self._hf_license_notice_label

    @property
    def hf_quant_detail_label(self) -> QLabel:
        return self._hf_quant_detail_label

    @property
    def selected_hf_quant_label(self) -> str:
        return self._selected_quant_label

    @property
    def add_readonly_mount_button(self) -> QPushButton:
        return self._add_mount_btn

    @property
    def mount_feedback_label(self) -> QLabel:
        return self._mount_feedback_label

    def readonly_mount_remove_button(self, mount_id: str) -> QPushButton | None:
        row = self._mount_rows.get(mount_id)
        return row.remove_button if row is not None else None

    # ------------------------------------------------------------------
    # Mode & State Binding
    # ------------------------------------------------------------------

    def set_inspector_mode(self, mode: InspectorMode) -> None:
        self._inspector_mode = mode
        is_hf = mode == "hf_search"
        self._inspector_stack.setCurrentIndex(1 if is_hf else 0)
        self._header_title.setText("仓库文件树与存储" if is_hf else "资产详情与存储")

    def set_asset(self, state: AssetItemState | None) -> None:
        if state is None:
            self._current_asset_id = None
            self._asset_title_label.setText("未选择资产")
            self._asset_id_label.setText("")
            self._asset_desc_label.setText("请选择左侧或列表中的资产以查看详情。")
            self._used_by_apps_field.setText("")
            self._used_by_apps_field.setToolTip("")
            self._hf_repo_label.setVisible(False)
            self._hf_repo_field.setVisible(False)
            self._hf_repo_field.setText("")
            self._official_url_field.setText("")
            self._effective_url_field.setText("")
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

        self._asset_title_label.setText(asset_display_title(spec))
        self._asset_id_label.setText(
            f"{spec.asset_id} · {status_pill_text(state.progress.status)} · {license_pill_text(spec)}"
        )
        desc_text = asset_capability_zh(spec, is_custom_hf=state.is_custom_hf)
        if spec.kind == AssetKind.LLM_MODEL and state.progress.status == AssetInstallStatus.INSTALLED:
            desc_text = f"{LLM_READY_STATUS_HINT_ZH}\n{desc_text}"
        self._asset_desc_label.setText(desc_text)

        apps_text = format_used_by_apps_zh(spec.used_by_apps) or "通用资产"
        self._used_by_apps_field.setText(apps_text)
        self._used_by_apps_field.setCursorPosition(0)
        tags_text = format_scene_tags_zh(spec.scene_tags)
        self._used_by_apps_field.setToolTip(
            f"适用应用：{apps_text}" + (f"\n场景标签：{tags_text}" if tags_text else "")
        )

        hf_repo = spec.hf_repo_id.strip()
        self._hf_repo_label.setVisible(bool(hf_repo))
        self._hf_repo_field.setVisible(bool(hf_repo))
        if hf_repo:
            self._hf_repo_field.setText(hf_repo)
            self._hf_repo_field.setCursorPosition(0)

        self._official_url_field.setText(spec.official_url)
        self._official_url_field.setCursorPosition(0)

        self._effective_url_field.setText(state.effective_url)
        self._effective_url_field.setCursorPosition(0)

        recipe = get_install_recipe(spec)
        if spec.sha256:
            self._sha256_field.setText(spec.sha256)
            self._sha256_field.setToolTip(f"SHA-256: {spec.sha256}")
        elif recipe.archive_format == "hf_repo" and recipe.hf_files:
            verified_n = sum(1 for entry in recipe.hf_files if entry.sha256)
            self._sha256_field.setText(f"多文件逐项校验（{len(recipe.hf_files)} 个文件 · {verified_n} 项 SHA-256）")
            lines = [
                f"{entry.rel_path} ({format_bytes(entry.size_bytes)})"
                + (f" — {entry.sha256[:12]}…" if entry.sha256 else "")
                for entry in recipe.hf_files
            ]
            self._sha256_field.setToolTip("\n".join(lines))
        elif hf_repo:
            self._sha256_field.setText("多文件 Hugging Face 仓库（下载时校验 LFS SHA-256）")
            self._sha256_field.setToolTip("下载阶段自动校验每个 LFS 文件的 64 位 SHA-256 摘要")
        elif recipe.archive_format == "component_env" and recipe.torch_backend:
            self._sha256_field.setText(f"（uv 隔离环境 · PyTorch CUDA 官方源 --torch-backend {recipe.torch_backend}）")
            self._sha256_field.setToolTip(
                "独立 Python 虚拟环境由 uv 从官方 PyTorch CUDA 与 PyPI 索引安装校验（零 qwen-asr / GPL）"
            )
        else:
            self._sha256_field.setText("（uv 隔离环境由官方 PyPI 包索引校验）")
            self._sha256_field.setToolTip("独立 Python 虚拟环境由 uv 从官方 PyPI 安装校验")
        self._sha256_field.setCursorPosition(0)

        local_display = state.local_path
        if state.is_readonly:
            local_display = f"{local_display} [只读挂载]"
        elif state.is_manual_override:
            local_display = f"{local_display} [手动路径]"
        self._local_path_field.setText(local_display)
        self._local_path_field.setCursorPosition(0)

        self._clear_manual_btn.setVisible(state.is_manual_override)

        if switching_asset or not self._custom_url_input.hasFocus():
            self._custom_url_input.setText(state.custom_url)
        if switching_asset:
            self._url_feedback_label.setVisible(False)

        self._save_url_btn.setEnabled(True)
        self._reset_url_btn.setEnabled(bool(state.custom_url) or bool(self._custom_url_input.text().strip()))

    def set_hf_inspect_state(
        self,
        state: HfRepoInspectState | None,
        *,
        download_progress: AssetDownloadProgress | None = None,
        is_installed: bool = False,
        privacy_lock: bool = False,
    ) -> None:
        self._current_hf_state = state
        self._last_hf_download_progress = download_progress
        self._last_hf_is_installed = is_installed
        self._last_hf_privacy_lock = privacy_lock

        if state is None or not state.repo_id:
            self._current_hf_repo_id = None
            self._current_gguf_variants = ()
            self._selected_quant_label = ""
            self._hf_repo_title_label.setText("未选择 Hugging Face 模型")
            self._hf_meta_label.setText(
                "在中间搜索结果中点击任意模型卡片，以查看运行时文件清单、量化版本、总大小与开源许可。"
            )
            self._hf_engine_label.setVisible(False)
            self._hf_gguf_picker_box.setVisible(False)
            self._hf_size_label.setVisible(False)
            self._hf_file_list.clear()
            self._hf_progress_box.setVisible(False)
            self._hf_feedback_label.setVisible(False)
            self._hf_download_btn.setEnabled(False)
            self._hf_download_btn.setText("下载到模型目录")
            self._hf_cancel_btn.setVisible(False)
            return

        repo_changed = self._current_hf_repo_id != state.repo_id
        self._current_hf_repo_id = state.repo_id
        self._hf_repo_title_label.setText(state.repo_id)

        summary = state.summary
        author = summary.author if summary is not None and summary.author else state.repo_id.partition("/")[0]
        lic = state.license_spdx or (summary.license_spdx if summary is not None else "") or "未标注许可"
        meta_parts = [f"作者 {author}", f"许可 {lic}"]
        if summary is not None and (summary.downloads > 0 or summary.likes > 0):
            meta_parts.append(f"下载 {format_count(summary.downloads)} · 点赞 {format_count(summary.likes)}")
        self._hf_meta_label.setText(" · ".join(meta_parts))

        is_gguf = bool(state.gguf_variants) or state.detected_engine == "gguf"
        if is_gguf:
            self._hf_engine_label.setText("● GGUF 大语言模型（下载至 models/llm/ · 可配合本机兼容服务使用）")
            self._hf_engine_label.setProperty("tone", "ok")
        elif state.detected_engine:
            eng_name = engine_display_name(state.detected_engine)
            if is_companion_aligner_engine(state.detected_engine):
                self._hf_engine_label.setText(f"● 兼容 · {eng_name}（配套对齐模型 · 自动协同 Qwen3-ASR-1.7B）")
            elif state.detected_engine.strip().lower() in {"qwen3_asr_torch", "whisper_torch"}:
                self._hf_engine_label.setText(f"● 兼容 · {eng_name}（下载后自动加入 ASR 模型 · 需隔离 CUDA 环境）")
            else:
                self._hf_engine_label.setText(f"● 兼容 · {eng_name}（下载后自动加入 ASR 模型）")
            self._hf_engine_label.setProperty("tone", "ok")
        else:
            self._hf_engine_label.setText("○ 未识别为已支持的离线引擎（将下载至 models/hf/）")
            self._hf_engine_label.setProperty("tone", "muted")
        self._hf_engine_label.setVisible(True)
        repolish_widget(self._hf_engine_label)

        self._current_gguf_variants = state.gguf_variants
        if state.gguf_variants and not state.loading:
            self._hf_files_heading.setText("当前量化版本 GGUF 文件清单（LFS SHA-256）")
            self._hf_gguf_picker_box.setVisible(True)
            if state.license_notice:
                self._hf_license_notice_label.setText(state.license_notice)
                self._hf_license_notice_label.setProperty("tone", "warn" if state.license_warning else "ok")
                self._hf_license_notice_label.setVisible(True)
                repolish_widget(self._hf_license_notice_label)
            else:
                self._hf_license_notice_label.setVisible(False)

            valid_quants = [v.quant_label for v in state.gguf_variants]
            if repo_changed or self._selected_quant_label not in valid_quants:
                self._selected_quant_label = (
                    state.selected_quant_label if state.selected_quant_label in valid_quants else valid_quants[0]
                )

            self._hf_quant_combo.blockSignals(True)
            self._hf_quant_combo.clear()
            for variant in state.gguf_variants:
                star = " ★推荐" if variant.recommended else ""
                shard_tag = f" · {variant.shard_count} 分片" if variant.is_split else ""
                size_tag = f" · {format_bytes(variant.total_size_bytes)}" if variant.total_size_bytes > 0 else ""
                self._hf_quant_combo.addItem(f"{variant.quant_label}{star}{shard_tag}{size_tag}", variant.quant_label)
            combo_idx = self._hf_quant_combo.findData(self._selected_quant_label)
            if combo_idx >= 0:
                self._hf_quant_combo.setCurrentIndex(combo_idx)
            self._hf_quant_combo.blockSignals(False)

            active_variant = next(
                (v for v in state.gguf_variants if v.quant_label == self._selected_quant_label),
                state.gguf_variants[0],
            )
            self._render_gguf_variant_files(active_variant)
        else:
            self._hf_gguf_picker_box.setVisible(False)
            self._selected_quant_label = ""
            self._hf_files_heading.setText("运行时文件树（已自动过滤 FP32 与示例音频）")
            self._hf_file_list.clear()
            if state.loading:
                self._hf_size_label.setText("正在读取仓库文件树与 LFS 大小...")
                self._hf_size_label.setVisible(True)
            elif state.files:
                sha_count = sum(1 for f in state.files if f.sha256)
                self._hf_size_label.setText(
                    f"共 {len(state.files)} 个运行时文件 · 总计 {format_bytes(state.total_size_bytes)}"
                    + (f" · {sha_count} 项 LFS SHA-256" if sha_count > 0 else "")
                )
                self._hf_size_label.setVisible(True)
                self._populate_hf_file_list(state.files)
            else:
                self._hf_size_label.setText("未检测到可下载的运行时文件")
                self._hf_size_label.setVisible(True)

        if state.blocked_by_privacy_lock or privacy_lock:
            self._hf_feedback_label.setText(state.error or "纯离线隐私锁已开启：已阻断外部查询与下载。")
            self._hf_feedback_label.setProperty("tone", "lock")
            self._hf_feedback_label.setVisible(True)
        elif state.error:
            self._hf_feedback_label.setText(state.error)
            self._hf_feedback_label.setProperty("tone", "err")
            self._hf_feedback_label.setVisible(True)
        else:
            self._hf_feedback_label.setVisible(False)
        repolish_widget(self._hf_feedback_label)

        has_downloadable = bool(state.gguf_variants) or bool(state.files)
        self.update_hf_download_progress(
            download_progress,
            is_installed=is_installed,
            privacy_lock=privacy_lock,
            loading_tree=state.loading,
            has_files=has_downloadable,
        )

    def _populate_hf_file_list(self, entries: Sequence[HfRepoFileEntry]) -> None:
        self._hf_file_list.clear()
        for entry in entries:
            item = QListWidgetItem(self._hf_file_list)
            row_widget = _HfFileRowWidget(entry, parent=self._hf_file_list)
            row_widget.ensurePolished()
            hint = row_widget.sizeHint()
            item.setSizeHint(QSize(0, max(48, hint.height() + 6)))
            self._hf_file_list.addItem(item)
            self._hf_file_list.setItemWidget(item, row_widget)

    def _render_gguf_variant_files(self, variant: GgufQuantVariant) -> None:
        detail_parts: list[str] = [f"{variant.shard_count} 个文件", format_bytes(variant.total_size_bytes)]
        if variant.estimated_vram_mib > 0:
            vram_gb = variant.estimated_vram_mib / 1024.0
            detail_parts.append(f"预计显存 ~{vram_gb:.1f} GB")
        if variant.notes:
            detail_parts.append(variant.notes)
        self._hf_quant_detail_label.setText(" · ".join(detail_parts))

        sha_count = sum(1 for f in variant.files if f.sha256)
        self._hf_size_label.setText(
            f"量化 {variant.quant_label} · {variant.shard_count} 个文件 · "
            f"总计 {format_bytes(variant.total_size_bytes)}"
            + (f" · {sha_count} 项 LFS SHA-256" if sha_count > 0 else "")
        )
        self._hf_size_label.setVisible(True)
        self._populate_hf_file_list(variant.files)

    def _on_hf_quant_combo_changed(self, index: int) -> None:
        if index < 0:
            return
        data = self._hf_quant_combo.itemData(index)
        if not isinstance(data, str) or not data:
            return
        self._selected_quant_label = data
        variant = next((v for v in self._current_gguf_variants if v.quant_label == data), None)
        if variant is not None:
            self._render_gguf_variant_files(variant)
            self.update_hf_download_progress(
                self._last_hf_download_progress,
                is_installed=self._last_hf_is_installed,
                privacy_lock=self._last_hf_privacy_lock,
                loading_tree=False,
                has_files=bool(variant.files),
            )
        if self._current_hf_repo_id:
            self.hf_quant_selected.emit(self._current_hf_repo_id, data)

    def update_hf_download_progress(
        self,
        progress: AssetDownloadProgress | None,
        *,
        is_installed: bool = False,
        privacy_lock: bool = False,
        loading_tree: bool = False,
        has_files: bool = True,
    ) -> None:
        status = progress.status if progress is not None else AssetInstallStatus.NOT_INSTALLED
        is_active = status in (AssetInstallStatus.DOWNLOADING, AssetInstallStatus.VERIFYING)
        has_partial = status == AssetInstallStatus.CANCELLED and progress is not None and progress.downloaded_bytes > 0

        self._hf_progress_box.setVisible(is_active or has_partial)
        if (is_active or has_partial) and progress is not None:
            total = progress.total_bytes
            downloaded = progress.downloaded_bytes
            if status == AssetInstallStatus.VERIFYING:
                self._hf_progress_bar.setRange(0, 0)
                self._hf_progress_bar.setProperty("tone", "warn")
                self._hf_progress_readout.setText(progress.message or "正在校验 LFS SHA-256...")
            elif status == AssetInstallStatus.DOWNLOADING:
                self._hf_progress_bar.setProperty("tone", "accent")
                if total > 0:
                    self._hf_progress_bar.setRange(0, 1000)
                    ratio = min(1.0, max(0.0, downloaded / float(total)))
                    self._hf_progress_bar.setValue(int(round(ratio * 1000)))
                    pct = int(round(ratio * 100))
                    dl_str = format_bytes(downloaded)
                    tot_str = format_bytes(total)
                    spd_str = format_speed(progress.speed_bps)
                    self._hf_progress_readout.setText(f"{dl_str} / {tot_str} ({pct}%) · {spd_str}")
                else:
                    self._hf_progress_bar.setRange(0, 0)
                    self._hf_progress_readout.setText(progress.message or "正在下载...")
            else:
                self._hf_progress_bar.setProperty("tone", "warn")
                if total > 0:
                    self._hf_progress_bar.setRange(0, 1000)
                    self._hf_progress_bar.setValue(int(round(min(1.0, downloaded / float(total)) * 1000)))
                self._hf_progress_readout.setText(f"已保留断点：{format_bytes(downloaded)}")
            repolish_widget(self._hf_progress_bar)

        if progress is not None and status == AssetInstallStatus.INSTALLED:
            self._hf_feedback_label.setText(progress.message or "已下载并完成 SHA-256 校验，已注册到模型列表。")
            self._hf_feedback_label.setProperty("tone", "ok")
            self._hf_feedback_label.setVisible(True)
            repolish_widget(self._hf_feedback_label)
        elif progress is not None and status in (AssetInstallStatus.ERROR, AssetInstallStatus.CORRUPTED):
            self._hf_feedback_label.setText(progress.message or "下载或校验失败，请重试。")
            self._hf_feedback_label.setProperty("tone", "err")
            self._hf_feedback_label.setVisible(True)
            repolish_widget(self._hf_feedback_label)

        quant_suffix = f"（{self._selected_quant_label}）" if self._selected_quant_label else ""
        if is_active:
            self._hf_download_btn.setText("正在下载..." if status == AssetInstallStatus.DOWNLOADING else "正在校验...")
            self._hf_download_btn.setEnabled(False)
        elif has_partial:
            self._hf_download_btn.setText(f"继续下载{quant_suffix}到模型目录")
            self._hf_download_btn.setEnabled(not privacy_lock and not loading_tree and has_files)
        elif is_installed or status == AssetInstallStatus.INSTALLED:
            self._hf_download_btn.setText(f"重新下载{quant_suffix}到模型目录")
            self._hf_download_btn.setEnabled(not privacy_lock and not loading_tree and has_files)
        else:
            self._hf_download_btn.setText(f"下载{quant_suffix}到模型目录")
            self._hf_download_btn.setEnabled(
                self._current_hf_repo_id is not None and not privacy_lock and not loading_tree and has_files
            )

        self._hf_cancel_btn.setVisible(is_active)
        self._hf_cancel_btn.setEnabled(status == AssetInstallStatus.DOWNLOADING)

    def set_readonly_mounts(self, mounts: Sequence[ExternalModelMount]) -> None:
        """Render the read-only external GGUF directory mount entries cleanly."""
        for row in self._mount_rows.values():
            self._mounts_list_layout.removeWidget(row)
            row.hide()
            row.setParent(None)
            row.deleteLater()
        self._mount_rows.clear()

        self._mounts_empty_label.setVisible(len(mounts) == 0)
        for mount in mounts:
            row = _ReadonlyMountRowWidget(mount, parent=self)
            row.remove_requested.connect(self.remove_readonly_mount_requested.emit)
            self._mount_rows[mount.mount_id] = row
            self._mounts_list_layout.addWidget(row)

    def show_mount_feedback(self, message: str, *, error: bool = False) -> None:
        self._mount_feedback_label.setText(message)
        self._mount_feedback_label.setProperty("tone", "err" if error else "ok")
        self._mount_feedback_label.setVisible(bool(message.strip()))
        repolish_widget(self._mount_feedback_label)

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

    def _on_hf_download_clicked(self) -> None:
        if self._current_hf_repo_id:
            self.hf_download_requested.emit(self._current_hf_repo_id)

    def _on_hf_cancel_clicked(self) -> None:
        if self._current_hf_repo_id:
            self.hf_cancel_requested.emit(self._current_hf_repo_id)

    def _apply_theme_qss(self) -> None:
        self.setStyleSheet(_compile_right_sidebar_qss(self._theme))

    def _on_theme_changed(self, _resolved: str) -> None:
        self._apply_theme_qss()


__all__ = ["InspectorMode", "ModelHubRightSidebar"]
