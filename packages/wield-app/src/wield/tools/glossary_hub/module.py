"""Qt Signal bridge and `MainDockWindow` registration facade for `glossary_hub` (`dock_only`).

Marshals background Bangumi API v0 search/extraction callbacks from pure-Python
`GlossaryHubController` onto the Qt main thread via `GlossaryHubQtBridge`, wires the
3 native panes (`left_sidebar`, `main_panel`, `right_sidebar`), and emits `glossaries_changed`
so `WieldDesktopShell` can keep Subtitle Studio synchronized with zero cross-tool imports.
"""

from __future__ import annotations

from collections.abc import Callable
import os
from pathlib import Path

from PySide6.QtCore import QObject, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtWidgets import QInputDialog, QMessageBox
import shiboken6

from wield.core.config import ConfigManager, WieldConfig
from wield.core.glossary_store import GlossaryStore
from wield.core.paths import WieldPaths
from wield.media.bangumi_client import BangumiApiClient
from wield.sdk.events import GatewayEvent, PrivacyLockChangedEvent
from wield.sdk.glossary_types import BangumiExtractOptions, GlossaryCategory
from wield.tools.glossary_hub.controller import (
    ExportFileKind,
    GlossaryHubController,
    GlossaryHubListener,
    GlossaryImportState,
    GlossarySearchState,
)
from wield.tools.glossary_hub.left_sidebar import GlossaryHubLeftSidebar
from wield.tools.glossary_hub.main_panel import GlossaryHubMainPanel
from wield.tools.glossary_hub.right_sidebar import GlossaryHubRightSidebar
from wield.ui_kit.theme import WieldTheme
from wield.workbench.main_dock import MainDockWindow, ModuleRegistration, RailPosition

MODULE_ID = "glossary_hub"
MODULE_TITLE = "术语库"
MODULE_ICON = "glossary_hub"

DirectoryOpener = Callable[[Path], None]
NamePrompter = Callable[[str, str, str], tuple[str, bool]]
DeleteConfirmer = Callable[[str, str], bool]
ClipboardCopier = Callable[[str], None]


def _default_open_directory(directory: Path) -> None:
    if os.environ.get("WIELD_QUIET", "").strip() == "1":
        return
    target = directory.expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))


def _default_clipboard_copy(text: str) -> None:
    if os.environ.get("WIELD_QUIET", "").strip() == "1":
        return
    clipboard = QGuiApplication.clipboard()
    if clipboard is not None:
        clipboard.setText(text)


