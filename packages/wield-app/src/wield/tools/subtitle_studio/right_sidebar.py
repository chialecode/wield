"""Right Sidebar for Subtitle Studio: ASR controls, single-line notice strip, timeline & FTS5 search."""

from __future__ import annotations

from collections.abc import Sequence
import contextlib
from enum import IntEnum
import os

from PySide6.QtCore import (
    QAbstractListModel,
    QEasingCurve,
    QEvent,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    QPoint,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QKeyEvent,
    QPainter,
    QResizeEvent,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from wield.sdk.glossary_types import GlossarySet
from wield.sdk.llm_types import (
    VALID_SUBTITLE_DISPLAY_MODES,
    VALID_SUBTITLE_TRANSLATION_MODES,
    SubtitleDisplayMode,
    SubtitleTranslationMode,
)
from wield.sdk.media_types import SubtitleSearchHit, TranscriptSegment
from wield.tools.subtitle_studio.control_bar import (
    AsrHotwordsDialog,
    _CompactToolButton,
    _ElidedLabel,
    _is_prompt_capable_active,
    _is_whisper_torch_active,
    compact_asr_model_label,
)
from wield.tools.subtitle_studio.controller import (
    QUICK_ASR_LANGUAGE_OPTIONS,
    AsrStateSnapshot,
    DependencyReadiness,
    format_missing_asr_dependency_zh,
    format_time_hms,
    normalize_session_asr_prompt,
)
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.widgets import (
    WieldComboBox,
    apply_button_variant,
    parse_token_color,
    repolish_widget,
)

CROSS_SEARCH_DEBOUNCE_MS = 200
SUBTITLE_ROW_MIN_HEIGHT = 58
SEARCH_HIT_ROW_HEIGHT = 78

DISPLAY_MODE_OPTIONS: tuple[tuple[SubtitleDisplayMode, str], ...] = (
    ("bilingual_tgt_top", "上中下日"),
    ("bilingual_src_top", "上日下中"),
    ("original", "原字幕"),
    ("translation_only", "仅译文"),
)

TRANSLATION_MODE_OPTIONS: tuple[tuple[SubtitleTranslationMode, str, str], ...] = (
    ("polish_and_translate", "两阶段：润色 + 翻译", "润色翻译"),
    ("polish_only", "仅原文润色", "润色原文"),
    ("translate_only", "直接翻译", "直接翻译"),
)


def resolve_segment_card_lines(seg: TranscriptSegment, mode: SubtitleDisplayMode) -> tuple[str, str, bool]:
    """Resolve `(primary_text, secondary_text, has_polish)` for a timeline row under `mode`."""
    source = seg.effective_source_text
    translated = seg.translated_text.strip()
    if mode == "original":
        return source, "", seg.has_polish
    if mode == "translation_only":
        if translated:
            return translated, "", False
        return source, "", seg.has_polish
    if mode == "bilingual_src_top":
        if translated:
            return source, translated, seg.has_polish
        return source, "", seg.has_polish
    # Default: `bilingual_tgt_top`
    if translated:
        return translated, source, seg.has_polish
    return source, "", seg.has_polish


def format_search_hit_snippets(hit: SubtitleSearchHit) -> tuple[str, str]:
    """Return `(primary_snippet, secondary_snippet)` for a bilingual cross-recording FTS5 search hit."""
    translated = hit.translated_text.strip()
    polished = hit.polished_text.strip()
    raw = hit.text.strip()
    if translated:
        return translated, polished or raw
    if polished and polished != raw:
        return polished, raw
    return raw, ""


def _compile_segment_edit_dialog_qss(theme: WieldTheme) -> str:
    t = theme.tokens
    return f"""
QDialog#SubtitleSegmentEditDialog {{
    background-color: {t.surface_canvas};
    color: {t.text_primary};
}}
QLabel#SubtitleEditTitle {{
    font-size: 15px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#SubtitleEditLabel {{
    font-size: 12px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#SubtitleEditRawBox {{
    font-size: 12px;
    color: {t.text_secondary};
    background-color: {t.surface_card};
    border: 1px solid {t.border_hairline};
    border-radius: 10px;
    padding: 8px 12px;
}}
QPlainTextEdit#SubtitleEditField {{
    background-color: {t.surface_input};
    color: {t.text_primary};
    border: 1px solid {t.border_hairline};
    border-radius: 10px;
    padding: 8px 10px;
    font-size: 13px;
}}
QPlainTextEdit#SubtitleEditField:hover {{
    background-color: {t.surface_input_hover};
    border-color: {t.border_control};
}}
QPlainTextEdit#SubtitleEditField:focus {{
    background-color: {t.surface_input_focus};
    border: 2px solid {t.accent_primary};
}}
QPushButton#SubtitleEditPrimaryBtn {{
    background-color: {t.accent_cta_bg};
    color: {t.accent_cta_text};
    border: 1px solid {t.accent_cta_bg};
    border-bottom: 1px solid {t.accent_cta_border_bottom};
    border-radius: 8px;
    padding: 6px 15px;
    font-size: 12px;
    font-weight: 600;
}}
QPushButton#SubtitleEditPrimaryBtn:hover {{
    background-color: {t.accent_cta_hover};
    border-color: {t.accent_cta_hover};
}}
QPushButton#SubtitleEditPrimaryBtn:pressed {{
    background-color: {t.accent_cta_pressed};
}}
QPushButton#SubtitleEditGhostBtn {{
    background: transparent;
    color: {t.text_secondary};
    border: 1px solid transparent;
    border-radius: 8px;
    padding: 6px 12px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#SubtitleEditGhostBtn:hover {{
    background-color: {t.surface_hover};
    color: {t.text_primary};
}}
"""


class SubtitleSegmentEditDialog(QDialog):
    """Themed modal dialog for inline editing a segment's polished source and translated Chinese text."""

    def __init__(
        self,
        *,
        segment: TranscriptSegment,
        theme: WieldTheme,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._segment = segment
        self._theme = theme
        self._revert_requested = False

        self.setObjectName("SubtitleSegmentEditDialog")
        self.setWindowTitle(f"编辑字幕 #{segment.index + 1}")
        self.setModal(True)
        self.setMinimumSize(460, 360)
        self.resize(520, 400)

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 16)
        root.setSpacing(10)

        ts_range = f"[{format_time_hms(segment.start_ms)} - {format_time_hms(segment.end_ms)}]"
        title = QLabel(f"编辑字幕 #{segment.index + 1}  {ts_range}", self)
        title.setObjectName("SubtitleEditTitle")
        root.addWidget(title)

        raw_lbl = QLabel("原始 ASR 转写（只读保留）", self)
        raw_lbl.setObjectName("SubtitleEditLabel")
        root.addWidget(raw_lbl)

        self._raw_label = QLabel(segment.text, self)
        self._raw_label.setObjectName("SubtitleEditRawBox")
        self._raw_label.setWordWrap(True)
        self._raw_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        root.addWidget(self._raw_label)

        pol_lbl = QLabel("润色原文（留空则沿用原始转写）", self)
        pol_lbl.setObjectName("SubtitleEditLabel")
        root.addWidget(pol_lbl)

        self._polished_edit = QPlainTextEdit(self)
        self._polished_edit.setObjectName("SubtitleEditField")
        self._polished_edit.setPlainText(segment.effective_source_text)
        self._polished_edit.setFixedHeight(78)
        self._polished_edit.setAccessibleName("润色原文输入框")
        self._polished_edit.setToolTip("编辑当前句的润色原文；不会覆盖底层原始 ASR 转写记录")
        root.addWidget(self._polished_edit)

        trans_lbl = QLabel("中文译文", self)
        trans_lbl.setObjectName("SubtitleEditLabel")
        root.addWidget(trans_lbl)

        self._translated_edit = QPlainTextEdit(self)
        self._translated_edit.setObjectName("SubtitleEditField")
        self._translated_edit.setPlainText(segment.translated_text)
        self._translated_edit.setFixedHeight(78)
        self._translated_edit.setAccessibleName("中文译文输入框")
        self._translated_edit.setToolTip("编辑当前句的中文译文，保存后将同步更新播放器画面字幕与双语全文索引")
        root.addWidget(self._translated_edit)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 4, 0, 0)
        btn_row.setSpacing(8)

        self._revert_btn = QPushButton("恢复原始转写", self)
        self._revert_btn.setObjectName("SubtitleEditGhostBtn")
        self._revert_btn.setMinimumSize(32, 34)
        self._revert_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._revert_btn.setAccessibleName("恢复此句为原始 ASR 转写")
        self._revert_btn.setToolTip("清空此句的润色与译文层，恢复为原始 ASR 转写文本")
        self._revert_btn.setEnabled(segment.has_polish or segment.has_translation)
        self._revert_btn.clicked.connect(self._on_revert_clicked)
        btn_row.addWidget(self._revert_btn, 0)

        btn_row.addStretch(1)

        self._cancel_btn = QPushButton("取消", self)
        self._cancel_btn.setObjectName("SubtitleEditGhostBtn")
        self._cancel_btn.setMinimumSize(32, 34)
        self._cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._cancel_btn.setAccessibleName("取消字幕编辑")
        self._cancel_btn.setToolTip("关闭对话框且不保存修改")
        self._cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(self._cancel_btn, 0)

        self._save_btn = QPushButton("保存修改", self)
        self._save_btn.setObjectName("SubtitleEditPrimaryBtn")
        self._save_btn.setMinimumSize(32, 34)
        self._save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._save_btn.setAccessibleName("保存字幕文本修改")
        self._save_btn.setToolTip("保存润色原文与中文译文至本地数据库")
        self._save_btn.clicked.connect(self.accept)
        btn_row.addWidget(self._save_btn, 0)

        root.addLayout(btn_row)
        self.setStyleSheet(_compile_segment_edit_dialog_qss(self._theme))

    @property
    def revert_requested(self) -> bool:
        return self._revert_requested

    @property
    def polished_edit(self) -> QPlainTextEdit:
        return self._polished_edit

    @property
    def translated_edit(self) -> QPlainTextEdit:
        return self._translated_edit

    def _on_revert_clicked(self) -> None:
        self._revert_requested = True
        self.accept()

    def result_values(self) -> tuple[str | None, str | None]:
        """Return `(polished_text_or_none, translated_text_or_none)` reflecting edits."""
        new_pol = self._polished_edit.toPlainText().strip()
        new_trans = self._translated_edit.toPlainText().strip()
        # Preserve empty polished_text if user did not change raw ASR text.
        if not self._segment.has_polish and new_pol == self._segment.text.strip():
            eff_pol: str | None = None
        else:
            eff_pol = "" if new_pol == self._segment.text.strip() else new_pol
        eff_trans: str | None = new_trans if new_trans != self._segment.translated_text.strip() else None
        return eff_pol, eff_trans


class SubtitleRoles(IntEnum):
    """Custom `Qt.ItemDataRole` keys for `SubtitleListModel`."""

    SEGMENT = int(Qt.ItemDataRole.UserRole) + 1
    TIMESTAMP_TEXT = int(Qt.ItemDataRole.UserRole) + 2
    SUBTITLE_TEXT = int(Qt.ItemDataRole.UserRole) + 3
    RAW_INDEX = int(Qt.ItemDataRole.UserRole) + 4
    IS_ACTIVE = int(Qt.ItemDataRole.UserRole) + 5
    PRIMARY_TEXT = int(Qt.ItemDataRole.UserRole) + 6
    SECONDARY_TEXT = int(Qt.ItemDataRole.UserRole) + 7
    IS_POLISHED = int(Qt.ItemDataRole.UserRole) + 8
    HAS_TRANSLATION = int(Qt.ItemDataRole.UserRole) + 9


class SearchHitRoles(IntEnum):
    """Custom `Qt.ItemDataRole` keys for `SearchHitListModel`."""

    HIT = int(Qt.ItemDataRole.UserRole) + 1
    DISPLAY_NAME = int(Qt.ItemDataRole.UserRole) + 2
    TIMESTAMP_TEXT = int(Qt.ItemDataRole.UserRole) + 3
    SNIPPET_TEXT = int(Qt.ItemDataRole.UserRole) + 4
    SECONDARY_SNIPPET = int(Qt.ItemDataRole.UserRole) + 5


