"""`SubtitleStudioModule` facade wiring controller, pure player, right-sidebar ASR controls, and `MainDockWindow`."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import contextlib
import os
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlsplit

from PySide6.QtCore import QObject, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtWidgets import QFileDialog, QMessageBox, QWidget

from wield.core.config import ConfigManager, WieldConfig
from wield.core.glossary_store import GlossaryStore
from wield.core.media_store import LibraryRoot, MediaStore
from wield.core.paths import WieldPaths
from wield.core.subtitle_translator import (
    HttpLlmGatewayClient,
    LlmGatewayClient,
    TranslationOptions,
)
from wield.media.player_protocol import MediaPlayerBackend, VideoFrameGeometry
from wield.platform import TrashResult, open_directory_in_file_manager
from wield.sdk.llm_types import (
    VALID_SUBTITLE_DISPLAY_MODES,
    SubtitleDisplayMode,
    SubtitleExportVariant,
    is_loopback_host,
)
from wield.sdk.media_types import (
    MediaFileEntry,
    PlaybackSnapshot,
    SubtitleSearchHit,
    TranscriptSegment,
    TranscriptStatus,
)
from wield.tools.subtitle_studio.cache_dialog import SubtitleCacheManagerDialog
from wield.tools.subtitle_studio.controller import (
    AsrGatewayClient,
    AsrStateSnapshot,
    DependencyReadiness,
    SourceFileDeleteItemResult,
    SourceFileDeleteSummary,
    SubtitleStudioController,
    default_export_dir,
    reveal_path_in_file_manager,
)
from wield.tools.subtitle_studio.immersive_bar import BilibiliImmersiveBar
from wield.tools.subtitle_studio.left_sidebar import SubtitleLeftSidebar
from wield.tools.subtitle_studio.player_panel import (
    VIDEO_OVERLAY_META_RGBA,
    VIDEO_OVERLAY_TITLE_RGBA,
    SubtitlePlayerPanel,
    SubtitleShortcutFilter,
)
from wield.tools.subtitle_studio.right_sidebar import SubtitleRightSidebar
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.tokens import MONO_FONT_FAMILY, WieldColorTokens
from wield.workbench.main_dock import MainDockWindow, ModuleRegistration, RailPosition

MODULE_ID = "subtitle_studio"
MODULE_TITLE = "字幕工坊"
MODULE_ICON = "subtitle_studio"


def _default_open_directory(folder: Path) -> bool:
    if os.environ.get("WIELD_QUIET", "").strip() == "1":
        return False
    target = folder.expanduser().resolve()
    if not target.exists():
        return False
    return bool(QDesktopServices.openUrl(QUrl.fromLocalFile(str(target))))


def compile_subtitle_studio_qss(tokens: WieldColorTokens) -> str:
    """Compile airy, border-light Subtitle Studio QSS strictly from `WieldColorTokens`.

    Defers button chrome (`primary`, `secondary`, `tonal`, `ghost`) to the global Wave 0
    `btnVariant` / `btnSize` rules in `ui_kit/tokens.py` and supplies only studio-specific
    layout surfaces, pills, sliders, tabs, and narrow-width compact padding overrides.
    """
    t = tokens
    return f"""
QLineEdit#SubtitleSearchInput {{
    background-color: {t.surface_input};
    color: {t.text_primary};
    border: 1px solid transparent;
    border-radius: 9px;
    padding: 5px 11px;
    font-size: 13px;
}}

QLineEdit#SubtitleSearchInput:hover {{
    background-color: {t.surface_input_hover};
}}

QLineEdit#SubtitleSearchInput:focus {{
    background-color: {t.surface_input_focus};
    border: 2px solid {t.accent_primary};
    padding: 4px 10px;
}}

QComboBox#SubtitleComboBox {{
    background-color: {t.surface_input};
    color: {t.text_primary};
    border: 1px solid transparent;
    border-radius: 9px;
    padding: 4px 26px 4px 10px;
    min-height: 22px;
    font-size: 13px;
}}

QComboBox#SubtitleComboBox:hover {{
    background-color: {t.surface_input_hover};
}}

QComboBox#SubtitleComboBox:focus {{
    background-color: {t.surface_input_focus};
    border: 2px solid {t.accent_primary};
    padding: 3px 25px 3px 9px;
}}

QComboBox#SubtitleFlatComboBox {{
    background-color: {t.surface_subtle};
    color: {t.text_secondary};
    border: 1px solid transparent;
    border-radius: 7px;
    padding: 4px 20px 4px 8px;
    min-height: 22px;
    font-size: 12px;
    font-weight: 500;
}}

QComboBox#SubtitleFlatComboBox:hover {{
    background-color: {t.surface_hover};
    color: {t.text_primary};
}}

QComboBox#SubtitleFlatComboBox:focus {{
    background-color: {t.surface_input_focus};
    border: 2px solid {t.accent_primary};
    padding: 3px 19px 3px 7px;
}}

QComboBox#SubtitleComboBox::drop-down {{
    border: none;
    background: transparent;
    width: 22px;
}}

QComboBox#SubtitleFlatComboBox::drop-down {{
    border: none;
    background: transparent;
    width: 16px;
}}

QComboBox#SubtitleComboBox::down-arrow,
QComboBox#SubtitleFlatComboBox::down-arrow {{
    image: none;
    width: 0px;
    height: 0px;
}}

QComboBox#SubtitleComboBox QAbstractItemView,
QComboBox#SubtitleFlatComboBox QAbstractItemView {{
    background-color: {t.surface_elevated};
    color: {t.text_primary};
    border: 1px solid {t.border_control};
    border-radius: 10px;
    padding: 4px;
    selection-background-color: {t.accent_soft};
    selection-color: {t.text_primary};
    outline: none;
}}

QPushButton#SubtitleFilterChip {{
    background: transparent;
    color: {t.text_secondary};
    border: none;
    border-radius: 8px;
    padding: 3px 9px;
    font-size: 12px;
    font-weight: 500;
}}

QPushButton#SubtitleFilterChip:hover {{
    background-color: {t.surface_hover};
    color: {t.text_primary};
}}

QPushButton#SubtitleFilterChip:checked {{
    background-color: {t.accent_soft};
    color: {t.text_primary};
    border: none;
    font-weight: 600;
}}

QListView#SubtitleFileListView,
QTreeView#SubtitleFileTreeView,
QListView#SubtitleTimelineListView,
QListView#SubtitleSearchHitListView {{
    background: transparent;
    border: none;
    outline: none;
}}

QTreeView#SubtitleFileTreeView::branch {{
    background: transparent;
    border-image: none;
    image: none;
}}

QFrame#SubtitleSidebarFooter {{
    background: transparent;
    border: none;
}}

QFrame#SubtitleMediaInfoBar {{
    background: transparent;
    border: none;
}}

QLabel#SubtitleMediaTitle {{
    font-size: 14px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}

QLabel#SubtitleMediaMetaPill {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 12px;
    color: {t.text_secondary};
    background-color: {t.surface_subtle};
    border: none;
    border-radius: 8px;
    padding: 3px 10px;
}}

QLabel#SubtitleStatusPill {{
    font-size: 12px;
    font-weight: 600;
    padding: 3px 10px;
    border-radius: 10px;
    background-color: {t.surface_subtle};
    color: {t.text_muted};
    border: none;
}}

QLabel#SubtitleStatusPill[transcriptStatus="completed"] {{
    background-color: {t.status_ok_bg};
    color: {t.status_ok};
}}

QLabel#SubtitleStatusPill[transcriptStatus="running"] {{
    background-color: {t.accent_soft};
    color: {t.accent_primary};
}}

QLabel#SubtitleStatusPill[transcriptStatus="queued"] {{
    background-color: {t.status_warn_bg};
    color: {t.status_warn};
}}

QLabel#SubtitleStatusPill[transcriptStatus="failed"] {{
    background-color: {t.status_err_bg};
    color: {t.status_err};
}}

QFrame#SubtitleViewportFrame {{
    background-color: {t.surface_video_stage};
    border: none;
    border-radius: 12px;
}}

QWidget#SubtitleVideoSurface {{
    background-color: {t.surface_video_stage};
    border: none;
    border-radius: 12px;
}}

QLabel#SubtitleViewportOverlayTitle {{
    font-size: 15px;
    font-weight: 600;
    color: {VIDEO_OVERLAY_TITLE_RGBA};
    background: transparent;
}}

QLabel#SubtitleViewportOverlayMeta {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 12px;
    color: {VIDEO_OVERLAY_META_RGBA};
    background: transparent;
}}

QPushButton#SubtitleBatchButton,
QPushButton#SubtitleGhostButton,
QPushButton#SubtitleTransportButton {{
    min-height: 22px;
}}

QToolButton#SubtitleExportButton {{
    padding: 4px 7px;
    min-height: 22px;
}}

QToolButton#SubtitleExportButton::menu-indicator {{
    image: none;
    width: 0px;
}}

QPushButton#SubtitleHotwordsButton {{
    padding: 4px 7px;
    min-height: 22px;
}}

