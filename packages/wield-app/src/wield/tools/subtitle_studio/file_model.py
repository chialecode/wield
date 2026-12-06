"""Virtualized Qt Model/View (`MediaFileListModel`) and 2-line Fluent delegate for 10,000+ recordings.

Backed by paginated SQLite WAL queries (`MediaStore.query_media_files` / `count_media_files`)
with a bounded LRU page cache so scrolling 10,000+ local Mandarin livestream recordings stays
smooth at 60fps with constant memory footprint and zero hardcoded hex colors.
"""

from __future__ import annotations

from collections import OrderedDict
from enum import IntEnum
import re

from PySide6.QtCore import (
    QAbstractListModel,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    QRect,
    QRectF,
    QSize,
    Qt,
)
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter
from PySide6.QtWidgets import QStyle, QStyledItemDelegate, QStyleOptionViewItem

from wield.core.media_store import MediaSortField, MediaStore
from wield.sdk.media_types import MediaFileEntry, TranscriptStatus
from wield.tools.subtitle_studio.controller import (
    format_duration_compact,
    format_file_size,
    status_display_label,
    status_symbol_glyph,
)
from wield.ui_kit.theme import WieldTheme

DEFAULT_PAGE_SIZE = 200
MAX_CACHED_PAGES = 32
MEDIA_ROW_HEIGHT = 56
_RGBA_RE = re.compile(
    r"^rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*(?:,\s*([0-9]*\.?[0-9]+)\s*)?\)$",
    re.IGNORECASE,
)


def parse_theme_color(color_str: str) -> QColor:
    """Parse `#RRGGBB`, `#AARRGGBB`, or CSS `rgba(r, g, b, a)` token strings into a valid `QColor`."""
    cleaned = color_str.strip()
    match = _RGBA_RE.match(cleaned)
    if match:
        r = max(0, min(255, int(match.group(1))))
        g = max(0, min(255, int(match.group(2))))
        b = max(0, min(255, int(match.group(3))))
        raw_alpha = match.group(4)
        alpha = max(0, min(255, round(float(raw_alpha) * 255))) if raw_alpha is not None else 255
        return QColor(r, g, b, alpha)
    return QColor(cleaned)


class MediaFileRoles(IntEnum):
    """Custom `Qt.ItemDataRole` keys exposed by `MediaFileListModel`."""

    ENTRY = int(Qt.ItemDataRole.UserRole) + 1
    MEDIA_KEY = int(Qt.ItemDataRole.UserRole) + 2
    DISPLAY_NAME = int(Qt.ItemDataRole.UserRole) + 3
    REL_PATH = int(Qt.ItemDataRole.UserRole) + 4
    STATUS = int(Qt.ItemDataRole.UserRole) + 5
    META_TEXT = int(Qt.ItemDataRole.UserRole) + 6
    BADGE_TEXT = int(Qt.ItemDataRole.UserRole) + 7
    BADGE_GLYPH = int(Qt.ItemDataRole.UserRole) + 8


def format_media_meta_line(entry: MediaFileEntry) -> str:
    """Build concise second-line metadata (`EXT · duration · size`)."""
    ext_tag = entry.ext.lstrip(".").upper() if entry.ext else "MEDIA"
    dur = format_duration_compact(entry.duration_ms)
    size = format_file_size(entry.size_bytes)
    return f"{ext_tag} · {dur} · {size}"


