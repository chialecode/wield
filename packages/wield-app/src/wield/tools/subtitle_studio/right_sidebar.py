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
from PySide6.QtGui import QAction, QColor, QFont, QFontMetrics, QGuiApplication, QKeyEvent, QPainter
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
from wield.tools.subtitle_studio.file_model import parse_theme_color
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.widgets import repolish_widget

CROSS_SEARCH_DEBOUNCE_MS = 200
SUBTITLE_ROW_MIN_HEIGHT = 54
SEARCH_HIT_ROW_HEIGHT = 62


class SubtitleRoles(IntEnum):
    """Custom `Qt.ItemDataRole` keys for `SubtitleListModel`."""

    SEGMENT = int(Qt.ItemDataRole.UserRole) + 1
    TIMESTAMP_TEXT = int(Qt.ItemDataRole.UserRole) + 2
    SUBTITLE_TEXT = int(Qt.ItemDataRole.UserRole) + 3
    RAW_INDEX = int(Qt.ItemDataRole.UserRole) + 4
    IS_ACTIVE = int(Qt.ItemDataRole.UserRole) + 5


class SearchHitRoles(IntEnum):
    """Custom `Qt.ItemDataRole` keys for `SearchHitListModel`."""

    HIT = int(Qt.ItemDataRole.UserRole) + 1
    DISPLAY_NAME = int(Qt.ItemDataRole.UserRole) + 2
    TIMESTAMP_TEXT = int(Qt.ItemDataRole.UserRole) + 3
    SNIPPET_TEXT = int(Qt.ItemDataRole.UserRole) + 4


