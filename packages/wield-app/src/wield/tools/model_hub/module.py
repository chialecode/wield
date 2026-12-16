"""Qt Signal bridge and `MainDockWindow` registration facade for `model_hub` (`dock_only`).

Marshals background worker updates (asset downloads, Hugging Face search, repo tree inspection,
and multi-file HF downloads) from pure-Python `ModelHubController` onto the Qt main thread via
`ModelHubQtBridge` signals and wires `left_sidebar`, `main_panel`, and `right_sidebar` into
`MainDockWindow`.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QObject, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QFileDialog, QMessageBox
import shiboken6

from wield.core.config import ConfigManager, WieldConfig
from wield.core.paths import WieldPaths
from wield.media.downloader import AssetDownloadError, ReadOnlyAssetError
from wield.sdk.events import GatewayEvent
from wield.sdk.model_types import AssetDownloadProgress, AssetKind
from wield.tools.model_hub.controller import (
    AssetKindFilter,
    HfRepoInspectState,
    HfSearchState,
    ModelHubController,
    ModelHubListener,
)
from wield.tools.model_hub.left_sidebar import ModelHubLeftSidebar
from wield.tools.model_hub.main_panel import ModelHubMainPanel
from wield.tools.model_hub.right_sidebar import ModelHubRightSidebar
from wield.ui_kit.theme import WieldTheme
from wield.workbench.main_dock import MainDockWindow, ModuleRegistration

DirectoryOpener = Callable[[Path], None]
FilePicker = Callable[[str, str], str]
DirPicker = Callable[[str, str], str]
DeleteConfirmer = Callable[[str, str], bool]


def _default_open_directory(directory: Path) -> None:
    target = directory.expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))


class ModelHubQtBridge(QObject):
    """Thread-safe Qt Signal bridge translating `ModelHubController` callbacks to Qt main thread."""

    progress_updated = Signal(object)
    states_refreshed = Signal()
    asset_changed = Signal(str)
    config_changed = Signal(object)
    privacy_lock_changed = Signal(bool)
    error_occurred = Signal(str, str)
    hf_search_updated = Signal(object)
    hf_inspect_updated = Signal(object)
    hf_download_progress_updated = Signal(str, object)

    def __init__(self, controller: ModelHubController, *, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._controller = controller
        self._active = True
        self._listener = ModelHubListener(
            on_progress=self._on_progress,
            on_state_changed=self._on_state_changed,
            on_asset_changed=self._on_asset_changed,
            on_config_changed=self._on_config_changed,
            on_privacy_lock_changed=self._on_privacy_lock_changed,
            on_error=self._on_error,
            on_hf_search_updated=self._on_hf_search_updated,
            on_hf_inspect_updated=self._on_hf_inspect_updated,
            on_hf_download_progress=self._on_hf_download_progress,
        )
        self._unsubscribe = controller.add_listener(self._listener)

    def detach(self) -> None:
        self._active = False
        self._unsubscribe()

    def _can_emit(self) -> bool:
        return self._active and shiboken6.isValid(self)

    def _on_progress(self, progress: AssetDownloadProgress) -> None:
        if self._can_emit():
            self.progress_updated.emit(progress)

    def _on_state_changed(self) -> None:
        if self._can_emit():
            self.states_refreshed.emit()

    def _on_asset_changed(self, asset_id: str) -> None:
        if self._can_emit():
            self.asset_changed.emit(asset_id)

    def _on_config_changed(self, cfg: WieldConfig) -> None:
        if self._can_emit():
            self.config_changed.emit(cfg)

    def _on_privacy_lock_changed(self, enabled: bool) -> None:
        if self._can_emit():
            self.privacy_lock_changed.emit(enabled)

    def _on_error(self, asset_id: str, message: str) -> None:
        if self._can_emit():
            self.error_occurred.emit(asset_id, message)

    def _on_hf_search_updated(self, state: HfSearchState) -> None:
        if self._can_emit():
            self.hf_search_updated.emit(state)

    def _on_hf_inspect_updated(self, state: HfRepoInspectState) -> None:
        if self._can_emit():
            self.hf_inspect_updated.emit(state)

    def _on_hf_download_progress(self, repo_id: str, progress: AssetDownloadProgress) -> None:
        if self._can_emit():
            self.hf_download_progress_updated.emit(repo_id, progress)


class ModelHubModule(QObject):
    """Workbench module facade hosting `model_hub`'s 3 panes and `ModelHubController`."""

    asset_changed = Signal(str)
    config_changed = Signal(object)

    def __init__(
        self,
        *,
        paths: WieldPaths,
        theme: WieldTheme,
        config_manager: ConfigManager | None = None,
        controller: ModelHubController | None = None,
        directory_opener: DirectoryOpener | None = None,
        file_picker: FilePicker | None = None,
        dir_picker: DirPicker | None = None,
        mount_dir_picker: DirPicker | None = None,
        delete_confirmer: DeleteConfirmer | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        self._controller = (
            controller if controller is not None else ModelHubController(paths, config_manager=config_manager)
        )
        self._directory_opener = directory_opener if directory_opener is not None else _default_open_directory
        self._file_picker = file_picker
        self._dir_picker = dir_picker
        self._mount_dir_picker = mount_dir_picker
        self._delete_confirmer = delete_confirmer
        self._active_nav: str = "all"
        self._active_kind_filter: AssetKindFilter = "all"
        self._selected_bundle_by_app: dict[str, str] = {}
        self._selected_asset_id: str | None = self._controller.catalog[0].asset_id if self._controller.catalog else None
        self._selected_hf_repo_id: str | None = None

        self._left_sidebar = ModelHubLeftSidebar(theme=theme)
        self._main_panel = ModelHubMainPanel(theme=theme)
        self._right_sidebar = ModelHubRightSidebar(theme=theme)
        self._bridge = ModelHubQtBridge(self._controller, parent=self)

        self._wire_signals()
        self._sync_all_views()

    @property
    def controller(self) -> ModelHubController:
        return self._controller

    @property
    def bridge(self) -> ModelHubQtBridge:
        return self._bridge

    @property
    def left_sidebar(self) -> ModelHubLeftSidebar:
        return self._left_sidebar

    @property
    def main_panel(self) -> ModelHubMainPanel:
        return self._main_panel

    @property
    def right_sidebar(self) -> ModelHubRightSidebar:
        return self._right_sidebar

    @property
    def selected_asset_id(self) -> str | None:
        return self._selected_asset_id

    @property
    def selected_hf_repo_id(self) -> str | None:
        return self._selected_hf_repo_id

    @property
    def active_app_id(self) -> str:
        return self._active_nav if self._active_nav != "hf_search" else "all"

    @property
    def active_kind_filter(self) -> AssetKindFilter:
        return self._active_kind_filter

    def register_on(self, main_dock: MainDockWindow) -> ModuleRegistration:
        """Register `model_hub` (`dock_only`) onto `MainDockWindow` and bind Privacy Lock."""
        reg = main_dock.register_module(
            "model_hub",
            "模型与组件中心",
            "model_hub",
            main_widget=self._main_panel,
            left_sidebar=self._left_sidebar,
            right_sidebar=self._right_sidebar,
            bottom_bar=None,
            position="top",
        )
        main_dock.privacy_lock_toggled.connect(self.set_privacy_lock)
        # Fail-closed initial Privacy Lock sync (Hard Redline #5): never downgrade persisted lock=True.
        if self._controller.privacy_lock and not main_dock.is_privacy_lock_enabled():
            main_dock.set_privacy_lock(True, emit_signal=False)
        elif main_dock.is_privacy_lock_enabled() and not self._controller.privacy_lock:
            self.set_privacy_lock(True)
        return reg

    def set_privacy_lock(self, enabled: bool) -> None:
        self._controller.set_privacy_lock(enabled, persist=False)

    def apply_gateway_event(self, event: GatewayEvent) -> None:
        self._controller.apply_gateway_event(event)

    def shutdown(self) -> None:
        """Cancel active transfers, wait cleanly, and detach controller callbacks."""
        self._controller.cancel_all()
        self._controller.wait_for_idle(timeout=3.0)
        self._bridge.detach()

    # ------------------------------------------------------------------
    # Signal Wiring & UI Actions
    # ------------------------------------------------------------------

    def _wire_signals(self) -> None:
        # Left sidebar
        self._left_sidebar.nav_changed.connect(self._on_nav_changed)
        self._left_sidebar.refresh_requested.connect(self._on_refresh_requested)

        # Main panel (catalog, kind filter pills & dynamic app bundle strip)
        self._main_panel.kind_filter_changed.connect(self._on_kind_filter_changed)
        self._main_panel.bundle_preset_changed.connect(self._on_bundle_preset_changed)
        self._main_panel.bundle_install_requested.connect(self._on_bundle_install_requested)
        self._main_panel.bundle_cancel_requested.connect(self._controller.cancel_bundle)
        self._main_panel.asset_selected.connect(self._on_asset_selected)
        self._main_panel.download_requested.connect(self._on_download_requested)
        self._main_panel.cancel_requested.connect(self._on_cancel_requested)
        self._main_panel.set_default_requested.connect(self._on_set_default_requested)
        self._main_panel.locate_local_requested.connect(self._on_locate_local_requested)
        self._main_panel.open_dir_requested.connect(self._on_open_dir_requested)
        self._main_panel.delete_requested.connect(self._on_delete_requested)
        self._main_panel.refresh_requested.connect(self._on_refresh_requested)

        # Main panel (Hugging Face search & read-only mounts)
        self._main_panel.hf_search_requested.connect(self._on_hf_search_requested)
        self._main_panel.hf_gguf_search_requested.connect(self._on_hf_gguf_search_cta)
        self._main_panel.hf_repo_selected.connect(self._on_hf_repo_selected)
        self._main_panel.hf_repo_inspect_requested.connect(self._on_hf_repo_inspect_requested)
        self._main_panel.hf_repo_download_requested.connect(self._on_hf_repo_download_requested)
        self._main_panel.hf_repo_cancel_requested.connect(self._on_hf_repo_cancel_requested)
        self._main_panel.open_local_path_requested.connect(self._on_open_local_path)
        self._main_panel.remove_readonly_mount_requested.connect(self._on_remove_readonly_mount)

        # Right sidebar
        self._right_sidebar.custom_url_saved.connect(self._on_custom_url_saved)
        self._right_sidebar.custom_url_reset.connect(self._on_custom_url_reset)
        self._right_sidebar.clear_manual_tool_path_requested.connect(self._on_clear_manual_tool_path)
        self._right_sidebar.change_models_dir_requested.connect(self._on_change_models_dir)
        self._right_sidebar.reset_models_dir_requested.connect(self._on_reset_models_dir)
        self._right_sidebar.open_models_dir_requested.connect(self._on_open_models_dir)
        self._right_sidebar.add_readonly_mount_requested.connect(self._on_add_readonly_mount)
        self._right_sidebar.remove_readonly_mount_requested.connect(self._on_remove_readonly_mount)
        self._right_sidebar.hf_download_requested.connect(self._on_hf_repo_download_requested)
        self._right_sidebar.hf_cancel_requested.connect(self._on_hf_repo_cancel_requested)

        # Qt main-thread bridge signals
        self._bridge.progress_updated.connect(self._on_bridge_progress)
        self._bridge.states_refreshed.connect(self._sync_all_views)
        self._bridge.asset_changed.connect(self.asset_changed.emit)
        self._bridge.config_changed.connect(self.config_changed.emit)
        self._bridge.privacy_lock_changed.connect(self._on_bridge_privacy_changed)
        self._bridge.hf_search_updated.connect(self._on_bridge_hf_search_updated)
        self._bridge.hf_inspect_updated.connect(self._on_bridge_hf_inspect_updated)
        self._bridge.hf_download_progress_updated.connect(self._on_bridge_hf_download_progress)

    def _sync_all_views(self) -> None:
        summary = self._controller.summary()
        self._main_panel.set_privacy_lock_banner(self._controller.privacy_lock)
        self._left_sidebar.update_summary(summary)
        self._right_sidebar.set_models_dir(
            self._controller.effective_paths.models,
            has_custom_override=bool(self._controller.config.models_dir.strip()),
        )
        self._right_sidebar.set_readonly_mounts(self._controller.list_readonly_mounts())

        if self._active_nav == "hf_search":
            self._main_panel.set_view_mode("hf_search")
            self._right_sidebar.set_inspector_mode("hf_search")
            self._sync_hf_views()
            return

        app_id = self._active_nav
        if app_id != "all" and app_id not in summary.discovered_apps:
            app_id = "all"
            self._active_nav = "all"
            self._left_sidebar.set_active_nav("all", emit_signal=False)

        self._main_panel.set_view_mode("catalog", app_id=app_id)
        self._right_sidebar.set_inspector_mode("asset")

        self._main_panel.update_kind_counts(self._controller.kind_counts_for_app(app_id))
        self._main_panel.set_kind_filter(self._active_kind_filter, emit_signal=False)

        if app_id == "all":
            self._main_panel.set_app_bundle_context(
                "all",
                (),
                selected_bundle_id=None,
                any_bundle_running=summary.bundle_running,
            )
        else:
            app_bundles = self._controller.get_bundle_readiness_for_app(app_id, summary=summary)
            valid_ids = {entry.bundle.bundle_id for entry in app_bundles}
            chosen_bundle_id = self._selected_bundle_by_app.get(app_id)
            if chosen_bundle_id not in valid_ids:
                chosen_bundle_id = app_bundles[0].bundle.bundle_id if app_bundles else None
                if chosen_bundle_id is not None:
                    self._selected_bundle_by_app[app_id] = chosen_bundle_id
            self._main_panel.set_app_bundle_context(
                app_id,
                app_bundles,
                selected_bundle_id=chosen_bundle_id,
                any_bundle_running=summary.bundle_running,
            )

        states = self._controller.list_states(app_id=app_id, kind_filter=self._active_kind_filter)
        visible_ids = {st.spec.asset_id for st in states}
        if self._selected_asset_id not in visible_ids:
            self._selected_asset_id = states[0].spec.asset_id if states else None

        self._main_panel.set_assets(states, selected_asset_id=self._selected_asset_id)
        show_mounted = app_id in ("all", "ai_workbench", "subtitle_studio") and self._active_kind_filter in (
            "all",
            "llm_model",
        )
        self._main_panel.set_mounted_llm_models(
            self._controller.list_local_llm_models(readonly_only=True),
            show=show_mounted,
        )

        selected_state = None
        if self._selected_asset_id is not None:
            try:
                selected_state = self._controller.get_state(self._selected_asset_id)
            except KeyError:
                selected_state = states[0] if states else None
                self._selected_asset_id = selected_state.spec.asset_id if selected_state else None
        self._right_sidebar.set_asset(selected_state)

    def _sync_hf_views(self) -> None:
        installed = self._controller.installed_hf_repos()
        downloads = self._controller.active_hf_downloads()
        search_state = self._controller.hf_search_state

        self._main_panel.set_hf_search_state(
            search_state,
            installed_repos=installed,
            active_downloads=downloads,
            selected_repo_id=self._selected_hf_repo_id,
        )

        inspect_state: HfRepoInspectState | None = None
        if self._selected_hf_repo_id:
            current_inspect = self._controller.hf_inspect_state
            if current_inspect.repo_id == self._selected_hf_repo_id:
                inspect_state = current_inspect
            else:
                inspect_state = self._controller.get_cached_hf_inspect(self._selected_hf_repo_id)

        dl_prog = downloads.get(self._selected_hf_repo_id) if self._selected_hf_repo_id else None
        is_inst = (self._selected_hf_repo_id or "").lower() in installed
        self._right_sidebar.set_hf_inspect_state(
            inspect_state,
            download_progress=dl_prog,
            is_installed=is_inst,
            privacy_lock=self._controller.privacy_lock,
        )

    def _on_bridge_progress(self, progress: object) -> None:
        if not isinstance(progress, AssetDownloadProgress):
            return
        try:
            state = self._controller.get_state(progress.asset_id)
        except KeyError:
            return
        self._main_panel.update_single_asset(state)
        if self._selected_asset_id == progress.asset_id and self._active_nav != "hf_search":
            self._right_sidebar.set_asset(state)

    def _on_bridge_privacy_changed(self, enabled: bool) -> None:
        self._main_panel.set_privacy_lock_banner(enabled)
        self._sync_all_views()

    def _on_bridge_hf_search_updated(self, state_obj: object) -> None:
        if not isinstance(state_obj, HfSearchState):
            return
        installed = self._controller.installed_hf_repos()
        downloads = self._controller.active_hf_downloads()
        result_ids = [item.repo_id for item in state_obj.results]
        auto_inspect_repo: str | None = None
        if result_ids and (self._selected_hf_repo_id not in result_ids):
            self._selected_hf_repo_id = result_ids[0]
            auto_inspect_repo = result_ids[0]
        elif not result_ids:
            self._selected_hf_repo_id = None

        self._main_panel.set_hf_search_state(
            state_obj,
            installed_repos=installed,
            active_downloads=downloads,
            selected_repo_id=self._selected_hf_repo_id,
        )
        if auto_inspect_repo is not None:
            self._controller.start_hf_inspect(auto_inspect_repo)
        elif self._selected_hf_repo_id is None:
            self._right_sidebar.set_hf_inspect_state(None, privacy_lock=self._controller.privacy_lock)

    def _on_bridge_hf_inspect_updated(self, state_obj: object) -> None:
        if not isinstance(state_obj, HfRepoInspectState):
            return
        if self._selected_hf_repo_id is None or self._selected_hf_repo_id == state_obj.repo_id:
            self._selected_hf_repo_id = state_obj.repo_id
            installed = self._controller.installed_hf_repos()
            dl_prog = self._controller.get_hf_download_progress(state_obj.repo_id)
            self._right_sidebar.set_hf_inspect_state(
                state_obj,
                download_progress=dl_prog,
                is_installed=state_obj.repo_id.lower() in installed,
                privacy_lock=self._controller.privacy_lock,
            )
        # Keep card badges/sizes in sync after file tree reveals exact runtime size & engine.
        if state_obj.summary is not None and not state_obj.loading:
            installed = self._controller.installed_hf_repos()
            downloads = self._controller.active_hf_downloads()
            self._main_panel.set_hf_search_state(
                self._controller.hf_search_state,
                installed_repos=installed,
                active_downloads=downloads,
                selected_repo_id=self._selected_hf_repo_id,
            )

    def _on_bridge_hf_download_progress(self, repo_id: str, prog_obj: object) -> None:
        if not isinstance(prog_obj, AssetDownloadProgress):
            return
        installed = self._controller.installed_hf_repos()
        is_inst = repo_id.lower() in installed
        self._main_panel.update_hf_download_progress(repo_id, prog_obj, is_installed=is_inst)
        if self._selected_hf_repo_id == repo_id:
            inspect_state = self._controller.get_cached_hf_inspect(repo_id) or self._controller.hf_inspect_state
            has_files = bool(inspect_state.files) if inspect_state.repo_id == repo_id else True
            loading_tree = bool(inspect_state.loading) if inspect_state.repo_id == repo_id else False
            self._right_sidebar.update_hf_download_progress(
                prog_obj,
                is_installed=is_inst,
                privacy_lock=self._controller.privacy_lock,
                loading_tree=loading_tree,
                has_files=has_files,
            )

    def _on_nav_changed(self, nav_key: str) -> None:
        cleaned = nav_key.strip() or "all"
        self._active_nav = cleaned
        self._sync_all_views()

    def _on_kind_filter_changed(self, kind: str) -> None:
        if kind in ("all", "llm_model", "asr_model", "vad_model", "binary_tool", "component_env"):
            self._active_kind_filter = kind
        else:
            self._active_kind_filter = "all"
        self._sync_all_views()

    def _on_bundle_preset_changed(self, bundle_id: str) -> None:
        if self._active_nav not in ("all", "hf_search") and bundle_id.strip():
            self._selected_bundle_by_app[self._active_nav] = bundle_id.strip()

    def _on_bundle_install_requested(self, bundle_id: str) -> None:
        if not bundle_id.strip():
            return
        self._controller.install_bundle(bundle_id)

    def _on_asset_selected(self, asset_id: str) -> None:
        self._selected_asset_id = asset_id
        self._main_panel.set_selected_asset(asset_id)
        try:
            self._right_sidebar.set_asset(self._controller.get_state(asset_id))
        except KeyError:
            self._right_sidebar.set_asset(None)

    def _on_hf_search_requested(self, query: str, sort: str) -> None:
        gguf_only = self._main_panel.hf_search_mode == "gguf"
        self._controller.start_hf_search(query, sort=sort, gguf_only=gguf_only)

    def _on_hf_gguf_search_cta(self) -> None:
        self._active_nav = "hf_search"
        self._left_sidebar.set_active_nav("hf_search", emit_signal=False)
        self._main_panel.set_hf_search_mode("gguf", emit_signal=False)
        self._sync_all_views()

    def _on_hf_repo_selected(self, repo_id: str) -> None:
        self._selected_hf_repo_id = repo_id
        self._main_panel.set_selected_hf_repo(repo_id)
        self._controller.start_hf_inspect(repo_id, force_refresh=False)

    def _on_hf_repo_inspect_requested(self, repo_id: str) -> None:
        self._selected_hf_repo_id = repo_id
        self._main_panel.set_selected_hf_repo(repo_id)
        self._controller.start_hf_inspect(repo_id, force_refresh=True)

    def _on_hf_repo_download_requested(self, repo_id: str) -> None:
        self._selected_hf_repo_id = repo_id
        selected_quant = (
            self._right_sidebar.selected_hf_quant_label
            if self._right_sidebar.selected_hf_quant_label and self._right_sidebar.hf_repo_title_label.text() == repo_id
            else ""
        )
        self._controller.start_hf_repo_download(repo_id, quant_label=selected_quant)

    def _on_hf_repo_cancel_requested(self, repo_id: str) -> None:
        self._controller.cancel_hf_repo_download(repo_id)

    def _on_refresh_requested(self) -> None:
        self._controller.refresh_all()
        self._controller.schedule_disk_usage_refresh()

    def _on_download_requested(self, asset_id: str) -> None:
        self._controller.start_download(asset_id)

    def _on_cancel_requested(self, asset_id: str) -> None:
        self._controller.cancel_download(asset_id)

    def _on_set_default_requested(self, asset_id: str) -> None:
        try:
            state = self._controller.get_state(asset_id)
            if state.spec.kind == AssetKind.LLM_MODEL:
                self._controller.set_default_llm_model(asset_id)
            else:
                self._controller.set_default_asr_model(asset_id)
        except (KeyError, ValueError) as exc:
            self._right_sidebar.show_url_feedback(str(exc), error=True)

    def _on_locate_local_requested(self, asset_id: str) -> None:
        state = self._controller.get_state(asset_id)
        title = f"指定本地 {state.spec.engine} 可执行文件"
        start_dir = str(Path(state.local_path).parent)
        if self._file_picker is not None:
            chosen = self._file_picker(title, start_dir)
        else:
            chosen, _ = QFileDialog.getOpenFileName(
                self._main_panel,
                title,
                start_dir,
                "Executable Files (*.exe);;All Files (*)",
            )
        if not chosen or not chosen.strip():
            return
        self._controller.set_manual_tool_path(asset_id, chosen.strip())

    def _on_clear_manual_tool_path(self, asset_id: str) -> None:
        self._controller.set_manual_tool_path(asset_id, None)

    def _on_open_dir_requested(self, asset_id: str) -> None:
        target_dir = self._controller.resolved_open_directory(asset_id)
        self._directory_opener(target_dir)

    def _on_delete_requested(self, asset_id: str) -> None:
        state = self._controller.get_state(asset_id)
        if not state.is_deletable:
            return
        managed_path = self._controller.downloader.target_path_for(state.spec)
        title = "确认删除本地资产"
        body = f"确定要删除「{state.spec.display_name}」的本地文件吗？\n\n路径：{managed_path}"
        if self._delete_confirmer is not None:
            confirmed = self._delete_confirmer(title, body)
        else:
            reply = QMessageBox.question(
                self._main_panel,
                title,
                body,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            confirmed = reply == QMessageBox.StandardButton.Yes
        if not confirmed:
            return
        try:
            self._controller.delete_asset(asset_id)
        except (ReadOnlyAssetError, AssetDownloadError) as exc:
            self._right_sidebar.show_url_feedback(str(exc), error=True)

    def _on_custom_url_saved(self, asset_id: str, url: str) -> None:
        try:
            self._controller.set_custom_download_url(asset_id, url)
        except ValueError as exc:
            self._right_sidebar.show_url_feedback(f"无效的下载 URL：{exc}", error=True)
            return
        if url.strip():
            self._right_sidebar.show_url_feedback("已保存自定义下载 URL 覆写。", error=False)
        else:
            self._right_sidebar.show_url_feedback("已清空覆写，恢复默认官方源。", error=False)

    def _on_custom_url_reset(self, asset_id: str) -> None:
        self._controller.set_custom_download_url(asset_id, "")
        self._right_sidebar.show_url_feedback("已恢复默认官方源（DEC-019）。", error=False)

    def _on_change_models_dir(self) -> None:
        current_dir = str(self._controller.effective_paths.models)
        title = "选择模型存储目录（支持非系统盘）"
        if self._dir_picker is not None:
            chosen = self._dir_picker(title, current_dir)
        else:
            chosen = QFileDialog.getExistingDirectory(self._right_sidebar, title, current_dir)
        if not chosen or not chosen.strip():
            return
        self._controller.set_models_dir(chosen.strip())

    def _on_reset_models_dir(self) -> None:
        self._controller.set_models_dir("")

    def _on_open_models_dir(self) -> None:
        self._directory_opener(self._controller.effective_paths.models)

    def _on_open_local_path(self, raw_path: str) -> None:
        cleaned = raw_path.strip()
        if cleaned:
            self._directory_opener(Path(cleaned))

    def _on_add_readonly_mount(self) -> None:
        start_dir = str(self._controller.effective_paths.models)
        title = "选择要只读挂载的本地模型目录（Ollama / LM Studio / GGUF）"
        picker = self._mount_dir_picker if self._mount_dir_picker is not None else self._dir_picker
        if picker is not None:
            chosen = picker(title, start_dir)
        else:
            chosen = QFileDialog.getExistingDirectory(self._right_sidebar, title, start_dir)
        if not chosen or not chosen.strip():
            return
        try:
            mount = self._controller.add_readonly_model_mount(chosen.strip())
        except ValueError as exc:
            self._right_sidebar.show_mount_feedback(str(exc), error=True)
            return
        self._right_sidebar.show_mount_feedback(
            f"已只读挂载「{mount.label}」，发现 {mount.discovered_count} 个本地 GGUF 模型。",
            error=False,
        )

    def _on_remove_readonly_mount(self, mount_id: str) -> None:
        if self._controller.remove_readonly_model_mount(mount_id):
            self._right_sidebar.show_mount_feedback(
                "已移除只读挂载索引（磁盘上的原始 GGUF 文件完全保留）。",
                error=False,
            )


__all__ = [
    "DeleteConfirmer",
    "DirPicker",
    "DirectoryOpener",
    "FilePicker",
    "ModelHubModule",
    "ModelHubQtBridge",
]
