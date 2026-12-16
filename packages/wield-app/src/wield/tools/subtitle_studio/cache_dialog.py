"""Subtitle Cache & Orphaned Missing-Source Transcript Manager dialog for Subtitle Studio.

Shows exact on-disk paths and sizes for `workspace.db` (where all recognized subtitles and FTS5
indexes are stored) and temporary `cache/`, lets users filter missing-source (orphaned) records
whose original video files were deleted externally, export SRT before cleanup, delete individual
or all orphaned caches, and run `VACUUM` to physically reclaim disk space.
"""

from __future__ import annotations

from collections.abc import Callable
import os
from pathlib import Path
import sqlite3

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from wield.core.media_store import CachedTranscriptEntry, SubtitleCacheSummary
from wield.sdk.media_types import TranscriptStatus
from wield.tools.subtitle_studio.controller import (
    SubtitleStudioController,
    default_export_dir,
    format_file_size,
    reveal_path_in_file_manager,
)
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.widgets import apply_button_variant, make_info_tip_button

_KEY_ROLE = int(Qt.ItemDataRole.UserRole) + 1
_EXISTS_ROLE = int(Qt.ItemDataRole.UserRole) + 2
_NAME_ROLE = int(Qt.ItemDataRole.UserRole) + 3
_SEG_COUNT_ROLE = int(Qt.ItemDataRole.UserRole) + 4
_RUNNING_ROLE = int(Qt.ItemDataRole.UserRole) + 5


def _build_cache_dialog_qss(theme: WieldTheme) -> str:
    t = theme.tokens
    hc_border = f"1px solid {t.border_hairline}"
    return f"""
QDialog#SubtitleCacheManagerDialog {{
    background-color: {t.surface_canvas};
    color: {t.text_primary};
}}

QFrame#CacheInfoCard {{
    background-color: {t.surface_card};
    border: {hc_border};
    border-radius: 12px;
}}

QLabel#CacheDialogTitle {{
    color: {t.text_primary};
    font-size: 15px;
    font-weight: 600;
    background: transparent;
}}

QLabel#CacheMutedText {{
    color: {t.text_muted};
    font-size: 12px;
    background: transparent;
}}

QLabel#CachePathText {{
    color: {t.text_secondary};
    font-family: "Cascadia Code", "Consolas", monospace;
    font-size: 11px;
    background: transparent;
}}

QPushButton#CacheFilterChip {{
    background-color: transparent;
    color: {t.text_secondary};
    border: none;
    border-radius: 8px;
    padding: 5px 11px;
    font-size: 12px;
    font-weight: 500;
}}

QPushButton#CacheFilterChip:hover {{
    background-color: {t.surface_hover};
    color: {t.text_primary};
}}

QPushButton#CacheFilterChip:checked {{
    background-color: {t.accent_soft};
    color: {t.accent_primary};
    font-weight: 600;
}}

QLineEdit#CacheSearchInput {{
    background-color: {t.surface_input};
    color: {t.text_primary};
    border: 1px solid transparent;
    border-radius: 8px;
    padding: 5px 10px;
    font-size: 12px;
}}

QLineEdit#CacheSearchInput:hover {{
    background-color: {t.surface_input_hover};
}}

QLineEdit#CacheSearchInput:focus {{
    background-color: {t.surface_input_focus};
    border: 2px solid {t.accent_primary};
    padding: 4px 9px;
}}

QListWidget#CacheEntryList {{
    background-color: {t.surface_card};
    color: {t.text_primary};
    border: {hc_border};
    border-radius: 10px;
    padding: 6px;
    outline: none;
}}

QListWidget#CacheEntryList::item {{
    padding: 8px 10px;
    border-radius: 8px;
}}

QListWidget#CacheEntryList::item:hover {{
    background-color: {t.surface_hover};
}}

QListWidget#CacheEntryList::item:selected {{
    background-color: {t.accent_soft};
    color: {t.text_primary};
}}
"""


