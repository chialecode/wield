"""Full desktop composition root (`WieldDesktopShell`) wiring all docked modules and L1 Gateway.

Composes:
- `WieldTheme` (System / Light / Dark hot-switching from `config.toml`)
- `MainDockWindow` (5-region zero-WebView Win11 native workbench shell)
- `SubtitleStudioModule` (default active module on top Activity Rail)
- `AiWorkbenchModule` (native zero-WebView LLM chat workbench on top Activity Rail)
- `GlossaryHubModule` (independent `dock_only` Bangumi proper-noun & glossary hub on top Activity Rail)
- `ModelHubModule` (managed official-source downloader & GGUF LLM hub on top Activity Rail)
- `TaskQueueModule` (unified background ASR & download queue on bottom Activity Rail)
- `SettingsCenterModule` (appearance, paths/sources/ASR/LLM & loopback API, About on bottom Activity Rail)
- `GatewayCoordinator` (non-blocking detached L1 Gateway bootstrap + SSE event fan-out)

Enforces all architectural boundaries:
- Zero cross-tool imports inside `wield.tools.*` (all cross-module routing happens here via signals).
- Zero `wield.gateway` imports inside `wield-app` (loopback HTTP/SSE + `GatewayCoordinator` only).
- Fail-closed Offline Privacy Lock synchronization across UI, `ModelHub`, `config.toml`, and L1 Gateway.
- Clean teardown: persists pane visibility, stops `mpv`, stops SSE & download workers, checkpoints SQLite WAL.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
import contextlib
from dataclasses import replace
import logging
import os
from pathlib import Path
import sys
import threading
import time
from typing import TYPE_CHECKING, Any

import httpx
import psutil
from PySide6.QtCore import QCoreApplication, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication
import shiboken6

from wield.core.chat_store import ChatStore
from wield.core.config import ConfigManager, ThemeMode, WieldConfig, config_path_for
from wield.core.gateway_boot import GatewayCoordinator, read_gateway_discovery
from wield.core.glossary_store import GlossaryStore
from wield.core.lifecycle import channel_display_name, resolve_launcher_exe, resolve_runtime_version
from wield.core.llm_client import HttpLlmStreamingClient
from wield.core.logging_setup import configure_app_logging
from wield.core.media_store import MediaStore
from wield.core.paths import WieldPaths
from wield.media.mpv_backend import MpvSubprocessPlayer
from wield.platform import BackdropKind, WindowChromeBackend, create_window_chrome_backend
from wield.sdk.events import (
    GatewayEvent,
    GatewayEventKind,
    PrivacyLockChangedEvent,
)
from wield.sdk.gateway_types import (
    DEFAULT_GATEWAY_HOST,
    DEFAULT_GATEWAY_PORT,
    GATEWAY_EVENTS_PATH,
    GATEWAY_PRIVACY_LOCK_PATH,
    GATEWAY_VRAM_PANIC_FREE_PATH,
    GATEWAY_VRAM_STATUS_PATH,
    GatewayDiscovery,
)
from wield.sdk.vault_types import BANGUMI_TOKEN_SECRET_ID, VaultError

if TYPE_CHECKING:
    from wield.core.vault import SecretVault
from wield.tools.ai_workbench.module import AiWorkbenchModule
from wield.tools.glossary_hub.module import GlossaryHubModule
from wield.tools.model_hub.controller import (
    ModelHubListener,
    asset_display_title,
    format_bytes,
    format_speed,
)
from wield.tools.model_hub.module import ModelHubModule
from wield.tools.settings_center import load_legal_documents, parse_settings_category
from wield.tools.settings_center.module import SettingsCenterModule
from wield.tools.subtitle_studio.controller import (
    DependencyReadiness,
    HttpAsrGatewayClient,
    asr_engine_display_name,
    format_duration_compact,
    format_time_hms,
    inspect_studio_dependencies,
    parse_sse_lines,
)
from wield.tools.subtitle_studio.module import SubtitleStudioModule
from wield.tools.task_queue.controller import TaskQueueActions, TaskQueueItem
from wield.tools.task_queue.module import TaskQueueModule
from wield.ui_kit.frameless import predict_system_backdrop
from wield.ui_kit.theme import WieldTheme
from wield.workbench.main_dock import MainDockWindow

_ASR_EVENT_KINDS: frozenset[GatewayEventKind] = frozenset(
    {
        GatewayEventKind.ASR_JOB_STARTED,
        GatewayEventKind.ASR_JOB_PROGRESS,
        GatewayEventKind.ASR_SEGMENT_READY,
        GatewayEventKind.ASR_JOB_COMPLETED,
        GatewayEventKind.ASR_JOB_FAILED,
    }
)
_ASR_HIGH_FREQ_EVENT_KINDS: frozenset[GatewayEventKind] = frozenset(
    {
        GatewayEventKind.ASR_JOB_PROGRESS,
        GatewayEventKind.ASR_SEGMENT_READY,
    }
)

logger = logging.getLogger("wield.workbench.app_shell")


def resolve_install_app_root(launcher_exe: Path | None = None) -> Path | None:
    """Resolve `$INSTDIR` from `launcher_exe` or installed `app/.venv/Scripts/python[w].exe`."""
    effective_launcher = launcher_exe if launcher_exe is not None else resolve_launcher_exe()
    if effective_launcher is not None:
        return effective_launcher.expanduser().resolve().parent
    exe = Path(os.path.abspath(sys.executable))
    if len(exe.parents) >= 4:
        candidate = exe.parents[3]
        if (candidate / "LICENSE").is_file() or (candidate / "THIRD-PARTY-NOTICES.txt").is_file():
            return candidate
    return None


def compute_effective_paths(base_paths: WieldPaths, config: WieldConfig) -> WieldPaths:
    """Apply `config.models_dir` override to `base_paths` without mutating other channel directories."""
    raw_models = config.models_dir.strip()
    if raw_models:
        return replace(base_paths, models=Path(raw_models).expanduser().resolve())
    return base_paths


class WieldDesktopShell(QObject):
    """Composition root assembling `MainDockWindow`, 5 MVP-1 modules, storage, and detached L1 Gateway."""

    gateway_connected = Signal(object)  # GatewayDiscovery
    gateway_boot_failed = Signal(str)
    gateway_event_received = Signal(object)  # GatewayEvent
    vram_status_received = Signal(object)  # dict[str, object]
    task_queue_dirty = Signal(object)

    def __init__(
        self,
        *,
        paths: WieldPaths,
        version: str | None = None,
        launcher_exe: Path | None = None,
        icon: QIcon | None = None,
        hide_on_close: bool = True,
        chrome_backend: WindowChromeBackend | None = None,
        backdrop: BackdropKind = "mica_alt",
        on_window_state_change: Callable[[bool], None] | None = None,
        auto_start_gateway: bool = True,
        gateway_coordinator: GatewayCoordinator | None = None,
        gateway_preferred_port: int = DEFAULT_GATEWAY_PORT,
        vault: SecretVault | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_DontCreateNativeWidgetSiblings, True)
        self._base_paths = paths
        self._base_paths.ensure_dirs()
        configure_app_logging(self._base_paths.logs)
        self._launcher_exe = launcher_exe if launcher_exe is not None else resolve_launcher_exe()
        self._version = version if version is not None else resolve_runtime_version(launcher_exe=self._launcher_exe)
        logger.info("Starting WieldDesktopShell (channel=%s, version=%s)", self._base_paths.channel, self._version)
        self._on_window_state_change = on_window_state_change

        self._config_manager = ConfigManager(config_path_for(self._base_paths))
        self._config: WieldConfig = self._config_manager.load()
        self._effective_paths: WieldPaths = compute_effective_paths(self._base_paths, self._config)
        with contextlib.suppress(OSError):
            self._effective_paths.models.mkdir(parents=True, exist_ok=True)

        self._media_store = MediaStore(self._base_paths.workspace / "workspace.db")
        self._glossary_store = GlossaryStore(self._base_paths.workspace / "workspace.db")
        self._chat_store = ChatStore(self._base_paths.workspace / "workspace.db")
        if vault is not None:
            self._vault: SecretVault = vault
        else:
            from wield.core.vault import create_default_vault

            self._vault = create_default_vault(self._base_paths)
        self._state_lock = threading.RLock()
        self._gateway_discovery: GatewayDiscovery | None = None
        initial_gw_url = self._current_gateway_base_url() or f"http://{DEFAULT_GATEWAY_HOST}:{DEFAULT_GATEWAY_PORT}"
        self._llm_streaming_client = HttpLlmStreamingClient(initial_gw_url)

        effective_chrome_backend = chrome_backend if chrome_backend is not None else create_window_chrome_backend()
        expected_backdrop = predict_system_backdrop(effective_chrome_backend, backdrop)
        self._theme = WieldTheme(
            mode=self._config.theme,
            use_system_accent=bool(self._config.follow_system_accent),
            backdrop_enabled=expected_backdrop,
            chrome_backend=effective_chrome_backend,
            parent=self,
        )
        app_inst = QApplication.instance()
        has_app_stylesheet = isinstance(app_inst, QApplication)
        if isinstance(app_inst, QApplication):
            self._theme.apply_to_application(app_inst)

        display_name = channel_display_name(self._base_paths.channel)
        self._main_dock = MainDockWindow(
            theme=self._theme,
            chrome_backend=effective_chrome_backend,
            backdrop=backdrop,
            hide_on_close=hide_on_close,
            inherit_app_stylesheet=has_app_stylesheet,
            window_title_prefix=display_name,
        )
        if icon is not None:
            self._main_dock.setWindowIcon(icon)

        # Fail-closed Privacy Lock initialization before registering modules.
        self._main_dock.set_privacy_lock(bool(self._config.privacy_lock), emit_signal=False)
        # Single-owner unified `后台: N` badge (prevents gateway SSE from clobbering queued + download totals).
        self._main_dock.status_bar.set_jobs_badge_managed(True)

        # Instantiate all docked modules (zero cross-tool imports).
        self._subtitle_studio = SubtitleStudioModule(
            media_store=self._media_store,
            glossary_store=self._glossary_store,
            theme=self._theme,
            config=self._config,
            config_manager=self._config_manager,
            paths=self._effective_paths,
            vault=self._vault,
            readiness_checker=self._check_studio_readiness,
            parent=self,
        )
        self._ai_workbench = AiWorkbenchModule(
            paths=self._base_paths,
            theme=self._theme,
            config_manager=self._config_manager,
            chat_store=self._chat_store,
            config=self._config,
            llm_client=self._llm_streaming_client,
            gateway_base_url=initial_gw_url,
            parent=None,
        )
        self._glossary_hub = GlossaryHubModule(
            glossary_store=self._glossary_store,
            paths=self._base_paths,
            theme=self._theme,
            config_manager=self._config_manager,
            config=self._config,
            access_token_getter=self._read_bangumi_token,
            parent=self,
        )
        self._model_hub = ModelHubModule(
            paths=self._base_paths,
            theme=self._theme,
            config_manager=self._config_manager,
            parent=self,
        )
        legal_docs = load_legal_documents(app_root=resolve_install_app_root(self._launcher_exe))
        self._settings_center = SettingsCenterModule(
            paths=self._base_paths,
            theme=self._theme,
            config_manager=self._config_manager,
            version=self._version,
            legal_documents=legal_docs,
            on_theme_changed=self._on_theme_mode_changed,
            vault=self._vault,
            gateway_base_url_getter=self._current_gateway_base_url,
            parent=self,
        )

        self._task_queue = TaskQueueModule(
            theme=self._theme,
            actions=self._build_task_queue_actions(),
            parent=self,
        )

        # Register modules into MainDockWindow: Subtitle Studio first (default active).
        self._subtitle_studio.register_on(self._main_dock, position="top")
        self._ai_workbench.register_on(self._main_dock, position="top")
        self._glossary_hub.register_on(self._main_dock, position="top")
        self._model_hub.register_on(self._main_dock)
        self._task_queue.register_on(self._main_dock, position="bottom")
        self._settings_center.register_on(self._main_dock)
        self._main_dock.activate_module("subtitle_studio")

        # Restore persisted pane visibility preferences.
        self._saved_left_visible = bool(self._config.subtitle_studio.left_sidebar_visible)
        self._saved_right_visible = bool(self._config.subtitle_studio.right_sidebar_visible)
        self._saved_bottom_visible = bool(self._config.subtitle_studio.bottom_bar_visible)
        self._main_dock.set_left_sidebar_visible(self._saved_left_visible)
        self._main_dock.set_right_sidebar_visible(self._saved_right_visible)
        self._main_dock.set_bottom_bar_visible(self._saved_bottom_visible, module_id="subtitle_studio")

        # L1 Gateway coordinator & background SSE state
        self._gateway_coordinator = (
            gateway_coordinator
            if gateway_coordinator is not None
            else GatewayCoordinator(
                self._base_paths,
                config_path=self._config_manager.path,
                preferred_port=gateway_preferred_port,
                version=self._version,
                launcher_exe=self._launcher_exe,
            )
        )
        self._privacy_lock_state: bool = bool(self._config.privacy_lock)
        self._user_toggled_privacy_lock: bool = False
        self._stop_event = threading.Event()
        self._gateway_thread: threading.Thread | None = None
        self._vram_poll_thread: threading.Thread | None = None
        self._active_sse_client: httpx.Client | None = None
        self._last_sse_sequence: int = 0
        self._last_forwarded_asr_seq: int = 0
        self._syncing_config = False
        self._closed = False
        self._cpu_primed = False
        self._telemetry_timer = QTimer(self)
        self._telemetry_timer.setInterval(2500)
        self._telemetry_timer.timeout.connect(self._on_telemetry_tick)

        self._task_queue_refresh_timer = QTimer(self)
        self._task_queue_refresh_timer.setSingleShot(True)
        self._task_queue_refresh_timer.setInterval(80)
        self._task_queue_refresh_timer.timeout.connect(self._refresh_task_queue_and_badge)

        self._unsub_studio_asr_queue: Callable[[], None] | None = None
        self._unsub_hub_queue: Callable[[], None] | None = None

        self._wire_host_signals()
        self._sync_subtitle_player_paths()
        self._prime_system_metrics()
        self._refresh_task_queue_and_badge()

        if auto_start_gateway:
            self.start_gateway_bootstrap()

    # ------------------------------------------------------------------
    # Public Properties
    # ------------------------------------------------------------------

    @property
    def paths(self) -> WieldPaths:
        return self._base_paths

    @property
    def effective_paths(self) -> WieldPaths:
        return self._effective_paths

    @property
    def config_manager(self) -> ConfigManager:
        return self._config_manager

    @property
    def config(self) -> WieldConfig:
        return self._config

    @property
    def media_store(self) -> MediaStore:
        return self._media_store

    @property
    def glossary_store(self) -> GlossaryStore:
        return self._glossary_store

    @property
    def chat_store(self) -> ChatStore:
        return self._chat_store

    @property
    def llm_streaming_client(self) -> HttpLlmStreamingClient:
        return self._llm_streaming_client

    @property
    def vault(self) -> SecretVault:
        return self._vault

    @property
    def theme(self) -> WieldTheme:
        return self._theme

    @property
    def main_dock(self) -> MainDockWindow:
        return self._main_dock

    @property
    def subtitle_studio(self) -> SubtitleStudioModule:
        return self._subtitle_studio

    @property
    def ai_workbench(self) -> AiWorkbenchModule:
        return self._ai_workbench

    @property
    def glossary_hub(self) -> GlossaryHubModule:
        return self._glossary_hub

    @property
    def task_queue(self) -> TaskQueueModule:
        return self._task_queue

    @property
    def model_hub(self) -> ModelHubModule:
        return self._model_hub

    @property
    def settings_center(self) -> SettingsCenterModule:
        return self._settings_center

    @property
    def gateway_coordinator(self) -> GatewayCoordinator:
        return self._gateway_coordinator

    @property
    def gateway_discovery(self) -> GatewayDiscovery | None:
        with self._state_lock:
            return self._gateway_discovery

    @property
    def is_closed(self) -> bool:
        return self._closed

    # ------------------------------------------------------------------
    # Window Presentation & Lifecycle Helpers
    # ------------------------------------------------------------------

    def is_window_open(self) -> bool:
        if self._closed or not shiboken6.isValid(self._main_dock):
            return False
        return bool(self._main_dock.isVisible())

    def present(self) -> None:
        """Show, restore, raise, and focus `MainDockWindow`."""
        if self._closed or not shiboken6.isValid(self._main_dock):
            return
        if self._main_dock.isMinimized():
            self._main_dock.showNormal()
        else:
            self._main_dock.show()
        self._main_dock.raise_()
        self._main_dock.activateWindow()
        self._start_resource_telemetry()
        if self._on_window_state_change is not None:
            self._on_window_state_change(True)

    def is_busy(self) -> tuple[bool, str]:
        """Return `(True, reason)` if active transcription, translation, or downloads would be interrupted."""
        if self._closed:
            return False, ""
        if self._subtitle_studio.controller.asr_state.active:
            return True, "正在进行离线字幕识别"
        trans_state = getattr(self._subtitle_studio.controller, "translation_state", None)
        if trans_state is not None and bool(getattr(trans_state, "active", False)):
            return True, "正在进行 AI 字幕润色/翻译"
        hub_summary = self._model_hub.controller.summary()
        if hub_summary.active_download_count > 0 or hub_summary.bundle_running:
            return True, "正在下载模型或组件"
        if self._glossary_hub.controller.is_busy:
            return True, "正在提取 Bangumi 专有名词术语"
        if self._ai_workbench.is_busy():
            return True, "正在进行大模型对话生成"
        return False, ""

    # ------------------------------------------------------------------
    # Cross-Module Host Signal Wiring (Zero Cross-Tool Imports)
    # ------------------------------------------------------------------

    def _wire_host_signals(self) -> None:
        self._glossary_hub.glossaries_changed.connect(self._subtitle_studio.refresh_glossaries)
        self._model_hub.asset_changed.connect(self._on_model_hub_asset_changed)
        self._model_hub.config_changed.connect(self._on_model_hub_config_changed)
        self._settings_center.config_changed.connect(self._on_settings_config_changed)
        self._settings_center.vault_changed.connect(self._on_settings_vault_changed)
        self._settings_center.open_module_requested.connect(self._on_open_module_requested)
        self._subtitle_studio.open_module_requested.connect(self._on_open_module_requested)
        self._ai_workbench.open_llm_settings_requested.connect(self._on_open_llm_settings)
        self._ai_workbench.open_module_requested.connect(self._on_open_module_requested)

        self._main_dock.privacy_lock_toggled.connect(self._on_privacy_lock_toggled)
        self._main_dock.panic_free_vram_requested.connect(self._on_panic_free_vram_requested)
        self._main_dock.left_sidebar_toggled.connect(self._on_left_sidebar_toggled)
        self._main_dock.right_sidebar_toggled.connect(self._on_right_sidebar_toggled)
        self._main_dock.bottom_bar_toggled.connect(self._on_bottom_bar_toggled)
        self._main_dock.window_visibility_changed.connect(self._on_window_visibility_changed)
        self._main_dock.window_minimized_changed.connect(self._on_window_minimized_changed)
        self._main_dock.active_module_changed.connect(self._on_active_module_changed)
        self._main_dock.status_bar.jobs_clicked.connect(lambda: self._on_open_module_requested("task_queue"))

        self.gateway_connected.connect(self._on_gateway_connected)
        self.gateway_boot_failed.connect(self._on_gateway_boot_failed)
        self.gateway_event_received.connect(self.apply_gateway_event)
        self.vram_status_received.connect(self._apply_vram_status_snapshot)
        self.task_queue_dirty.connect(lambda _payload=None: self._schedule_task_queue_refresh())

        self._unsub_studio_asr_queue = self._subtitle_studio.controller.add_asr_state_listener(
            lambda _state: self._emit_if_alive(self.task_queue_dirty, None)
        )
        self._unsub_hub_queue = self._model_hub.controller.add_listener(
            ModelHubListener(
                on_state_changed=lambda: self._emit_if_alive(self.task_queue_dirty, None),
                on_progress=lambda _prog: self._emit_if_alive(self.task_queue_dirty, None),
                on_hf_download_progress=lambda _repo, _prog: self._emit_if_alive(self.task_queue_dirty, None),
            )
        )

    def _read_bangumi_token(self) -> str:
        """Read optional Bangumi Access Token from `SecretVault` without exposing raw errors to UI."""
        try:
            return (self._vault.get_secret(BANGUMI_TOKEN_SECRET_ID) or "").strip()
        except VaultError:
            logger.warning("Unable to read Bangumi access token from vault", exc_info=False)
            return ""

    def _current_gateway_base_url(self) -> str:
        """Return the live L1 Gateway base URL or discover it from `<run>/gateway.json`."""
        with self._state_lock:
            disc = self._gateway_discovery
        if disc is not None and disc.base_url:
            return disc.base_url
        discovered = read_gateway_discovery(self._base_paths.run)
        if discovered is not None and discovered.base_url:
            return discovered.base_url
        return ""

    def _check_studio_readiness(self) -> DependencyReadiness:
        return inspect_studio_dependencies(self._effective_paths, self._config)

    def _sync_subtitle_player_paths(self) -> DependencyReadiness:
        """Refresh Subtitle Studio dependency badges and update `MpvSubprocessPlayer` paths dynamically."""
        readiness = self._subtitle_studio.refresh_readiness()
        player = self._subtitle_studio.controller.player
        if isinstance(player, MpvSubprocessPlayer):
            player._mpv_path = readiness.mpv_path
            player._ffprobe_path = readiness.ffprobe_path
        return readiness

    def _apply_config_to_studio(self, cfg: WieldConfig) -> None:
        self._config = cfg.model_copy(deep=True)
        if bool(self._config.follow_system_accent) != self._theme.use_system_accent:
            self._theme.set_use_system_accent(bool(self._config.follow_system_accent))
        self._effective_paths = compute_effective_paths(self._base_paths, self._config)
        with contextlib.suppress(OSError):
            self._effective_paths.models.mkdir(parents=True, exist_ok=True)
        ctrl = self._subtitle_studio.controller
        ctrl._config = self._config
        ctrl._paths = self._effective_paths
        self._subtitle_studio.refresh_llm_config(self._config)
        self._sync_subtitle_player_paths()

    def _on_open_module_requested(self, target: str) -> None:
        if self._closed:
            return
        cleaned = target.strip()
        if not cleaned:
            return
        module_id, sep, sub_target = cleaned.partition(":")
        if module_id in self._main_dock.registered_module_ids():
            self._main_dock.activate_module(module_id)
        if module_id == "settings_center" and sep and sub_target:
            with contextlib.suppress(KeyError):
                self._settings_center.select_category(parse_settings_category(sub_target))
        elif module_id == "subtitle_studio" and sep and sub_target.lower() == "cache":
            self._subtitle_studio.open_cache_manager()
        elif module_id == "task_queue":
            self._refresh_task_queue_and_badge(force_panel_refresh=True)

    # ------------------------------------------------------------------
    # Unified Background Task Queue Aggregation (Zero Cross-Tool Imports)
    # ------------------------------------------------------------------

    def _build_task_queue_actions(self) -> TaskQueueActions:
        return TaskQueueActions(
            snapshot_provider=self._collect_task_queue_items,
            cancel_task=self._cancel_task_queue_item,
            remove_queued_tasks=self._remove_task_queue_items,
            move_queued_task=self._move_task_queue_item,
            clear_queued_tasks=self._clear_task_queue_pending,
            cancel_all_tasks=self._cancel_all_background_tasks,
            retry_task=self._retry_task_queue_item,
            open_task_target=self._open_task_queue_target,
            clear_history=self._subtitle_studio.controller.clear_asr_history,
            is_queue_paused=lambda: self._subtitle_studio.controller.is_asr_queue_paused,
            pause_queue=self._pause_task_queue,
            resume_queue=self._resume_task_queue,
        )

    def _collect_task_queue_items(self) -> list[TaskQueueItem]:
        items: list[TaskQueueItem] = []

        # 1. Active Subtitle Studio ASR job
        studio_ctrl = self._subtitle_studio.controller
        asr_state, active_entry, engine, model_id = studio_ctrl.active_asr_context()
        if asr_state.active:
            title = active_entry.display_name if active_entry is not None else (asr_state.media_key or "当前视频")
            model_short = model_id or asr_engine_display_name(engine)
            time_note = ""
            if asr_state.total_ms > 0:
                total_hms = format_time_hms(asr_state.total_ms)
                if total_hms not in asr_state.status_text:
                    time_note = f"{format_time_hms(asr_state.processed_ms)} / {total_hms}"
            pause_note = (
                "当前完成后暂停" if (asr_state.queue_paused and "当前完成后暂停" not in asr_state.status_text) else ""
            )
            detail = " · ".join(p for p in (asr_state.status_text, time_note, pause_note) if p)
            items.append(
                TaskQueueItem(
                    task_id=f"asr:active:{asr_state.job_id or asr_state.media_key}",
                    category="asr",
                    state="running",
                    title=title,
                    subtitle=f"{asr_engine_display_name(engine)} · {model_short}",
                    detail=detail,
                    progress_ratio=asr_state.progress_ratio,
                    media_key=asr_state.media_key or None,
                    can_cancel=True,
                    can_open=bool(asr_state.media_key),
                )
            )

        # 2. Active & queued Model Hub curated + custom Hugging Face downloads
        hub_ctrl = self._model_hub.controller
        for st in hub_ctrl.list_states():
            if st.is_active_download:
                prog = st.progress
                ratio = (prog.downloaded_bytes / prog.total_bytes) if prog.total_bytes > 0 else 0.0
                size_part = (
                    f"{format_bytes(prog.downloaded_bytes)} / {format_bytes(prog.total_bytes)}"
                    if prog.total_bytes > 0
                    else format_bytes(prog.downloaded_bytes)
                )
                speed_part = format_speed(prog.speed_bps) if prog.speed_bps > 0 else ""
                detail = " · ".join(p for p in (prog.message, size_part, speed_part) if p)
                items.append(
                    TaskQueueItem(
                        task_id=f"download:{st.spec.asset_id}",
                        category="download",
                        state="running",
                        title=asset_display_title(st.spec),
                        subtitle=st.spec.asset_id,
                        detail=detail,
                        progress_ratio=max(0.0, min(1.0, ratio)),
                        asset_id=st.spec.asset_id,
                        can_cancel=True,
                        can_open=True,
                    )
                )
            elif st.is_queued:
                items.append(
                    TaskQueueItem(
                        task_id=f"download:queue:{st.spec.asset_id}",
                        category="download",
                        state="queued",
                        title=asset_display_title(st.spec),
                        subtitle=st.spec.asset_id,
                        detail="等待套件顺序下载",
                        asset_id=st.spec.asset_id,
                        can_cancel=True,
                        can_open=True,
                    )
                )
        for repo_id, prog in hub_ctrl.running_hf_downloads():
            ratio = (prog.downloaded_bytes / prog.total_bytes) if prog.total_bytes > 0 else 0.0
            size_part = (
                f"{format_bytes(prog.downloaded_bytes)} / {format_bytes(prog.total_bytes)}"
                if prog.total_bytes > 0
                else format_bytes(prog.downloaded_bytes)
            )
            speed_part = format_speed(prog.speed_bps) if prog.speed_bps > 0 else ""
            detail = " · ".join(p for p in (prog.message, size_part, speed_part) if p)
            items.append(
                TaskQueueItem(
                    task_id=f"hf:{repo_id}",
                    category="download",
                    state="running",
                    title=repo_id,
                    subtitle="Hugging Face 仓库下载",
                    detail=detail,
                    progress_ratio=max(0.0, min(1.0, ratio)),
                    asset_id=f"hf:{repo_id}",
                    can_cancel=True,
                    can_open=True,
                )
            )

        # 3. Queued Subtitle Studio ASR items (ordered)
        queue_detail = "已暂停 · 等待继续" if asr_state.queue_paused else "等待串行识别"
        for q_entry in studio_ctrl.list_asr_queue_entries():
            dur_note = format_duration_compact(q_entry.duration_ms)
            sub_parts = [p for p in (q_entry.rel_path, f"时长 {dur_note}" if dur_note != "--:--" else "") if p]
            items.append(
                TaskQueueItem(
                    task_id=f"asr:queue:{q_entry.media_key}",
                    category="asr",
                    state="queued",
                    title=q_entry.display_name,
                    subtitle=" · ".join(sub_parts),
                    detail=queue_detail,
                    media_key=q_entry.media_key,
                    queue_index=q_entry.queue_index,
                    can_remove=True,
                    can_reorder=True,
                    can_open=True,
                )
            )

        # 4. In-session completed / failed / cancelled ASR history
        for hist in studio_ctrl.list_asr_history():
            items.append(
                TaskQueueItem(
                    task_id=f"asr:history:{hist.history_seq}:{hist.job_id}",
                    category="asr",
                    state=hist.status,
                    title=hist.display_name,
                    subtitle=f"{asr_engine_display_name(hist.engine)} · {hist.model_id or 'default'}",
                    detail=hist.detail,
                    progress_ratio=1.0 if hist.status == "completed" else 0.0,
                    media_key=hist.media_key or None,
                    can_retry=hist.status in {"failed", "cancelled"} and bool(hist.media_key),
                    can_open=bool(hist.media_key),
                    updated_at=hist.finished_at,
                )
            )

        return items

    def _cancel_task_queue_item(self, item: TaskQueueItem) -> bool:
        if item.category == "asr":
            return self._subtitle_studio.controller.cancel_active_transcription(clear_queue=False)
        if item.category == "download" and item.asset_id:
            if item.asset_id.startswith("hf:"):
                return self._model_hub.controller.cancel_hf_repo_download(item.asset_id[3:])
            self._model_hub.controller.cancel_download(item.asset_id)
            return True
        return False

    def _remove_task_queue_items(self, items: Sequence[TaskQueueItem]) -> int:
        keys = [it.media_key for it in items if it.category == "asr" and it.media_key]
        return self._subtitle_studio.controller.remove_from_asr_queue(keys)

    def _move_task_queue_item(self, item: TaskQueueItem, target_index: int | None, delta: int) -> bool:
        if item.category != "asr" or not item.media_key:
            return False
        return self._subtitle_studio.controller.move_asr_queue_item(
            item.media_key,
            target_index=target_index,
            delta=delta,
        )

    def _clear_task_queue_pending(self) -> int:
        return self._subtitle_studio.controller.clear_asr_queue()

    def _pause_task_queue(self, stop_current: bool) -> bool:
        changed = self._subtitle_studio.controller.pause_asr_queue(stop_current=stop_current)
        self._sync_status_bar_jobs_badge()
        return changed

    def _resume_task_queue(self) -> bool:
        changed = self._subtitle_studio.controller.resume_asr_queue()
        self._sync_status_bar_jobs_badge()
        return changed

    def _cancel_all_background_tasks(self) -> None:
        self._subtitle_studio.controller.cancel_active_transcription(clear_queue=True)
        self._subtitle_studio.controller.clear_asr_queue()
        self._model_hub.controller.cancel_all()

    def _retry_task_queue_item(self, item: TaskQueueItem) -> bool:
        if item.category == "asr" and item.media_key:
            return self._subtitle_studio.controller.retry_asr_media(item.media_key)
        return False

    def _open_task_queue_target(self, item: TaskQueueItem) -> None:
        if item.category == "asr" and item.media_key:
            self._main_dock.activate_module("subtitle_studio")
            self._subtitle_studio.open_media(item.media_key, autoplay=False)
        elif item.category == "download":
            self._main_dock.activate_module("model_hub")

    def _schedule_task_queue_refresh(self) -> None:
        if self._closed or not shiboken6.isValid(self._task_queue_refresh_timer):
            return
        if not self._task_queue_refresh_timer.isActive():
            self._task_queue_refresh_timer.start()

    def _sync_status_bar_jobs_badge(self) -> None:
        """O(1) status-bar `后台: N` update with zero SQLite queries (single owner when hosted in shell)."""
        if self._closed or not shiboken6.isValid(self._main_dock):
            return
        asr_state = self._subtitle_studio.controller.asr_state
        asr_running = 1 if asr_state.active else 0
        gw_asr_running = self._main_dock.status_bar.gateway_active_job_count
        effective_asr_running = max(asr_running, gw_asr_running)
        asr_queued = max(0, int(asr_state.queue_length))
        dl_active, dl_queued = self._model_hub.controller.active_and_queued_download_counts()

        total_running = effective_asr_running + dl_active
        total_queued = asr_queued + dl_queued
        total_badge = total_running + total_queued
        paused_suffix = "（队列已暂停）" if asr_state.queue_paused else ""
        tooltip = (
            f"运行中 {total_running} · 等待队列 {total_queued} · 模型下载 {dl_active + dl_queued}"
            f"{paused_suffix}（点击打开任务队列管理页）"
        )
        self._main_dock.status_bar.set_active_jobs(total_badge, tooltip=tooltip)

    def _refresh_task_queue_and_badge(self, *, force_panel_refresh: bool = False) -> None:
        if self._closed or not shiboken6.isValid(self._main_dock):
            return
        self._sync_status_bar_jobs_badge()
        if force_panel_refresh or self._main_dock.active_module_id == "task_queue":
            self._task_queue.refresh()

    def _on_open_llm_settings(self) -> None:
        self._on_open_module_requested("settings_center:llm")

    def _on_model_hub_asset_changed(self, _asset_id: str) -> None:
        if self._closed:
            return
        loaded = self._config_manager.load()
        self._apply_config_to_studio(loaded)
        self._settings_center.reload_config(loaded)
        self._ai_workbench.reload_config(loaded)

    def _on_model_hub_config_changed(self, cfg_obj: object) -> None:
        if self._closed or self._syncing_config or not isinstance(cfg_obj, WieldConfig):
            return
        self._syncing_config = True
        try:
            self._apply_config_to_studio(cfg_obj)
            self._settings_center.reload_config(cfg_obj)
            self._ai_workbench.reload_config(cfg_obj)
        finally:
            self._syncing_config = False

    def _on_settings_config_changed(self, cfg_obj: object) -> None:
        if self._closed or self._syncing_config or not isinstance(cfg_obj, WieldConfig):
            return
        self._syncing_config = True
        try:
            self._apply_config_to_studio(cfg_obj)
            self._model_hub.controller.reload_config()
            self._glossary_hub.reload_config(cfg_obj)
            self._ai_workbench.reload_config(cfg_obj)
        finally:
            self._syncing_config = False

    def _on_settings_vault_changed(self) -> None:
        if self._closed:
            return
        self._subtitle_studio.refresh_llm_config(self._config)
        self._ai_workbench.refresh_providers(self._config)

    def _on_theme_mode_changed(self, _mode: ThemeMode) -> None:
        app_inst = QApplication.instance()
        if isinstance(app_inst, QApplication):
            self._theme.apply_to_application(app_inst)

    def _on_left_sidebar_toggled(self, visible: bool) -> None:
        self._saved_left_visible = bool(visible)
        self._persist_pane_visibility()

    def _on_right_sidebar_toggled(self, visible: bool) -> None:
        self._saved_right_visible = bool(visible)
        self._persist_pane_visibility()

    def _on_bottom_bar_toggled(self, module_id: str, visible: bool) -> None:
        if module_id == "subtitle_studio":
            self._saved_bottom_visible = bool(visible)
            self._persist_pane_visibility()

    def _persist_pane_visibility(self) -> None:
        left_vis = self._saved_left_visible
        right_vis = self._saved_right_visible
        bottom_vis = self._saved_bottom_visible

        def _apply(cfg: WieldConfig) -> WieldConfig:
            cfg.subtitle_studio.left_sidebar_visible = left_vis
            cfg.subtitle_studio.right_sidebar_visible = right_vis
            cfg.subtitle_studio.bottom_bar_visible = bottom_vis
            return cfg

        with contextlib.suppress(OSError):
            updated = self._config_manager.update(_apply)
            self._config = updated
            self._subtitle_studio.controller._config.subtitle_studio.left_sidebar_visible = left_vis
            self._subtitle_studio.controller._config.subtitle_studio.right_sidebar_visible = right_vis
            self._subtitle_studio.controller._config.subtitle_studio.bottom_bar_visible = bottom_vis

    def _on_active_module_changed(self, module_id: str) -> None:
        if self._closed:
            return
        if module_id == "model_hub":
            self._model_hub.controller.schedule_disk_usage_refresh()
        elif module_id == "task_queue":
            self._refresh_task_queue_and_badge(force_panel_refresh=True)

    def _prime_system_metrics(self) -> None:
        """Prime psutil CPU delta baseline and populate initial RAM reading in <1 ms."""
        with contextlib.suppress(Exception):
            psutil.cpu_percent(interval=None)
            self._cpu_primed = True
            vm = psutil.virtual_memory()
            gb = 1024.0**3
            self._main_dock.status_bar.set_system_metrics(
                None,
                vm.used / gb,
                vm.total / gb,
                mem_percent=float(vm.percent),
            )

    def _sample_system_metrics_once(self) -> None:
        """Read current CPU % and RAM usage cleanly without blocking the UI thread."""
        if self._closed or not shiboken6.isValid(self._main_dock):
            return
        try:
            cpu_pct: float | None = float(psutil.cpu_percent(interval=None))
            if not self._cpu_primed:
                self._cpu_primed = True
                cpu_pct = None
            vm = psutil.virtual_memory()
            gb = 1024.0**3
            self._main_dock.status_bar.set_system_metrics(
                cpu_pct,
                vm.used / gb,
                vm.total / gb,
                mem_percent=float(vm.percent),
            )
        except Exception:
            pass

    def _start_resource_telemetry(self) -> None:
        if self._closed or not shiboken6.isValid(self._main_dock):
            return
        if self._telemetry_timer.isActive():
            return
        self._sample_system_metrics_once()
        self._poll_vram_status_async()
        self._telemetry_timer.start()

    def _stop_resource_telemetry(self) -> None:
        if shiboken6.isValid(self._telemetry_timer) and self._telemetry_timer.isActive():
            self._telemetry_timer.stop()

    def _on_window_minimized_changed(self, minimized: bool) -> None:
        if self._closed or not shiboken6.isValid(self._main_dock):
            return
        if minimized:
            self._stop_resource_telemetry()
        elif self._main_dock.isVisible():
            self._start_resource_telemetry()

    def _on_telemetry_tick(self) -> None:
        if self._closed or not shiboken6.isValid(self._main_dock):
            self._stop_resource_telemetry()
            return
        if not self._main_dock.isVisible() or self._main_dock.isMinimized():
            self._stop_resource_telemetry()
            return
        self._sample_system_metrics_once()
        self._poll_vram_status_async()

    def _poll_vram_status_async(self) -> None:
        with self._state_lock:
            if self._closed or self._stop_event.is_set():
                return
            disc = self._gateway_discovery
            existing = self._vram_poll_thread
            if disc is None or (existing is not None and existing.is_alive()):
                return

            def _worker(base_url: str) -> None:
                try:
                    with httpx.Client(trust_env=False, timeout=0.8) as client:
                        resp = client.get(f"{base_url}{GATEWAY_VRAM_STATUS_PATH}")
                    if resp.status_code == 200:
                        payload = resp.json()
                        if isinstance(payload, dict):
                            self._emit_if_alive(self.vram_status_received, payload)
                except (httpx.HTTPError, ValueError, OSError):
                    pass

            thread = threading.Thread(
                target=_worker,
                args=(disc.base_url,),
                name="wield-vram-telemetry-poll",
                daemon=True,
            )
            self._vram_poll_thread = thread
            thread.start()

    def _on_window_visibility_changed(self, visible: bool) -> None:
        if self._closed or not shiboken6.isValid(self._main_dock):
            return
        minimized = bool(self._main_dock.isMinimized())
        effectively_open = bool(visible or minimized)
        if visible and not minimized:
            self._start_resource_telemetry()
        else:
            self._stop_resource_telemetry()
        if not effectively_open:
            # Hide-to-tray: pause active mpv playback cleanly so audio never plays invisibly.
            if self._subtitle_studio.controller.player.is_running:
                self._subtitle_studio.controller.pause()
        if self._on_window_state_change is not None:
            self._on_window_state_change(effectively_open)

    # ------------------------------------------------------------------
    # Fail-Closed Offline Privacy Lock & Panic Free VRAM Sync
    # ------------------------------------------------------------------

    def _persist_privacy_lock(self, enabled: bool) -> None:
        flag = bool(enabled)
        with self._state_lock:
            self._privacy_lock_state = flag

        def _apply(cfg: WieldConfig) -> WieldConfig:
            cfg.privacy_lock = flag
            return cfg

        with contextlib.suppress(OSError):
            updated = self._config_manager.update(_apply)
            self._config = updated
            self._subtitle_studio.controller._config.privacy_lock = flag

    def _on_privacy_lock_toggled(self, enabled: bool) -> None:
        if self._closed:
            return
        flag = bool(enabled)
        with self._state_lock:
            self._user_toggled_privacy_lock = True
            self._privacy_lock_state = flag
        self._persist_privacy_lock(flag)
        # Ensure ModelHub, GlossaryHub, AiWorkbench & SettingsCenter enforce lock immediately.
        self._model_hub.set_privacy_lock(flag)
        self._glossary_hub.set_privacy_lock(flag)
        self._ai_workbench.set_privacy_lock(flag)
        self._settings_center.set_privacy_lock(flag)
        self._post_privacy_lock_async(flag, reason="user_toggle")

    def _post_privacy_lock_async(self, enabled: bool, *, reason: str) -> None:
        with self._state_lock:
            disc = self._gateway_discovery
        if disc is None:
            return

        def _worker(base_url: str) -> None:
            with contextlib.suppress(httpx.HTTPError, OSError):
                with httpx.Client(trust_env=False, timeout=2.0) as client:
                    client.post(
                        f"{base_url}{GATEWAY_PRIVACY_LOCK_PATH}",
                        json={"enabled": bool(enabled), "reason": reason},
                    )

        threading.Thread(
            target=_worker,
            args=(disc.base_url,),
            name="wield-privacy-lock-sync",
            daemon=True,
        ).start()

    def _on_panic_free_vram_requested(self) -> None:
        if self._closed:
            return
        with self._state_lock:
            disc = self._gateway_discovery
        if disc is None:
            return

        def _worker(base_url: str) -> None:
            try:
                with httpx.Client(trust_env=False, timeout=5.0) as client:
                    resp = client.post(f"{base_url}{GATEWAY_VRAM_PANIC_FREE_PATH}")
                if resp.status_code == 200:
                    payload = resp.json()
                    if isinstance(payload, dict) and isinstance(payload.get("status"), dict):
                        self._emit_if_alive(self.vram_status_received, payload["status"])
            except (httpx.HTTPError, ValueError, OSError):
                pass

        threading.Thread(
            target=_worker,
            args=(disc.base_url,),
            name="wield-panic-free-vram",
            daemon=True,
        ).start()

    # ------------------------------------------------------------------
    # Background L1 Gateway Bootstrap & Unified SSE Event Fan-Out
    # ------------------------------------------------------------------

    def _emit_if_alive(self, sig: Any, value: object) -> None:
        if not self._closed and not self._stop_event.is_set() and shiboken6.isValid(self):
            sig.emit(value)

    def start_gateway_bootstrap(self) -> None:
        """Non-blockingly boot/discover L1 Gateway on a background thread and subscribe to SSE."""
        with self._state_lock:
            if self._closed:
                return
            if self._gateway_thread is not None and self._gateway_thread.is_alive():
                return
            self._stop_event.clear()
            ctrl = self._subtitle_studio.controller
            if not ctrl.uses_injected_gateway:
                ctrl.set_external_sse_managed(True)
            self._main_dock.status_bar.set_gateway_status(
                False,
                port=self._gateway_coordinator.preferred_port,
                state="connecting",
            )
            thread = threading.Thread(
                target=self._gateway_worker_loop,
                name="wield-gateway-bootstrap-sse",
                daemon=True,
            )
            self._gateway_thread = thread
            thread.start()

    def _reconcile_privacy_lock_with_gateway(self, disc: GatewayDiscovery) -> None:
        with self._state_lock:
            desired_lock = self._privacy_lock_state
            user_toggled = self._user_toggled_privacy_lock
        try:
            with httpx.Client(trust_env=False, timeout=1.5) as client:
                resp = client.get(f"{disc.base_url}{GATEWAY_PRIVACY_LOCK_PATH}")
                gw_locked = bool(resp.json().get("enabled", False)) if resp.status_code == 200 else False
                if user_toggled:
                    if gw_locked != desired_lock:
                        client.post(
                            f"{disc.base_url}{GATEWAY_PRIVACY_LOCK_PATH}",
                            json={"enabled": desired_lock, "reason": "shell_user_toggle_sync"},
                        )
                elif desired_lock and not gw_locked:
                    client.post(
                        f"{disc.base_url}{GATEWAY_PRIVACY_LOCK_PATH}",
                        json={"enabled": True, "reason": "shell_fail_closed_sync"},
                    )
                elif gw_locked and not desired_lock:
                    # Fail-closed: adopt already-locked gateway state on shell & ModelHub.
                    self._emit_if_alive(
                        self.gateway_event_received,
                        GatewayEvent(
                            event_type=GatewayEventKind.PRIVACY_LOCK_CHANGED,
                            timestamp_utc="",
                            sequence=0,
                            payload=PrivacyLockChangedEvent(
                                timestamp_utc="",
                                enabled=True,
                                reason="gateway_fail_closed_sync",
                            ),
                        ),
                    )
        except (httpx.HTTPError, ValueError, OSError):
            pass

    def _fetch_initial_vram_status(self, disc: GatewayDiscovery) -> None:
        try:
            with httpx.Client(trust_env=False, timeout=1.5) as client:
                resp = client.get(f"{disc.base_url}{GATEWAY_VRAM_STATUS_PATH}")
            if resp.status_code == 200:
                payload = resp.json()
                if isinstance(payload, dict):
                    self._emit_if_alive(self.vram_status_received, payload)
        except (httpx.HTTPError, ValueError, OSError):
            pass

    def _gateway_worker_loop(self) -> None:
        with self._state_lock:
            initial_lock = self._privacy_lock_state
            models_dir = self._effective_paths.models
        try:
            disc = self._gateway_coordinator.ensure_running(
                privacy_lock=initial_lock,
                models_dir=models_dir,
            )
        except Exception as exc:
            logger.error("L1 gateway bootstrap failed: %s", exc)
            self._emit_if_alive(self.gateway_boot_failed, str(exc))
            return

        if self._stop_event.is_set() or self._closed:
            return

        with self._state_lock:
            self._gateway_discovery = disc

        self._reconcile_privacy_lock_with_gateway(disc)
        self._fetch_initial_vram_status(disc)
        self._emit_if_alive(self.gateway_connected, disc)

        # Stream L1 SSE events until shutdown (with clean reconnect backoff).
        stream_timeout = httpx.Timeout(connect=3.0, read=None, write=3.0, pool=3.0)
        while not self._stop_event.is_set() and not self._closed:
            headers: dict[str, str] = {"Accept": "text/event-stream"}
            if self._last_sse_sequence > 0:
                headers["Last-Event-ID"] = str(self._last_sse_sequence)

            sse_client = httpx.Client(
                base_url=disc.base_url,
                trust_env=False,
                timeout=stream_timeout,
            )
            with self._state_lock:
                if self._stop_event.is_set() or self._closed:
                    sse_client.close()
                    return
                self._active_sse_client = sse_client

            try:
                with sse_client.stream("GET", GATEWAY_EVENTS_PATH, headers=headers) as resp:
                    resp.raise_for_status()

                    def _bounded_lines() -> Any:
                        for line in resp.iter_lines():
                            if self._stop_event.is_set() or self._closed:
                                break
                            yield line

                    for event in parse_sse_lines(_bounded_lines()):
                        if self._stop_event.is_set() or self._closed:
                            break
                        if event.sequence > self._last_sse_sequence:
                            self._last_sse_sequence = event.sequence
                        if event.event_type in _ASR_EVENT_KINDS:
                            ctrl = self._subtitle_studio.controller
                            if not ctrl.uses_injected_gateway:
                                with self._state_lock:
                                    if event.sequence > self._last_forwarded_asr_seq:
                                        self._last_forwarded_asr_seq = event.sequence
                                ctrl.enqueue_gateway_event(event)
                            if event.event_type in _ASR_HIGH_FREQ_EVENT_KINDS:
                                continue
                        self._emit_if_alive(self.gateway_event_received, event)
            except Exception:
                if self._stop_event.is_set() or self._closed:
                    break
                time.sleep(0.5)
            finally:
                with self._state_lock:
                    if self._active_sse_client is sse_client:
                        self._active_sse_client = None
                with contextlib.suppress(Exception):
                    sse_client.close()

    def _on_gateway_connected(self, disc_obj: object) -> None:
        if self._closed or not isinstance(disc_obj, GatewayDiscovery):
            return
        logger.info("Connected to L1 gateway at %s (pid=%d)", disc_obj.base_url, disc_obj.pid)
        self._main_dock.status_bar.set_gateway_status(
            True,
            host=disc_obj.host,
            port=disc_obj.port,
        )
        self._bind_studio_gateway_url(disc_obj.base_url)
        self._llm_streaming_client.set_base_url(disc_obj.base_url)
        self._ai_workbench.set_gateway_base_url(disc_obj.base_url)
        self._settings_center.set_gateway_base_url(disc_obj.base_url)

    def _on_gateway_boot_failed(self, detail: str) -> None:
        if self._closed:
            return
        logger.error("L1 gateway unavailable: %s", detail)
        self._main_dock.status_bar.set_gateway_status(
            False,
            port=self._gateway_coordinator.preferred_port,
            state="error",
        )

    def _bind_studio_gateway_url(self, base_url: str) -> None:
        """Bind `SubtitleStudioController`'s HTTP ASR & LLM clients to the live gateway URL."""
        ctrl = self._subtitle_studio.controller
        if not ctrl.uses_injected_gateway:
            ctrl.set_external_sse_managed(True)
            existing = ctrl._gateway_client
            if not (isinstance(existing, HttpAsrGatewayClient) and existing.base_url == base_url.rstrip("/")):
                if existing is not None:
                    with contextlib.suppress(Exception):
                        existing.close()
                ctrl._gateway_client = HttpAsrGatewayClient(base_url=base_url)
        self._subtitle_studio.set_gateway_base_url(base_url)

    def _apply_vram_status_snapshot(self, payload_obj: object) -> None:
        if self._closed or not isinstance(payload_obj, dict):
            return
        telemetry = payload_obj.get("telemetry")
        if not isinstance(telemetry, dict):
            return

        # Support canonical `HardwareTelemetrySnapshot.to_dict()` keys AND legacy nested `global_vram`.
        gpu_available: bool | None = None
        if "dedicated_total_mb" in telemetry or "dedicated_used_mb" in telemetry:
            used_mb = int(float(telemetry.get("dedicated_used_mb", 0) or 0))
            total_mb = int(float(telemetry.get("dedicated_total_mb", 0) or 0))
            shared_mb = int(float(telemetry.get("shared_used_mb", 0) or 0))
            raw_avail = telemetry.get("available")
            if isinstance(raw_avail, bool):
                gpu_available = raw_avail
        else:
            global_vram = telemetry.get("global_vram")
            if not isinstance(global_vram, dict):
                return
            used_mb = int(float(global_vram.get("used_mib", 0.0) or 0.0))
            total_mb = int(float(global_vram.get("total_mib", 0.0) or 0.0))
            sysmem = telemetry.get("sysmem_alert")
            shared_mb = int(float(sysmem.get("shared_mib", 0.0) or 0.0)) if isinstance(sysmem, dict) else 0

        raw_util = telemetry.get("gpu_util_percent")
        gpu_util: int | None = None
        if raw_util is not None and not isinstance(raw_util, bool):
            with contextlib.suppress(TypeError, ValueError):
                gpu_util = max(0, min(100, int(float(raw_util))))

        gpu_name = str(telemetry.get("gpu_name", "") or "").strip()

        raw_slots = payload_obj.get("active_slots")
        if not isinstance(raw_slots, list):
            raw_slots = payload_obj.get("active_slot_ids")
        active_slots: list[str] = []
        raw_slot_objs = payload_obj.get("slots")
        if isinstance(raw_slot_objs, list) and raw_slot_objs:
            for item in raw_slot_objs:
                if not isinstance(item, dict):
                    continue
                label = str(item.get("model_id") or item.get("capability") or item.get("slot_id") or "").strip()
                if label:
                    active_slots.append(label)
        elif isinstance(raw_slots, list):
            active_slots = [str(s) for s in raw_slots if str(s).strip()]

        self._main_dock.status_bar.set_vram_usage(
            used_mb,
            total_mb,
            shared_used_mb=shared_mb,
            active_slots=active_slots,
            gpu_util_percent=gpu_util,
            gpu_name=gpu_name,
            gpu_available=gpu_available,
        )
        if not active_slots:
            self._main_dock.status_bar.set_active_model("空闲")

    def apply_gateway_event(self, event_obj: object) -> None:
        """Fan out a typed L1 `GatewayEvent` across `MainDockWindow`, `ModelHub`, and `SubtitleStudio`."""
        if self._closed or not isinstance(event_obj, GatewayEvent):
            return

        self._main_dock.apply_gateway_event(event_obj)
        self._model_hub.apply_gateway_event(event_obj)
        self._glossary_hub.apply_gateway_event(event_obj)
        self._ai_workbench.apply_gateway_event(event_obj)

        if isinstance(event_obj.payload, PrivacyLockChangedEvent):
            self._settings_center.set_privacy_lock(event_obj.payload.enabled)
            if bool(self._config.privacy_lock) != bool(event_obj.payload.enabled):
                self._persist_privacy_lock(event_obj.payload.enabled)

        if event_obj.event_type in _ASR_EVENT_KINDS:
            # Fallback for direct unit-test injection when SubtitleStudio's background event
            # consumer is not active, deduplicating by sequence so events are never double-handled.
            ctrl = self._subtitle_studio.controller
            if not ctrl.is_event_consumer_active:
                should_forward = False
                with self._state_lock:
                    if event_obj.sequence == 0 or event_obj.sequence > self._last_forwarded_asr_seq:
                        if event_obj.sequence > 0:
                            self._last_forwarded_asr_seq = event_obj.sequence
                        should_forward = True
                if should_forward:
                    ctrl.handle_gateway_event(event_obj)
            self._sync_status_bar_jobs_badge()

    # ------------------------------------------------------------------
    # Clean Teardown
    # ------------------------------------------------------------------

    def close_all(
        self,
        *,
        shutdown_gateway: bool = False,
        shutdown_owned_gateway: bool = False,
    ) -> None:
        """Persist pane visibility, stop `mpv`/SSE/downloads, checkpoint SQLite WAL, and close window.

        - `shutdown_gateway=True` (`--quit-for-update`): gracefully stops any live channel L1 Gateway
          so NSIS installers/uninstallers can write-unlock `pythonw.exe`.
        - `shutdown_owned_gateway=True` (explicit Tray Quit): gracefully stops only the L1 Gateway
          spawned by this L0 session, preventing post-quit `pythonw.exe` lockouts while preserving
          any externally started gateway daemon.
        """
        if self._closed:
            return
        self._closed = True
        self._stop_event.set()
        self._stop_resource_telemetry()
        if shiboken6.isValid(self._task_queue_refresh_timer):
            self._task_queue_refresh_timer.stop()
        if self._unsub_studio_asr_queue is not None:
            with contextlib.suppress(Exception):
                self._unsub_studio_asr_queue()
            self._unsub_studio_asr_queue = None
        if self._unsub_hub_queue is not None:
            with contextlib.suppress(Exception):
                self._unsub_hub_queue()
            self._unsub_hub_queue = None
        with contextlib.suppress(Exception):
            self._task_queue.close()

        self._persist_pane_visibility()

        with self._state_lock:
            sse_client = self._active_sse_client
            self._active_sse_client = None
            gw_thread = self._gateway_thread
            self._gateway_thread = None
            vram_thread = self._vram_poll_thread
            self._vram_poll_thread = None

        if sse_client is not None:
            with contextlib.suppress(Exception):
                sse_client.close()
        if gw_thread is not None and gw_thread.is_alive() and gw_thread is not threading.current_thread():
            gw_thread.join(timeout=2.0)
        if vram_thread is not None and vram_thread.is_alive() and vram_thread is not threading.current_thread():
            vram_thread.join(timeout=1.5)

        with contextlib.suppress(Exception):
            self._llm_streaming_client.close()
        with contextlib.suppress(Exception):
            self._ai_workbench.shutdown()
        if shiboken6.isValid(self._ai_workbench):
            with contextlib.suppress(Exception):
                self._ai_workbench.deleteLater()
        with contextlib.suppress(Exception):
            self._subtitle_studio.close()
        with contextlib.suppress(Exception):
            self._glossary_hub.shutdown()
        with contextlib.suppress(Exception):
            self._model_hub.shutdown()
        if shiboken6.isValid(self._main_dock):
            with contextlib.suppress(Exception):
                self._main_dock.force_close()
        with contextlib.suppress(Exception):
            self._chat_store.close(checkpoint=True)
        with contextlib.suppress(Exception):
            self._glossary_store.close(checkpoint=True)
        with contextlib.suppress(Exception):
            self._media_store.close(checkpoint=True)
        with contextlib.suppress(Exception):
            self._config_manager.stop_watching()

        if shutdown_gateway:
            with contextlib.suppress(Exception):
                self._gateway_coordinator.shutdown_discovered(timeout_s=3.0)
        elif shutdown_owned_gateway:
            with contextlib.suppress(Exception):
                self._gateway_coordinator.shutdown_owned(timeout_s=3.0)


__all__ = [
    "WieldDesktopShell",
    "compute_effective_paths",
    "resolve_install_app_root",
]
