"""Native Settings & About Center panel (`settings_center`, `dock_only`).

Implements three pure-Qt-Widgets Fluent sections styled strictly via `WieldTheme` tokens:
1. 外观：Theme mode (`跟随系统` / `浅色` / `深色`) switching `WieldTheme` live
2. 目录与下载源：Resolved runtime paths (`channel`, `mode`, `root`, `models`, `documents`),
   editable `models_dir`, `custom_hf_endpoint`, manual `ffmpeg`/`mpv` overrides, and ASR defaults
3. 关于与开源许可（DEC-003）：Version, channel, MIT license summary, and built-in read-only
   viewers for `LICENSE` and `THIRD-PARTY-NOTICES.txt` (including PySide6/Qt LGPLv3 source info)
"""

from __future__ import annotations

from collections.abc import Callable
import os
from pathlib import Path
import sys

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from wield.core.config import AsrEngineName, ConfigManager, ThemeMode, WieldConfig, config_path_for
from wield.core.lifecycle import resolve_launcher_exe
from wield.core.paths import WieldPaths
from wield.tools.settings_center import (
    ASR_ENGINE_OPTIONS,
    ASR_LANGUAGE_PRESETS,
    PYSIDE6_REPO_URL,
    QT_LGPL_SOURCE_URL,
    THEME_MODE_OPTIONS,
    LegalDocuments,
    apply_settings_update,
    load_legal_documents,
    resolve_documents_dir,
    resolve_effective_models_dir,
    resolve_runtime_version,
)
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.tokens import MONO_FONT_FAMILY
from wield.ui_kit.widgets import WieldCard, repolish_widget

ThemeSwitchCallback = Callable[[ThemeMode], None]
FilePicker = Callable[[str, str], str]
DirPicker = Callable[[str, str], str]


def _compile_settings_qss(theme: WieldTheme) -> str:
    t = theme.tokens
    return f"""
QScrollArea#SettingsScroll {{
    background: transparent;
    border: none;
}}
QWidget#SettingsScrollBody {{
    background: transparent;
}}
QFrame#SettingsHeaderFrame {{
    background: transparent;
    border-bottom: 1px solid {t.border_hairline};
}}
QLabel#SettingsCardHeading {{
    font-size: 15px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#SettingsFieldLabel {{
    font-size: 12px;
    font-weight: 600;
    color: {t.text_secondary};
    background: transparent;
}}
QLineEdit#SettingsReadOnly,
QLineEdit#SettingsInput,
QComboBox#SettingsCombo,
QSpinBox#SettingsSpin {{
    background-color: {t.surface_canvas};
    color: {t.text_primary};
    border: 1px solid {t.border_strong};
    border-radius: 6px;
    padding: 5px 8px;
    font-size: 13px;
}}
QLineEdit#SettingsReadOnly {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 12px;
    color: {t.text_secondary};
    background-color: {t.surface_subtle};
    border: 1px solid {t.border_hairline};
}}
QLineEdit#SettingsInput {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 12px;
}}
QLineEdit#SettingsInput:focus,
QComboBox#SettingsCombo:focus,
QSpinBox#SettingsSpin:focus {{
    border: 2px solid {t.accent_primary};
}}
QComboBox#SettingsCombo QAbstractItemView {{
    background-color: {t.surface_elevated};
    color: {t.text_primary};
    border: 1px solid {t.border_strong};
    selection-background-color: {t.accent_subtle};
    selection-color: {t.text_primary};
}}
QCheckBox#SettingsCheck {{
    spacing: 8px;
    font-size: 13px;
    color: {t.text_primary};
    background: transparent;
}}
QCheckBox#SettingsCheck:focus {{
    outline: 2px solid {t.accent_primary};
}}
QPushButton#SettingsPrimaryBtn {{
    background-color: {t.accent_primary};
    color: {t.accent_text};
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 6px 14px;
    font-size: 13px;
    font-weight: 600;
}}
QPushButton#SettingsPrimaryBtn:hover {{
    background-color: {t.accent_hover};
}}
QPushButton#SettingsPrimaryBtn:pressed {{
    background-color: {t.accent_pressed};
}}
QPushButton#SettingsSubtleBtn {{
    background-color: {t.surface_subtle};
    color: {t.text_primary};
    border: 1px solid {t.border_hairline};
    border-radius: 6px;
    padding: 6px 12px;
    font-size: 12px;
}}
QPushButton#SettingsSubtleBtn:hover {{
    border: 1px solid {t.border_strong};
}}
QPushButton#SettingsPrimaryBtn:focus,
QPushButton#SettingsSubtleBtn:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
QLabel#SettingsFeedback {{
    font-size: 12px;
    font-weight: 600;
    color: {t.text_secondary};
    background: transparent;
}}
QLabel#SettingsFeedback[tone="ok"] {{
    color: {t.status_ok};
}}
QLabel#SettingsFeedback[tone="err"] {{
    color: {t.status_err};
}}
QTabWidget#SettingsLegalTabs::pane {{
    border: 1px solid {t.border_hairline};
    border-radius: 6px;
    background-color: {t.surface_canvas};
}}
QTabWidget#SettingsLegalTabs QTabBar::tab {{
    background-color: {t.surface_subtle};
    color: {t.text_secondary};
    border: 1px solid {t.border_hairline};
    border-bottom: none;
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
    padding: 6px 14px;
    margin-right: 4px;
    font-size: 12px;
    font-weight: 600;
}}
QTabWidget#SettingsLegalTabs QTabBar::tab:selected {{
    background-color: {t.surface_elevated};
    color: {t.accent_primary};
    border-color: {t.accent_primary};
}}
QPlainTextEdit#SettingsLegalViewer {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 12px;
    color: {t.text_primary};
    background-color: {t.surface_canvas};
    border: none;
    padding: 8px;
}}
QFrame#SettingsDivider {{
    background-color: {t.border_hairline};
    min-height: 1px;
    max-height: 1px;
}}
"""


