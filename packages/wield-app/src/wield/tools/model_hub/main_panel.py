"""Main scrollable Fluent card panel for Wield's Model & Component Download Center (`model_hub`).

Renders:
- Prominent teal Offline Privacy Lock banner (icon + text + accessible name, never color-only)
- Clean scrollable list of Fluent `AssetCardWidget` cards for every `ManagedAssetSpec`
- Live monotonic progress bar, downloaded/total MB, and MB/s speed readout
- Context-aware action buttons (`下载` / `继续下载` / `取消` / `设为默认` / `指定本地路径...` / `打开目录` / `删除`)
"""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from wield.sdk.model_types import AssetInstallStatus, AssetKind
from wield.tools.model_hub.controller import (
    PRIVACY_LOCK_BANNER_TEXT,
    AssetItemState,
    format_bytes,
    format_speed,
    license_pill_text,
    status_pill_text,
    status_semantic_tone,
)
from wield.ui_kit.icons import make_tinted_icon
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.tokens import MONO_FONT_FAMILY
from wield.ui_kit.widgets import repolish_widget


def _compile_main_panel_qss(theme: WieldTheme) -> str:
    t = theme.tokens
    return f"""
QScrollArea#ModelHubMainScroll {{
    background: transparent;
    border: none;
}}
QWidget#ModelHubMainScrollBody {{
    background: transparent;
}}
QFrame#ModelHubHeaderFrame {{
    background: transparent;
    border-bottom: 1px solid {t.border_hairline};
}}
QFrame#ModelHubPrivacyBanner {{
    background-color: {t.status_offline_lock_bg};
    border: 1px solid {t.status_offline_lock_border};
    border-radius: 8px;
}}
QLabel#ModelHubPrivacyBannerText {{
    font-size: 12px;
    font-weight: 600;
    color: {t.status_offline_lock};
    background: transparent;
}}
QFrame#ModelHubAssetCard {{
    background-color: {t.surface_elevated};
    border: 1px solid {t.border_hairline};
    border-radius: 10px;
}}
QFrame#ModelHubAssetCard:hover {{
    border: 1px solid {t.border_strong};
}}
QFrame#ModelHubAssetCard[selected="true"] {{
    border: 1px solid {t.accent_primary};
}}
QLabel#ModelHubCardTitle {{
    font-size: 14px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#ModelHubPill {{
    font-size: 11px;
    font-weight: 600;
    border-radius: 4px;
    padding: 2px 7px;
    border: 1px solid {t.border_hairline};
    background-color: {t.surface_subtle};
    color: {t.text_secondary};
}}
QLabel#ModelHubPill[tone="accent"] {{
    background-color: {t.accent_subtle};
    border: 1px solid {t.accent_primary};
    color: {t.accent_primary};
}}
QLabel#ModelHubPill[tone="ok"] {{
    background-color: {t.surface_subtle};
    border: 1px solid {t.status_ok};
    color: {t.status_ok};
}}
QLabel#ModelHubPill[tone="warn"] {{
    background-color: {t.surface_subtle};
    border: 1px solid {t.status_warn};
    color: {t.status_warn};
}}
QLabel#ModelHubPill[tone="err"] {{
    background-color: {t.surface_subtle};
    border: 1px solid {t.status_err};
    color: {t.status_err};
}}
QLabel#ModelHubPill[tone="muted"] {{
    background-color: {t.surface_subtle};
    border: 1px solid {t.border_hairline};
    color: {t.text_secondary};
}}
QLabel#ModelHubMetaPill {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 11px;
    color: {t.text_secondary};
    background-color: {t.surface_subtle};
    border: 1px solid {t.border_hairline};
    border-radius: 4px;
    padding: 2px 6px;
}}
QLabel#ModelHubCardMessage {{
    font-size: 12px;
    color: {t.text_secondary};
    background: transparent;
}}
QLabel#ModelHubCardMessage[tone="err"] {{
    color: {t.status_err};
    font-weight: 500;
}}
QLabel#ModelHubCardMessage[tone="warn"] {{
    color: {t.status_warn};
}}
QProgressBar#ModelHubProgressBar {{
    background-color: {t.surface_subtle};
    border: 1px solid {t.border_hairline};
    border-radius: 3px;
}}
QProgressBar#ModelHubProgressBar::chunk {{
    background-color: {t.accent_primary};
    border-radius: 2px;
}}
QProgressBar#ModelHubProgressBar[tone="warn"]::chunk {{
    background-color: {t.status_warn};
}}
QPushButton#ModelHubActionPrimary {{
    background-color: {t.accent_primary};
    color: {t.accent_text};
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 4px 12px;
    font-size: 12px;
    font-weight: 600;
}}
QPushButton#ModelHubActionPrimary:hover {{
    background-color: {t.accent_hover};
}}
QPushButton#ModelHubActionPrimary:pressed {{
    background-color: {t.accent_pressed};
}}
QPushButton#ModelHubActionPrimary:disabled {{
    background-color: {t.surface_subtle};
    color: {t.text_muted};
    border: 1px solid {t.border_hairline};
}}
QPushButton#ModelHubActionSubtle {{
    background-color: {t.surface_subtle};
    color: {t.text_primary};
    border: 1px solid {t.border_hairline};
    border-radius: 6px;
    padding: 4px 10px;
    font-size: 12px;
}}
QPushButton#ModelHubActionSubtle:hover {{
    border: 1px solid {t.border_strong};
}}
QPushButton#ModelHubActionSubtle:disabled {{
    color: {t.text_muted};
}}
QPushButton#ModelHubActionDanger {{
    background-color: {t.surface_subtle};
    color: {t.status_err};
    border: 1px solid {t.border_hairline};
    border-radius: 6px;
    padding: 4px 10px;
    font-size: 12px;
}}
QPushButton#ModelHubActionDanger:hover {{
    border: 1px solid {t.status_err};
}}
QPushButton#ModelHubActionDanger:disabled {{
    color: {t.text_muted};
    border: 1px solid {t.border_hairline};
}}
QPushButton#ModelHubActionPrimary:focus,
QPushButton#ModelHubActionSubtle:focus,
QPushButton#ModelHubActionDanger:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
"""


