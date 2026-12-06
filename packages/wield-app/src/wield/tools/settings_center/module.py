"""`MainDockWindow` registration facade for Wield's native Settings & About Center (`settings_center`)."""

from __future__ import annotations

from PySide6.QtCore import QObject, Signal

from wield.core.config import ConfigManager, WieldConfig
from wield.core.paths import WieldPaths
from wield.tools.settings_center import LegalDocuments
from wield.tools.settings_center.panel import (
    DirPicker,
    FilePicker,
    SettingsCenterPanel,
    ThemeSwitchCallback,
)
from wield.ui_kit.theme import WieldTheme
from wield.workbench.main_dock import MainDockWindow, ModuleRegistration


class SettingsCenterModule(QObject):
    """Workbench module facade registering `settings_center` (`dock_only`) at the bottom of the rail."""

    theme_mode_changed = Signal(str)
    config_changed = Signal(object)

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
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._panel = SettingsCenterPanel(
            paths=paths,
            theme=theme,
            config_manager=config_manager,
            version=version,
            legal_documents=legal_documents,
            on_theme_changed=on_theme_changed,
            file_picker=file_picker,
            dir_picker=dir_picker,
        )
        self._panel.theme_mode_changed.connect(self.theme_mode_changed.emit)
        self._panel.config_changed.connect(self.config_changed.emit)

    @property
    def panel(self) -> SettingsCenterPanel:
        return self._panel

    def reload_config(self, config: WieldConfig | None = None) -> None:
        if config is not None:
            self._panel.load_from_config(config)
        else:
            self._panel.reload_from_disk()

    def register_on(self, main_dock: MainDockWindow) -> ModuleRegistration:
        """Register `settings_center` (`dock_only`, bottom rail slot) on `MainDockWindow`."""
        return main_dock.register_module(
            "settings_center",
            "设置",
            "settings_center",
            main_widget=self._panel,
            left_sidebar=None,
            right_sidebar=None,
            bottom_bar=None,
            position="bottom",
        )


__all__ = ["SettingsCenterModule"]