class SubtitleListModel(QAbstractListModel):
    """Virtualized streaming `QAbstractListModel` for thousands of timestamped subtitle segments."""

    def __init__(self, *, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._segments: list[TranscriptSegment] = []
        self._raw_index_by_segment_index: dict[int, int] = {}
        self._visible_indices: list[int] | None = None  # None when unfiltered (direct O(1) mapping)
        self._visible_row_by_raw_index: dict[int, int] | None = None
        self._filter_query: str = ""
        self._active_raw_index: int = -1
        self._display_mode: SubtitleDisplayMode = "bilingual_tgt_top"

    @property
    def display_mode(self) -> SubtitleDisplayMode:
        return self._display_mode

    def set_display_mode(self, mode: SubtitleDisplayMode) -> None:
        if mode == self._display_mode:
            return
        self._display_mode = mode
        rows = self.rowCount()
        if rows > 0:
            self.dataChanged.emit(self.index(0, 0), self.index(rows - 1, 0))
            self.layoutChanged.emit()

    @property
    def total_segment_count(self) -> int:
        return len(self._segments)

    @property
    def active_raw_index(self) -> int:
        return self._active_raw_index

    def all_segments(self) -> tuple[TranscriptSegment, ...]:
        return tuple(self._segments)

    def set_segments(self, segments: Sequence[TranscriptSegment]) -> None:
        self.beginResetModel()
        self._segments = list(segments)
        self._raw_index_by_segment_index = {seg.index: pos for pos, seg in enumerate(self._segments)}
        self._active_raw_index = -1
        self._rebuild_filter_indices_locked()
        self.endResetModel()

    def update_segments_in_place(self, segments: Sequence[TranscriptSegment]) -> None:
        """Update bilingual text layers in place while preserving active row highlight & scroll position."""
        incoming = list(segments)
        same_shape = (
            self._visible_indices is None
            and len(incoming) == len(self._segments)
            and all(a.index == b.index for a, b in zip(self._segments, incoming, strict=False))
        )
        if same_shape:
            self._segments = incoming
            if incoming:
                self.dataChanged.emit(self.index(0, 0), self.index(len(incoming) - 1, 0))
                self.layoutChanged.emit()
            return
        prev_active = self._active_raw_index
        self.beginResetModel()
        self._segments = incoming
        self._raw_index_by_segment_index = {seg.index: pos for pos, seg in enumerate(incoming)}
        self._active_raw_index = prev_active if 0 <= prev_active < len(incoming) else -1
        self._rebuild_filter_indices_locked()
        self.endResetModel()

    def clear(self) -> None:
        self.set_segments(())

    def append_segments(self, segments: Sequence[TranscriptSegment]) -> int:
        """Batch append/update streaming segments using O(1) lookup and one contiguous row insert.

        Returns the number of newly appended tail segments.
        """
        if not segments:
            return 0

        updated_raw_indices: list[int] = []
        updated_seen: set[int] = set()
        new_tail: list[TranscriptSegment] = []
        new_tail_pos_by_index: dict[int, int] = {}

        for seg in segments:
            existing_raw = self._raw_index_by_segment_index.get(seg.index)
            if existing_raw is not None:
                self._segments[existing_raw] = seg
                if existing_raw not in updated_seen:
                    updated_seen.add(existing_raw)
                    updated_raw_indices.append(existing_raw)
                continue
            tail_pos = new_tail_pos_by_index.get(seg.index)
            if tail_pos is not None:
                new_tail[tail_pos] = seg
            else:
                new_tail_pos_by_index[seg.index] = len(new_tail)
                new_tail.append(seg)

        needs_filter_reset = False
        if updated_raw_indices:
            if self._visible_indices is None:
                for raw_idx in updated_raw_indices:
                    idx = self.index(raw_idx, 0)
                    self.dataChanged.emit(idx, idx)
            else:
                for raw_idx in updated_raw_indices:
                    vis_row = self.visible_row_for_raw_index(raw_idx)
                    matches = self._matches_filter(self._segments[raw_idx])
                    if vis_row >= 0 and matches:
                        idx = self.index(vis_row, 0)
                        self.dataChanged.emit(idx, idx)
                    elif (vis_row >= 0 and not matches) or (vis_row < 0 and matches):
                        needs_filter_reset = True

        if needs_filter_reset:
            self.beginResetModel()
            if new_tail:
                base_raw = len(self._segments)
                self._segments.extend(new_tail)
                for offset, seg in enumerate(new_tail):
                    self._raw_index_by_segment_index[seg.index] = base_raw + offset
            self._rebuild_filter_indices_locked()
            self.endResetModel()
            return len(new_tail)

        if not new_tail:
            return 0

        base_raw = len(self._segments)
        if self._visible_indices is None:
            last_row = base_raw + len(new_tail) - 1
            self.beginInsertRows(QModelIndex(), base_raw, last_row)
            self._segments.extend(new_tail)
            for offset, seg in enumerate(new_tail):
                self._raw_index_by_segment_index[seg.index] = base_raw + offset
            self.endInsertRows()
            return len(new_tail)

        self._segments.extend(new_tail)
        matched_raw_indices: list[int] = []
        for offset, seg in enumerate(new_tail):
            raw_idx = base_raw + offset
            self._raw_index_by_segment_index[seg.index] = raw_idx
            if self._matches_filter(seg):
                matched_raw_indices.append(raw_idx)
        if matched_raw_indices:
            first_vis = len(self._visible_indices)
            last_vis = first_vis + len(matched_raw_indices) - 1
            self.beginInsertRows(QModelIndex(), first_vis, last_vis)
            for offset, raw_idx in enumerate(matched_raw_indices):
                self._visible_indices.append(raw_idx)
                if self._visible_row_by_raw_index is not None:
                    self._visible_row_by_raw_index[raw_idx] = first_vis + offset
            self.endInsertRows()
        return len(new_tail)

    def append_segment(self, segment: TranscriptSegment) -> int:
        """Append or update a streaming segment live with O(1) lookup and zero full-list flicker."""
        self.append_segments((segment,))
        return self._raw_index_by_segment_index[segment.index]

    def set_filter_query(self, query: str) -> int:
        cleaned = query.strip().lower()
        if cleaned == self._filter_query:
            return self.rowCount()
        self._filter_query = cleaned
        self._rebuild_with_reset()
        return self.rowCount()

    def _matches_filter(self, segment: TranscriptSegment) -> bool:
        if not self._filter_query:
            return True
        q = self._filter_query
        return (
            q in segment.text.lower()
            or (bool(segment.polished_text) and q in segment.polished_text.lower())
            or (bool(segment.translated_text) and q in segment.translated_text.lower())
            or q in format_time_hms(segment.start_ms)
        )

    def _rebuild_filter_indices_locked(self) -> None:
        if not self._filter_query:
            self._visible_indices = None
            self._visible_row_by_raw_index = None
            return
        self._visible_indices = [idx for idx, seg in enumerate(self._segments) if self._matches_filter(seg)]
        self._visible_row_by_raw_index = {raw_idx: vis_row for vis_row, raw_idx in enumerate(self._visible_indices)}

    def _rebuild_with_reset(self) -> None:
        self.beginResetModel()
        self._rebuild_filter_indices_locked()
        self.endResetModel()

    def raw_index_for_visible_row(self, row: int) -> int:
        if row < 0:
            return -1
        if self._visible_indices is None:
            return row if row < len(self._segments) else -1
        return self._visible_indices[row] if row < len(self._visible_indices) else -1

    def visible_row_for_raw_index(self, raw_index: int) -> int:
        if raw_index < 0 or raw_index >= len(self._segments):
            return -1
        if self._visible_indices is None:
            return raw_index
        if self._visible_row_by_raw_index is not None:
            return self._visible_row_by_raw_index.get(raw_index, -1)
        try:
            return self._visible_indices.index(raw_index)
        except ValueError:
            return -1

    def segment_at_row(self, row: int) -> TranscriptSegment | None:
        raw_idx = self.raw_index_for_visible_row(row)
        if 0 <= raw_idx < len(self._segments):
            return self._segments[raw_idx]
        return None

    def set_active_raw_index(self, raw_index: int) -> int:
        """Update active follow-play highlight row with O(1) targeted `dataChanged` emission."""
        normalized = raw_index if 0 <= raw_index < len(self._segments) else -1
        if normalized == self._active_raw_index:
            return self.visible_row_for_raw_index(normalized)
        old_vis = self.visible_row_for_raw_index(self._active_raw_index)
        self._active_raw_index = normalized
        new_vis = self.visible_row_for_raw_index(normalized)
        if old_vis >= 0:
            old_idx = self.index(old_vis, 0)
            self.dataChanged.emit(old_idx, old_idx, [int(SubtitleRoles.IS_ACTIVE)])
        if new_vis >= 0:
            new_idx = self.index(new_vis, 0)
            self.dataChanged.emit(new_idx, new_idx, [int(SubtitleRoles.IS_ACTIVE)])
        return new_vis

    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:  # noqa: B008
        if parent.isValid():
            return 0
        if self._visible_indices is None:
            return len(self._segments)
        return len(self._visible_indices)

    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = int(Qt.ItemDataRole.DisplayRole)) -> object:
        if not index.isValid():
            return None
        raw_idx = self.raw_index_for_visible_row(index.row())
        if raw_idx < 0 or raw_idx >= len(self._segments):
            return None
        seg = self._segments[raw_idx]
        ts = f"[{format_time_hms(seg.start_ms)}]"
        primary, secondary, is_polished = resolve_segment_card_lines(seg, self._display_mode)
        if role == int(Qt.ItemDataRole.DisplayRole):
            return f"{ts} {primary}" + (f" | {secondary}" if secondary else "")
        if role == int(Qt.ItemDataRole.ToolTipRole):
            lines = [f"[{format_time_hms(seg.start_ms)} - {format_time_hms(seg.end_ms)}]"]
            if seg.translated_text.strip():
                lines.append(f"译文：{seg.translated_text.strip()}")
            if seg.polished_text.strip():
                lines.append(f"润色：{seg.polished_text.strip()}")
            lines.append(f"原文：{seg.text}")
            return "\n".join(lines)
        if role == int(SubtitleRoles.SEGMENT):
            return seg
        if role == int(SubtitleRoles.TIMESTAMP_TEXT):
            return ts
        if role == int(SubtitleRoles.SUBTITLE_TEXT):
            return seg.text
        if role == int(SubtitleRoles.PRIMARY_TEXT):
            return primary
        if role == int(SubtitleRoles.SECONDARY_TEXT):
            return secondary
        if role == int(SubtitleRoles.IS_POLISHED):
            return is_polished
        if role == int(SubtitleRoles.HAS_TRANSLATION):
            return seg.has_translation
        if role == int(SubtitleRoles.RAW_INDEX):
            return raw_idx
        if role == int(SubtitleRoles.IS_ACTIVE):
            return raw_idx == self._active_raw_index
        return None


