"""Qt Signal bridge and `MainDockWindow` module facade (`AiWorkbenchModule`) for `ai_workbench`.

Marshals all background streaming & model-discovery callbacks from pure-Python
`AiWorkbenchController` onto the Qt GUI thread via `AiWorkbenchQtBridge` + `shiboken6.isValid`
guards (NEVER touches Qt widgets from worker threads!), wires `left_sidebar`, `main_panel`,
and `right_sidebar`, and exposes a clean Wave 2 integration surface for `app_shell.py`.

Strictly zero `#RRGGBB` hex literals and zero `ctypes`/`winreg` imports.
"""

from __future__ import annotations

from collections.abc import Callable
import contextlib

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import QHBoxLayout, QInputDialog, QMessageBox, QSplitter, QWidget
import shiboken6

from wield.core.chat_store import ChatStore
from wield.core.config import ConfigManager, WieldConfig
from wield.core.db import workspace_db_path_for
from wield.core.paths import WieldPaths
from wield.sdk.chat_types import ChatGenerationParams, ChatMessage
from wield.sdk.events import GatewayEvent, PrivacyLockChangedEvent
from wield.tools.ai_workbench.controller import (
    MODULE_ICON,
    MODULE_ID,
    MODULE_TITLE,
    NO_PROVIDER_CONFIGURED_ZH,
    AiWorkbenchController,
    AiWorkbenchListener,
    LlmStreamingClient,
    StreamingTurnUpdate,
)
from wield.tools.ai_workbench.left_sidebar import AiWorkbenchLeftSidebar
from wield.tools.ai_workbench.main_panel import AiWorkbenchMainPanel
from wield.tools.ai_workbench.right_sidebar import AiWorkbenchRightSidebar
from wield.ui_kit.markdown.blocks import ClipboardCopier
from wield.ui_kit.theme import WieldTheme
from wield.workbench.main_dock import MainDockWindow, ModuleRegistration, RailPosition

NamePrompter = Callable[[str, str, str], tuple[str, bool]]
DeleteConfirmer = Callable[[str, str], bool]


