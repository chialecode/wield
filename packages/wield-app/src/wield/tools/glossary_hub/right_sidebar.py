"""Right sidebar live export preview & file export panel for Wield's Glossary Hub (`glossary_hub`).

Provides:
- Live export format selector (`LLM Markdown` / `LLM YAML` / `紧凑映射` / `ASR 热词`)
- Read-only formatted preview editor
- Stats readout (`已启用 X / Y 条 · Z 字符`)
- Primary CTA `[一键复制给 LLM]`
- `[导出文件]` menu (`.md` / `.json` / `.csv` / `.tsv`) + `[打开导出目录]`
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from wield.sdk.glossary_types import GlossaryExportFormat
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.tokens import MONO_FONT_FAMILY
from wield.ui_kit.widgets import repolish_widget

EXPORT_PREVIEW_FORMATS: tuple[tuple[str, GlossaryExportFormat], ...] = (
    ("LLM Markdown", "llm_markdown"),
    ("LLM YAML", "llm_yaml"),
    ("紧凑映射", "llm_compact"),
    ("ASR 热词", "asr_hotwords"),
)


def _compile_right_sidebar_qss(theme: WieldTheme) -> str:
    t = theme.tokens
    hc_border = f"1px solid {t.border_hairline}" if theme.high_contrast else "none"
    return f"""
