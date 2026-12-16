"""Bottom Control / Command Bar plugging into `MainDockWindow`'s per-module `bottom_bar` slot."""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QAction, QMouseEvent, QResizeEvent
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSlider,
    QStyle,
    QStyleOptionSlider,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from wield.sdk.glossary_types import GlossaryScopeKind, GlossarySet
from wield.sdk.media_types import PlaybackSnapshot, PlaybackState
from wield.tools.subtitle_studio.controller import (
    MAX_ASR_PROMPT_CHARS,
    QUICK_ASR_LANGUAGE_OPTIONS,
    SPEED_PRESETS,
    AsrStateSnapshot,
    DependencyReadiness,
    format_missing_asr_dependency_zh,
    format_time_hms,
    normalize_session_asr_prompt,
)
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.widgets import (
    WieldComboBox,
    WieldIconButton,
    apply_button_variant,
    make_info_tip_button,
    repolish_widget,
)

CONTROL_BAR_HEIGHT = 112

_COMPACT_ASR_LABEL_BY_ID: dict[str, str] = {
    "firered-asr2-ctc-int8": "FireRed2-CTC",
    "firered-asr2-aed-int8": "FireRed2-AED",
    "funasr-nano-int8": "Fun-ASR-Nano",
    "qwen3-asr-0.6b-int8": "Qwen3-ASR",
    "qwen3-asr-1.7b-hf": "Qwen3-1.7B",
    "anime-whisper-hf": "Anime-Whisper",
    "sensevoice-small-int8": "SenseVoice",
    "paraformer-zh-int8": "Paraformer",
    "whisper-large-v3-turbo-int8": "Whisper",
}

_COMPACT_ASR_LABEL_BY_PREFIX: tuple[tuple[str, str], ...] = (
    ("anime-whisper", "Anime-Whisper"),
    ("anime whisper", "Anime-Whisper"),
    ("fireredasr2-ctc", "FireRed2-CTC"),
    ("fireredasr2-aed", "FireRed2-AED"),
    ("fun-asr-nano", "Fun-ASR-Nano"),
    ("qwen3-asr-1.7b", "Qwen3-1.7B"),
    ("qwen3-asr 1.7b", "Qwen3-1.7B"),
    ("qwen3-asr", "Qwen3-ASR"),
    ("sensevoice", "SenseVoice"),
    ("paraformer", "Paraformer"),
    ("whisper", "Whisper"),
)


def _is_whisper_torch_active(engine_key: str, model_id: str, engine_label: str) -> bool:
    ek = engine_key.strip().lower()
    mid = model_id.strip().lower()
    el = engine_label.strip().lower()
    return ek == "whisper_torch" or "anime-whisper" in mid or "whisper (pytorch" in el


def _is_prompt_capable_active(engine_key: str, model_id: str, engine_label: str) -> bool:
    ek = engine_key.strip().lower()
    mid = model_id.strip().lower()
    el = engine_label.strip().lower()
    return ek == "qwen3_asr_torch" or mid.startswith("qwen3-asr-1.7b") or "qwen3-asr (pytorch" in el


def _compile_hotwords_dialog_qss(theme: WieldTheme) -> str:
    t = theme.tokens
    return f"""
QDialog#SubtitleHotwordsDialog {{
    background-color: {t.surface_canvas};
    color: {t.text_primary};
}}
QLabel#SubtitleHotwordsTitle {{
    font-size: 15px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#SubtitleHotwordsHint,
QLabel#SubtitleHotwordsCount {{
    font-size: 12px;
    color: {t.text_muted};
    background: transparent;
}}
QFrame#SubtitleHotwordsBanner {{
    background-color: {t.surface_subtle};
    border: none;
    border-radius: 10px;
}}
QLabel#SubtitleHotwordsEngineNote {{
    font-size: 12px;
    color: {t.text_secondary};
    background: transparent;
}}
QLabel#SubtitleHotwordsEngineNote[tone="warn"] {{
    color: {t.status_warn};
    font-weight: 500;
}}
QLabel#SubtitleHotwordsEngineNote[tone="ok"] {{
    color: {t.status_ok};
}}
QPlainTextEdit#SubtitleHotwordsEdit {{
    background-color: {t.surface_input};
    color: {t.text_primary};
    border: 1px solid {t.border_hairline};
    border-radius: 10px;
    padding: 8px 10px;
    font-size: 13px;
}}
QPlainTextEdit#SubtitleHotwordsEdit:hover {{
    background-color: {t.surface_input_hover};
    border-color: {t.border_control};
}}
QPlainTextEdit#SubtitleHotwordsEdit:focus {{
    background-color: {t.surface_input_focus};
    border: 2px solid {t.accent_primary};
}}
QFrame#SubtitleHotwordsGlossaryBox {{
    background-color: {t.surface_card};
    border: 1px solid {t.border_hairline};
    border-radius: 10px;
}}
QLabel#SubtitleHotwordsSectionLabel {{
    font-size: 12px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QComboBox#SubtitleHotwordsCombo {{
    background-color: {t.surface_input};
    color: {t.text_primary};
    border: 1px solid {t.border_hairline};
    border-radius: 8px;
    padding: 4px 26px 4px 10px;
    font-size: 12px;
}}
QComboBox#SubtitleHotwordsCombo:hover {{
    background-color: {t.surface_input_hover};
    border-color: {t.border_control};
}}
QComboBox#SubtitleHotwordsCombo:focus {{
    background-color: {t.surface_input_focus};
    border: 2px solid {t.accent_primary};
    outline: none;
}}
QPushButton#SubtitleHotwordsGhostBtn {{
    background: transparent;
    color: {t.text_secondary};
    border: 1px solid transparent;
    border-radius: 8px;
    padding: 6px 12px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#SubtitleHotwordsGhostBtn:hover {{
    background-color: {t.surface_hover};
    color: {t.text_primary};
}}
QPushButton#SubtitleHotwordsGhostBtn:pressed {{
    background-color: {t.surface_selected};
    color: {t.text_primary};
}}
QPushButton#SubtitleHotwordsGhostBtn:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
QPushButton#SubtitleHotwordsPrimaryBtn {{
    background-color: {t.accent_cta_bg};
    color: {t.accent_cta_text};
    border: 1px solid {t.accent_cta_bg};
    border-bottom: 1px solid {t.accent_cta_border_bottom};
    border-radius: 8px;
    padding: 6px 15px;
    font-size: 12px;
    font-weight: 600;
}}
QPushButton#SubtitleHotwordsPrimaryBtn:hover {{
    background-color: {t.accent_cta_hover};
    border-color: {t.accent_cta_hover};
    border-bottom-color: {t.accent_cta_border_bottom};
}}
QPushButton#SubtitleHotwordsPrimaryBtn:pressed {{
    background-color: {t.accent_cta_pressed};
    border-color: {t.accent_cta_pressed};
}}
QPushButton#SubtitleHotwordsPrimaryBtn:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
"""


