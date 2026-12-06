"""Left Sidebar for Subtitle Studio: library roots, background scanner, filters, and 10,000+ file list."""

from __future__ import annotations

import contextlib
from pathlib import Path
import threading

from PySide6.QtCore import QItemSelectionModel, QModelIndex, QObject, QPoint, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QPushButton,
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
    MediaFileItemDelegate,
    MediaFileListModel,
    MediaFileRoles,
)
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.widgets import WieldIconButton, WieldPaneHeader

SEARCH_DEBOUNCE_MS = 150

STATUS_FILTER_OPTIONS: tuple[tuple[str, TranscriptStatus | None, str], ...] = (
    ("全部", None, "显示全部录播文件"),
    ("未转写", TranscriptStatus.UNTRANSCRIBED, "仅显示尚未生成字幕的录播"),
    ("转写中", TranscriptStatus.RUNNING, "仅显示正在转写的录播"),
    ("已转写", TranscriptStatus.COMPLETED, "仅显示已完成字幕识别的录播"),
    ("失败", TranscriptStatus.FAILED, "仅显示转写失败的录播"),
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
    """Collapsible left sidebar hosting root selector, background scanner, filters, and virtualized list."""

    media_selected = Signal(str)
    reveal_in_explorer_requested = Signal(str)
    open_containing_folder_requested = Signal(str)
    copy_file_path_requested = Signal(str)
    transcribe_single_requested = Signal(str)
    batch_transcribe_requested = Signal(list)
    enqueue_selected_requested = Signal(list)
    scan_started = Signal(str)
    scan_finished = Signal(object)
    scan_failed = Signal(str)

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
        self._model = MediaFileListModel(controller.media_store, parent=self)
        self._delegate = MediaFileItemDelegate(theme, parent=self)

        self._scan_thread: QThread | None = None
        self._scan_worker: _DirectoryScanWorker | None = None
        self._scan_cancel = threading.Event()
        self._status_buttons: dict[TranscriptStatus | None, QPushButton] = {}

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(SEARCH_DEBOUNCE_MS)
        self._search_timer.timeout.connect(self._apply_search_query)

        self._build_ui()
        self._wire_signals()
        self.reload_roots(controller.list_library_roots())
        self.refresh_list()

    @property
    def file_model(self) -> MediaFileListModel:
        return self._model

    @property
    def list_view(self) -> QListView:
        return self._list_view

    @property
    def search_input(self) -> QLineEdit:
        return self._search_input

    @property
    def root_combo(self) -> QComboBox:
        return self._root_combo

    @property
    def add_root_button(self) -> QPushButton:
        return self._add_root_btn

    @property
    def rescan_button(self) -> WieldIconButton:
        return self._rescan_btn

    @property
    def remove_root_button(self) -> WieldIconButton:
        return self._remove_root_btn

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

        # Header
        self._header = WieldPaneHeader("录播目录", parent=self)
        self._rescan_btn = WieldIconButton(
            "refresh",
            theme=self._theme,
            accessible_name="重新扫描当前录播目录",
            tooltip="重新扫描当前录播目录",
            icon_size=15,
            min_hit_size=32,
            parent=self._header,
        )
        self._remove_root_btn = WieldIconButton(
            "trash",
            theme=self._theme,
            accessible_name="移除当前录播目录",
            tooltip="移除当前选中的录播目录",
            icon_size=15,
            min_hit_size=32,
            object_name="WieldDangerIconButton",
            active_attr="status_err",
            parent=self._header,
        )
        self._header.add_action_widget(self._rescan_btn)
        self._header.add_action_widget(self._remove_root_btn)
        root_layout.addWidget(self._header)

        # Controls container
        controls = QWidget(self)
        ctrl_layout = QVBoxLayout(controls)
        ctrl_layout.setContentsMargins(10, 10, 10, 8)
        ctrl_layout.setSpacing(8)

        # Root folder selector + Add folder button
        self._root_combo = QComboBox(controls)
        self._root_combo.setObjectName("SubtitleComboBox")
        self._root_combo.setMinimumHeight(32)
        self._root_combo.setAccessibleName("选择录播根目录")
        self._root_combo.setToolTip("切换已保存的本地录播根目录")
        ctrl_layout.addWidget(self._root_combo)

        self._add_root_btn = QPushButton("+ 添加录播目录", controls)
        self._add_root_btn.setObjectName("WieldSubtleButton")
        self._add_root_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._add_root_btn.setMinimumSize(32, 32)
        self._add_root_btn.setAccessibleName("添加录播目录")
        self._add_root_btn.setToolTip("选择一个本地录播文件夹并后台扫描索引")
        ctrl_layout.addWidget(self._add_root_btn)

        # Instant filename search box (150ms debounce)
        self._search_input = QLineEdit(controls)
        self._search_input.setObjectName("SubtitleSearchInput")
        self._search_input.setPlaceholderText("搜索文件名...")
        self._search_input.setClearButtonEnabled(True)
        self._search_input.setMinimumHeight(32)
        self._search_input.setAccessibleName("搜索录播文件名")
        self._search_input.setToolTip("按文件名或相对路径实时过滤录播列表")
        ctrl_layout.addWidget(self._search_input)

        # Status filter bar (2 compact rows so labels never clip even at narrow sidebar widths)
        filter_grid = QGridLayout()
        filter_grid.setContentsMargins(0, 0, 0, 0)
        filter_grid.setHorizontalSpacing(4)
        filter_grid.setVerticalSpacing(4)
        self._status_group = QButtonGroup(self)
        self._status_group.setExclusive(True)

        for idx, (label, status_val, tip) in enumerate(STATUS_FILTER_OPTIONS):
            chip = QPushButton(label, controls)
            chip.setObjectName("SubtitleFilterChip")
            chip.setCheckable(True)
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.setMinimumHeight(26)
            chip.setAccessibleName(f"状态筛选：{label}")
            chip.setToolTip(tip)
            if status_val is None:
                chip.setChecked(True)
            self._status_group.addButton(chip)
            self._status_buttons[status_val] = chip
            chip.clicked.connect(lambda _checked=False, st=status_val: self.set_status_filter(st))
            row = 0 if idx < 3 else 1
            col = idx if idx < 3 else (idx - 3)
            filter_grid.addWidget(chip, row, col)
        ctrl_layout.addLayout(filter_grid)

        # Scan / count summary line
        self._status_label = QLabel("共 0 个录播", controls)
        self._status_label.setObjectName("WieldMutedText")
        self._status_label.setAccessibleName("录播数量与扫描状态")
        ctrl_layout.addWidget(self._status_label)

        root_layout.addWidget(controls)

        # Virtualized 10,000+ file list
        self._list_view = QListView(self)
        self._list_view.setObjectName("SubtitleFileListView")
        self._list_view.setModel(self._model)
        self._list_view.setItemDelegate(self._delegate)
        self._list_view.setUniformItemSizes(True)
        self._list_view.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._list_view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._list_view.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._list_view.setMouseTracking(True)
        self._list_view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._list_view.setAccessibleName("录播文件列表")
        root_layout.addWidget(self._list_view, 1)

        # Footer quick actions (borderless quiet actions)
        footer = QFrame(self)
        footer.setObjectName("SubtitleSidebarFooter")
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(10, 8, 10, 10)
        footer_layout.setSpacing(6)

        self._batch_btn = QPushButton("批量识别筛选结果", footer)
        self._batch_btn.setObjectName("SubtitleGhostButton")
        self._batch_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._batch_btn.setMinimumSize(32, 32)
        self._batch_btn.setAccessibleName("批量识别筛选结果")
        self._batch_btn.setToolTip("将当前筛选出的录播批量加入离线 AI 字幕识别队列")

        self._enqueue_btn = QPushButton("加入队列", footer)
        self._enqueue_btn.setObjectName("SubtitleGhostButton")
        self._enqueue_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._enqueue_btn.setMinimumSize(32, 32)
        self._enqueue_btn.setAccessibleName("将选中录播加入识别队列")
        self._enqueue_btn.setToolTip("将当前选中的录播加入串行 AI 识别队列")

        footer_layout.addWidget(self._batch_btn, 1)
        footer_layout.addWidget(self._enqueue_btn, 0)
        root_layout.addWidget(footer)

    def _wire_signals(self) -> None:
        self._add_root_btn.clicked.connect(self._on_add_root_clicked)
        self._rescan_btn.clicked.connect(self.rescan_selected_root)
        self._remove_root_btn.clicked.connect(self._on_remove_root_clicked)
        self._root_combo.currentIndexChanged.connect(self._on_root_combo_changed)
        self._search_input.textChanged.connect(self._on_search_text_changed)
        self._list_view.clicked.connect(self._on_item_activated)
        self._list_view.activated.connect(self._on_item_activated)
        self._list_view.customContextMenuRequested.connect(self._on_context_menu)
        self._batch_btn.clicked.connect(self._on_batch_transcribe_clicked)
        self._enqueue_btn.clicked.connect(self._on_enqueue_selected_clicked)
        self._theme.theme_changed.connect(self._on_theme_changed)

    def _on_theme_changed(self, _resolved: str) -> None:
        viewport = self._list_view.viewport()
        if viewport is not None:
            viewport.update()

    # ------------------------------------------------------------------
    # Root Folder Management & Background Directory Scan
    # ------------------------------------------------------------------

    def reload_roots(self, roots: list[LibraryRoot], *, select_root_id: str | None = None) -> None:
        prev_root_id = select_root_id if select_root_id is not None else self._root_combo.currentData()
        self._root_combo.blockSignals(True)
        self._root_combo.clear()
        self._root_combo.addItem("全部录播目录", None)
        selected_idx = 0
        for idx, root in enumerate(roots, start=1):
            self._root_combo.addItem(root.label, root.root_id)
            self._root_combo.setItemData(idx, root.root_path, Qt.ItemDataRole.ToolTipRole)
            if prev_root_id is not None and root.root_id == prev_root_id:
                selected_idx = idx
        self._root_combo.setCurrentIndex(selected_idx)
        self._root_combo.blockSignals(False)
        self._update_root_action_buttons()

    def _update_root_action_buttons(self) -> None:
        has_roots = self._root_combo.count() > 1
        selected_root_id = self._root_combo.currentData()
        self._rescan_btn.setEnabled(has_roots and not self.is_scanning)
        self._remove_root_btn.setEnabled(selected_root_id is not None and not self.is_scanning)

    def _on_add_root_clicked(self) -> None:
        start_dir = self._controller.config.subtitle_studio.last_opened_root or ""
        chosen = QFileDialog.getExistingDirectory(self, "选择录播根目录", start_dir)
        if chosen:
            self.add_and_scan_root(Path(chosen))

    def add_and_scan_root(self, root_path: Path | str) -> LibraryRoot:
        """Register `root_path` in config + `MediaStore` and launch non-blocking background scan."""
        root = self._controller.add_library_root(root_path)
        self.reload_roots(self._controller.list_library_roots(), select_root_id=root.root_id)
        self._model.set_filters(root_id=root.root_id, update_root=True)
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
            self._update_count_label()

    def _on_root_combo_changed(self, _index: int) -> None:
        raw = self._root_combo.currentData()
        root_id = raw if isinstance(raw, str) else None
        self._model.set_filters(root_id=root_id, update_root=True)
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
        self._status_label.setText("正在后台扫描录播目录...")
        self._update_root_action_buttons()
        self.scan_started.emit(str(root_path))
        thread.start()

    def _on_scan_progress(self, found: int) -> None:
        self._status_label.setText(f"正在扫描... 已发现 {found:,} 个录播")

    def _on_worker_scan_completed(self, result_obj: object) -> None:
        if isinstance(result_obj, ScanResult):
            self.refresh_list()
            self._status_label.setText(
                f"共 {self._model.total_count:,} 个录播（本次新增 {result_obj.added}，更新 {result_obj.updated}）"
            )
            self.scan_finished.emit(result_obj)

    def _on_worker_records_ready(self, root_path_str: str, records_obj: object) -> None:
        if isinstance(records_obj, list):
            typed_records = [rec for rec in records_obj if isinstance(rec, ScannedMediaRecord)]
            result = self._controller.sync_scanned_records(root_path_str, typed_records)
            self.refresh_list()
            self._status_label.setText(
                f"共 {self._model.total_count:,} 个录播（本次新增 {result.added}，更新 {result.updated}）"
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
    # Filtering, Selection & Context Menu
    # ------------------------------------------------------------------

    def _on_search_text_changed(self, _text: str) -> None:
        self._search_timer.start()

    def _apply_search_query(self) -> None:
        self._model.set_filters(query=self._search_input.text())
        self._update_count_label()

    def set_search_query_immediate(self, text: str) -> int:
        """Set search query immediately (used by tests and programmatic jumps)."""
        self._search_timer.stop()
        self._search_input.blockSignals(True)
        self._search_input.setText(text)
        self._search_input.blockSignals(False)
        count = self._model.set_filters(query=text)
        self._update_count_label()
        return count

    def set_status_filter(self, status: TranscriptStatus | None) -> int:
        btn = self._status_buttons.get(status)
        if btn is not None and not btn.isChecked():
            btn.setChecked(True)
        count = self._model.set_filters(status=status, update_status=True)
        self._update_count_label()
        return count

    def set_active_media_key(self, media_key: str | None) -> None:
        self._model.set_active_media_key(media_key)

    def refresh_list(self) -> int:
        count = self._model.refresh()
        self._update_count_label()
        return count

    def _update_count_label(self) -> None:
        if self.is_scanning:
            return
        total = self._model.total_count
        self._status_label.setText(f"共 {total:,} 个录播")
        self._batch_btn.setEnabled(total > 0)

    def selected_media_keys(self) -> list[str]:
        sel_model = self._list_view.selectionModel()
        if sel_model is None:
            return []
        keys: list[str] = []
        for idx in sel_model.selectedIndexes():
            key = idx.data(int(MediaFileRoles.MEDIA_KEY))
            if isinstance(key, str) and key not in keys:
                keys.append(key)
        return keys

    def _on_item_activated(self, index: QModelIndex) -> None:
        if not index.isValid():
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
        if not keys:
            cur = self._controller.current_media_key
            if cur:
                keys = [cur]
        if keys:
            self.enqueue_selected_requested.emit(keys)

    def build_file_context_menu(self, entry: MediaFileEntry) -> QMenu:
        """Build the native context menu for a file list entry."""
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
        act_queue = QAction("加入转写队列", menu)
        act_queue.triggered.connect(lambda _checked=False, k=entry.media_key: self.enqueue_selected_requested.emit([k]))

        menu.addAction(act_reveal)
        menu.addAction(act_open_dir)
        menu.addAction(act_copy_path)
        menu.addSeparator()
        menu.addAction(act_transcribe)
        menu.addAction(act_queue)
        return menu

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
        menu = self.build_file_context_menu(entry)
        viewport = self._list_view.viewport()
        if viewport is not None:
            self._exec_context_menu(menu, viewport.mapToGlobal(pos))


__all__ = [
    "SEARCH_DEBOUNCE_MS",
    "STATUS_FILTER_OPTIONS",
    "SubtitleLeftSidebar",
]