QWidget#GlossaryHubRightSidebar {{
    background: transparent;
}}
QLabel#GlossaryExportHeaderTitle {{
    font-size: 16px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#GlossaryExportFieldLabel {{
    font-size: 11px;
    font-weight: 600;
    color: {t.text_muted};
    background: transparent;
}}
QComboBox#GlossaryFormatCombo {{
    background-color: {t.surface_subtle};
    color: {t.text_primary};
    border: {hc_border};
    border-radius: 8px;
    padding: 6px 10px;
    font-size: 13px;
}}
QComboBox#GlossaryFormatCombo:hover {{
    background-color: {t.surface_hover};
}}
QPlainTextEdit#GlossaryPreviewEdit {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 12px;
    color: {t.text_primary};
    background-color: {t.surface_subtle};
    border: 1px solid {t.border_hairline};
    border-radius: 8px;
    padding: 8px;
}}
QLabel#GlossaryExportStats {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 11px;
    color: {t.text_muted};
    background: transparent;
}}
QLabel#GlossaryExportFeedback {{
    font-size: 12px;
    color: {t.text_secondary};
    background: transparent;
}}
QLabel#GlossaryExportFeedback[tone="ok"] {{
    color: {t.status_ok};
}}
QLabel#GlossaryExportFeedback[tone="err"] {{
    color: {t.status_err};
}}
QPushButton#GlossaryCopyPrimaryBtn {{
    background-color: {t.accent_primary};
    color: {t.accent_text};
    border: none;
    border-radius: 8px;
    padding: 7px 14px;
    font-size: 13px;
    font-weight: 600;
}}
QPushButton#GlossaryCopyPrimaryBtn:hover {{
    background-color: {t.accent_hover};
}}
QPushButton#GlossaryCopyPrimaryBtn:pressed {{
    background-color: {t.accent_pressed};
}}
QPushButton#GlossaryCopyPrimaryBtn:disabled {{
    background-color: {t.surface_subtle};
    color: {t.text_muted};
}}
QToolButton#GlossaryExportFileBtn,
QPushButton#GlossaryOpenDirBtn {{
    background-color: {t.surface_subtle};
    color: {t.text_primary};
    border: {hc_border};
    border-radius: 8px;
    padding: 6px 10px;
    font-size: 12px;
    font-weight: 500;
}}
QToolButton#GlossaryExportFileBtn::menu-indicator {{
    image: none;
    width: 0px;
}}
QToolButton#GlossaryExportFileBtn:hover,
QPushButton#GlossaryOpenDirBtn:hover {{
    background-color: {t.surface_hover};
}}
QToolButton#GlossaryExportFileBtn:disabled,
QPushButton#GlossaryOpenDirBtn:disabled {{
    color: {t.text_muted};
}}
QComboBox#GlossaryFormatCombo:focus,
QPlainTextEdit#GlossaryPreviewEdit:focus,
QPushButton#GlossaryCopyPrimaryBtn:focus,
QToolButton#GlossaryExportFileBtn:focus,
QPushButton#GlossaryOpenDirBtn:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
"""


class GlossaryHubRightSidebar(QWidget):
    """Live LLM/ASR export format selector, read-only preview, copy CTA, and file export controls."""

    format_changed = Signal(str)
    copy_requested = Signal(str)  # GlossaryExportFormat
    export_file_requested = Signal(str)  # "md" | "json" | "csv" | "tsv"
    open_export_dir_requested = Signal()

    def __init__(self, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self._active_format: GlossaryExportFormat = "llm_markdown"

        self.setObjectName("GlossaryHubRightSidebar")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self._build_ui()
        self._apply_theme_qss()
        self._theme.theme_changed.connect(self._on_theme_changed)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        header = QLabel("导出与 Prompt 预览", self)
        header.setObjectName("GlossaryExportHeaderTitle")
        root.addWidget(header)

        fmt_lbl = QLabel("导出格式", self)
        fmt_lbl.setObjectName("GlossaryExportFieldLabel")
        root.addWidget(fmt_lbl)

        self._format_combo = QComboBox(self)
        self._format_combo.setObjectName("GlossaryFormatCombo")
        self._format_combo.setMinimumHeight(34)
        self._format_combo.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._format_combo.setAccessibleName("术语导出预览格式")
        for label, fmt in EXPORT_PREVIEW_FORMATS:
            self._format_combo.addItem(label, fmt)
        self._format_combo.currentIndexChanged.connect(self._on_format_combo_changed)
        root.addWidget(self._format_combo)

        self._preview_edit = QPlainTextEdit(self)
        self._preview_edit.setObjectName("GlossaryPreviewEdit")
        self._preview_edit.setReadOnly(True)
        self._preview_edit.setPlaceholderText(
            "选择或提取术语集后，这里将实时生成可直接粘贴给 LLM 或注入 ASR 的术语内容。"
        )
        self._preview_edit.setAccessibleName("术语导出只读预览")
        root.addWidget(self._preview_edit, 1)

        self._stats_label = QLabel("已启用 0 / 0 条 · 0 字符", self)
        self._stats_label.setObjectName("GlossaryExportStats")
        self._stats_label.setWordWrap(True)
        root.addWidget(self._stats_label)

        self._feedback_label = QLabel("", self)
        self._feedback_label.setObjectName("GlossaryExportFeedback")
        self._feedback_label.setWordWrap(True)
        self._feedback_label.setVisible(False)
        root.addWidget(self._feedback_label)

        self._copy_btn = QPushButton("一键复制给 LLM", self)
        self._copy_btn.setObjectName("GlossaryCopyPrimaryBtn")
        self._copy_btn.setMinimumHeight(36)
        self._copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._copy_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._copy_btn.setAccessibleName("一键复制当前格式术语表给 LLM")
        self._copy_btn.setToolTip("将上方已启用词条按所选格式复制到剪贴板")
        self._copy_btn.clicked.connect(lambda: self.copy_requested.emit(self._active_format))
        root.addWidget(self._copy_btn)

        bottom_row = QHBoxLayout()
        bottom_row.setContentsMargins(0, 0, 0, 0)
        bottom_row.setSpacing(6)

        self._export_btn = QToolButton(self)
        self._export_btn.setObjectName("GlossaryExportFileBtn")
        self._export_btn.setText("导出文件 ▾")
        self._export_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._export_btn.setMinimumHeight(34)
        self._export_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._export_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._export_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._export_btn.setAccessibleName("导出术语集为本地文件")
        self._export_btn.setToolTip("导出为 Markdown / JSON / CSV / TSV 到导出目录")

        menu = QMenu(self._export_btn)
        act_md = QAction("导出 Markdown (.md)", menu)
        act_json = QAction("导出 JSON (.json)", menu)
        act_csv = QAction("导出 CSV (.csv)", menu)
        act_tsv = QAction("导出 TSV (.tsv)", menu)
        act_md.triggered.connect(lambda: self.export_file_requested.emit("md"))
        act_json.triggered.connect(lambda: self.export_file_requested.emit("json"))
        act_csv.triggered.connect(lambda: self.export_file_requested.emit("csv"))
        act_tsv.triggered.connect(lambda: self.export_file_requested.emit("tsv"))
        menu.addAction(act_md)
        menu.addAction(act_json)
        menu.addAction(act_csv)
        menu.addAction(act_tsv)
        self._export_btn.setMenu(menu)
        bottom_row.addWidget(self._export_btn, 1)

        self._open_dir_btn = QPushButton("打开导出目录", self)
        self._open_dir_btn.setObjectName("GlossaryOpenDirBtn")
        self._open_dir_btn.setMinimumHeight(34)
        self._open_dir_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._open_dir_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._open_dir_btn.setAccessibleName("打开术语集导出目录")
        self._open_dir_btn.setToolTip("在系统文件管理器中打开导出目录")
        self._open_dir_btn.clicked.connect(self.open_export_dir_requested.emit)
        bottom_row.addWidget(self._open_dir_btn, 1)

        root.addLayout(bottom_row)

    @property
    def format_combo(self) -> QComboBox:
        return self._format_combo

    @property
    def preview_edit(self) -> QPlainTextEdit:
        return self._preview_edit

    @property
    def stats_label(self) -> QLabel:
        return self._stats_label

    @property
    def feedback_label(self) -> QLabel:
        return self._feedback_label

    @property
    def copy_button(self) -> QPushButton:
        return self._copy_btn

    @property
    def export_button(self) -> QToolButton:
        return self._export_btn

    @property
    def open_dir_button(self) -> QPushButton:
        return self._open_dir_btn

    @property
    def active_format(self) -> GlossaryExportFormat:
        return self._active_format

    def set_preview(self, text: str, *, enabled_count: int, total_count: int, has_glossary: bool) -> None:
        self._preview_edit.setPlainText(text)
        self._stats_label.setText(f"已启用 {enabled_count} / {total_count} 条 · {len(text)} 字符")
        can_copy = has_glossary and bool(text.strip())
        self._copy_btn.setEnabled(can_copy)
        self._export_btn.setEnabled(has_glossary)

    def show_feedback(self, message: str, *, error: bool = False) -> None:
        self._feedback_label.setText(message)
        self._feedback_label.setProperty("tone", "err" if error else "ok")
        self._feedback_label.setVisible(bool(message))
        repolish_widget(self._feedback_label)

    def _on_format_combo_changed(self, index: int) -> None:
        raw = self._format_combo.itemData(index)
        if raw in ("llm_markdown", "llm_yaml", "llm_compact", "asr_hotwords"):
            self._active_format = raw
            self._copy_btn.setText("一键复制 ASR 热词" if raw == "asr_hotwords" else "一键复制给 LLM")
            self.format_changed.emit(raw)

    def _apply_theme_qss(self) -> None:
        self.setStyleSheet(_compile_right_sidebar_qss(self._theme))

    def _on_theme_changed(self, _resolved: str) -> None:
        self._apply_theme_qss()


__all__ = ["EXPORT_PREVIEW_FORMATS", "GlossaryHubRightSidebar"]