class AsrHotwordsDialog(QDialog):
    """Lightweight themed modal dialog for binding glossaries & editing session ASR hotwords."""

    def __init__(
        self,
        *,
        theme: WieldTheme,
        initial_prompt: str = "",
        active_engine_key: str = "",
        active_model_id: str = "",
        active_engine_label: str = "",
        available_glossaries: Sequence[GlossarySet] = (),
        media_bound_glossary_ids: Sequence[str] = (),
        root_bound_glossary_ids: Sequence[str] = (),
        has_current_media: bool = False,
        has_current_root: bool = False,
        current_media_label: str = "",
        current_root_label: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        self._available_glossaries = list(available_glossaries)
        self._media_bound_ids = list(media_bound_glossary_ids)
        self._root_bound_ids = list(root_bound_glossary_ids)
        self._initial_by_scope: dict[GlossaryScopeKind, str | None] = {
            "media": self._media_bound_ids[0] if self._media_bound_ids else None,
            "root": self._root_bound_ids[0] if self._root_bound_ids else None,
        }
        self._pending_by_scope: dict[GlossaryScopeKind, str | None] = dict(self._initial_by_scope)
        self._dirty_scopes: set[GlossaryScopeKind] = set()
        self._has_current_media = bool(has_current_media)
        self._has_current_root = bool(has_current_root)
        self._open_glossary_hub_requested = False
        self._syncing_glossary_ui = False

        self.setObjectName("SubtitleHotwordsDialog")
        self.setWindowTitle("本次识别热词 / 绑定术语集")
        self.setModal(True)
        self.setMinimumSize(480, 400)
        self.resize(540, 440)

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 16)
        root.setSpacing(10)

        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(6)
        title = QLabel("本次识别热词 / 绑定术语集", self)
        title.setObjectName("SubtitleHotwordsTitle")
        title_row.addWidget(title)
        title_tip = make_info_tip_button(
            "可绑定术语集自动注入已启用词条，也可补充额外热词"
            f"（每行一条或用逗号分隔，总计最多 {MAX_ASR_PROMPT_CHARS} 字）。",
            theme=self._theme,
            accessible_name="热词与术语集注入说明",
            parent=self,
        )
        title_row.addWidget(title_tip)
        title_row.addStretch(1)
        root.addLayout(title_row)

        hint = QLabel("绑定术语集或补充专有名词热词，提交离线识别时自动合并去重。", self)
        hint.setObjectName("SubtitleHotwordsHint")
        hint.setWordWrap(True)
        root.addWidget(hint)

        banner = QFrame(self)
        banner.setObjectName("SubtitleHotwordsBanner")
        banner_layout = QVBoxLayout(banner)
        banner_layout.setContentsMargins(12, 8, 12, 8)
        banner_layout.setSpacing(0)

        is_whisper_torch = _is_whisper_torch_active(active_engine_key, active_model_id, active_engine_label)
        is_prompt_capable = _is_prompt_capable_active(active_engine_key, active_model_id, active_engine_label)
        if is_whisper_torch:
            note_text = (
                "注意：当前引擎为 Anime-Whisper（whisper_torch）。为避免该模型出现幻觉退化，"
                "系统在转写时会自动跳过热词提示；切换至 Qwen3-ASR-1.7B 后以下热词与绑定术语集将自动生效。"
            )
            note_tone = "warn"
        elif is_prompt_capable:
            note_text = (
                "当前引擎（Qwen3-ASR-1.7B）支持上下文热词注入，提交离线转写时将自动合并绑定术语集与下方热词透传。"
            )
            note_tone = "ok"
        else:
            eng_name = active_engine_label.strip() or active_engine_key.strip() or "当前引擎"
            note_text = (
                f"提示：{eng_name} 暂不支持上下文热词注入；保存的热词与绑定术语集会在切换至 Qwen3-ASR-1.7B 后自动生效。"
            )
            note_tone = "muted"

        self._engine_note_label = QLabel(note_text, banner)
        self._engine_note_label.setObjectName("SubtitleHotwordsEngineNote")
        self._engine_note_label.setProperty("tone", note_tone)
        self._engine_note_label.setWordWrap(True)
        self._engine_note_label.setAccessibleName("热词引擎兼容性提示")
        banner_layout.addWidget(self._engine_note_label)
        root.addWidget(banner)

        # ---- Glossary Set Binding Section ----
        glossary_box = QFrame(self)
        glossary_box.setObjectName("SubtitleHotwordsGlossaryBox")
        gb_layout = QVBoxLayout(glossary_box)
        gb_layout.setContentsMargins(12, 10, 12, 10)
        gb_layout.setSpacing(8)

        gb_head = QHBoxLayout()
        gb_head.setContentsMargins(0, 0, 0, 0)
        gb_head.setSpacing(6)
        gb_title = QLabel("绑定术语集", glossary_box)
        gb_title.setObjectName("SubtitleHotwordsSectionLabel")
        gb_head.addWidget(gb_title, 1)

        self._open_glossary_hub_btn = QPushButton("管理术语库...", glossary_box)
        self._open_glossary_hub_btn.setObjectName("SubtitleHotwordsGhostBtn")
        self._open_glossary_hub_btn.setAutoDefault(False)
        self._open_glossary_hub_btn.setDefault(False)
        self._open_glossary_hub_btn.setMinimumSize(64, 32)
        self._open_glossary_hub_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._open_glossary_hub_btn.setAccessibleName("打开术语库模块管理或提取 Bangumi 术语集")
        self._open_glossary_hub_btn.setToolTip("跳转到左侧「术语库」模块，从 Bangumi 提取或编辑专有名词")
        self._open_glossary_hub_btn.clicked.connect(self._on_open_glossary_hub_clicked)
        gb_head.addWidget(self._open_glossary_hub_btn, 0)
        gb_layout.addLayout(gb_head)

        bind_row = QHBoxLayout()
        bind_row.setContentsMargins(0, 0, 0, 0)
        bind_row.setSpacing(6)

        self._scope_combo = WieldComboBox(theme=self._theme, parent=glossary_box)
        self._scope_combo.setObjectName("SubtitleHotwordsCombo")
        self._scope_combo.setMinimumHeight(32)
        self._scope_combo.setAccessibleName("术语集绑定作用范围")
        media_caption = f"当前视频（{current_media_label}）" if current_media_label else "当前视频"
        root_caption = f"当前目录（{current_root_label}）" if current_root_label else "当前目录"
        if self._has_current_media:
            self._scope_combo.addItem(media_caption, "media")
        if self._has_current_root:
            self._scope_combo.addItem(root_caption, "root")
        if self._scope_combo.count() == 0:
            self._scope_combo.addItem("请先选择视频或目录", "media")
            self._scope_combo.setEnabled(False)
        self._scope_combo.currentIndexChanged.connect(self._on_scope_combo_changed)
        bind_row.addWidget(self._scope_combo, 0)

        self._glossary_combo = WieldComboBox(theme=self._theme, parent=glossary_box)
        self._glossary_combo.setObjectName("SubtitleHotwordsCombo")
        self._glossary_combo.setMinimumHeight(32)
        self._glossary_combo.setAccessibleName("选择要绑定的术语集")
        self._glossary_combo.addItem("不绑定术语集", "")
        for gset in self._available_glossaries:
            self._glossary_combo.addItem(f"{gset.name} ({gset.enabled_entry_count} 条启用)", gset.glossary_id)
        self._glossary_combo.setEnabled(self._scope_combo.isEnabled())
        self._glossary_combo.currentIndexChanged.connect(self._on_glossary_combo_changed)
        bind_row.addWidget(self._glossary_combo, 1)
        gb_layout.addLayout(bind_row)

        self._bound_summary_label = QLabel("", glossary_box)
        self._bound_summary_label.setObjectName("SubtitleHotwordsHint")
        self._bound_summary_label.setWordWrap(True)
        gb_layout.addWidget(self._bound_summary_label)

        root.addWidget(glossary_box)

        manual_lbl = QLabel("手动补充热词（与绑定术语集自动合并去重）", self)
        manual_lbl.setObjectName("SubtitleHotwordsSectionLabel")
        root.addWidget(manual_lbl)

        self._editor = QPlainTextEdit(self)
        self._editor.setObjectName("SubtitleHotwordsEdit")
        self._editor.setPlaceholderText("例如：作品名、角色名、声优名与昵称（支持与上方术语集叠加使用）")
        self._editor.setAccessibleName("识别热词输入框")
        self._editor.setPlainText(normalize_session_asr_prompt(initial_prompt))
        self._editor.textChanged.connect(self._refresh_char_count)
        root.addWidget(self._editor, 1)

        meta_row = QHBoxLayout()
        meta_row.setContentsMargins(0, 0, 0, 0)
        meta_row.setSpacing(8)
        self._count_label = QLabel("", self)
        self._count_label.setObjectName("SubtitleHotwordsCount")
        meta_row.addWidget(self._count_label)
        meta_row.addStretch(1)
        root.addLayout(meta_row)

        footer = QHBoxLayout()
        footer.setContentsMargins(0, 4, 0, 0)
        footer.setSpacing(8)

        self._clear_btn = QPushButton("清空", self)
        self._clear_btn.setObjectName("SubtitleHotwordsGhostBtn")
        self._clear_btn.setAutoDefault(False)
        self._clear_btn.setDefault(False)
        self._clear_btn.setMinimumSize(64, 32)
        self._clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._clear_btn.setAccessibleName("清空本次识别热词")
        self._clear_btn.setToolTip("清空输入框中的所有手动补充热词")
        self._clear_btn.clicked.connect(self._editor.clear)
        footer.addWidget(self._clear_btn)

        footer.addStretch(1)

        self._cancel_btn = QPushButton("取消", self)
        self._cancel_btn.setObjectName("SubtitleHotwordsGhostBtn")
        self._cancel_btn.setAutoDefault(False)
        self._cancel_btn.setDefault(False)
        self._cancel_btn.setMinimumSize(64, 32)
        self._cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._cancel_btn.setAccessibleName("取消编辑热词")
        self._cancel_btn.setToolTip("放弃未保存的热词修改并关闭窗口")
        self._cancel_btn.clicked.connect(self.reject)
        footer.addWidget(self._cancel_btn)

        self._apply_btn = QPushButton("应用", self)
        self._apply_btn.setObjectName("SubtitleHotwordsPrimaryBtn")
        self._apply_btn.setAutoDefault(True)
        self._apply_btn.setDefault(True)
        self._apply_btn.setMinimumSize(72, 32)
        self._apply_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._apply_btn.setAccessibleName("应用本次识别热词与术语集绑定")
        self._apply_btn.setToolTip("保存术语集绑定与手动热词并在提交离线转写时生效")
        self._apply_btn.clicked.connect(self.accept)
        footer.addWidget(self._apply_btn)

        root.addLayout(footer)
        self.setStyleSheet(_compile_hotwords_dialog_qss(self._theme))
        self._sync_glossary_selection_for_scope()
        self._refresh_char_count()

    @property
    def editor(self) -> QPlainTextEdit:
        return self._editor

    @property
    def engine_note_label(self) -> QLabel:
        return self._engine_note_label

    @property
    def count_label(self) -> QLabel:
        return self._count_label

    @property
    def clear_button(self) -> QPushButton:
        return self._clear_btn

    @property
    def cancel_button(self) -> QPushButton:
        return self._cancel_btn

    @property
    def apply_button(self) -> QPushButton:
        return self._apply_btn

    @property
    def scope_combo(self) -> QComboBox:
        return self._scope_combo

    @property
    def glossary_combo(self) -> QComboBox:
        return self._glossary_combo

    @property
    def open_glossary_hub_button(self) -> QPushButton:
        return self._open_glossary_hub_btn

    @property
    def bound_summary_label(self) -> QLabel:
        return self._bound_summary_label

    @property
    def binding_modified(self) -> bool:
        return bool(self._dirty_scopes)

    def modified_bindings(self) -> dict[GlossaryScopeKind, str | None]:
        """Return `{scope_kind: glossary_id | None}` for every scope whose binding was changed."""
        result: dict[GlossaryScopeKind, str | None] = {}
        for scope in ("media", "root"):
            if scope in self._dirty_scopes:
                result[scope] = self._pending_by_scope[scope]
        return result

    @property
    def open_glossary_hub_requested(self) -> bool:
        return self._open_glossary_hub_requested

    def selected_binding_scope(self) -> GlossaryScopeKind:
        raw = self._scope_combo.currentData()
        return "root" if raw == "root" else "media"

    def selected_glossary_id(self) -> str | None:
        raw = self._glossary_combo.currentData()
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        return None

    def prompt_text(self) -> str:
        return normalize_session_asr_prompt(self._editor.toPlainText())

    def _on_open_glossary_hub_clicked(self) -> None:
        self._open_glossary_hub_requested = True
        self.reject()

    def _on_scope_combo_changed(self, _index: int) -> None:
        self._sync_glossary_selection_for_scope()

    def _on_glossary_combo_changed(self, _index: int) -> None:
        if self._syncing_glossary_ui:
            return
        scope = self.selected_binding_scope()
        chosen = self.selected_glossary_id()
        self._pending_by_scope[scope] = chosen
        if chosen != self._initial_by_scope[scope]:
            self._dirty_scopes.add(scope)
        else:
            self._dirty_scopes.discard(scope)
        self._refresh_bound_summary()

    def _sync_glossary_selection_for_scope(self) -> None:
        self._syncing_glossary_ui = True
        try:
            scope = self.selected_binding_scope()
            target_id = self._pending_by_scope.get(scope) or ""
            idx = self._glossary_combo.findData(target_id)
            self._glossary_combo.setCurrentIndex(idx if idx >= 0 else 0)
        finally:
            self._syncing_glossary_ui = False
        self._refresh_bound_summary()

    def _refresh_bound_summary(self) -> None:
        if not self._available_glossaries:
            self._bound_summary_label.setText("尚未创建术语集；点击右上角「管理术语库...」可从 Bangumi 一键提取。")
            return
        name_map = {g.glossary_id: g.name for g in self._available_glossaries}
        parts: list[str] = []
        media_gid = self._pending_by_scope.get("media")
        if media_gid:
            parts.append(f"单文件已绑定：{name_map.get(media_gid, media_gid)}")
        root_gid = self._pending_by_scope.get("root")
        if root_gid:
            parts.append(f"目录已绑定：{name_map.get(root_gid, root_gid)}")
        if parts:
            self._bound_summary_label.setText(" · ".join(parts))
        else:
            self._bound_summary_label.setText("当前未绑定术语集；选择后将在提交离线识别时自动注入启用的专有名词。")

    def _refresh_char_count(self) -> None:
        raw_len = len(self._editor.toPlainText().strip())
        if raw_len > MAX_ASR_PROMPT_CHARS:
            self._count_label.setText(f"{raw_len} / {MAX_ASR_PROMPT_CHARS} 字（保存时将自动截断至上限）")
        else:
            self._count_label.setText(f"{raw_len} / {MAX_ASR_PROMPT_CHARS} 字")