QPushButton#SubtitleHotwordsButton[active="true"][promptSkipped="true"] {{
    background-color: {t.surface_subtle};
    color: {t.text_secondary};
    font-weight: 500;
}}

QPushButton#SubtitleHotwordsButton[active="true"][promptSkipped="true"]:hover {{
    background-color: {t.surface_hover};
    color: {t.text_primary};
}}

QPushButton#SubtitleWarnButton {{
    background-color: {t.status_warn_bg};
    color: {t.status_warn};
    border: 1px solid transparent;
    border-radius: 7px;
    padding: 4px 7px;
    min-height: 22px;
    font-size: 12px;
    font-weight: 600;
}}

QPushButton#SubtitleWarnButton:hover {{
    background-color: {t.surface_hover};
}}

QPushButton#SubtitleWarnButton:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}

QLabel#SubtitleAsrModelLabel {{
    font-size: 12px;
    font-weight: 500;
    color: {t.text_secondary};
    background-color: {t.surface_subtle};
    border-radius: 7px;
    padding: 0px 8px;
}}

QPushButton#SubtitlePrimaryCta {{
    padding: 4px 8px;
    min-height: 22px;
}}

QPushButton#SubtitlePrimaryCta[transcribing="true"] {{
    background-color: {t.status_err_bg};
    color: {t.status_err};
    border: 1px solid {t.status_err_hover_bg};
}}

QPushButton#SubtitlePrimaryCta[transcribing="true"]:hover {{
    background-color: {t.close_hover_bg};
    color: {t.close_hover_text};
    border-color: {t.close_hover_bg};
}}

QPushButton#SubtitleTranslateBtn {{
    padding: 4px 8px;
    min-height: 22px;
}}

QPushButton#SubtitleTranslateBtn[translating="true"] {{
    background-color: {t.status_err_bg};
    color: {t.status_err};
    border: 1px solid {t.status_err_hover_bg};
}}

QPushButton#SubtitleTranslateBtn[translating="true"]:hover {{
    background-color: {t.close_hover_bg};
    color: {t.close_hover_text};
    border-color: {t.close_hover_bg};
}}

QFrame#SubtitleControlBar {{
    background-color: {t.surface_canvas};
    border: none;
}}

QSlider#SubtitleTimelineSlider::groove:horizontal,
QSlider#SubtitleVolumeSlider::groove:horizontal {{
    height: 4px;
    background-color: {t.surface_selected};
    border-radius: 2px;
}}

QSlider#SubtitleTimelineSlider::sub-page:horizontal {{
    background-color: {t.accent_primary};
    border-radius: 2px;
}}

QSlider#SubtitleVolumeSlider::sub-page:horizontal {{
    background-color: {t.accent_primary};
    border-radius: 2px;
}}

QSlider#SubtitleTimelineSlider::handle:horizontal {{
    background-color: {t.accent_primary};
    border: 2px solid {t.surface_card};
    width: 12px;
    height: 12px;
    margin: -5px 0;
    border-radius: 7px;
}}

QSlider#SubtitleVolumeSlider::handle:horizontal {{
    background-color: {t.text_secondary};
    border: none;
    width: 10px;
    height: 10px;
    margin: -3px 0;
    border-radius: 5px;
}}

QTabWidget#SubtitleRightTabs::pane {{
    border: none;
    background: transparent;
}}

QTabWidget#SubtitleRightTabs QTabBar {{
    background: transparent;
    border: none;
    qproperty-drawBase: 0;
}}

QTabWidget#SubtitleRightTabs QTabBar::tab {{
    background: transparent;
    color: {t.text_secondary};
    border: none;
    border-bottom: 2px solid transparent;
    padding: 8px 14px;
    margin-left: 4px;
    margin-right: 4px;
    font-size: 13px;
    font-weight: 500;
}}

QTabWidget#SubtitleRightTabs QTabBar::tab:selected {{
    color: {t.text_primary};
    font-weight: 600;
    border: none;
    border-bottom: 2px solid {t.text_primary};
}}

QTabWidget#SubtitleRightTabs QTabBar::tab:hover {{
    color: {t.text_primary};
}}

QPushButton#SubtitleActiveFilterPill {{
    background-color: {t.accent_soft};
    color: {t.text_primary};
    border: none;
    border-radius: 10px;
    padding: 2px 10px;
    font-size: 11px;
    font-weight: 600;
}}

QPushButton#SubtitleActiveFilterPill:hover {{
    background-color: {t.accent_soft_hover};
}}

QPushButton#SubtitleQueueLinkButton {{
    background-color: transparent;
    color: {t.accent_primary};
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 2px 7px;
    font-size: 11px;
    font-weight: 600;
}}

QPushButton#SubtitleQueueLinkButton:hover {{
    background-color: {t.accent_soft};
}}

QPushButton#SubtitleQueueLinkButton:focus,
QPushButton#SubtitleNoticeCloseButton:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}

QFrame#SubtitleAsrControlCard {{
    background: transparent;
    border: none;
}}

QFrame#SubtitleSidebarNoticeBar {{
    background-color: {t.surface_subtle};
    border: none;
    border-radius: 8px;
}}

QFrame#SubtitleSidebarNoticeBar[errorTone="true"] {{
    background-color: {t.status_err_bg};
}}

QLabel#SubtitleSidebarNoticeText {{
    font-size: 12px;
    color: {t.text_secondary};
    background: transparent;
}}

QFrame#SubtitleSidebarNoticeBar[errorTone="true"] QLabel#SubtitleSidebarNoticeText {{
    color: {t.status_err};
}}

QPushButton#SubtitleNoticeCloseButton {{
    background: transparent;
    color: {t.text_muted};
    border: 1px solid transparent;
    border-radius: 6px;
    font-size: 13px;
    font-weight: 600;
    padding: 0px;
}}

QPushButton#SubtitleNoticeCloseButton:hover {{
    background-color: {t.surface_hover};
    color: {t.text_primary};
}}

QFrame#SubtitleProgressBox {{
    background-color: {t.surface_card};
    border: 1px solid {t.border_hairline};
    border-radius: 10px;
}}

QProgressBar#SubtitleAsrProgressBar {{
    background-color: {t.surface_selected};
    border: none;
    border-radius: 3px;
}}