def _make_btn(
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


class SettingsCenterPanel(QWidget):
    """Native settings & about center widget (Appearance, Paths/Sources/ASR, About & Licenses)."""

    theme_mode_changed = Signal(str)
    config_changed = Signal(object)

    def __init__(
        self,
        *,
        paths: WieldPaths,
        theme: WieldTheme,
        config_manager: ConfigManager | None = None,
        version: str | None = None,
        legal_documents: LegalDocuments | None = None,
        on_theme_changed: ThemeSwitchCallback | None = None,
        file_picker: FilePicker | None = None,
        dir_picker: DirPicker | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._paths = paths
        self._theme = theme
        self._config_manager = config_manager if config_manager is not None else ConfigManager(config_path_for(paths))
        self._version = version if version is not None else resolve_runtime_version()
        if legal_documents is not None:
            self._legal = legal_documents
        else:
            launcher = resolve_launcher_exe()
            inferred_app_root: Path | None = launcher.parent.resolve() if launcher is not None else None
            if inferred_app_root is None:
                exe_parents = Path(os.path.abspath(sys.executable)).parents
                if len(exe_parents) >= 4:
                    cand_root = exe_parents[3]
                    if (cand_root / "LICENSE").is_file() or (cand_root / "THIRD-PARTY-NOTICES.txt").is_file():
                        inferred_app_root = cand_root
            self._legal = load_legal_documents(app_root=inferred_app_root)
        self._on_theme_changed_cb = on_theme_changed
        self._file_picker = file_picker
        self._dir_picker = dir_picker
        self._config: WieldConfig = self._config_manager.load()

        self.setObjectName("SettingsCenterPanel")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self._build_ui()
        self.load_from_config(self._config)
        self._apply_theme_qss()
        self._theme.theme_changed.connect(self._on_theme_updated)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Page header
        header = QFrame(self)
        header.setObjectName("SettingsHeaderFrame")
        header_layout = QVBoxLayout(header)
        header_layout.setContentsMargins(20, 14, 20, 10)
        header_layout.setSpacing(2)

        title = QLabel("设置与关于", header)
        title.setObjectName("WieldSectionTitle")
        header_layout.addWidget(title)

        subtitle = QLabel("配置外观主题、模型存储与官方下载源、离线 ASR 默认参数及开源许可声明", header)
        subtitle.setObjectName("WieldMutedText")
        header_layout.addWidget(subtitle)
        root.addWidget(header)

        scroll = QScrollArea(self)
        scroll.setObjectName("SettingsScroll")
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        outer_body = QWidget(scroll)
        outer_body.setObjectName("SettingsScrollBody")
        outer_layout = QHBoxLayout(outer_body)
        outer_layout.setContentsMargins(20, 14, 20, 20)
        outer_layout.setSpacing(0)

        column = QWidget(outer_body)
        column.setMaximumWidth(880)
        column.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        col_layout = QVBoxLayout(column)
        col_layout.setContentsMargins(0, 0, 0, 0)
        col_layout.setSpacing(14)

        col_layout.addWidget(self._build_appearance_card(column))
        col_layout.addWidget(self._build_paths_and_asr_card(column))
        col_layout.addWidget(self._build_about_and_licenses_card(column))
        col_layout.addStretch(1)

        outer_layout.addWidget(column, 1)
        outer_layout.addStretch(0)
        scroll.setWidget(outer_body)
        root.addWidget(scroll, 1)

    def _build_appearance_card(self, parent: QWidget) -> WieldCard:
        card = WieldCard(parent=parent)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        heading = QLabel("外观", card)
        heading.setObjectName("SettingsCardHeading")
        layout.addWidget(heading)

        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(16)
        form.setVerticalSpacing(10)

        self._theme_combo = QComboBox(card)
        self._theme_combo.setObjectName("SettingsCombo")
        self._theme_combo.setMinimumHeight(34)
        self._theme_combo.setAccessibleName("主题模式选择")
        self._theme_combo.setToolTip("立即热切换浅色、深色或跟随 Windows 系统外观")
        for mode_key, label in THEME_MODE_OPTIONS:
            self._theme_combo.addItem(label, mode_key)
        self._theme_combo.currentIndexChanged.connect(self._on_theme_combo_changed)

        theme_row = QHBoxLayout()
        theme_row.setContentsMargins(0, 0, 0, 0)
        theme_row.setSpacing(10)
        theme_row.addWidget(self._theme_combo, 0)
        self._resolved_theme_label = QLabel("", card)
        self._resolved_theme_label.setObjectName("WieldMutedText")
        theme_row.addWidget(self._resolved_theme_label, 1)

        theme_lbl = QLabel("主题模式", card)
        theme_lbl.setObjectName("SettingsFieldLabel")
        form.addRow(theme_lbl, theme_row)

        layout.addLayout(form)
        return card

    def _build_paths_and_asr_card(self, parent: QWidget) -> WieldCard:
        card = WieldCard(parent=parent)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(12)

        heading = QLabel("目录、下载源与 ASR 默认参数", card)
        heading.setObjectName("SettingsCardHeading")
        layout.addWidget(heading)

        # Read-only resolved paths overview
        paths_form = QFormLayout()
        paths_form.setContentsMargins(0, 0, 0, 0)
        paths_form.setHorizontalSpacing(14)
        paths_form.setVerticalSpacing(6)

        self._channel_field = self._make_readonly("运行通道", card)
        self._mode_field = self._make_readonly("路径解析模式", card)
        self._root_field = self._make_readonly("数据根目录", card)
        self._resolved_models_field = self._make_readonly("当前生效模型目录", card)
        self._documents_field = self._make_readonly("文档与导出目录", card)

        paths_form.addRow(self._field_label("运行通道 (channel)", card), self._channel_field)
        paths_form.addRow(self._field_label("目录模式 (mode)", card), self._mode_field)
        paths_form.addRow(self._field_label("应用数据根 (root)", card), self._root_field)
        paths_form.addRow(self._field_label("模型目录 (models)", card), self._resolved_models_field)
        paths_form.addRow(self._field_label("用户文档目录 (documents)", card), self._documents_field)
        layout.addLayout(paths_form)

        layout.addWidget(self._divider(card))

        # Editable storage & download source fields
        edit_form = QFormLayout()
        edit_form.setContentsMargins(0, 0, 0, 0)
        edit_form.setHorizontalSpacing(14)
        edit_form.setVerticalSpacing(8)

        models_row = QHBoxLayout()
        models_row.setContentsMargins(0, 0, 0, 0)
        models_row.setSpacing(8)
        self._models_dir_input = QLineEdit(card)
        self._models_dir_input.setObjectName("SettingsInput")
        self._models_dir_input.setMinimumHeight(34)
        self._models_dir_input.setPlaceholderText("留空使用通道默认模型目录（支持非系统盘路径）")
        self._models_dir_input.setAccessibleName("自定义模型存储目录")
        self._browse_models_btn = _make_btn(
            "浏览...",
            object_name="SettingsSubtleBtn",
            accessible_name="浏览选择模型存储目录",
            tooltip="选择用于存放模型权重的目录（支持非系统盘）",
            parent=card,
        )
        self._browse_models_btn.clicked.connect(self._on_browse_models_dir)
        models_row.addWidget(self._models_dir_input, 1)
        models_row.addWidget(self._browse_models_btn)
        edit_form.addRow(self._field_label("自定义 models_dir", card), models_row)

        self._hf_endpoint_input = QLineEdit(card)
        self._hf_endpoint_input.setObjectName("SettingsInput")
        self._hf_endpoint_input.setMinimumHeight(34)
        self._hf_endpoint_input.setPlaceholderText("留空默认直连官方源 https://huggingface.co（DEC-019）")
        self._hf_endpoint_input.setAccessibleName("自定义 HF_ENDPOINT")
        edit_form.addRow(self._field_label("自定义 HF_ENDPOINT", card), self._hf_endpoint_input)

        ffmpeg_row = QHBoxLayout()
        ffmpeg_row.setContentsMargins(0, 0, 0, 0)
        ffmpeg_row.setSpacing(8)
        self._ffmpeg_input = QLineEdit(card)
        self._ffmpeg_input.setObjectName("SettingsInput")
        self._ffmpeg_input.setMinimumHeight(34)
        self._ffmpeg_input.setPlaceholderText("留空则优先使用模型中心托管的 ffmpeg.exe")
        self._ffmpeg_input.setAccessibleName("手动指定 ffmpeg 路径")
        self._browse_ffmpeg_btn = _make_btn(
            "选择...",
            object_name="SettingsSubtleBtn",
            accessible_name="选择本机 ffmpeg 可执行文件",
            tooltip="手动指定本机 ffmpeg.exe 路径",
            parent=card,
        )
        self._browse_ffmpeg_btn.clicked.connect(lambda: self._on_browse_tool("ffmpeg"))
        ffmpeg_row.addWidget(self._ffmpeg_input, 1)
        ffmpeg_row.addWidget(self._browse_ffmpeg_btn)
        edit_form.addRow(self._field_label("手动 ffmpeg 路径", card), ffmpeg_row)

        mpv_row = QHBoxLayout()
        mpv_row.setContentsMargins(0, 0, 0, 0)
        mpv_row.setSpacing(8)
        self._mpv_input = QLineEdit(card)
        self._mpv_input.setObjectName("SettingsInput")
        self._mpv_input.setMinimumHeight(34)
        self._mpv_input.setPlaceholderText("留空则优先使用模型中心托管的 mpv.exe")
        self._mpv_input.setAccessibleName("手动指定 mpv 路径")
        self._browse_mpv_btn = _make_btn(
            "选择...",
            object_name="SettingsSubtleBtn",
            accessible_name="选择本机 mpv 可执行文件",
            tooltip="手动指定本机 mpv.exe 路径",
            parent=card,
        )
        self._browse_mpv_btn.clicked.connect(lambda: self._on_browse_tool("mpv"))
        mpv_row.addWidget(self._mpv_input, 1)
        mpv_row.addWidget(self._browse_mpv_btn)
        edit_form.addRow(self._field_label("手动 mpv 路径", card), mpv_row)

        layout.addLayout(edit_form)
        layout.addWidget(self._divider(card))

        # ASR defaults
        asr_heading = QLabel("离线语音识别（ASR）默认参数", card)
        asr_heading.setObjectName("SettingsFieldLabel")
        layout.addWidget(asr_heading)

        asr_form = QFormLayout()
        asr_form.setContentsMargins(0, 0, 0, 0)
        asr_form.setHorizontalSpacing(14)
        asr_form.setVerticalSpacing(8)

        self._asr_engine_combo = QComboBox(card)
        self._asr_engine_combo.setObjectName("SettingsCombo")
        self._asr_engine_combo.setMinimumHeight(34)
        self._asr_engine_combo.setAccessibleName("默认 ASR 引擎")
        for engine_key, engine_label in ASR_ENGINE_OPTIONS:
            self._asr_engine_combo.addItem(engine_label, engine_key)
        asr_form.addRow(self._field_label("默认引擎 (default_engine)", card), self._asr_engine_combo)

        self._asr_language_combo = QComboBox(card)
        self._asr_language_combo.setObjectName("SettingsCombo")
        self._asr_language_combo.setEditable(True)
        self._asr_language_combo.setMinimumHeight(34)
        self._asr_language_combo.setAccessibleName("默认识别语言")
        for lang in ASR_LANGUAGE_PRESETS:
            self._asr_language_combo.addItem(lang)
        asr_form.addRow(self._field_label("默认语言 (language)", card), self._asr_language_combo)

        self._asr_vad_check = QCheckBox("启用 Silero VAD 强制静音过滤（消除静音幻觉，推荐保持开启）", card)
        self._asr_vad_check.setObjectName("SettingsCheck")
        self._asr_vad_check.setMinimumHeight(32)
        self._asr_vad_check.setAccessibleName("启用 Silero VAD 语音活动检测")
        asr_form.addRow(self._field_label("语音活动检测 (vad_enabled)", card), self._asr_vad_check)

        self._asr_threads_spin = QSpinBox(card)
        self._asr_threads_spin.setObjectName("SettingsSpin")
        self._asr_threads_spin.setRange(1, 64)
        self._asr_threads_spin.setMinimumHeight(34)
        self._asr_threads_spin.setAccessibleName("ASR 推理 CPU 线程数")
        asr_form.addRow(self._field_label("CPU 线程数 (num_threads)", card), self._asr_threads_spin)

        layout.addLayout(asr_form)

        # Save / Reset action row
        action_row = QHBoxLayout()
        action_row.setContentsMargins(0, 4, 0, 0)
        action_row.setSpacing(10)

        self._save_btn = _make_btn(
            "保存设置",
            object_name="SettingsPrimaryBtn",
            accessible_name="保存目录、下载源与 ASR 设置",
            tooltip="校验并原子写入 config.toml（完整保留用户注释）",
            parent=card,
        )
        self._save_btn.clicked.connect(self.save_settings)
        action_row.addWidget(self._save_btn)

        self._reset_btn = _make_btn(
            "撤销未保存更改",
            object_name="SettingsSubtleBtn",
            accessible_name="撤销未保存的设置更改",
            tooltip="重新从磁盘 config.toml 读取当前配置",
            parent=card,
        )
        self._reset_btn.clicked.connect(self.reload_from_disk)
        action_row.addWidget(self._reset_btn)

        self._feedback_label = QLabel("", card)
        self._feedback_label.setObjectName("SettingsFeedback")
        self._feedback_label.setWordWrap(True)
        action_row.addWidget(self._feedback_label, 1)

        layout.addLayout(action_row)
        return card

    def _build_about_and_licenses_card(self, parent: QWidget) -> WieldCard:
        card = WieldCard(parent=parent)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        heading = QLabel("关于与开源许可（DEC-003）", card)
        heading.setObjectName("SettingsCardHeading")
        layout.addWidget(heading)

        self._about_meta_label = QLabel(
            f"WIELD（Wield Integrated Extensible Local Dock）  ·  版本 {self._version}  ·  "
            f"通道 {self._paths.channel}（{self._paths.mode}）",
            card,
        )
        self._about_meta_label.setObjectName("WieldMonoText")
        self._about_meta_label.setWordWrap(True)
        layout.addWidget(self._about_meta_label)

        summary = QLabel(
            "自有源码与文档采用 MIT License（Copyright (c) 2026 ChialeCode）。\n"
            "图形界面采用 PySide6-Essentials / Qt（LGPL-3.0-only）标准目录动态链接，"
            f"用户可自由替换 Qt 动态库；Qt 官方源码：{QT_LGPL_SOURCE_URL} ，"
            f"PySide6 源码仓库：{PYSIDE6_REPO_URL}",
            card,
        )
        summary.setObjectName("WieldSecondaryText")
        summary.setWordWrap(True)
        summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(summary)

        # Quick viewer switcher buttons + read-only tab viewer
        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(8)

        self._view_license_btn = _make_btn(
            "查看 LICENSE (MIT)",
            object_name="SettingsSubtleBtn",
            accessible_name="查看 Wield MIT 许可证全文",
            tooltip="切换到 LICENSE 原文视图",
            parent=card,
        )
        self._view_license_btn.clicked.connect(lambda: self._legal_tabs.setCurrentIndex(0))
        btn_row.addWidget(self._view_license_btn)

        self._view_notices_btn = _make_btn(
            "查看第三方开源许可 (THIRD-PARTY-NOTICES)",
            object_name="SettingsSubtleBtn",
            accessible_name="查看第三方开源许可声明与 PySide6 LGPLv3 信息",
            tooltip="切换到 THIRD-PARTY-NOTICES.txt 原文视图",
            parent=card,
        )
        self._view_notices_btn.clicked.connect(lambda: self._legal_tabs.setCurrentIndex(1))
        btn_row.addWidget(self._view_notices_btn)
        btn_row.addStretch(1)
        layout.addLayout(btn_row)

        self._legal_tabs = QTabWidget(card)
        self._legal_tabs.setObjectName("SettingsLegalTabs")
        self._legal_tabs.setAccessibleName("开源许可文档阅读器")

        self._license_viewer = QPlainTextEdit(self._legal_tabs)
        self._license_viewer.setObjectName("SettingsLegalViewer")
        self._license_viewer.setReadOnly(True)
        self._license_viewer.setMinimumHeight(200)
        self._license_viewer.setAccessibleName("MIT LICENSE 全文（只读）")
        self._license_viewer.setPlainText(self._legal.license_text)
        self._legal_tabs.addTab(self._license_viewer, "LICENSE (MIT)")

        self._notices_viewer = QPlainTextEdit(self._legal_tabs)
        self._notices_viewer.setObjectName("SettingsLegalViewer")
        self._notices_viewer.setReadOnly(True)
        self._notices_viewer.setMinimumHeight(200)
        self._notices_viewer.setAccessibleName("THIRD-PARTY-NOTICES.txt 全文（只读）")
        self._notices_viewer.setPlainText(self._legal.notices_text)
        self._legal_tabs.addTab(self._notices_viewer, "THIRD-PARTY-NOTICES.txt")

        layout.addWidget(self._legal_tabs)
        return card

    @staticmethod
    def _field_label(text: str, parent: QWidget) -> QLabel:
        lbl = QLabel(text, parent)
        lbl.setObjectName("SettingsFieldLabel")
        return lbl

    @staticmethod
    def _make_readonly(accessible_name: str, parent: QWidget) -> QLineEdit:
        field = QLineEdit(parent)
        field.setObjectName("SettingsReadOnly")
        field.setReadOnly(True)
        field.setMinimumHeight(30)
        field.setAccessibleName(accessible_name)
        return field

    @staticmethod
    def _divider(parent: QWidget) -> QFrame:
        line = QFrame(parent)
        line.setObjectName("SettingsDivider")
        return line

    # ------------------------------------------------------------------
    # Properties & Accessors
    # ------------------------------------------------------------------

    @property
    def theme_combo(self) -> QComboBox:
        return self._theme_combo

    @property
    def models_dir_input(self) -> QLineEdit:
        return self._models_dir_input

    @property
    def hf_endpoint_input(self) -> QLineEdit:
        return self._hf_endpoint_input

    @property
    def ffmpeg_input(self) -> QLineEdit:
        return self._ffmpeg_input

    @property
    def mpv_input(self) -> QLineEdit:
        return self._mpv_input

    @property
    def asr_engine_combo(self) -> QComboBox:
        return self._asr_engine_combo

    @property
    def asr_language_combo(self) -> QComboBox:
        return self._asr_language_combo

    @property
    def asr_vad_checkbox(self) -> QCheckBox:
        return self._asr_vad_check

    @property
    def asr_threads_spinbox(self) -> QSpinBox:
        return self._asr_threads_spin

    @property
    def save_button(self) -> QPushButton:
        return self._save_btn

    @property
    def feedback_label(self) -> QLabel:
        return self._feedback_label

    @property
    def legal_tabs(self) -> QTabWidget:
        return self._legal_tabs

    @property
    def license_viewer(self) -> QPlainTextEdit:
        return self._license_viewer

    @property
    def notices_viewer(self) -> QPlainTextEdit:
        return self._notices_viewer

    @property
    def about_meta_label(self) -> QLabel:
        return self._about_meta_label

    @property
    def resolved_models_field(self) -> QLineEdit:
        return self._resolved_models_field

    @property
    def documents_field(self) -> QLineEdit:
        return self._documents_field

    # ------------------------------------------------------------------
    # Data Binding & Actions
    # ------------------------------------------------------------------

    def load_from_config(self, config: WieldConfig) -> None:
        """Populate every form widget from `config` without emitting spurious change signals."""
        self._config = config.model_copy(deep=True)

        self._theme_combo.blockSignals(True)
        idx = self._theme_combo.findData(config.theme)
        self._theme_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self._theme_combo.blockSignals(False)
        self._refresh_resolved_theme_label()

        self._channel_field.setText(self._paths.channel)
        self._mode_field.setText(self._paths.mode)
        self._root_field.setText(str(self._paths.root))
        self._resolved_models_field.setText(str(resolve_effective_models_dir(self._paths, config)))
        self._documents_field.setText(str(resolve_documents_dir(self._paths)))

        self._models_dir_input.setText(config.models_dir)
        self._hf_endpoint_input.setText(config.custom_hf_endpoint)
        self._ffmpeg_input.setText(config.tool_paths.get("ffmpeg", ""))
        self._mpv_input.setText(config.tool_paths.get("mpv", ""))

        eng_idx = self._asr_engine_combo.findData(config.asr.default_engine)
        self._asr_engine_combo.setCurrentIndex(eng_idx if eng_idx >= 0 else 0)
        self._asr_language_combo.setCurrentText(config.asr.language)
        self._asr_vad_check.setChecked(bool(config.asr.vad_enabled))
        self._asr_threads_spin.setValue(int(config.asr.num_threads))

    def reload_from_disk(self) -> None:
        loaded = self._config_manager.load()
        self.load_from_config(loaded)
        self._set_feedback("已从 config.toml 重新载入配置。", error=False)

    def _refresh_resolved_theme_label(self) -> None:
        resolved_zh = "深色" if self._theme.resolved_theme == "dark" else "浅色"
        self._resolved_theme_label.setText(f"当前生效外观：{resolved_zh}")

    def _on_theme_combo_changed(self, _index: int) -> None:
        raw_mode = self._theme_combo.currentData()
        mode: ThemeMode
        if raw_mode == "light":
            mode = "light"
        elif raw_mode == "dark":
            mode = "dark"
        else:
            mode = "system"

        self._theme.set_mode(mode)
        self._refresh_resolved_theme_label()
        updated = apply_settings_update(self._config_manager, theme=mode)
        self._config = updated
        if self._on_theme_changed_cb is not None:
            self._on_theme_changed_cb(mode)
        self.theme_mode_changed.emit(mode)
        self.config_changed.emit(updated)

    def _on_browse_models_dir(self) -> None:
        current = self._models_dir_input.text().strip() or str(self._paths.models)
        title = "选择模型存储目录（支持非系统盘）"
        if self._dir_picker is not None:
            chosen = self._dir_picker(title, current)
        else:
            chosen = QFileDialog.getExistingDirectory(self, title, current)
        if chosen and chosen.strip():
            self._models_dir_input.setText(str(Path(chosen.strip()).expanduser().resolve()))

    def _on_browse_tool(self, tool_key: str) -> None:
        field = self._ffmpeg_input if tool_key == "ffmpeg" else self._mpv_input
        current = field.text().strip()
        start_dir = str(Path(current).parent) if current else str(self._paths.bin)
        title = f"选择本机 {tool_key} 可执行文件"
        if self._file_picker is not None:
            chosen = self._file_picker(title, start_dir)
        else:
            chosen, _ = QFileDialog.getOpenFileName(
                self,
                title,
                start_dir,
                "Executable Files (*.exe);;All Files (*)",
            )
        if chosen and chosen.strip():
            field.setText(chosen.strip())

    def save_settings(self) -> bool:
        """Validate and atomically persist directory, download source, and ASR defaults."""
        raw_engine = self._asr_engine_combo.currentData()
        engine: AsrEngineName
        if raw_engine == "paraformer":
            engine = "paraformer"
        elif raw_engine == "whisper":
            engine = "whisper"
        else:
            engine = "sensevoice"

        try:
            updated = apply_settings_update(
                self._config_manager,
                models_dir=self._models_dir_input.text(),
                custom_hf_endpoint=self._hf_endpoint_input.text(),
                ffmpeg_path=self._ffmpeg_input.text(),
                mpv_path=self._mpv_input.text(),
                asr_engine=engine,
                asr_language=self._asr_language_combo.currentText(),
                asr_vad_enabled=self._asr_vad_check.isChecked(),
                asr_num_threads=self._asr_threads_spin.value(),
            )
        except ValueError as exc:
            self._set_feedback(f"配置校验失败：{exc}", error=True)
            return False

        self.load_from_config(updated)
        self._set_feedback("设置已原子保存至 config.toml。", error=False)
        self.config_changed.emit(updated)
        return True

    def _set_feedback(self, message: str, *, error: bool) -> None:
        self._feedback_label.setText(message)
        self._feedback_label.setProperty("tone", "err" if error else "ok")
        repolish_widget(self._feedback_label)

    def _apply_theme_qss(self) -> None:
        self.setStyleSheet(_compile_settings_qss(self._theme))

    def _on_theme_updated(self, _resolved: str) -> None:
        self._apply_theme_qss()
        self._refresh_resolved_theme_label()


__all__ = ["DirPicker", "FilePicker", "SettingsCenterPanel", "ThemeSwitchCallback"]