class MediaFileListModel(QAbstractListModel):
    """Paginated LRU-cached `QAbstractListModel` virtualizing 10,000+ `MediaFileEntry` rows."""

    def __init__(
        self,
        media_store: MediaStore,
        *,
        page_size: int = DEFAULT_PAGE_SIZE,
        max_cached_pages: int = MAX_CACHED_PAGES,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._store = media_store
        self._page_size = max(20, int(page_size))
        self._max_cached_pages = max(2, int(max_cached_pages))
        self._pages: OrderedDict[int, list[MediaFileEntry]] = OrderedDict()

        self._root_id: str | None = None
        self._query: str = ""
        self._status: TranscriptStatus | None = None
        self._ext: str | None = None
        self._sort_by: MediaSortField = "rel_path"
        self._descending: bool = False
        self._total_count: int = 0
        self._active_media_key: str | None = None

        self.refresh()

    @property
    def total_count(self) -> int:
        return self._total_count

    @property
    def cached_page_count(self) -> int:
        return len(self._pages)

    @property
    def root_id(self) -> str | None:
        return self._root_id

    @property
    def search_query(self) -> str:
        return self._query

    @property
    def status_filter(self) -> TranscriptStatus | None:
        return self._status

    @property
    def active_media_key(self) -> str | None:
        return self._active_media_key

    def set_active_media_key(self, media_key: str | None) -> None:
        if self._active_media_key == media_key:
            return
        self._active_media_key = media_key
        if self._total_count > 0:
            self.dataChanged.emit(self.index(0, 0), self.index(self._total_count - 1, 0))

    def set_filters(
        self,
        *,
        root_id: str | None = None,
        query: str | None = None,
        status: TranscriptStatus | None = None,
        ext: str | None = None,
        sort_by: MediaSortField | None = None,
        descending: bool | None = None,
        update_root: bool = False,
        update_status: bool = False,
        update_ext: bool = False,
    ) -> int:
        """Update active filter criteria and reset the virtualized model cleanly."""
        if update_root:
            self._root_id = root_id
        if query is not None:
            self._query = query.strip()
        if update_status:
            self._status = status
        if update_ext:
            self._ext = ext
        if sort_by is not None:
            self._sort_by = sort_by
        if descending is not None:
            self._descending = descending
        return self.refresh()

    def refresh(self) -> int:
        """Invalidate cached pages and recount matching rows from `MediaStore`."""
        self.beginResetModel()
        self._pages.clear()
        self._total_count = self._store.count_media_files(
            root_id=self._root_id,
            query=self._query,
            status=self._status,
            ext=self._ext,
        )
        self.endResetModel()
        return self._total_count

    def _load_page(self, page_index: int) -> list[MediaFileEntry]:
        cached = self._pages.get(page_index)
        if cached is not None:
            self._pages.move_to_end(page_index)
            return cached

        offset = page_index * self._page_size
        entries = self._store.query_media_files(
            root_id=self._root_id,
            query=self._query,
            status=self._status,
            ext=self._ext,
            sort_by=self._sort_by,
            descending=self._descending,
            limit=self._page_size,
            offset=offset,
        )
        self._pages[page_index] = entries
        self._pages.move_to_end(page_index)
        while len(self._pages) > self._max_cached_pages:
            self._pages.popitem(last=False)
        return entries

    def entry_at(self, row: int) -> MediaFileEntry | None:
        """Return `MediaFileEntry` at `row`, loading its 200-row SQLite page on demand."""
        if row < 0 or row >= self._total_count:
            return None
        page_idx, intra_idx = divmod(row, self._page_size)
        page = self._load_page(page_idx)
        if 0 <= intra_idx < len(page):
            return page[intra_idx]
        return None

    def collect_filtered_media_keys(self, *, limit: int = 500) -> list[str]:
        """Collect up to `limit` media keys matching the current filters for batch queueing."""
        entries = self._store.query_media_files(
            root_id=self._root_id,
            query=self._query,
            status=self._status,
            ext=self._ext,
            sort_by=self._sort_by,
            descending=self._descending,
            limit=max(1, int(limit)),
            offset=0,
        )
        return [entry.media_key for entry in entries]

    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:  # noqa: B008
        if parent.isValid():
            return 0
        return self._total_count

    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = int(Qt.ItemDataRole.DisplayRole)) -> object:
        if not index.isValid():
            return None
        entry = self.entry_at(index.row())
        if entry is None:
            return None

        if role == int(Qt.ItemDataRole.DisplayRole) or role == int(MediaFileRoles.DISPLAY_NAME):
            return entry.display_name
        if role == int(Qt.ItemDataRole.ToolTipRole):
            badge = status_display_label(entry.transcript_status, entry.segment_count)
            return f"{entry.rel_path}\n{format_media_meta_line(entry)} · {badge}"
        if role == int(MediaFileRoles.ENTRY):
            return entry
        if role == int(MediaFileRoles.MEDIA_KEY):
            return entry.media_key
        if role == int(MediaFileRoles.REL_PATH):
            return entry.rel_path
        if role == int(MediaFileRoles.STATUS):
            return entry.transcript_status
        if role == int(MediaFileRoles.META_TEXT):
            return format_media_meta_line(entry)
        if role == int(MediaFileRoles.BADGE_TEXT):
            return status_display_label(entry.transcript_status, entry.segment_count)
        if role == int(MediaFileRoles.BADGE_GLYPH):
            return status_symbol_glyph(entry.transcript_status)
        return None