class GlossaryHubQtBridge(QObject):
    """Thread-safe Qt Signal bridge relaying `GlossaryHubController` events to the GUI thread."""

    glossaries_changed = Signal()
    entries_changed = Signal(object)  # str | None
    search_updated = Signal(object)  # GlossarySearchState
    import_updated = Signal(object)  # GlossaryImportState
    privacy_lock_changed = Signal(bool)
    notice_received = Signal(str)
    error_occurred = Signal(str)

    def __init__(self, controller: GlossaryHubController, *, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._active = True
        self._listener = GlossaryHubListener(
            on_glossaries_changed=self._on_glossaries_changed,
            on_entries_changed=self._on_entries_changed,
            on_search_updated=self._on_search_updated,
            on_import_updated=self._on_import_updated,
            on_privacy_lock_changed=self._on_privacy_lock_changed,
            on_notice=self._on_notice,
            on_error=self._on_error,
        )
        self._unsubscribe = controller.add_listener(self._listener)

    def detach(self) -> None:
        self._active = False
        self._unsubscribe()

    def _can_emit(self) -> bool:
        return self._active and shiboken6.isValid(self)

    def _on_glossaries_changed(self) -> None:
        if self._can_emit():
            self.glossaries_changed.emit()

    def _on_entries_changed(self, glossary_id: str | None) -> None:
        if self._can_emit():
            self.entries_changed.emit(glossary_id)

    def _on_search_updated(self, state: GlossarySearchState) -> None:
        if self._can_emit():
            self.search_updated.emit(state)

    def _on_import_updated(self, state: GlossaryImportState) -> None:
        if self._can_emit():
            self.import_updated.emit(state)

    def _on_privacy_lock_changed(self, enabled: bool) -> None:
        if self._can_emit():
            self.privacy_lock_changed.emit(enabled)

    def _on_notice(self, message: str) -> None:
        if self._can_emit():
            self.notice_received.emit(message)

    def _on_error(self, message: str) -> None:
        if self._can_emit():
            self.error_occurred.emit(message)


class GlossaryHubModule(QObject):
    """Workbench module facade hosting `glossary_hub`'s 3 native panes and controller."""

    glossaries_changed = Signal()
    export_completed = Signal(str)

    def __init__(
        self,
        *,
        glossary_store: GlossaryStore,
        paths: WieldPaths,
        theme: WieldTheme,
        config_manager: ConfigManager | None = None,
        config: WieldConfig | None = None,
        bangumi_client: BangumiApiClient | None = None,
        access_token_getter: Callable[[], str] | None = None,
        controller: GlossaryHubController | None = None,
        clipboard_copier: ClipboardCopier | None = None,
        directory_opener: DirectoryOpener | None = None,
        name_prompter: NamePrompter | None = None,
        delete_confirmer: DeleteConfirmer | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        eff_copier = clipboard_copier if clipboard_copier is not None else _default_clipboard_copy
        self._controller = (
            controller
            if controller is not None
            else GlossaryHubController(
                glossary_store=glossary_store,
                paths=paths,
                config_manager=config_manager,
                config=config,
                bangumi_client=bangumi_client,
                access_token_getter=access_token_getter,
                clipboard_copier=eff_copier,
            )
        )
        self._directory_opener = directory_opener if directory_opener is not None else _default_open_directory
        self._name_prompter = name_prompter
        self._delete_confirmer = delete_confirmer

        self._active_category_filter: str = "all"
        self._active_search_filter: str = ""

        self._left_sidebar = GlossaryHubLeftSidebar(theme=theme)
        self._main_panel = GlossaryHubMainPanel(theme=theme)
        self._right_sidebar = GlossaryHubRightSidebar(theme=theme)
        self._bridge = GlossaryHubQtBridge(self._controller, parent=self)

        self._wire_signals()
        self._sync_all_views()

    @property
    def controller(self) -> GlossaryHubController:
        return self._controller

    @property
    def bridge(self) -> GlossaryHubQtBridge:
        return self._bridge

    @property
    def left_sidebar(self) -> GlossaryHubLeftSidebar:
        return self._left_sidebar

    @property
    def main_panel(self) -> GlossaryHubMainPanel:
        return self._main_panel

    @property
    def right_sidebar(self) -> GlossaryHubRightSidebar:
        return self._right_sidebar

    def register_on(
        self,
        main_dock: MainDockWindow,
        *,
        position: RailPosition = "top",
    ) -> ModuleRegistration:
        """Register `glossary_hub` (`dock_only`) onto `MainDockWindow` and bind Privacy Lock."""
        reg = main_dock.register_module(
            MODULE_ID,
            MODULE_TITLE,
            MODULE_ICON,
            main_widget=self._main_panel,
            left_sidebar=self._left_sidebar,
            right_sidebar=self._right_sidebar,
            bottom_bar=None,
            position=position,
        )
        main_dock.privacy_lock_toggled.connect(self.set_privacy_lock)
        if self._controller.privacy_lock and not main_dock.is_privacy_lock_enabled():
            main_dock.set_privacy_lock(True, emit_signal=False)
        elif main_dock.is_privacy_lock_enabled() and not self._controller.privacy_lock:
            self.set_privacy_lock(True)
        return reg

    def set_privacy_lock(self, enabled: bool) -> None:
        self._controller.set_privacy_lock(enabled)

    def reload_config(self, cfg: WieldConfig | None = None) -> None:
        self._controller.reload_config(cfg)

    def apply_gateway_event(self, event: GatewayEvent) -> None:
        if isinstance(event.payload, PrivacyLockChangedEvent):
            self.set_privacy_lock(event.payload.enabled)

    def shutdown(self) -> None:
        """Cancel active Bangumi requests, wait cleanly, and detach bridge callbacks."""
        self._controller.cancel_bangumi_tasks()
        self._controller.wait_for_idle(timeout=3.0)
        self._bridge.detach()

    # ------------------------------------------------------------------
    # Signal Wiring & UI Handlers
    # ------------------------------------------------------------------

    def _wire_signals(self) -> None:
        # Left sidebar
        self._left_sidebar.glossary_selected.connect(self._on_glossary_selected)
        self._left_sidebar.create_glossary_requested.connect(self._on_create_glossary)
        self._left_sidebar.rename_glossary_requested.connect(self._on_rename_glossary)
        self._left_sidebar.delete_glossary_requested.connect(self._on_delete_glossary)

        # Main panel
        self._main_panel.bangumi_submit_requested.connect(self._on_bangumi_submit)
        self._main_panel.bangumi_extract_subject_requested.connect(self._on_bangumi_extract_subject)
        self._main_panel.bangumi_cancel_requested.connect(self._controller.cancel_bangumi_tasks)
        self._main_panel.category_filter_changed.connect(self._on_category_filter_changed)
        self._main_panel.search_filter_changed.connect(self._on_search_filter_changed)
        self._main_panel.add_entry_requested.connect(self._on_add_entry)
        self._main_panel.select_all_requested.connect(self._on_select_all)
        self._main_panel.entry_enabled_toggled.connect(self._on_entry_enabled_toggled)
        self._main_panel.entry_edited.connect(self._on_entry_edited)
        self._main_panel.entry_delete_requested.connect(self._on_entry_delete)

        # Right sidebar
        self._right_sidebar.format_changed.connect(lambda _fmt: self._sync_export_preview())
        self._right_sidebar.copy_requested.connect(self._on_copy_requested)
        self._right_sidebar.export_file_requested.connect(self._on_export_file_requested)
        self._right_sidebar.open_export_dir_requested.connect(self._on_open_export_dir)

        # Bridge signals (guaranteed on Qt GUI thread)
        self._bridge.glossaries_changed.connect(self._on_bridge_glossaries_changed)
        self._bridge.entries_changed.connect(lambda _gid: self._sync_entries_and_preview())
        self._bridge.search_updated.connect(self._on_bridge_search_updated)
        self._bridge.import_updated.connect(self._on_bridge_import_updated)
        self._bridge.privacy_lock_changed.connect(self._main_panel.set_privacy_lock)
        self._bridge.notice_received.connect(lambda msg: self._right_sidebar.show_feedback(msg, error=False))
        self._bridge.error_occurred.connect(lambda msg: self._right_sidebar.show_feedback(msg, error=True))

    def _sync_all_views(self) -> None:
        self._main_panel.set_privacy_lock(self._controller.privacy_lock)
        glossaries = self._controller.list_glossaries()
        selected_id = self._controller.selected_glossary_id
        if selected_id and not any(g.glossary_id == selected_id for g in glossaries):
            selected_id = glossaries[0].glossary_id if glossaries else None
            self._controller.select_glossary(selected_id)
        self._left_sidebar.set_glossaries(glossaries, selected_id=selected_id)
        self._left_sidebar.update_summary(self._controller.summary())
        self._sync_entries_and_preview()

    def _sync_entries_and_preview(self) -> None:
        selected_id = self._controller.selected_glossary_id
        active_set = self._controller.get_glossary(selected_id) if selected_id else None
        if active_set is not None:
            refs_note = f" · 来源：{'、'.join(active_set.source_refs)}" if active_set.source_refs else ""
            subtitle = f"共 {active_set.entry_count} 条词条（已启用 {active_set.enabled_entry_count} 条）{refs_note}"
            self._main_panel.set_active_glossary_header(active_set.name, subtitle, has_glossary=True)
            cat_filter = None if self._active_category_filter == "all" else self._active_category_filter
            entries = self._controller.list_entries(
                active_set.glossary_id,
                category=cat_filter,
                search_query=self._active_search_filter,
            )
            self._main_panel.set_entries(entries)
        else:
            self._main_panel.set_active_glossary_header(
                "术语库与专有名词",
                "粘贴 Bangumi 链接/ID 一键提取专有名词，或点击左侧「+ 新建术语集」开始整理。",
                has_glossary=False,
            )
            self._main_panel.set_entries(())
        self._sync_export_preview()

    def _sync_export_preview(self) -> None:
        selected_id = self._controller.selected_glossary_id
        active_set = self._controller.get_glossary(selected_id) if selected_id else None
        if active_set is None:
            self._right_sidebar.set_preview("", enabled_count=0, total_count=0, has_glossary=False)
            return
        preview = self._controller.render_export(active_set.glossary_id, self._right_sidebar.active_format)
        self._right_sidebar.set_preview(
            preview,
            enabled_count=active_set.enabled_entry_count,
            total_count=active_set.entry_count,
            has_glossary=True,
        )

    def _prompt_name(self, title: str, label: str, default_text: str) -> tuple[str, bool]:
        if self._name_prompter is not None:
            return self._name_prompter(title, label, default_text)
        text, ok = QInputDialog.getText(self._left_sidebar, title, label, text=default_text)
        return text, bool(ok)

    def _on_bridge_glossaries_changed(self) -> None:
        glossaries = self._controller.list_glossaries()
        self._left_sidebar.set_glossaries(glossaries, selected_id=self._controller.selected_glossary_id)
        self._left_sidebar.update_summary(self._controller.summary())
        self._sync_entries_and_preview()
        self.glossaries_changed.emit()

    def _on_bridge_search_updated(self, state_obj: object) -> None:
        if isinstance(state_obj, GlossarySearchState):
            self._main_panel.set_search_state(state_obj)

    def _on_bridge_import_updated(self, state_obj: object) -> None:
        if isinstance(state_obj, GlossaryImportState):
            self._main_panel.set_import_state(state_obj)

    def _on_glossary_selected(self, glossary_id: str) -> None:
        self._controller.select_glossary(glossary_id)
        self._left_sidebar.update_summary(self._controller.summary())

    def _on_create_glossary(self) -> None:
        name, ok = self._prompt_name("新建术语集", "请输入术语集名称：", "新建术语集")
        if not ok or not name.strip():
            return
        self._controller.create_glossary(name.strip())

    def _on_rename_glossary(self, glossary_id: str) -> None:
        current = self._controller.get_glossary(glossary_id)
        if current is None:
            return
        name, ok = self._prompt_name("重命名术语集", "请输入新名称：", current.name)
        if not ok or not name.strip():
            return
        self._controller.rename_glossary(glossary_id, name.strip())

    def _on_delete_glossary(self, glossary_id: str) -> None:
        current = self._controller.get_glossary(glossary_id)
        if current is None:
            return
        title = "确认删除术语集"
        body = f"确定要删除术语集「{current.name}」（共 {current.entry_count} 条词条）吗？相关字幕工坊绑定将一并移除。"
        if self._delete_confirmer is not None:
            confirmed = self._delete_confirmer(title, body)
        else:
            reply = QMessageBox.question(
                self._left_sidebar,
                title,
                body,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            confirmed = reply == QMessageBox.StandardButton.Yes
        if confirmed:
            self._controller.delete_glossary(glossary_id)

    def _on_bangumi_submit(self, raw_input: str, merge_into_current: bool, opts_obj: object) -> None:
        opts = opts_obj if isinstance(opts_obj, BangumiExtractOptions) else BangumiExtractOptions()
        self._controller.submit_bangumi_input(
            raw_input,
            merge_into_selected=merge_into_current,
            options=opts,
        )

    def _on_bangumi_extract_subject(self, subject_id: int, merge_into_current: bool, opts_obj: object) -> None:
        opts = opts_obj if isinstance(opts_obj, BangumiExtractOptions) else BangumiExtractOptions()
        target_gid = self._controller.selected_glossary_id if merge_into_current else None
        self._controller.start_bangumi_extract(subject_id, target_glossary_id=target_gid, options=opts)

    def _on_category_filter_changed(self, category_key: str) -> None:
        self._active_category_filter = category_key or "all"
        self._sync_entries_and_preview()

    def _on_search_filter_changed(self, text: str) -> None:
        self._active_search_filter = text
        self._sync_entries_and_preview()

    def _on_add_entry(self) -> None:
        gid = self._controller.selected_glossary_id
        if not gid:
            return
        default_cat = (
            GlossaryCategory(self._active_category_filter)
            if self._active_category_filter in {c.value for c in GlossaryCategory}
            else GlossaryCategory.CUSTOM
        )
        self._controller.add_entry(gid, source_term="新词条", category=default_cat)

    def _on_select_all(self, enabled: bool) -> None:
        gid = self._controller.selected_glossary_id
        if not gid:
            return
        cat_filter = None if self._active_category_filter == "all" else self._active_category_filter
        self._controller.set_all_entries_enabled(gid, enabled, category=cat_filter)

    def _on_entry_enabled_toggled(self, entry_id: str, enabled: bool) -> None:
        self._controller.set_entry_enabled(entry_id, enabled)

    def _on_entry_edited(self, entry_id: str, fields_obj: object) -> None:
        if not isinstance(fields_obj, dict):
            return
        try:
            self._controller.update_entry(
                entry_id,
                category=fields_obj.get("category"),
                source_term=fields_obj.get("source_term"),
                reading=fields_obj.get("reading"),
                target_term=fields_obj.get("target_term"),
                aliases=fields_obj.get("aliases"),
                notes=fields_obj.get("notes"),
            )
        except (KeyError, ValueError) as exc:
            self._right_sidebar.show_feedback(str(exc), error=True)

    def _on_entry_delete(self, entry_id: str) -> None:
        self._controller.delete_entry(entry_id)

    def _on_copy_requested(self, fmt: str) -> None:
        if fmt not in ("llm_markdown", "llm_yaml", "llm_compact", "asr_hotwords"):
            return
        copied = self._controller.copy_export(self._controller.selected_glossary_id, fmt)
        if copied:
            self._right_sidebar.show_feedback(f"已复制 {len(copied)} 字符到剪贴板。", error=False)
        else:
            self._right_sidebar.show_feedback("当前没有可复制的已启用词条。", error=True)

    def _on_export_file_requested(self, file_kind: str) -> None:
        if file_kind not in ("md", "json", "csv", "tsv"):
            return
        kind: ExportFileKind = file_kind
        try:
            exported = self._controller.export_to_file(self._controller.selected_glossary_id, kind)
        except (KeyError, ValueError, OSError) as exc:
            self._right_sidebar.show_feedback(f"导出失败：{exc}", error=True)
            return
        self._right_sidebar.show_feedback(f"已导出：{exported.name}", error=False)
        self.export_completed.emit(str(exported))

    def _on_open_export_dir(self) -> None:
        self._directory_opener(self._controller.export_dir)


__all__ = [
    "ClipboardCopier",
    "DeleteConfirmer",
    "DirectoryOpener",
    "GlossaryHubModule",
    "GlossaryHubQtBridge",
    "MODULE_ICON",
    "MODULE_ID",
    "MODULE_TITLE",
    "NamePrompter",
]
