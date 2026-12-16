"""Left Sidebar for Subtitle Studio: library roots, background scanner, filters, and directory tree / flat list."""

from __future__ import annotations

from collections.abc import Sequence
import contextlib
from pathlib import Path
import threading
from typing import Literal

from PySide6.QtCore import (
    QEvent,
    QItemSelectionModel,
    QModelIndex,
    QObject,
    QPoint,
    Qt,
    QThread,
    QTimer,
    Signal,
)
from PySide6.QtGui import QAction, QActionGroup, QKeyEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QPushButton,
    QStackedWidget,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

from wield.core.media_store import LibraryRoot, MediaStore, ScannedMediaRecord, ScanResult
from wield.sdk.media_types import MediaFileEntry, TranscriptStatus
from wield.tools.subtitle_studio.controller import (
    SubtitleStudioController,
    resolve_media_store_db_path,
    scan_filesystem_media_records,
)
from wield.tools.subtitle_studio.file_model import (
    FolderKey,
    MediaDirectoryTreeModel,
    MediaFileItemDelegate,
    MediaFileListModel,
    MediaFileRoles,
    MediaTreeItemDelegate,
)
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.widgets import WieldComboBox, WieldIconButton, WieldPaneHeader, apply_button_variant

SEARCH_DEBOUNCE_MS = 150
AUTO_EXPAND_SEARCH_FOLDER_LIMIT = 100
LibraryViewMode = Literal["tree", "flat"]

STATUS_FILTER_OPTIONS: tuple[tuple[str, TranscriptStatus | None, str], ...] = (
    ("全部", None, "显示全部视频文件"),
    ("未转写", TranscriptStatus.UNTRANSCRIBED, "仅显示尚未生成字幕的视频"),
    ("转写中", TranscriptStatus.RUNNING, "仅显示正在转写的视频"),
    ("已转写", TranscriptStatus.COMPLETED, "仅显示已完成字幕识别的视频"),
    ("失败", TranscriptStatus.FAILED, "仅显示转写失败的视频"),
)


class _DirectoryScanWorker(QObject):
    """Worker running `MediaStore.scan_directory` (or filesystem enumeration) off the GUI thread."""

    progress = Signal(int)
    scan_completed = Signal(object)  # ScanResult when synced directly against file-backed SQLite WAL
    records_ready = Signal(str, object)  # (root_path, list[ScannedMediaRecord]) for in-memory MediaStore
    failed = Signal(str)
    finished = Signal()

    def __init__(
        self,
        root_path: Path,
        db_path: Path | None,
        cancel_event: threading.Event,
    ) -> None:
        super().__init__()
        self._root_path = root_path
        self._db_path = db_path
        self._cancel_event = cancel_event

    def run(self) -> None:
        try:
            if self._db_path is not None:
                worker_store = MediaStore(self._db_path)
                try:
                    result = worker_store.scan_directory(
                        self._root_path,
                        on_progress=lambda count: self.progress.emit(int(count)),
                    )
                finally:
                    worker_store.close(checkpoint=False)
                self.scan_completed.emit(result)
            else:
                records = scan_filesystem_media_records(
                    self._root_path,
                    on_progress=lambda count: self.progress.emit(int(count)),
                    cancel_event=self._cancel_event,
                )
                self.records_ready.emit(str(self._root_path), records)
        except Exception as exc:
            self.failed.emit(str(exc))
        finally:
            self.finished.emit()