class AiWorkbenchQtBridge(QObject):
    """Thread-safe Qt Signal bridge relaying `AiWorkbenchController` events onto the GUI thread."""

    sessions_changed = Signal()
    active_session_changed = Signal(object)  # str | None
    messages_changed = Signal(str)  # session_id
    stream_delta_received = Signal(object)  # StreamingTurnUpdate
    stream_finished = Signal(object)  # ChatMessage
    providers_changed = Signal()
    models_loaded = Signal(str, object, str)  # provider_id, tuple[str, ...], error
    privacy_lock_changed = Signal(bool)
    generating_changed = Signal(bool)
    notice_received = Signal(str)
    error_received = Signal(str)

    def __init__(self, controller: AiWorkbenchController, *, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._active = True
        self._listener = AiWorkbenchListener(
            on_sessions_changed=self._on_sessions_changed,
            on_active_session_changed=self._on_active_session_changed,
            on_messages_changed=self._on_messages_changed,
            on_stream_delta=self._on_stream_delta,
            on_stream_finished=self._on_stream_finished,
            on_providers_changed=self._on_providers_changed,
            on_models_loaded=self._on_models_loaded,
            on_privacy_lock_changed=self._on_privacy_lock_changed,
            on_generating_changed=self._on_generating_changed,
            on_notice=self._on_notice,
            on_error=self._on_error,
        )
        self._unsubscribe = controller.add_listener(self._listener)

    def detach(self) -> None:
        self._active = False
        self._unsubscribe()

    def _can_emit(self) -> bool:
        return self._active and shiboken6.isValid(self)

    def _on_sessions_changed(self) -> None:
        if self._can_emit():
            self.sessions_changed.emit()

    def _on_active_session_changed(self, session_id: str | None) -> None:
        if self._can_emit():
            self.active_session_changed.emit(session_id)

    def _on_messages_changed(self, session_id: str) -> None:
        if self._can_emit():
            self.messages_changed.emit(session_id)

    def _on_stream_delta(self, update: StreamingTurnUpdate) -> None:
        if self._can_emit():
            self.stream_delta_received.emit(update)

    def _on_stream_finished(self, message: ChatMessage) -> None:
        if self._can_emit():
            self.stream_finished.emit(message)

    def _on_providers_changed(self) -> None:
        if self._can_emit():
            self.providers_changed.emit()

    def _on_models_loaded(self, provider_id: str, models: tuple[str, ...], error: str) -> None:
        if self._can_emit():
            self.models_loaded.emit(provider_id, models, error)

    def _on_privacy_lock_changed(self, enabled: bool) -> None:
        if self._can_emit():
            self.privacy_lock_changed.emit(enabled)

    def _on_generating_changed(self, generating: bool) -> None:
        if self._can_emit():
            self.generating_changed.emit(generating)

    def _on_notice(self, message: str) -> None:
        if self._can_emit():
            self.notice_received.emit(message)

    def _on_error(self, message: str) -> None:
        if self._can_emit():
            self.error_received.emit(message)


class AiWorkbenchModule(QWidget):
    """Native LLM Chat Workbench module hosting 3 Fluent panes + thread-safe controller bridge.

    Supports both standalone widget hosting (for isolated testing) and 5-region `MainDockWindow`
    registration via `register_on(main_dock, position="top")`.
    """

    open_llm_settings_requested = Signal()
    open_module_requested = Signal(str)
    generating_changed = Signal(bool)

    def __init__(
        self,
        *,
        paths: WieldPaths,
        theme: WieldTheme,
        config_manager: ConfigManager,
        chat_store: ChatStore | None = None,
        config: WieldConfig | None = None,
        llm_client: LlmStreamingClient | None = None,
        gateway_base_url: str = "",
        controller: AiWorkbenchController | None = None,
        clipboard_copier: ClipboardCopier | None = None,
        name_prompter: NamePrompter | None = None,
        delete_confirmer: DeleteConfirmer | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("AiWorkbenchModule")
        self._theme = theme
        self._closed = False
        self._dock: MainDockWindow | None = None
        self._search_query = ""
        self._name_prompter = name_prompter
        self._delete_confirmer = delete_confirmer

        if chat_store is not None:
            self._chat_store = chat_store
            self._owns_chat_store = False
        else:
            self._chat_store = ChatStore(workspace_db_path_for(paths))
            self._owns_chat_store = True

        self._controller = (
            controller
            if controller is not None
            else AiWorkbenchController(
                paths=paths,
                config_manager=config_manager,
                chat_store=self._chat_store,
                llm_client=llm_client,
                config=config,
                gateway_base_url=gateway_base_url,
            )
        )

        self._left_sidebar = AiWorkbenchLeftSidebar(theme=theme, parent=self)
        self._main_panel = AiWorkbenchMainPanel(
            theme=theme,
            clipboard_copier=clipboard_copier,
            parent=self,
        )
        self._right_sidebar = AiWorkbenchRightSidebar(theme=theme, parent=self)

        # Standalone layout so `AiWorkbenchModule` renders cleanly even before `register_on(main_dock)`.
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self._standalone_splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self._standalone_splitter.addWidget(self._left_sidebar)
        self._standalone_splitter.addWidget(self._main_panel)
        self._standalone_splitter.addWidget(self._right_sidebar)
        self._standalone_splitter.setSizes([240, 680, 300])
        layout.addWidget(self._standalone_splitter, 1)

        self._bridge = AiWorkbenchQtBridge(self._controller, parent=self)
        self._wire_signals()
        self._sync_all_views()

    # ------------------------------------------------------------------
    # Public Properties & Wave 2 `app_shell.py` Interface
    # ------------------------------------------------------------------

    @property
    def left_sidebar(self) -> AiWorkbenchLeftSidebar:
        return self._left_sidebar

    @property
    def main_panel(self) -> AiWorkbenchMainPanel:
        return self._main_panel

    @property
    def right_sidebar(self) -> AiWorkbenchRightSidebar:
        return self._right_sidebar

    @property
    def controller(self) -> AiWorkbenchController:
        return self._controller

    @property
    def bridge(self) -> AiWorkbenchQtBridge:
        return self._bridge

    def register_on(
        self,
        main_dock: MainDockWindow,
        *,
        position: RailPosition = "top",
    ) -> ModuleRegistration:
        """Register `ai_workbench` (`dock_only`) onto `MainDockWindow` and synchronize Privacy Lock."""
        self._dock = main_dock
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

    def apply_theme(self, theme: WieldTheme) -> None:
        self._theme = theme
        if shiboken6.isValid(self._left_sidebar):
            self._left_sidebar.apply_theme(theme)
        if shiboken6.isValid(self._main_panel):
            self._main_panel.apply_theme(theme)
        if shiboken6.isValid(self._right_sidebar):
            self._right_sidebar.apply_theme(theme)

    def set_gateway_base_url(self, url: str) -> None:
        self._controller.set_gateway_base_url(url)

    def set_llm_client(self, client: LlmStreamingClient | None) -> None:
        self._controller.set_llm_client(client)

    def refresh_providers(self, config: WieldConfig | None = None) -> None:
        self._controller.refresh_providers(config)
        self._sync_providers_view()

    def reload_config(self, cfg: WieldConfig | None = None) -> None:
        self.refresh_providers(cfg)

    def set_privacy_lock(self, enabled: bool) -> None:
        self._controller.set_privacy_lock(enabled)

    def apply_gateway_event(self, event: GatewayEvent) -> None:
        if isinstance(event.payload, PrivacyLockChangedEvent):
            self.set_privacy_lock(event.payload.enabled)

    def is_busy(self) -> bool:
        return self._controller.is_generating

    def shutdown(self) -> None:
        """Stop active streaming, detach bridge signals, and release owned resources."""
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(Exception):
            self._bridge.detach()
        if shiboken6.isValid(self._main_panel):
            self._main_panel.cleanup()
        self._controller.close()
        if self._owns_chat_store:
            with contextlib.suppress(Exception):
                self._chat_store.close(checkpoint=True)

    def close(self) -> bool:
        self.shutdown()
        return super().close()

    # ------------------------------------------------------------------
    # Signal Wiring & Main-Thread UI Sync
    # ------------------------------------------------------------------

    def _wire_signals(self) -> None:
        # Left sidebar
        self._left_sidebar.new_session_requested.connect(self._on_new_session)
        self._left_sidebar.session_selected.connect(self._on_session_selected)
        self._left_sidebar.search_changed.connect(self._on_search_changed)
        self._left_sidebar.rename_session_requested.connect(self._on_rename_session)
        self._left_sidebar.toggle_pin_requested.connect(self._on_toggle_pin)
        self._left_sidebar.delete_session_requested.connect(self._on_delete_session)

        # Main panel
        self._main_panel.provider_changed.connect(self._on_provider_selected)
        self._main_panel.model_changed.connect(self._controller.set_active_model)
        self._main_panel.refresh_models_requested.connect(self._on_refresh_models)
        self._main_panel.toggle_right_sidebar_requested.connect(self._on_toggle_right_sidebar)
        self._main_panel.open_llm_settings_requested.connect(self._emit_open_llm_settings)
        self._main_panel.send_message_requested.connect(self._controller.send_message)
        self._main_panel.stop_generation_requested.connect(self._controller.stop_generation)
        self._main_panel.regenerate_requested.connect(self._controller.regenerate_last)
        self._main_panel.edit_resend_requested.connect(self._controller.edit_and_resend)
        self._main_panel.delete_message_requested.connect(self._controller.delete_message)

        # Right sidebar
        self._right_sidebar.params_changed.connect(self._on_params_changed)
        self._right_sidebar.reset_defaults_requested.connect(self._on_reset_defaults)
        self._right_sidebar.open_settings_requested.connect(self._emit_open_llm_settings)

        # Thread-safe Qt Bridge signals (guaranteed on GUI thread!)
        self._bridge.sessions_changed.connect(self._sync_sessions_view)
        self._bridge.active_session_changed.connect(self._on_active_session_changed)
        self._bridge.messages_changed.connect(self._on_messages_changed)
        self._bridge.stream_delta_received.connect(self._on_stream_delta_received)
        self._bridge.stream_finished.connect(self._on_stream_finished)
        self._bridge.providers_changed.connect(self._sync_providers_view)
        self._bridge.models_loaded.connect(self._on_models_loaded)
        self._bridge.privacy_lock_changed.connect(self._on_privacy_lock_changed)
        self._bridge.generating_changed.connect(self._on_generating_changed)
        self._bridge.notice_received.connect(self._on_notice_received)
        self._bridge.error_received.connect(self._on_error_received)

    def _emit_open_llm_settings(self) -> None:
        self.open_llm_settings_requested.emit()
        self.open_module_requested.emit("settings_center:llm")

    def _on_privacy_lock_changed(self, _enabled: bool) -> None:
        self._sync_providers_view()

    def _sync_all_views(self) -> None:
        self._sync_sessions_view()
        self._sync_providers_view()
        self._sync_params_view()
        self._sync_messages_view()

    def _sync_sessions_view(self) -> None:
        if self._closed or not shiboken6.isValid(self._left_sidebar):
            return
        query = self._search_query.strip()
        sessions = self._controller.list_sessions(query=query)
        hits = self._controller.search_messages(query, limit=30) if query else []
        self._left_sidebar.set_sessions(
            sessions,
            selected_id=self._controller.active_session_id,
            search_hits=hits,
        )

    def _sync_providers_view(self) -> None:
        if self._closed or not shiboken6.isValid(self._main_panel):
            return
        providers = self._controller.list_providers()
        active_opt = self._controller.active_provider()
        active_pid = active_opt.provider_id if active_opt is not None else ""
        active_model = self._controller.active_model()
        models = self._controller.cached_models_for(active_pid) if active_pid else ()
        self._main_panel.set_providers(
            providers,
            active_provider_id=active_pid,
            active_model=active_model,
            models_for_active=models,
            privacy_lock=self._controller.privacy_lock,
        )
        if shiboken6.isValid(self._right_sidebar):
            self._right_sidebar.set_provider_summary(active_opt, privacy_lock=self._controller.privacy_lock)

    def _sync_params_view(self) -> None:
        if self._closed or not shiboken6.isValid(self._right_sidebar):
            return
        self._right_sidebar.set_params(self._controller.get_session_params())

    def _sync_messages_view(self) -> None:
        if self._closed or not shiboken6.isValid(self._main_panel):
            return
        messages = self._controller.list_messages()
        self._main_panel.set_messages(messages)

    # ------------------------------------------------------------------
    # UI Action Slots
    # ------------------------------------------------------------------

    def _on_new_session(self) -> None:
        self._controller.create_session()
        if shiboken6.isValid(self._main_panel):
            self._main_panel.clear_notice()
            self._main_panel.composer_edit.setFocus()

    def _on_session_selected(self, session_id: str) -> None:
        if session_id != self._controller.active_session_id:
            self._controller.select_session(session_id)

    def _on_search_changed(self, text: str) -> None:
        self._search_query = text
        self._sync_sessions_view()

    def _on_rename_session(self, session_id: str) -> None:
        sess = self._chat_store.get_session(session_id)
        if sess is None:
            return
        if self._name_prompter is not None:
            new_title, ok = self._name_prompter("重命名对话", "请输入新的对话标题：", sess.title or "新对话")
        else:
            new_title, ok = QInputDialog.getText(
                self._left_sidebar,
                "重命名对话",
                "请输入新的对话标题：",
                text=sess.title or "新对话",
            )
        if ok and new_title.strip():
            self._controller.rename_session(session_id, new_title.strip())

    def _on_toggle_pin(self, session_id: str, pinned: bool) -> None:
        with contextlib.suppress(KeyError):
            self._controller.set_session_pinned(session_id, pinned)

    def _on_delete_session(self, session_id: str) -> None:
        sess = self._chat_store.get_session(session_id)
        if sess is None:
            return
        title = "确认删除对话"
        body = f"确定要永久删除对话「{sess.title or '新对话'}」（共 {sess.message_count} 条消息）吗？"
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
            self._controller.delete_session(session_id)

    def _on_provider_selected(self, provider_id: str) -> None:
        self._controller.set_active_provider(provider_id)
        self._controller.fetch_models_async(provider_id)

    def _on_refresh_models(self) -> None:
        self._controller.fetch_models_async()

    def _on_toggle_right_sidebar(self) -> None:
        if self._dock is not None and shiboken6.isValid(self._dock):
            visible = not self._dock.is_right_sidebar_visible()
            self._dock.set_right_sidebar_visible(visible)
            self._main_panel.params_toggle_button.setChecked(visible)
        elif shiboken6.isValid(self._right_sidebar):
            visible = not self._right_sidebar.isVisible()
            self._right_sidebar.setVisible(visible)
            self._main_panel.params_toggle_button.setChecked(visible)

    def _on_params_changed(self, params_obj: object) -> None:
        if isinstance(params_obj, ChatGenerationParams):
            self._controller.update_session_params(params_obj)

    def _on_reset_defaults(self) -> None:
        self._controller.reset_session_params()
        self._sync_params_view()

    # ------------------------------------------------------------------
    # Bridge Slots (Guaranteed on Qt GUI Thread)
    # ------------------------------------------------------------------

    def _on_active_session_changed(self, _session_id_obj: object) -> None:
        if self._closed:
            return
        self._sync_sessions_view()
        self._sync_params_view()
        self._sync_messages_view()

    def _on_messages_changed(self, session_id: str) -> None:
        if self._closed or session_id != self._controller.active_session_id:
            return
        # Avoid tearing down & rebuilding already-mounted message widgets (e.g. during or
        # right after an in-place streaming turn where `finish_stream_message` updates the card).
        messages = self._controller.list_messages(session_id)
        existing_ids = list(self._main_panel.message_widgets.keys())
        msg_ids = [m.message_id for m in messages if m.role != "system"]
        if msg_ids == existing_ids:
            return
        self._main_panel.set_messages(messages)

    def _on_stream_delta_received(self, update_obj: object) -> None:
        if self._closed or not isinstance(update_obj, StreamingTurnUpdate):
            return
        if update_obj.session_id != self._controller.active_session_id:
            return
        if update_obj.message_id not in self._main_panel.message_widgets:
            self._main_panel.set_messages(self._controller.list_messages(update_obj.session_id))
        if not update_obj.done:
            self._main_panel.apply_stream_delta(update_obj)

    def _on_stream_finished(self, message_obj: object) -> None:
        if self._closed or not isinstance(message_obj, ChatMessage):
            return
        if message_obj.session_id != self._controller.active_session_id:
            return
        if message_obj.message_id not in self._main_panel.message_widgets:
            self._main_panel.set_messages(self._controller.list_messages(message_obj.session_id))
            return
        self._main_panel.finish_stream_message(message_obj)

    def _on_models_loaded(self, _provider_id: str, _models_obj: object, error: str) -> None:
        if self._closed:
            return
        self._sync_providers_view()
        if error:
            self._main_panel.show_notice(error, is_error=True)

    def _on_generating_changed(self, generating: bool) -> None:
        if self._closed:
            return
        if shiboken6.isValid(self._main_panel):
            self._main_panel.set_generating(generating)
        self.generating_changed.emit(generating)

    def _on_notice_received(self, message: str) -> None:
        if self._closed or not shiboken6.isValid(self._main_panel):
            return
        self._main_panel.show_notice(message, is_error=False)

    def _on_error_received(self, message: str) -> None:
        if self._closed or not shiboken6.isValid(self._main_panel):
            return
        show_settings = message == NO_PROVIDER_CONFIGURED_ZH or "尚未配置" in message
        self._main_panel.show_notice(message, is_error=True, show_settings_cta=show_settings)


__all__ = [
    "AiWorkbenchModule",
    "AiWorkbenchQtBridge",
    "DeleteConfirmer",
    "MODULE_ICON",
    "MODULE_ID",
    "MODULE_TITLE",
    "NamePrompter",
]