class MediaFileItemDelegate(QStyledItemDelegate):
    """Crisp 2-line Win11 Fluent row renderer using strictly `WieldTheme` semantic tokens."""

    def __init__(self, theme: WieldTheme, *, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._theme = theme

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> QSize:
        del index
        return QSize(max(160, option.rect.width()), MEDIA_ROW_HEIGHT)

    def _badge_color(self, status: TranscriptStatus) -> QColor:
        tokens = self._theme.tokens
        if status == TranscriptStatus.COMPLETED:
            return QColor(tokens.status_ok)
        if status == TranscriptStatus.RUNNING:
            return QColor(tokens.accent_primary)
        if status == TranscriptStatus.QUEUED:
            return QColor(tokens.status_warn)
        if status == TranscriptStatus.FAILED:
            return QColor(tokens.status_err)
        return QColor(tokens.text_muted)

    def paint(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex
    ) -> None:
        entry = index.data(int(MediaFileRoles.ENTRY))
        if not isinstance(entry, MediaFileEntry):
            super().paint(painter, option, index)
            return

        tokens = self._theme.tokens
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        rect = option.rect
        card_rect = QRectF(rect.x() + 4, rect.y() + 2, max(0, rect.width() - 8), max(0, rect.height() - 4))
        is_selected = bool(option.state & QStyle.StateFlag.State_Selected)
        is_hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)

        model = index.model()
        is_active_media = isinstance(model, MediaFileListModel) and model.active_media_key == entry.media_key

        if is_selected or is_active_media:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(parse_theme_color(tokens.accent_subtle))
            painter.drawRoundedRect(card_rect, 6.0, 6.0)
            painter.setBrush(parse_theme_color(tokens.accent_primary))
            bar_h = max(16.0, card_rect.height() - 16.0)
            bar_y = card_rect.y() + (card_rect.height() - bar_h) / 2.0
            painter.drawRoundedRect(QRectF(card_rect.x() + 1.0, bar_y, 3.0, bar_h), 1.5, 1.5)
        elif is_hovered:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(parse_theme_color(tokens.surface_subtle))
            painter.drawRoundedRect(card_rect, 6.0, 6.0)

        # Row 1: Filename
        pad_x = 12
        content_left = int(card_rect.x()) + pad_x
        content_right = int(card_rect.right()) - 8
        content_width = max(40, content_right - content_left)

        title_font = QFont(option.font)
        title_font.setPixelSize(13)
        title_font.setWeight(QFont.Weight.DemiBold if (is_selected or is_active_media) else QFont.Weight.Normal)
        painter.setFont(title_font)
        painter.setPen(QColor(tokens.text_primary))
        title_fm = QFontMetrics(title_font)
        elided_title = title_fm.elidedText(entry.display_name, Qt.TextElideMode.ElideMiddle, content_width)
        title_rect = QRect(content_left, int(card_rect.y()) + 6, content_width, 20)
        painter.drawText(title_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, elided_title)

        # Row 2: Left metadata + Right status badge (icon/glyph + text, never color-only)
        meta_font = QFont(option.font)
        meta_font.setPixelSize(11)
        painter.setFont(meta_font)
        meta_fm = QFontMetrics(meta_font)

        glyph = status_symbol_glyph(entry.transcript_status)
        badge_label = f"{glyph} {status_display_label(entry.transcript_status, entry.segment_count)}"
        badge_text_w = meta_fm.horizontalAdvance(badge_label)
        badge_w = min(content_width // 2 + 24, badge_text_w + 12)
        badge_h = 18
        badge_x = content_right - badge_w
        badge_y = int(card_rect.y()) + 28

        badge_fg = self._badge_color(entry.transcript_status)
        badge_bg = QColor(badge_fg)
        badge_bg.setAlpha(28)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(badge_bg)
        painter.drawRoundedRect(QRectF(badge_x, badge_y, badge_w, badge_h), 4.0, 4.0)

        painter.setPen(badge_fg)
        badge_rect = QRect(badge_x + 5, badge_y, max(10, badge_w - 10), badge_h)
        elided_badge = meta_fm.elidedText(badge_label, Qt.TextElideMode.ElideRight, badge_rect.width())
        painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, elided_badge)

        meta_max_w = max(20, badge_x - content_left - 6)
        meta_text = format_media_meta_line(entry)
        elided_meta = meta_fm.elidedText(meta_text, Qt.TextElideMode.ElideRight, meta_max_w)
        painter.setPen(QColor(tokens.text_secondary))
        meta_rect = QRect(content_left, badge_y, meta_max_w, badge_h)
        painter.drawText(meta_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, elided_meta)

        painter.restore()


__all__ = [
    "DEFAULT_PAGE_SIZE",
    "MAX_CACHED_PAGES",
    "MEDIA_ROW_HEIGHT",
    "MediaFileItemDelegate",
    "MediaFileListModel",
    "MediaFileRoles",
    "format_media_meta_line",
    "parse_theme_color",
]