def _make_action_button(
    text: str,
    *,
    object_name: str,
    accessible_name: str,
    tooltip: str,
    parent: QWidget,
) -> QPushButton:
    btn = QPushButton(text, parent)
    btn.setObjectName(object_name)
    btn.setMinimumSize(32, 32)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
    btn.setAccessibleName(accessible_name)
    btn.setAccessibleDescription(tooltip)
    btn.setToolTip(tooltip)
    return btn


class AssetCardWidget(QFrame):
    """Single Fluent card representing one `ManagedAssetSpec` with live transfer progress."""

    selected = Signal(str)
    download_requested = Signal(str)
    cancel_requested = Signal(str)
    set_default_requested = Signal(str)
    locate_local_requested = Signal(str)
    open_dir_requested = Signal(str)
    delete_requested = Signal(str)

    def __init__(self, state: AssetItemState, *, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._asset_id = state.spec.asset_id
        self._state = state
        self._is_selected = False

        self.setObjectName("ModelHubAssetCard")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setProperty("selected", False)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        self._build_ui()
        self.update_state(state)

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(7)

        # Row 1: Title + Recommended / Default badges + Status pill
        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(6)

        self._title_label = QLabel(self)
        self._title_label.setObjectName("ModelHubCardTitle")
        self._title_label.setWordWrap(True)
        self._title_label.setMinimumWidth(0)
        self._title_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        top_row.addWidget(self._title_label, 1)

        self._recommended_pill = QLabel("默认推荐", self)
        self._recommended_pill.setObjectName("ModelHubPill")
        self._recommended_pill.setProperty("tone", "accent")
        self._recommended_pill.setAccessibleName("默认推荐资产")
        top_row.addWidget(self._recommended_pill, 0, Qt.AlignmentFlag.AlignTop)

        self._default_pill = QLabel("当前默认", self)
        self._default_pill.setObjectName("ModelHubPill")
        self._default_pill.setProperty("tone", "ok")
        self._default_pill.setAccessibleName("当前默认 ASR 模型")
        top_row.addWidget(self._default_pill, 0, Qt.AlignmentFlag.AlignTop)

        self._status_pill = QLabel(self)
        self._status_pill.setObjectName("ModelHubPill")
        top_row.addWidget(self._status_pill, 0, Qt.AlignmentFlag.AlignTop)

        layout.addLayout(top_row)

        # Row 2: Metadata pills (engine/version, SPDX license, size, manual/readonly tags)
        meta_row = QHBoxLayout()
        meta_row.setContentsMargins(0, 0, 0, 0)
        meta_row.setSpacing(6)

        self._engine_pill = QLabel(self)
        self._engine_pill.setObjectName("ModelHubMetaPill")
        meta_row.addWidget(self._engine_pill)

        self._license_pill = QLabel(self)
        self._license_pill.setObjectName("ModelHubPill")
        meta_row.addWidget(self._license_pill)

        self._size_pill = QLabel(self)
        self._size_pill.setObjectName("ModelHubMetaPill")
        meta_row.addWidget(self._size_pill)

        self._source_pill = QLabel(self)
        self._source_pill.setObjectName("ModelHubPill")
        self._source_pill.setProperty("tone", "muted")
        self._source_pill.setVisible(False)
        meta_row.addWidget(self._source_pill)

        meta_row.addStretch(1)
        layout.addLayout(meta_row)

        # Row 3: Description & status/error detail
        self._desc_label = QLabel(self)
        self._desc_label.setObjectName("ModelHubCardMessage")
        self._desc_label.setWordWrap(True)
        self._desc_label.setMinimumWidth(0)
        layout.addWidget(self._desc_label)

        # Row 4: Live transfer progress strip (shown during download/verify or when .wield.part exists)
        self._progress_box = QWidget(self)
        prog_layout = QVBoxLayout(self._progress_box)
        prog_layout.setContentsMargins(0, 2, 0, 2)
        prog_layout.setSpacing(4)

        self._progress_bar = QProgressBar(self._progress_box)
        self._progress_bar.setObjectName("ModelHubProgressBar")
        self._progress_bar.setFixedHeight(6)
        self._progress_bar.setTextVisible(False)
        self._progress_bar.setRange(0, 1000)
        self._progress_bar.setAccessibleName("资产下载进度")
        prog_layout.addWidget(self._progress_bar)

        self._progress_readout = QLabel(self._progress_box)
        self._progress_readout.setObjectName("WieldMonoText")
        prog_layout.addWidget(self._progress_readout)

        self._progress_box.setVisible(False)
        layout.addWidget(self._progress_box)

        # Row 5: Context-aware action buttons (all >=32x32)
        actions_row = QHBoxLayout()
        actions_row.setContentsMargins(0, 2, 0, 0)
        actions_row.setSpacing(8)

        self._download_btn = _make_action_button(
            "下载",
            object_name="ModelHubActionPrimary",
            accessible_name="下载资产",
            tooltip="从配置源下载并校验 SHA-256",
            parent=self,
        )
        self._download_btn.clicked.connect(lambda: self.download_requested.emit(self._asset_id))
        actions_row.addWidget(self._download_btn)

        self._cancel_btn = _make_action_button(
            "取消",
            object_name="ModelHubActionDanger",
            accessible_name="取消下载",
            tooltip="取消当前下载并保留 .wield.part 断点",
            parent=self,
        )
        self._cancel_btn.clicked.connect(lambda: self.cancel_requested.emit(self._asset_id))
        actions_row.addWidget(self._cancel_btn)

        self._set_default_btn = _make_action_button(
            "设为默认",
            object_name="ModelHubActionSubtle",
            accessible_name="设为默认 ASR 模型",
            tooltip="将此模型设为字幕工坊默认离线普通话识别模型",
            parent=self,
        )
        self._set_default_btn.clicked.connect(lambda: self.set_default_requested.emit(self._asset_id))
        actions_row.addWidget(self._set_default_btn)

        self._locate_btn = _make_action_button(
            "指定本地路径...",
            object_name="ModelHubActionSubtle",
            accessible_name="指定本地可执行文件路径",
            tooltip="手动选择本机已有可执行文件（纯离线模式下同样可用）",
            parent=self,
        )
        self._locate_btn.clicked.connect(lambda: self.locate_local_requested.emit(self._asset_id))
        actions_row.addWidget(self._locate_btn)

        self._open_dir_btn = _make_action_button(
            "打开目录",
            object_name="ModelHubActionSubtle",
            accessible_name="在文件管理器中打开所在目录",
            tooltip="打开当前资产所在的本地目录",
            parent=self,
        )
        self._open_dir_btn.clicked.connect(lambda: self.open_dir_requested.emit(self._asset_id))
        actions_row.addWidget(self._open_dir_btn)

        self._delete_btn = _make_action_button(
            "删除",
            object_name="ModelHubActionDanger",
            accessible_name="删除已安装资产",
            tooltip="删除本地托管资产文件以释放磁盘空间",
            parent=self,
        )
        self._delete_btn.clicked.connect(lambda: self.delete_requested.emit(self._asset_id))
        actions_row.addWidget(self._delete_btn)

        actions_row.addStretch(1)
        layout.addLayout(actions_row)

    @property
    def asset_id(self) -> str:
        return self._asset_id

    @property
    def download_button(self) -> QPushButton:
        return self._download_btn

    @property
    def cancel_button(self) -> QPushButton:
        return self._cancel_btn

    @property
    def set_default_button(self) -> QPushButton:
        return self._set_default_btn

    @property
    def locate_button(self) -> QPushButton:
        return self._locate_btn

    @property
    def open_dir_button(self) -> QPushButton:
        return self._open_dir_btn

    @property
    def delete_button(self) -> QPushButton:
        return self._delete_btn

    @property
    def status_pill(self) -> QLabel:
        return self._status_pill

    @property
    def progress_bar(self) -> QProgressBar:
        return self._progress_bar

    @property
    def progress_readout(self) -> QLabel:
        return self._progress_readout

    def set_selected(self, is_selected: bool) -> None:
        flag = bool(is_selected)
        if self._is_selected == flag:
            return
        self._is_selected = flag
        self.setProperty("selected", flag)
        repolish_widget(self)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.selected.emit(self._asset_id)
        super().mousePressEvent(event)

    def update_state(self, state: AssetItemState) -> None:
        """Bind `AssetItemState` cleanly to every pill, progress bar, and button."""
        self._state = state
        spec = state.spec
        prog = state.progress
        status = prog.status

        self._title_label.setText(spec.display_name)
        self._recommended_pill.setVisible(spec.default_recommended)
        self._default_pill.setVisible(state.is_default_asr)

        tone = status_semantic_tone(status)
        pill_text = status_pill_text(status)
        self._status_pill.setText(pill_text)
        self._status_pill.setProperty("tone", tone)
        self._status_pill.setAccessibleName(f"{spec.display_name} 状态：{pill_text}")
        repolish_widget(self._status_pill)

        engine_tag = f"{spec.engine} · {spec.version}" if spec.version else spec.engine
        self._engine_pill.setText(engine_tag)

        lic_text = license_pill_text(spec)
        self._license_pill.setText(lic_text)
        is_gpl_isolated = spec.kind == AssetKind.BINARY_TOOL and "GPL" in spec.license_spdx.upper()
        self._license_pill.setProperty("tone", "warn" if is_gpl_isolated else "muted")
        self._license_pill.setToolTip(
            f"SPDX 许可：{spec.license_spdx}" + ("（独立子进程臂长隔离，绝不同进程链接）" if is_gpl_isolated else "")
        )
        repolish_widget(self._license_pill)

        display_bytes = (
            prog.total_bytes
            if status == AssetInstallStatus.INSTALLED and prog.total_bytes > 0
            else (spec.size_bytes if spec.size_bytes > 0 else prog.total_bytes)
        )
        self._size_pill.setText(format_bytes(display_bytes))

        if state.is_readonly:
            self._source_pill.setText("只读挂载")
            self._source_pill.setToolTip("外部只读挂载目录，受保护禁止删除")
            self._source_pill.setVisible(True)
        elif state.is_manual_override:
            self._source_pill.setText("手动路径")
            self._source_pill.setToolTip(f"已手动指定本机路径：{state.local_path}")
            self._source_pill.setVisible(True)
        elif state.is_queued and not state.is_active_download:
            self._source_pill.setText("排队中")
            self._source_pill.setToolTip("已加入字幕工坊必备套件安装队列")
            self._source_pill.setVisible(True)
        else:
            self._source_pill.setVisible(False)

        # Description or error/warning feedback
        if status in (AssetInstallStatus.ERROR, AssetInstallStatus.CORRUPTED):
            detail = prog.message.strip() or "资产校验或下载失败，请重试。"
            self._desc_label.setText(f"{detail}")
            self._desc_label.setProperty("tone", "err")
        elif status == AssetInstallStatus.CANCELLED:
            detail = prog.message.strip() or "已取消下载"
            self._desc_label.setText(f"{detail} — {spec.description}")
            self._desc_label.setProperty("tone", "warn")
        else:
            self._desc_label.setText(spec.description)
            self._desc_label.setProperty("tone", "normal")
        repolish_widget(self._desc_label)

        # Live progress strip
        show_progress = state.is_active_download or state.has_partial
        self._progress_box.setVisible(show_progress)
        if show_progress:
            total = prog.total_bytes if prog.total_bytes > 0 else spec.size_bytes
            downloaded = prog.downloaded_bytes if state.is_active_download else state.partial_bytes
            if status == AssetInstallStatus.VERIFYING:
                self._progress_bar.setRange(0, 0)
                self._progress_bar.setProperty("tone", "warn")
                self._progress_readout.setText(f"正在校验 SHA-256 · {format_bytes(downloaded)}")
            elif state.is_active_download:
                self._progress_bar.setProperty("tone", "accent")
                if total > 0:
                    self._progress_bar.setRange(0, 1000)
                    ratio = min(1.0, max(0.0, downloaded / float(total)))
                    self._progress_bar.setValue(int(round(ratio * 1000)))
                    pct = int(round(ratio * 100))
                    self._progress_readout.setText(
                        f"{format_bytes(downloaded)} / {format_bytes(total)} ({pct}%) · {format_speed(prog.speed_bps)}"
                    )
                else:
                    self._progress_bar.setRange(0, 0)
                    self._progress_readout.setText(f"{format_bytes(downloaded)} · {format_speed(prog.speed_bps)}")
            else:
                # Partial .wield.part retained on disk
                self._progress_bar.setProperty("tone", "warn")
                if total > 0:
                    self._progress_bar.setRange(0, 1000)
                    ratio = min(1.0, max(0.0, downloaded / float(total)))
                    self._progress_bar.setValue(int(round(ratio * 1000)))
                    pct = int(round(ratio * 100))
                    self._progress_readout.setText(
                        f"已保留断点：{format_bytes(downloaded)} / {format_bytes(total)} ({pct}%)"
                    )
                else:
                    self._progress_bar.setRange(0, 1000)
                    self._progress_bar.setValue(0)
                    self._progress_readout.setText(f"已保留断点：{format_bytes(downloaded)}")
            repolish_widget(self._progress_bar)

        # Context-aware action buttons
        is_installed = status == AssetInstallStatus.INSTALLED
        is_binary_tool = spec.kind == AssetKind.BINARY_TOOL
        is_asr_model = spec.kind == AssetKind.ASR_MODEL

        # Download / Resume
        show_download = not is_installed and not state.is_active_download
        self._download_btn.setVisible(show_download)
        if show_download:
            dl_label = "继续下载" if state.has_partial else "下载"
            self._download_btn.setText(dl_label)
            self._download_btn.setAccessibleName(f"{dl_label} {spec.display_name}")
            if state.is_blocked_by_privacy_lock:
                self._download_btn.setEnabled(False)
                self._download_btn.setToolTip("纯离线隐私锁已开启：已阻断外部下载，请使用本地路径")
            else:
                self._download_btn.setEnabled(True)
                self._download_btn.setToolTip(
                    f"从 {state.effective_url} {'断点续传' if state.has_partial else '下载'}并校验 SHA-256"
                )

        # Cancel
        self._cancel_btn.setVisible(state.is_active_download)
        self._cancel_btn.setEnabled(status == AssetInstallStatus.DOWNLOADING)
        self._cancel_btn.setAccessibleName(f"取消下载 {spec.display_name}")

        # Set Default (ASR models when installed)
        self._set_default_btn.setVisible(is_installed and is_asr_model)
        if is_installed and is_asr_model:
            if state.is_default_asr:
                self._set_default_btn.setText("已设为默认")
                self._set_default_btn.setEnabled(False)
                self._set_default_btn.setToolTip("当前已是字幕工坊默认普通话 ASR 模型")
            else:
                self._set_default_btn.setText("设为默认")
                self._set_default_btn.setEnabled(True)
                self._set_default_btn.setToolTip(f"将 {spec.display_name} 设为默认 ASR 模型")

        # Manual local binary path picker (for ffmpeg / mpv — ALWAYS allowed even in Privacy Lock!)
        self._locate_btn.setVisible(is_binary_tool and not state.is_active_download)
        self._locate_btn.setEnabled(True)
        self._locate_btn.setAccessibleName(f"为 {spec.display_name} 指定本地路径")

        # Open Directory
        self._open_dir_btn.setVisible(is_installed)
        self._open_dir_btn.setEnabled(is_installed)
        self._open_dir_btn.setAccessibleName(f"打开 {spec.display_name} 所在目录")

        # Delete (disabled for external readonly=True or external-only manual override)
        show_delete = is_installed or state.has_partial or status == AssetInstallStatus.CORRUPTED
        self._delete_btn.setVisible(show_delete and not state.is_active_download)
        if show_delete:
            self._delete_btn.setEnabled(state.is_deletable)
            if state.is_readonly:
                self._delete_btn.setToolTip("外部只读挂载目录受保护，禁止删除原文件")
            elif state.is_manual_override and not state.is_deletable:
                self._delete_btn.setToolTip("当前使用外部手动指定路径，不会删除本机文件；可在右侧清除路径覆写")
            else:
                self._delete_btn.setToolTip(f"删除 Wield 托管的 {spec.display_name} 本地文件")
            self._delete_btn.setAccessibleName(f"删除 {spec.display_name}")


class ModelHubMainPanel(QWidget):
    """Scrollable main canvas hosting the Offline Privacy Lock banner and `AssetCardWidget` list."""

    asset_selected = Signal(str)
    download_requested = Signal(str)
    cancel_requested = Signal(str)
    set_default_requested = Signal(str)
    locate_local_requested = Signal(str)
    open_dir_requested = Signal(str)
    delete_requested = Signal(str)
    refresh_requested = Signal()

    def __init__(self, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self._cards: dict[str, AssetCardWidget] = {}
        self._selected_asset_id: str | None = None
        self._privacy_lock_active = False

        self.setObjectName("ModelHubMainPanel")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self._build_ui()
        self._apply_theme_qss()
        self._theme.theme_changed.connect(self._on_theme_changed)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Top Section Header
        header_frame = QFrame(self)
        header_frame.setObjectName("ModelHubHeaderFrame")
        header_layout = QHBoxLayout(header_frame)
        header_layout.setContentsMargins(16, 12, 16, 10)
        header_layout.setSpacing(10)

        title_col = QVBoxLayout()
        title_col.setContentsMargins(0, 0, 0, 0)
        title_col.setSpacing(2)

        self._header_title = QLabel("模型与组件下载中心", header_frame)
        self._header_title.setObjectName("WieldSectionTitle")
        title_col.addWidget(self._header_title)

        self._header_subtitle = QLabel(
            "默认直连官方源（DEC-019），支持 .part 断点续传、SHA-256 强制校验与独立进程隔离",
            header_frame,
        )
        self._header_subtitle.setObjectName("WieldMutedText")
        self._header_subtitle.setWordWrap(True)
        title_col.addWidget(self._header_subtitle)
        header_layout.addLayout(title_col, 1)

        self._refresh_btn = _make_action_button(
            "刷新",
            object_name="ModelHubActionSubtle",
            accessible_name="刷新全部资产状态",
            tooltip="重新扫描磁盘并刷新模型与组件状态",
            parent=header_frame,
        )
        self._refresh_btn.clicked.connect(self.refresh_requested.emit)
        header_layout.addWidget(self._refresh_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        root.addWidget(header_frame)

        # Prominent Teal Offline Privacy Lock Banner (icon + text, never color-only)
        banner_wrap = QWidget(self)
        banner_wrap_layout = QVBoxLayout(banner_wrap)
        banner_wrap_layout.setContentsMargins(16, 10, 16, 0)
        banner_wrap_layout.setSpacing(0)

        self._privacy_banner = QFrame(banner_wrap)
        self._privacy_banner.setObjectName("ModelHubPrivacyBanner")
        self._privacy_banner.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._privacy_banner.setAccessibleName("纯离线隐私锁提示横幅")
        banner_layout = QHBoxLayout(self._privacy_banner)
        banner_layout.setContentsMargins(12, 9, 12, 9)
        banner_layout.setSpacing(10)

        self._privacy_icon_label = QLabel(self._privacy_banner)
        self._privacy_icon_label.setFixedSize(18, 18)
        self._privacy_icon_label.setAccessibleName("锁图标")
        banner_layout.addWidget(self._privacy_icon_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self._privacy_text_label = QLabel(PRIVACY_LOCK_BANNER_TEXT, self._privacy_banner)
        self._privacy_text_label.setObjectName("ModelHubPrivacyBannerText")
        self._privacy_text_label.setWordWrap(True)
        banner_layout.addWidget(self._privacy_text_label, 1)

        banner_wrap_layout.addWidget(self._privacy_banner)
        self._privacy_banner_wrap = banner_wrap
        self._privacy_banner_wrap.setVisible(False)
        root.addWidget(banner_wrap)

        # Scrollable Card Feed
        scroll = QScrollArea(self)
        scroll.setObjectName("ModelHubMainScroll")
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self._cards_body = QWidget(scroll)
        self._cards_body.setObjectName("ModelHubMainScrollBody")
        self._cards_body.setMinimumWidth(0)
        self._cards_layout = QVBoxLayout(self._cards_body)
        self._cards_layout.setContentsMargins(14, 12, 14, 16)
        self._cards_layout.setSpacing(10)
        self._cards_layout.addStretch(1)

        scroll.setWidget(self._cards_body)
        root.addWidget(scroll, 1)

        self._refresh_banner_icon()

    @property
    def privacy_banner(self) -> QFrame:
        return self._privacy_banner

    @property
    def privacy_banner_text_label(self) -> QLabel:
        return self._privacy_text_label

    def is_privacy_banner_visible(self) -> bool:
        return self._privacy_banner_wrap.isVisibleTo(self)

    def set_privacy_lock_banner(self, enabled: bool) -> None:
        self._privacy_lock_active = bool(enabled)
        self._privacy_banner_wrap.setVisible(self._privacy_lock_active)
        self._privacy_banner.setVisible(self._privacy_lock_active)

    def card_for(self, asset_id: str) -> AssetCardWidget | None:
        return self._cards.get(asset_id)

    def visible_asset_ids(self) -> list[str]:
        return [aid for aid, card in self._cards.items() if not card.isHidden()]

    def set_selected_asset(self, asset_id: str | None) -> None:
        self._selected_asset_id = asset_id
        for aid, card in self._cards.items():
            card.set_selected(aid == asset_id)

    def set_assets(self, states: Sequence[AssetItemState], *, selected_asset_id: str | None = None) -> None:
        """Render or update cards for `states` in canonical order."""
        desired_ids = [st.spec.asset_id for st in states]
        existing_ids = list(self._cards.keys())

        if desired_ids == existing_ids:
            for st in states:
                self._cards[st.spec.asset_id].update_state(st)
        else:
            # Rebuild layout cleanly while detaching old cards.
            for card in self._cards.values():
                self._cards_layout.removeWidget(card)
                card.deleteLater()
            self._cards.clear()

            # Remove trailing stretch before re-inserting cards.
            while self._cards_layout.count() > 0:
                item = self._cards_layout.takeAt(0)
                if item is not None:
                    w = item.widget()
                    if w is not None:
                        w.deleteLater()

            for st in states:
                card = AssetCardWidget(st, parent=self._cards_body)
                card.selected.connect(self._on_card_selected)
                card.download_requested.connect(self.download_requested.emit)
                card.cancel_requested.connect(self.cancel_requested.emit)
                card.set_default_requested.connect(self.set_default_requested.emit)
                card.locate_local_requested.connect(self.locate_local_requested.emit)
                card.open_dir_requested.connect(self.open_dir_requested.emit)
                card.delete_requested.connect(self.delete_requested.emit)
                self._cards[st.spec.asset_id] = card
                self._cards_layout.addWidget(card)

            self._cards_layout.addStretch(1)

        if selected_asset_id is not None:
            self._selected_asset_id = selected_asset_id
        if self._selected_asset_id not in self._cards and desired_ids:
            self._selected_asset_id = desired_ids[0]
        self.set_selected_asset(self._selected_asset_id)

    def update_single_asset(self, state: AssetItemState) -> None:
        card = self._cards.get(state.spec.asset_id)
        if card is not None:
            card.update_state(state)

    def _on_card_selected(self, asset_id: str) -> None:
        self.set_selected_asset(asset_id)
        self.asset_selected.emit(asset_id)

    def _refresh_banner_icon(self) -> None:
        icon = make_tinted_icon("lock", self._theme.tokens.status_offline_lock)
        self._privacy_icon_label.setPixmap(icon.pixmap(QSize(18, 18)))

    def _apply_theme_qss(self) -> None:
        self.setStyleSheet(_compile_main_panel_qss(self._theme))
        self._refresh_banner_icon()

    def _on_theme_changed(self, _resolved: str) -> None:
        self._apply_theme_qss()


__all__ = ["AssetCardWidget", "ModelHubMainPanel"]