class SubtitleListModel(QAbstractListModel):
    """Virtualized streaming `QAbstractListModel` for thousands of timestamped subtitle segments."""

    def __init__(self, *, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._segments: list[TranscriptSegment] = []
        self._visible_indices: list[int] | None = None  # None when unfiltered (direct O(1) mapping)
        self._filter_query: str = ""
        self._active_raw_index: int = -1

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
        self._active_raw_index = -1
        self._rebuild_filter_indices_locked()
        self.endResetModel()

    def clear(self) -> None:
        self.set_segments(())

    def append_segment(self, segment: TranscriptSegment) -> int:
        """Append or update a streaming segment live with zero full-list flicker."""
        for raw_idx, existing in enumerate(self._segments):
            if existing.index == segment.index:
                self._segments[raw_idx] = segment
                vis_row = self.visible_row_for_raw_index(raw_idx)
                if vis_row >= 0:
                    idx = self.index(vis_row, 0)
                    self.dataChanged.emit(idx, idx)
                elif self._matches_filter(segment):
                    self._rebuild_with_reset()
                return raw_idx

        raw_idx = len(self._segments)
        if self._visible_indices is None:
            self.beginInsertRows(QModelIndex(), raw_idx, raw_idx)
            self._segments.append(segment)
            self.endInsertRows()
            return raw_idx

        self._segments.append(segment)
        if self._matches_filter(segment):
            vis_row = len(self._visible_indices)
            self.beginInsertRows(QModelIndex(), vis_row, vis_row)
            self._visible_indices.append(raw_idx)
            self.endInsertRows()
        return raw_idx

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
        return self._filter_query in segment.text.lower() or self._filter_query in format_time_hms(segment.start_ms)

    def _rebuild_filter_indices_locked(self) -> None:
        if not self._filter_query:
            self._visible_indices = None
            return
        self._visible_indices = [idx for idx, seg in enumerate(self._segments) if self._matches_filter(seg)]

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
        if role == int(Qt.ItemDataRole.DisplayRole):
            return f"{ts} {seg.text}"
        if role == int(Qt.ItemDataRole.ToolTipRole):
            return f"[{format_time_hms(seg.start_ms)} - {format_time_hms(seg.end_ms)}]\n{seg.text}"
        if role == int(SubtitleRoles.SEGMENT):
            return seg
        if role == int(SubtitleRoles.TIMESTAMP_TEXT):
            return ts
        if role == int(SubtitleRoles.SUBTITLE_TEXT):
            return seg.text
        if role == int(SubtitleRoles.RAW_INDEX):
            return raw_idx
        if role == int(SubtitleRoles.IS_ACTIVE):
            return raw_idx == self._active_raw_index
        return None


class SubtitleItemDelegate(QStyledItemDelegate):
    """Fluent delegate drawing monospace `[HH:MM:SS]` + wrapped Mandarin text via `WieldTheme` tokens."""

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
        self._size_cache: dict[tuple[str, int], QSize] = {}
        self._cached_font_key: str = ""
        self._cached_fm: QFontMetrics | None = None

    def set_view(self, view: QAbstractItemView | None) -> None:
        self._view = view
        self.invalidate_size_cache()

    def invalidate_size_cache(self) -> None:
        self._size_cache.clear()
        self._cached_font_key = ""
        self._cached_fm = None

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

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> QSize:
        text = str(index.data(int(SubtitleRoles.SUBTITLE_TEXT)) or "")
        vp_w = self._viewport_width(option)
        avail_w = max(140, vp_w - 32) if vp_w > 40 else 260

        font_key = option.font.key()
        if font_key != self._cached_font_key or self._cached_fm is None:
            self._size_cache.clear()
            self._cached_font_key = font_key
            self._cached_fm = QFontMetrics(self._text_font(option.font, True))

        cache_key = (text, avail_w)
        cached = self._size_cache.get(cache_key)
        if cached is not None:
            return QSize(cached)

        bounds = self._cached_fm.boundingRect(QRect(0, 0, avail_w, 10_000), Qt.TextFlag.TextWordWrap, text)
        height = max(SUBTITLE_ROW_MIN_HEIGHT, bounds.height() + 38)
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

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        rect = option.rect
        card_rect = QRectF(rect.x() + 4, rect.y() + 2, max(0, rect.width() - 8), max(0, rect.height() - 4))

        if is_active or is_selected:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(parse_theme_color(tokens.surface_selected))
            painter.drawRoundedRect(card_rect, 8.0, 8.0)
            if is_active:
                painter.setBrush(parse_theme_color(tokens.accent_primary))
                bar_h = max(14.0, card_rect.height() - 18.0)
                bar_y = card_rect.y() + (card_rect.height() - bar_h) / 2.0
                painter.drawRoundedRect(QRectF(card_rect.x() + 2.0, bar_y, 2.0, bar_h), 1.0, 1.0)
        elif is_hovered:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(parse_theme_color(tokens.surface_hover))
            painter.drawRoundedRect(card_rect, 8.0, 8.0)

        left = int(card_rect.x()) + 12
        width = max(40, int(card_rect.width()) - 22)

        # Monospace timestamp line
        ts_font = self._mono_font(option.font)
        painter.setFont(ts_font)
        painter.setPen(QColor(tokens.text_primary if is_active else tokens.text_muted))
        ts_rect = QRect(left, int(card_rect.y()) + 6, width, 16)
        ts_prefix = "▶ " if is_active else ""
        painter.drawText(
            ts_rect,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            f"{ts_prefix}[{format_time_hms(seg.start_ms)}]",
        )

        # Mandarin subtitle text
        txt_font = self._text_font(option.font, is_active)
        painter.setFont(txt_font)
        painter.setPen(QColor(tokens.text_primary))
        txt_rect = QRect(left, int(card_rect.y()) + 24, width, max(18, int(card_rect.height()) - 28))
        painter.drawText(
            txt_rect,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap,
            seg.text,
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
        if role == int(Qt.ItemDataRole.DisplayRole):
            return f"{hit.display_name} {ts} {hit.text}"
        if role == int(Qt.ItemDataRole.ToolTipRole):
            return f"{hit.display_name} {ts}\n{hit.text}"
        if role == int(SearchHitRoles.HIT):
            return hit
        if role == int(SearchHitRoles.DISPLAY_NAME):
            return hit.display_name
        if role == int(SearchHitRoles.TIMESTAMP_TEXT):
            return ts
        if role == int(SearchHitRoles.SNIPPET_TEXT):
            return hit.text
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
        card_rect = QRectF(rect.x() + 4, rect.y() + 2, max(0, rect.width() - 8), max(0, rect.height() - 4))
        if is_selected:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(parse_theme_color(tokens.surface_selected))
            painter.drawRoundedRect(card_rect, 8.0, 8.0)
        elif is_hovered:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(parse_theme_color(tokens.surface_hover))
            painter.drawRoundedRect(card_rect, 8.0, 8.0)

        left = int(card_rect.x()) + 10
        right = int(card_rect.right()) - 10
        width = max(60, right - left)

        ts_text = f"[{format_time_hms(hit.start_ms)}]"
        ts_font = QFont(option.font)
        ts_font.setFamilies(["Cascadia Code", "Consolas", "monospace"])
        ts_font.setPixelSize(11)
        ts_font.setWeight(QFont.Weight.DemiBold)
        ts_fm = QFontMetrics(ts_font)
        ts_w = ts_fm.horizontalAdvance(ts_text) + 4

        # Line 1: Recording filename (left) + [HH:MM:SS] (right)
        name_font = QFont(option.font)
        name_font.setPixelSize(12)
        name_font.setWeight(QFont.Weight.DemiBold)
        name_fm = QFontMetrics(name_font)
        name_w = max(40, width - ts_w - 8)
        painter.setFont(name_font)
        painter.setPen(QColor(tokens.text_secondary))
        elided_name = name_fm.elidedText(hit.display_name, Qt.TextElideMode.ElideMiddle, name_w)
        painter.drawText(
            QRect(left, int(card_rect.y()) + 7, name_w, 18),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            elided_name,
        )

        painter.setFont(ts_font)
        painter.setPen(QColor(tokens.text_muted))
        painter.drawText(
            QRect(right - ts_w, int(card_rect.y()) + 7, ts_w, 18),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            ts_text,
        )

        # Line 2: Subtitle snippet
        snip_font = QFont(option.font)
        snip_font.setPixelSize(13)
        snip_fm = QFontMetrics(snip_font)
        painter.setFont(snip_font)
        painter.setPen(QColor(tokens.text_primary))
        elided_snip = snip_fm.elidedText(hit.text, Qt.TextElideMode.ElideRight, width)
        painter.drawText(
            QRect(left, int(card_rect.y()) + 29, width, 22),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            elided_snip,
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
    def asr_control_widgets(self) -> tuple[QWidget, ...]:
        return (
            self._asr_model_label,
            self._language_combo,
            self._hotwords_btn,
            self._transcribe_btn,
            self._missing_deps_btn,
            self._export_btn,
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

        # ---- Top ASR Control Panel (Model, Language, Hotwords, Start/Cancel CTA, Export) ----
        self._asr_card = QFrame(self)
        self._asr_card.setObjectName("SubtitleAsrControlCard")
        asr_layout = QVBoxLayout(self._asr_card)
        asr_layout.setContentsMargins(10, 8, 10, 8)
        asr_layout.setSpacing(6)

        row_meta = QHBoxLayout()
        row_meta.setContentsMargins(0, 0, 0, 0)
        row_meta.setSpacing(6)

        self._asr_model_label = _ElidedLabel("", max_width=400, parent=self._asr_card)
        self._asr_model_label.setObjectName("SubtitleAsrModelLabel")
        self._asr_model_label.setMinimumHeight(32)
        self._asr_model_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._asr_model_label.setAccessibleName("当前离线 ASR 模型")
        self._asr_model_label.setVisible(False)
        row_meta.addWidget(self._asr_model_label, 1)

        self._language_combo = QComboBox(self._asr_card)
        self._language_combo.setObjectName("SubtitleFlatComboBox")
        self._language_combo.setMinimumSize(56, 32)
        self._language_combo.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._language_combo.setCursor(Qt.CursorShape.PointingHandCursor)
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
        self._hotwords_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._hotwords_btn.setMinimumSize(46, 32)
        self._hotwords_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._hotwords_btn.setProperty("active", False)
        self._hotwords_btn.setProperty("promptSkipped", False)
        self._hotwords_btn.setAccessibleName("编辑本次识别热词与术语提示")
        self._hotwords_btn.setToolTip("编辑本次识别热词 / 绑定术语集（角色名、声优名与专有名词）")
        row_meta.addWidget(self._hotwords_btn, 0)
        asr_layout.addLayout(row_meta)

        row_cta = QHBoxLayout()
        row_cta.setContentsMargins(0, 0, 0, 0)
        row_cta.setSpacing(6)

        self._transcribe_btn = QPushButton("开始 AI 识别", self._asr_card)
        self._transcribe_btn.setObjectName("SubtitlePrimaryCta")
        self._transcribe_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._transcribe_btn.setMinimumSize(88, 32)
        self._transcribe_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._transcribe_btn.setProperty("transcribing", False)
        self._transcribe_btn.setAccessibleName("开始 AI 字幕识别")
        self._transcribe_btn.setToolTip("调用本地 L1 网关离线流式识别当前录播字幕")
        row_cta.addWidget(self._transcribe_btn, 1)

        self._missing_deps_btn = QPushButton("装组件", self._asr_card)
        self._missing_deps_btn.setObjectName("SubtitleWarnButton")
        self._missing_deps_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._missing_deps_btn.setMinimumSize(52, 32)
        self._missing_deps_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._missing_deps_btn.setAccessibleName("安装缺失的离线识别组件")
        self._missing_deps_btn.setToolTip("前往模型与组件中心下载 FFmpeg、VAD 或 ASR 模型")
        self._missing_deps_btn.setVisible(False)
        row_cta.addWidget(self._missing_deps_btn, 0)

        self._export_btn = _CompactToolButton("导出", self._asr_card)
        self._export_btn.setObjectName("SubtitleExportButton")
        self._export_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._export_btn.setMinimumSize(44, 32)
        self._export_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._export_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._export_btn.setAccessibleName("导出字幕文件")
        self._export_btn.setToolTip("将当前字幕导出为标准 .srt 或纯文本 .txt")
        self._export_menu = QMenu(self._export_btn)
        self._action_export_srt = QAction("导出标准 .srt 字幕", self._export_menu)
        self._action_export_txt = QAction("导出纯文本 .txt", self._export_menu)
        self._action_export_txt_ts = QAction("导出含时间戳 .txt", self._export_menu)
        self._export_menu.addAction(self._action_export_srt)
        self._export_menu.addAction(self._action_export_txt)
        self._export_menu.addAction(self._action_export_txt_ts)
        self._export_btn.setMenu(self._export_menu)
        row_cta.addWidget(self._export_btn, 0)

        asr_layout.addLayout(row_cta)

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
        t1_layout.setContentsMargins(10, 10, 10, 10)
        t1_layout.setSpacing(8)

        self._timeline_filter = QLineEdit(tab1)
        self._timeline_filter.setObjectName("SubtitleSearchInput")
        self._timeline_filter.setPlaceholderText("筛选当前字幕...")
        self._timeline_filter.setClearButtonEnabled(True)
        self._timeline_filter.setMinimumHeight(32)
        self._timeline_filter.setAccessibleName("筛选当前字幕")
        self._timeline_filter.setToolTip("在当前录播已识别的字幕中即时筛选关键词")
        t1_layout.addWidget(self._timeline_filter)

        meta_row = QHBoxLayout()
        meta_row.setContentsMargins(2, 0, 2, 0)
        meta_row.setSpacing(6)

        self._segment_count_label = QLabel("共 0 条字幕", tab1)
        self._segment_count_label.setObjectName("WieldMutedText")
        meta_row.addWidget(self._segment_count_label, 1)

        self._back_to_current_btn = QPushButton("回到当前播放", tab1)
        self._back_to_current_btn.setObjectName("SubtitleFollowButton")
        self._back_to_current_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._back_to_current_btn.setMinimumHeight(26)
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
        self._cross_search_input.setPlaceholderText("跨所有已识别录播搜索关键词...")
        self._cross_search_input.setClearButtonEnabled(True)
        self._cross_search_input.setMinimumHeight(32)
        self._cross_search_input.setAccessibleName("跨录播字幕全文检索")
        self._cross_search_input.setToolTip("在全部已转写录播的 FTS5 索引中搜索中文/英文关键词，点击命中直跳播放")
        t2_layout.addWidget(self._cross_search_input)

        self._hit_count_label = QLabel("输入关键词检索全部已识别录播", tab2)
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
        self._search_view.setAccessibleName("跨录播检索结果列表")
        t2_layout.addWidget(self._search_view, 1)

        self._tabs.addTab(tab1, "字幕时间轴")
        self._tabs.addTab(tab2, "跨录播搜索")
        layout.addWidget(self._tabs, 1)

    def _wire_signals(self) -> None:
        self._language_combo.currentIndexChanged.connect(self._on_language_combo_changed)
        self._hotwords_btn.clicked.connect(self.open_hotwords_dialog)
        self._transcribe_btn.clicked.connect(self._on_transcribe_clicked)
        self._missing_deps_btn.clicked.connect(lambda: self.open_module_requested.emit("model_hub"))
        self._action_export_srt.triggered.connect(self.export_srt_requested.emit)
        self._action_export_txt.triggered.connect(lambda: self.export_txt_requested.emit(False))
        self._action_export_txt_ts.triggered.connect(lambda: self.export_txt_requested.emit(True))
        self._notice_action_btn.clicked.connect(lambda: self.open_module_requested.emit("model_hub"))
        self._notice_logs_btn.clicked.connect(lambda: self.open_module_requested.emit("settings_center:logs"))
        self._notice_dismiss_btn.clicked.connect(self.clear_notice)

        self._timeline_filter.textChanged.connect(self._on_timeline_filter_changed)
        self._subtitle_view.clicked.connect(self._on_subtitle_row_clicked)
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

    def append_streaming_segment(self, segment: TranscriptSegment) -> None:
        """Append a live SSE subtitle segment to the timeline without resetting scroll."""
        self._subtitle_model.append_segment(segment)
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

    def set_notice(
        self,
        message: str,
        *,
        show_model_hub_button: bool = False,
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
        self._notice_logs_btn.setVisible(bool(show_logs_button))
        self._notice_bar.setVisible(True)

    def clear_notice(self) -> None:
        self._notice_bar.setVisible(False)
        self._notice_label.set_full_text("")
        self._notice_label.setToolTip("")
        self._notice_action_btn.setVisible(False)
        self._notice_logs_btn.setVisible(False)

    def update_asr_state(self, state: AsrStateSnapshot) -> None:
        self._is_transcribing = bool(state.active)
        self._transcribe_btn.setText("取消识别" if self._is_transcribing else "开始 AI 识别")
        self._transcribe_btn.setAccessibleName("取消当前 AI 字幕识别" if self._is_transcribing else "开始 AI 字幕识别")
        self._transcribe_btn.setProperty("transcribing", self._is_transcribing)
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
            self._pause_queue_btn.setToolTip("解除队列暂停，按原顺序继续串行识别等待中的录播")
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

    def _on_subtitle_context_menu(self, pos: QPoint) -> None:
        index = self._subtitle_view.indexAt(pos)
        if not index.isValid():
            return
        seg = index.data(int(SubtitleRoles.SEGMENT))
        if not isinstance(seg, TranscriptSegment):
            return
        pidx = QPersistentModelIndex(index)
        menu = QMenu(self)
        try:
            act_jump = QAction("跳转到此处播放", menu)
            act_jump.triggered.connect(
                lambda _checked=False, target=pidx: (
                    self._on_subtitle_row_clicked(self._subtitle_model.index(target.row(), target.column()))
                    if target.isValid()
                    else None
                )
            )
            act_copy_text = QAction("复制字幕文本", menu)
            act_copy_text.triggered.connect(lambda _checked=False, s=seg: self._copy_to_clipboard(s.text))
            act_copy_ts = QAction("复制 [HH:MM:SS] 字幕", menu)
            act_copy_ts.triggered.connect(
                lambda _checked=False, s=seg: self._copy_to_clipboard(f"[{format_time_hms(s.start_ms)}] {s.text}")
            )
            menu.addAction(act_jump)
            menu.addSeparator()
            menu.addAction(act_copy_text)
            menu.addAction(act_copy_ts)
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
            self._hit_count_label.setText("输入关键词检索全部已识别录播")
        elif not hits:
            self._hit_count_label.setText(f"未找到包含「{query.strip()}」的字幕记录")
        else:
            self._hit_count_label.setText(f"找到 {len(hits):,} 条跨录播命中（点击直跳播放）")

    def _on_search_hit_clicked(self, index: QModelIndex) -> None:
        if not index.isValid():
            return
        hit = index.data(int(SearchHitRoles.HIT))
        if isinstance(hit, SubtitleSearchHit):
            self.search_hit_clicked.emit(hit)


__all__ = [
    "CROSS_SEARCH_DEBOUNCE_MS",
    "SEARCH_HIT_ROW_HEIGHT",
    "SUBTITLE_ROW_MIN_HEIGHT",
    "SearchHitDelegate",
    "SearchHitListModel",
    "SearchHitRoles",
    "SubtitleItemDelegate",
    "SubtitleListModel",
    "SubtitleRightSidebar",
    "SubtitleRoles",
]
