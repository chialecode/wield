"""Qt Signal bridge and `MainDockWindow` registration facade for `model_hub` (`dock_only`).

Marshals background worker updates from pure-Python `ModelHubController` onto the Qt main
thread via `ModelHubQtBridge` signals and wires `left_sidebar`, `main_panel`, and
`right_sidebar` into `MainDockWindow`.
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
from wield.sdk.model_types import AssetDownloadProgress
from wield.tools.model_hub.controller import (
    AssetCategory,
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
        self._delete_confirmer = delete_confirmer
        self._active_category: AssetCategory = "all"
        self._selected_asset_id: str | None = self._controller.catalog[0].asset_id if self._controller.catalog else None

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
        self._left_sidebar.category_changed.connect(self._on_category_changed)
        self._left_sidebar.install_essential_bundle_requested.connect(self._on_install_bundle)
        self._left_sidebar.cancel_bundle_requested.connect(self._controller.cancel_bundle)
        self._left_sidebar.refresh_requested.connect(self._on_refresh_requested)

        # Main panel
        self._main_panel.asset_selected.connect(self._on_asset_selected)
        self._main_panel.download_requested.connect(self._on_download_requested)
        self._main_panel.cancel_requested.connect(self._on_cancel_requested)
        self._main_panel.set_default_requested.connect(self._on_set_default_requested)
        self._main_panel.locate_local_requested.connect(self._on_locate_local_requested)
        self._main_panel.open_dir_requested.connect(self._on_open_dir_requested)
        self._main_panel.delete_requested.connect(self._on_delete_requested)
        self._main_panel.refresh_requested.connect(self._on_refresh_requested)

        # Right sidebar
        self._right_sidebar.custom_url_saved.connect(self._on_custom_url_saved)
        self._right_sidebar.custom_url_reset.connect(self._on_custom_url_reset)
        self._right_sidebar.clear_manual_tool_path_requested.connect(self._on_clear_manual_tool_path)
        self._right_sidebar.change_models_dir_requested.connect(self._on_change_models_dir)
        self._right_sidebar.reset_models_dir_requested.connect(self._on_reset_models_dir)
        self._right_sidebar.open_models_dir_requested.connect(self._on_open_models_dir)

        # Qt main-thread bridge signals
        self._bridge.progress_updated.connect(self._on_bridge_progress)
        self._bridge.states_refreshed.connect(self._sync_all_views)
        self._bridge.asset_changed.connect(self.asset_changed.emit)
        self._bridge.config_changed.connect(self.config_changed.emit)
        self._bridge.privacy_lock_changed.connect(self._on_bridge_privacy_changed)

    def _sync_all_views(self) -> None:
        states = self._controller.list_states(self._active_category)
        if self._selected_asset_id is None and states:
            self._selected_asset_id = states[0].spec.asset_id

        self._main_panel.set_privacy_lock_banner(self._controller.privacy_lock)
        self._main_panel.set_assets(states, selected_asset_id=self._selected_asset_id)
        self._left_sidebar.update_summary(self._controller.summary())

        selected_state = None
        if self._selected_asset_id is not None:
            try:
                selected_state = self._controller.get_state(self._selected_asset_id)
            except KeyError:
                selected_state = states[0] if states else None
                self._selected_asset_id = selected_state.spec.asset_id if selected_state else None
        self._right_sidebar.set_asset(selected_state)
        self._right_sidebar.set_models_dir(
            self._controller.effective_paths.models,
            has_custom_override=bool(self._controller.config.models_dir.strip()),
        )

    def _on_bridge_progress(self, progress: object) -> None:
        if not isinstance(progress, AssetDownloadProgress):
            return
        try:
            state = self._controller.get_state(progress.asset_id)
        except KeyError:
            return
        self._main_panel.update_single_asset(state)
        if self._selected_asset_id == progress.asset_id:
            self._right_sidebar.set_asset(state)

    def _on_bridge_privacy_changed(self, enabled: bool) -> None:
        self._main_panel.set_privacy_lock_banner(enabled)
        self._sync_all_views()

    def _on_category_changed(self, category: str) -> None:
        if category in ("all", "asr_model", "vad_model", "binary_tool", "component_env"):
            self._active_category = category
        else:
            self._active_category = "all"
        self._sync_all_views()

    def _on_asset_selected(self, asset_id: str) -> None:
        self._selected_asset_id = asset_id
        self._main_panel.set_selected_asset(asset_id)
        try:
            self._right_sidebar.set_asset(self._controller.get_state(asset_id))
        except KeyError:
            self._right_sidebar.set_asset(None)

    def _on_refresh_requested(self) -> None:
        self._controller.refresh_all()

    def _on_install_bundle(self) -> None:
        self._controller.start_essential_bundle()

    def _on_download_requested(self, asset_id: str) -> None:
        self._controller.start_download(asset_id)

    def _on_cancel_requested(self, asset_id: str) -> None:
        self._controller.cancel_download(asset_id)

    def _on_set_default_requested(self, asset_id: str) -> None:
        try:
            self._controller.set_default_asr_model(asset_id)
        except ValueError as exc:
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
        managed_path = self._controller.downloader.target_path_for(asset_id)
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


__all__ = [
    "DeleteConfirmer",
    "DirPicker",
    "DirectoryOpener",
    "FilePicker",
    "ModelHubModule",
    "ModelHubQtBridge",
]