class SubtitleLeftSidebar(QWidget):
    """Collapsible left sidebar hosting root selector, background scanner, filters, and tree/flat views."""

    media_selected = Signal(str)
    reveal_in_explorer_requested = Signal(str)
    open_containing_folder_requested = Signal(str)
    copy_file_path_requested = Signal(str)
    transcribe_single_requested = Signal(str)
    batch_transcribe_requested = Signal(list)
    enqueue_selected_requested = Signal(list)
    clear_transcript_requested = Signal(str)
    remove_media_entry_requested = Signal(str)
    manage_cache_requested = Signal()
    scan_started = Signal(str)
    scan_finished = Signal(object)
    scan_failed = Signal(str)
    view_mode_changed = Signal(str)
    delete_source_files_requested = Signal(list)
    open_folder_path_requested = Signal(str)
    copy_raw_path_requested = Signal(str)

    def __init__(
        self,
        controller: SubtitleStudioController,
        *,
        theme: WieldTheme,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("SubtitleLeftSidebar")
        self._controller = controller
        self._theme = theme

        raw_mode = getattr(controller.config.subtitle_studio, "library_view_mode", "tree")
        self._view_mode: LibraryViewMode = "flat" if raw_mode == "flat" else "tree"

        self._model = MediaFileListModel(controller.media_store, parent=self)
        self._delegate = MediaFileItemDelegate(theme, parent=self)
        self._tree_model = MediaDirectoryTreeModel(
            controller.media_store,
            auto_refresh=False,
            parent=self,
        )
        self._tree_delegate = MediaTreeItemDelegate(theme, parent=self)

        self._tree_dirty: bool = True
        self._restoring_expansion: bool = False
        self._expanded_folder_keys: set[FolderKey] = set()
        self._explicitly_collapsed_roots: set[FolderKey] = set()
        self._last_search_query: str = ""
        self._roots_signature: tuple[tuple[str, str, str], ...] = ()

        self._scan_thread: QThread | None = None
        self._scan_worker: _DirectoryScanWorker | None = None
        self._scan_cancel = threading.Event()
        self._current_status_filter: TranscriptStatus | None = None

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(SEARCH_DEBOUNCE_MS)
        self._search_timer.timeout.connect(self._apply_search_query)

        self._build_ui()
        self._sync_view_mode_widgets()
        self._wire_signals()
        self.reload_roots(controller.list_library_roots())
        self.refresh_list()

    @property
    def file_model(self) -> MediaFileListModel:
        return self._model

    @property
    def tree_model(self) -> MediaDirectoryTreeModel:
        return self._tree_model

    @property
    def list_view(self) -> QListView:
        return self._list_view

    @property
    def tree_view(self) -> QTreeView:
        return self._tree_view

    @property
    def view_mode(self) -> str:
        return self._view_mode

    @property
    def active_view(self) -> QAbstractItemView:
        return self._tree_view if self._view_mode == "tree" else self._list_view

    @property
    def view_mode_button(self) -> WieldIconButton:
        return self._view_mode_btn

    @property
    def search_input(self) -> QLineEdit:
        return self._search_input

    @property
    def root_combo(self) -> QComboBox:
        return self._root_combo

    @property
    def add_root_button(self) -> WieldIconButton:
        return self._add_root_btn

    @property
    def filter_button(self) -> WieldIconButton:
        return self._filter_btn

    @property
    def rescan_button(self) -> WieldIconButton:
        return self._rescan_btn

    @property
    def active_filter_pill(self) -> QPushButton:
        return self._active_filter_pill

    @property
    def current_status_filter(self) -> TranscriptStatus | None:
        return self._current_status_filter

    @property
    def batch_transcribe_button(self) -> QPushButton:
        return self._batch_btn

    @property
    def enqueue_button(self) -> QPushButton:
        return self._enqueue_btn

    @property
    def is_scanning(self) -> bool:
        return self._scan_thread is not None and self._scan_thread.isRunning()

    def _build_ui(self) -> None:
        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        # Compact header toolbar: title + [Add Folder] [Filter & Manage Menu] [Rescan] (3 buttons fit 180px)
        self._header = WieldPaneHeader("视频目录", parent=self)
        self._add_root_btn = WieldIconButton(
            "folder_plus",
            theme=self._theme,
            accessible_name="添加视频目录",
            tooltip="添加本地视频文件夹并后台扫描索引",
            icon_size=15,
            min_hit_size=32,
            variant="ghost",
            parent=self._header,
        )
        self._filter_btn = WieldIconButton(
            "sliders",
            theme=self._theme,
            accessible_name="状态筛选与缓存管理",
            tooltip="按转写状态筛选、切换目录/扁平视图，或打开字幕缓存管理",
            checkable=True,
            icon_size=15,
            min_hit_size=32,
            variant="ghost",
            parent=self._header,
        )
        self._rescan_btn = WieldIconButton(
            "refresh",
            theme=self._theme,
            accessible_name="重新扫描当前视频目录",
            tooltip="重新扫描当前视频目录",
            icon_size=15,
            min_hit_size=32,
            variant="ghost",
            parent=self._header,
        )
        self._header.add_action_widget(self._add_root_btn)
        self._header.add_action_widget(self._filter_btn)
        self._header.add_action_widget(self._rescan_btn)
        root_layout.addWidget(self._header)

        # Compact controls container
        controls = QWidget(self)
        ctrl_layout = QVBoxLayout(controls)
        ctrl_layout.setContentsMargins(10, 6, 10, 8)
        ctrl_layout.setSpacing(7)

        # Root folder selector + compact tree/flat view mode toggle button
        root_row = QHBoxLayout()
        root_row.setContentsMargins(0, 0, 0, 0)
        root_row.setSpacing(6)

        self._root_combo = WieldComboBox(theme=self._theme, parent=controls)
        self._root_combo.setObjectName("SubtitleComboBox")
        self._root_combo.setMinimumHeight(32)
        self._root_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._root_combo.setMinimumContentsLength(6)
        self._root_combo.setAccessibleName("选择视频根目录")
        self._root_combo.setToolTip("切换已保存的本地视频根目录")
        root_row.addWidget(self._root_combo, 1)

        self._view_mode_btn = WieldIconButton(
            "folder_tree" if self._view_mode == "tree" else "list_flat",
            theme=self._theme,
            accessible_name="切换目录层级与扁平列表视图",
            tooltip="切换视频目录的层级视图与扁平列表视图",
            icon_size=15,
            min_hit_size=32,
            variant="ghost",
            parent=controls,
        )
        self._view_mode_btn.setFixedSize(32, 32)
        root_row.addWidget(self._view_mode_btn, 0)
        ctrl_layout.addLayout(root_row)

        # Instant filename search box (150ms debounce)
        self._search_input = QLineEdit(controls)
        self._search_input.setObjectName("SubtitleSearchInput")
        self._search_input.setProperty("wieldControl", True)
        self._search_input.setPlaceholderText("搜索文件名...")
        self._search_input.setClearButtonEnabled(True)
        self._search_input.setMinimumHeight(32)
        self._search_input.setAccessibleName("搜索视频文件名")
        self._search_input.setToolTip("按文件名或相对路径实时过滤视频列表")
        ctrl_layout.addWidget(self._search_input)

        # Compact single-line count + active filter pill (only shown when non-default filter active)
        meta_row = QHBoxLayout()
        meta_row.setContentsMargins(2, 0, 2, 0)
        meta_row.setSpacing(6)
        self._status_label = QLabel("共 0 个视频", controls)
        self._status_label.setObjectName("WieldMutedText")
        self._status_label.setAccessibleName("视频数量与扫描状态")
        meta_row.addWidget(self._status_label, 1)

        self._active_filter_pill = QPushButton("", controls)
        self._active_filter_pill.setObjectName("SubtitleActiveFilterPill")
        self._active_filter_pill.setCursor(Qt.CursorShape.PointingHandCursor)
        self._active_filter_pill.setVisible(False)
        self._active_filter_pill.setAccessibleName("清除当前状态筛选")
        self._active_filter_pill.setToolTip("点击清除状态筛选并显示全部视频")
        meta_row.addWidget(self._active_filter_pill, 0)
        ctrl_layout.addLayout(meta_row)

        root_layout.addWidget(controls)

        # Stacked library views: flat QListView + original-hierarchy QTreeView
        self._view_stack = QStackedWidget(self)
        self._view_stack.setObjectName("SubtitleLibraryViewStack")

        self._list_view = QListView(self._view_stack)
        self._list_view.setObjectName("SubtitleFileListView")
        self._list_view.setModel(self._model)
        self._list_view.setItemDelegate(self._delegate)
        self._list_view.setUniformItemSizes(True)
        self._list_view.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._list_view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._list_view.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._list_view.setMouseTracking(True)
        self._list_view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._list_view.setAccessibleName("视频文件列表")

        self._tree_view = QTreeView(self._view_stack)
        self._tree_view.setObjectName("SubtitleFileTreeView")
        self._tree_view.setModel(self._tree_model)
        self._tree_view.setItemDelegate(self._tree_delegate)
        self._tree_view.setHeaderHidden(True)
        self._tree_view.setRootIsDecorated(False)
        self._tree_view.setIndentation(14)
        self._tree_view.setUniformRowHeights(False)
        self._tree_view.setExpandsOnDoubleClick(False)
        self._tree_view.setAnimated(False)
        self._tree_view.setAllColumnsShowFocus(True)
        self._tree_view.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._tree_view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._tree_view.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._tree_view.setMouseTracking(True)
        self._tree_view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._tree_view.setAccessibleName("视频目录树")

        self._view_stack.addWidget(self._list_view)
        self._view_stack.addWidget(self._tree_view)
        root_layout.addWidget(self._view_stack, 1)

        # Footer quick actions (borderless crafted secondary + ghost actions)
        footer = QFrame(self)
        footer.setObjectName("SubtitleSidebarFooter")
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(10, 8, 10, 10)
        footer_layout.setSpacing(6)

        self._batch_btn = QPushButton("批量识别筛选结果", footer)
        self._batch_btn.setObjectName("SubtitleBatchButton")
        apply_button_variant(self._batch_btn, "secondary", size="sm")
        self._batch_btn.setMinimumSize(32, 32)
        self._batch_btn.setAccessibleName("批量识别筛选结果")
        self._batch_btn.setToolTip("将当前筛选出的视频批量加入离线 AI 字幕识别队列")

        self._enqueue_btn = QPushButton("加入队列", footer)
        self._enqueue_btn.setObjectName("SubtitleGhostButton")
        apply_button_variant(self._enqueue_btn, "ghost", size="sm")
        self._enqueue_btn.setMinimumSize(32, 32)
        self._enqueue_btn.setAccessibleName("将选中视频加入识别队列")
        self._enqueue_btn.setToolTip("将当前选中的视频加入串行 AI 识别队列")

        footer_layout.addWidget(self._batch_btn, 1)
        footer_layout.addWidget(self._enqueue_btn, 0)
        root_layout.addWidget(footer)

    def _wire_signals(self) -> None:
        self._add_root_btn.clicked.connect(self._on_add_root_clicked)
        self._filter_btn.clicked.connect(self._on_filter_button_clicked)
        self._rescan_btn.clicked.connect(self.rescan_selected_root)
        self._view_mode_btn.clicked.connect(self._on_view_mode_button_clicked)
        self._active_filter_pill.clicked.connect(lambda _checked=False: self.set_status_filter(None))
        self._root_combo.currentIndexChanged.connect(self._on_root_combo_changed)
        self._search_input.textChanged.connect(self._on_search_text_changed)

        self._list_view.clicked.connect(self._on_item_activated)
        self._list_view.activated.connect(self._on_item_activated)
        self._list_view.customContextMenuRequested.connect(self._on_context_menu)
        self._list_view.installEventFilter(self)

        self._tree_view.clicked.connect(self._on_tree_item_clicked)
        self._tree_view.activated.connect(self._on_tree_item_activated)
        self._tree_view.expanded.connect(self._on_tree_folder_expanded)
        self._tree_view.collapsed.connect(self._on_tree_folder_collapsed)
        self._tree_view.customContextMenuRequested.connect(self._on_tree_context_menu)
        self._tree_view.installEventFilter(self)

        self._batch_btn.clicked.connect(self._on_batch_transcribe_clicked)
        self._enqueue_btn.clicked.connect(self._on_enqueue_selected_clicked)
        self._theme.theme_changed.connect(self._on_theme_changed)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched in (self._list_view, self._tree_view) and event.type() == QEvent.Type.KeyPress:
            if isinstance(event, QKeyEvent):
                key = event.key()
                clean_mods = event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier
                if key == Qt.Key.Key_Delete and clean_mods == Qt.KeyboardModifier.NoModifier:
                    view = self._tree_view if watched is self._tree_view else self._list_view
                    keys = self._selected_media_keys_for_view(view)
                    if keys:
                        self.delete_source_files_requested.emit(keys)
                        return True
                elif (
                    watched is self._tree_view
                    and key in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
                    and clean_mods == Qt.KeyboardModifier.NoModifier
                ):
                    idx = self._tree_view.currentIndex()
                    if idx.isValid():
                        if self._tree_model.is_folder_index(idx):
                            self._toggle_folder_index(idx)
                            return True
                        media_key = idx.data(int(MediaFileRoles.MEDIA_KEY))
                        if isinstance(media_key, str) and media_key:
                            self.media_selected.emit(media_key)
                            return True
        return super().eventFilter(watched, event)

    def _on_theme_changed(self, _resolved: str) -> None:
        for view in (self._list_view, self._tree_view):
            viewport = view.viewport()
            if viewport is not None:
                viewport.update()

    # ------------------------------------------------------------------
    # View Mode Switching & Tree Expansion State
    # ------------------------------------------------------------------

    def _sync_view_mode_widgets(self) -> None:
        is_tree = self._view_mode == "tree"
        self._view_stack.setCurrentWidget(self._tree_view if is_tree else self._list_view)
        self._view_mode_btn.set_icon_name("folder_tree" if is_tree else "list_flat")
        if is_tree:
            self._view_mode_btn.setToolTip("当前：按目录层级显示（点击切换为扁平列表）")
        else:
            self._view_mode_btn.setToolTip("当前：按扁平列表显示（点击切换为目录层级）")

    def _on_view_mode_button_clicked(self) -> None:
        next_mode: LibraryViewMode = "flat" if self._view_mode == "tree" else "tree"
        self.set_view_mode(next_mode, emit_signal=True)

    def set_view_mode(self, mode: str, *, emit_signal: bool = True) -> None:
        """Switch between original directory tree (`"tree"`) and flat list (`"flat"`) modes."""
        normalized: LibraryViewMode = "flat" if mode == "flat" else "tree"
        changed = normalized != self._view_mode
        self._view_mode = normalized
        self._sync_view_mode_widgets()
        if normalized == "tree" and self._tree_dirty:
            self._refresh_tree_model(auto_expand_search=bool(self._tree_model.search_query))
        if changed and emit_signal:
            self.view_mode_changed.emit(normalized)

    def _collect_currently_expanded_keys(self) -> set[FolderKey]:
        expanded: set[FolderKey] = set()
        for idx in self._tree_model.all_folder_indices():
            if self._tree_view.isExpanded(idx):
                key = self._tree_model.folder_key_for_index(idx)
                if key is not None:
                    expanded.add(key)
        return expanded

    def _on_tree_folder_expanded(self, index: QModelIndex) -> None:
        if self._restoring_expansion:
            return
        key = self._tree_model.folder_key_for_index(index)
        if key is None:
            return
        if bool(index.data(int(MediaFileRoles.IS_ROOT_FOLDER))):
            self._explicitly_collapsed_roots.discard(key)
        if not self._tree_model.search_query:
            self._expanded_folder_keys.add(key)

    def _on_tree_folder_collapsed(self, index: QModelIndex) -> None:
        if self._restoring_expansion:
            return
        key = self._tree_model.folder_key_for_index(index)
        if key is None:
            return
        if bool(index.data(int(MediaFileRoles.IS_ROOT_FOLDER))):
            self._explicitly_collapsed_roots.add(key)
        if not self._tree_model.search_query:
            self._expanded_folder_keys.discard(key)

    def _refresh_tree_model(self, *, auto_expand_search: bool = False) -> int:
        live_expanded = self._collect_currently_expanded_keys() if self._tree_model.search_query else None
        count = self._tree_model.refresh()
        self._tree_dirty = False
        self._restore_tree_expansion(
            auto_expand_search=auto_expand_search,
            live_expanded_before_reset=live_expanded,
        )
        return count

    def _restore_tree_expansion(
        self,
        *,
        auto_expand_search: bool,
        live_expanded_before_reset: set[FolderKey] | None = None,
    ) -> None:
        self._restoring_expansion = True
        try:
            # Always expand visible depth-0 root folder nodes unless explicitly collapsed by the user.
            for root_idx in self._tree_model.root_folder_indices():
                root_key = self._tree_model.folder_key_for_index(root_idx)
                if root_key is None or root_key not in self._explicitly_collapsed_roots:
                    self._tree_view.expand(root_idx)

            if auto_expand_search:
                for idx in self._tree_model.all_folder_indices(max_count=AUTO_EXPAND_SEARCH_FOLDER_LIMIT):
                    self._tree_view.expand(idx)
                return

            target_keys = (
                live_expanded_before_reset
                if (self._tree_model.search_query and live_expanded_before_reset is not None)
                else self._expanded_folder_keys
            )
            if target_keys:
                for idx in self._tree_model.all_folder_indices():
                    fkey = self._tree_model.folder_key_for_index(idx)
                    if fkey is not None and fkey in target_keys:
                        self._tree_view.expand(idx)
        finally:
            self._restoring_expansion = False

    def _toggle_folder_index(self, index: QModelIndex) -> None:
        if not index.isValid() or not self._tree_model.is_folder_index(index):
            return
        self._tree_view.setExpanded(index, not self._tree_view.isExpanded(index))

    def expand_folder_subtree(self, index: QModelIndex) -> None:
        """Expand the folder at `index` and all of its nested subdirectories."""
        if not index.isValid() or not self._tree_model.is_folder_index(index):
            return
        for desc_idx in self._tree_model.descendant_folder_indices(index, include_self=True):
            self._tree_view.expand(desc_idx)

    def expand_all_folders(self) -> None:
        """Expand every visible folder in the directory tree."""
        if self._tree_dirty:
            self._refresh_tree_model(auto_expand_search=False)
        self._explicitly_collapsed_roots.clear()
        for idx in self._tree_model.all_folder_indices():
            self._tree_view.expand(idx)

    def collapse_all_folders(self) -> None:
        """Collapse every visible folder in the directory tree."""
        if self._tree_dirty:
            self._refresh_tree_model(auto_expand_search=False)
        self._restoring_expansion = True
        try:
            self._expanded_folder_keys.clear()
            for root_idx in self._tree_model.root_folder_indices():
                root_key = self._tree_model.folder_key_for_index(root_idx)
                if root_key is not None:
                    self._explicitly_collapsed_roots.add(root_key)
            self._tree_view.collapseAll()
        finally:
            self._restoring_expansion = False

    def _sync_tree_filters(
        self,
        *,
        root_id: str | None = None,
        query: str | None = None,
        status: TranscriptStatus | None = None,
        ext: str | None = None,
        update_root: bool = False,
        update_status: bool = False,
        update_ext: bool = False,
        auto_expand_search: bool = False,
    ) -> None:
        self._tree_model.set_filters(
            root_id=root_id,
            query=query,
            status=status,
            ext=ext,
            update_root=update_root,
            update_status=update_status,
            update_ext=update_ext,
            refresh_now=False,
        )
        if self._view_mode == "tree":
            self._refresh_tree_model(auto_expand_search=auto_expand_search)
        else:
            self._tree_dirty = True

    # ------------------------------------------------------------------
    # Root Folder Management & Background Directory Scan
    # ------------------------------------------------------------------

    def reload_roots(self, roots: list[LibraryRoot], *, select_root_id: str | None = None) -> None:
        prev_root_id = select_root_id if select_root_id is not None else self._root_combo.currentData()
        new_sig = tuple((r.root_id, r.label, r.root_path) for r in roots)
        roots_changed = new_sig != self._roots_signature
        self._roots_signature = new_sig

        self._root_combo.blockSignals(True)
        self._root_combo.clear()
        self._root_combo.addItem("全部视频目录", None)
        selected_idx = 0
        for idx, root in enumerate(roots, start=1):
            self._root_combo.addItem(root.label, root.root_id)
            self._root_combo.setItemData(idx, root.root_path, Qt.ItemDataRole.ToolTipRole)
            if prev_root_id is not None and root.root_id == prev_root_id:
                selected_idx = idx
        self._root_combo.setCurrentIndex(selected_idx)
        self._root_combo.blockSignals(False)
        self._update_root_action_buttons()

        if roots_changed:
            if self._view_mode == "tree" and not self._tree_dirty:
                self._refresh_tree_model(auto_expand_search=False)
            else:
                self._tree_dirty = True

    def _update_root_action_buttons(self) -> None:
        has_roots = self._root_combo.count() > 1
        self._rescan_btn.setEnabled(has_roots and not self.is_scanning)

    def build_filter_menu(self) -> QMenu:
        """Build the compact status-filter, view-mode, and library/cache management popup menu."""
        menu = QMenu(self)
        status_group = QActionGroup(menu)
        status_group.setExclusive(True)
        for label, status_val, tip in STATUS_FILTER_OPTIONS:
            act = QAction(label, menu)
            act.setCheckable(True)
            act.setChecked(self._current_status_filter == status_val)
            act.setToolTip(tip)
            act.triggered.connect(lambda _checked=False, st=status_val: self.set_status_filter(st))
            status_group.addAction(act)
            menu.addAction(act)

        menu.addSeparator()
        view_group = QActionGroup(menu)
        view_group.setExclusive(True)

        act_tree_view = QAction("按目录层级显示", menu)
        act_tree_view.setCheckable(True)
        act_tree_view.setChecked(self._view_mode == "tree")
        act_tree_view.triggered.connect(lambda _checked=False: self.set_view_mode("tree", emit_signal=True))
        view_group.addAction(act_tree_view)
        menu.addAction(act_tree_view)

        act_flat_view = QAction("按扁平列表显示", menu)
        act_flat_view.setCheckable(True)
        act_flat_view.setChecked(self._view_mode == "flat")
        act_flat_view.triggered.connect(lambda _checked=False: self.set_view_mode("flat", emit_signal=True))
        view_group.addAction(act_flat_view)
        menu.addAction(act_flat_view)

        has_tree_folders = self._view_mode == "tree" and self._tree_model.folder_count > 0
        act_expand_all = QAction("展开全部文件夹", menu)
        act_expand_all.setEnabled(has_tree_folders)
        act_expand_all.triggered.connect(lambda _checked=False: self.expand_all_folders())
        menu.addAction(act_expand_all)

        act_collapse_all = QAction("折叠全部文件夹", menu)
        act_collapse_all.setEnabled(has_tree_folders)
        act_collapse_all.triggered.connect(lambda _checked=False: self.collapse_all_folders())
        menu.addAction(act_collapse_all)

        menu.addSeparator()
        act_cache = QAction("字幕缓存与失效记录管理...", menu)
        act_cache.triggered.connect(lambda _checked=False: self.manage_cache_requested.emit())
        menu.addAction(act_cache)

        selected_root_id = self._root_combo.currentData()
        act_remove_root = QAction("移除当前视频目录", menu)
        act_remove_root.setEnabled(isinstance(selected_root_id, str) and not self.is_scanning)
        act_remove_root.triggered.connect(lambda _checked=False: self._on_remove_root_clicked())
        menu.addAction(act_remove_root)
        return menu

    def _on_filter_button_clicked(self) -> None:
        # Keep button checked state anchored strictly to whether a non-default filter is active.
        self._filter_btn.setChecked(self._current_status_filter is not None)
        menu = self.build_filter_menu()
        anchor = self._filter_btn.mapToGlobal(QPoint(0, self._filter_btn.height() + 2))
        self._exec_context_menu(menu, anchor)
        self._filter_btn.setChecked(self._current_status_filter is not None)

    def _on_add_root_clicked(self) -> None:
        start_dir = self._controller.config.subtitle_studio.last_opened_root or ""
        chosen = QFileDialog.getExistingDirectory(self, "选择视频根目录", start_dir)
        if chosen:
            self.add_and_scan_root(Path(chosen))

    def add_and_scan_root(self, root_path: Path | str) -> LibraryRoot:
        """Register `root_path` in config + `MediaStore` and launch non-blocking background scan."""
        root = self._controller.add_library_root(root_path)
        self.reload_roots(self._controller.list_library_roots(), select_root_id=root.root_id)
        self._model.set_filters(root_id=root.root_id, update_root=True)
        self._sync_tree_filters(root_id=root.root_id, update_root=True)
        self._update_count_label()
        self.start_background_scan(Path(root.root_path))
        return root

    def rescan_selected_root(self) -> None:
        root_id = self._root_combo.currentData()
        if isinstance(root_id, str):
            root = self._controller.media_store.get_library_root(root_id)
            if root is not None:
                self.start_background_scan(Path(root.root_path))
                return
        roots = self._controller.list_library_roots()
        if roots:
            self.start_background_scan(Path(roots[0].root_path))

    def _on_remove_root_clicked(self) -> None:
        root_id = self._root_combo.currentData()
        if isinstance(root_id, str):
            self._controller.remove_library_root(root_id, delete_media=True)
            self._model.set_filters(root_id=None, update_root=True)
            self._sync_tree_filters(root_id=None, update_root=True)
            self._update_count_label()

    def _on_root_combo_changed(self, _index: int) -> None:
        raw = self._root_combo.currentData()
        root_id = raw if isinstance(raw, str) else None
        self._model.set_filters(root_id=root_id, update_root=True)
        self._sync_tree_filters(root_id=root_id, update_root=True)
        self._update_root_action_buttons()
        self._update_count_label()

    def start_background_scan(self, root_path: Path) -> None:
        """Scan `root_path` on a background `QThread` so UI stays responsive on 10,000+ files."""
        if self.is_scanning:
            return
        self._scan_cancel = threading.Event()
        db_path = resolve_media_store_db_path(self._controller.media_store)

        thread = QThread(self)
        worker = _DirectoryScanWorker(root_path, db_path, self._scan_cancel)
        worker.moveToThread(thread)

        thread.started.connect(worker.run)
        worker.progress.connect(self._on_scan_progress)
        worker.scan_completed.connect(self._on_worker_scan_completed)
        worker.records_ready.connect(self._on_worker_records_ready)
        worker.failed.connect(self._on_worker_scan_failed)
        worker.finished.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        thread.finished.connect(self._on_scan_thread_finished)
        thread.finished.connect(thread.deleteLater)

        self._scan_thread = thread
        self._scan_worker = worker
        self._status_label.setText("正在后台扫描视频目录...")
        self._update_root_action_buttons()
        self.scan_started.emit(str(root_path))
        thread.start()

    def _on_scan_progress(self, found: int) -> None:
        self._status_label.setText(f"正在扫描... 已发现 {found:,} 个视频")

    def _on_worker_scan_completed(self, result_obj: object) -> None:
        if isinstance(result_obj, ScanResult):
            self.refresh_list()
            self._status_label.setText(
                f"共 {self._model.total_count:,} 个视频（本次新增 {result_obj.added}，更新 {result_obj.updated}）"
            )
            self.scan_finished.emit(result_obj)

    def _on_worker_records_ready(self, root_path_str: str, records_obj: object) -> None:
        if isinstance(records_obj, list):
            typed_records = [rec for rec in records_obj if isinstance(rec, ScannedMediaRecord)]
            result = self._controller.sync_scanned_records(root_path_str, typed_records)
            self.refresh_list()
            self._status_label.setText(
                f"共 {self._model.total_count:,} 个视频（本次新增 {result.added}，更新 {result.updated}）"
            )
            self.scan_finished.emit(result)

    def _on_worker_scan_failed(self, message: str) -> None:
        self._status_label.setText(f"扫描失败：{message}")
        self.scan_failed.emit(message)

    def _on_scan_thread_finished(self) -> None:
        self._scan_thread = None
        self._scan_worker = None
        self._update_root_action_buttons()

    def shutdown(self) -> None:
        """Stop any running background scan thread cleanly before teardown."""
        self._scan_cancel.set()
        thread = self._scan_thread
        if thread is not None and thread.isRunning():
            thread.quit()
            thread.wait(2000)
        self._scan_thread = None
        self._scan_worker = None

    # ------------------------------------------------------------------
    # Filtering, Selection & Context Menus
    # ------------------------------------------------------------------

    def _on_search_text_changed(self, _text: str) -> None:
        self._search_timer.start()

    def _apply_search_query_text(self, text: str) -> int:
        cleaned = text.strip()
        should_auto_expand = bool(cleaned) and cleaned != self._last_search_query
        self._last_search_query = cleaned
        count = self._model.set_filters(query=text)
        self._sync_tree_filters(query=text, auto_expand_search=should_auto_expand)
        self._update_count_label()
        return count

    def _apply_search_query(self) -> None:
        self._apply_search_query_text(self._search_input.text())

    def set_search_query_immediate(self, text: str) -> int:
        """Set search query immediately (used by tests and programmatic jumps)."""
        self._search_timer.stop()
        self._search_input.blockSignals(True)
        self._search_input.setText(text)
        self._search_input.blockSignals(False)
        return self._apply_search_query_text(text)

    def set_status_filter(self, status: TranscriptStatus | None) -> int:
        self._current_status_filter = status
        self._filter_btn.setChecked(status is not None)
        if status is None:
            self._active_filter_pill.setVisible(False)
            self._active_filter_pill.setText("")
        else:
            label = next((lbl for lbl, st, _tip in STATUS_FILTER_OPTIONS if st == status), status.value)
            self._active_filter_pill.setText(f"{label} ×")
            self._active_filter_pill.setVisible(True)
        count = self._model.set_filters(status=status, update_status=True)
        self._sync_tree_filters(status=status, update_status=True)
        self._update_count_label()
        return count

    def set_active_media_key(self, media_key: str | None) -> None:
        self._model.set_active_media_key(media_key)
        self._tree_model.set_active_media_key(media_key)
        viewport = self._tree_view.viewport()
        if viewport is not None:
            viewport.update()

    def refresh_list(self) -> int:
        count = self._model.refresh()
        if self._view_mode == "tree":
            self._refresh_tree_model(auto_expand_search=False)
        else:
            self._tree_dirty = True
        self._update_count_label()
        return count

    def _update_count_label(self) -> None:
        if self.is_scanning:
            return
        total = self._model.total_count
        self._status_label.setText(f"共 {total:,} 个视频")
        self._batch_btn.setEnabled(total > 0)

    def _selected_media_keys_for_view(self, view: QAbstractItemView) -> list[str]:
        sel_model = view.selectionModel()
        if sel_model is None:
            return []
        keys: list[str] = []
        seen: set[str] = set()
        for idx in sel_model.selectedIndexes():
            if idx.column() != 0:
                continue
            if view is self._tree_view and self._tree_model.is_folder_index(idx):
                continue
            key = idx.data(int(MediaFileRoles.MEDIA_KEY))
            if isinstance(key, str) and key and key not in seen:
                seen.add(key)
                keys.append(key)
        return keys

    def selected_media_keys(self) -> list[str]:
        return self._selected_media_keys_for_view(self.active_view)

    def _selected_tree_folder_media_keys(self, *, limit: int = 500) -> list[str]:
        sel_model = self._tree_view.selectionModel()
        if sel_model is None:
            return []
        keys: list[str] = []
        seen: set[str] = set()
        for idx in sel_model.selectedIndexes():
            if idx.column() != 0 or not self._tree_model.is_folder_index(idx):
                continue
            remaining = max(0, limit - len(keys))
            if remaining == 0:
                break
            for key in self._tree_model.collect_folder_media_keys(idx, limit=remaining):
                if key not in seen:
                    seen.add(key)
                    keys.append(key)
        return keys

    def _on_item_activated(self, index: QModelIndex) -> None:
        if not index.isValid():
            return
        key = index.data(int(MediaFileRoles.MEDIA_KEY))
        if isinstance(key, str) and key:
            self.media_selected.emit(key)

    def _on_tree_item_clicked(self, index: QModelIndex) -> None:
        if not index.isValid():
            return
        if self._tree_model.is_folder_index(index):
            self._toggle_folder_index(index)
            return
        key = index.data(int(MediaFileRoles.MEDIA_KEY))
        if isinstance(key, str) and key:
            self.media_selected.emit(key)

    def _on_tree_item_activated(self, index: QModelIndex) -> None:
        if not index.isValid() or self._tree_model.is_folder_index(index):
            return
        key = index.data(int(MediaFileRoles.MEDIA_KEY))
        if isinstance(key, str) and key:
            self.media_selected.emit(key)

    def _on_batch_transcribe_clicked(self) -> None:
        keys = self._model.collect_filtered_media_keys(limit=500)
        if keys:
            self.batch_transcribe_requested.emit(keys)

    def _on_enqueue_selected_clicked(self) -> None:
        keys = self.selected_media_keys()
        if not keys and self._view_mode == "tree":
            keys = self._selected_tree_folder_media_keys(limit=500)
        if not keys:
            cur = self._controller.current_media_key
            if cur:
                keys = [cur]
        if keys:
            self.enqueue_selected_requested.emit(keys)

    def _is_media_actively_transcribing(self, media_key: str, entry: MediaFileEntry | None = None) -> bool:
        if entry is not None and entry.media_key == media_key and entry.transcript_status == TranscriptStatus.RUNNING:
            return True
        return bool(self._controller.is_media_actively_transcribing(media_key))

    def build_file_context_menu(
        self,
        entry: MediaFileEntry,
        *,
        selected_keys: Sequence[str] | None = None,
    ) -> QMenu:
        """Build the native context menu for a file entry in flat or directory-tree mode."""
        menu = QMenu(self)
        act_reveal = QAction("在资源管理器中显示", menu)
        act_reveal.triggered.connect(
            lambda _checked=False, k=entry.media_key: self.reveal_in_explorer_requested.emit(k)
        )
        act_open_dir = QAction("打开所在文件夹", menu)
        act_open_dir.triggered.connect(
            lambda _checked=False, k=entry.media_key: self.open_containing_folder_requested.emit(k)
        )
        act_copy_path = QAction("复制文件路径", menu)
        act_copy_path.triggered.connect(lambda _checked=False, k=entry.media_key: self.copy_file_path_requested.emit(k))
        act_transcribe = QAction("开始 AI 字幕识别", menu)
        act_transcribe.triggered.connect(
            lambda _checked=False, k=entry.media_key: self.transcribe_single_requested.emit(k)
        )

        if selected_keys is not None:
            delete_keys = [k for k in dict.fromkeys(selected_keys) if k]
        else:
            cur_sel = self.selected_media_keys()
            delete_keys = cur_sel if (entry.media_key in cur_sel and len(cur_sel) > 1) else [entry.media_key]
        if not delete_keys:
            delete_keys = [entry.media_key]

        queue_keys = list(delete_keys) if len(delete_keys) > 1 else [entry.media_key]
        act_queue = QAction("加入转写队列", menu)
        act_queue.triggered.connect(lambda _checked=False, ks=queue_keys: self.enqueue_selected_requested.emit(ks))

        is_active_asr = self._is_media_actively_transcribing(entry.media_key, entry)
        act_clear_cache = QAction("清除此视频字幕缓存", menu)
        act_clear_cache.setEnabled(
            not is_active_asr and (entry.segment_count > 0 or entry.transcript_status != TranscriptStatus.UNTRANSCRIBED)
        )
        act_clear_cache.triggered.connect(
            lambda _checked=False, k=entry.media_key: self.clear_transcript_requested.emit(k)
        )
        act_remove_entry = QAction("从字幕库中移除此记录", menu)
        act_remove_entry.setEnabled(not is_active_asr)
        act_remove_entry.triggered.connect(
            lambda _checked=False, k=entry.media_key: self.remove_media_entry_requested.emit(k)
        )

        all_delete_active = all(self._is_media_actively_transcribing(k, entry) for k in delete_keys)
        delete_label = (
            f"删除选中的 {len(delete_keys)} 个源文件（移入回收站）..."
            if len(delete_keys) > 1
            else "删除源文件（移入回收站）..."
        )
        act_delete_source = QAction(delete_label, menu)
        act_delete_source.setEnabled(not all_delete_active)
        act_delete_source.triggered.connect(
            lambda _checked=False, ks=list(delete_keys): self.delete_source_files_requested.emit(ks)
        )

        menu.addAction(act_reveal)
        menu.addAction(act_open_dir)
        menu.addAction(act_copy_path)
        menu.addSeparator()
        menu.addAction(act_transcribe)
        menu.addAction(act_queue)
        menu.addSeparator()
        menu.addAction(act_clear_cache)
        menu.addAction(act_remove_entry)
        menu.addSeparator()
        menu.addAction(act_delete_source)
        return menu

    def _resolve_folder_index(self, folder_key: FolderKey | None) -> QModelIndex:
        if folder_key is None:
            return QModelIndex()
        return self._tree_model.index_for_folder_key(folder_key)

    def _toggle_folder_by_key(self, folder_key: FolderKey | None) -> None:
        live_idx = self._resolve_folder_index(folder_key)
        if live_idx.isValid():
            self._toggle_folder_index(live_idx)

    def _expand_folder_subtree_by_key(self, folder_key: FolderKey | None) -> None:
        live_idx = self._resolve_folder_index(folder_key)
        if live_idx.isValid():
            self.expand_folder_subtree(live_idx)

    def _enqueue_folder_subtree_by_key(self, folder_key: FolderKey | None) -> None:
        live_idx = self._resolve_folder_index(folder_key)
        if live_idx.isValid():
            self._on_enqueue_folder_subtree(live_idx)

    def build_folder_context_menu(self, index: QModelIndex) -> QMenu:
        """Build the native context menu for a folder node in directory-tree mode.

        Captures immutable `FolderKey` instead of raw `QModelIndex` so a background model
        reset while `QMenu.exec()` runs never dereferences a freed `_TreeFolderNode`.
        """
        menu = QMenu(self)
        folder_key = self._tree_model.folder_key_for_index(index)
        is_expanded = self._tree_view.isExpanded(index)
        toggle_label = "折叠此文件夹" if is_expanded else "展开此文件夹"
        act_toggle = QAction(toggle_label, menu)
        act_toggle.setEnabled(folder_key is not None)
        act_toggle.triggered.connect(lambda _checked=False, fk=folder_key: self._toggle_folder_by_key(fk))

        has_subfolders = self._tree_model.subfolder_count(index) > 0
        act_expand_sub = QAction("展开子目录", menu)
        act_expand_sub.setEnabled(folder_key is not None and has_subfolders)
        act_expand_sub.triggered.connect(lambda _checked=False, fk=folder_key: self._expand_folder_subtree_by_key(fk))

        raw_path = index.data(int(MediaFileRoles.FOLDER_PATH))
        folder_path = raw_path.strip() if isinstance(raw_path, str) else ""
        has_path = bool(folder_path)

        act_open_folder = QAction("在资源管理器中打开文件夹", menu)
        act_open_folder.setEnabled(has_path)
        act_open_folder.triggered.connect(
            lambda _checked=False, path=folder_path: self.open_folder_path_requested.emit(path)
        )

        act_copy_folder = QAction("复制文件夹路径", menu)
        act_copy_folder.setEnabled(has_path)
        act_copy_folder.triggered.connect(
            lambda _checked=False, path=folder_path: self.copy_raw_path_requested.emit(path)
        )

        raw_count = index.data(int(MediaFileRoles.FOLDER_FILE_COUNT))
        file_count = int(raw_count) if isinstance(raw_count, int) else 0
        act_enqueue_folder = QAction("将此文件夹内视频加入转写队列", menu)
        act_enqueue_folder.setEnabled(folder_key is not None and file_count > 0)
        act_enqueue_folder.triggered.connect(
            lambda _checked=False, fk=folder_key: self._enqueue_folder_subtree_by_key(fk)
        )

        menu.addAction(act_toggle)
        menu.addAction(act_expand_sub)
        menu.addSeparator()
        menu.addAction(act_open_folder)
        menu.addAction(act_copy_folder)
        menu.addSeparator()
        menu.addAction(act_enqueue_folder)
        return menu

    def _on_enqueue_folder_subtree(self, index: QModelIndex) -> None:
        keys = self._tree_model.collect_folder_media_keys(index, limit=500)
        if keys:
            self.enqueue_selected_requested.emit(keys)

    def _exec_context_menu(self, menu: QMenu, global_pos: QPoint) -> None:
        try:
            with contextlib.suppress(RuntimeError):
                menu.exec(global_pos)
        finally:
            menu.deleteLater()

    def _on_context_menu(self, pos: QPoint) -> None:
        index = self._list_view.indexAt(pos)
        if not index.isValid():
            return
        sel_model = self._list_view.selectionModel()
        if sel_model is not None and not sel_model.isSelected(index):
            sel_model.setCurrentIndex(
                index,
                QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Current,
            )
        entry = index.data(int(MediaFileRoles.ENTRY))
        if not isinstance(entry, MediaFileEntry):
            return
        selected = self._selected_media_keys_for_view(self._list_view)
        menu = self.build_file_context_menu(
            entry,
            selected_keys=selected if (entry.media_key in selected and len(selected) > 1) else [entry.media_key],
        )
        viewport = self._list_view.viewport()
        if viewport is not None:
            self._exec_context_menu(menu, viewport.mapToGlobal(pos))

    def _on_tree_context_menu(self, pos: QPoint) -> None:
        index = self._tree_view.indexAt(pos)
        if not index.isValid():
            return
        sel_model = self._tree_view.selectionModel()
        if sel_model is not None and not sel_model.isSelected(index):
            sel_model.setCurrentIndex(
                index,
                QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Current,
            )

        if self._tree_model.is_folder_index(index):
            menu = self.build_folder_context_menu(index)
        else:
            entry = index.data(int(MediaFileRoles.ENTRY))
            if not isinstance(entry, MediaFileEntry):
                return
            selected = self._selected_media_keys_for_view(self._tree_view)
            menu = self.build_file_context_menu(
                entry,
                selected_keys=selected if (entry.media_key in selected and len(selected) > 1) else [entry.media_key],
            )
        viewport = self._tree_view.viewport()
        if viewport is not None:
            self._exec_context_menu(menu, viewport.mapToGlobal(pos))


__all__ = [
    "AUTO_EXPAND_SEARCH_FOLDER_LIMIT",
    "SEARCH_DEBOUNCE_MS",
    "STATUS_FILTER_OPTIONS",
    "LibraryViewMode",
    "SubtitleLeftSidebar",
]