class SubtitleCacheManagerDialog(QDialog):
    """Inspect `workspace.db` / `cache/` paths, orphaned missing-source subtitles, and reclaim disk space."""

    def __init__(
        self,
        *,
        controller: SubtitleStudioController,
        theme: WieldTheme,
        open_folder_handler: Callable[[Path], bool] | None = None,
        reveal_file_handler: Callable[[Path], bool] | None = None,
        confirm_handler: Callable[[str, str], bool] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("SubtitleCacheManagerDialog")
        self.setWindowTitle("字幕缓存与失效记录管理")
        self.resize(760, 540)
        self._controller = controller
        self._theme = theme
        self._open_folder_handler = open_folder_handler
        self._reveal_file_handler = reveal_file_handler
        self._confirm_handler = confirm_handler
        self._only_missing = True
        self._entries: list[CachedTranscriptEntry] = []
        self._summary: SubtitleCacheSummary | None = None

        self._build_ui()
        self._wire_signals()
        self.setStyleSheet(_build_cache_dialog_qss(theme))
        self.refresh_data()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(6)
        title = QLabel("字幕缓存与失效记录管理", self)
        title.setObjectName("CacheDialogTitle")
        title_row.addWidget(title)
        cache_tip = make_info_tip_button(
            "所有已识别的字幕与全文检索索引均集中保存在本地 SQLite 数据库（workspace.db）中；"
            "源视频在外部删除后，可在此定位、导出 SRT、清理失效记录并执行 VACUUM 压缩回收空间。",
            theme=self._theme,
            accessible_name="字幕缓存存储说明",
            parent=self,
        )
        title_row.addWidget(cache_tip)
        title_row.addStretch(1)
        layout.addLayout(title_row)

        subtitle = QLabel("管理本地字幕库与缺失源文件记录，支持导出备份及一键回收空间。", self)
        subtitle.setObjectName("CacheMutedText")
        layout.addWidget(subtitle)

        # Storage location summary card
        card = QFrame(self)
        card.setObjectName("CacheInfoCard")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(14, 12, 14, 12)
        card_layout.setSpacing(8)

        db_row = QHBoxLayout()
        db_row.setContentsMargins(0, 0, 0, 0)
        db_row.setSpacing(8)
        self._db_path_label = QLabel("数据库位置：--", card)
        self._db_path_label.setObjectName("CachePathText")
        self._db_path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._open_db_dir_btn = QPushButton("打开所在文件夹", card)
        self._open_db_dir_btn.setObjectName("CacheActionButton")
        apply_button_variant(self._open_db_dir_btn, "secondary", size="sm")
        self._open_db_dir_btn.setToolTip("在资源管理器中打开目录并定位选中 workspace.db")
        self._compact_btn = QPushButton("压缩数据库释放空间", card)
        self._compact_btn.setObjectName("CacheActionButton")
        apply_button_variant(self._compact_btn, "secondary", size="sm")
        db_row.addWidget(self._db_path_label, 1)
        db_row.addWidget(self._open_db_dir_btn)
        db_row.addWidget(self._compact_btn)
        card_layout.addLayout(db_row)

        cache_row = QHBoxLayout()
        cache_row.setContentsMargins(0, 0, 0, 0)
        cache_row.setSpacing(8)
        self._cache_dir_label = QLabel("临时缓存目录：--", card)
        self._cache_dir_label.setObjectName("CachePathText")
        self._cache_dir_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._clear_temp_btn = QPushButton("清空临时缓存", card)
        self._clear_temp_btn.setObjectName("CacheActionButton")
        apply_button_variant(self._clear_temp_btn, "ghost", size="sm")
        cache_row.addWidget(self._cache_dir_label, 1)
        cache_row.addWidget(self._clear_temp_btn)
        card_layout.addLayout(cache_row)

        self._stats_label = QLabel("统计加载中...", card)
        self._stats_label.setObjectName("CacheMutedText")
        card_layout.addWidget(self._stats_label)
        layout.addWidget(card)

        # Filter + search row
        filter_row = QHBoxLayout()
        filter_row.setContentsMargins(0, 0, 0, 0)
        filter_row.setSpacing(6)

        self._filter_group = QButtonGroup(self)
        self._filter_group.setExclusive(True)
        self._missing_chip = QPushButton("源文件已缺失 (0)", self)
        self._missing_chip.setObjectName("CacheFilterChip")
        self._missing_chip.setCheckable(True)
        self._missing_chip.setChecked(True)
        self._missing_chip.setCursor(Qt.CursorShape.PointingHandCursor)
        self._all_chip = QPushButton("全部已缓存字幕 (0)", self)
        self._all_chip.setObjectName("CacheFilterChip")
        self._all_chip.setCheckable(True)
        self._all_chip.setCursor(Qt.CursorShape.PointingHandCursor)
        self._filter_group.addButton(self._missing_chip)
        self._filter_group.addButton(self._all_chip)
        filter_row.addWidget(self._missing_chip)
        filter_row.addWidget(self._all_chip)

        filter_row.addStretch(1)
        self._search_input = QLineEdit(self)
        self._search_input.setObjectName("CacheSearchInput")
        self._search_input.setPlaceholderText("筛选文件名或原路径...")
        self._search_input.setClearButtonEnabled(True)
        self._search_input.setMinimumWidth(200)
        filter_row.addWidget(self._search_input)
        layout.addLayout(filter_row)

        # Entries list
        self._list_widget = QListWidget(self)
        self._list_widget.setObjectName("CacheEntryList")
        self._list_widget.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._list_widget.setAccessibleName("字幕缓存条目列表")
        layout.addWidget(self._list_widget, 1)

        self._feedback_label = QLabel("", self)
        self._feedback_label.setObjectName("CacheMutedText")
        layout.addWidget(self._feedback_label)

        # Bottom action buttons
        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(8)

        self._export_btn = QPushButton("导出选中 SRT", self)
        self._export_btn.setObjectName("CacheActionButton")
        apply_button_variant(self._export_btn, "secondary", size="sm")
        self._export_btn.setEnabled(False)

        self._delete_selected_btn = QPushButton("删除选中缓存", self)
        self._delete_selected_btn.setObjectName("CacheDangerButton")
        apply_button_variant(self._delete_selected_btn, "danger-ghost", size="sm")
        self._delete_selected_btn.setEnabled(False)

        self._purge_missing_btn = QPushButton("一键清理全部缺失源记录", self)
        self._purge_missing_btn.setObjectName("CacheDangerButton")
        apply_button_variant(self._purge_missing_btn, "danger", size="sm")

        self._close_btn = QPushButton("关闭", self)
        self._close_btn.setObjectName("CacheActionButton")
        apply_button_variant(self._close_btn, "ghost", size="sm")

        btn_row.addWidget(self._export_btn)
        btn_row.addWidget(self._delete_selected_btn)
        btn_row.addWidget(self._purge_missing_btn)
        btn_row.addStretch(1)
        btn_row.addWidget(self._close_btn)
        layout.addLayout(btn_row)

    def _wire_signals(self) -> None:
        self._missing_chip.clicked.connect(lambda _c=False: self.set_only_missing(True))
        self._all_chip.clicked.connect(lambda _c=False: self.set_only_missing(False))
        self._search_input.textChanged.connect(lambda _t: self._populate_list())
        self._list_widget.itemSelectionChanged.connect(self._sync_buttons)
        self._open_db_dir_btn.clicked.connect(self._on_open_db_dir)
        self._compact_btn.clicked.connect(self._on_compact_db)
        self._clear_temp_btn.clicked.connect(self._on_clear_temp_cache)
        self._export_btn.clicked.connect(self._on_export_selected)
        self._delete_selected_btn.clicked.connect(self._on_delete_selected)
        self._purge_missing_btn.clicked.connect(self._on_purge_all_missing)
        self._close_btn.clicked.connect(self.accept)

    @property
    def entry_list(self) -> QListWidget:
        return self._list_widget

    @property
    def missing_filter_button(self) -> QPushButton:
        return self._missing_chip

    @property
    def all_filter_button(self) -> QPushButton:
        return self._all_chip

    @property
    def purge_missing_button(self) -> QPushButton:
        return self._purge_missing_btn

    @property
    def delete_selected_button(self) -> QPushButton:
        return self._delete_selected_btn

    @property
    def compact_button(self) -> QPushButton:
        return self._compact_btn

    @property
    def db_path_label(self) -> QLabel:
        return self._db_path_label

    @property
    def open_db_dir_button(self) -> QPushButton:
        return self._open_db_dir_btn

    def set_only_missing(self, only_missing: bool) -> None:
        self._only_missing = bool(only_missing)
        self._missing_chip.setChecked(self._only_missing)
        self._all_chip.setChecked(not self._only_missing)
        self.refresh_data()

    def refresh_data(self) -> None:
        summary, all_entries = self._controller.inspect_subtitle_cache()
        self._summary = summary
        if summary.db_path is not None:
            self._db_path_label.setText(f"数据库位置：{summary.db_path}  （{format_file_size(summary.db_bytes)}）")
            self._open_db_dir_btn.setEnabled(summary.db_path.parent.exists())
            self._compact_btn.setEnabled(summary.db_path.exists())
        else:
            self._db_path_label.setText("数据库位置：内存模式（无落盘文件）")
            self._open_db_dir_btn.setEnabled(False)
            self._compact_btn.setEnabled(False)

        if summary.cache_dir is not None:
            self._cache_dir_label.setText(
                f"临时缓存目录：{summary.cache_dir}  （{format_file_size(summary.cache_dir_bytes)}）"
            )
            self._clear_temp_btn.setEnabled(summary.cache_dir_bytes > 0)
        else:
            self._cache_dir_label.setText("临时缓存目录：未配置")
            self._clear_temp_btn.setEnabled(False)

        self._stats_label.setText(
            f"已索引视频 {summary.total_media_count:,} 条 · 已缓存字幕 {summary.cached_transcript_count:,} 条"
            f"（共 {summary.total_segment_count:,} 段）· 源文件已缺失 {summary.missing_source_count:,} 条"
            f"（含字幕缓存 {summary.missing_source_transcript_count:,} 条，"
            f"约 {format_file_size(summary.missing_source_text_bytes)}）"
        )
        self._missing_chip.setText(f"源文件已缺失 ({summary.missing_source_count})")
        self._all_chip.setText(f"全部已缓存字幕 ({summary.cached_transcript_count})")
        self._purge_missing_btn.setEnabled(summary.missing_source_count > 0)

        if self._only_missing:
            self._entries = [e for e in all_entries if not e.source_exists]
        else:
            self._entries = [
                e for e in all_entries if e.segment_count > 0 or e.transcript_status != TranscriptStatus.UNTRANSCRIBED
            ]
        self._populate_list()

    def _populate_list(self) -> None:
        needle = self._search_input.text().strip().lower()
        self._list_widget.clear()
        for entry in self._entries:
            if needle and needle not in entry.display_name.lower() and needle not in entry.abs_path.lower():
                continue
            is_running = (
                entry.transcript_status == TranscriptStatus.RUNNING
                or self._controller.is_media_actively_transcribing(entry.media_key)
            )
            if is_running:
                status_tag = "正在转写中"
            elif not entry.source_exists:
                status_tag = "源文件已缺失"
            else:
                status_tag = "源文件存在"
            size_note = format_file_size(entry.text_bytes) if entry.text_bytes > 0 else "0 B"
            model_note = f" · {entry.model_id}" if entry.model_id else ""
            text = (
                f"[{status_tag}] {entry.display_name}  —  {entry.segment_count} 条字幕 · {size_note}{model_note}\n"
                f"原路径：{entry.abs_path}"
            )
            item = QListWidgetItem(text, self._list_widget)
            item.setData(_KEY_ROLE, entry.media_key)
            item.setData(_EXISTS_ROLE, entry.source_exists)
            item.setData(_NAME_ROLE, entry.display_name)
            item.setData(_SEG_COUNT_ROLE, entry.segment_count)
            item.setData(_RUNNING_ROLE, is_running)
            item.setToolTip(entry.abs_path)
        self._sync_buttons()

    def _selected_rows_meta(self) -> list[tuple[str, bool, str, int, bool]]:
        out: list[tuple[str, bool, str, int, bool]] = []
        for item in self._list_widget.selectedItems():
            key = item.data(_KEY_ROLE)
            exists = bool(item.data(_EXISTS_ROLE))
            name = str(item.data(_NAME_ROLE) or "")
            seg_count = int(item.data(_SEG_COUNT_ROLE) or 0)
            is_running = bool(item.data(_RUNNING_ROLE))
            if isinstance(key, str) and key:
                out.append((key, exists, name, seg_count, is_running))
        return out

    def _sync_buttons(self) -> None:
        selected = self._selected_rows_meta()
        deletable = [row for row in selected if not row[4]]
        self._delete_selected_btn.setEnabled(len(deletable) > 0)
        self._export_btn.setEnabled(len(selected) == 1 and selected[0][3] > 0)

    def _confirm(self, title: str, text: str) -> bool:
        if self._confirm_handler is not None:
            return bool(self._confirm_handler(title, text))
        if (
            os.environ.get("WIELD_QUIET", "").strip() == "1"
            or os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"
        ):
            return True
        box = QMessageBox(self)
        box.setWindowTitle(title)
        box.setText(text)
        box.setIcon(QMessageBox.Icon.Warning)
        ok_btn = box.addButton("确认清理", QMessageBox.ButtonRole.AcceptRole)
        cancel_btn = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel_btn)
        box.setEscapeButton(cancel_btn)
        box.exec()
        return box.clickedButton() is ok_btn

    def _on_open_db_dir(self) -> None:
        if self._summary is None or self._summary.db_path is None:
            return
        db_path = self._summary.db_path
        if db_path.is_file():
            if self._reveal_file_handler is not None:
                if self._reveal_file_handler(db_path):
                    return
            else:
                fallback_called = False

                def _tracked_fallback(folder_path: Path) -> bool:
                    nonlocal fallback_called
                    fallback_called = True
                    return (
                        bool(self._open_folder_handler(folder_path)) if self._open_folder_handler is not None else False
                    )

                fallback = _tracked_fallback if self._open_folder_handler is not None else None
                if reveal_path_in_file_manager(db_path, open_dir_fallback=fallback):
                    return
                if fallback_called:
                    return
        folder = db_path.parent
        if self._open_folder_handler is not None and folder.exists():
            self._open_folder_handler(folder)

    def _on_compact_db(self) -> None:
        try:
            before, after = self._controller.compact_subtitle_database()
        except sqlite3.Error as exc:
            self._feedback_label.setText(f"数据库当前正忙（可能有扫描或识别任务运行中），请稍后再试：{exc}")
            self.refresh_data()
            return
        saved = max(0, before - after)
        self._feedback_label.setText(
            f"数据库压缩完成：{format_file_size(before)} -> {format_file_size(after)}（释放 {format_file_size(saved)}）"
        )
        self.refresh_data()

    def _on_clear_temp_cache(self) -> None:
        reclaimed = self._controller.clear_temp_cache_dir()
        self._feedback_label.setText(f"已清空临时缓存目录，释放 {format_file_size(reclaimed)}。")
        self.refresh_data()

    def _on_export_selected(self) -> None:
        selected = self._selected_rows_meta()
        if len(selected) != 1 or selected[0][3] <= 0:
            return
        media_key, _exists, name, _segs, _running = selected[0]
        quiet = (
            os.environ.get("WIELD_QUIET", "").strip() == "1"
            or os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"
        )
        target_path: Path | None = None
        if not quiet:
            out_dir = default_export_dir(self._controller.paths)
            out_dir.mkdir(parents=True, exist_ok=True)
            chosen, _ = QFileDialog.getSaveFileName(
                self,
                "导出缓存字幕 (.srt)",
                str(out_dir / f"{Path(name).stem}.srt"),
                "SubRip 字幕 (*.srt)",
            )
            if not chosen:
                return
            target_path = Path(chosen)
        try:
            exported = self._controller.export_media_subtitles(media_key, output_path=target_path, fmt="srt")
        except (OSError, ValueError) as exc:
            self._feedback_label.setText(f"导出字幕失败：{exc}")
            return
        self._feedback_label.setText(f"已导出字幕：{exported.name}")

    def _on_delete_selected(self) -> None:
        selected = [row for row in self._selected_rows_meta() if not row[4]]
        if not selected:
            self._feedback_label.setText("正在转写中的视频不可清除缓存，请先取消识别任务。")
            return
        missing_keys = [k for k, exists, _, _, _ in selected if not exists]
        existing_keys = [k for k, exists, _, _, _ in selected if exists]
        if not self._confirm(
            "删除选中字幕缓存",
            f"确认处理选中的 {len(selected)} 项？（缺失源记录 {len(missing_keys)} 项将从库中彻底移除；"
            f"源文件仍存在的 {len(existing_keys)} 项将仅清空其字幕缓存、保留原视频文件。）",
        ):
            return
        try:
            removed_rows = self._controller.delete_media_entries(missing_keys) if missing_keys else 0
            cleared_segs = 0
            for key in existing_keys:
                cleared_segs += self._controller.clear_media_transcript(key)
            self._feedback_label.setText(
                f"已移除 {removed_rows} 条缺失源记录，并清空 {len(existing_keys)} 个视频的 {cleared_segs} 条字幕缓存。"
            )
        except sqlite3.Error as exc:
            self._feedback_label.setText(f"清理字幕缓存失败（数据库忙）：{exc}")
        finally:
            self.refresh_data()

    def _on_purge_all_missing(self) -> None:
        count = self._summary.missing_source_count if self._summary is not None else 0
        if count <= 0:
            return
        if not self._confirm(
            "清理全部缺失源记录",
            f"确认彻底删除全部 {count} 条源视频已不存在的记录及其孤立字幕缓存，并压缩数据库释放空间？",
        ):
            return
        deleted = 0
        try:
            deleted = self._controller.purge_missing_source_media(vacuum=False)
            if deleted > 0:
                self._controller.compact_subtitle_database()
            self._feedback_label.setText(f"已清理 {deleted} 条缺失源记录并完成数据库压缩。")
        except sqlite3.Error as exc:
            if deleted > 0:
                self._feedback_label.setText(
                    f"已清理 {deleted} 条缺失源记录；但数据库正忙暂未完成压缩，稍后可手动点击压缩：{exc}"
                )
            else:
                self._feedback_label.setText(f"清理缺失源记录失败（数据库忙）：{exc}")
        finally:
            self.refresh_data()
