"""`MainDockWindow` registration facade for Wield's categorized Settings & About Center (`settings_center`)."""

from __future__ import annotations

from collections.abc import Callable

import httpx
from PySide6.QtCore import QObject, Signal

from wield.core.config import ConfigManager, WieldConfig
from wield.core.paths import WieldPaths
from wield.core.vault import SecretVault
from wield.tools.settings_center import LegalDocuments, SettingsCategoryId, parse_settings_category
from wield.tools.settings_center.left_sidebar import SettingsCenterLeftSidebar
from wield.tools.settings_center.llm_page import LlmSettingsPage, LlmTestHandler, VaultResetConfirmer
from wield.tools.settings_center.panel import (
    ClipboardWriter,
    ConnectivityTester,
    DirectoryOpener,
    DirPicker,
    FilePicker,
    SettingsCenterPanel,
    SystemProxyDetector,
    ThemeSwitchCallback,
)
from wield.ui_kit.theme import WieldTheme
from wield.workbench.main_dock import MainDockWindow, ModuleRegistration


class SettingsCenterModule(QObject):
    """Workbench module facade registering `settings_center` (`dock_only`) with left category navigation."""

    theme_mode_changed = Signal(str)
    config_changed = Signal(object)
    category_changed = Signal(str)
    open_module_requested = Signal(str)
    vault_changed = Signal()

    def __init__(
        self,
        *,
        paths: WieldPaths,
        theme: WieldTheme,
        config_manager: ConfigManager | None = None,
        version: str | None = None,
        legal_documents: LegalDocuments | None = None,
        on_theme_changed: ThemeSwitchCallback | None = None,
        file_picker: FilePicker | None = None,
        dir_picker: DirPicker | None = None,
        directory_opener: DirectoryOpener | None = None,
        clipboard_writer: ClipboardWriter | None = None,
        system_proxy_detector: SystemProxyDetector | None = None,
        connectivity_tester: ConnectivityTester | None = None,
        connectivity_transport: httpx.BaseTransport | None = None,
        vault: SecretVault | None = None,
        gateway_base_url_getter: Callable[[], str] | None = None,
        llm_test_handler: LlmTestHandler | None = None,
        confirm_vault_reset_handler: VaultResetConfirmer | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._left_sidebar = SettingsCenterLeftSidebar(theme=theme)
        self._panel = SettingsCenterPanel(
            paths=paths,
            theme=theme,
            config_manager=config_manager,
            version=version,
            legal_documents=legal_documents,
            on_theme_changed=on_theme_changed,
            file_picker=file_picker,
            dir_picker=dir_picker,
            directory_opener=directory_opener,
            clipboard_writer=clipboard_writer,
            system_proxy_detector=system_proxy_detector,
            connectivity_tester=connectivity_tester,
            connectivity_transport=connectivity_transport,
            vault=vault,
            gateway_base_url_getter=gateway_base_url_getter,
            llm_test_handler=llm_test_handler,
            confirm_vault_reset_handler=confirm_vault_reset_handler,
        )
        self._left_sidebar.category_selected.connect(self._on_sidebar_category_selected)
        self._panel.category_changed.connect(self._on_panel_category_changed)
        self._panel.theme_mode_changed.connect(self.theme_mode_changed.emit)
        self._panel.config_changed.connect(self.config_changed.emit)
        self._panel.open_module_requested.connect(self.open_module_requested.emit)
        self._panel.vault_changed.connect(self.vault_changed.emit)

    @property
    def left_sidebar(self) -> SettingsCenterLeftSidebar:
        return self._left_sidebar

    @property
    def panel(self) -> SettingsCenterPanel:
        return self._panel

    @property
    def llm_page(self) -> LlmSettingsPage:
        return self._panel.llm_page

    def select_category(self, category_id: SettingsCategoryId) -> None:
        """Select a settings category in both the sidebar and main stacked panel."""
        self._left_sidebar.set_category(category_id, emit_signal=False)
        self._panel.set_category(category_id)

    def set_privacy_lock(self, enabled: bool) -> None:
        """Synchronize live Offline Privacy Lock status into the Network & Proxy banner and LLM page."""
        self._panel.set_privacy_lock(enabled)

    def set_gateway_base_url(self, base_url: str) -> None:
        """Bind live L1 gateway base URL for LLM connectivity testing."""
        self._panel.set_gateway_base_url(base_url)

    def reload_config(self, config: WieldConfig | None = None) -> None:
        if config is not None:
            self._panel.load_from_config(config)
        else:
            self._panel.reload_from_disk()

    def register_on(self, main_dock: MainDockWindow) -> ModuleRegistration:
        """Register `settings_center` (`dock_only`, bottom rail slot) with categorized `left_sidebar`."""
        reg = main_dock.register_module(
            "settings_center",
            "设置",
            "settings_center",
            main_widget=self._panel,
            left_sidebar=self._left_sidebar,
            right_sidebar=None,
            bottom_bar=None,
            position="bottom",
        )
        main_dock.privacy_lock_toggled.connect(self.set_privacy_lock)
        if self._panel.privacy_lock and not main_dock.is_privacy_lock_enabled():
            main_dock.set_privacy_lock(True, emit_signal=False)
        elif main_dock.is_privacy_lock_enabled() and not self._panel.privacy_lock:
            self.set_privacy_lock(True)
        return reg

    def _on_sidebar_category_selected(self, category_id: str) -> None:
        self._panel.set_category(category_id)

    def _on_panel_category_changed(self, category_id: str) -> None:
        valid = parse_settings_category(category_id)
        self._left_sidebar.set_category(valid, emit_signal=False)
        self.category_changed.emit(valid)


__all__ = ["SettingsCenterModule"]
