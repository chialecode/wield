"""Virtualized Qt Models (`MediaFileListModel`, `MediaDirectoryTreeModel`) and Fluent delegates.

Backed by paginated SQLite WAL queries (`MediaStore.query_media_files`, `list_directory_counts`,
and `query_directory_files`) with a bounded LRU page cache so scrolling and expanding 10,000+
local livestream recordings stays smooth at 60fps with constant memory footprint and zero
hardcoded hex colors.
"""

from __future__ import annotations

from collections import OrderedDict
from enum import IntEnum
import os

from PySide6.QtCore import (
    QAbstractItemModel,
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
from PySide6.QtWidgets import QStyle, QStyledItemDelegate, QStyleOptionViewItem, QTreeView

from wield.core.media_store import DirectoryFileCount, LibraryRoot, MediaSortField, MediaStore
from wield.sdk.media_types import MediaFileEntry, TranscriptStatus
from wield.tools.subtitle_studio.controller import (
    format_duration_compact,
    format_file_size,
    status_display_label,
    status_symbol_glyph,
)
from wield.ui_kit.icons import render_svg_pixmap
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.tokens import WieldColorTokens
from wield.ui_kit.widgets import parse_token_color

DEFAULT_PAGE_SIZE = 200
MAX_CACHED_PAGES = 32
MEDIA_ROW_HEIGHT = 58
FOLDER_ROW_HEIGHT = 34
UNROOTED_FOLDER_LABEL = "未归属视频"

FolderKey = tuple[str | None, str]


def parse_theme_color(color_str: str) -> QColor:
    """Parse `#RRGGBB`, `#AARRGGBB`, or CSS `rgba(r, g, b, a)` token strings into a valid `QColor`."""
    return parse_token_color(color_str)


def _to_svg11_color(color_str: str) -> str:
    """Convert any semantic token color string into an SVG 1.1-safe `rgb(r,g,b)` color."""
    col = parse_theme_color(color_str)
    if col.isValid():
        return f"rgb({col.red()},{col.green()},{col.blue()})"
    return color_str.strip()


class MediaFileRoles(IntEnum):
    """Custom `Qt.ItemDataRole` keys exposed by `MediaFileListModel` and `MediaDirectoryTreeModel`."""

    ENTRY = int(Qt.ItemDataRole.UserRole) + 1
    MEDIA_KEY = int(Qt.ItemDataRole.UserRole) + 2
    DISPLAY_NAME = int(Qt.ItemDataRole.UserRole) + 3
    REL_PATH = int(Qt.ItemDataRole.UserRole) + 4
    STATUS = int(Qt.ItemDataRole.UserRole) + 5
    META_TEXT = int(Qt.ItemDataRole.UserRole) + 6
    BADGE_TEXT = int(Qt.ItemDataRole.UserRole) + 7
    BADGE_GLYPH = int(Qt.ItemDataRole.UserRole) + 8
    IS_FOLDER = int(Qt.ItemDataRole.UserRole) + 9
    FOLDER_PATH = int(Qt.ItemDataRole.UserRole) + 10
    FOLDER_ROOT_ID = int(Qt.ItemDataRole.UserRole) + 11
    FOLDER_REL_PATH = int(Qt.ItemDataRole.UserRole) + 12
    FOLDER_FILE_COUNT = int(Qt.ItemDataRole.UserRole) + 13
    IS_ROOT_FOLDER = int(Qt.ItemDataRole.UserRole) + 14


_FILE_DATA_ROLES: frozenset[int] = frozenset(
    {
        int(Qt.ItemDataRole.DisplayRole),
        int(Qt.ItemDataRole.ToolTipRole),
        int(Qt.ItemDataRole.AccessibleTextRole),
        int(MediaFileRoles.ENTRY),
        int(MediaFileRoles.MEDIA_KEY),
        int(MediaFileRoles.DISPLAY_NAME),
        int(MediaFileRoles.REL_PATH),
        int(MediaFileRoles.STATUS),
        int(MediaFileRoles.META_TEXT),
        int(MediaFileRoles.BADGE_TEXT),
        int(MediaFileRoles.BADGE_GLYPH),
    }
)


def format_media_meta_line(entry: MediaFileEntry) -> str:
    """Build concise second-line metadata (`EXT · duration · size`)."""
    ext_tag = entry.ext.lstrip(".").upper() if entry.ext else "MEDIA"
    dur = format_duration_compact(entry.duration_ms)
    size = format_file_size(entry.size_bytes)
    return f"{ext_tag} · {dur} · {size}"


def _status_badge_colors(
    tokens: WieldColorTokens,
    status: TranscriptStatus,
    *,
    on_active_card: bool = False,
) -> tuple[QColor, QColor]:
    """Return `(fg_color, pill_bg_color)` semantic colors for a media transcript status pill."""
    if status == TranscriptStatus.COMPLETED:
        return parse_token_color(tokens.status_ok), parse_token_color(tokens.status_ok_bg)
    if status == TranscriptStatus.RUNNING:
        bg_tok = tokens.accent_soft_hover if on_active_card else tokens.accent_soft
        return parse_token_color(tokens.accent_primary), parse_token_color(bg_tok)
    if status == TranscriptStatus.QUEUED:
        return parse_token_color(tokens.status_warn), parse_token_color(tokens.status_warn_bg)
    if status == TranscriptStatus.FAILED:
        return parse_token_color(tokens.status_err), parse_token_color(tokens.status_err_bg)
    bg_tok = tokens.surface_card if on_active_card else tokens.surface_subtle
    return parse_token_color(tokens.text_muted), parse_token_color(bg_tok)


def _status_badge_color(tokens: WieldColorTokens, status: TranscriptStatus) -> QColor:
    return _status_badge_colors(tokens, status)[0]


def _paint_media_file_card(
    painter: QPainter,
    option: QStyleOptionViewItem,
    entry: MediaFileEntry,
    tokens: WieldColorTokens,
    *,
    is_active_media: bool,
    inset_left: int = 8,
    inset_right: int = 8,
) -> None:
    """Render the shared 2-line Fluent media file card for both flat list and directory tree rows."""
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    rect = option.rect
    card_w = max(0, rect.width() - inset_left - inset_right)
    card_rect = QRectF(rect.x() + inset_left, rect.y() + 2, card_w, max(0, rect.height() - 4))
    is_selected = bool(option.state & QStyle.StateFlag.State_Selected)
    is_hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)

    if is_active_media:
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(parse_token_color(tokens.accent_soft))
        painter.drawRoundedRect(card_rect, 8.0, 8.0)
        painter.setBrush(parse_token_color(tokens.accent_primary))
        bar_h = max(18.0, card_rect.height() - 18.0)
        bar_y = card_rect.y() + (card_rect.height() - bar_h) / 2.0
        painter.drawRoundedRect(QRectF(card_rect.x() + 2.0, bar_y, 3.0, bar_h), 1.5, 1.5)
    elif is_selected:
        painter.setPen(parse_token_color(tokens.border_control))
        painter.setBrush(parse_token_color(tokens.surface_card))
        painter.drawRoundedRect(card_rect.adjusted(0.5, 0.5, -0.5, -0.5), 8.0, 8.0)
    elif is_hovered:
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(parse_token_color(tokens.surface_hover))
        painter.drawRoundedRect(card_rect, 8.0, 8.0)

    # Row 1: Filename
    pad_left = 12 if is_active_media else 10
    pad_right = 10
    content_left = int(card_rect.x()) + pad_left
    content_right = int(card_rect.right()) - pad_right
    content_width = max(40, content_right - content_left)

    title_font = QFont(option.font)
    title_font.setPixelSize(13)
    title_font.setWeight(QFont.Weight.DemiBold if (is_selected or is_active_media) else QFont.Weight.Normal)
    painter.setFont(title_font)
    painter.setPen(parse_token_color(tokens.text_primary))
    title_fm = QFontMetrics(title_font)
    elided_title = title_fm.elidedText(entry.display_name, Qt.TextElideMode.ElideMiddle, content_width)
    title_rect = QRect(content_left, int(card_rect.y()) + 7, content_width, 20)
    painter.drawText(title_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, elided_title)

    # Row 2: Left metadata + Right crisp semantic status pill
    meta_font = QFont(option.font)
    meta_font.setPixelSize(11)
    painter.setFont(meta_font)
    meta_fm = QFontMetrics(meta_font)

    pill_font = QFont(option.font)
    pill_font.setPixelSize(10)
    pill_font.setWeight(
        QFont.Weight.DemiBold if entry.transcript_status != TranscriptStatus.UNTRANSCRIBED else QFont.Weight.Medium
    )
    pill_fm = QFontMetrics(pill_font)

    glyph = status_symbol_glyph(entry.transcript_status)
    badge_label = f"{glyph} {status_display_label(entry.transcript_status, entry.segment_count)}"
    pill_pad_x = 6
    badge_text_w = pill_fm.horizontalAdvance(badge_label)
    badge_w = min(content_width // 2 + 24, badge_text_w + pill_pad_x * 2)
    badge_h = 18
    badge_x = content_right - badge_w
    badge_y = int(card_rect.y()) + 30

    badge_fg, badge_bg = _status_badge_colors(
        tokens,
        entry.transcript_status,
        on_active_card=is_active_media,
    )
    pill_rect = QRectF(float(badge_x), float(badge_y), float(badge_w), float(badge_h))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(badge_bg)
    painter.drawRoundedRect(pill_rect, 9.0, 9.0)

    painter.setFont(pill_font)
    painter.setPen(badge_fg)
    text_inner_rect = QRect(badge_x + pill_pad_x, badge_y, max(8, badge_w - pill_pad_x * 2), badge_h)
    elided_badge = pill_fm.elidedText(badge_label, Qt.TextElideMode.ElideRight, text_inner_rect.width())
    painter.drawText(text_inner_rect, Qt.AlignmentFlag.AlignCenter, elided_badge)

    meta_max_w = max(20, badge_x - content_left - 8)
    meta_text = format_media_meta_line(entry)
    painter.setFont(meta_font)
    elided_meta = meta_fm.elidedText(meta_text, Qt.TextElideMode.ElideRight, meta_max_w)
    painter.setPen(parse_token_color(tokens.text_secondary if is_active_media else tokens.text_muted))
    meta_rect = QRect(content_left, badge_y, meta_max_w, badge_h)
    painter.drawText(meta_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, elided_meta)

    painter.restore()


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
        new_total = self._store.count_media_files(
            root_id=self._root_id,
            query=self._query,
            status=self._status,
            ext=self._ext,
        )
        self.beginResetModel()
        try:
            self._pages.clear()
            self._total_count = new_total
        finally:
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
        if role == int(MediaFileRoles.IS_FOLDER) or role == int(MediaFileRoles.IS_ROOT_FOLDER):
            return False
        if role not in _FILE_DATA_ROLES:
            return None
        entry = self.entry_at(index.row())
        if entry is None:
            return None

        if role in (
            int(Qt.ItemDataRole.DisplayRole),
            int(Qt.ItemDataRole.AccessibleTextRole),
            int(MediaFileRoles.DISPLAY_NAME),
        ):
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
        return _status_badge_color(self._theme.tokens, status)

    def paint(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex
    ) -> None:
        entry = index.data(int(MediaFileRoles.ENTRY))
        if not isinstance(entry, MediaFileEntry):
            super().paint(painter, option, index)
            return
        model = index.model()
        is_active_media = isinstance(model, MediaFileListModel) and model.active_media_key == entry.media_key
        _paint_media_file_card(
            painter,
            option,
            entry,
            self._theme.tokens,
            is_active_media=is_active_media,
            inset_left=8,
            inset_right=8,
        )


class _FileParentMarker:
    """Singleton per-folder marker passed as `QModelIndex.internalPointer()` for file rows."""

    __slots__ = ("folder",)

    def __init__(self, folder: _TreeFolderNode) -> None:
        self.folder = folder


class _TreeFolderNode:
    """Lightweight directory trie node holding subfolder metadata and one singleton file marker."""

    __slots__ = (
        "uid",
        "parent",
        "row_in_parent",
        "root_id",
        "root_id_is_null",
        "dir_rel",
        "name",
        "abs_path",
        "is_root_folder",
        "direct_file_count",
        "recursive_file_count",
        "subfolders",
        "child_map",
        "file_marker",
    )

    def __init__(
        self,
        *,
        uid: int,
        parent: _TreeFolderNode | None,
        root_id: str | None,
        root_id_is_null: bool,
        dir_rel: str,
        name: str,
        abs_path: str,
        is_root_folder: bool = False,
    ) -> None:
        self.uid = uid
        self.parent = parent
        self.row_in_parent = -1
        self.root_id = root_id
        self.root_id_is_null = root_id_is_null
        self.dir_rel = dir_rel
        self.name = name
        self.abs_path = abs_path
        self.is_root_folder = is_root_folder
        self.direct_file_count = 0
        self.recursive_file_count = 0
        self.subfolders: list[_TreeFolderNode] = []
        self.child_map: dict[str, _TreeFolderNode] = {}
        self.file_marker = _FileParentMarker(self)

    @property
    def folder_key(self) -> FolderKey:
        return (self.root_id, self.dir_rel)


class MediaDirectoryTreeModel(QAbstractItemModel):
    """Virtualized original-directory hierarchy model backed by SQLite range scans and LRU paging.

    - Builds the folder trie solely from `MediaStore.list_directory_counts()` (zero upfront
      `MediaFileEntry` rows loaded; empty branches auto-pruned under active filters).
    - Allocates zero per-file Python node objects by using one singleton `_FileParentMarker`
      per folder node as `internalPointer` for all direct file rows.
    - Answers `MediaFileRoles.IS_FOLDER` via an O(1) `isinstance` check with zero SQLite queries
      so `MediaTreeItemDelegate.sizeHint()` never triggers DB reads on 10,000+ recordings.
    """

    def __init__(
        self,
        media_store: MediaStore,
        *,
        page_size: int = DEFAULT_PAGE_SIZE,
        max_cached_pages: int = MAX_CACHED_PAGES,
        auto_refresh: bool = True,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._store = media_store
        self._page_size = max(20, int(page_size))
        self._max_cached_pages = max(2, int(max_cached_pages))
        self._pages: OrderedDict[tuple[int, int], list[MediaFileEntry]] = OrderedDict()

        self._root_id: str | None = None
        self._query: str = ""
        self._status: TranscriptStatus | None = None
        self._ext: str | None = None
        self._sort_by: MediaSortField = "display_name"
        self._descending: bool = False
        self._total_count: int = 0
        self._active_media_key: str | None = None
        self._show_root_nodes: bool = False

        self._uid_seq = 0
        self._virtual_root = _TreeFolderNode(
            uid=0,
            parent=None,
            root_id=None,
            root_id_is_null=False,
            dir_rel="",
            name="",
            abs_path="",
        )
        self._all_folders: list[_TreeFolderNode] = []
        self._folders_by_key: dict[FolderKey, _TreeFolderNode] = {}
        self._folders_by_uid: dict[int, _TreeFolderNode] = {0: self._virtual_root}

        if auto_refresh:
            self.refresh()

    @property
    def total_count(self) -> int:
        return self._total_count

    @property
    def folder_count(self) -> int:
        return len(self._all_folders)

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

    @property
    def show_root_nodes(self) -> bool:
        return self._show_root_nodes

    def set_active_media_key(self, media_key: str | None) -> None:
        if self._active_media_key == media_key:
            return
        self._active_media_key = media_key
        # Notify only folders that already hold loaded file pages so collapsed folders never hit SQLite.
        notified_uids: set[int] = set()
        for folder_uid, _page_idx in list(self._pages.keys()):
            if folder_uid in notified_uids:
                continue
            notified_uids.add(folder_uid)
            folder = self._folders_by_uid.get(folder_uid)
            if folder is None or folder.direct_file_count <= 0:
                continue
            parent_idx = (
                QModelIndex() if folder is self._virtual_root else self.createIndex(folder.row_in_parent, 0, folder)
            )
            first_row = len(folder.subfolders)
            last_row = first_row + folder.direct_file_count - 1
            self.dataChanged.emit(self.index(first_row, 0, parent_idx), self.index(last_row, 0, parent_idx))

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
        refresh_now: bool = True,
    ) -> int:
        """Update active filter criteria and optionally rebuild the folder trie immediately."""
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
        if refresh_now:
            return self.refresh()
        return self._total_count

    @staticmethod
    def _build_folder_trie(
        *,
        filter_root_id: str | None,
        roots: list[LibraryRoot],
        buckets: list[DirectoryFileCount],
    ) -> tuple[
        _TreeFolderNode,
        list[_TreeFolderNode],
        dict[FolderKey, _TreeFolderNode],
        dict[int, _TreeFolderNode],
        int,
        bool,
        int,
    ]:
        uid_seq = 0
        virtual_root = _TreeFolderNode(
            uid=0,
            parent=None,
            root_id=filter_root_id,
            root_id_is_null=False,
            dir_rel="",
            name="",
            abs_path="",
        )
        all_folders: list[_TreeFolderNode] = []
        folders_by_key: dict[FolderKey, _TreeFolderNode] = {}
        folders_by_uid: dict[int, _TreeFolderNode] = {0: virtual_root}

        def _make_folder(
            *,
            parent: _TreeFolderNode,
            root_id: str | None,
            root_id_is_null: bool,
            dir_rel: str,
            name: str,
            abs_path: str,
            is_root_folder: bool = False,
        ) -> _TreeFolderNode:
            nonlocal uid_seq
            uid_seq += 1
            node = _TreeFolderNode(
                uid=uid_seq,
                parent=parent,
                root_id=root_id,
                root_id_is_null=root_id_is_null,
                dir_rel=dir_rel,
                name=name,
                abs_path=abs_path,
                is_root_folder=is_root_folder,
            )
            all_folders.append(node)
            folders_by_key[node.folder_key] = node
            folders_by_uid[node.uid] = node
            return node

        def _insert_buckets(
            base_node: _TreeFolderNode,
            rid: str | None,
            base_abs_path: str,
            root_buckets: list[DirectoryFileCount],
        ) -> None:
            is_null_root = rid is None
            for bucket in root_buckets:
                norm_dir = bucket.dir_rel.replace("\\", "/").strip("/")
                if not norm_dir:
                    base_node.direct_file_count += bucket.direct_file_count
                    continue
                parts = [part for part in norm_dir.split("/") if part]
                cur = base_node
                acc_rel = ""
                for part in parts:
                    acc_rel = f"{acc_rel}/{part}" if acc_rel else part
                    child = cur.child_map.get(part)
                    if child is None:
                        child_abs = (
                            os.path.normpath(os.path.join(base_abs_path, *acc_rel.split("/"))) if base_abs_path else ""
                        )
                        child = _make_folder(
                            parent=cur,
                            root_id=rid,
                            root_id_is_null=is_null_root,
                            dir_rel=acc_rel,
                            name=part,
                            abs_path=child_abs,
                            is_root_folder=False,
                        )
                        cur.child_map[part] = child
                        cur.subfolders.append(child)
                    cur = child
                cur.direct_file_count += bucket.direct_file_count

        total_count = sum(bucket.direct_file_count for bucket in buckets)
        if not buckets:
            return (virtual_root, all_folders, folders_by_key, folders_by_uid, uid_seq, False, 0)

        roots_by_id = {root.root_id: root for root in roots}
        buckets_by_root: dict[str | None, list[DirectoryFileCount]] = {}
        for bucket in buckets:
            buckets_by_root.setdefault(bucket.root_id, []).append(bucket)

        distinct_root_ids: list[str | None] = []
        seen_rids: set[str | None] = set()
        for root in roots:
            if root.root_id in buckets_by_root:
                distinct_root_ids.append(root.root_id)
                seen_rids.add(root.root_id)
        for rid in sorted(k for k in buckets_by_root if k is not None and k not in seen_rids):
            distinct_root_ids.append(rid)
            seen_rids.add(rid)
        if None in buckets_by_root:
            distinct_root_ids.append(None)

        show_roots = (filter_root_id is None) and (len(roots) >= 2 or len(distinct_root_ids) >= 2)
        if show_roots:
            for rid in distinct_root_ids:
                if rid is not None:
                    r_obj = roots_by_id.get(rid)
                    r_name = r_obj.label if r_obj is not None else rid
                    r_abs = r_obj.root_path if r_obj is not None else ""
                else:
                    r_name = UNROOTED_FOLDER_LABEL
                    r_abs = ""
                root_node = _make_folder(
                    parent=virtual_root,
                    root_id=rid,
                    root_id_is_null=(rid is None),
                    dir_rel="",
                    name=r_name,
                    abs_path=r_abs,
                    is_root_folder=True,
                )
                virtual_root.subfolders.append(root_node)
                _insert_buckets(root_node, rid, r_abs, buckets_by_root[rid])
        else:
            only_rid = distinct_root_ids[0]
            r_obj = roots_by_id.get(only_rid) if only_rid is not None else None
            r_abs = r_obj.root_path if r_obj is not None else ""
            virtual_root.root_id = only_rid
            virtual_root.root_id_is_null = only_rid is None
            virtual_root.dir_rel = ""
            virtual_root.abs_path = r_abs
            _insert_buckets(virtual_root, only_rid, r_abs, buckets_by_root[only_rid])

        # Iterative post-order traversal avoids recursion-depth issues on deep directory hierarchies.
        stack: list[tuple[_TreeFolderNode, bool]] = [(virtual_root, False)]
        while stack:
            node, visited = stack.pop()
            if not visited:
                stack.append((node, True))
                for child in node.subfolders:
                    stack.append((child, False))
            else:
                if not (show_roots and node is virtual_root):
                    node.subfolders.sort(key=lambda f: (f.name.lower(), f.name))
                recursive_total = node.direct_file_count
                for idx, child in enumerate(node.subfolders):
                    child.row_in_parent = idx
                    recursive_total += child.recursive_file_count
                node.recursive_file_count = recursive_total

        return (virtual_root, all_folders, folders_by_key, folders_by_uid, uid_seq, show_roots, total_count)

    def refresh(self) -> int:
        """Rebuild the folder trie from `list_directory_counts()` and clear cached file pages.

        Executes all SQLite queries and builds the replacement trie *before* `beginResetModel()`,
        and retains references to the previous trie nodes until *after* `endResetModel()` finishes
        invalidating persistent `QModelIndex` pointers.
        """
        roots = self._store.list_library_roots()
        buckets = self._store.list_directory_counts(
            root_id=self._root_id,
            query=self._query,
            status=self._status,
            ext=self._ext,
        )
        (
            new_virtual_root,
            new_all_folders,
            new_folders_by_key,
            new_folders_by_uid,
            new_uid_seq,
            new_show_roots,
            new_total_count,
        ) = self._build_folder_trie(
            filter_root_id=self._root_id,
            roots=roots,
            buckets=buckets,
        )

        # Hold references to prior trie nodes across beginResetModel/endResetModel so any live
        # Qt persistent indexes remain safely readable until Qt invalidates them in endResetModel().
        old_virtual_root = self._virtual_root
        old_all_folders = self._all_folders
        old_folders_by_key = self._folders_by_key
        old_folders_by_uid = self._folders_by_uid

        self.beginResetModel()
        try:
            self._pages.clear()
            self._virtual_root = new_virtual_root
            self._all_folders = new_all_folders
            self._folders_by_key = new_folders_by_key
            self._folders_by_uid = new_folders_by_uid
            self._uid_seq = new_uid_seq
            self._show_root_nodes = new_show_roots
            self._total_count = new_total_count
        finally:
            self.endResetModel()

        del old_virtual_root, old_all_folders, old_folders_by_key, old_folders_by_uid
        return self._total_count

    def _load_folder_page(self, folder: _TreeFolderNode, page_index: int) -> list[MediaFileEntry]:
        cache_key = (folder.uid, page_index)
        cached = self._pages.get(cache_key)
        if cached is not None:
            self._pages.move_to_end(cache_key)
            return cached

        offset = page_index * self._page_size
        entries = self._store.query_directory_files(
            root_id=folder.root_id,
            dir_rel=folder.dir_rel,
            root_id_is_null=folder.root_id_is_null,
            query=self._query,
            status=self._status,
            ext=self._ext,
            sort_by=self._sort_by,
            descending=self._descending,
            limit=self._page_size,
            offset=offset,
        )
        self._pages[cache_key] = entries
        self._pages.move_to_end(cache_key)
        while len(self._pages) > self._max_cached_pages:
            self._pages.popitem(last=False)
        return entries

    # ------------------------------------------------------------------
    # Tree navigation & folder helpers (zero SQLite hits)
    # ------------------------------------------------------------------

    def is_folder_index(self, index: QModelIndex | QPersistentModelIndex) -> bool:
        return index.isValid() and isinstance(index.internalPointer(), _TreeFolderNode)

    def folder_key_for_index(self, index: QModelIndex | QPersistentModelIndex) -> FolderKey | None:
        if not index.isValid():
            return None
        ptr = index.internalPointer()
        if isinstance(ptr, _TreeFolderNode):
            return ptr.folder_key
        return None

    def index_for_folder_key(self, key: FolderKey) -> QModelIndex:
        folder = self._folders_by_key.get(key)
        if folder is None or folder is self._virtual_root:
            return QModelIndex()
        return self.createIndex(folder.row_in_parent, 0, folder)

    def root_folder_indices(self) -> list[QModelIndex]:
        return [
            self.createIndex(folder.row_in_parent, 0, folder)
            for folder in self._virtual_root.subfolders
            if folder.is_root_folder
        ]

    def subfolder_count(self, index: QModelIndex | QPersistentModelIndex) -> int:
        if not index.isValid():
            return len(self._virtual_root.subfolders)
        ptr = index.internalPointer()
        if isinstance(ptr, _TreeFolderNode):
            return len(ptr.subfolders)
        return 0

    def all_folder_indices(self, *, max_count: int | None = None) -> list[QModelIndex]:
        """Return visible folder indices in top-down pre-order (parents always precede children)."""
        result: list[QModelIndex] = []
        stack: list[_TreeFolderNode] = list(reversed(self._virtual_root.subfolders))
        while stack:
            node = stack.pop()
            result.append(self.createIndex(node.row_in_parent, 0, node))
            if max_count is not None and len(result) >= max_count:
                break
            if node.subfolders:
                stack.extend(reversed(node.subfolders))
        return result

    def descendant_folder_indices(
        self,
        index: QModelIndex | QPersistentModelIndex,
        *,
        include_self: bool = True,
        max_count: int | None = None,
    ) -> list[QModelIndex]:
        """Return pre-order folder indices rooted at `index` for recursive subtree expansion."""
        if not index.isValid():
            return self.all_folder_indices(max_count=max_count)
        ptr = index.internalPointer()
        if not isinstance(ptr, _TreeFolderNode):
            return []
        result: list[QModelIndex] = []
        stack: list[_TreeFolderNode] = [ptr] if include_self else list(reversed(ptr.subfolders))
        while stack:
            node = stack.pop()
            result.append(self.createIndex(node.row_in_parent, 0, node))
            if max_count is not None and len(result) >= max_count:
                break
            if node.subfolders:
                stack.extend(reversed(node.subfolders))
        return result

    def entry_for_index(self, index: QModelIndex | QPersistentModelIndex) -> MediaFileEntry | None:
        if not index.isValid():
            return None
        ptr = index.internalPointer()
        if not isinstance(ptr, _FileParentMarker):
            return None
        folder = ptr.folder
        file_row = index.row() - len(folder.subfolders)
        if file_row < 0 or file_row >= folder.direct_file_count:
            return None
        page_idx, intra_idx = divmod(file_row, self._page_size)
        page = self._load_folder_page(folder, page_idx)
        if 0 <= intra_idx < len(page):
            return page[intra_idx]
        return None

    def collect_folder_media_keys(
        self,
        index: QModelIndex | QPersistentModelIndex,
        *,
        limit: int = 500,
    ) -> list[str]:
        """Collect up to `limit` media keys inside the folder subtree at `index` matching active filters."""
        if not index.isValid():
            return []
        ptr = index.internalPointer()
        if not isinstance(ptr, _TreeFolderNode):
            return []
        return self._store.collect_subtree_media_keys(
            root_id=ptr.root_id,
            dir_rel=ptr.dir_rel,
            root_id_is_null=ptr.root_id_is_null,
            query=self._query,
            status=self._status,
            ext=self._ext,
            sort_by="rel_path",
            descending=self._descending,
            limit=max(1, int(limit)),
        )

    def collect_filtered_media_keys(self, *, limit: int = 500) -> list[str]:
        entries = self._store.query_media_files(
            root_id=self._root_id,
            query=self._query,
            status=self._status,
            ext=self._ext,
            sort_by="rel_path",
            descending=self._descending,
            limit=max(1, int(limit)),
            offset=0,
        )
        return [entry.media_key for entry in entries]

    # ------------------------------------------------------------------
    # QAbstractItemModel implementation
    # ------------------------------------------------------------------

    def columnCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:  # noqa: B008
        del parent
        return 1

    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:  # noqa: B008
        if not parent.isValid():
            folder = self._virtual_root
        else:
            if parent.column() > 0:
                return 0
            ptr = parent.internalPointer()
            if not isinstance(ptr, _TreeFolderNode):
                return 0
            folder = ptr
        return len(folder.subfolders) + folder.direct_file_count

    def hasChildren(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> bool:  # noqa: B008
        if not parent.isValid():
            return (len(self._virtual_root.subfolders) + self._virtual_root.direct_file_count) > 0
        if parent.column() > 0:
            return False
        ptr = parent.internalPointer()
        if isinstance(ptr, _TreeFolderNode):
            return (len(ptr.subfolders) + ptr.direct_file_count) > 0
        return False

    def index(
        self,
        row: int,
        column: int,
        parent: QModelIndex | QPersistentModelIndex = QModelIndex(),  # noqa: B008
    ) -> QModelIndex:
        if column != 0 or row < 0:
            return QModelIndex()
        if not parent.isValid():
            parent_folder = self._virtual_root
        else:
            ptr = parent.internalPointer()
            if not isinstance(ptr, _TreeFolderNode):
                return QModelIndex()
            parent_folder = ptr

        n_subfolders = len(parent_folder.subfolders)
        if row < n_subfolders:
            return self.createIndex(row, 0, parent_folder.subfolders[row])
        file_row = row - n_subfolders
        if file_row < parent_folder.direct_file_count:
            return self.createIndex(row, 0, parent_folder.file_marker)
        return QModelIndex()

    def parent(self, child: QModelIndex | QPersistentModelIndex) -> QModelIndex:  # type: ignore[override]
        if not child.isValid():
            return QModelIndex()
        ptr = child.internalPointer()
        if isinstance(ptr, _TreeFolderNode):
            parent_folder = ptr.parent
        elif isinstance(ptr, _FileParentMarker):
            parent_folder = ptr.folder
        else:
            return QModelIndex()
        if parent_folder is None or parent_folder is self._virtual_root:
            return QModelIndex()
        return self.createIndex(parent_folder.row_in_parent, 0, parent_folder)

    def flags(self, index: QModelIndex | QPersistentModelIndex) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        base = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        if isinstance(index.internalPointer(), _FileParentMarker):
            return base | Qt.ItemFlag.ItemNeverHasChildren
        return base

    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = int(Qt.ItemDataRole.DisplayRole)) -> object:
        if not index.isValid():
            return None
        ptr = index.internalPointer()

        # O(1) structural check: NEVER touches SQLite so sizeHint() stays instant on 10,000+ rows.
        if isinstance(ptr, _TreeFolderNode):
            if role == int(MediaFileRoles.IS_FOLDER):
                return True
            if role == int(MediaFileRoles.IS_ROOT_FOLDER):
                return ptr.is_root_folder
            if role in (
                int(Qt.ItemDataRole.DisplayRole),
                int(Qt.ItemDataRole.AccessibleTextRole),
                int(MediaFileRoles.DISPLAY_NAME),
            ):
                return ptr.name
            if role == int(MediaFileRoles.FOLDER_PATH):
                return ptr.abs_path
            if role == int(MediaFileRoles.FOLDER_ROOT_ID):
                return ptr.root_id
            if role == int(MediaFileRoles.FOLDER_REL_PATH):
                return ptr.dir_rel
            if role == int(MediaFileRoles.FOLDER_FILE_COUNT):
                return ptr.recursive_file_count
            if role == int(Qt.ItemDataRole.ToolTipRole):
                prefix = ptr.abs_path or ptr.name
                return f"{prefix}\n共 {ptr.recursive_file_count:,} 个视频"
            return None

        if isinstance(ptr, _FileParentMarker):
            if role == int(MediaFileRoles.IS_FOLDER) or role == int(MediaFileRoles.IS_ROOT_FOLDER):
                return False
            if role not in _FILE_DATA_ROLES:
                return None
            entry = self.entry_for_index(index)
            if entry is None:
                return None
            if role in (
                int(Qt.ItemDataRole.DisplayRole),
                int(Qt.ItemDataRole.AccessibleTextRole),
                int(MediaFileRoles.DISPLAY_NAME),
            ):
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


class MediaTreeItemDelegate(QStyledItemDelegate):
    """Fluent delegate rendering 34px folder rows and 58px 2-line file cards strictly from `WieldTheme`."""

    def __init__(self, theme: WieldTheme, *, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._theme = theme

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> QSize:
        is_folder = bool(index.data(int(MediaFileRoles.IS_FOLDER)))
        height = FOLDER_ROW_HEIGHT if is_folder else MEDIA_ROW_HEIGHT
        return QSize(max(160, option.rect.width()), height)

    def _paint_folder_row(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> None:
        tokens = self._theme.tokens
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        rect = option.rect
        card_rect = QRectF(rect.x() + 6, rect.y() + 2, max(0, rect.width() - 14), max(0, rect.height() - 4))
        is_selected = bool(option.state & QStyle.StateFlag.State_Selected)
        is_hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        is_root_folder = bool(index.data(int(MediaFileRoles.IS_ROOT_FOLDER)))

        if is_selected:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(parse_token_color(tokens.accent_soft))
            painter.drawRoundedRect(card_rect, 7.0, 7.0)
        elif is_hovered:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(parse_token_color(tokens.surface_hover))
            painter.drawRoundedRect(card_rect, 7.0, 7.0)

        is_expanded = bool(option.state & QStyle.StateFlag.State_Open)
        if not is_expanded and isinstance(option.widget, QTreeView) and isinstance(index, QModelIndex):
            is_expanded = option.widget.isExpanded(index)

        device = painter.device()
        dpr = float(device.devicePixelRatioF()) if device is not None else 1.0

        chevron_px = 12
        folder_px = 15
        left_x = int(card_rect.x()) + 7
        center_y = int(card_rect.y() + card_rect.height() / 2.0)

        chevron_name = "chevron_down" if is_expanded else "chevron_right"
        chevron_color = _to_svg11_color(
            tokens.accent_primary if is_selected else (tokens.text_secondary if is_hovered else tokens.text_muted)
        )
        chevron_pm = render_svg_pixmap(chevron_name, chevron_px, chevron_color, dpr)
        painter.drawPixmap(QRect(left_x, center_y - chevron_px // 2, chevron_px, chevron_px), chevron_pm)

        folder_x = left_x + chevron_px + 5
        folder_color = _to_svg11_color(
            tokens.accent_primary if is_selected else (tokens.text_primary if is_root_folder else tokens.text_secondary)
        )
        folder_pm = render_svg_pixmap("folder", folder_px, folder_color, dpr)
        painter.drawPixmap(QRect(folder_x, center_y - folder_px // 2, folder_px, folder_px), folder_pm)

        # Right-aligned quiet pill file count (hide cleanly if deeply nested row is too narrow)
        raw_count = index.data(int(MediaFileRoles.FOLDER_FILE_COUNT))
        file_count = int(raw_count) if isinstance(raw_count, int) else 0
        count_text = f"{file_count:,}"

        count_font = QFont(option.font)
        count_font.setPixelSize(10)
        count_font.setWeight(QFont.Weight.DemiBold if is_selected else QFont.Weight.Medium)
        count_fm = QFontMetrics(count_font)
        count_pill_w = max(20, count_fm.horizontalAdvance(count_text) + 12)
        count_pill_h = 17
        right_edge = int(card_rect.right()) - 7
        count_x = right_edge - count_pill_w
        name_left = folder_x + folder_px + 7
        show_count = (count_x - name_left) >= 28

        if show_count:
            count_y = int(card_rect.y() + (card_rect.height() - count_pill_h) / 2.0)
            pill_bg = parse_token_color(tokens.surface_card if is_selected else tokens.surface_subtle)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(pill_bg)
            painter.drawRoundedRect(
                QRectF(float(count_x), float(count_y), float(count_pill_w), float(count_pill_h)), 8.5, 8.5
            )
            painter.setFont(count_font)
            painter.setPen(parse_token_color(tokens.accent_primary if is_selected else tokens.text_muted))
            count_rect = QRect(count_x, count_y, count_pill_w, count_pill_h)
            painter.drawText(count_rect, Qt.AlignmentFlag.AlignCenter, count_text)

        # Folder display name
        raw_name = index.data(int(MediaFileRoles.DISPLAY_NAME))
        folder_name = str(raw_name) if raw_name is not None else ""
        name_right = (count_x - 6) if show_count else right_edge
        name_w = max(0, name_right - name_left)

        if name_w > 0:
            name_font = QFont(option.font)
            name_font.setPixelSize(13)
            name_font.setWeight(QFont.Weight.DemiBold if (is_root_folder or is_selected) else QFont.Weight.Medium)
            painter.setFont(name_font)
            painter.setPen(
                parse_token_color(
                    tokens.accent_primary
                    if is_selected
                    else (tokens.text_primary if is_root_folder else tokens.text_secondary)
                )
            )
            name_fm = QFontMetrics(name_font)
            elided_name = name_fm.elidedText(folder_name, Qt.TextElideMode.ElideMiddle, name_w)
            name_rect = QRect(name_left, int(card_rect.y()), name_w, int(card_rect.height()))
            painter.drawText(name_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, elided_name)

        painter.restore()

    def paint(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex
    ) -> None:
        if bool(index.data(int(MediaFileRoles.IS_FOLDER))):
            self._paint_folder_row(painter, option, index)
            return

        entry = index.data(int(MediaFileRoles.ENTRY))
        if not isinstance(entry, MediaFileEntry):
            super().paint(painter, option, index)
            return

        model = index.model()
        is_active_media = (
            isinstance(model, (MediaFileListModel, MediaDirectoryTreeModel))
            and model.active_media_key == entry.media_key
        )
        _paint_media_file_card(
            painter,
            option,
            entry,
            self._theme.tokens,
            is_active_media=is_active_media,
            inset_left=4,
            inset_right=8,
        )


__all__ = [
    "DEFAULT_PAGE_SIZE",
    "FOLDER_ROW_HEIGHT",
    "MAX_CACHED_PAGES",
    "MEDIA_ROW_HEIGHT",
    "UNROOTED_FOLDER_LABEL",
    "FolderKey",
    "MediaDirectoryTreeModel",
    "MediaFileItemDelegate",
    "MediaFileListModel",
    "MediaFileRoles",
    "MediaTreeItemDelegate",
    "format_media_meta_line",
    "parse_theme_color",
]