def compact_asr_model_label(display_name: str, *, model_id: str = "") -> str:
    """Return a concise bottom-bar display label for `display_name` (full name stays in tooltip)."""
    cleaned_id = model_id.strip().lower()
    if cleaned_id in _COMPACT_ASR_LABEL_BY_ID:
        return _COMPACT_ASR_LABEL_BY_ID[cleaned_id]
    cleaned = display_name.strip()
    lower = cleaned.lower()
    for prefix, compact in _COMPACT_ASR_LABEL_BY_PREFIX:
        if lower.startswith(prefix):
            return compact
    return cleaned


class _CompactToolButton(QToolButton):
    """Text-only `QToolButton` whose `sizeHint()` matches text + padding without hidden menu-arrow bloat."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        if text:
            self.setText(text)

    def sizeHint(self) -> QSize:
        text_w = self.fontMetrics().horizontalAdvance(self.text()) if self.text() else 0
        width = max(40, text_w + 16)
        height = max(32, super().sizeHint().height())
        return QSize(width, height)

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()


class _ElidedLabel(QLabel):
    """Single-line label that shrinks cleanly to 0px and right-elides text without pushing siblings."""

    def __init__(self, text: str = "", *, max_width: int = 120, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._full_text = text
        self.setMinimumWidth(0)
        self.setMaximumWidth(max_width)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

    def full_text(self) -> str:
        return self._full_text

    def set_full_text(self, text: str) -> None:
        self._full_text = text
        self._update_elided_text()
        self.updateGeometry()

    def setText(self, text: str) -> None:
        self.set_full_text(text)

    def minimumSizeHint(self) -> QSize:
        return QSize(0, super().minimumSizeHint().height())

    def sizeHint(self) -> QSize:
        base = super().sizeHint()
        if not self._full_text:
            return QSize(0, base.height())
        margins = self.contentsMargins()
        text_w = self.fontMetrics().horizontalAdvance(self._full_text)
        preferred_w = min(self.maximumWidth(), text_w + margins.left() + margins.right() + 12)
        return QSize(max(0, preferred_w), base.height())

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._update_elided_text()

    def _update_elided_text(self) -> None:
        if not self._full_text:
            super().setText("")
            return
        if self.width() <= 0:
            super().setText(self._full_text)
            return
        avail = max(0, self.contentsRect().width())
        if avail <= 4:
            super().setText("")
            return
        elided = self.fontMetrics().elidedText(self._full_text, Qt.TextElideMode.ElideRight, avail)
        super().setText(elided)


class _ClickableTimelineSlider(QSlider):
    """Horizontal timeline slider supporting direct click-to-seek anywhere along the groove."""

    seek_requested = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(Qt.Orientation.Horizontal, parent)
        self.setObjectName("SubtitleTimelineSlider")
        self.setMinimum(0)
        self.setMaximum(0)
        self.setSingleStep(1_000)
        self.setPageStep(5_000)
        self.setMinimumHeight(24)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.maximum() > self.minimum():
            opt = QStyleOptionSlider()
            self.initStyleOption(opt)
            groove = self.style().subControlRect(
                QStyle.ComplexControl.CC_Slider,
                opt,
                QStyle.SubControl.SC_SliderGroove,
                self,
            )
            if groove.width() > 0:
                click_x = int(event.position().x())
                ratio = max(0.0, min(1.0, (click_x - groove.x()) / float(groove.width())))
                val = int(round(self.minimum() + ratio * (self.maximum() - self.minimum())))
                self.setValue(val)
                self.seek_requested.emit(val)
                event.accept()
                return
        super().mousePressEvent(event)


class SubtitleControlBar(QFrame):
    """Per-module bottom playback & AI transcription command bar (`>=32x32` accessible hit targets)."""

    play_pause_clicked = Signal()
    prev_segment_clicked = Signal()
    next_segment_clicked = Signal()
    step_ms_clicked = Signal(int)
    seek_ms_requested = Signal(int)
    speed_changed = Signal(float)
    volume_changed = Signal(int)
    mute_toggled = Signal(bool)
    transcribe_clicked = Signal()
    cancel_transcribe_clicked = Signal()
    export_srt_requested = Signal()
    export_txt_requested = Signal(bool)  # include_timestamps
    open_module_requested = Signal(str)
    asr_language_changed = Signal(str)
    asr_prompt_changed = Signal(str)
    glossary_binding_changed = Signal(str, object)  # (scope_kind, glossary_id | None)

    def __init__(
        self,
        *,
        theme: WieldTheme,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("SubtitleControlBar")
        self.setFixedHeight(CONTROL_BAR_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        self._theme = theme
        self._is_playing = False
        self._is_muted = False
        self._is_transcribing = False
        self._is_scrubbing = False
        self._duration_ms = 0
        self._asr_language = "zh"
        self._asr_prompt = ""
        self._available_glossaries: list[GlossarySet] = []
        self._media_bound_glossary_ids: list[str] = []
        self._root_bound_glossary_ids: list[str] = []
        self._bound_glossary_names: list[str] = []
        self._bound_glossary_prompt = ""
        self._has_current_media = False
        self._has_current_root = False
        self._current_media_label = ""
        self._current_root_label = ""
        self._active_engine_key = ""
        self._active_model_id = ""
        self._active_engine_label = ""

        self._build_ui()
        self._wire_signals()
        self._refresh_hotwords_button_visual()

    @property
    def play_pause_button(self) -> WieldIconButton:
        return self._play_pause_btn

    @property
    def prev_segment_button(self) -> QPushButton:
        return self._prev_seg_btn

    @property
    def next_segment_button(self) -> QPushButton:
        return self._next_seg_btn

    @property
    def back_5s_button(self) -> QPushButton:
        return self._back_5s_btn

    @property
    def forward_5s_button(self) -> QPushButton:
        return self._fwd_5s_btn

    @property
    def timeline_slider(self) -> QSlider:
        return self._timeline_slider

    @property
    def time_label(self) -> QLabel:
        return self._time_label

    @property
    def speed_combo(self) -> QComboBox:
        return self._speed_combo

    @property
    def mute_button(self) -> QPushButton:
        return self._mute_btn

    @property
    def volume_slider(self) -> QSlider:
        return self._volume_slider

    @property
    def transcribe_button(self) -> QPushButton:
        return self._transcribe_btn

    @property
    def missing_deps_button(self) -> QPushButton:
        return self._missing_deps_btn

    @property
    def asr_model_label(self) -> _ElidedLabel:
        return self._asr_model_label

    @property
    def language_combo(self) -> QComboBox:
        return self._language_combo

    @property
    def hotwords_button(self) -> QPushButton:
        return self._hotwords_btn

    @property
    def export_button(self) -> QToolButton:
        return self._export_btn

    @property
    def transport_row_widgets(self) -> tuple[QWidget, ...]:
        """Return ordered widgets placed on playback transport row (row 2)."""
        return self._transport_row_widgets

    @property
    def asr_row_widgets(self) -> tuple[QWidget, ...]:
        """Return ordered widgets placed on AI ASR & export row (row 3)."""
        return self._asr_row_widgets

    @property
    def row2_widgets(self) -> tuple[QWidget, ...]:
        """Return all ordered control widgets across transport & ASR rows (for geometry/overlap checks)."""
        return self._row2_widgets

    def _make_transport_btn(self, text: str, accessible_name: str, tooltip: str) -> QPushButton:
        btn = QPushButton(text, self)
        btn.setObjectName("SubtitleTransportButton")
        apply_button_variant(btn, "ghost", size="sm")
        btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        btn.setMinimumSize(32, 32)
        btn.setAccessibleName(accessible_name)
        btn.setAccessibleDescription(tooltip)
        btn.setToolTip(tooltip)
        return btn

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 6, 8, 8)
        outer.setSpacing(4)

        # ---- Row 1: Seekable Timeline Slider + Monospace `00:00:00 / 00:00:00` ----
        row1 = QHBoxLayout()
        row1.setContentsMargins(0, 0, 0, 0)
        row1.setSpacing(8)

        self._timeline_slider = _ClickableTimelineSlider(self)
        self._timeline_slider.setMinimumHeight(22)
        self._timeline_slider.setAccessibleName("播放进度条")
        self._timeline_slider.setToolTip("拖拽或点击跳转到指定时间位置")
        row1.addWidget(self._timeline_slider, 1)

        self._time_label = QLabel("00:00:00 / 00:00:00", self)
        self._time_label.setObjectName("WieldMonoText")
        self._time_label.setAccessibleName("当前播放时间与总时长")
        self._time_label.setMinimumWidth(140)
        self._time_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        row1.addWidget(self._time_label, 0)

        outer.addLayout(row1)

        # ---- Row 2: Playback Transport, Speed & Volume (compact, narrow-safe at 960x640) ----
        row2 = QHBoxLayout()
        row2.setContentsMargins(0, 0, 0, 0)
        row2.setSpacing(2)

        self._prev_seg_btn = self._make_transport_btn("上一句", "上一句字幕", "跳转到上一句字幕 (↑)")
        self._prev_seg_btn.setFixedWidth(44)
        self._back_5s_btn = self._make_transport_btn("-5s", "快退 5 秒", "快退 5 秒 (←)")
        self._back_5s_btn.setFixedWidth(34)
        self._play_pause_btn = WieldIconButton(
            "play",
            theme=self._theme,
            accessible_name="播放 / 暂停",
            tooltip="播放 / 暂停 (Space)",
            icon_size=16,
            min_hit_size=32,
            variant="tonal",
            parent=self,
        )
        self._play_pause_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._fwd_5s_btn = self._make_transport_btn("+5s", "快进 5 秒", "快进 5 秒 (→)")
        self._fwd_5s_btn.setFixedWidth(34)
        self._next_seg_btn = self._make_transport_btn("下一句", "下一句字幕", "跳转到下一句字幕 (↓)")
        self._next_seg_btn.setFixedWidth(44)

        row2.addWidget(self._prev_seg_btn)
        row2.addWidget(self._back_5s_btn)
        row2.addWidget(self._play_pause_btn)
        row2.addWidget(self._fwd_5s_btn)
        row2.addWidget(self._next_seg_btn)

        row2.addStretch(1)

        # Playback speed selector (crafted compact trigger)
        self._speed_combo = WieldComboBox(theme=self._theme, parent=self)
        self._speed_combo.setObjectName("SubtitleFlatComboBox")
        self._speed_combo.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._speed_combo.setMinimumHeight(32)
        self._speed_combo.setMaximumWidth(64)
        self._speed_combo.setAccessibleName("播放倍速")
        self._speed_combo.setToolTip("选择播放倍速 ([ 减速 / ] 加速)")
        for preset in SPEED_PRESETS:
            self._speed_combo.addItem(f"{preset:g}x", preset)
        default_idx = SPEED_PRESETS.index(1.0) if 1.0 in SPEED_PRESETS else 0
        self._speed_combo.setCurrentIndex(default_idx)
        row2.addWidget(self._speed_combo)

        # Mute toggle + Volume slider (0-100)
        self._mute_btn = self._make_transport_btn("音", "静音切换", "静音 / 取消静音")
        self._mute_btn.setCheckable(True)
        self._mute_btn.setFixedWidth(32)
        row2.addWidget(self._mute_btn)

        self._volume_slider = QSlider(Qt.Orientation.Horizontal, self)
        self._volume_slider.setObjectName("SubtitleVolumeSlider")
        self._volume_slider.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._volume_slider.setRange(0, 100)
        self._volume_slider.setValue(100)
        self._volume_slider.setFixedWidth(42)
        self._volume_slider.setMinimumHeight(32)
        self._volume_slider.setAccessibleName("播放音量")
        self._volume_slider.setToolTip("调节播放音量 (0-100)")
        row2.addWidget(self._volume_slider)

        outer.addLayout(row2)

        # ---- Row 3: Active ASR Model, Quick Language, Hotwords, Primary AI CTA & Export ----
        row3 = QHBoxLayout()
        row3.setContentsMargins(0, 0, 0, 0)
        row3.setSpacing(2)

        # Quiet borderless active ASR model readout (elides gracefully down to 0px, never shrinks sibling buttons)
        self._asr_model_label = _ElidedLabel("", max_width=136, parent=self)
        self._asr_model_label.setObjectName("SubtitleAsrModelLabel")
        self._asr_model_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._asr_model_label.setAccessibleName("当前离线 ASR 模型")
        self._asr_model_label.setVisible(False)
        row3.addWidget(self._asr_model_label, 1, Qt.AlignmentFlag.AlignVCenter)

        # Compact quick source-language override (`自动` / `中文` / `日语` / `英语`, >=32px hit height)
        self._language_combo = WieldComboBox(theme=self._theme, parent=self)
        self._language_combo.setObjectName("SubtitleFlatComboBox")
        self._language_combo.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._language_combo.setMinimumHeight(32)
        self._language_combo.setMaximumWidth(68)
        self._language_combo.setAccessibleName("源语言快速切换")
        self._language_combo.setToolTip("本次识别源语言（自动 / 中文 / 日语 / 英语；默认跟随全局设置）")
        for lang_code, lang_label in QUICK_ASR_LANGUAGE_OPTIONS:
            self._language_combo.addItem(lang_label, lang_code)
        zh_idx = self._language_combo.findData("zh")
        if zh_idx >= 0:
            self._language_combo.setCurrentIndex(zh_idx)
        row3.addWidget(self._language_combo)

        # Compact hotwords / glossary prompt button opening lightweight modal editor
        self._hotwords_btn = QPushButton("热词", self)
        self._hotwords_btn.setObjectName("SubtitleHotwordsButton")
        apply_button_variant(self._hotwords_btn, "ghost", size="sm")
        self._hotwords_btn.setProperty("active", False)
        self._hotwords_btn.setProperty("promptSkipped", False)
        self._hotwords_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._hotwords_btn.setMinimumHeight(32)
        self._hotwords_btn.setAccessibleName("编辑本次识别热词与术语提示")
        self._hotwords_btn.setAccessibleDescription("打开热词编辑窗口，为支持上下文的离线 ASR 引擎注入专有名词")
        self._hotwords_btn.setToolTip("编辑本次识别热词 / 术语提示（角色名、声优名与专有名词）")
        row3.addWidget(self._hotwords_btn)

        row3.addStretch(1)

        # Missing dependency guidance button (shown only if ffmpeg / ASR model / env missing)
        self._missing_deps_btn = QPushButton("装组件", self)
        self._missing_deps_btn.setObjectName("SubtitleWarnButton")
        self._missing_deps_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._missing_deps_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._missing_deps_btn.setMinimumHeight(32)
        self._missing_deps_btn.setAccessibleName("前往模型与组件中心安装识别依赖")
        self._missing_deps_btn.setToolTip("缺少 FFmpeg、VAD/ASR 模型或隔离环境，点击前往模型与组件中心下载")
        self._missing_deps_btn.setVisible(False)
        row3.addWidget(self._missing_deps_btn)

        # Primary CTA: Start / Cancel AI Subtitle Recognition
        self._transcribe_btn = QPushButton("开始 AI 字幕识别", self)
        self._transcribe_btn.setObjectName("SubtitlePrimaryCta")
        apply_button_variant(self._transcribe_btn, "primary", size="sm")
        self._transcribe_btn.setProperty("transcribing", False)
        self._transcribe_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._transcribe_btn.setMinimumHeight(32)
        self._transcribe_btn.setAccessibleName("开始 AI 字幕识别")
        self._transcribe_btn.setToolTip("调用本地 L1 网关离线识别当前视频字幕并实时推送时间轴")
        row3.addWidget(self._transcribe_btn)

        # Export button menu (SRT / TXT)
        self._export_btn = _CompactToolButton("导出", self)
        self._export_btn.setObjectName("SubtitleExportButton")
        apply_button_variant(self._export_btn, "ghost", size="sm")
        self._export_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._export_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._export_btn.setMinimumHeight(32)
        self._export_btn.setAccessibleName("导出字幕")
        self._export_btn.setToolTip("将当前视频字幕导出为 SRT 或 TXT 文件")

        self._export_menu = QMenu(self._export_btn)
        self._action_export_srt = QAction("导出 SRT", self._export_menu)
        self._action_export_txt = QAction("导出 TXT", self._export_menu)
        self._action_export_txt_ts = QAction("导出 TXT（含时间戳）", self._export_menu)
        self._export_menu.addAction(self._action_export_srt)
        self._export_menu.addAction(self._action_export_txt)
        self._export_menu.addAction(self._action_export_txt_ts)
        self._export_btn.setMenu(self._export_menu)
        row3.addWidget(self._export_btn)

        self._transport_row_widgets: tuple[QWidget, ...] = (
            self._prev_seg_btn,
            self._back_5s_btn,
            self._play_pause_btn,
            self._fwd_5s_btn,
            self._next_seg_btn,
            self._speed_combo,
            self._mute_btn,
            self._volume_slider,
        )
        self._asr_row_widgets: tuple[QWidget, ...] = (
            self._asr_model_label,
            self._language_combo,
            self._hotwords_btn,
            self._missing_deps_btn,
            self._transcribe_btn,
            self._export_btn,
        )
        self._row2_widgets: tuple[QWidget, ...] = (
            *self._transport_row_widgets,
            *self._asr_row_widgets,
        )

        outer.addLayout(row3)

    def _wire_signals(self) -> None:
        self._play_pause_btn.clicked.connect(self.play_pause_clicked.emit)
        self._prev_seg_btn.clicked.connect(self.prev_segment_clicked.emit)
        self._next_seg_btn.clicked.connect(self.next_segment_clicked.emit)
        self._back_5s_btn.clicked.connect(lambda: self.step_ms_clicked.emit(-5_000))
        self._fwd_5s_btn.clicked.connect(lambda: self.step_ms_clicked.emit(5_000))

        self._timeline_slider.sliderPressed.connect(self._on_slider_pressed)
        self._timeline_slider.sliderMoved.connect(self._on_slider_moved)
        self._timeline_slider.sliderReleased.connect(self._on_slider_released)
        self._timeline_slider.seek_requested.connect(self.seek_ms_requested.emit)

        self._speed_combo.currentIndexChanged.connect(self._on_speed_combo_changed)
        self._mute_btn.toggled.connect(self._on_mute_toggled)
        self._volume_slider.valueChanged.connect(self.volume_changed.emit)
        self._language_combo.currentIndexChanged.connect(self._on_language_combo_changed)
        self._hotwords_btn.clicked.connect(self.open_hotwords_dialog)
        self._transcribe_btn.clicked.connect(self._on_transcribe_clicked)
        self._missing_deps_btn.clicked.connect(lambda: self.open_module_requested.emit("model_hub"))

        self._action_export_srt.triggered.connect(self.export_srt_requested.emit)
        self._action_export_txt.triggered.connect(lambda: self.export_txt_requested.emit(False))
        self._action_export_txt_ts.triggered.connect(lambda: self.export_txt_requested.emit(True))

    def _on_language_combo_changed(self, index: int) -> None:
        raw = self._language_combo.itemData(index)
        if isinstance(raw, str) and raw.strip():
            self._asr_language = raw.strip().lower()
            self.asr_language_changed.emit(self._asr_language)

    def current_asr_language(self) -> str:
        raw = self._language_combo.currentData()
        if isinstance(raw, str) and raw.strip():
            return raw.strip().lower()
        return self._asr_language

    def current_asr_prompt(self) -> str:
        return self._asr_prompt

    def set_asr_language(self, lang: str) -> None:
        """Synchronize the quick language selector without emitting `asr_language_changed`."""
        cleaned = lang.strip().lower() or "zh"
        self._asr_language = cleaned
        self._language_combo.blockSignals(True)
        try:
            idx = self._language_combo.findData(cleaned)
            if idx < 0:
                base_count = len(QUICK_ASR_LANGUAGE_OPTIONS)
                while self._language_combo.count() > base_count:
                    self._language_combo.removeItem(self._language_combo.count() - 1)
                self._language_combo.addItem(cleaned, cleaned)
                idx = self._language_combo.count() - 1
            self._language_combo.setCurrentIndex(idx)
        finally:
            self._language_combo.blockSignals(False)

    def set_asr_prompt(self, prompt: str) -> None:
        """Synchronize session hotwords text & active badge indicator without re-emitting."""
        self._asr_prompt = normalize_session_asr_prompt(prompt)
        self._refresh_hotwords_button_visual()

    def set_glossary_context(
        self,
        *,
        available_glossaries: Sequence[GlossarySet] = (),
        media_bound_ids: Sequence[str] = (),
        root_bound_ids: Sequence[str] = (),
        effective_glossary_names: Sequence[str] = (),
        bound_prompt: str = "",
        has_current_media: bool = False,
        has_current_root: bool = False,
        current_media_label: str = "",
        current_root_label: str = "",
    ) -> None:
        """Synchronize shared Glossary Hub options and bound-glossary hotword state."""
        self._available_glossaries = list(available_glossaries)
        self._media_bound_glossary_ids = list(media_bound_ids)
        self._root_bound_glossary_ids = list(root_bound_ids)
        self._bound_glossary_names = [str(n) for n in effective_glossary_names if str(n).strip()]
        self._bound_glossary_prompt = normalize_session_asr_prompt(bound_prompt)
        self._has_current_media = bool(has_current_media)
        self._has_current_root = bool(has_current_root)
        self._current_media_label = current_media_label.strip()
        self._current_root_label = current_root_label.strip()
        self._refresh_hotwords_button_visual()

    def build_hotwords_dialog(self, parent: QWidget | None = None) -> AsrHotwordsDialog:
        """Build a themed `AsrHotwordsDialog` bound to current prompt, glossaries, and active ASR engine."""
        return AsrHotwordsDialog(
            theme=self._theme,
            initial_prompt=self._asr_prompt,
            active_engine_key=self._active_engine_key,
            active_model_id=self._active_model_id,
            active_engine_label=self._active_engine_label,
            available_glossaries=self._available_glossaries,
            media_bound_glossary_ids=self._media_bound_glossary_ids,
            root_bound_glossary_ids=self._root_bound_glossary_ids,
            has_current_media=self._has_current_media,
            has_current_root=self._has_current_root,
            current_media_label=self._current_media_label,
            current_root_label=self._current_root_label,
            parent=parent if parent is not None else self,
        )

    def open_hotwords_dialog(self) -> bool:
        """Open lightweight modal dialog to bind glossaries & edit session ASR hotwords."""
        dlg = self.build_hotwords_dialog(self)
        code = dlg.exec()
        if dlg.open_glossary_hub_requested:
            self.open_module_requested.emit("glossary_hub")
            return False
        if code != int(QDialog.DialogCode.Accepted):
            return False
        if dlg.scope_combo.isEnabled():
            for scope_kind, glossary_id in dlg.modified_bindings().items():
                self.glossary_binding_changed.emit(scope_kind, glossary_id)
        updated = dlg.prompt_text()
        self.set_asr_prompt(updated)
        self.asr_prompt_changed.emit(updated)
        return True

    def _refresh_hotwords_button_visual(self) -> None:
        has_manual = bool(self._asr_prompt)
        has_bound = bool(self._bound_glossary_prompt or self._bound_glossary_names)
        has_prompt = has_manual or has_bound
        is_whisper_torch = _is_whisper_torch_active(
            self._active_engine_key,
            self._active_model_id,
            self._active_engine_label,
        )
        is_prompt_capable = _is_prompt_capable_active(
            self._active_engine_key,
            self._active_model_id,
            self._active_engine_label,
        )
        has_known_engine = bool(self._active_engine_key or self._active_model_id or self._active_engine_label)
        is_prompt_skipped = is_whisper_torch or (has_known_engine and not is_prompt_capable)

        self._hotwords_btn.setText("热词•" if has_prompt else "热词")
        self._hotwords_btn.setProperty("active", has_prompt)
        self._hotwords_btn.setProperty("promptSkipped", is_prompt_skipped)
        apply_button_variant(
            self._hotwords_btn,
            "tonal" if (has_prompt and not is_prompt_skipped) else "ghost",
            size="sm",
        )

        tip_lines: list[str] = []
        if self._bound_glossary_names:
            tip_lines.append(f"已绑定术语集：{'、'.join(self._bound_glossary_names)}")
        if has_manual:
            preview = self._asr_prompt.replace("\n", " ")
            if len(preview) > 48:
                preview = preview[:48] + "…"
            tip_lines.append(f"已设置本次识别热词（{len(self._asr_prompt)} 字）：{preview}")
        if has_prompt:
            total_len = len(self._asr_prompt) + len(self._bound_glossary_prompt)
            self._hotwords_btn.setAccessibleName(f"本次识别热词或术语集已生效（约 {total_len} 字），点击编辑")
        else:
            tip_lines.append("编辑本次识别热词 / 绑定术语集（角色名、声优名与专有名词）")
            self._hotwords_btn.setAccessibleName("编辑本次识别热词与术语提示")

        if is_whisper_torch:
            tip_lines.append("提示：当前引擎为 Anime-Whisper，为防幻觉转写时将自动跳过热词提示。")
        elif is_prompt_skipped:
            eng_name = self._active_engine_label or self._active_engine_key or "当前引擎"
            tip_lines.append(f"提示：{eng_name} 暂不支持热词提示，转写时将自动跳过；切换至 Qwen3-ASR-1.7B 后生效。")
        self._hotwords_btn.setToolTip("\n".join(tip_lines))
        repolish_widget(self._hotwords_btn)
        self._hotwords_btn.updateGeometry()

    def _on_slider_pressed(self) -> None:
        self._is_scrubbing = True

    def _on_slider_moved(self, value: int) -> None:
        self._time_label.setText(f"{format_time_hms(value)} / {format_time_hms(self._duration_ms)}")

    def _on_slider_released(self) -> None:
        self._is_scrubbing = False
        self.seek_ms_requested.emit(self._timeline_slider.value())

    def _on_speed_combo_changed(self, index: int) -> None:
        val = self._speed_combo.itemData(index)
        if isinstance(val, int | float):
            self.speed_changed.emit(float(val))

    def _on_mute_toggled(self, checked: bool) -> None:
        self._is_muted = bool(checked)
        self._mute_btn.setText("静" if self._is_muted else "音")
        self._mute_btn.setAccessibleName("取消静音" if self._is_muted else "静音")
        self.mute_toggled.emit(self._is_muted)

    def _on_transcribe_clicked(self) -> None:
        if self._is_transcribing:
            self.cancel_transcribe_clicked.emit()
        else:
            self.transcribe_clicked.emit()

    def update_playback(self, snapshot: PlaybackSnapshot) -> None:
        """Synchronize transport icons, timeline slider, monospace readout, speed, and volume."""
        playing = snapshot.state == PlaybackState.PLAYING
        if playing != self._is_playing:
            self._is_playing = playing
            self._play_pause_btn.set_icon_name("pause" if playing else "play")
            self._play_pause_btn.setAccessibleName("暂停播放" if playing else "开始播放")

        self._duration_ms = max(0, int(snapshot.duration_ms))
        pos_ms = max(0, int(snapshot.position_ms))
        if not self._is_scrubbing:
            self._timeline_slider.blockSignals(True)
            self._timeline_slider.setMaximum(max(0, self._duration_ms))
            self._timeline_slider.setValue(min(pos_ms, self._duration_ms) if self._duration_ms > 0 else 0)
            self._timeline_slider.blockSignals(False)
            self._time_label.setText(f"{format_time_hms(pos_ms)} / {format_time_hms(self._duration_ms)}")

        # Speed sync
        for idx in range(self._speed_combo.count()):
            preset = self._speed_combo.itemData(idx)
            if isinstance(preset, int | float) and abs(float(preset) - snapshot.speed) < 1e-3:
                if self._speed_combo.currentIndex() != idx:
                    self._speed_combo.blockSignals(True)
                    self._speed_combo.setCurrentIndex(idx)
                    self._speed_combo.blockSignals(False)
                break

        # Mute & volume sync
        if snapshot.muted != self._is_muted:
            self._is_muted = snapshot.muted
            self._mute_btn.blockSignals(True)
            self._mute_btn.setChecked(snapshot.muted)
            self._mute_btn.setText("静" if snapshot.muted else "音")
            self._mute_btn.blockSignals(False)

        vol_clamped = max(0, min(100, int(round(snapshot.volume))))
        if self._volume_slider.value() != vol_clamped:
            self._volume_slider.blockSignals(True)
            self._volume_slider.setValue(vol_clamped)
            self._volume_slider.blockSignals(False)

    def update_asr_state(self, state: AsrStateSnapshot) -> None:
        """Toggle primary CTA between `开始 AI 字幕识别` and `取消识别`."""
        self._is_transcribing = bool(state.active)
        self._transcribe_btn.setText("取消识别" if self._is_transcribing else "开始 AI 字幕识别")
        self._transcribe_btn.setAccessibleName("取消当前 AI 字幕识别" if self._is_transcribing else "开始 AI 字幕识别")
        self._transcribe_btn.setProperty("transcribing", self._is_transcribing)
        repolish_widget(self._transcribe_btn)
        self._transcribe_btn.updateGeometry()

    def set_readiness(
        self,
        readiness: DependencyReadiness,
        *,
        allow_injected_gateway: bool = False,
        active_model_label: str = "",
        active_engine_label: str = "",
        active_model_id: str = "",
        active_engine_key: str = "",
    ) -> None:
        show_missing = (not allow_injected_gateway) and (not readiness.is_asr_ready)
        self._missing_deps_btn.setVisible(show_missing)
        if show_missing:
            if readiness.asr_readiness_hint:
                self._missing_deps_btn.setToolTip(readiness.asr_readiness_hint)
            else:
                missing_str = "、".join(format_missing_asr_dependency_zh(item) for item in readiness.missing_for_asr)
                self._missing_deps_btn.setToolTip(f"缺少识别依赖：{missing_str}；点击前往模型与组件中心安装")

        model_name = (readiness.active_asr_display_name or active_model_label).strip()
        engine_name = (readiness.active_asr_engine or active_engine_label).strip()
        model_id = (readiness.active_asr_model_id or active_model_id).strip()
        self._active_engine_key = active_engine_key.strip()
        self._active_model_id = model_id
        self._active_engine_label = engine_name

        if model_name:
            compact = compact_asr_model_label(model_name, model_id=model_id)
            self._asr_model_label.set_full_text(compact)
            self._asr_model_label.setVisible(True)
            status_note = "已就绪" if readiness.is_asr_ready else "未就绪（可在模型中心下载）"
            tip_lines = [f"当前默认离线 ASR 模型：{model_name}"]
            if engine_name:
                tip_lines.append(f"引擎：{engine_name}")
            if model_id:
                tip_lines.append(f"标识：{model_id}")
            tip_lines.append(f"状态：{status_note}")
            self._asr_model_label.setToolTip("\n".join(tip_lines))
            self._asr_model_label.setAccessibleName(f"当前离线 ASR 模型：{model_name}")
            self._transcribe_btn.setToolTip(
                f"使用 {model_name}" + (f" ({engine_name})" if engine_name else "") + " 调用本地 L1 网关离线识别字幕"
            )
        else:
            self._asr_model_label.set_full_text("")
            self._asr_model_label.setVisible(False)
        self._refresh_hotwords_button_visual()


__all__ = [
    "CONTROL_BAR_HEIGHT",
    "AsrHotwordsDialog",
    "SubtitleControlBar",
    "compact_asr_model_label",
]
