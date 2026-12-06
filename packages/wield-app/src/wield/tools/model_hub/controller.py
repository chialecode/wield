"""Pure-Python controller for Wield's Model & Component Download Management Center (`model_hub`).

Kept strictly free of `PySide6` imports so asset inspection, resumable loopback downloads,
cancellation, SHA-256 verification, Offline Privacy Lock enforcement, and atomic `WieldConfig`
updates can be unit-tested on headless Linux CI without Qt GUI dependencies.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
import contextlib
from dataclasses import dataclass, replace
import os
from pathlib import Path
import threading
from typing import Literal
from urllib.parse import urlsplit

from wield.core.config import (
    AsrEngineName,
    ConfigManager,
    WieldConfig,
    config_path_for,
)
from wield.core.paths import WieldPaths
from wield.media.asset_catalog import (
    MANAGED_ASSETS,
    resolve_download_url,
    validate_http_url,
)
from wield.media.downloader import (
    DEFAULT_CHUNK_SIZE,
    AssetDownloadCancelledError,
    AssetDownloader,
    AssetDownloadError,
    OfflinePrivacyBlockedError,
    ReadOnlyAssetError,
    assert_url_allowed_by_privacy_lock,
    is_loopback_host,
)
from wield.sdk.events import (
    AssetDownloadCompletedEvent,
    AssetDownloadFailedEvent,
    AssetDownloadProgressEvent,
    GatewayEvent,
    PrivacyLockChangedEvent,
)
from wield.sdk.model_types import (
    AssetDownloadProgress,
    AssetInstallStatus,
    AssetKind,
    ManagedAssetSpec,
)

AssetCategory = Literal["all", "asr_model", "vad_model", "binary_tool", "component_env"]
StatusTone = Literal["ok", "warn", "err", "accent", "muted"]

ESSENTIAL_SUBTITLE_BUNDLE_IDS: tuple[str, ...] = (
    "ffmpeg-essentials",
    "mpv-win64",
    "silero-vad-v5",
    "sensevoice-small-int8",
    "asr-env-cpu",
)

CATEGORY_ENTRIES: tuple[tuple[AssetCategory, str], ...] = (
    ("all", "全部资产"),
    ("asr_model", "ASR 语音模型"),
    ("vad_model", "VAD 语音活动检测"),
    ("binary_tool", "独立工具 (FFmpeg / mpv)"),
    ("component_env", "隔离运行环境 (envs/asr-*)"),
)

PRIVACY_LOCK_BANNER_TEXT = "纯离线隐私锁已开启：已阻断所有外部模型与工具下载，仅可使用本地已安装资产或手动指定路径"

_TOOL_KEY_BY_ASSET_ID: dict[str, str] = {
    "ffmpeg-essentials": "ffmpeg",
    "mpv-win64": "mpv",
}

_STATUS_LABELS_ZH: dict[AssetInstallStatus, str] = {
    AssetInstallStatus.INSTALLED: "已就绪",
    AssetInstallStatus.NOT_INSTALLED: "未安装",
    AssetInstallStatus.DOWNLOADING: "下载中",
    AssetInstallStatus.VERIFYING: "校验中",
    AssetInstallStatus.CORRUPTED: "已损坏",
    AssetInstallStatus.CANCELLED: "已取消",
    AssetInstallStatus.ERROR: "失败",
}

_STATUS_GLYPHS: dict[AssetInstallStatus, str] = {
    AssetInstallStatus.INSTALLED: "●",
    AssetInstallStatus.NOT_INSTALLED: "○",
    AssetInstallStatus.DOWNLOADING: "↓",
    AssetInstallStatus.VERIFYING: "✓",
    AssetInstallStatus.CORRUPTED: "!",
    AssetInstallStatus.CANCELLED: "❚❚",
    AssetInstallStatus.ERROR: "×",
}

_STATUS_TONES: dict[AssetInstallStatus, StatusTone] = {
    AssetInstallStatus.INSTALLED: "ok",
    AssetInstallStatus.NOT_INSTALLED: "muted",
    AssetInstallStatus.DOWNLOADING: "accent",
    AssetInstallStatus.VERIFYING: "warn",
    AssetInstallStatus.CORRUPTED: "err",
    AssetInstallStatus.CANCELLED: "warn",
    AssetInstallStatus.ERROR: "err",
}


def format_bytes(num_bytes: int) -> str:
    """Format byte counts into clean human-readable strings (e.g. `158.1 MB`)."""
    size = max(0, int(num_bytes))
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024.0:.1f} KB"
    if size < 1024 * 1024 * 1024:
        mb = size / (1024.0 * 1024.0)
        return f"{mb:.0f} MB" if mb >= 100.0 else f"{mb:.1f} MB"
    return f"{size / (1024.0 * 1024.0 * 1024.0):.2f} GB"


def format_speed(speed_bps: float) -> str:
    """Format transfer throughput in bytes/sec into a concise monospace string."""
    rate = max(0.0, float(speed_bps))
    if rate <= 0.0:
        return "--"
    if rate < 1024.0:
        return f"{rate:.0f} B/s"
    if rate < 1024.0 * 1024.0:
        return f"{rate / 1024.0:.1f} KB/s"
    return f"{rate / (1024.0 * 1024.0):.1f} MB/s"


def status_label_zh(status: AssetInstallStatus) -> str:
    """Return the localized Chinese status label for `status`."""
    return _STATUS_LABELS_ZH.get(status, status.value)


def status_pill_text(status: AssetInstallStatus) -> str:
    """Return a non-color-only glyph + text status pill label."""
    glyph = _STATUS_GLYPHS.get(status, "○")
    return f"{glyph} {status_label_zh(status)}"


def status_semantic_tone(status: AssetInstallStatus) -> StatusTone:
    """Return semantic styling tone key for `status`."""
    return _STATUS_TONES.get(status, "muted")


def license_pill_text(spec: ManagedAssetSpec) -> str:
    """Return concise SPDX / isolation pill text for `spec`."""
    spdx = spec.license_spdx.strip()
    if not spdx:
        return "Upstream License"
    upper = spdx.upper()
    if spec.kind == AssetKind.BINARY_TOOL and "GPL" in upper:
        if "3.0" in upper:
            return "GPLv3 独立进程隔离"
        if "2.0" in upper:
            return "GPLv2+ 独立进程隔离"
        return f"{spdx} 独立进程隔离"
    return spdx


def _directory_disk_bytes(root: Path, *, max_entries: int = 50_000) -> int:
    """Compute disk usage under `root` safely without following symlinks."""
    if not root.exists():
        return 0
    if root.is_symlink():
        return 0
    if root.is_file():
        try:
            return max(0, int(root.stat().st_size))
        except OSError:
            return 0

    total = 0
    seen = 0
    stack: list[Path] = [root]
    while stack and seen < max_entries:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    seen += 1
                    if seen > max_entries:
                        break
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += max(0, int(entry.stat(follow_symlinks=False).st_size))
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _to_asr_engine_name(raw_engine: str) -> AsrEngineName:
    cleaned = raw_engine.strip().lower()
    if cleaned == "sensevoice":
        return "sensevoice"
    if cleaned == "paraformer":
        return "paraformer"
    if cleaned == "whisper":
        return "whisper"
    raise ValueError(f"Unsupported ASR engine {raw_engine!r}; expected sensevoice, paraformer, or whisper")


def _normalize_tool_key(asset_id_or_tool: str) -> str:
    cleaned = asset_id_or_tool.strip().lower()
    if cleaned in _TOOL_KEY_BY_ASSET_ID:
        return _TOOL_KEY_BY_ASSET_ID[cleaned]
    if cleaned in {"ffmpeg", "ffprobe", "mpv"}:
        return cleaned
    raise ValueError(f"Unsupported binary tool identifier: {asset_id_or_tool!r}")


@dataclass(frozen=True, slots=True)
class AssetItemState:
    """Point-in-time view model for a single managed asset card & inspector."""

    spec: ManagedAssetSpec
    progress: AssetDownloadProgress
    effective_url: str
    custom_url: str
    local_path: str
    has_partial: bool
    partial_bytes: int
    is_readonly: bool
    is_manual_override: bool
    is_deletable: bool
    is_default_asr: bool
    is_active_download: bool
    is_queued: bool
    is_blocked_by_privacy_lock: bool


@dataclass(frozen=True, slots=True)
class HubSummary:
    """Aggregate status summary rendered in the left sidebar cards."""

    ready_count: int
    total_count: int
    models_bytes: int
    bin_bytes: int
    envs_bytes: int
    disk_usage_bytes: int
    missing_essential_ids: tuple[str, ...]
    active_download_count: int
    bundle_running: bool
    privacy_lock: bool
    category_counts: dict[str, int]


@dataclass(slots=True)
class ModelHubListener:
    """Optional callback hooks registered by UI bridges or pure-Python observers."""

    on_progress: Callable[[AssetDownloadProgress], None] | None = None
    on_state_changed: Callable[[], None] | None = None
    on_asset_changed: Callable[[str], None] | None = None
    on_config_changed: Callable[[WieldConfig], None] | None = None
    on_privacy_lock_changed: Callable[[bool], None] | None = None
    on_error: Callable[[str, str], None] | None = None


class ModelHubController:
    """Thread-safe pure-Python orchestrator for Model Hub downloads, config, and inspection."""

    def __init__(
        self,
        paths: WieldPaths,
        *,
        config_manager: ConfigManager | None = None,
        downloader: AssetDownloader | None = None,
        catalog: Sequence[ManagedAssetSpec] | None = None,
        readonly_mounts: Sequence[Path] = (),
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        tar_executable: Path | str | None = None,
        uv_executable: Path | str | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._base_paths = paths
        self._config_manager = config_manager if config_manager is not None else ConfigManager(config_path_for(paths))
        self._config: WieldConfig = self._config_manager.load()
        self._chunk_size = max(1024, int(chunk_size))
        self._tar_executable = tar_executable
        self._uv_executable = uv_executable
        self._readonly_mounts: list[Path] = [Path(p).expanduser().resolve() for p in readonly_mounts]
        self._injected_downloader = downloader is not None

        if downloader is not None:
            self._catalog: tuple[ManagedAssetSpec, ...] = tuple(catalog) if catalog is not None else downloader.catalog
            self._effective_paths = downloader.paths
            self._downloader = downloader
            self._downloader.set_privacy_lock(self._config.privacy_lock)
            for mount in self._readonly_mounts:
                self._downloader.add_readonly_mount(mount)
        else:
            self._catalog = tuple(catalog) if catalog is not None else MANAGED_ASSETS
            self._effective_paths = self._compute_effective_paths(self._config)
            self._downloader = self._build_owned_downloader(self._effective_paths, self._config)

        self._specs_by_id: dict[str, ManagedAssetSpec] = {spec.asset_id: spec for spec in self._catalog}
        self._progress_by_id: dict[str, AssetDownloadProgress] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._worker_threads: dict[str, threading.Thread] = {}
        self._active_downloads: set[str] = set()
        self._queued_ids: list[str] = []
        self._bundle_cancel: threading.Event | None = None
        self._bundle_thread: threading.Thread | None = None
        self._listeners: list[ModelHubListener] = []

        self.refresh_all()

    # ------------------------------------------------------------------
    # Properties & Listener Subscription
    # ------------------------------------------------------------------

    @property
    def base_paths(self) -> WieldPaths:
        return self._base_paths

    @property
    def effective_paths(self) -> WieldPaths:
        with self._lock:
            return self._effective_paths

    @property
    def config_manager(self) -> ConfigManager:
        return self._config_manager

    @property
    def config(self) -> WieldConfig:
        with self._lock:
            return self._config.model_copy(deep=True)

    @property
    def downloader(self) -> AssetDownloader:
        with self._lock:
            return self._downloader

    @property
    def catalog(self) -> tuple[ManagedAssetSpec, ...]:
        return self._catalog

    @property
    def privacy_lock(self) -> bool:
        with self._lock:
            return bool(self._config.privacy_lock)

    def add_listener(self, listener: ModelHubListener) -> Callable[[], None]:
        with self._lock:
            self._listeners.append(listener)

        def _unsubscribe() -> None:
            self.remove_listener(listener)

        return _unsubscribe

    def remove_listener(self, listener: ModelHubListener) -> None:
        with self._lock:
            with contextlib.suppress(ValueError):
                self._listeners.remove(listener)

    def _snapshot_listeners(self) -> list[ModelHubListener]:
        with self._lock:
            return list(self._listeners)

    def _notify_progress(self, progress: AssetDownloadProgress) -> None:
        for listener in self._snapshot_listeners():
            if listener.on_progress is not None:
                listener.on_progress(progress)

    def _notify_state_changed(self) -> None:
        for listener in self._snapshot_listeners():
            if listener.on_state_changed is not None:
                listener.on_state_changed()

    def _notify_asset_changed(self, asset_id: str) -> None:
        for listener in self._snapshot_listeners():
            if listener.on_asset_changed is not None:
                listener.on_asset_changed(asset_id)

    def _notify_config_changed(self, cfg: WieldConfig) -> None:
        for listener in self._snapshot_listeners():
            if listener.on_config_changed is not None:
                listener.on_config_changed(cfg)

    def _notify_privacy_lock_changed(self, enabled: bool) -> None:
        for listener in self._snapshot_listeners():
            if listener.on_privacy_lock_changed is not None:
                listener.on_privacy_lock_changed(enabled)

    def _notify_error(self, asset_id: str, message: str) -> None:
        for listener in self._snapshot_listeners():
            if listener.on_error is not None:
                listener.on_error(asset_id, message)

    # ------------------------------------------------------------------
    # Downloader & Effective Path Sync
    # ------------------------------------------------------------------

    def _compute_effective_paths(self, cfg: WieldConfig) -> WieldPaths:
        raw_models = cfg.models_dir.strip()
        if raw_models:
            return replace(self._base_paths, models=Path(raw_models).expanduser().resolve())
        return self._base_paths

    def _build_owned_downloader(self, paths: WieldPaths, cfg: WieldConfig) -> AssetDownloader:
        return AssetDownloader(
            paths,
            privacy_lock=cfg.privacy_lock,
            custom_download_urls=cfg.custom_download_urls,
            custom_hf_endpoint=cfg.custom_hf_endpoint,
            tool_paths=cfg.tool_paths,
            readonly_mounts=self._readonly_mounts,
            catalog=self._catalog,
            trust_env=False,
        )

    def _sync_downloader_with_config(self, cfg: WieldConfig, *, rebuild_for_paths: bool = False) -> None:
        new_paths = self._compute_effective_paths(cfg)
        paths_changed = new_paths.models != self._effective_paths.models
        self._effective_paths = new_paths

        if not self._injected_downloader or rebuild_for_paths or paths_changed:
            self._downloader = self._build_owned_downloader(self._effective_paths, cfg)
            self._injected_downloader = False
            return

        self._downloader.set_privacy_lock(cfg.privacy_lock)
        for tool_key in ("ffmpeg", "ffprobe", "mpv"):
            self._downloader.set_manual_tool_path(tool_key, cfg.tool_paths.get(tool_key))

    def add_readonly_mount(self, path: Path) -> None:
        resolved = path.expanduser().resolve()
        with self._lock:
            if resolved not in self._readonly_mounts:
                self._readonly_mounts.append(resolved)
            self._downloader.add_readonly_mount(resolved)
        self.refresh_all()

    # ------------------------------------------------------------------
    # Inspection & View Models
    # ------------------------------------------------------------------

    def _resolve_url_locked(self, spec: ManagedAssetSpec) -> str:
        try:
            return resolve_download_url(
                spec,
                custom_download_urls=self._config.custom_download_urls,
                hf_endpoint=self._config.custom_hf_endpoint,
            )
        except ValueError:
            return spec.official_url

    def _is_url_blocked_locked(self, url: str) -> bool:
        if not self._config.privacy_lock:
            return False
        host = urlsplit(url).hostname or ""
        return not is_loopback_host(host)

    def _build_item_state_locked(self, spec: ManagedAssetSpec) -> AssetItemState:
        progress = self._progress_by_id.get(spec.asset_id)
        if progress is None:
            progress = self._downloader.inspect_asset(spec)
            self._progress_by_id[spec.asset_id] = progress

        effective_url = self._resolve_url_locked(spec)
        custom_url = self._config.custom_download_urls.get(spec.asset_id, "").strip()
        target_path = self._downloader.target_path_for(spec)
        part_path = self._downloader.part_path_for(spec)
        partial_bytes = part_path.stat().st_size if part_path.is_file() else 0
        has_partial = partial_bytes > 0 and progress.status != AssetInstallStatus.INSTALLED

        manual_override = False
        if spec.kind == AssetKind.BINARY_TOOL:
            tool_key = spec.engine.strip().lower()
            manual_override = bool(self._config.tool_paths.get(tool_key, "").strip()) or (
                self._downloader.get_manual_tool_path(tool_key) is not None
            )

        local_path_str = progress.local_path or str(target_path)
        local_path_obj = Path(local_path_str)
        is_readonly = self._downloader.is_readonly_path(target_path) or self._downloader.is_readonly_path(
            local_path_obj
        )
        managed_exists = target_path.exists() or part_path.is_file()
        is_active = progress.status in (AssetInstallStatus.DOWNLOADING, AssetInstallStatus.VERIFYING)
        is_deletable = (
            not is_readonly and not is_active and managed_exists and not (manual_override and not managed_exists)
        )
        is_default_asr = spec.kind == AssetKind.ASR_MODEL and self._config.asr.default_model_id.strip() == spec.asset_id

        return AssetItemState(
            spec=spec,
            progress=progress,
            effective_url=effective_url,
            custom_url=custom_url,
            local_path=local_path_str,
            has_partial=has_partial,
            partial_bytes=partial_bytes,
            is_readonly=is_readonly,
            is_manual_override=manual_override,
            is_deletable=is_deletable,
            is_default_asr=is_default_asr,
            is_active_download=is_active,
            is_queued=spec.asset_id in self._queued_ids,
            is_blocked_by_privacy_lock=self._is_url_blocked_locked(effective_url),
        )

    def refresh_all(self, *, verify_integrity: bool = False) -> dict[str, AssetItemState]:
        """Re-inspect all managed assets from disk without overwriting active transfers."""
        with self._lock:
            for spec in self._catalog:
                current = self._progress_by_id.get(spec.asset_id)
                if current is not None and current.status in (
                    AssetInstallStatus.DOWNLOADING,
                    AssetInstallStatus.VERIFYING,
                ):
                    continue
                inspected = self._downloader.inspect_asset(spec, verify_integrity=verify_integrity)
                # Preserve explicit CANCELLED or ERROR detail if still uninstalled on disk.
                if (
                    current is not None
                    and inspected.status == AssetInstallStatus.NOT_INSTALLED
                    and current.status in (AssetInstallStatus.CANCELLED, AssetInstallStatus.ERROR)
                ):
                    self._progress_by_id[spec.asset_id] = AssetDownloadProgress(
                        asset_id=spec.asset_id,
                        status=current.status,
                        downloaded_bytes=inspected.downloaded_bytes,
                        total_bytes=inspected.total_bytes,
                        speed_bps=0.0,
                        message=current.message,
                        local_path=inspected.local_path,
                    )
                else:
                    self._progress_by_id[spec.asset_id] = inspected
            states = {spec.asset_id: self._build_item_state_locked(spec) for spec in self._catalog}
        self._notify_state_changed()
        return states

    def get_state(self, asset_id: str) -> AssetItemState:
        with self._lock:
            spec = self._specs_by_id[asset_id]
            return self._build_item_state_locked(spec)

    def list_states(self, category: AssetCategory = "all") -> list[AssetItemState]:
        with self._lock:
            result: list[AssetItemState] = []
            for spec in self._catalog:
                if category != "all" and spec.kind.value != category:
                    continue
                result.append(self._build_item_state_locked(spec))
            return result

    def summary(self) -> HubSummary:
        with self._lock:
            states = [self._build_item_state_locked(spec) for spec in self._catalog]
            by_id = {st.spec.asset_id: st for st in states}
            ready_count = sum(1 for st in states if st.progress.status == AssetInstallStatus.INSTALLED)
            active_count = sum(1 for st in states if st.is_active_download)
            missing_essential = tuple(
                aid
                for aid in ESSENTIAL_SUBTITLE_BUNDLE_IDS
                if aid in by_id and by_id[aid].progress.status != AssetInstallStatus.INSTALLED
            )
            counts: dict[str, int] = {"all": len(states)}
            for kind in AssetKind:
                counts[kind.value] = sum(1 for st in states if st.spec.kind == kind)

            models_path = self._effective_paths.models.resolve()
            bin_path = self._effective_paths.bin.resolve()
            envs_path = self._effective_paths.envs.resolve()
            models_bytes = _directory_disk_bytes(models_path)
            bin_bytes = 0 if bin_path == models_path else _directory_disk_bytes(bin_path)
            envs_bytes = 0 if envs_path in {models_path, bin_path} else _directory_disk_bytes(envs_path)
            bundle_running = self._bundle_thread is not None and self._bundle_thread.is_alive()
            privacy_lock = bool(self._config.privacy_lock)

        return HubSummary(
            ready_count=ready_count,
            total_count=len(states),
            models_bytes=models_bytes,
            bin_bytes=bin_bytes,
            envs_bytes=envs_bytes,
            disk_usage_bytes=models_bytes + bin_bytes,
            missing_essential_ids=missing_essential,
            active_download_count=active_count,
            bundle_running=bundle_running,
            privacy_lock=privacy_lock,
            category_counts=counts,
        )

    def resolved_open_directory(self, asset_id: str) -> Path:
        """Return the directory that `打开目录` should reveal for `asset_id`."""
        state = self.get_state(asset_id)
        candidate = Path(state.local_path)
        if candidate.is_dir():
            return candidate
        if candidate.is_file():
            return candidate.parent
        target = self._downloader.target_path_for(asset_id)
        if target.is_dir():
            return target
        return target.parent

    # ------------------------------------------------------------------
    # Download, Cancel, Resume & Essential Bundle Queue
    # ------------------------------------------------------------------

    def _run_single_download(
        self,
        asset_id: str,
        *,
        cancel_event: threading.Event,
        allow_unverified: bool = False,
        expected_sha256: str | None = None,
    ) -> AssetDownloadProgress:
        with self._lock:
            spec = self._specs_by_id[asset_id]
            url = self._resolve_url_locked(spec)
            privacy_lock = bool(self._config.privacy_lock)
            downloader = self._downloader

        try:
            assert_url_allowed_by_privacy_lock(url, privacy_lock=privacy_lock)
        except OfflinePrivacyBlockedError as exc:
            blocked = AssetDownloadProgress(
                asset_id=asset_id,
                status=AssetInstallStatus.ERROR,
                total_bytes=spec.size_bytes,
                message=PRIVACY_LOCK_BANNER_TEXT,
                local_path=str(downloader.target_path_for(spec)),
            )
            with self._lock:
                self._progress_by_id[asset_id] = blocked
            self._notify_progress(blocked)
            self._notify_error(asset_id, str(exc))
            self._notify_state_changed()
            raise

        high_water_bytes = 0

        def _on_progress(raw: AssetDownloadProgress) -> None:
            nonlocal high_water_bytes
            if raw.status == AssetInstallStatus.DOWNLOADING:
                # Guarantee monotonic progress within a transfer session.
                if raw.downloaded_bytes >= high_water_bytes:
                    high_water_bytes = raw.downloaded_bytes
                effective_downloaded = max(high_water_bytes, raw.downloaded_bytes)
                effective_total = max(raw.total_bytes, effective_downloaded) if raw.total_bytes > 0 else 0
                normalized = AssetDownloadProgress(
                    asset_id=raw.asset_id,
                    status=raw.status,
                    downloaded_bytes=effective_downloaded,
                    total_bytes=effective_total,
                    speed_bps=raw.speed_bps,
                    message=raw.message,
                    local_path=raw.local_path,
                )
            else:
                normalized = raw
            with self._lock:
                self._progress_by_id[asset_id] = normalized
            self._notify_progress(normalized)

        try:
            final_progress = downloader.download_asset(
                spec,
                url_override=url,
                expected_sha256=expected_sha256,
                allow_unverified=allow_unverified,
                progress_callback=_on_progress,
                cancel_event=cancel_event,
                privacy_lock=None,
                chunk_size=self._chunk_size,
                tar_executable=self._tar_executable,
                uv_executable=self._uv_executable,
            )
        except AssetDownloadCancelledError:
            part_path = downloader.part_path_for(spec)
            part_size = part_path.stat().st_size if part_path.is_file() else 0
            with self._lock:
                blocked_now = self._is_url_blocked_locked(url)
            if blocked_now:
                cancel_msg = "纯离线隐私锁已开启，已中止外部下载"
            elif part_size > 0:
                cancel_msg = "已取消下载（已保留 .wield.part 断点）"
            else:
                cancel_msg = "已取消下载"
            cancelled = AssetDownloadProgress(
                asset_id=asset_id,
                status=AssetInstallStatus.CANCELLED,
                downloaded_bytes=part_size,
                total_bytes=spec.size_bytes,
                speed_bps=0.0,
                message=cancel_msg,
                local_path=str(downloader.target_path_for(spec)),
            )
            with self._lock:
                self._progress_by_id[asset_id] = cancelled
            self._notify_progress(cancelled)
            self._notify_state_changed()
            raise
        except AssetDownloadError as exc:
            with self._lock:
                latest = self._progress_by_id.get(asset_id)
                if latest is None or latest.status not in (
                    AssetInstallStatus.CORRUPTED,
                    AssetInstallStatus.ERROR,
                ):
                    latest = AssetDownloadProgress(
                        asset_id=asset_id,
                        status=AssetInstallStatus.ERROR,
                        total_bytes=spec.size_bytes,
                        message=str(exc),
                        local_path=str(downloader.target_path_for(spec)),
                    )
                    self._progress_by_id[asset_id] = latest
            self._notify_error(asset_id, str(exc))
            self._notify_state_changed()
            raise
        except Exception as exc:
            failed = AssetDownloadProgress(
                asset_id=asset_id,
                status=AssetInstallStatus.ERROR,
                total_bytes=spec.size_bytes,
                message=str(exc),
                local_path=str(downloader.target_path_for(spec)),
            )
            with self._lock:
                self._progress_by_id[asset_id] = failed
            self._notify_progress(failed)
            self._notify_error(asset_id, str(exc))
            self._notify_state_changed()
            raise

        with self._lock:
            self._progress_by_id[asset_id] = final_progress
        self._notify_asset_changed(asset_id)
        self._notify_state_changed()
        return final_progress

    def download_asset_sync(
        self,
        asset_id: str,
        *,
        cancel_event: threading.Event | None = None,
        allow_unverified: bool = False,
        expected_sha256: str | None = None,
    ) -> AssetDownloadProgress:
        """Synchronously download, verify, and install `asset_id` (primarily for tests & bundle worker)."""
        token = cancel_event if cancel_event is not None else threading.Event()
        with self._lock:
            self._active_downloads.add(asset_id)
            self._cancel_events[asset_id] = token
        try:
            return self._run_single_download(
                asset_id,
                cancel_event=token,
                allow_unverified=allow_unverified,
                expected_sha256=expected_sha256,
            )
        finally:
            with self._lock:
                self._active_downloads.discard(asset_id)
                if self._cancel_events.get(asset_id) is token:
                    self._cancel_events.pop(asset_id, None)

    def start_download(
        self,
        asset_id: str,
        *,
        allow_unverified: bool = False,
        expected_sha256: str | None = None,
    ) -> bool:
        """Start a non-blocking background download thread for `asset_id`."""
        blocked: AssetDownloadProgress | None = None
        with self._lock:
            spec = self._specs_by_id[asset_id]
            existing = self._worker_threads.get(asset_id)
            if asset_id in self._active_downloads or (existing is not None and existing.is_alive()):
                return False

            url = self._resolve_url_locked(spec)
            if self._is_url_blocked_locked(url):
                blocked = AssetDownloadProgress(
                    asset_id=asset_id,
                    status=AssetInstallStatus.ERROR,
                    total_bytes=spec.size_bytes,
                    message=PRIVACY_LOCK_BANNER_TEXT,
                    local_path=str(self._downloader.target_path_for(spec)),
                )
                self._progress_by_id[asset_id] = blocked

        if blocked is not None:
            self._notify_progress(blocked)
            self._notify_error(asset_id, PRIVACY_LOCK_BANNER_TEXT)
            self._notify_state_changed()
            return False

        cancel_event = threading.Event()
        part_path = self._downloader.part_path_for(spec)
        initial_bytes = part_path.stat().st_size if part_path.is_file() else 0
        starting = AssetDownloadProgress(
            asset_id=asset_id,
            status=AssetInstallStatus.DOWNLOADING,
            downloaded_bytes=initial_bytes,
            total_bytes=spec.size_bytes,
            speed_bps=0.0,
            message="正在准备下载...",
            local_path=str(self._downloader.target_path_for(spec)),
        )

        def _worker() -> None:
            try:
                self._run_single_download(
                    asset_id,
                    cancel_event=cancel_event,
                    allow_unverified=allow_unverified,
                    expected_sha256=expected_sha256,
                )
            except Exception:
                # Error / cancel state has already been recorded and notified.
                pass
            finally:
                with self._lock:
                    self._active_downloads.discard(asset_id)
                    if self._cancel_events.get(asset_id) is cancel_event:
                        self._cancel_events.pop(asset_id, None)
                    if self._worker_threads.get(asset_id) is thread:
                        self._worker_threads.pop(asset_id, None)

        thread = threading.Thread(
            target=_worker,
            name=f"wield-asset-dl-{asset_id}",
            daemon=True,
        )
        with self._lock:
            self._active_downloads.add(asset_id)
            self._cancel_events[asset_id] = cancel_event
            self._worker_threads[asset_id] = thread
            self._progress_by_id[asset_id] = starting
        self._notify_progress(starting)
        self._notify_state_changed()
        thread.start()
        return True

    def cancel_download(self, asset_id: str) -> bool:
        """Request cancellation for an active download, preserving `.wield.part` for resume."""
        cancelled = False
        with self._lock:
            ev = self._cancel_events.get(asset_id)
            if ev is not None:
                ev.set()
                cancelled = True
            if asset_id in self._queued_ids:
                self._queued_ids.remove(asset_id)
                cancelled = True
        if cancelled:
            self._notify_state_changed()
        return cancelled

    def start_essential_bundle(
        self,
        *,
        allow_unverified: bool = False,
    ) -> list[str]:
        """Sequentially queue and install missing required Subtitle Studio components."""
        with self._lock:
            if self._bundle_thread is not None and self._bundle_thread.is_alive():
                return list(self._queued_ids)

            missing: list[str] = []
            for aid in ESSENTIAL_SUBTITLE_BUNDLE_IDS:
                if aid not in self._specs_by_id:
                    continue
                existing_worker = self._worker_threads.get(aid)
                if aid in self._active_downloads or (existing_worker is not None and existing_worker.is_alive()):
                    continue
                st = self._build_item_state_locked(self._specs_by_id[aid])
                if st.progress.status != AssetInstallStatus.INSTALLED:
                    missing.append(aid)

            if not missing:
                return []

            # Block upfront if any queued asset requires external network while Privacy Lock is active.
            for aid in missing:
                url = self._resolve_url_locked(self._specs_by_id[aid])
                if self._is_url_blocked_locked(url):
                    blocked_id = aid
                    break
            else:
                blocked_id = None

        if blocked_id is not None:
            self._notify_error(blocked_id, PRIVACY_LOCK_BANNER_TEXT)
            self._notify_state_changed()
            return []

        bundle_cancel = threading.Event()

        def _bundle_worker() -> None:
            try:
                for aid in list(missing):
                    item_cancel = threading.Event()
                    with self._lock:
                        if bundle_cancel.is_set():
                            break
                        existing_worker = self._worker_threads.get(aid)
                        if aid in self._active_downloads or (
                            existing_worker is not None and existing_worker.is_alive()
                        ):
                            if aid in self._queued_ids:
                                self._queued_ids.remove(aid)
                            continue
                        cur_state = self._build_item_state_locked(self._specs_by_id[aid])
                        if cur_state.progress.status == AssetInstallStatus.INSTALLED:
                            if aid in self._queued_ids:
                                self._queued_ids.remove(aid)
                            continue
                        self._active_downloads.add(aid)
                        self._cancel_events[aid] = item_cancel
                    try:
                        self._run_single_download(
                            aid,
                            cancel_event=item_cancel,
                            allow_unverified=allow_unverified,
                        )
                    except AssetDownloadCancelledError:
                        break
                    except Exception:
                        continue
                    finally:
                        with self._lock:
                            self._active_downloads.discard(aid)
                            if self._cancel_events.get(aid) is item_cancel:
                                self._cancel_events.pop(aid, None)
                            if aid in self._queued_ids:
                                self._queued_ids.remove(aid)
            finally:
                with self._lock:
                    self._queued_ids.clear()
                    if self._bundle_cancel is bundle_cancel:
                        self._bundle_cancel = None
                    if self._bundle_thread is thread:
                        self._bundle_thread = None
                self._notify_state_changed()

        thread = threading.Thread(
            target=_bundle_worker,
            name="wield-asset-bundle-queue",
            daemon=True,
        )
        with self._lock:
            self._bundle_cancel = bundle_cancel
            self._bundle_thread = thread
            self._queued_ids = list(missing)
        self._notify_state_changed()
        thread.start()
        return list(missing)

    def cancel_bundle(self) -> None:
        """Cancel the sequential essential bundle queue and its currently active download."""
        with self._lock:
            if self._bundle_cancel is not None:
                self._bundle_cancel.set()
            for aid in list(self._queued_ids):
                ev = self._cancel_events.get(aid)
                if ev is not None:
                    ev.set()
            self._queued_ids.clear()
        self._notify_state_changed()

    def cancel_all(self) -> None:
        """Cancel all active single downloads and any running bundle queue."""
        with self._lock:
            if self._bundle_cancel is not None:
                self._bundle_cancel.set()
            for ev in self._cancel_events.values():
                ev.set()
            self._queued_ids.clear()
        self._notify_state_changed()

    def wait_for_idle(self, timeout: float = 5.0) -> bool:
        """Wait for all background download/bundle threads to finish (for tests & clean exit)."""
        with self._lock:
            threads = list(self._worker_threads.values())
            if self._bundle_thread is not None:
                threads.append(self._bundle_thread)
        for thread in threads:
            if thread.is_alive():
                thread.join(timeout=timeout)
        return all(not t.is_alive() for t in threads)

    # ------------------------------------------------------------------
    # Config Mutations & Asset Actions
    # ------------------------------------------------------------------

    def set_privacy_lock(self, enabled: bool, *, persist: bool = False) -> None:
        flag = bool(enabled)
        with self._lock:
            if persist:

                def _apply(cfg: WieldConfig) -> WieldConfig:
                    cfg.privacy_lock = flag
                    return cfg

                updated = self._config_manager.update(_apply)
                self._config = updated
            else:
                self._config = self._config.model_copy(update={"privacy_lock": flag})
            self._downloader.set_privacy_lock(flag)

            if flag:
                # Immediately cancel any active non-loopback transfers (Hard Redline #5),
                # while keeping strictly loopback transfers unaffected.
                for aid, ev in list(self._cancel_events.items()):
                    spec = self._specs_by_id.get(aid)
                    if spec is None:
                        continue
                    if self._is_url_blocked_locked(self._resolve_url_locked(spec)):
                        ev.set()
                # Abort any running bundle queue containing non-loopback items.
                if self._bundle_cancel is not None and any(
                    aid in self._specs_by_id
                    and self._is_url_blocked_locked(self._resolve_url_locked(self._specs_by_id[aid]))
                    for aid in self._queued_ids
                ):
                    self._bundle_cancel.set()
                    self._queued_ids.clear()
        self._notify_privacy_lock_changed(flag)
        self._notify_state_changed()

    def set_default_asr_model(self, asset_id: str) -> WieldConfig:
        """Persist `asset_id` as `WieldConfig.asr.default_model_id` and update `default_engine`."""
        with self._lock:
            spec = self._specs_by_id[asset_id]
            if spec.kind != AssetKind.ASR_MODEL:
                raise ValueError(f"Asset {asset_id!r} is not an ASR model (kind={spec.kind.value})")
            engine_name = _to_asr_engine_name(spec.engine)

            def _apply(cfg: WieldConfig) -> WieldConfig:
                cfg.asr.default_model_id = spec.asset_id
                cfg.asr.default_engine = engine_name
                return cfg

            updated = self._config_manager.update(_apply)
            self._config = updated

        self._notify_config_changed(updated)
        self._notify_asset_changed(asset_id)
        self._notify_state_changed()
        return updated

    def set_manual_tool_path(self, asset_id_or_tool: str, path: str | Path | None) -> WieldConfig:
        """Save or clear a user-supplied binary path (`ffmpeg`, `ffprobe`, `mpv`) in `WieldConfig`."""
        tool_key = _normalize_tool_key(asset_id_or_tool)
        cleaned = str(path).strip() if path is not None else ""

        with self._lock:

            def _apply(cfg: WieldConfig) -> WieldConfig:
                next_paths = dict(cfg.tool_paths)
                if cleaned:
                    next_paths[tool_key] = cleaned
                else:
                    next_paths.pop(tool_key, None)
                cfg.tool_paths = next_paths
                return cfg

            updated = self._config_manager.update(_apply)
            self._config = updated
            self._downloader.set_manual_tool_path(tool_key, cleaned or None)
            # Re-inspect affected binary tool assets immediately.
            affected_ids: list[str] = []
            for spec in self._catalog:
                if spec.kind == AssetKind.BINARY_TOOL and spec.engine.strip().lower() == tool_key:
                    self._progress_by_id[spec.asset_id] = self._downloader.inspect_asset(spec)
                    affected_ids.append(spec.asset_id)

        self._notify_config_changed(updated)
        for aid in affected_ids:
            self._notify_asset_changed(aid)
        self._notify_state_changed()
        return updated

    def set_custom_download_url(self, asset_id: str, url: str) -> WieldConfig:
        """Save or clear a per-asset download URL override (blank = official source, DEC-019)."""
        cleaned = url.strip()
        validated = validate_http_url(cleaned) if cleaned else ""

        with self._lock:
            if asset_id not in self._specs_by_id:
                raise KeyError(f"Unknown asset_id: {asset_id!r}")

            def _apply(cfg: WieldConfig) -> WieldConfig:
                next_urls = dict(cfg.custom_download_urls)
                if validated:
                    next_urls[asset_id] = validated
                else:
                    next_urls.pop(asset_id, None)
                cfg.custom_download_urls = next_urls
                return cfg

            updated = self._config_manager.update(_apply)
            self._config = updated
            self._sync_downloader_with_config(updated)

        self._notify_config_changed(updated)
        self._notify_asset_changed(asset_id)
        self._notify_state_changed()
        return updated

    def set_custom_hf_endpoint(self, endpoint_url: str) -> WieldConfig:
        """Save or clear user-supplied `HF_ENDPOINT` override (blank = official huggingface.co)."""
        cleaned = endpoint_url.strip().rstrip("/")
        validated = validate_http_url(cleaned) if cleaned else ""

        with self._lock:

            def _apply(cfg: WieldConfig) -> WieldConfig:
                cfg.custom_hf_endpoint = validated
                return cfg

            updated = self._config_manager.update(_apply)
            self._config = updated
            self._sync_downloader_with_config(updated)

        self._notify_config_changed(updated)
        self._notify_state_changed()
        return updated

    def set_models_dir(self, directory: str | Path) -> WieldConfig:
        """Update `<WIELD_MODELS_DIR>` override in `WieldConfig.models_dir` and re-inspect."""
        raw = str(directory).strip()
        normalized = str(Path(raw).expanduser().resolve()) if raw else ""

        with self._lock:

            def _apply(cfg: WieldConfig) -> WieldConfig:
                cfg.models_dir = normalized
                return cfg

            updated = self._config_manager.update(_apply)
            self._config = updated
            self._sync_downloader_with_config(updated, rebuild_for_paths=True)
            if normalized:
                self._effective_paths.models.mkdir(parents=True, exist_ok=True)
            self._progress_by_id.clear()

        self._notify_config_changed(updated)
        self.refresh_all()
        return updated

    def delete_asset(self, asset_id: str) -> bool:
        """Delete a Wield-managed asset; strictly refuses active downloads & read-only paths."""
        with self._lock:
            spec = self._specs_by_id[asset_id]
            state = self._build_item_state_locked(spec)
            if state.is_active_download:
                raise AssetDownloadError(f"Cannot delete {asset_id!r} while download is active; cancel first.")
            if state.is_readonly:
                raise ReadOnlyAssetError(f"Refusing to delete read-only external asset: {state.local_path}")
            removed = self._downloader.delete_asset(spec)
            self._progress_by_id[asset_id] = self._downloader.inspect_asset(spec)

        if removed:
            self._notify_asset_changed(asset_id)
        self._notify_state_changed()
        return removed

    def reload_config(self) -> WieldConfig:
        """Reload `config.toml` from disk and resynchronize downloader & asset states."""
        with self._lock:
            loaded = self._config_manager.load()
            self._config = loaded
            self._sync_downloader_with_config(loaded)
        self._notify_config_changed(loaded)
        self._notify_privacy_lock_changed(loaded.privacy_lock)
        self.refresh_all()
        return loaded

    def apply_gateway_event(self, event: GatewayEvent) -> None:
        """Ingest L1 gateway SSE events (`privacy.lock_changed`, `asset.download.*`)."""
        payload = event.payload
        if isinstance(payload, PrivacyLockChangedEvent):
            self.set_privacy_lock(payload.enabled, persist=False)
            return

        if isinstance(payload, AssetDownloadProgressEvent):
            prog = payload.progress
            if prog.asset_id in self._specs_by_id:
                with self._lock:
                    self._progress_by_id[prog.asset_id] = prog
                self._notify_progress(prog)
                self._notify_state_changed()
            return

        if isinstance(payload, AssetDownloadCompletedEvent):
            if payload.asset_id in self._specs_by_id:
                done = AssetDownloadProgress(
                    asset_id=payload.asset_id,
                    status=AssetInstallStatus.INSTALLED,
                    downloaded_bytes=payload.size_bytes,
                    total_bytes=payload.size_bytes,
                    speed_bps=0.0,
                    message="已就绪",
                    local_path=payload.local_path,
                )
                with self._lock:
                    self._progress_by_id[payload.asset_id] = done
                self._notify_progress(done)
                self._notify_asset_changed(payload.asset_id)
                self._notify_state_changed()
            return

        if isinstance(payload, AssetDownloadFailedEvent):
            if payload.asset_id in self._specs_by_id:
                status = AssetInstallStatus.CANCELLED if payload.cancelled else AssetInstallStatus.ERROR
                failed = AssetDownloadProgress(
                    asset_id=payload.asset_id,
                    status=status,
                    message=payload.error_message,
                )
                with self._lock:
                    self._progress_by_id[payload.asset_id] = failed
                self._notify_progress(failed)
                if not payload.cancelled:
                    self._notify_error(payload.asset_id, payload.error_message)
                self._notify_state_changed()


__all__ = [
    "AssetCategory",
    "AssetItemState",
    "CATEGORY_ENTRIES",
    "ESSENTIAL_SUBTITLE_BUNDLE_IDS",
    "HubSummary",
    "ModelHubController",
    "ModelHubListener",
    "PRIVACY_LOCK_BANNER_TEXT",
    "StatusTone",
    "format_bytes",
    "format_speed",
    "license_pill_text",
    "status_label_zh",
    "status_pill_text",
    "status_semantic_tone",
]