QProgressBar#SubtitleAsrProgressBar::chunk {{
    background-color: {t.accent_primary};
    border-radius: 3px;
}}
"""


BatchOverwriteChoice = Literal["skip", "overwrite", "cancel"]


class _ControllerSignalBridge(QObject):
    """Thread-safe Qt signal relay marshaling controller callbacks onto the GUI thread."""

    roots_changed = Signal(object)  # list[LibraryRoot]
    library_changed = Signal()
    media_loaded = Signal(object, object, object)  # (MediaFileEntry, Path | None, list[TranscriptSegment])
    playback_updated = Signal(object, int, object)  # (PlaybackSnapshot, active_idx, TranscriptSegment | None)
    segment_appended = Signal(str, object, float, int, int)
    segments_appended = Signal(str, object, float, int, int)
    asr_state_changed = Signal(object)  # AsrStateSnapshot
    asr_options_changed = Signal(str, str)  # (effective_language, prompt)
    translation_state_changed = Signal(object)  # TranslationStateSnapshot
    segments_updated = Signal(str, object)  # (media_key, list[TranscriptSegment])
    glossary_bindings_changed = Signal()
    pointer_activity = Signal(bool)
    frame_geometry_changed = Signal(object)  # VideoFrameGeometry | None
    error_occurred = Signal(str)


class SubtitleStudioModule(QObject):
    """End-to-end Subtitle Studio module registering pure player & sidebars into `MainDockWindow`."""

    open_module_requested = Signal(str)
    media_changed = Signal(str)
    export_completed = Signal(str)

    def __init__(
        self,
        *,
        media_store: MediaStore,
        glossary_store: GlossaryStore | None = None,
        theme: WieldTheme,
        config: WieldConfig | None = None,
        config_manager: ConfigManager | None = None,
        paths: WieldPaths | None = None,
        player: MediaPlayerBackend | None = None,
        gateway_client: AsrGatewayClient | None = None,
        llm_client: LlmGatewayClient | None = None,
        gateway_base_url: str | None = None,
        vault: object | None = None,
        readiness_checker: Callable[[], DependencyReadiness] | None = None,
        controller: SubtitleStudioController | None = None,
        reveal_file_handler: Callable[[Path], bool] | None = None,
        open_folder_handler: Callable[[Path], bool] | None = None,
        copy_path_handler: Callable[[str], None] | None = None,
        confirm_overwrite_handler: Callable[[MediaFileEntry], bool] | None = None,
        confirm_batch_overwrite_handler: Callable[[int, int], BatchOverwriteChoice] | None = None,
        confirm_cache_action_handler: Callable[[str, str], bool] | None = None,
        confirm_delete_source_handler: Callable[[Sequence[MediaFileEntry]], bool] | None = None,
        trash_file_handler: Callable[[Path], TrashResult] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        self._vault = vault
        self._gateway_base_url: str = (gateway_base_url or "").strip().rstrip("/")
        self._uses_injected_llm_client: bool = llm_client is not None
        self._reveal_file_handler = reveal_file_handler
        self._open_folder_handler = open_folder_handler
        self._copy_path_handler = copy_path_handler
        self._confirm_overwrite_handler = confirm_overwrite_handler
        self._confirm_batch_overwrite_handler = confirm_batch_overwrite_handler
        self._confirm_cache_action_handler = confirm_cache_action_handler
        self._confirm_delete_source_handler = confirm_delete_source_handler
        self._trash_file_handler = trash_file_handler
        self._controller = (
            controller
            if controller is not None
            else SubtitleStudioController(
                media_store=media_store,
                glossary_store=glossary_store,
                config=config,
                config_manager=config_manager,
                paths=paths,
                player=player,
                gateway_client=gateway_client,
                readiness_checker=readiness_checker,
            )
        )
        self._bridge = _ControllerSignalBridge(self)

        self._left_sidebar = SubtitleLeftSidebar(self._controller, theme=theme)
        self._player_panel = SubtitlePlayerPanel(
            theme=theme,
            uses_injected_player=self._controller.uses_injected_player,
        )
        self._right_sidebar = SubtitleRightSidebar(theme=theme)
        self._unsubscribe_pointer: Callable[[], None] = lambda: None
        self._unsubscribe_frame_geometry: Callable[[], None] = lambda: None
        self._unsubscribe_translation_state: Callable[[], None] = lambda: None
        self._unsubscribe_segments_updated: Callable[[], None] = lambda: None

        self._shortcut_filter = SubtitleShortcutFilter(
            self._player_panel,
            vertical_blocked_widgets=(self._left_sidebar.list_view, self._left_sidebar.tree_view),
            horizontal_blocked_widgets=(self._left_sidebar.tree_view,),
            parent=self,
        )
        self._install_shortcut_filters()
        self._wire_controller_bridge()
        self._wire_ui_actions()
        self._apply_module_qss()
        self.refresh_llm_config()
        if llm_client is not None:
            self.set_llm_client(llm_client)
        elif self._gateway_base_url:
            self.set_gateway_base_url(self._gateway_base_url)
        self.refresh_readiness()
        self._theme.theme_changed.connect(self._on_theme_changed)

    @property
    def controller(self) -> SubtitleStudioController:
        return self._controller

    @property
    def left_sidebar(self) -> SubtitleLeftSidebar:
        return self._left_sidebar

    @property
    def main_widget(self) -> SubtitlePlayerPanel:
        return self._player_panel

    @property
    def right_sidebar(self) -> SubtitleRightSidebar:
        return self._right_sidebar

    @property
    def immersive_bar(self) -> BilibiliImmersiveBar:
        return self._player_panel.immersive_bar

    @property
    def bottom_bar(self) -> None:
        return None

    def _install_shortcut_filters(self) -> None:
        for pane in (
            self._left_sidebar,
            self._player_panel,
            self._player_panel.immersive_bar,
            self._right_sidebar,
        ):
            pane.installEventFilter(self._shortcut_filter)
            for child in pane.findChildren(QWidget):
                child.installEventFilter(self._shortcut_filter)

    def _apply_module_qss(self) -> None:
        qss = compile_subtitle_studio_qss(self._theme.tokens)
        for pane in (self._left_sidebar, self._player_panel, self._right_sidebar):
            pane.setStyleSheet(qss)

    def _on_theme_changed(self, _resolved: str) -> None:
        self._apply_module_qss()

    def _wire_controller_bridge(self) -> None:
        self._controller.add_roots_listener(self._bridge.roots_changed.emit)
        self._controller.add_library_listener(self._bridge.library_changed.emit)
        self._controller.add_media_loaded_listener(self._bridge.media_loaded.emit)
        self._controller.add_playback_listener(self._bridge.playback_updated.emit)
        self._controller.add_segments_appended_listener(self._bridge.segments_appended.emit)
        self._controller.add_asr_state_listener(self._bridge.asr_state_changed.emit)
        self._controller.add_asr_options_listener(self._bridge.asr_options_changed.emit)
        self._controller.add_glossary_bindings_listener(self._bridge.glossary_bindings_changed.emit)
        self._controller.add_error_listener(self._bridge.error_occurred.emit)
        self._unsubscribe_translation_state = self._controller.add_translation_state_listener(
            self._bridge.translation_state_changed.emit
        )
        self._unsubscribe_segments_updated = self._controller.add_segments_updated_listener(
            self._bridge.segments_updated.emit
        )
        self._unsubscribe_pointer = self._controller.add_player_pointer_listener(self._bridge.pointer_activity.emit)
        self._unsubscribe_frame_geometry = self._controller.player.add_frame_geometry_listener(
            self._bridge.frame_geometry_changed.emit
        )

        self._bridge.roots_changed.connect(self._on_roots_changed)
        self._bridge.library_changed.connect(self._on_library_changed)
        self._bridge.media_loaded.connect(self._on_media_loaded)
        self._bridge.playback_updated.connect(self._on_playback_updated)
        self._bridge.segment_appended.connect(self._on_segment_appended)
        self._bridge.segments_appended.connect(self._on_segments_appended)
        self._bridge.asr_state_changed.connect(self._on_asr_state_changed)
        self._bridge.asr_options_changed.connect(self._on_asr_options_changed)
        self._bridge.translation_state_changed.connect(self._on_translation_state_changed)
        self._bridge.segments_updated.connect(self._on_segments_updated)
        self._bridge.glossary_bindings_changed.connect(self.refresh_glossaries)
        self._bridge.pointer_activity.connect(self._on_pointer_activity)
        self._bridge.frame_geometry_changed.connect(self._on_frame_geometry_changed)
        self._bridge.error_occurred.connect(self._on_error_occurred)

        initial_geom = getattr(self._controller.player, "frame_geometry", None)
        if isinstance(initial_geom, VideoFrameGeometry):
            self._player_panel.set_video_frame_geometry(initial_geom)

    def _wire_ui_actions(self) -> None:
        # Left sidebar -> controller
        self._left_sidebar.media_selected.connect(self.open_media)
        self._left_sidebar.view_mode_changed.connect(self._on_view_mode_changed)
        self._left_sidebar.reveal_in_explorer_requested.connect(self.reveal_media_in_explorer)
        self._left_sidebar.open_containing_folder_requested.connect(self.open_media_folder)
        self._left_sidebar.open_folder_path_requested.connect(self.open_folder_path)
        self._left_sidebar.copy_file_path_requested.connect(self.copy_media_path)
        self._left_sidebar.copy_raw_path_requested.connect(self.copy_raw_path)
        self._left_sidebar.transcribe_single_requested.connect(self._on_transcribe_single)
        self._left_sidebar.batch_transcribe_requested.connect(self._on_enqueue_batch)
        self._left_sidebar.enqueue_selected_requested.connect(self._on_enqueue_batch)
        self._left_sidebar.clear_transcript_requested.connect(self._on_clear_transcript_requested)
        self._left_sidebar.remove_media_entry_requested.connect(self._on_remove_media_entry_requested)
        self._left_sidebar.delete_source_files_requested.connect(self.delete_source_files)
        self._left_sidebar.manage_cache_requested.connect(self.open_cache_manager)

        # Pure Player panel shortcuts, native GB subtitle overlay & missing mpv CTA
        self._player_panel.open_module_requested.connect(self.open_module_requested.emit)
        self._player_panel.toggle_pause_requested.connect(self._controller.toggle_pause)
        self._player_panel.step_ms_requested.connect(self._controller.step_ms)
        self._player_panel.step_subtitle_requested.connect(self._controller.step_subtitle)
        self._player_panel.step_speed_requested.connect(self._controller.step_speed)
        self._player_panel.subtitle_overlay_changed.connect(self._on_subtitle_overlay_changed)

        # Bilibili-style immersive overlay player bar -> controller
        bar = self._player_panel.immersive_bar
        bar.play_pause_clicked.connect(self._controller.toggle_pause)
        bar.prev_segment_clicked.connect(lambda: self._controller.step_subtitle(-1))
        bar.next_segment_clicked.connect(lambda: self._controller.step_subtitle(1))
        bar.step_ms_clicked.connect(self._controller.step_ms)
        bar.seek_ms_requested.connect(self._on_control_bar_seek_requested)
        bar.speed_changed.connect(self._controller.set_speed)
        bar.volume_changed.connect(self._controller.set_volume)
        bar.mute_toggled.connect(self._controller.set_muted)

        # Right sidebar -> ASR controls, AI translation, display mode, hotwords, export, timeline & search
        self._right_sidebar.transcribe_clicked.connect(self._on_start_current_transcription)
        self._right_sidebar.cancel_transcribe_clicked.connect(self._controller.cancel_active_transcription)
        self._right_sidebar.asr_language_changed.connect(self._controller.set_asr_language)
        self._right_sidebar.asr_prompt_changed.connect(self._controller.set_asr_prompt)
        self._right_sidebar.glossary_binding_changed.connect(self._on_glossary_binding_changed)
        self._right_sidebar.export_variant_requested.connect(self._handle_export_action)
        self._right_sidebar.translate_clicked.connect(self._on_start_translation)
        self._right_sidebar.cancel_translate_clicked.connect(self._on_cancel_translation)
        self._right_sidebar.retry_translate_failed_clicked.connect(self._on_retry_failed_translation)
        self._right_sidebar.translation_provider_changed.connect(self._on_translation_provider_changed)
        self._right_sidebar.display_mode_changed.connect(self._on_display_mode_changed)
        self._right_sidebar.edit_segment_requested.connect(self._on_edit_segment_requested)
        self._right_sidebar.retranslate_segments_requested.connect(self._on_retranslate_segments)
        self._right_sidebar.revert_segment_requested.connect(self._on_revert_segment_requested)
        self._right_sidebar.open_module_requested.connect(self.open_module_requested.emit)
        self._right_sidebar.segment_clicked.connect(self._on_subtitle_segment_clicked)
        self._right_sidebar.search_query_requested.connect(self._on_cross_search_requested)
        self._right_sidebar.search_hit_clicked.connect(self._on_search_hit_clicked)
        self._right_sidebar.manage_queue_requested.connect(lambda: self.open_module_requested.emit("task_queue"))
        self._right_sidebar.toggle_queue_pause_requested.connect(self._on_toggle_queue_pause)

    # ------------------------------------------------------------------
    # Public Facade Operations & Host Registration
    # ------------------------------------------------------------------

    def register_on(
        self,
        main_dock: MainDockWindow,
        *,
        position: RailPosition = "top",
    ) -> ModuleRegistration:
        """Register Subtitle Studio panes onto `MainDockWindow` (immersive player bar replaces bottom_bar)."""
        reg = main_dock.register_module(
            MODULE_ID,
            MODULE_TITLE,
            MODULE_ICON,
            main_widget=self._player_panel,
            left_sidebar=self._left_sidebar,
            right_sidebar=self._right_sidebar,
            bottom_bar=None,
            position=position,
        )

        def _route_open_module(target_id: str) -> None:
            base_id = target_id.strip().partition(":")[0]
            if base_id in main_dock.registered_module_ids():
                main_dock.activate_module(base_id)

        self.open_module_requested.connect(_route_open_module)
        return reg

    def refresh_readiness(self) -> DependencyReadiness:
        readiness = self._controller.check_readiness()
        model_id, display_name, engine_label = self._controller.active_asr_summary()
        self._player_panel.set_readiness(readiness)
        self._right_sidebar.set_readiness(
            readiness,
            allow_injected_gateway=self._controller.uses_injected_gateway,
            active_model_label=display_name,
            active_engine_label=engine_label,
            active_model_id=model_id,
            active_engine_key=self._controller.config.asr.default_engine,
        )
        self._right_sidebar.set_asr_language(self._controller.effective_asr_language)
        self._right_sidebar.set_asr_prompt(self._controller.asr_prompt)
        self.refresh_glossaries()
        return readiness

    def refresh_glossaries(self) -> None:
        """Synchronize available & bound glossaries from shared `GlossaryStore` onto the right sidebar."""
        available = self._controller.list_available_glossaries()
        media_key = self._controller.current_media_key
        media_entry = self._controller.current_media
        media_root_id = self._controller.media_root_id_for(media_key) if media_key else None

        # Only fall back to roots[0] as a dialog scope when NO media file is loaded;
        # standalone files (media_key present, media_root_id is None) must never inherit roots[0]!
        roots = self._controller.list_library_roots()
        dialog_root_id = media_root_id if media_key else (roots[0].root_id if roots else None)

        root_label = ""
        if dialog_root_id is not None:
            for rt in roots:
                if rt.root_id == dialog_root_id:
                    root_label = rt.label
                    break

        media_bound = self._controller.list_bound_glossary_ids("media", media_key) if media_key else []
        root_bound = self._controller.list_bound_glossary_ids("root", dialog_root_id) if dialog_root_id else []

        if media_key:
            effective = self._controller.list_effective_glossaries(media_key, root_id=media_root_id)
            bound_prompt = self._controller.bound_glossary_prompt_for(media_key, root_id=media_root_id)
        else:
            effective = []
            bound_prompt = ""

        self._right_sidebar.set_glossary_context(
            available_glossaries=available,
            media_bound_ids=media_bound,
            root_bound_ids=root_bound,
            effective_glossary_names=[g.name for g in effective],
            bound_prompt=bound_prompt,
            has_current_media=media_key is not None,
            has_current_root=dialog_root_id is not None,
            current_media_label=media_entry.display_name if media_entry is not None else "",
            current_root_label=root_label,
        )

    def _on_glossary_binding_changed(self, scope_kind: str, glossary_id_obj: object) -> None:
        glossary_id = glossary_id_obj if isinstance(glossary_id_obj, str) and glossary_id_obj.strip() else None
        if scope_kind == "root":
            cur_key = self._controller.current_media_key
            if cur_key:
                root_id = self._controller.media_root_id_for(cur_key)
            else:
                roots = self._controller.list_library_roots()
                root_id = roots[0].root_id if roots else None
            if root_id:
                self._controller.set_single_bound_glossary("root", root_id, glossary_id)
        elif scope_kind == "media":
            media_key = self._controller.current_media_key
            if media_key:
                self._controller.set_single_bound_glossary("media", media_key, glossary_id)
        self.refresh_glossaries()

    def open_media(
        self, media_key: str, *, autoplay: bool = False, seek_ms: int | None = None
    ) -> MediaFileEntry | None:
        self._right_sidebar.clear_notice()
        wid: int | None = None
        if not self._controller.uses_injected_player and self._controller.check_readiness().is_playback_ready:
            wid = self._player_panel.native_wid_if_valid()
        entry = self._controller.open_media(media_key, autoplay=autoplay, seek_ms=seek_ms, wid=wid)
        if entry is not None:
            self.media_changed.emit(entry.media_key)
        return entry

    def reveal_media_in_explorer(self, media_key: str) -> bool:
        """Reveal and select the local media file in the OS file manager (or open parent folder if missing)."""
        target = self._controller.media_store.get_media_path(media_key)
        if target is None:
            self._right_sidebar.set_notice("未找到该视频的本地文件路径。")
            return False
        if self._reveal_file_handler is not None:
            return bool(self._reveal_file_handler(target))
        fallback = self._open_folder_handler if self._open_folder_handler is not None else _default_open_directory
        ok = reveal_path_in_file_manager(target, open_dir_fallback=fallback)
        if not ok and not target.exists() and not target.parent.exists():
            self._right_sidebar.set_notice(f"文件及所在目录不存在：{target}")
        return ok

    def open_media_folder(self, media_key: str) -> bool:
        """Open the containing directory and select `media_key` when present; fall back to parent dir if missing."""
        target = self._controller.media_store.get_media_path(media_key)
        if target is None:
            self._right_sidebar.set_notice("未找到该视频的本地文件夹。")
            return False
        if target.is_file():
            return self.reveal_media_in_explorer(media_key)
        folder = target if target.is_dir() else target.parent
        if not folder.exists():
            self._right_sidebar.set_notice(f"所在文件夹不存在：{folder}")
            return False
        if self._open_folder_handler is not None:
            return bool(self._open_folder_handler(folder))
        ok = open_directory_in_file_manager(folder)
        if not ok and os.environ.get("WIELD_QUIET", "").strip() != "1":
            ok = _default_open_directory(folder)
        return ok

    def open_folder_path(self, raw_path: str) -> bool:
        """Open an arbitrary local directory path (e.g., from a tree folder row) in the OS file manager."""
        cleaned = raw_path.strip()
        if not cleaned:
            self._right_sidebar.set_notice("未找到对应的本地文件夹路径。")
            return False
        target = Path(cleaned).expanduser()
        folder = target if target.is_dir() else target.parent
        if not target.exists() or not folder.exists():
            self._right_sidebar.set_notice(f"文件夹不存在：{target}")
            return False
        if self._open_folder_handler is not None:
            return bool(self._open_folder_handler(folder))
        ok = open_directory_in_file_manager(folder)
        if not ok and os.environ.get("WIELD_QUIET", "").strip() != "1":
            ok = _default_open_directory(folder)
        return ok

    def copy_raw_path(self, raw_path: str) -> str | None:
        """Copy normalized local path string to clipboard on explicit user click."""
        cleaned = raw_path.strip()
        if not cleaned:
            return None
        target = Path(cleaned).expanduser()
        normalized = os.path.normpath(str(target))
        if self._copy_path_handler is not None:
            self._copy_path_handler(normalized)
        elif os.environ.get("WIELD_QUIET", "").strip() != "1":
            clipboard = QGuiApplication.clipboard()
            if clipboard is not None:
                clipboard.setText(normalized)
        label = target.name or normalized
        self._right_sidebar.set_notice(f"已复制路径：{label}")
        return normalized

    def copy_media_path(self, media_key: str) -> str | None:
        """Copy normalized local path of `media_key` to clipboard on explicit user click."""
        target = self._controller.media_store.get_media_path(media_key)
        if target is None:
            return None
        return self.copy_raw_path(str(target))

    def set_llm_client(self, client: LlmGatewayClient) -> None:
        """Attach an injected `LlmGatewayClient` implementation to the underlying controller."""
        self._uses_injected_llm_client = True
        self._controller.set_llm_client(client)

    def set_gateway_base_url(self, base_url: str) -> None:
        """Bind a live L1 gateway URL to a controller-owned `HttpLlmGatewayClient`."""
        cleaned = base_url.strip().rstrip("/")
        if not cleaned:
            return
        self._gateway_base_url = cleaned
        if self._uses_injected_llm_client:
            return
        existing = self._controller.llm_client
        if isinstance(existing, HttpLlmGatewayClient) and existing.base_url == cleaned:
            return
        client = HttpLlmGatewayClient(base_url=cleaned, paths=self._controller.paths)
        self._controller.set_llm_client(client, owned=True)

    def refresh_llm_config(self, config: WieldConfig | None = None) -> None:
        """Sync bilingual display mode, translation mode, and configured LLM providers onto sidebar."""
        if config is not None:
            self._controller.refresh_config(config)
        cfg = config if config is not None else self._controller.config
        raw_mode = self._controller.subtitle_display_mode
        if raw_mode not in VALID_SUBTITLE_DISPLAY_MODES:
            raw_mode = cfg.subtitle_studio.subtitle_display_mode
        self._player_panel.set_subtitle_display_mode(raw_mode)
        self._right_sidebar.set_display_mode(raw_mode, emit_signal=False)
        self._right_sidebar.set_translation_mode(cfg.llm.translation_mode, emit_signal=False)
        self._sync_translation_providers_menu()

    def _sync_translation_providers_menu(self) -> None:
        providers = self._controller.list_translation_providers()
        tuples: list[tuple[str, str, str, bool]] = []
        for entry in providers:
            try:
                host = urlsplit(entry.base_url).hostname
            except ValueError:
                host = None
            tuples.append((entry.provider_id, entry.display_name, entry.model, is_loopback_host(host)))
        self._right_sidebar.set_translation_providers(
            tuples,
            selected_provider_id=self._controller.selected_translation_provider_id,
            selected_model=self._controller.selected_translation_model,
            default_provider_id=self._controller.config.llm.default_translation_provider_id,
        )

    def _on_translation_provider_changed(self, provider_id: str, model: str) -> None:
        self._controller.set_translation_provider(provider_id, model=model)
        self._sync_translation_providers_menu()

    def _build_translation_options(self, *, target_indices: tuple[int, ...] | None = None) -> TranslationOptions:
        """Build `TranslationOptions` from `config.llm` + right-sidebar mode & provider selection."""
        llm_cfg = self._controller.config.llm
        selected_provider, model = self._controller.resolve_effective_translation_provider()
        provider_id = selected_provider.provider_id if selected_provider is not None else ""

        eff_src_lang = self._controller.effective_asr_language.strip()
        source_language = eff_src_lang if eff_src_lang and eff_src_lang != "auto" else "ja"
        return TranslationOptions(
            provider_id=provider_id,
            model=model,
            mode=self._right_sidebar.translation_mode,
            prompt_style=llm_cfg.prompt_style,
            batch_size=int(llm_cfg.batch_size),
            context_window=int(llm_cfg.context_window),
            enable_reflection=bool(llm_cfg.enable_reflection),
            resume_unfinished=target_indices is None,
            target_indices=target_indices,
            source_language=source_language,
            target_language="zh-CN",
        )

    def export_subtitles(
        self,
        *,
        fmt: SubtitleExportVariant = "srt",
        output_path: Path | None = None,
        include_timestamps: bool = False,
    ) -> Path:
        export_fn: Any = self._controller.export_current_subtitles
        exported: Path = export_fn(
            output_path=output_path,
            fmt=fmt,
            include_timestamps=include_timestamps,
        )
        self.export_completed.emit(str(exported))
        return exported

    def _handle_export_action(self, fmt: str, include_timestamps: bool) -> None:
        if self._controller.current_media is None:
            self._right_sidebar.set_notice("请先选择一条已识别字幕的视频再导出。")
            return
        variant = cast(SubtitleExportVariant, fmt)
        quiet = (
            os.environ.get("WIELD_QUIET", "").strip() == "1"
            or os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"
        )
        target_path: Path | None = None
        if not quiet:
            out_dir = default_export_dir(self._controller.paths)
            out_dir.mkdir(parents=True, exist_ok=True)
            stem = Path(self._controller.current_media.display_name).stem
            if variant == "txt":
                default_name = f"{stem}.txt"
                filt = "纯文本字幕 (*.txt)"
            elif variant.startswith("bilingual_ass"):
                default_name = f"{stem}.bilingual.ass"
                filt = "ASS 双语字幕 (*.ass)"
            elif variant.startswith("bilingual_srt"):
                default_name = f"{stem}.bilingual.srt"
                filt = "SubRip 双语字幕 (*.srt)"
            elif variant == "polished_srt":
                default_name = f"{stem}.polished.srt"
                filt = "SubRip 润色字幕 (*.srt)"
            elif variant == "translated_srt":
                default_name = f"{stem}.zh.srt"
                filt = "SubRip 译文字幕 (*.srt)"
            else:
                default_name = f"{stem}.srt"
                filt = "SubRip 字幕 (*.srt)"
            chosen, _ = QFileDialog.getSaveFileName(
                self._right_sidebar,
                "导出字幕文件",
                str(out_dir / default_name),
                filt,
            )
            if not chosen:
                return
            target_path = Path(chosen)
        try:
            exported = self.export_subtitles(
                fmt=variant, output_path=target_path, include_timestamps=include_timestamps
            )
        except Exception as exc:
            self._right_sidebar.set_notice(f"导出字幕失败：{exc}", show_logs_button=True)
            return
        self._right_sidebar.set_notice(f"已导出字幕：{exported.name}")

    # ------------------------------------------------------------------
    # Signal Handlers (always on Qt GUI thread)
    # ------------------------------------------------------------------

    def _on_roots_changed(self, roots_obj: object) -> None:
        if isinstance(roots_obj, list):
            typed = [r for r in roots_obj if isinstance(r, LibraryRoot)]
            self._left_sidebar.reload_roots(typed)
            self.refresh_glossaries()

    def _on_view_mode_changed(self, mode: str) -> None:
        if mode == "tree":
            self._controller.set_library_view_mode("tree")
        elif mode == "flat":
            self._controller.set_library_view_mode("flat")

    def _on_library_changed(self) -> None:
        self._left_sidebar.refresh_list()
        cur = self._controller.current_media
        if cur is not None:
            self._player_panel.set_media_entry(cur)
        else:
            self._left_sidebar.set_active_media_key(None)
            self._player_panel.set_media_entry(None)
            self._right_sidebar.set_segments([])
            self._player_panel.set_active_caption(None)
            self._right_sidebar.update_translation_state(self._controller.translation_state_for_media(None))
            self.refresh_glossaries()

    def _on_media_loaded(self, entry_obj: object, _path_obj: object, segments_obj: object) -> None:
        if not isinstance(entry_obj, MediaFileEntry):
            return
        segments = (
            [seg for seg in segments_obj if isinstance(seg, TranscriptSegment)]
            if isinstance(segments_obj, list)
            else []
        )
        self._left_sidebar.set_active_media_key(entry_obj.media_key)
        self._player_panel.set_media_entry(entry_obj)
        self._right_sidebar.set_segments(segments)
        self._right_sidebar.update_translation_state(self._controller.translation_state_for_media(entry_obj.media_key))
        active_idx = self._controller.active_segment_index
        if active_idx >= 0:
            self._right_sidebar.set_active_segment_index(active_idx, force_scroll=True)
            if active_idx < len(segments):
                self._player_panel.set_active_caption(segments[active_idx])
        else:
            self._player_panel.set_active_caption(None)
        self.refresh_glossaries()

    def _on_playback_updated(self, snap_obj: object, active_idx: int, seg_obj: object) -> None:
        if not isinstance(snap_obj, PlaybackSnapshot):
            return
        active_seg = seg_obj if isinstance(seg_obj, TranscriptSegment) else None
        self._player_panel.update_playback(snap_obj, active_seg)
        self._right_sidebar.set_active_segment_index(active_idx)

    def _on_pointer_activity(self, hover: bool) -> None:
        self._player_panel.immersive_bar.notify_pointer_activity(hover=hover)

    def _on_frame_geometry_changed(self, geom_obj: object) -> None:
        geom = geom_obj if isinstance(geom_obj, VideoFrameGeometry) else None
        self._player_panel.set_video_frame_geometry(geom)

    def _on_subtitle_overlay_changed(self, ass_data: str) -> None:
        res_x, res_y = self._player_panel.overlay_resolution
        self._controller.set_video_subtitle_overlay(ass_data, res_x=res_x, res_y=res_y)

    def _on_segment_appended(
        self,
        media_key: str,
        seg_obj: object,
        _ratio: float,
        _processed_ms: int,
        _total_ms: int,
    ) -> None:
        if media_key != self._controller.current_media_key:
            return
        if isinstance(seg_obj, TranscriptSegment):
            self._right_sidebar.append_streaming_segment(seg_obj)

    def _on_segments_appended(
        self,
        media_key: str,
        segments_obj: object,
        _ratio: float,
        _processed_ms: int,
        _total_ms: int,
    ) -> None:
        if media_key != self._controller.current_media_key:
            return
        if isinstance(segments_obj, Sequence):
            typed = [seg for seg in segments_obj if isinstance(seg, TranscriptSegment)]
            if typed:
                self._right_sidebar.append_streaming_segments(typed)

    def _on_asr_state_changed(self, state_obj: object) -> None:
        if isinstance(state_obj, AsrStateSnapshot):
            self._right_sidebar.update_asr_state(state_obj)

    def _on_asr_options_changed(self, language: str, prompt: str) -> None:
        self._right_sidebar.set_asr_language(language)
        self._right_sidebar.set_asr_prompt(prompt)

    def _on_display_mode_changed(self, mode: str) -> None:
        if mode not in VALID_SUBTITLE_DISPLAY_MODES:
            return
        typed_mode = cast(SubtitleDisplayMode, mode)
        self._player_panel.set_subtitle_display_mode(typed_mode)
        self._right_sidebar.set_display_mode(typed_mode, emit_signal=False)
        self._controller.set_subtitle_display_mode(typed_mode, persist_config=True)

    def _on_start_translation(self) -> None:
        if self._controller.current_media is None:
            self._right_sidebar.set_notice("请先选择一条已识别字幕的视频再启动 AI 润色/翻译。")
            return
        has_provider = any(p.enabled for p in self._controller.config.llm.providers)
        has_injected_client = self._controller.llm_client is not None and self._uses_injected_llm_client
        if not has_provider and not has_injected_client:
            self._right_sidebar.set_notice(
                "尚未配置可用的大模型（LLM）服务，请先在设置中心添加 OpenAI 兼容服务。",
                show_llm_settings_button=True,
            )
            return
        self._right_sidebar.clear_notice()
        self._controller.start_translation(None, options=self._build_translation_options())

    def _on_cancel_translation(self) -> None:
        self._controller.cancel_translation()

    def _on_retry_failed_translation(self) -> None:
        self._right_sidebar.clear_notice()
        self._controller.retry_failed_translation_batches(None)

    def _on_retranslate_segments(self, indices_obj: object) -> None:
        if not isinstance(indices_obj, Sequence) or isinstance(indices_obj, str | bytes):
            return
        indices = tuple(int(i) for i in indices_obj)
        if not indices:
            return
        self._right_sidebar.clear_notice()
        self._controller.retranslate_segments(indices, options=self._build_translation_options(target_indices=indices))

    def _on_edit_segment_requested(
        self,
        segment_index: int,
        polished_obj: object,
        translated_obj: object,
    ) -> None:
        polished = polished_obj if isinstance(polished_obj, str) else None
        translated = translated_obj if isinstance(translated_obj, str) else None
        updated = self._controller.edit_segment_text(
            int(segment_index),
            polished_text=polished,
            translated_text=translated,
        )
        if isinstance(updated, TranscriptSegment):
            self._right_sidebar.append_streaming_segment(updated)
            active_idx = self._controller.active_segment_index
            segs = self._right_sidebar.subtitle_model.all_segments()
            if 0 <= active_idx < len(segs) and segs[active_idx].index == updated.index:
                self._player_panel.set_active_caption(updated)
            self._right_sidebar.set_notice(f"已更新第 {segment_index + 1} 句字幕文本。")

    def _on_revert_segment_requested(self, segment_index: int) -> None:
        reverted = self._controller.revert_segment_to_raw(int(segment_index))
        if isinstance(reverted, TranscriptSegment):
            self._right_sidebar.append_streaming_segment(reverted)
            active_idx = self._controller.active_segment_index
            segs = self._right_sidebar.subtitle_model.all_segments()
            if 0 <= active_idx < len(segs) and segs[active_idx].index == reverted.index:
                self._player_panel.set_active_caption(reverted)
            self._right_sidebar.set_notice(f"已将第 {segment_index + 1} 句恢复为原始 ASR 转写。")

    def _on_translation_state_changed(self, state_obj: object) -> None:
        active = bool(getattr(state_obj, "active", False))
        state_media_key = str(getattr(state_obj, "media_key", "") or "")
        current_key = self._controller.current_media_key or ""
        if not active and state_media_key != current_key:
            self._right_sidebar.update_translation_state(self._controller.translation_state_for_media(current_key))
            return
        self._right_sidebar.update_translation_state(state_obj)
        err_msg = str(getattr(state_obj, "error_message", "") or "").strip()
        if err_msg:
            lower = err_msg.lower()
            needs_llm_settings = (
                "llm" in lower
                or "provider" in lower
                or "vault" in lower
                or "api" in lower
                or "密钥" in err_msg
                or "未配置" in err_msg
            )
            self._right_sidebar.set_notice(
                err_msg,
                show_llm_settings_button=needs_llm_settings,
                show_logs_button=True,
            )

    def _on_segments_updated(self, media_key: str, segments_obj: object) -> None:
        if media_key != self._controller.current_media_key:
            return
        if not isinstance(segments_obj, Sequence) or isinstance(segments_obj, str | bytes):
            return
        segments = [seg for seg in segments_obj if isinstance(seg, TranscriptSegment)]
        self._right_sidebar.update_segments_in_place(segments)
        active_idx = self._controller.active_segment_index
        if 0 <= active_idx < len(segments):
            self._player_panel.set_active_caption(segments[active_idx])

    def _on_error_occurred(self, message: str) -> None:
        lower_msg = message.lower()
        needs_hub = (
            "模型与组件" in message
            or "mpv" in lower_msg
            or "ffmpeg" in lower_msg
            or "asr-torch-cuda" in lower_msg
            or "asr-env-" in lower_msg
        )
        needs_llm = (
            "llm" in lower_msg
            or "provider" in lower_msg
            or "vault" in lower_msg
            or "api" in lower_msg
            or "offline_privacy_lock" in lower_msg
            or "大模型" in message
            or "密钥" in message
            or "未配置" in message
        )
        self._right_sidebar.set_notice(
            message,
            show_model_hub_button=needs_hub,
            show_llm_settings_button=needs_llm,
            show_logs_button=True,
        )

    def _confirm_overwrite_existing_subtitles(self, entry: MediaFileEntry) -> bool:
        """Ask before wiping existing subtitles on a single recording (default = Cancel)."""
        if self._confirm_overwrite_handler is not None:
            return bool(self._confirm_overwrite_handler(entry))
        if (
            os.environ.get("WIELD_QUIET", "").strip() == "1"
            or os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"
        ):
            return False
        box = QMessageBox(self._player_panel)
        box.setWindowTitle("重新识别字幕确认")
        count_text = f"已有 {entry.segment_count} 条字幕" if entry.segment_count > 0 else "已有识别记录"
        box.setText(f"「{entry.display_name}」{count_text}。\n重新识别将清空并覆盖原有字幕内容，是否继续？")
        box.setIcon(QMessageBox.Icon.Question)
        confirm_btn = box.addButton("覆盖并重新识别", QMessageBox.ButtonRole.AcceptRole)
        cancel_btn = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel_btn)
        box.setEscapeButton(cancel_btn)
        box.exec()
        return box.clickedButton() is confirm_btn

    def _confirm_batch_overwrite(self, total_count: int, completed_count: int) -> BatchOverwriteChoice:
        """Ask how to handle already-transcribed recordings in a batch enqueue request."""
        if self._confirm_batch_overwrite_handler is not None:
            return self._confirm_batch_overwrite_handler(total_count, completed_count)
        if (
            os.environ.get("WIELD_QUIET", "").strip() == "1"
            or os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"
        ):
            return "skip" if completed_count < total_count else "cancel"
        box = QMessageBox(self._player_panel)
        box.setWindowTitle("批量识别覆盖确认")
        box.setIcon(QMessageBox.Icon.Question)
        uncompleted = max(0, total_count - completed_count)
        if uncompleted > 0:
            box.setText(
                f"本次选择了 {total_count} 个视频，其中 {completed_count} 个已有字幕。\n"
                "重新识别会覆盖原有字幕，请选择处理方式："
            )
            skip_btn = box.addButton(f"仅识别未完成项（跳过 {completed_count} 个）", QMessageBox.ButtonRole.AcceptRole)
            overwrite_btn = box.addButton("全部覆盖重新识别", QMessageBox.ButtonRole.DestructiveRole)
            cancel_btn = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(skip_btn)
            box.setEscapeButton(cancel_btn)
            box.exec()
            clicked = box.clickedButton()
            if clicked is skip_btn:
                return "skip"
            if clicked is overwrite_btn:
                return "overwrite"
            return "cancel"

        box.setText(f"选中的 {completed_count} 个视频均已有字幕。\n重新识别将覆盖原有字幕内容，是否全部加入队列？")
        overwrite_btn = box.addButton("全部覆盖重新识别", QMessageBox.ButtonRole.AcceptRole)
        cancel_btn = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel_btn)
        box.setEscapeButton(cancel_btn)
        box.exec()
        return "overwrite" if box.clickedButton() is overwrite_btn else "cancel"

    def _confirm_cache_action(self, title: str, message: str) -> bool:
        if self._confirm_cache_action_handler is not None:
            return bool(self._confirm_cache_action_handler(title, message))
        if (
            os.environ.get("WIELD_QUIET", "").strip() == "1"
            or os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"
        ):
            return True
        box = QMessageBox(self._player_panel)
        box.setWindowTitle(title)
        box.setText(message)
        box.setIcon(QMessageBox.Icon.Warning)
        confirm_btn = box.addButton("确认清理", QMessageBox.ButtonRole.AcceptRole)
        cancel_btn = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel_btn)
        box.setEscapeButton(cancel_btn)
        box.exec()
        return box.clickedButton() is confirm_btn

    def _confirm_delete_source_files(
        self,
        entries: Sequence[MediaFileEntry],
        *,
        skipped_active_count: int = 0,
    ) -> bool:
        """Confirm moving real local source media files to the OS Recycle Bin (default = Cancel)."""
        if self._confirm_delete_source_handler is not None:
            return bool(self._confirm_delete_source_handler(entries))
        if (
            os.environ.get("WIELD_QUIET", "").strip() == "1"
            or os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"
        ):
            return False

        box = QMessageBox(self._player_panel)
        box.setWindowTitle("删除源文件确认")
        box.setIcon(QMessageBox.Icon.Warning)

        total_segments = sum(max(0, int(e.segment_count)) for e in entries)
        queued_count = sum(1 for e in entries if self._controller.is_media_queued(e.media_key))
        includes_current = any(e.media_key == self._controller.current_media_key for e in entries)

        lines: list[str] = []
        if len(entries) == 1:
            entry = entries[0]
            lines.append(f"确认将本地源文件「{entry.display_name}」移入系统回收站？")
            media_path = self._controller.media_store.get_media_path(entry.media_key)
            if media_path is not None:
                lines.append(f"路径：{media_path}")
        else:
            lines.append(f"确认将选中的 {len(entries)} 个本地源文件移入系统回收站？")
            preview_names = [f"· {e.display_name}" for e in entries[:5]]
            if len(entries) > 5:
                preview_names.append(f"· …… 等共 {len(entries)} 个文件")
            lines.extend(preview_names)

        if total_segments > 0:
            lines.append(f"注意：关联的 {total_segments:,} 条本地字幕缓存与检索索引将同步移除。")
        if queued_count > 0:
            lines.append(f"注意：其中 {queued_count} 个视频正在识别队列中等待，删除前将自动移出队列。")
        if includes_current:
            lines.append("注意：当前正在播放器中打开该视频，删除前将自动停止播放以释放文件占用。")
        if skipped_active_count > 0:
            lines.append(f"提示：另有 {skipped_active_count} 个正在识别中的视频已自动跳过。")
        lines.append("文件将移入系统回收站（若所在磁盘或网络路径不支持回收站，操作将自动中止，不会永久粉碎）。")

        box.setText("\n".join(lines))
        confirm_btn = box.addButton("移入回收站", QMessageBox.ButtonRole.DestructiveRole)
        cancel_btn = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel_btn)
        box.setEscapeButton(cancel_btn)
        box.exec()
        return box.clickedButton() is confirm_btn

    def delete_source_files(self, media_keys: Sequence[str] | object) -> SourceFileDeleteSummary:
        """Confirm and safely move selected local media files to the OS Recycle Bin and remove DB entries."""
        if isinstance(media_keys, str | bytes) or not isinstance(media_keys, Sequence):
            return SourceFileDeleteSummary(0, 0, 0, 0, 0, ())
        keys = list(dict.fromkeys(str(k).strip() for k in media_keys if isinstance(k, str) and str(k).strip()))
        if not keys:
            return SourceFileDeleteSummary(0, 0, 0, 0, 0, ())

        entries_map = self._controller.media_store.get_media_files_by_keys(keys)
        active_asr_keys = [k for k in keys if self._controller.is_media_actively_transcribing(k)]
        active_set = set(active_asr_keys)
        candidate_keys = [k for k in keys if k not in active_set]

        if not candidate_keys:
            skipped_items = tuple(
                SourceFileDeleteItemResult(
                    media_key=k,
                    path=self._controller.media_store.get_media_path(k),
                    display_name=entries_map[k].display_name if k in entries_map else k,
                    deleted=False,
                    skipped_active_asr=True,
                    error="该视频正在进行离线字幕识别，无法删除源文件，请先取消识别任务",
                    error_code="active_asr",
                )
                for k in keys
            )
            self._right_sidebar.set_notice(
                "所选视频正在进行离线字幕识别，无法删除源文件，请先取消识别任务。",
                show_logs_button=False,
            )
            return SourceFileDeleteSummary(
                requested_count=len(keys),
                deleted_count=0,
                missing_removed_count=0,
                skipped_active_asr_count=len(keys),
                failed_count=0,
                items=skipped_items,
            )

        candidate_entries = [entries_map[k] for k in candidate_keys if k in entries_map]
        if not candidate_entries:
            return SourceFileDeleteSummary(len(keys), 0, 0, len(active_asr_keys), 0, ())

        if not self._confirm_delete_source_files(candidate_entries, skipped_active_count=len(active_asr_keys)):
            return SourceFileDeleteSummary(
                requested_count=len(keys),
                deleted_count=0,
                missing_removed_count=0,
                skipped_active_asr_count=0,
                failed_count=0,
                items=(),
            )

        pre_skipped_by_key: dict[str, SourceFileDeleteItemResult] = {
            k: SourceFileDeleteItemResult(
                media_key=k,
                path=self._controller.media_store.get_media_path(k),
                display_name=entries_map[k].display_name if k in entries_map else k,
                deleted=False,
                skipped_active_asr=True,
                error="该视频正在进行离线字幕识别，无法删除源文件，请先取消识别任务",
                error_code="active_asr",
            )
            for k in active_asr_keys
        }
        # Pass ONLY user-confirmed candidate keys so an active-ASR item excluded from the dialog
        # can NEVER be trashed unconfirmed if its ASR finishes while the modal is open.
        confirmed_keys = [e.media_key for e in candidate_entries]
        raw_summary = self._controller.delete_source_files(confirmed_keys, trash_handler=self._trash_file_handler)

        if pre_skipped_by_key:
            raw_by_key = {item.media_key: item for item in raw_summary.items}
            merged_items: list[SourceFileDeleteItemResult] = []
            for k in keys:
                if k in pre_skipped_by_key:
                    merged_items.append(pre_skipped_by_key[k])
                elif k in raw_by_key:
                    merged_items.append(raw_by_key[k])
            summary = SourceFileDeleteSummary(
                requested_count=len(keys),
                deleted_count=raw_summary.deleted_count,
                missing_removed_count=raw_summary.missing_removed_count,
                skipped_active_asr_count=len(pre_skipped_by_key) + raw_summary.skipped_active_asr_count,
                failed_count=raw_summary.failed_count,
                items=tuple(merged_items),
            )
        else:
            summary = SourceFileDeleteSummary(
                requested_count=len(keys),
                deleted_count=raw_summary.deleted_count,
                missing_removed_count=raw_summary.missing_removed_count,
                skipped_active_asr_count=raw_summary.skipped_active_asr_count,
                failed_count=raw_summary.failed_count,
                items=raw_summary.items,
            )

        if summary.failed_count > 0:
            failed_items = [item for item in summary.items if not item.deleted and not item.skipped_active_asr]
            first_failed = failed_items[0] if failed_items else None
            reason = (first_failed.error if first_failed and first_failed.error else None) or "移入系统回收站失败"
            if summary.deleted_count > 0 or summary.missing_removed_count > 0:
                ok_total = summary.deleted_count + summary.missing_removed_count
                msg = f"已移除 {ok_total} 个，失败 {summary.failed_count} 个（{reason}）。"
            elif first_failed is not None and summary.failed_count == 1:
                msg = f"无法删除「{first_failed.display_name}」：{reason}。"
            else:
                msg = f"{summary.failed_count} 个源文件删除失败：{reason}。"
            self._right_sidebar.set_notice(msg, show_logs_button=True)
        elif summary.deleted_count > 0 or summary.missing_removed_count > 0:
            if (
                summary.deleted_count == 1
                and summary.missing_removed_count == 0
                and summary.skipped_active_asr_count == 0
            ):
                trashed_item = next((i for i in summary.items if i.deleted and not i.already_missing), None)
                name = trashed_item.display_name if trashed_item is not None else "源文件"
                msg = f"已将「{name}」移入系统回收站。"
            else:
                parts: list[str] = []
                if summary.deleted_count > 0:
                    parts.append(f"已将 {summary.deleted_count} 个源文件移入系统回收站")
                if summary.missing_removed_count > 0:
                    parts.append(f"已清理 {summary.missing_removed_count} 条源文件已缺失的记录")
                if summary.skipped_active_asr_count > 0:
                    parts.append(f"已跳过 {summary.skipped_active_asr_count} 个正在识别中的视频")
                msg = "，".join(parts) + "。"
            self._right_sidebar.set_notice(msg, show_logs_button=False)
        elif summary.skipped_active_asr_count > 0:
            self._right_sidebar.set_notice(
                "所选视频正在进行离线字幕识别，已跳过删除，请先取消识别任务。",
                show_logs_button=False,
            )

        return summary

    def _start_or_enqueue_single_guarded(self, media_key: str | None) -> bool:
        target_key = media_key if media_key is not None else self._controller.current_media_key
        if not target_key:
            self._controller.start_transcription(None)
            return False
        if self._controller.is_media_actively_transcribing(target_key):
            self._right_sidebar.set_notice("该视频正在识别中，可在「任务队列」查看进度。")
            return False
        entry = self._controller.media_store.get_media_file(target_key)
        if self._controller.is_media_queued(target_key):
            name = entry.display_name if entry is not None else target_key
            self._right_sidebar.set_notice(f"「{name}」已在任务队列中等待，可在「任务队列」调整顺序。")
            return False
        if entry is not None and (entry.segment_count > 0 or entry.transcript_status == TranscriptStatus.COMPLETED):
            if not self._confirm_overwrite_existing_subtitles(entry):
                self._right_sidebar.set_notice("已取消重新识别，保留原有字幕。")
                return False
        self._right_sidebar.clear_notice()
        # Re-read live ASR active state AFTER the modal confirmation dialog closes.
        if self._controller.asr_state.active:
            added = self._controller.enqueue_batch_transcription([target_key])
            if added > 0 and entry is not None:
                self._right_sidebar.set_notice(f"当前已有识别任务运行中，已将「{entry.display_name}」加入任务队列。")
            return added > 0
        return self._controller.start_transcription(target_key) is not None

    def _on_start_current_transcription(self) -> None:
        self._start_or_enqueue_single_guarded(None)

    def _on_transcribe_single(self, media_key: str) -> None:
        self._start_or_enqueue_single_guarded(media_key)

    def _on_toggle_queue_pause(self) -> None:
        if self._controller.is_asr_queue_paused:
            self._controller.resume_asr_queue()
        else:
            self._controller.pause_asr_queue(stop_current=False)

    def _on_enqueue_batch(self, keys_obj: object) -> None:
        if not isinstance(keys_obj, list):
            return
        keys = [str(k) for k in keys_obj if isinstance(k, str) and k]
        if not keys:
            return
        entries_map = self._controller.media_store.get_media_files_by_keys(keys)
        completed_keys = [
            k
            for k in keys
            if not self._controller.is_media_actively_transcribing(k)
            and (entry := entries_map.get(k)) is not None
            and entry.transcript_status != TranscriptStatus.RUNNING
            and (entry.segment_count > 0 or entry.transcript_status == TranscriptStatus.COMPLETED)
        ]
        skip_completed = False
        if completed_keys:
            choice = self._confirm_batch_overwrite(len(keys), len(completed_keys))
            if choice == "cancel":
                self._right_sidebar.set_notice("已取消批量入队，原有字幕保持不变。")
                return
            skip_completed = choice == "skip"
        self._right_sidebar.clear_notice()
        added = self._controller.enqueue_batch_transcription(keys, skip_completed=skip_completed)
        if added > 0:
            if self._controller.is_asr_queue_paused:
                self._right_sidebar.set_notice(
                    f"队列已暂停，已将 {added} 个视频加入等待队列（点击「继续」后恢复识别）。"
                )
            else:
                self._right_sidebar.set_notice(f"已将 {added} 个视频加入任务队列。")
        elif skip_completed:
            self._right_sidebar.set_notice("所选视频均已完成识别，未重复入队。")

    def _on_clear_transcript_requested(self, media_key: str) -> None:
        if self._controller.is_media_actively_transcribing(media_key):
            self._right_sidebar.set_notice("该视频正在转写中，请先取消识别后再清除字幕缓存。")
            return
        entry = self._controller.media_store.get_media_file(media_key)
        if entry is None:
            return
        if not self._confirm_cache_action(
            "清除字幕缓存",
            f"确认清除「{entry.display_name}」的 {entry.segment_count} 条已识别字幕缓存？（不会删除原视频文件）",
        ):
            return
        deleted = self._controller.clear_media_transcript(media_key)
        self._right_sidebar.set_notice(f"已清除「{entry.display_name}」的 {deleted} 条字幕缓存。")

    def _on_remove_media_entry_requested(self, media_key: str) -> None:
        if self._controller.is_media_actively_transcribing(media_key):
            self._right_sidebar.set_notice("该视频正在转写中，请先取消识别后再移除记录。")
            return
        entry = self._controller.media_store.get_media_file(media_key)
        if entry is None:
            return
        extra = f"及其 {entry.segment_count} 条缓存字幕" if entry.segment_count > 0 else ""
        if not self._confirm_cache_action(
            "从字幕库移除记录",
            f"确认从字幕库中移除「{entry.display_name}」{extra}？（不会删除磁盘上的原视频文件）",
        ):
            return
        self._controller.delete_media_entries([media_key])
        self._right_sidebar.set_notice(f"已从字幕库移除「{entry.display_name}」。")

    def open_cache_manager(self) -> SubtitleCacheManagerDialog:
        """Open the Subtitle Cache & Orphaned Missing-Source Transcript Manager dialog."""
        handler = self._open_folder_handler if self._open_folder_handler is not None else _default_open_directory
        dialog = SubtitleCacheManagerDialog(
            controller=self._controller,
            theme=self._theme,
            open_folder_handler=handler,
            reveal_file_handler=self._reveal_file_handler,
            confirm_handler=self._confirm_cache_action_handler,
            parent=self._player_panel,
        )
        quiet = (
            os.environ.get("WIELD_QUIET", "").strip() == "1"
            or os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"
        )
        if not quiet:
            try:
                dialog.exec()
            finally:
                dialog.deleteLater()
        return dialog

    def _on_control_bar_seek_requested(self, ms: int) -> None:
        self._right_sidebar.reattach_follow_play(scroll=False)
        self._controller.seek_ms(ms, exact=True)
        if self._controller.active_segment_index < 0:
            self._right_sidebar.scroll_to_timestamp_ms(ms)

    def _on_subtitle_segment_clicked(self, seg_obj: object) -> None:
        if isinstance(seg_obj, TranscriptSegment):
            self._controller.jump_to_segment(seg_obj, autoplay=True)

    def _on_cross_search_requested(self, query: str) -> None:
        hits = self._controller.search_all_subtitles(query)
        self._right_sidebar.set_search_results(query, hits)

    def _on_search_hit_clicked(self, hit_obj: object) -> None:
        if not isinstance(hit_obj, SubtitleSearchHit):
            return
        self._right_sidebar.clear_notice()
        wid: int | None = None
        if not self._controller.uses_injected_player and self._controller.check_readiness().is_playback_ready:
            wid = self._player_panel.native_wid_if_valid()
        if self._controller.jump_to_search_hit(hit_obj, autoplay=True, wid=wid):
            self._right_sidebar.tabs.setCurrentIndex(0)
            self._right_sidebar.reattach_follow_play(scroll=False)
            active_idx = self._controller.active_segment_index
            if active_idx >= 0:
                self._right_sidebar.set_active_segment_index(active_idx, force_scroll=True)
            else:
                self._right_sidebar.scroll_to_timestamp_ms(hit_obj.start_ms)
            self.media_changed.emit(hit_obj.media_key)

    def close(self) -> None:
        """Cleanly terminate background directory scanners, SSE listeners, immersive overlay, and owned player."""
        with contextlib.suppress(Exception):
            self._unsubscribe_translation_state()
        self._unsubscribe_translation_state = lambda: None
        with contextlib.suppress(Exception):
            self._unsubscribe_segments_updated()
        self._unsubscribe_segments_updated = lambda: None
        self._unsubscribe_pointer()
        self._unsubscribe_pointer = lambda: None
        self._unsubscribe_frame_geometry()
        self._unsubscribe_frame_geometry = lambda: None
        self._player_panel.shutdown()
        self._left_sidebar.shutdown()
        self._right_sidebar.shutdown()
        self._controller.close()


__all__ = [
    "MODULE_ICON",
    "MODULE_ID",
    "MODULE_TITLE",
    "SubtitleStudioModule",
    "compile_subtitle_studio_qss",
]