class SubtitleItemDelegate(QStyledItemDelegate):
    """Fluent delegate drawing monospace `[HH:MM:SS]` + wrapped single/bilingual text via `WieldTheme` tokens."""

    _MAX_CACHE_ENTRIES = 8_192

    def __init__(
        self,
        theme: WieldTheme,
        *,
        view: QListView | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        self._view: QAbstractItemView | None = view
        self._size_cache: dict[tuple[str, str, int], QSize] = {}
        self._cached_font_key: str = ""
        self._cached_fm: QFontMetrics | None = None
        self._cached_sec_fm: QFontMetrics | None = None

    def set_view(self, view: QAbstractItemView | None) -> None:
        self._view = view
        self.invalidate_size_cache()

    def invalidate_size_cache(self) -> None:
        self._size_cache.clear()
        self._cached_font_key = ""
        self._cached_fm = None
        self._cached_sec_fm = None

    def _viewport_width(self, option: QStyleOptionViewItem) -> int:
        view = self._view
        if view is None and isinstance(option.widget, QAbstractItemView):
            view = option.widget
        if view is not None:
            vp = view.viewport()
            if vp is not None:
                vp_w = vp.width()
                if vp_w > 40:
                    return vp_w
        if option.rect.width() > 40:
            return option.rect.width()
        return 0

    def _mono_font(self, base: QFont) -> QFont:
        f = QFont(base)
        f.setFamilies(["Cascadia Code", "Consolas", "monospace"])
        f.setPixelSize(11)
        f.setWeight(QFont.Weight.DemiBold)
        return f

    def _text_font(self, base: QFont, active: bool) -> QFont:
        f = QFont(base)
        f.setPixelSize(13)
        f.setWeight(QFont.Weight.DemiBold if active else QFont.Weight.Normal)
        return f

    def _secondary_font(self, base: QFont) -> QFont:
        f = QFont(base)
        f.setPixelSize(12)
        f.setWeight(QFont.Weight.Normal)
        return f

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> QSize:
        primary_obj = index.data(int(SubtitleRoles.PRIMARY_TEXT))
        primary = (
            str(primary_obj) if primary_obj is not None else str(index.data(int(SubtitleRoles.SUBTITLE_TEXT)) or "")
        )
        secondary = str(index.data(int(SubtitleRoles.SECONDARY_TEXT)) or "")
        vp_w = self._viewport_width(option)
        avail_w = max(140, vp_w - 32) if vp_w > 40 else 260

        font_key = option.font.key()
        if font_key != self._cached_font_key or self._cached_fm is None or self._cached_sec_fm is None:
            self._size_cache.clear()
            self._cached_font_key = font_key
            self._cached_fm = QFontMetrics(self._text_font(option.font, True))
            self._cached_sec_fm = QFontMetrics(self._secondary_font(option.font))

        cache_key = (primary, secondary, avail_w)
        cached = self._size_cache.get(cache_key)
        if cached is not None:
            return QSize(cached)

        bounds = self._cached_fm.boundingRect(QRect(0, 0, avail_w, 10_000), Qt.TextFlag.TextWordWrap, primary)
        body_h = bounds.height()
        if secondary:
            sec_bounds = self._cached_sec_fm.boundingRect(
                QRect(0, 0, avail_w, 10_000), Qt.TextFlag.TextWordWrap, secondary
            )
            body_h += 6 + sec_bounds.height()
        height = max(SUBTITLE_ROW_MIN_HEIGHT, body_h + 44)
        result = QSize(avail_w + 32, height)
        if len(self._size_cache) >= self._MAX_CACHE_ENTRIES:
            self._size_cache.clear()
        self._size_cache[cache_key] = result
        return QSize(result)

    def paint(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex
    ) -> None:
        seg = index.data(int(SubtitleRoles.SEGMENT))
        if not isinstance(seg, TranscriptSegment):
            super().paint(painter, option, index)
            return

        tokens = self._theme.tokens
        is_active = bool(index.data(int(SubtitleRoles.IS_ACTIVE)))
        is_selected = bool(option.state & QStyle.StateFlag.State_Selected)
        is_hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        primary_obj = index.data(int(SubtitleRoles.PRIMARY_TEXT))
        primary = str(primary_obj) if primary_obj is not None else seg.text
        secondary = str(index.data(int(SubtitleRoles.SECONDARY_TEXT)) or "")

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        rect = option.rect
        card_rect = QRectF(rect.x() + 4, rect.y() + 3, max(0, rect.width() - 8), max(0, rect.height() - 6))

        if is_active:
            painter.setPen(parse_token_color(tokens.border_control))
            painter.setBrush(parse_token_color(tokens.surface_card))
            painter.drawRoundedRect(card_rect.adjusted(0.5, 0.5, -0.5, -0.5), 10.0, 10.0)
        elif is_selected:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(parse_token_color(tokens.accent_soft))
            painter.drawRoundedRect(card_rect, 10.0, 10.0)
        elif is_hovered:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(parse_token_color(tokens.surface_hover))
            painter.drawRoundedRect(card_rect, 10.0, 10.0)

        left = int(card_rect.x()) + 12
        right = int(card_rect.right()) - 12
        width = max(40, right - left)

        # Monospace timestamp line + quiet neutral pill bilingual/polish badge on top right
        ts_font = self._mono_font(option.font)
        painter.setFont(ts_font)
        painter.setPen(parse_token_color(tokens.text_primary if is_active else tokens.text_muted))
        ts_rect = QRect(left, int(card_rect.y()) + 7, width, 18)
        ts_prefix = "▶ " if is_active else ""
        painter.drawText(
            ts_rect,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            f"{ts_prefix}[{format_time_hms(seg.start_ms)}]",
        )

        badge_text = ""
        if seg.has_polish and seg.has_translation:
            badge_text = "润色·双语"
        elif seg.has_translation:
            badge_text = "双语"
        elif seg.has_polish:
            badge_text = "润色"
        if badge_text:
            badge_font = QFont(option.font)
            badge_font.setPixelSize(10)
            badge_font.setWeight(QFont.Weight.DemiBold)
            badge_fm = QFontMetrics(badge_font)
            pill_w = badge_fm.horizontalAdvance(badge_text) + 12
            pill_h = 17
            pill_x = right - pill_w
            pill_y = int(card_rect.y()) + 7
            pill_bg = parse_token_color(tokens.accent_soft if seg.has_translation else tokens.surface_subtle)
            pill_fg = parse_token_color(
                tokens.text_primary if (seg.has_translation or is_active) else tokens.text_secondary
            )
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(pill_bg)
            painter.drawRoundedRect(QRectF(float(pill_x), float(pill_y), float(pill_w), float(pill_h)), 8.5, 8.5)
            painter.setFont(badge_font)
            painter.setPen(pill_fg)
            painter.drawText(
                QRect(pill_x, pill_y, pill_w, pill_h),
                Qt.AlignmentFlag.AlignCenter,
                badge_text,
            )

        # Primary subtitle text
        txt_font = self._text_font(option.font, is_active)
        painter.setFont(txt_font)
        painter.setPen(parse_token_color(tokens.text_primary))
        top_text_y = int(card_rect.y()) + 28
        if secondary:
            prim_fm = QFontMetrics(txt_font)
            prim_bounds = prim_fm.boundingRect(QRect(0, 0, width, 10_000), Qt.TextFlag.TextWordWrap, primary)
            prim_h = max(18, prim_bounds.height())
            painter.drawText(
                QRect(left, top_text_y, width, prim_h + 2),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap,
                primary,
            )
            sec_y = top_text_y + prim_h + 6
            sec_h = max(16, int(card_rect.bottom()) - sec_y - 5)
            sec_font = self._secondary_font(option.font)
            painter.setFont(sec_font)
            painter.setPen(parse_token_color(tokens.text_secondary))
            painter.drawText(
                QRect(left, sec_y, width, sec_h),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap,
                secondary,
            )
        else:
            txt_rect = QRect(left, top_text_y, width, max(18, int(card_rect.height()) - 32))
            painter.drawText(
                txt_rect,
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap,
                primary,
            )

        painter.restore()


class SearchHitListModel(QAbstractListModel):
    """Virtualized list model for cross-file Mandarin FTS5 `SubtitleSearchHit` results."""

    def __init__(self, *, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._hits: list[SubtitleSearchHit] = []

    def set_hits(self, hits: Sequence[SubtitleSearchHit]) -> None:
        self.beginResetModel()
        self._hits = list(hits)
        self.endResetModel()

    def hit_at(self, row: int) -> SubtitleSearchHit | None:
        if 0 <= row < len(self._hits):
            return self._hits[row]
        return None

    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:  # noqa: B008
        if parent.isValid():
            return 0
        return len(self._hits)

    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = int(Qt.ItemDataRole.DisplayRole)) -> object:
        if not index.isValid():
            return None
        hit = self.hit_at(index.row())
        if hit is None:
            return None
        ts = f"[{format_time_hms(hit.start_ms)}]"
        primary_snip, secondary_snip = format_search_hit_snippets(hit)
        if role == int(Qt.ItemDataRole.DisplayRole):
            return f"{hit.display_name} {ts} {primary_snip}" + (f" | {secondary_snip}" if secondary_snip else "")
        if role == int(Qt.ItemDataRole.ToolTipRole):
            lines = [f"{hit.display_name} {ts}"]
            if hit.translated_text.strip():
                lines.append(f"译文：{hit.translated_text.strip()}")
            if hit.polished_text.strip():
                lines.append(f"润色：{hit.polished_text.strip()}")
            lines.append(f"原文：{hit.text}")
            return "\n".join(lines)
        if role == int(SearchHitRoles.HIT):
            return hit
        if role == int(SearchHitRoles.DISPLAY_NAME):
            return hit.display_name
        if role == int(SearchHitRoles.TIMESTAMP_TEXT):
            return ts
        if role == int(SearchHitRoles.SNIPPET_TEXT):
            return primary_snip
        if role == int(SearchHitRoles.SECONDARY_SNIPPET):
            return secondary_snip
        return None


class SearchHitDelegate(QStyledItemDelegate):
    """2-line Fluent delegate rendering cross-file search hit filename, `[HH:MM:SS]`, and snippet."""

    def __init__(self, theme: WieldTheme, *, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._theme = theme

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> QSize:
        del index
        return QSize(max(180, option.rect.width()), SEARCH_HIT_ROW_HEIGHT)

    def paint(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex
    ) -> None:
        hit = index.data(int(SearchHitRoles.HIT))
        if not isinstance(hit, SubtitleSearchHit):
            super().paint(painter, option, index)
            return

        tokens = self._theme.tokens
        is_selected = bool(option.state & QStyle.StateFlag.State_Selected)
        is_hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        rect = option.rect
        card_rect = QRectF(rect.x() + 4, rect.y() + 3, max(0, rect.width() - 8), max(0, rect.height() - 6))
        if is_selected:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(parse_token_color(tokens.accent_soft))
            painter.drawRoundedRect(card_rect, 9.0, 9.0)
        elif is_hovered:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(parse_token_color(tokens.surface_hover))
            painter.drawRoundedRect(card_rect, 9.0, 9.0)

        left = int(card_rect.x()) + 12
        right = int(card_rect.right()) - 12
        width = max(60, right - left)

        ts_text = f"[{format_time_hms(hit.start_ms)}]"
        ts_font = QFont(option.font)
        ts_font.setFamilies(["Cascadia Code", "Consolas", "monospace"])
        ts_font.setPixelSize(10)
        ts_font.setWeight(QFont.Weight.DemiBold)
        ts_fm = QFontMetrics(ts_font)
        ts_pill_w = ts_fm.horizontalAdvance(ts_text) + 12
        ts_pill_h = 17

        # Line 1: Recording filename (left) + crisp [HH:MM:SS] pill (right)
        name_font = QFont(option.font)
        name_font.setPixelSize(12)
        name_font.setWeight(QFont.Weight.DemiBold)
        name_fm = QFontMetrics(name_font)
        name_w = max(40, width - ts_pill_w - 8)
        painter.setFont(name_font)
        painter.setPen(parse_token_color(tokens.text_secondary))
        elided_name = name_fm.elidedText(hit.display_name, Qt.TextElideMode.ElideMiddle, name_w)
        painter.drawText(
            QRect(left, int(card_rect.y()) + 7, name_w, 18),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            elided_name,
        )

        ts_x = right - ts_pill_w
        ts_y = int(card_rect.y()) + 7
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(parse_token_color(tokens.surface_card if is_selected else tokens.surface_subtle))
        painter.drawRoundedRect(QRectF(float(ts_x), float(ts_y), float(ts_pill_w), float(ts_pill_h)), 8.5, 8.5)
        painter.setFont(ts_font)
        painter.setPen(parse_token_color(tokens.text_primary if is_selected else tokens.text_secondary))
        painter.drawText(
            QRect(ts_x, ts_y, ts_pill_w, ts_pill_h),
            Qt.AlignmentFlag.AlignCenter,
            ts_text,
        )

        # Line 2: Primary bilingual/original snippet
        primary_snip, secondary_snip = format_search_hit_snippets(hit)
        snip_font = QFont(option.font)
        snip_font.setPixelSize(13)
        snip_fm = QFontMetrics(snip_font)
        painter.setFont(snip_font)
        painter.setPen(parse_token_color(tokens.text_primary))
        elided_snip = snip_fm.elidedText(primary_snip, Qt.TextElideMode.ElideRight, width)
        painter.drawText(
            QRect(left, int(card_rect.y()) + 28, width, 20),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            elided_snip,
        )

        # Line 3: Secondary bilingual snippet (when translated/polished differs from raw)
        if secondary_snip:
            sec_font = QFont(option.font)
            sec_font.setPixelSize(11)
            sec_fm = QFontMetrics(sec_font)
            painter.setFont(sec_font)
            painter.setPen(parse_token_color(tokens.text_secondary))
            elided_sec = sec_fm.elidedText(secondary_snip, Qt.TextElideMode.ElideRight, width)
            painter.drawText(
                QRect(left, int(card_rect.y()) + 49, width, 18),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                elided_sec,
            )

        painter.restore()


class SubtitleRightSidebar(QWidget):
    """Collapsible right sidebar: ASR control header, single-line notice strip, timeline & FTS5 search."""

    segment_clicked = Signal(object)  # TranscriptSegment
    search_query_requested = Signal(str)
    search_hit_clicked = Signal(object)  # SubtitleSearchHit
    manage_queue_requested = Signal()
    toggle_queue_pause_requested = Signal()
    transcribe_clicked = Signal()
    cancel_transcribe_clicked = Signal()
    asr_language_changed = Signal(str)
    asr_prompt_changed = Signal(str)
    glossary_binding_changed = Signal(str, object)  # (scope_kind, glossary_id | None)
    export_srt_requested = Signal()
    export_txt_requested = Signal(bool)  # include_timestamps
    export_variant_requested = Signal(str, bool)  # (SubtitleExportVariant, include_timestamps)
    translate_clicked = Signal()
    cancel_translate_clicked = Signal()
    retry_translate_failed_clicked = Signal()
    translation_mode_changed = Signal(str)  # SubtitleTranslationMode
    translation_provider_changed = Signal(str, str)  # (provider_id, model)
    display_mode_changed = Signal(str)  # SubtitleDisplayMode
    edit_segment_requested = Signal(int, object, object)  # (segment_index, polished | None, translated | None)
    retranslate_segments_requested = Signal(object)  # list[int]
    revert_segment_requested = Signal(int)  # segment_index
    open_module_requested = Signal(str)

    def __init__(
        self,
        *,
        theme: WieldTheme,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("SubtitleRightSidebar")
        self._theme = theme

        self._subtitle_model = SubtitleListModel(parent=self)
        self._subtitle_delegate = SubtitleItemDelegate(theme, parent=self)
        self._search_model = SearchHitListModel(parent=self)
        self._search_delegate = SearchHitDelegate(theme, parent=self)

        self._auto_follow_enabled = True
        self._follow_detached = False
        self._force_next_scroll = False
        self._programmatic_scroll = False
        self._scroll_anim: QVariantAnimation | None = None

        self._is_transcribing = False
        self._is_translating = False
        self._translation_mode: SubtitleTranslationMode = "polish_and_translate"
        self._selected_translation_provider_id: str = ""
        self._selected_translation_model: str = ""
        self._display_mode: SubtitleDisplayMode = "bilingual_tgt_top"
        self._failed_batch_indices: tuple[int, ...] = ()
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

        self._cross_search_timer = QTimer(self)
        self._cross_search_timer.setSingleShot(True)
        self._cross_search_timer.setInterval(CROSS_SEARCH_DEBOUNCE_MS)
        self._cross_search_timer.timeout.connect(self._emit_cross_search)

        self._build_ui()
        self._wire_signals()
        self._refresh_hotwords_button_visual()

    @property
    def tabs(self) -> QTabWidget:
        return self._tabs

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
    def transcribe_button(self) -> QPushButton:
        return self._transcribe_btn

    @property
    def missing_deps_button(self) -> QPushButton:
        return self._missing_deps_btn

    @property
    def export_button(self) -> QToolButton:
        return self._export_btn

    @property
    def export_menu(self) -> QMenu:
        return self._export_menu

    @property
    def translate_button(self) -> QPushButton:
        return self._translate_btn

    @property
    def translate_retry_button(self) -> QPushButton:
        return self._translate_retry_btn

    @property
    def translate_options_button(self) -> QToolButton:
        return self._translate_options_btn

    @property
    def translate_options_menu(self) -> QMenu:
        return self._translate_options_menu

    @property
    def translate_provider_menu(self) -> QMenu:
        return self._translate_provider_menu

    @property
    def selected_translation_provider_id(self) -> str:
        return self._selected_translation_provider_id

    @property
    def selected_translation_model(self) -> str:
        return self._selected_translation_model

    @property
    def display_mode_combo(self) -> QComboBox:
        return self._display_mode_combo

    @property
    def display_mode(self) -> SubtitleDisplayMode:
        return self._display_mode

    @property
    def translation_mode(self) -> SubtitleTranslationMode:
        return self._translation_mode

    @property
    def translation_progress_box(self) -> QFrame:
        return self._translation_progress_box

    @property
    def translation_progress_label(self) -> _ElidedLabel:
        return self._translation_progress_label

    @property
    def translation_progress_bar(self) -> QProgressBar:
        return self._translation_progress_bar

    @property
    def asr_control_widgets(self) -> tuple[QWidget, ...]:
        return (
            self._asr_model_label,
            self._language_combo,
            self._hotwords_btn,
            self._transcribe_btn,
            self._missing_deps_btn,
            self._export_btn,
            self._translate_btn,
            self._translate_retry_btn,
            self._translate_options_btn,
        )

    @property
    def notice_bar(self) -> QFrame:
        return self._notice_bar

    @property
    def notice_label(self) -> _ElidedLabel:
        return self._notice_label

    @property
    def notice_logs_button(self) -> QPushButton:
        return self._notice_logs_btn

    @property
    def notice_dismiss_button(self) -> QPushButton:
        return self._notice_dismiss_btn

    @property
    def subtitle_model(self) -> SubtitleListModel:
        return self._subtitle_model

    @property
    def subtitle_list_view(self) -> QListView:
        return self._subtitle_view

    @property
    def timeline_filter_input(self) -> QLineEdit:
        return self._timeline_filter

    @property
    def back_to_current_button(self) -> QPushButton:
        return self._back_to_current_btn

    @property
    def progress_box(self) -> QFrame:
        return self._progress_box

    @property
    def progress_label(self) -> _ElidedLabel:
        return self._progress_label

    @property
    def pause_queue_button(self) -> QPushButton:
        return self._pause_queue_btn

    @property
    def manage_queue_button(self) -> QPushButton:
        return self._manage_queue_btn

    @property
    def progress_bar(self) -> QProgressBar:
        return self._progress_bar

    @property
    def search_input(self) -> QLineEdit:
        return self._cross_search_input

    @property
    def search_hit_model(self) -> SearchHitListModel:
        return self._search_model

    @property
    def search_hit_view(self) -> QListView:
        return self._search_view

    @property
    def follow_detached(self) -> bool:
        return self._follow_detached

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # ---- Decluttered 2-Row Top Action Header (Meta Strip + Crafted Primary/Tonal Actions) ----
        self._asr_card = QFrame(self)
        self._asr_card.setObjectName("SubtitleAsrControlCard")
        asr_layout = QVBoxLayout(self._asr_card)
        asr_layout.setContentsMargins(8, 8, 8, 6)
        asr_layout.setSpacing(6)

        # Row 1: Compact Meta Selectors & Quick Menus (Model tag, Language, Hotwords, Export, Options)
        row_meta = QHBoxLayout()
        row_meta.setContentsMargins(0, 0, 0, 0)
        row_meta.setSpacing(4)

        self._asr_model_label = _ElidedLabel("", max_width=400, parent=self._asr_card)
        self._asr_model_label.setObjectName("SubtitleAsrModelLabel")
        self._asr_model_label.setMinimumHeight(32)
        self._asr_model_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._asr_model_label.setAccessibleName("当前离线 ASR 模型")
        self._asr_model_label.setVisible(False)
        row_meta.addWidget(self._asr_model_label, 1)

        self._language_combo = WieldComboBox(theme=self._theme, parent=self._asr_card)
        self._language_combo.setObjectName("SubtitleFlatComboBox")
        self._language_combo.setMinimumSize(58, 32)
        self._language_combo.setFixedHeight(32)
        self._language_combo.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._language_combo.setAccessibleName("离线字幕识别语言")
        self._language_combo.setToolTip("选择本次离线字幕识别语言（自动 / 中文 / 日语 / 英语）")
        for code, label in QUICK_ASR_LANGUAGE_OPTIONS:
            self._language_combo.addItem(label, code)
        zh_idx = self._language_combo.findData("zh")
        if zh_idx >= 0:
            self._language_combo.setCurrentIndex(zh_idx)
        row_meta.addWidget(self._language_combo, 0)

        self._hotwords_btn = QPushButton("热词", self._asr_card)
        self._hotwords_btn.setObjectName("SubtitleHotwordsButton")
        apply_button_variant(self._hotwords_btn, "ghost", size="sm")
        self._hotwords_btn.setMinimumSize(44, 32)
        self._hotwords_btn.setFixedHeight(32)
        self._hotwords_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._hotwords_btn.setProperty("active", False)
        self._hotwords_btn.setProperty("promptSkipped", False)
        self._hotwords_btn.setAccessibleName("编辑本次识别热词与术语提示")
        self._hotwords_btn.setToolTip("编辑本次识别热词 / 绑定术语集（角色名、声优名与专有名词）")
        row_meta.addWidget(self._hotwords_btn, 0)

        self._export_btn = _CompactToolButton("导出", self._asr_card)
        self._export_btn.setObjectName("SubtitleExportButton")
        apply_button_variant(self._export_btn, "ghost", size="sm")
        self._export_btn.setMinimumSize(42, 32)
        self._export_btn.setFixedHeight(32)
        self._export_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._export_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._export_btn.setAccessibleName("导出字幕文件")
        self._export_btn.setToolTip("导出原文、润色、译文或双语 SRT / ASS / TXT 字幕")
        self._export_menu = QMenu(self._export_btn)
        self._action_export_srt = QAction("导出原文字幕 (.srt)", self._export_menu)
        self._action_export_txt = QAction("导出纯文本 (.txt)", self._export_menu)
        self._action_export_txt_ts = QAction("导出含时间戳 (.txt)", self._export_menu)
        self._action_export_polished_srt = QAction("导出润色字幕 (.srt)", self._export_menu)
        self._action_export_translated_srt = QAction("导出译文字幕 (.srt)", self._export_menu)
        self._action_export_bi_srt_tgt = QAction("导出双语字幕 上中下日 (.srt)", self._export_menu)
        self._action_export_bi_srt_src = QAction("导出双语字幕 上日下中 (.srt)", self._export_menu)
        self._action_export_bi_ass_tgt = QAction("导出双语 ASS 上中下日 (.ass)", self._export_menu)
        self._action_export_bi_ass_src = QAction("导出双语 ASS 上日下中 (.ass)", self._export_menu)
        self._export_menu.addAction(self._action_export_srt)
        self._export_menu.addAction(self._action_export_txt)
        self._export_menu.addAction(self._action_export_txt_ts)
        self._export_menu.addSeparator()
        self._export_menu.addAction(self._action_export_polished_srt)
        self._export_menu.addAction(self._action_export_translated_srt)
        self._export_menu.addSeparator()
        self._export_menu.addAction(self._action_export_bi_srt_tgt)
        self._export_menu.addAction(self._action_export_bi_srt_src)
        self._export_menu.addAction(self._action_export_bi_ass_tgt)
        self._export_menu.addAction(self._action_export_bi_ass_src)
        self._export_btn.setMenu(self._export_menu)
        row_meta.addWidget(self._export_btn, 0)

        self._translate_options_btn = _CompactToolButton("选项", self._asr_card)
        self._translate_options_btn.setObjectName("SubtitleExportButton")
        apply_button_variant(self._translate_options_btn, "ghost", size="sm")
        self._translate_options_btn.setMinimumSize(42, 32)
        self._translate_options_btn.setFixedHeight(32)
        self._translate_options_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._translate_options_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._translate_options_btn.setAccessibleName("AI 润色翻译模式与选项")
        self._translate_options_btn.setToolTip("切换润色/翻译模式、查看已绑定术语集或前往 LLM 服务设置")
        self._translate_options_menu = QMenu(self._translate_options_btn)
        self._translate_mode_group = QActionGroup(self._translate_options_menu)
        self._translate_mode_group.setExclusive(True)
        self._translate_mode_actions: dict[SubtitleTranslationMode, QAction] = {}
        for mode_key, mode_label, _btn_text in TRANSLATION_MODE_OPTIONS:
            act = QAction(mode_label, self._translate_options_menu)
            act.setCheckable(True)
            act.setChecked(mode_key == self._translation_mode)
            act.setData(mode_key)
            self._translate_mode_group.addAction(act)
            self._translate_options_menu.addAction(act)
            self._translate_mode_actions[mode_key] = act
        self._translate_options_menu.addSeparator()
        self._translate_provider_menu = self._translate_options_menu.addMenu("翻译服务：跟随默认")
        self._translate_provider_group = QActionGroup(self._translate_provider_menu)
        self._translate_provider_group.setExclusive(True)
        self._translate_provider_actions: list[QAction] = []
        self._translate_options_menu.addSeparator()
        self._translate_glossary_status_action = QAction("术语集：未绑定", self._translate_options_menu)
        self._translate_glossary_status_action.setEnabled(False)
        self._translate_options_menu.addAction(self._translate_glossary_status_action)
        self._action_open_llm_settings = QAction("配置大模型（LLM）服务...", self._translate_options_menu)
        self._translate_options_menu.addAction(self._action_open_llm_settings)
        self._translate_options_btn.setMenu(self._translate_options_menu)
        row_meta.addWidget(self._translate_options_btn, 0)
        asr_layout.addLayout(row_meta)

        # Row 2: Crafted Action Hierarchy — Primary CTA + Tonal Polish/Translate + conditional pills
        self._row_cta = QHBoxLayout()
        self._row_cta.setContentsMargins(0, 0, 0, 0)
        self._row_cta.setSpacing(6)

        self._transcribe_btn = QPushButton("开始 AI 识别", self._asr_card)
        self._transcribe_btn.setObjectName("SubtitlePrimaryCta")
        apply_button_variant(self._transcribe_btn, "primary", size="sm")
        self._transcribe_btn.setMinimumSize(86, 32)
        self._transcribe_btn.setFixedHeight(32)
        self._transcribe_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._transcribe_btn.setProperty("transcribing", False)
        self._transcribe_btn.setAccessibleName("开始 AI 字幕识别")
        self._transcribe_btn.setToolTip("调用本地 L1 网关离线流式识别当前视频字幕")
        self._row_cta.addWidget(self._transcribe_btn, 5)

        self._translate_btn = QPushButton("润色翻译", self._asr_card)
        self._translate_btn.setObjectName("SubtitleTranslateBtn")
        apply_button_variant(self._translate_btn, "tonal", size="sm")
        self._translate_btn.setMinimumSize(64, 32)
        self._translate_btn.setFixedHeight(32)
        self._translate_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._translate_btn.setProperty("translating", False)
        self._translate_btn.setAccessibleName("开始或取消 AI 字幕润色翻译")
        self._translate_btn.setToolTip("调用已配置的大模型服务并结合绑定术语集执行两阶段日文润色与中文翻译")
        self._row_cta.addWidget(self._translate_btn, 4)
        self.set_translation_providers(())

        self._missing_deps_btn = QPushButton("装组件", self._asr_card)
        self._missing_deps_btn.setObjectName("SubtitleWarnButton")
        self._missing_deps_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._missing_deps_btn.setMinimumSize(48, 32)
        self._missing_deps_btn.setFixedHeight(32)
        self._missing_deps_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._missing_deps_btn.setAccessibleName("安装缺失的离线识别组件")
        self._missing_deps_btn.setToolTip("前往模型与组件中心下载 FFmpeg、VAD 或 ASR 模型")
        self._missing_deps_btn.setVisible(False)
        self._row_cta.addWidget(self._missing_deps_btn, 0)

        self._translate_retry_btn = QPushButton("重试", self._asr_card)
        self._translate_retry_btn.setObjectName("SubtitleWarnButton")
        self._translate_retry_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._translate_retry_btn.setMinimumSize(40, 32)
        self._translate_retry_btn.setFixedHeight(32)
        self._translate_retry_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._translate_retry_btn.setAccessibleName("重试失败的字幕翻译批次")
        self._translate_retry_btn.setToolTip("仅重试上次 AI 翻译中失败的字幕批次")
        self._translate_retry_btn.setVisible(False)
        self._row_cta.addWidget(self._translate_retry_btn, 0)

        asr_layout.addLayout(self._row_cta)

        # Compact overflow row used only at super-narrow widths (<268px) when warning/retry pills appear
        self._asr_layout = asr_layout
        self._row_cta_overflow: QHBoxLayout | None = None
        self._warn_pills_in_overflow = False

        # Compact strictly single-line dismissible notice/error strip (never dumps multi-line logs onto video!)
        self._notice_bar = QFrame(self._asr_card)
        self._notice_bar.setObjectName("SubtitleSidebarNoticeBar")
        self._notice_bar.setVisible(False)
        notice_layout = QHBoxLayout(self._notice_bar)
        notice_layout.setContentsMargins(8, 4, 4, 4)
        notice_layout.setSpacing(4)

        self._notice_label = _ElidedLabel("", max_width=10_000, parent=self._notice_bar)
        self._notice_label.setObjectName("SubtitleSidebarNoticeText")
        self._notice_label.setWordWrap(False)
        self._notice_label.setMinimumHeight(24)
        self._notice_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        notice_layout.addWidget(self._notice_label, 1)

        self._notice_action_btn = QPushButton("装组件", self._notice_bar)
        self._notice_action_btn.setObjectName("SubtitleQueueLinkButton")
        self._notice_action_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._notice_action_btn.setMinimumSize(32, 26)
        self._notice_action_btn.setAccessibleName("前往模型与组件中心安装依赖")
        self._notice_action_btn.setToolTip("切换到模型与组件下载管理页")
        self._notice_action_btn.setVisible(False)
        notice_layout.addWidget(self._notice_action_btn, 0)

        self._notice_llm_btn = QPushButton("配置 LLM", self._notice_bar)
        self._notice_llm_btn.setObjectName("SubtitleQueueLinkButton")
        self._notice_llm_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._notice_llm_btn.setMinimumSize(32, 26)
        self._notice_llm_btn.setAccessibleName("前往设置中心配置大模型服务")
        self._notice_llm_btn.setToolTip("打开设置中心「大模型（LLM）服务」配置 OpenAI 兼容服务")
        self._notice_llm_btn.setVisible(False)
        notice_layout.addWidget(self._notice_llm_btn, 0)

        self._notice_logs_btn = QPushButton("查看日志", self._notice_bar)
        self._notice_logs_btn.setObjectName("SubtitleQueueLinkButton")
        self._notice_logs_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._notice_logs_btn.setMinimumSize(32, 26)
        self._notice_logs_btn.setAccessibleName("查看运行日志")
        self._notice_logs_btn.setToolTip("前往设置中的运行日志页面排查详细错误信息")
        self._notice_logs_btn.setVisible(False)
        notice_layout.addWidget(self._notice_logs_btn, 0)

        self._notice_dismiss_btn = QPushButton("×", self._notice_bar)
        self._notice_dismiss_btn.setObjectName("SubtitleNoticeCloseButton")
        self._notice_dismiss_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._notice_dismiss_btn.setFixedSize(24, 24)
        self._notice_dismiss_btn.setAccessibleName("关闭提示")
        self._notice_dismiss_btn.setToolTip("关闭当前提示条")
        notice_layout.addWidget(self._notice_dismiss_btn, 0)
        asr_layout.addWidget(self._notice_bar)

        layout.addWidget(self._asr_card, 0)

        self._tabs = QTabWidget(self)
        self._tabs.setObjectName("SubtitleRightTabs")
        self._tabs.setDocumentMode(True)

        # ---- Tab 1: Current Recording Subtitle Timeline ----
        tab1 = QWidget(self._tabs)
        t1_layout = QVBoxLayout(tab1)
        t1_layout.setContentsMargins(10, 6, 10, 8)
        t1_layout.setSpacing(5)

        filter_row = QHBoxLayout()
        filter_row.setContentsMargins(0, 0, 0, 0)
        filter_row.setSpacing(6)

        self._timeline_filter = QLineEdit(tab1)
        self._timeline_filter.setObjectName("SubtitleSearchInput")
        self._timeline_filter.setProperty("wieldControl", True)
        self._timeline_filter.setPlaceholderText("筛选字幕（原文/润色/译文）...")
        self._timeline_filter.setClearButtonEnabled(True)
        self._timeline_filter.setMinimumHeight(32)
        self._timeline_filter.setAccessibleName("筛选当前字幕")
        self._timeline_filter.setToolTip("在当前视频已识别的原文、润色与译文字幕中即时筛选关键词")
        filter_row.addWidget(self._timeline_filter, 1)

        self._display_mode_combo = WieldComboBox(theme=self._theme, parent=tab1)
        self._display_mode_combo.setObjectName("SubtitleFlatComboBox")
        self._display_mode_combo.setMinimumSize(82, 32)
        self._display_mode_combo.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._display_mode_combo.setAccessibleName("双语字幕显示模式")
        self._display_mode_combo.setToolTip(
            "切换播放器画面与时间轴字幕显示模式（上中下日 / 上日下中 / 原字幕 / 仅译文）"
        )
        for dm_key, dm_label in DISPLAY_MODE_OPTIONS:
            self._display_mode_combo.addItem(dm_label, dm_key)
        filter_row.addWidget(self._display_mode_combo, 0)
        t1_layout.addLayout(filter_row)

        meta_row = QHBoxLayout()
        meta_row.setContentsMargins(2, 0, 2, 0)
        meta_row.setSpacing(6)

        self._segment_count_label = QLabel("共 0 条字幕", tab1)
        self._segment_count_label.setObjectName("WieldMutedText")
        meta_row.addWidget(self._segment_count_label, 1)

        self._back_to_current_btn = QPushButton("回到当前播放", tab1)
        self._back_to_current_btn.setObjectName("SubtitleFollowButton")
        apply_button_variant(self._back_to_current_btn, "tonal", size="sm")
        self._back_to_current_btn.setMinimumHeight(28)
        self._back_to_current_btn.setAccessibleName("回到当前播放字幕位置")
        self._back_to_current_btn.setToolTip("恢复字幕时间轴自动跟随播放进度")
        self._back_to_current_btn.setVisible(False)
        meta_row.addWidget(self._back_to_current_btn, 0)
        t1_layout.addLayout(meta_row)

        # Compact transcription progress card (2-row layout prevents clipping/min-width bloat at 240px)
        self._progress_box = QFrame(tab1)
        self._progress_box.setObjectName("SubtitleProgressBox")
        self._progress_box.setVisible(False)
        prog_layout = QVBoxLayout(self._progress_box)
        prog_layout.setContentsMargins(8, 6, 8, 6)
        prog_layout.setSpacing(4)

        self._progress_label = _ElidedLabel("正在进行本地 AI 字幕识别...", max_width=10_000, parent=self._progress_box)
        self._progress_label.setObjectName("WieldMonoText")
        self._progress_label.setWordWrap(False)
        self._progress_label.setMinimumHeight(20)
        self._progress_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        prog_layout.addWidget(self._progress_label)

        prog_actions = QHBoxLayout()
        prog_actions.setContentsMargins(0, 0, 0, 0)
        prog_actions.setSpacing(6)
        prog_actions.addStretch(1)

        self._pause_queue_btn = QPushButton("暂停", self._progress_box)
        self._pause_queue_btn.setObjectName("SubtitleQueueLinkButton")
        self._pause_queue_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._pause_queue_btn.setMinimumSize(44, 32)
        self._pause_queue_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._pause_queue_btn.setAccessibleName("暂停字幕识别队列")
        self._pause_queue_btn.setToolTip("暂停队列：当前识别完成后停止派发后续等待任务，不丢失等待列表")
        self._pause_queue_btn.clicked.connect(self.toggle_queue_pause_requested.emit)
        prog_actions.addWidget(self._pause_queue_btn, 0)

        self._manage_queue_btn = QPushButton("管理队列", self._progress_box)
        self._manage_queue_btn.setObjectName("SubtitleQueueLinkButton")
        self._manage_queue_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._manage_queue_btn.setMinimumSize(64, 32)
        self._manage_queue_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._manage_queue_btn.setAccessibleName("打开任务队列管理页")
        self._manage_queue_btn.setToolTip("前往任务队列页查看、调整顺序或取消排队任务")
        self._manage_queue_btn.clicked.connect(self.manage_queue_requested.emit)
        prog_actions.addWidget(self._manage_queue_btn, 0)
        prog_layout.addLayout(prog_actions)

        self._progress_bar = QProgressBar(self._progress_box)
        self._progress_bar.setObjectName("SubtitleAsrProgressBar")
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setValue(0)
        self._progress_bar.setTextVisible(False)
        self._progress_bar.setFixedHeight(6)
        self._progress_bar.setAccessibleName("字幕识别进度条")
        prog_layout.addWidget(self._progress_bar)
        t1_layout.addWidget(self._progress_box)

        # Compact AI bilingual translation progress card
        self._translation_progress_box = QFrame(tab1)
        self._translation_progress_box.setObjectName("SubtitleProgressBox")
        self._translation_progress_box.setVisible(False)
        tprog_layout = QVBoxLayout(self._translation_progress_box)
        tprog_layout.setContentsMargins(8, 6, 8, 6)
        tprog_layout.setSpacing(4)

        self._translation_progress_label = _ElidedLabel(
            "正在进行 AI 润色/翻译...", max_width=10_000, parent=self._translation_progress_box
        )
        self._translation_progress_label.setObjectName("WieldMonoText")
        self._translation_progress_label.setWordWrap(False)
        self._translation_progress_label.setMinimumHeight(20)
        self._translation_progress_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        tprog_layout.addWidget(self._translation_progress_label)

        self._translation_progress_bar = QProgressBar(self._translation_progress_box)
        self._translation_progress_bar.setObjectName("SubtitleAsrProgressBar")
        self._translation_progress_bar.setRange(0, 100)
        self._translation_progress_bar.setValue(0)
        self._translation_progress_bar.setTextVisible(False)
        self._translation_progress_bar.setFixedHeight(6)
        self._translation_progress_bar.setAccessibleName("AI 润色翻译进度条")
        tprog_layout.addWidget(self._translation_progress_bar)
        t1_layout.addWidget(self._translation_progress_box)

        # Virtualized streaming subtitle QListView (SinglePass + cached exact viewport width eliminates
        # mid-list height recalculation jumps on >120 wrapped rows)
        self._subtitle_view = QListView(tab1)
        self._subtitle_view.setObjectName("SubtitleTimelineListView")
        self._subtitle_view.setModel(self._subtitle_model)
        self._subtitle_delegate.set_view(self._subtitle_view)
        self._subtitle_view.setItemDelegate(self._subtitle_delegate)
        self._subtitle_view.setLayoutMode(QListView.LayoutMode.SinglePass)
        self._subtitle_view.setResizeMode(QListView.ResizeMode.Adjust)
        self._subtitle_view.setWordWrap(True)
        self._subtitle_view.setAutoScroll(False)
        self._subtitle_view.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._subtitle_view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._subtitle_view.setMouseTracking(True)
        self._subtitle_view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._subtitle_view.setAccessibleName("字幕时间轴列表")
        t1_layout.addWidget(self._subtitle_view, 1)

        # ---- Tab 2: Cross-File Full-Library FTS5 Search ----
        tab2 = QWidget(self._tabs)
        t2_layout = QVBoxLayout(tab2)
        t2_layout.setContentsMargins(10, 10, 10, 10)
        t2_layout.setSpacing(8)

        self._cross_search_input = QLineEdit(tab2)
        self._cross_search_input.setObjectName("SubtitleSearchInput")
        self._cross_search_input.setProperty("wieldControl", True)
        self._cross_search_input.setPlaceholderText("跨视频搜索原文/润色/译文关键词...")
        self._cross_search_input.setClearButtonEnabled(True)
        self._cross_search_input.setMinimumHeight(32)
        self._cross_search_input.setAccessibleName("跨视频字幕全文检索")
        self._cross_search_input.setToolTip("在全部已转写视频的双语 FTS5 索引中搜索中/日/英关键词，点击命中直跳播放")
        t2_layout.addWidget(self._cross_search_input)

        self._hit_count_label = QLabel("输入关键词检索全部已识别视频", tab2)
        self._hit_count_label.setObjectName("WieldMutedText")
        t2_layout.addWidget(self._hit_count_label)

        self._search_view = QListView(tab2)
        self._search_view.setObjectName("SubtitleSearchHitListView")
        self._search_view.setModel(self._search_model)
        self._search_view.setItemDelegate(self._search_delegate)
        self._search_view.setUniformItemSizes(True)
        self._search_view.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._search_view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._search_view.setMouseTracking(True)
        self._search_view.setAccessibleName("跨视频检索结果列表")
        t2_layout.addWidget(self._search_view, 1)

        self._tabs.addTab(tab1, "字幕时间轴")
        self._tabs.addTab(tab2, "跨视频搜索")
        layout.addWidget(self._tabs, 1)

    def _wire_signals(self) -> None:
        self._language_combo.currentIndexChanged.connect(self._on_language_combo_changed)
        self._hotwords_btn.clicked.connect(self.open_hotwords_dialog)
        self._transcribe_btn.clicked.connect(self._on_transcribe_clicked)
        self._missing_deps_btn.clicked.connect(lambda: self.open_module_requested.emit("model_hub"))
        self._action_export_srt.triggered.connect(self._on_export_srt_triggered)
        self._action_export_txt.triggered.connect(lambda: self._on_export_txt_triggered(False))
        self._action_export_txt_ts.triggered.connect(lambda: self._on_export_txt_triggered(True))
        self._action_export_polished_srt.triggered.connect(
            lambda: self.export_variant_requested.emit("polished_srt", False)
        )
        self._action_export_translated_srt.triggered.connect(
            lambda: self.export_variant_requested.emit("translated_srt", False)
        )
        self._action_export_bi_srt_tgt.triggered.connect(
            lambda: self.export_variant_requested.emit("bilingual_srt_tgt_top", False)
        )
        self._action_export_bi_srt_src.triggered.connect(
            lambda: self.export_variant_requested.emit("bilingual_srt_src_top", False)
        )
        self._action_export_bi_ass_tgt.triggered.connect(
            lambda: self.export_variant_requested.emit("bilingual_ass_tgt_top", False)
        )
        self._action_export_bi_ass_src.triggered.connect(
            lambda: self.export_variant_requested.emit("bilingual_ass_src_top", False)
        )
        self._translate_btn.clicked.connect(self._on_translate_clicked)
        self._translate_retry_btn.clicked.connect(self.retry_translate_failed_clicked.emit)
        for mode_key, act in self._translate_mode_actions.items():
            act.triggered.connect(lambda _checked=False, mk=mode_key: self.set_translation_mode(mk, emit_signal=True))
        self._action_open_llm_settings.triggered.connect(lambda: self.open_module_requested.emit("settings_center:llm"))
        self._display_mode_combo.currentIndexChanged.connect(self._on_display_mode_combo_changed)
        self._notice_action_btn.clicked.connect(lambda: self.open_module_requested.emit("model_hub"))
        self._notice_llm_btn.clicked.connect(lambda: self.open_module_requested.emit("settings_center:llm"))
        self._notice_logs_btn.clicked.connect(lambda: self.open_module_requested.emit("settings_center:logs"))
        self._notice_dismiss_btn.clicked.connect(self.clear_notice)

        self._timeline_filter.textChanged.connect(self._on_timeline_filter_changed)
        self._subtitle_view.clicked.connect(self._on_subtitle_row_clicked)
        self._subtitle_view.doubleClicked.connect(self.open_edit_segment_dialog)
        self._subtitle_view.customContextMenuRequested.connect(self._on_subtitle_context_menu)
        self._subtitle_view.installEventFilter(self)
        self._back_to_current_btn.clicked.connect(lambda _checked=False: self.reattach_follow_play(scroll=True))

        vbar = self._subtitle_view.verticalScrollBar()
        if vbar is not None:
            vbar.sliderPressed.connect(self.detach_follow_play)
            vbar.actionTriggered.connect(self._on_scrollbar_action_triggered)
        viewport = self._subtitle_view.viewport()
        if viewport is not None:
            viewport.installEventFilter(self)

        self._cross_search_input.textChanged.connect(self._on_cross_search_text_changed)
        self._cross_search_input.returnPressed.connect(self.trigger_cross_search_immediate)
        self._search_view.clicked.connect(self._on_search_hit_clicked)
        self._search_view.installEventFilter(self)
        self._theme.theme_changed.connect(self._on_theme_changed)

    def _sync_compact_action_rows(self) -> None:
        """Keep actions on 2 clean rows at normal widths, wrapping warning pills only below 268px."""
        has_warn = (not self._missing_deps_btn.isHidden()) or (not self._translate_retry_btn.isHidden())
        use_overflow = bool(self.width() > 0 and self.width() < 268 and has_warn)
        if use_overflow == self._warn_pills_in_overflow:
            return
        self._warn_pills_in_overflow = use_overflow
        if use_overflow:
            for btn in (self._missing_deps_btn, self._translate_retry_btn):
                self._row_cta.removeWidget(btn)
            overflow = QHBoxLayout()
            overflow.setContentsMargins(0, 0, 0, 0)
            overflow.setSpacing(6)
            for btn in (self._missing_deps_btn, self._translate_retry_btn):
                overflow.addWidget(btn, 0)
            overflow.addStretch(1)
            self._row_cta_overflow = overflow
            # Insert right after `_row_cta` (index 2, before `_notice_bar`)
            self._asr_layout.insertLayout(2, overflow)
        else:
            overflow = self._row_cta_overflow
            self._row_cta_overflow = None
            if overflow is not None:
                for btn in (self._missing_deps_btn, self._translate_retry_btn):
                    overflow.removeWidget(btn)
                while overflow.count() > 0:
                    item = overflow.takeAt(0)
                    if item is not None:
                        del item
                self._asr_layout.removeItem(overflow)
                overflow.deleteLater()
            for btn in (self._missing_deps_btn, self._translate_retry_btn):
                self._row_cta.addWidget(btn, 0)
        self._asr_layout.invalidate()
        self._asr_layout.activate()
        self._asr_card.updateGeometry()
        root_layout = self.layout()
        if root_layout is not None:
            root_layout.invalidate()
            root_layout.activate()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._sync_compact_action_rows()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        ev_type = event.type()
        if watched is self._subtitle_view.viewport() and ev_type == QEvent.Type.Wheel:
            self.detach_follow_play()
        elif watched is self._subtitle_view:
            if ev_type == QEvent.Type.FontChange:
                self._subtitle_delegate.invalidate_size_cache()
            elif ev_type == QEvent.Type.KeyPress and isinstance(event, QKeyEvent):
                if event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter}:
                    cur = self._subtitle_view.currentIndex()
                    if cur.isValid():
                        self._on_subtitle_row_clicked(cur)
                        return True
        elif watched is self._search_view and ev_type == QEvent.Type.KeyPress and isinstance(event, QKeyEvent):
            if event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter}:
                cur = self._search_view.currentIndex()
                if cur.isValid():
                    self._on_search_hit_clicked(cur)
                    return True
        return super().eventFilter(watched, event)

    def _on_theme_changed(self, _resolved: str) -> None:
        self._subtitle_delegate.invalidate_size_cache()
        self._subtitle_view.scheduleDelayedItemsLayout()
        for view in (self._subtitle_view, self._search_view):
            vp = view.viewport()
            if vp is not None:
                vp.update()

    # ------------------------------------------------------------------
    # Tab 1: Timeline Population, Streaming Append & Sticky Follow-Play
    # ------------------------------------------------------------------

    def set_segments(self, segments: Sequence[TranscriptSegment]) -> None:
        self._stop_scroll_animation()
        self._follow_detached = False
        self._force_next_scroll = False
        self._back_to_current_btn.setVisible(False)
        self._subtitle_delegate.invalidate_size_cache()
        self._subtitle_model.set_segments(segments)
        self._update_segment_count_label()

    def update_segments_in_place(self, segments: Sequence[TranscriptSegment]) -> None:
        """Refresh updated bilingual/polished segments without resetting follow-play or scroll."""
        self._subtitle_delegate.invalidate_size_cache()
        self._subtitle_model.update_segments_in_place(segments)
        self._subtitle_view.scheduleDelayedItemsLayout()
        vp = self._subtitle_view.viewport()
        if vp is not None:
            vp.update()
        self._update_segment_count_label()

    def append_streaming_segment(self, segment: TranscriptSegment) -> None:
        """Append a live SSE subtitle segment to the timeline without resetting scroll."""
        self._subtitle_model.append_segment(segment)
        self._update_segment_count_label()

    def append_streaming_segments(self, segments: Sequence[TranscriptSegment]) -> None:
        """Batch-append live SSE subtitle segments to the timeline with one model insertion."""
        if not segments:
            return
        self._subtitle_model.append_segments(segments)
        self._update_segment_count_label()

    def set_active_segment_index(self, raw_index: int, *, force_scroll: bool = False) -> None:
        """Highlight the active segment and glide smoothly only when leaving the viewport comfort zone."""
        prev_active = self._subtitle_model.active_raw_index
        vis_row = self._subtitle_model.set_active_raw_index(raw_index)
        if vis_row < 0:
            return
        should_force = force_scroll or self._force_next_scroll
        self._force_next_scroll = False
        if should_force:
            self._scroll_to_visible_row(vis_row, hint=QAbstractItemView.ScrollHint.PositionAtCenter)
            return
        if self._auto_follow_enabled and not self._follow_detached and raw_index != prev_active:
            self._ensure_row_in_comfort_zone(vis_row, animate=True)

    def _animations_enabled(self) -> bool:
        if os.environ.get("WIELD_QUIET", "").strip() == "1":
            return False
        if os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen":
            return False
        return True

    def shutdown(self) -> None:
        """Stop pending timers and scroll animations cleanly before widget teardown."""
        self._cross_search_timer.stop()
        self._stop_scroll_animation()

    def _stop_scroll_animation(self) -> None:
        anim = self._scroll_anim
        self._scroll_anim = None
        if anim is not None:
            with contextlib.suppress(RuntimeError):
                anim.stop()
                anim.deleteLater()

    def _set_vbar_value_programmatic(self, value: int) -> None:
        with contextlib.suppress(RuntimeError):
            vbar = self._subtitle_view.verticalScrollBar()
            if vbar is None:
                return
            clamped = max(vbar.minimum(), min(vbar.maximum(), int(value)))
            self._programmatic_scroll = True
            try:
                vbar.setValue(clamped)
            finally:
                self._programmatic_scroll = False

    def _animate_vbar_to(self, target_value: int, *, animate: bool = True, duration_ms: int = 160) -> None:
        vbar = self._subtitle_view.verticalScrollBar()
        if vbar is None:
            return
        clamped = max(vbar.minimum(), min(vbar.maximum(), int(target_value)))
        start_val = int(vbar.value())
        self._stop_scroll_animation()
        if clamped == start_val:
            return
        if not animate or not self._animations_enabled() or duration_ms <= 0:
            self._set_vbar_value_programmatic(clamped)
            return
        anim = QVariantAnimation(self)
        anim.setDuration(duration_ms)
        anim.setStartValue(start_val)
        anim.setEndValue(clamped)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.valueChanged.connect(lambda val: self._set_vbar_value_programmatic(int(val)))
        anim.finished.connect(self._on_scroll_anim_finished)
        self._scroll_anim = anim
        anim.start()

    def _on_scroll_anim_finished(self) -> None:
        anim = self._scroll_anim
        self._scroll_anim = None
        if anim is not None:
            with contextlib.suppress(RuntimeError):
                anim.deleteLater()

    def _scroll_to_visible_row(
        self,
        vis_row: int,
        *,
        hint: QAbstractItemView.ScrollHint = QAbstractItemView.ScrollHint.PositionAtCenter,
    ) -> None:
        idx = self._subtitle_model.index(vis_row, 0)
        if not idx.isValid():
            return
        self._stop_scroll_animation()
        self._programmatic_scroll = True
        try:
            self._subtitle_view.scrollTo(idx, hint)
        finally:
            self._programmatic_scroll = False

    def _ensure_row_in_comfort_zone(
        self,
        vis_row: int,
        *,
        animate: bool = True,
        top_ratio: float = 0.14,
        bottom_ratio: float = 0.72,
        anchor_ratio: float = 0.38,
    ) -> None:
        """Keep `vis_row` rock-steady inside the viewport comfort zone; smoothly glide into upper-middle if outside.

        Unified rule for BOTH row clicks and follow-play transitions:
        - Row fully inside `[14%, 72%]` of viewport height -> stay still (no cursor jitter, no jump on short cues).
        - Row near the bottom (`> 72%`), near the top (`< 14%`), or offscreen -> smoothly glide so the row settles
          around `38%` from the top, keeping preceding context above and ~6-8 upcoming lines visible below.
        """
        idx = self._subtitle_model.index(vis_row, 0)
        if not idx.isValid():
            return
        vp = self._subtitle_view.viewport()
        vbar = self._subtitle_view.verticalScrollBar()
        if vp is None or vbar is None:
            return
        vp_h = vp.height()
        if vp_h <= 0:
            self._scroll_to_visible_row(vis_row, hint=QAbstractItemView.ScrollHint.PositionAtCenter)
            return

        row_rect = self._subtitle_view.visualRect(idx)
        if row_rect.isEmpty():
            self._scroll_to_visible_row(vis_row, hint=QAbstractItemView.ScrollHint.PositionAtCenter)
            return

        top_bound = int(vp_h * top_ratio)
        bottom_bound = int(vp_h * bottom_ratio)
        if row_rect.top() >= top_bound and row_rect.bottom() <= bottom_bound:
            return
        # If the row itself is taller than the comfort zone, keep still once fully visible.
        if row_rect.height() >= (bottom_bound - top_bound) and vp.rect().contains(row_rect):
            return

        desired_top = max(8, int(vp_h * anchor_ratio) - row_rect.height() // 2)
        delta = row_rect.top() - desired_top
        target_scroll = int(vbar.value()) + delta
        self._animate_vbar_to(target_scroll, animate=animate)

    def _ensure_row_anchored_without_jump(self, vis_row: int) -> None:
        """Apply unified comfort-zone smooth scroll on row click."""
        self._ensure_row_in_comfort_zone(vis_row, animate=True)

    def scroll_to_timestamp_ms(self, position_ms: int) -> None:
        """Center the visible subtitle cue nearest to `position_ms` (handles seeks into silent gaps)."""
        self._force_next_scroll = False
        count = self._subtitle_model.rowCount()
        if count <= 0:
            return
        pos = max(0, int(position_ms))
        lo, hi = 0, count - 1
        best = 0
        while lo <= hi:
            mid = (lo + hi) // 2
            seg = self._subtitle_model.segment_at_row(mid)
            if seg is None:
                break
            if seg.start_ms <= pos:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1
        self._scroll_to_visible_row(best, hint=QAbstractItemView.ScrollHint.PositionAtCenter)

    def detach_follow_play(self) -> None:
        """Pause automatic follow-scroll when the user manually inspects earlier/later subtitles."""
        if self._programmatic_scroll:
            return
        self._stop_scroll_animation()
        if self._subtitle_model.total_segment_count == 0:
            return
        self._force_next_scroll = False
        if not self._follow_detached:
            self._follow_detached = True
            self._back_to_current_btn.setVisible(True)

    def reattach_follow_play(self, *, scroll: bool = True) -> None:
        """Re-enable sticky follow-play and optionally center the active subtitle cue."""
        self._follow_detached = False
        self._back_to_current_btn.setVisible(False)
        if not scroll:
            self._force_next_scroll = True
            return
        self._force_next_scroll = False
        raw_idx = self._subtitle_model.active_raw_index
        if raw_idx >= 0:
            vis_row = self._subtitle_model.visible_row_for_raw_index(raw_idx)
            if vis_row >= 0:
                self._scroll_to_visible_row(vis_row, hint=QAbstractItemView.ScrollHint.PositionAtCenter)

    def _on_scrollbar_action_triggered(self, _action: int) -> None:
        if not self._programmatic_scroll:
            self.detach_follow_play()

    # ------------------------------------------------------------------
    # ASR Controls, Hotwords/Glossary Binding & Single-Line Notice Strip
    # ------------------------------------------------------------------

    def _on_language_combo_changed(self, index: int) -> None:
        raw = self._language_combo.itemData(index)
        if isinstance(raw, str) and raw.strip():
            self._asr_language = raw.strip().lower()
            self.asr_language_changed.emit(self._asr_language)

    def _on_transcribe_clicked(self) -> None:
        if self._is_transcribing:
            self.cancel_transcribe_clicked.emit()
        else:
            self.transcribe_clicked.emit()

    def set_asr_language(self, lang: str) -> None:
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
        if self._bound_glossary_names:
            self._translate_glossary_status_action.setText(f"已绑定术语集：{'、'.join(self._bound_glossary_names)}")
        else:
            self._translate_glossary_status_action.setText("术语集：未绑定（点「热词」可绑定）")

    # ------------------------------------------------------------------
    # Bilingual AI Translation Controls & Display Mode
    # ------------------------------------------------------------------

    def _on_export_srt_triggered(self) -> None:
        self.export_srt_requested.emit()
        self.export_variant_requested.emit("srt", False)

    def _on_export_txt_triggered(self, include_timestamps: bool) -> None:
        self.export_txt_requested.emit(bool(include_timestamps))
        self.export_variant_requested.emit("txt", bool(include_timestamps))

    def _on_translate_clicked(self) -> None:
        if self._is_translating:
            self.cancel_translate_clicked.emit()
        else:
            self.translate_clicked.emit()

    def _refresh_translate_button_label(self) -> None:
        if self._is_translating:
            self._translate_btn.setText("取消翻译")
            self._translate_btn.setAccessibleName("取消当前 AI 字幕润色翻译")
        else:
            label = "AI 润色翻译"
            for mode_key, _menu_label, btn_label in TRANSLATION_MODE_OPTIONS:
                if mode_key == self._translation_mode:
                    label = btn_label
                    break
            self._translate_btn.setText(label)
            self._translate_btn.setAccessibleName(f"开始{label}")
        self._translate_btn.setProperty("translating", self._is_translating)
        repolish_widget(self._translate_btn)
        self._translate_btn.updateGeometry()

    def set_translation_mode(self, mode: SubtitleTranslationMode | str, *, emit_signal: bool = False) -> None:
        cleaned = str(mode).strip()
        if cleaned not in VALID_SUBTITLE_TRANSLATION_MODES:
            return
        typed_mode: SubtitleTranslationMode
        if cleaned == "polish_only":
            typed_mode = "polish_only"
        elif cleaned == "translate_only":
            typed_mode = "translate_only"
        else:
            typed_mode = "polish_and_translate"
        changed = typed_mode != self._translation_mode
        self._translation_mode = typed_mode
        for mk, act in self._translate_mode_actions.items():
            act.blockSignals(True)
            act.setChecked(mk == typed_mode)
            act.blockSignals(False)
        self._refresh_translate_button_label()
        if emit_signal and changed:
            self.translation_mode_changed.emit(typed_mode)

    def set_translation_providers(
        self,
        providers: Sequence[tuple[str, str, str, bool]],
        *,
        selected_provider_id: str = "",
        selected_model: str = "",
        default_provider_id: str = "",
    ) -> None:
        """Populate the translation options submenu from `(provider_id, display_name, model, is_loopback)`."""
        for old_act in self._translate_provider_actions:
            self._translate_provider_group.removeAction(old_act)
        self._translate_provider_actions.clear()
        self._translate_provider_menu.clear()

        entries = list(providers)
        valid_ids = {pid for pid, _name, _model, _local in entries}
        eff_selected = selected_provider_id.strip() if selected_provider_id.strip() in valid_ids else ""
        eff_model = selected_model.strip() if eff_selected else ""
        self._selected_translation_provider_id = eff_selected
        self._selected_translation_model = eff_model

        default_entry = next((item for item in entries if item[0] == default_provider_id.strip()), None)
        if default_entry is None and entries:
            default_entry = entries[0]

        if default_entry is not None:
            def_label = f"{default_entry[1]} · {default_entry[2]}" if default_entry[2].strip() else default_entry[1]
            auto_text = f"跟随默认设置（{def_label}）"
        else:
            auto_text = "跟随默认设置（未配置服务）"

        auto_act = QAction(auto_text, self._translate_provider_menu)
        auto_act.setCheckable(True)
        auto_act.setChecked(eff_selected == "")
        auto_act.setData(("", ""))
        auto_act.triggered.connect(lambda _checked=False: self._on_translation_provider_action_triggered("", ""))
        self._translate_provider_group.addAction(auto_act)
        self._translate_provider_menu.addAction(auto_act)
        self._translate_provider_actions.append(auto_act)

        if entries:
            self._translate_provider_menu.addSeparator()
            for pid, display_name, model_name, is_loopback in entries:
                clean_model = model_name.strip()
                suffix_parts: list[str] = []
                if clean_model:
                    suffix_parts.append(clean_model)
                else:
                    suffix_parts.append("未填模型")
                if is_loopback:
                    suffix_parts.append("本机")
                label = f"{display_name}（{' · '.join(suffix_parts)}）"
                act = QAction(label, self._translate_provider_menu)
                act.setCheckable(True)
                act.setChecked(pid == eff_selected)
                act.setData((pid, clean_model))
                act.triggered.connect(
                    lambda _checked=False, p=pid, m=clean_model: self._on_translation_provider_action_triggered(p, m)
                )
                self._translate_provider_group.addAction(act)
                self._translate_provider_menu.addAction(act)
                self._translate_provider_actions.append(act)
        else:
            self._translate_provider_menu.addSeparator()
            empty_act = QAction("尚未配置已启用的 LLM 服务", self._translate_provider_menu)
            empty_act.setEnabled(False)
            self._translate_provider_menu.addAction(empty_act)

        active_entry = next((item for item in entries if item[0] == eff_selected), None) if eff_selected else None
        resolved = active_entry or default_entry
        if resolved is not None:
            r_name = resolved[1]
            r_model = (eff_model if active_entry is not None and eff_model else resolved[2]).strip()
            summary = f"{r_name} · {r_model}" if r_model else r_name
            short = summary if len(summary) <= 24 else summary[:23] + "…"
            self._translate_provider_menu.setTitle(f"翻译模型：{short}")
            self._translate_btn.setToolTip(
                f"当前翻译服务：{summary}\n调用已配置的大模型服务并结合绑定术语集执行字幕润色与翻译"
            )
        else:
            self._translate_provider_menu.setTitle("翻译模型：未配置")
            self._translate_btn.setToolTip("调用已配置的大模型服务并结合绑定术语集执行两阶段日文润色与中文翻译")

    def _on_translation_provider_action_triggered(self, provider_id: str, model: str) -> None:
        self._selected_translation_provider_id = provider_id.strip()
        self._selected_translation_model = model.strip() if self._selected_translation_provider_id else ""
        self.translation_provider_changed.emit(self._selected_translation_provider_id, self._selected_translation_model)

    def _on_display_mode_combo_changed(self, index: int) -> None:
        raw = self._display_mode_combo.itemData(index)
        if isinstance(raw, str) and raw in VALID_SUBTITLE_DISPLAY_MODES:
            self.set_display_mode(raw, emit_signal=True)

    def set_display_mode(self, mode: SubtitleDisplayMode | str, *, emit_signal: bool = False) -> None:
        cleaned = str(mode).strip()
        if cleaned not in VALID_SUBTITLE_DISPLAY_MODES:
            return
        typed_mode: SubtitleDisplayMode
        if cleaned == "original":
            typed_mode = "original"
        elif cleaned == "translation_only":
            typed_mode = "translation_only"
        elif cleaned == "bilingual_src_top":
            typed_mode = "bilingual_src_top"
        else:
            typed_mode = "bilingual_tgt_top"
        changed = typed_mode != self._display_mode
        self._display_mode = typed_mode
        self._display_mode_combo.blockSignals(True)
        idx = self._display_mode_combo.findData(typed_mode)
        if idx >= 0:
            self._display_mode_combo.setCurrentIndex(idx)
        self._display_mode_combo.blockSignals(False)
        self._subtitle_delegate.invalidate_size_cache()
        self._subtitle_model.set_display_mode(typed_mode)
        self._subtitle_view.scheduleDelayedItemsLayout()
        vp = self._subtitle_view.viewport()
        if vp is not None:
            vp.update()
        if emit_signal and changed:
            self.display_mode_changed.emit(typed_mode)

    def update_translation_state(self, state: object) -> None:
        """Update AI polish/translate controls and progress card from `TranslationStateSnapshot`."""
        active = bool(getattr(state, "active", False))
        completed_batches = max(0, int(getattr(state, "completed_batches", 0) or 0))
        total_batches = max(0, int(getattr(state, "total_batches", 0) or 0))
        completed_segments = max(0, int(getattr(state, "completed_segments", 0) or 0))
        total_segments = max(0, int(getattr(state, "total_segments", 0) or 0))
        raw_failed = getattr(state, "failed_batch_indices", ())
        failed = tuple(int(x) for x in raw_failed) if isinstance(raw_failed, Sequence) else ()
        status_text = str(getattr(state, "status_text", "") or "").strip()

        self._is_translating = active
        self._failed_batch_indices = failed
        self._refresh_translate_button_label()
        self._translate_retry_btn.setVisible((not active) and bool(failed))
        self._sync_compact_action_rows()
        if failed:
            self._translate_retry_btn.setToolTip(f"重试上次失败的 {len(failed)} 个字幕翻译批次")

        show_box = active or bool(failed)
        self._translation_progress_box.setVisible(show_box)
        if not show_box:
            if self._translation_progress_bar.maximum() != 100:
                self._translation_progress_bar.setRange(0, 100)
            self._translation_progress_bar.setValue(0)
            return

        if active and total_batches <= 0 and total_segments <= 0:
            if self._translation_progress_bar.maximum() != 0:
                self._translation_progress_bar.setRange(0, 0)
        else:
            if self._translation_progress_bar.maximum() != 100:
                self._translation_progress_bar.setRange(0, 100)
            if total_segments > 0:
                pct = max(0, min(100, int(round((completed_segments / float(total_segments)) * 100.0))))
            elif total_batches > 0:
                pct = max(0, min(100, int(round((completed_batches / float(total_batches)) * 100.0))))
            else:
                pct = 0
            self._translation_progress_bar.setValue(pct)

        if status_text:
            line = status_text
        elif active and total_batches > 0:
            line = f"AI 润色翻译中 · {completed_batches}/{total_batches} 批（{completed_segments}/{total_segments} 句）"
        elif failed:
            line = f"AI 翻译存在 {len(failed)} 个失败批次（可点击「重试」）"
        else:
            line = "正在进行 AI 润色/翻译..."
        self._translation_progress_label.set_full_text(line)
        self._translation_progress_label.setToolTip(line)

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
        self._sync_compact_action_rows()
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

    def set_notice(
        self,
        message: str,
        *,
        show_model_hub_button: bool = False,
        show_llm_settings_button: bool = False,
        show_logs_button: bool = False,
    ) -> None:
        """Display a strictly single-line elided status or error banner inside the right sidebar."""
        single_line = " ".join(str(message or "").split()).strip()
        if not single_line:
            self.clear_notice()
            return
        self._notice_bar.setProperty("errorTone", bool(show_logs_button))
        repolish_widget(self._notice_bar)
        self._notice_label.set_full_text(single_line)
        self._notice_label.setToolTip(single_line)
        self._notice_action_btn.setVisible(bool(show_model_hub_button))
        self._notice_llm_btn.setVisible(bool(show_llm_settings_button))
        self._notice_logs_btn.setVisible(bool(show_logs_button))
        self._notice_bar.setVisible(True)

    def clear_notice(self) -> None:
        self._notice_bar.setVisible(False)
        self._notice_label.set_full_text("")
        self._notice_label.setToolTip("")
        self._notice_action_btn.setVisible(False)
        self._notice_llm_btn.setVisible(False)
        self._notice_logs_btn.setVisible(False)

    def update_asr_state(self, state: AsrStateSnapshot) -> None:
        next_transcribing = bool(state.active)
        prev_prop = bool(self._transcribe_btn.property("transcribing"))
        self._is_transcribing = next_transcribing
        next_text = "取消识别" if next_transcribing else "开始 AI 识别"
        if self._transcribe_btn.text() != next_text:
            self._transcribe_btn.setText(next_text)
        next_accessible = "取消当前 AI 字幕识别" if next_transcribing else "开始 AI 字幕识别"
        if self._transcribe_btn.accessibleName() != next_accessible:
            self._transcribe_btn.setAccessibleName(next_accessible)
        if prev_prop != next_transcribing:
            self._transcribe_btn.setProperty("transcribing", next_transcribing)
            repolish_widget(self._transcribe_btn)
            self._transcribe_btn.updateGeometry()

        show_box = bool(state.active or state.queue_length > 0 or state.queue_paused)
        self._progress_box.setVisible(show_box)
        if not show_box:
            if self._progress_bar.maximum() != 100:
                self._progress_bar.setRange(0, 100)
            self._progress_bar.setValue(0)
            return

        if state.queue_paused:
            self._pause_queue_btn.setText("继续")
            self._pause_queue_btn.setAccessibleName("继续字幕识别队列")
            self._pause_queue_btn.setToolTip("解除队列暂停，按原顺序继续串行识别等待中的视频")
        else:
            self._pause_queue_btn.setText("暂停")
            self._pause_queue_btn.setAccessibleName("暂停字幕识别队列")
            self._pause_queue_btn.setToolTip("暂停队列：当前识别完成后停止派发后续等待任务，不丢失等待列表")

        is_indeterminate = (
            state.active and state.progress_ratio <= 0.0 and (state.processed_ms <= 0 or state.total_ms <= 0)
        )
        if is_indeterminate:
            if self._progress_bar.maximum() != 0:
                self._progress_bar.setRange(0, 0)
        else:
            if self._progress_bar.maximum() != 100:
                self._progress_bar.setRange(0, 100)
            pct = max(0, min(100, int(round(state.progress_ratio * 100)))) if state.active else 0
            self._progress_bar.setValue(pct)

        if state.queue_paused and not state.active:
            paused_line = f"⏸ 队列已暂停 · 剩余 {state.queue_length}"
            self._progress_label.set_full_text(paused_line)
            self._progress_label.setToolTip(paused_line)
            return
        queue_note = f" · 队列剩余 {state.queue_length}" if state.queue_length > 0 else ""
        pause_note = " · 当前完成后暂停" if (state.queue_paused and state.active) else ""
        pct_text = max(0, min(100, int(round(state.progress_ratio * 100)))) if state.active else 0
        text = state.status_text or (f"正在识别... {pct_text}%" if state.active else "等待任务排队中")
        full_line = f"{text}{queue_note}{pause_note}"
        self._progress_label.set_full_text(full_line)
        self._progress_label.setToolTip(full_line)

    def _on_timeline_filter_changed(self, text: str) -> None:
        self._subtitle_model.set_filter_query(text)
        self._update_segment_count_label()

    def _update_segment_count_label(self) -> None:
        total = self._subtitle_model.total_segment_count
        shown = self._subtitle_model.rowCount()
        if self._timeline_filter.text().strip():
            self._segment_count_label.setText(f"命中 {shown:,} / {total:,} 条字幕")
        else:
            self._segment_count_label.setText(f"共 {total:,} 条字幕")

    def _on_subtitle_row_clicked(self, index: QModelIndex) -> None:
        if not index.isValid():
            return
        seg = index.data(int(SubtitleRoles.SEGMENT))
        if not isinstance(seg, TranscriptSegment):
            return
        raw_idx_obj = index.data(int(SubtitleRoles.RAW_INDEX))
        raw_idx = (
            raw_idx_obj if isinstance(raw_idx_obj, int) else self._subtitle_model.raw_index_for_visible_row(index.row())
        )
        self._follow_detached = False
        self._force_next_scroll = False
        self._back_to_current_btn.setVisible(False)
        if raw_idx >= 0:
            vis_row = self._subtitle_model.set_active_raw_index(raw_idx)
            if vis_row >= 0:
                self._ensure_row_anchored_without_jump(vis_row)
        self.segment_clicked.emit(seg)

    def build_edit_segment_dialog(
        self,
        segment: TranscriptSegment,
        parent: QWidget | None = None,
    ) -> SubtitleSegmentEditDialog:
        """Build a themed inline edit dialog for `segment` (testable without blocking `exec()`)."""
        return SubtitleSegmentEditDialog(
            segment=segment,
            theme=self._theme,
            parent=parent if parent is not None else self,
        )

    def open_edit_segment_dialog(self, index: QModelIndex) -> bool:
        """Open inline subtitle edit dialog on double-click or context-menu trigger."""
        if not index.isValid():
            return False
        seg = index.data(int(SubtitleRoles.SEGMENT))
        if not isinstance(seg, TranscriptSegment):
            return False
        dlg = self.build_edit_segment_dialog(seg, self)
        try:
            code = dlg.exec()
            if code != int(QDialog.DialogCode.Accepted):
                return False
            if dlg.revert_requested:
                self.revert_segment_requested.emit(seg.index)
                return True
            eff_pol, eff_trans = dlg.result_values()
            if eff_pol is not None or eff_trans is not None:
                self.edit_segment_requested.emit(seg.index, eff_pol, eff_trans)
                return True
            return False
        finally:
            dlg.deleteLater()

    def build_subtitle_context_menu(self, index: QModelIndex) -> QMenu | None:
        """Construct the timeline row context menu (jump, edit, retranslate, revert, copy)."""
        if not index.isValid():
            return None
        seg = index.data(int(SubtitleRoles.SEGMENT))
        if not isinstance(seg, TranscriptSegment):
            return None
        pidx = QPersistentModelIndex(index)
        menu = QMenu(self)

        act_jump = QAction("跳转到此处播放", menu)
        act_jump.triggered.connect(
            lambda _checked=False, target=pidx: (
                self._on_subtitle_row_clicked(self._subtitle_model.index(target.row(), target.column()))
                if target.isValid()
                else None
            )
        )
        act_edit = QAction("编辑字幕文本", menu)
        act_edit.triggered.connect(
            lambda _checked=False, target=pidx: (
                self.open_edit_segment_dialog(self._subtitle_model.index(target.row(), target.column()))
                if target.isValid()
                else None
            )
        )
        act_retranslate = QAction("重译此句", menu)
        act_retranslate.triggered.connect(
            lambda _checked=False, seg_idx=seg.index: self.retranslate_segments_requested.emit((seg_idx,))
        )
        act_revert = QAction("恢复原始转写", menu)
        act_revert.setEnabled(seg.has_polish or seg.has_translation)
        act_revert.triggered.connect(
            lambda _checked=False, seg_idx=seg.index: self.revert_segment_requested.emit(seg_idx)
        )

        act_copy_text = QAction("复制字幕文本", menu)
        act_copy_text.triggered.connect(lambda _checked=False, s=seg: self._copy_to_clipboard(s.effective_source_text))
        act_copy_ts = QAction("复制 [HH:MM:SS] 字幕", menu)
        act_copy_ts.triggered.connect(
            lambda _checked=False, s=seg: self._copy_to_clipboard(
                f"[{format_time_hms(s.start_ms)}] {s.effective_source_text}"
            )
        )

        menu.addAction(act_jump)
        menu.addSeparator()
        menu.addAction(act_edit)
        menu.addAction(act_retranslate)
        menu.addAction(act_revert)
        menu.addSeparator()
        menu.addAction(act_copy_text)
        menu.addAction(act_copy_ts)
        if seg.has_translation:
            act_copy_bi = QAction("复制双语字幕", menu)
            act_copy_bi.triggered.connect(
                lambda _checked=False, s=seg: self._copy_to_clipboard(
                    f"{s.translated_text.strip()}\n{s.effective_source_text}"
                )
            )
            menu.addAction(act_copy_bi)
        return menu

    def _on_subtitle_context_menu(self, pos: QPoint) -> None:
        index = self._subtitle_view.indexAt(pos)
        menu = self.build_subtitle_context_menu(index)
        if menu is None:
            return
        try:
            viewport = self._subtitle_view.viewport()
            if viewport is not None:
                with contextlib.suppress(RuntimeError):
                    menu.exec(viewport.mapToGlobal(pos))
        finally:
            menu.deleteLater()

    @staticmethod
    def _copy_to_clipboard(text: str) -> None:
        cb = QGuiApplication.clipboard()
        if cb is not None:
            cb.setText(text)

    # ------------------------------------------------------------------
    # Tab 2: Cross-File Mandarin FTS5 Search
    # ------------------------------------------------------------------

    def _on_cross_search_text_changed(self, _text: str) -> None:
        self._cross_search_timer.start()

    def _emit_cross_search(self) -> None:
        self.search_query_requested.emit(self._cross_search_input.text().strip())

    def trigger_cross_search_immediate(self) -> None:
        self._cross_search_timer.stop()
        self._emit_cross_search()

    def set_search_results(self, query: str, hits: Sequence[SubtitleSearchHit]) -> None:
        self._search_model.set_hits(hits)
        if not query.strip():
            self._hit_count_label.setText("输入关键词检索全部已识别视频")
        elif not hits:
            self._hit_count_label.setText(f"未找到包含「{query.strip()}」的字幕记录")
        else:
            self._hit_count_label.setText(f"找到 {len(hits):,} 条跨视频命中（点击直跳播放）")

    def _on_search_hit_clicked(self, index: QModelIndex) -> None:
        if not index.isValid():
            return
        hit = index.data(int(SearchHitRoles.HIT))
        if isinstance(hit, SubtitleSearchHit):
            self.search_hit_clicked.emit(hit)


__all__ = [
    "CROSS_SEARCH_DEBOUNCE_MS",
    "DISPLAY_MODE_OPTIONS",
    "SEARCH_HIT_ROW_HEIGHT",
    "SUBTITLE_ROW_MIN_HEIGHT",
    "TRANSLATION_MODE_OPTIONS",
    "SearchHitDelegate",
    "SearchHitListModel",
    "SearchHitRoles",
    "SubtitleItemDelegate",
    "SubtitleListModel",
    "SubtitleRightSidebar",
    "SubtitleRoles",
    "SubtitleSegmentEditDialog",
    "format_search_hit_snippets",
    "resolve_segment_card_lines",
]
