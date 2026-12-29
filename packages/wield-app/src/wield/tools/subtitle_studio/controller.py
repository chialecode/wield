"""Pure-Python Subtitle Studio controller, L1 ASR HTTP/SSE client, and formatting helpers.

Strictly free of `PySide6` imports so all media library orchestration, playback state sync,
serial batch ASR queueing, SSE streaming ingestion, cross-file FTS5 search jump, dependency
readiness checks, and SRT/TXT export logic run and test cleanly on headless Linux CI without
`libEGL.so.1` or GUI toolkits.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import deque
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
import contextlib
from dataclasses import dataclass, replace
from datetime import UTC, datetime
import json
import logging
import os
from pathlib import Path
import queue
import shutil
import sys
import threading
import time
from typing import Literal, Protocol, runtime_checkable
import uuid

import httpx

from wield.core.config import ConfigManager, LibraryViewMode, LlmConfig, LlmProviderEntry, WieldConfig
from wield.core.glossary_store import GlossaryStore, resolve_glossary_store_db_path
from wield.core.media_store import (
    DEFAULT_MEDIA_EXTENSIONS,
    CachedTranscriptEntry,
    LibraryRoot,
    MediaSortField,
    MediaStore,
    ScannedMediaRecord,
    ScanResult,
    SubtitleCacheSummary,
    find_segment_in_list,
)
from wield.core.paths import WieldPaths, atomic_write_text
from wield.core.subtitle_export import export_subtitles_variant
from wield.core.subtitle_translator import (
    HttpLlmGatewayClient,
    LlmGatewayClient,
    LlmGatewayError,
    OfflinePrivacyLockError,
    SubtitleTranslator,
    TranslationOptions,
    TranslationStateSnapshot,
)
from wield.media.asset_catalog import (
    MANAGED_ASSETS,
    make_custom_hf_asset_spec,
    resolve_asset_target_path,
    sanitize_hf_repo_slug,
    validate_asr_model_dir,
)
from wield.media.downloader import AssetDownloader
from wield.media.mpv_backend import MpvSubprocessPlayer
from wield.media.player_protocol import MediaPlayerBackend, MediaPlayerError, MockMediaPlayerBackend
from wield.platform import (
    FileOpsBackend,
    TrashResult,
    move_path_to_trash,
    reveal_path_in_file_manager as _platform_reveal_path_in_file_manager,
)
from wield.sdk.events import (
    AsrJobCompletedEvent,
    AsrJobFailedEvent,
    AsrJobProgressEvent,
    AsrJobStartedEvent,
    AsrSegmentReadyEvent,
    GatewayEvent,
    GatewayEventKind,
)
from wield.sdk.gateway_types import (
    DEFAULT_GATEWAY_HOST,
    DEFAULT_GATEWAY_PORT,
    GATEWAY_ASR_JOBS_PATH,
    GATEWAY_EVENTS_PATH,
    GatewayDiscovery,
)
from wield.sdk.glossary_types import (
    DEFAULT_ASR_HOTWORDS_MAX_CHARS,
    GlossaryBinding,
    GlossaryEntry,
    GlossaryScopeKind,
    GlossarySet,
    build_asr_hotwords_prompt,
    normalize_glossary_term_key,
)
from wield.sdk.llm_types import (
    VALID_SUBTITLE_DISPLAY_MODES,
    SubtitleDisplayMode,
    SubtitleExportVariant,
    SubtitleTranslationMode,
)
from wield.sdk.media_types import (
    AsrEngineKind,
    AsrJobProgress,
    AsrJobRequest,
    MediaFileEntry,
    PlaybackSnapshot,
    PlaybackState,
    SubtitleSearchHit,
    TranscriptSegment,
    TranscriptStatus,
)
from wield.sdk.model_types import AssetInstallStatus

logger = logging.getLogger("wield.tools.subtitle_studio")

SPEED_PRESETS: tuple[float, ...] = (0.75, 1.0, 1.25, 1.5, 2.0, 3.0)
DEFAULT_STEP_MS = 5_000
SEEK_GUARD_WINDOW_SEC = 0.65
SEEK_GUARD_TOLERANCE_MS = 1_500
MAX_ASR_PROMPT_CHARS = 4096
SEGMENT_BATCH_MAX_SIZE = 16
SEGMENT_BATCH_FLUSH_INTERVAL_SEC = 0.15


@dataclass(slots=True)
class _EventFlushBarrier:
    """Synchronization barrier enqueued onto `_event_queue` to drain buffered segments."""

    done: threading.Event


_EVENT_FLUSH_MARKER = object()
_EVENT_STOP_SENTINEL = object()

QUICK_ASR_LANGUAGE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("auto", "自动"),
    ("zh", "中文"),
    ("ja", "日语"),
    ("en", "英语"),
)

PROMPT_CAPABLE_ASR_ENGINES: frozenset[str] = frozenset({AsrEngineKind.QWEN3_ASR_TORCH.value})
_TORCH_CUDA_ASR_ENGINES: frozenset[str] = frozenset(
    {
        AsrEngineKind.QWEN3_ASR_TORCH.value,
        AsrEngineKind.WHISPER_TORCH.value,
    }
)

DEFAULT_MODEL_ID_BY_ENGINE: dict[AsrEngineKind, str] = {
    AsrEngineKind.SENSEVOICE: "sensevoice-small-int8",
    AsrEngineKind.PARAFORMER: "paraformer-zh-int8",
    AsrEngineKind.FIRERED_ASR2_CTC: "firered-asr2-ctc-int8",
    AsrEngineKind.FIRERED_ASR2_AED: "firered-asr2-aed-int8",
    AsrEngineKind.FUNASR_NANO: "funasr-nano-int8",
    AsrEngineKind.QWEN3_ASR: "qwen3-asr-0.6b-int8",
    AsrEngineKind.QWEN3_ASR_TORCH: "qwen3-asr-1.7b-hf",
    AsrEngineKind.WHISPER: "whisper-large-v3-turbo-int8",
    AsrEngineKind.WHISPER_TORCH: "anime-whisper-hf",
    AsrEngineKind.TRANSDUCER: "",
    AsrEngineKind.COHERE_TRANSCRIBE: "",
}

ASR_ENGINE_DISPLAY_NAMES: dict[str, str] = {
    AsrEngineKind.SENSEVOICE.value: "SenseVoice",
    AsrEngineKind.PARAFORMER.value: "Paraformer",
    AsrEngineKind.FIRERED_ASR2_CTC.value: "FireRedASR2-CTC",
    AsrEngineKind.FIRERED_ASR2_AED.value: "FireRedASR2-AED",
    AsrEngineKind.FUNASR_NANO.value: "Fun-ASR-Nano",
    AsrEngineKind.QWEN3_ASR.value: "Qwen3-ASR",
    AsrEngineKind.QWEN3_ASR_TORCH.value: "Qwen3-ASR (PyTorch CUDA)",
    AsrEngineKind.WHISPER.value: "Whisper",
    AsrEngineKind.WHISPER_TORCH.value: "Whisper (PyTorch CUDA)",
    AsrEngineKind.TRANSDUCER.value: "Transducer",
    AsrEngineKind.COHERE_TRANSCRIBE.value: "Cohere Transcribe",
}

_CURATED_SHORT_ASR_LABELS: dict[str, str] = {
    "sensevoice-small-int8": "SenseVoiceSmall INT8",
    "firered-asr2-ctc-int8": "FireRedASR2-CTC INT8",
    "firered-asr2-aed-int8": "FireRedASR2-AED INT8",
    "funasr-nano-int8": "Fun-ASR-Nano INT8",
    "qwen3-asr-0.6b-int8": "Qwen3-ASR 0.6B INT8",
    "qwen3-asr-1.7b-hf": "Qwen3-ASR-1.7B (PyTorch CUDA)",
    "anime-whisper-hf": "Anime-Whisper (PyTorch CUDA)",
    "paraformer-zh-int8": "Paraformer-zh INT8",
    "whisper-large-v3-turbo-int8": "Whisper Turbo INT8",
}

_MISSING_ASR_DEP_LABELS_ZH: dict[str, str] = {
    "ffmpeg-essentials": "FFmpeg (ffmpeg-essentials)",
    "silero-vad-v5": "Silero VAD v5 (silero-vad-v5)",
    "asr-env-cpu": "隔离 ASR CPU 环境 (envs/asr-cpu)",
    "asr-env-torch-cuda": "隔离 ASR PyTorch CUDA 环境 (envs/asr-torch-cuda)",
    "qwen3-asr-1.7b-hf": "Qwen3-ASR-1.7B 模型 (qwen3-asr-1.7b-hf)",
    "anime-whisper-hf": "Anime-Whisper 模型 (anime-whisper-hf)",
}


def normalize_session_asr_prompt(raw: str | None) -> str:
    """Normalize session ASR hotword prompt (strip NUL/outer whitespace, bound <= 4096 chars)."""
    if raw is None:
        return ""
    cleaned = str(raw).replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(cleaned) > MAX_ASR_PROMPT_CHARS:
        cleaned = cleaned[:MAX_ASR_PROMPT_CHARS].strip()
    return cleaned


def merge_asr_hotwords_prompts(
    bound_prompt: str,
    manual_prompt: str,
    *,
    max_chars: int = MAX_ASR_PROMPT_CHARS,
) -> str:
    """Merge bound glossary hotwords and manual session hotwords cleanly without duplicates."""
    bound = normalize_session_asr_prompt(bound_prompt)
    manual = normalize_session_asr_prompt(manual_prompt)
    if not bound:
        return manual
    if not manual:
        return bound

    seen: set[str] = set()
    tokens: list[str] = []
    for raw_block in (bound, manual):
        for chunk in raw_block.replace("\n", "、").replace(",", "、").replace("，", "、").split("、"):
            tok = chunk.strip().lstrip("- ")
            key = normalize_glossary_term_key(tok)
            if tok and key and key not in seen:
                seen.add(key)
                tokens.append(tok)

    merged = "、".join(tokens).lstrip("- ").strip()
    limit = max(0, int(max_chars))
    if len(merged) > limit:
        merged = merged[:limit].rstrip("、 ").lstrip("- ").strip()
    return merged


def asr_engine_display_name(engine: AsrEngineKind | str) -> str:
    """Return concise human-readable label for any of the 11 supported offline ASR engines."""
    key = engine.value if isinstance(engine, AsrEngineKind) else str(engine).strip().lower()
    return ASR_ENGINE_DISPLAY_NAMES.get(key, key or "ASR")


def format_missing_asr_dependency_zh(dep_id: str) -> str:
    """Return a user-friendly Chinese label for a missing ASR dependency identifier."""
    cleaned = dep_id.strip()
    return _MISSING_ASR_DEP_LABELS_ZH.get(cleaned, cleaned)


def describe_active_asr_model(config: WieldConfig) -> tuple[str, str, str]:
    """Return `(model_id, display_name, engine_label)` for the active ASR configuration."""
    try:
        engine_kind = AsrEngineKind(config.asr.default_engine)
    except ValueError:
        engine_kind = AsrEngineKind.SENSEVOICE

    model_id = config.asr.default_model_id.strip() or DEFAULT_MODEL_ID_BY_ENGINE.get(engine_kind, "")
    engine_label = asr_engine_display_name(engine_kind)

    short_curated = _CURATED_SHORT_ASR_LABELS.get(model_id)
    if short_curated:
        return model_id, short_curated, engine_label

    for entry in config.custom_asr_models:
        if entry.asset_id == model_id or entry.hf_repo_id == model_id:
            entry_engine = asr_engine_display_name(entry.engine) if entry.engine else engine_label
            return model_id, entry.display_name, entry_engine

    for spec in MANAGED_ASSETS:
        if spec.asset_id == model_id:
            return model_id, spec.display_name, engine_label

    return model_id, (model_id or engine_label), engine_label


ExportFormat = SubtitleExportVariant


def format_time_hms(ms: int) -> str:
    """Format milliseconds into fixed-width monospace `HH:MM:SS` notation."""
    total_seconds = max(0, int(ms)) // 1_000
    hours, rem = divmod(total_seconds, 3_600)
    minutes, seconds = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def format_duration_compact(ms: int | None) -> str:
    """Format optional media duration for compact two-line list metadata."""
    if ms is None or ms <= 0:
        return "--:--"
    total_seconds = int(ms) // 1_000
    hours, rem = divmod(total_seconds, 3_600)
    minutes, seconds = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def format_file_size(size_bytes: int) -> str:
    """Format byte size into concise human-readable units."""
    size = max(0, int(size_bytes))
    if size >= 1_073_741_824:
        return f"{size / 1_073_741_824:.2f} GB"
    if size >= 1_048_576:
        return f"{size / 1_048_576:.1f} MB"
    if size >= 1_024:
        return f"{size / 1_024:.0f} KB"
    return f"{size} B"


def status_display_label(status: TranscriptStatus, segment_count: int = 0) -> str:
    """Return explicit icon-free Chinese status label (paired with shape glyph in UI)."""
    if status == TranscriptStatus.COMPLETED:
        return f"已转写 · {segment_count} 条" if segment_count > 0 else "已转写"
    if status == TranscriptStatus.RUNNING:
        return "转写中"
    if status == TranscriptStatus.QUEUED:
        return "队列中"
    if status == TranscriptStatus.FAILED:
        return "失败"
    if status == TranscriptStatus.CANCELLED:
        return "已取消"
    return "未转写"


def status_symbol_glyph(status: TranscriptStatus) -> str:
    """Return non-color shape indicator for accessibility compliance (`docs/ui.md#accessibility`)."""
    if status == TranscriptStatus.COMPLETED:
        return "●"
    if status == TranscriptStatus.RUNNING:
        return "◐"
    if status == TranscriptStatus.QUEUED:
        return "◷"
    if status == TranscriptStatus.FAILED:
        return "▲"
    if status == TranscriptStatus.CANCELLED:
        return "⊘"
    return "○"


def step_speed(current: float, direction: int, presets: Sequence[float] = SPEED_PRESETS) -> float:
    """Step playback speed down (`direction < 0`) or up (`direction > 0`) through `presets`."""
    if not presets:
        return 1.0
    ordered = sorted(float(val) for val in presets)
    cur = float(current)
    if direction > 0:
        for val in ordered:
            if val > cur + 1e-6:
                return val
        return ordered[-1]
    if direction < 0:
        for val in reversed(ordered):
            if val < cur - 1e-6:
                return val
        return ordered[0]
    return min(ordered, key=lambda val: abs(val - cur))


def find_active_segment_index(segments: Sequence[TranscriptSegment], position_ms: int) -> int:
    """Return the index of the active subtitle segment at `position_ms` using binary search, or `-1`."""
    active = find_segment_in_list(segments, position_ms)
    if active is None:
        return -1
    idx = bisect_left(segments, active.start_ms, key=lambda seg: seg.start_ms)
    while idx < len(segments) and segments[idx].start_ms == active.start_ms:
        if segments[idx].index == active.index and segments[idx].end_ms == active.end_ms:
            return idx
        idx += 1
    for fallback_idx, seg in enumerate(segments):
        if seg == active:
            return fallback_idx
    return -1


def find_adjacent_segment(
    segments: Sequence[TranscriptSegment],
    position_ms: int,
    direction: int,
) -> TranscriptSegment | None:
    """Return previous (`direction < 0`) or next (`direction > 0`) subtitle segment relative to `position_ms`."""
    if not segments:
        return None
    active_idx = find_active_segment_index(segments, position_ms)
    if active_idx >= 0:
        target = active_idx + (1 if direction > 0 else -1)
        target = max(0, min(len(segments) - 1, target))
        return segments[target]

    pos = max(0, int(position_ms))
    insert_pos = bisect_right(segments, pos, key=lambda seg: seg.start_ms)
    if direction < 0:
        prev_idx = max(0, insert_pos - 1)
        return segments[prev_idx]
    next_idx = min(len(segments) - 1, insert_pos)
    return segments[next_idx]


def default_export_dir(paths: WieldPaths | None) -> Path:
    """Resolve default subtitle export directory (`paths.exports` or `paths.workspace / 'exports'`)."""
    if paths is not None:
        resolved = getattr(paths, "exports", paths.workspace / "exports")
        return Path(resolved)
    return Path.cwd() / "exports"


def reveal_path_in_file_manager(
    path: Path | str,
    *,
    platform: str | None = None,
    backend: FileOpsBackend | None = None,
    runner: Callable[[list[str]], object] | None = None,
    open_dir_fallback: Callable[[Path], bool] | None = None,
    select_directory: bool = False,
    fallback_to_parent: bool = True,
) -> bool:
    """Reveal and select `path` in the OS file manager via `wield.platform.reveal_path_in_file_manager`."""
    return _platform_reveal_path_in_file_manager(
        path,
        platform=platform,
        backend=backend,
        runner=runner,
        open_dir_fallback=open_dir_fallback,
        select_directory=select_directory,
        fallback_to_parent=fallback_to_parent,
    )


def _normalize_path_key(path: Path | str | None) -> str:
    if path is None:
        return ""
    raw = str(path).strip()
    if not raw:
        return ""
    return os.path.normcase(os.path.normpath(raw))


def _format_trash_error_zh(error_code: str | None, fallback: str | None = None) -> str:
    messages: dict[str, str] = {
        "file_locked": "文件正被其他程序占用，请关闭占用程序后重试",
        "permission_denied": "无权删除该源文件（权限不足或文件只读）",
        "trash_unavailable": "当前磁盘或网络路径不支持系统回收站，已中止以防永久删除",
        "is_directory": "安全保护：不支持直接删除文件夹，仅支持删除媒体文件",
        "invalid_path": "无效的文件路径，无法删除",
        "quiet_mode": "安静模式下已禁止执行磁盘删除",
    }
    if error_code and error_code in messages:
        return messages[error_code]
    if fallback and fallback.strip():
        return fallback.strip()
    return "移入系统回收站失败"


def resolve_media_store_db_path(store: MediaStore) -> Path | None:
    """Return the on-disk SQLite path for `store`, or `None` if backed by an in-memory DB."""
    try:
        rows = store.connection.execute("PRAGMA database_list").fetchall()
    except Exception:
        return None
    for row in rows:
        name = str(row[1]) if len(row) > 1 else ""
        file_str = str(row[2]) if len(row) > 2 else ""
        if name == "main" and file_str:
            return Path(file_str)
    return None


def scan_filesystem_media_records(
    root_dir: Path,
    extensions: Sequence[str] = DEFAULT_MEDIA_EXTENSIONS,
    *,
    on_progress: Callable[[int], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> list[ScannedMediaRecord]:
    """Iteratively enumerate media files via `os.scandir` without holding any SQLite handle."""
    allowed: frozenset[str] = frozenset(
        (ext.strip().lower() if ext.strip().startswith(".") else f".{ext.strip().lower()}")
        for ext in extensions
        if ext.strip()
    )
    resolved_root = Path(root_dir).expanduser().resolve()
    if not resolved_root.exists():
        raise FileNotFoundError(f"Media library root does not exist: {resolved_root}")
    if not resolved_root.is_dir():
        raise NotADirectoryError(f"Media library root is not a directory: {resolved_root}")

    records: list[ScannedMediaRecord] = []
    stack: list[tuple[str, str]] = [(str(resolved_root), "")]
    while stack:
        if cancel_event is not None and cancel_event.is_set():
            break
        current_dir, rel_prefix = stack.pop()
        try:
            with os.scandir(current_dir) as entries:
                subdirs: list[tuple[str, str]] = []
                for entry in entries:
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            child_rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
                            subdirs.append((entry.path, child_rel))
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    name = entry.name
                    dot_idx = name.rfind(".")
                    if dot_idx <= 0:
                        continue
                    ext = name[dot_idx:].lower()
                    if ext not in allowed:
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    rel_path = f"{rel_prefix}/{name}" if rel_prefix else name
                    records.append(
                        ScannedMediaRecord(
                            abs_path=entry.path,
                            rel_path=rel_path,
                            display_name=name,
                            ext=ext,
                            size_bytes=int(st.st_size),
                            mtime_ns=int(st.st_mtime_ns),
                        )
                    )
                    if on_progress is not None and (len(records) % 500 == 0):
                        on_progress(len(records))
                if subdirs:
                    subdirs.sort(key=lambda item: item[1], reverse=True)
                    stack.extend(subdirs)
        except OSError:
            continue

    if on_progress is not None:
        on_progress(len(records))
    return records


@dataclass(frozen=True, slots=True)
class DependencyReadiness:
    """Point-in-time readiness snapshot for Subtitle Studio playback and offline ASR."""

    mpv_path: Path | None = None
    ffmpeg_path: Path | None = None
    ffprobe_path: Path | None = None
    vad_model_path: Path | None = None
    asr_model_dir: Path | None = None
    asr_env_python: Path | None = None
    missing_for_playback: tuple[str, ...] = ()
    missing_for_asr: tuple[str, ...] = ()
    active_asr_engine: str = ""
    active_asr_model_id: str = ""
    active_asr_display_name: str = ""
    asr_readiness_hint: str = ""

    @property
    def is_playback_ready(self) -> bool:
        return len(self.missing_for_playback) == 0

    @property
    def is_asr_ready(self) -> bool:
        return len(self.missing_for_asr) == 0


def _is_nonempty_file(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _resolve_asr_model_candidate_dir(
    paths: WieldPaths,
    config: WieldConfig,
    model_id: str,
) -> tuple[Path | None, str]:
    """Resolve candidate directory & effective engine for a curated or custom HF ASR model."""
    cleaned_id = model_id.strip()
    if not cleaned_id:
        return None, config.asr.default_engine

    # 1. User-registered custom Hugging Face ASR models in config.toml
    for entry in config.custom_asr_models:
        if entry.asset_id == cleaned_id or entry.hf_repo_id == cleaned_id:
            try:
                spec = make_custom_hf_asset_spec(entry)
                return resolve_asset_target_path(spec, paths), entry.engine or config.asr.default_engine
            except ValueError:
                pass

    # 2. Curated catalog entries
    for spec in MANAGED_ASSETS:
        if spec.asset_id == cleaned_id:
            return resolve_asset_target_path(spec, paths), spec.engine or config.asr.default_engine

    # 3. Direct HF slug (`hf/<slug>` or `owner/repo`) or local folder under `models/asr/`
    normalized = cleaned_id.replace("\\", "/").strip("/")
    asr_root = paths.models / "asr"
    hf_root = asr_root / "hf"
    if normalized.startswith("hf/"):
        tail = normalized[len("hf/") :]
        if "/" in tail:
            with contextlib.suppress(ValueError):
                tail = sanitize_hf_repo_slug(tail)
        return hf_root / tail, config.asr.default_engine
    if "/" in normalized:
        try:
            slug = sanitize_hf_repo_slug(normalized)
            return hf_root / slug, config.asr.default_engine
        except ValueError:
            return None, config.asr.default_engine

    direct = asr_root / normalized
    if direct.is_dir():
        return direct, config.asr.default_engine
    hf_direct = hf_root / normalized
    if hf_direct.is_dir():
        return hf_direct, config.asr.default_engine
    return direct, config.asr.default_engine


def _resolve_isolated_env_python(env_dir: Path) -> Path | None:
    """Return isolated venv Python executable iff `pyvenv.cfg` and interpreter are both present."""
    if not env_dir.is_dir() or not _is_nonempty_file(env_dir / "pyvenv.cfg"):
        return None
    if sys.platform == "win32":
        candidates = (
            env_dir / "Scripts" / "python.exe",
            env_dir / "python.exe",
        )
    else:
        candidates = (
            env_dir / "bin" / "python",
            env_dir / "bin" / "python3",
            env_dir / "Scripts" / "python.exe",
            env_dir / "python.exe",
        )
    for cand in candidates:
        if _is_nonempty_file(cand):
            return cand
    return None


def _build_asr_readiness_hint(missing_asr: Sequence[str]) -> str:
    if not missing_asr:
        return ""
    readable = "、".join(format_missing_asr_dependency_zh(item) for item in missing_asr)
    return f"缺少：{readable}；请前往「模型与组件中心」安装。"


def inspect_studio_dependencies(
    paths: WieldPaths | None,
    config: WieldConfig,
    *,
    search_system_path: bool = False,
) -> DependencyReadiness:
    """Inspect local availability of `mpv`, `ffmpeg`, VAD, configured ASR model (all 11 engines), and isolated env."""
    model_id, display_name, engine_label = describe_active_asr_model(config)
    missing_model_label = model_id or f"{config.asr.default_engine}-model"
    default_uses_torch_cuda = config.asr.default_engine.strip().lower() in _TORCH_CUDA_ASR_ENGINES

    if paths is None:
        default_env_id = "asr-env-torch-cuda" if default_uses_torch_cuda else "asr-env-cpu"
        missing_when_unconfigured = ("ffmpeg-essentials", "silero-vad-v5", missing_model_label, default_env_id)
        return DependencyReadiness(
            missing_for_playback=("mpv-win64",),
            missing_for_asr=missing_when_unconfigured,
            active_asr_engine=engine_label,
            active_asr_model_id=model_id,
            active_asr_display_name=display_name,
            asr_readiness_hint=_build_asr_readiness_hint(missing_when_unconfigured),
        )

    effective_paths = paths
    raw_models_dir = config.models_dir.strip()
    if raw_models_dir:
        resolved_models = Path(raw_models_dir).expanduser().resolve()
        if resolved_models != paths.models.resolve():
            effective_paths = replace(paths, models=resolved_models)

    downloader = AssetDownloader(
        effective_paths,
        privacy_lock=config.privacy_lock,
        custom_download_urls=config.custom_download_urls,
        custom_hf_endpoint=config.custom_hf_endpoint,
        tool_paths=config.tool_paths,
        network_config_getter=lambda: config.network,
    )
    mpv_path = downloader.resolve_mpv_path(search_system_path=search_system_path)
    ffmpeg_path = downloader.resolve_ffmpeg_path(search_system_path=search_system_path)
    ffprobe_path = downloader.resolve_ffprobe_path(search_system_path=search_system_path)
    vad_path = downloader.resolve_vad_model_path("silero-vad-v5")

    asr_model_dir: Path | None = None
    candidate_dir, candidate_engine = _resolve_asr_model_candidate_dir(effective_paths, config, model_id)
    if candidate_dir is not None and validate_asr_model_dir(candidate_dir, candidate_engine):
        asr_model_dir = candidate_dir
    elif model_id:
        try:
            model_status = downloader.inspect_asset(model_id)
            if model_status.status == AssetInstallStatus.INSTALLED and model_status.local_path:
                inspected_dir = Path(model_status.local_path)
                if validate_asr_model_dir(inspected_dir, candidate_engine):
                    asr_model_dir = inspected_dir
        except KeyError:
            pass

    effective_engine = (candidate_engine or config.asr.default_engine).strip().lower()
    uses_torch_cuda_env = effective_engine in _TORCH_CUDA_ASR_ENGINES
    required_env_asset_id = "asr-env-torch-cuda" if uses_torch_cuda_env else "asr-env-cpu"
    required_env_dir = effective_paths.envs / ("asr-torch-cuda" if uses_torch_cuda_env else "asr-cpu")
    asr_env_python = _resolve_isolated_env_python(required_env_dir)

    missing_playback: list[str] = []
    if mpv_path is None:
        missing_playback.append("mpv-win64")

    missing_asr: list[str] = []
    if ffmpeg_path is None:
        missing_asr.append("ffmpeg-essentials")
    if config.asr.vad_enabled and vad_path is None:
        missing_asr.append("silero-vad-v5")
    if asr_model_dir is None:
        missing_asr.append(missing_model_label)
    if asr_env_python is None:
        missing_asr.append(required_env_asset_id)

    return DependencyReadiness(
        mpv_path=mpv_path,
        ffmpeg_path=ffmpeg_path,
        ffprobe_path=ffprobe_path,
        vad_model_path=vad_path,
        asr_model_dir=asr_model_dir,
        asr_env_python=asr_env_python,
        missing_for_playback=tuple(missing_playback),
        missing_for_asr=tuple(missing_asr),
        active_asr_engine=engine_label,
        active_asr_model_id=model_id,
        active_asr_display_name=display_name,
        asr_readiness_hint=_build_asr_readiness_hint(missing_asr),
    )


def discover_gateway_base_url(paths: WieldPaths | None) -> str:
    """Resolve L1 loopback gateway URL from `run/gateway.json` or default `127.0.0.1:11480`."""
    if paths is not None:
        discovery_file = paths.run / "gateway.json"
        if discovery_file.is_file():
            try:
                raw = json.loads(discovery_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return GatewayDiscovery.from_dict(raw).base_url
            except (OSError, json.JSONDecodeError, ValueError):
                pass
    return f"http://{DEFAULT_GATEWAY_HOST}:{DEFAULT_GATEWAY_PORT}"


def parse_sse_lines(lines: Iterable[str]) -> Iterator[GatewayEvent]:
    """Parse raw UTF-8 SSE stream lines into typed `GatewayEvent` envelopes."""
    event_id: int | None = None
    event_name: str = ""
    data_lines: list[str] = []

    def _flush() -> GatewayEvent | None:
        nonlocal event_id, event_name, data_lines
        if not data_lines:
            event_id = None
            event_name = ""
            return None
        raw_data = "\n".join(data_lines)
        cur_id = event_id
        cur_name = event_name
        event_id = None
        event_name = ""
        data_lines = []
        try:
            decoded = json.loads(raw_data)
        except json.JSONDecodeError:
            return None
        if not isinstance(decoded, dict):
            return None
        if cur_name and "event_type" not in decoded:
            decoded["event_type"] = cur_name
        if cur_id is not None and "sequence" not in decoded:
            decoded["sequence"] = cur_id
        return GatewayEvent.from_dict(decoded)

    for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        if not line:
            parsed = _flush()
            if parsed is not None:
                yield parsed
            continue
        if line.startswith(":"):
            continue
        field, sep, value = line.partition(":")
        if sep:
            if value.startswith(" "):
                value = value[1:]
        else:
            value = ""
        if field == "id":
            with contextlib.suppress(ValueError):
                event_id = int(value.strip())
        elif field == "event":
            event_name = value.strip()
        elif field == "data":
            data_lines.append(value)

    trailing = _flush()
    if trailing is not None:
        yield trailing


@runtime_checkable
class AsrGatewayClient(Protocol):
    """Injectable loopback HTTP/SSE client for L1 gateway ASR job submission and streaming."""

    def submit_asr_job(self, request: AsrJobRequest, *, media_key: str = "") -> AsrJobProgress: ...

    def cancel_asr_job(self, job_id: str) -> AsrJobProgress | None: ...

    def iter_events(
        self,
        *,
        last_event_id: int | None = None,
        stop_event: threading.Event | None = None,
    ) -> Iterator[GatewayEvent]: ...

    def close(self) -> None: ...


class HttpAsrGatewayClient:
    """Loopback-only `httpx` client (`trust_env=False`) speaking L1 gateway ASR & SSE endpoints."""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        paths: WieldPaths | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout_sec: float = 15.0,
    ) -> None:
        resolved = (base_url or discover_gateway_base_url(paths)).rstrip("/")
        self._base_url = resolved
        self._transport = transport
        self._timeout_sec = float(timeout_sec)
        self._client = httpx.Client(
            base_url=self._base_url,
            transport=self._transport,
            trust_env=False,
            timeout=httpx.Timeout(connect=self._timeout_sec, read=self._timeout_sec, write=self._timeout_sec, pool=5.0),
        )
        self._sse_lock = threading.Lock()
        self._active_sse_client: httpx.Client | None = None
        self._closed = False

    @property
    def base_url(self) -> str:
        return self._base_url

    def submit_asr_job(self, request: AsrJobRequest, *, media_key: str = "") -> AsrJobProgress:
        payload: dict[str, object] = request.to_dict()
        payload["media_key"] = media_key
        resp = self._client.post(GATEWAY_ASR_JOBS_PATH, json=payload)
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict):
            raise RuntimeError("Unexpected non-object response from L1 gateway ASR submit endpoint")
        return AsrJobProgress.from_dict(data)

    def cancel_asr_job(self, job_id: str) -> AsrJobProgress | None:
        resp = self._client.delete(f"{GATEWAY_ASR_JOBS_PATH}/{job_id}")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict):
            return None
        return AsrJobProgress.from_dict(data)

    def iter_events(
        self,
        *,
        last_event_id: int | None = None,
        stop_event: threading.Event | None = None,
    ) -> Iterator[GatewayEvent]:
        headers: dict[str, str] = {"Accept": "text/event-stream"}
        if last_event_id is not None:
            headers["Last-Event-ID"] = str(last_event_id)
        stream_timeout = httpx.Timeout(connect=self._timeout_sec, read=None, write=self._timeout_sec, pool=5.0)
        sse_client = httpx.Client(
            base_url=self._base_url,
            transport=self._transport,
            trust_env=False,
            timeout=stream_timeout,
        )
        with self._sse_lock:
            if self._closed:
                sse_client.close()
                return
            self._active_sse_client = sse_client
        try:
            with sse_client.stream("GET", GATEWAY_EVENTS_PATH, headers=headers) as resp:
                resp.raise_for_status()

                def _bounded_lines() -> Iterator[str]:
                    for line in resp.iter_lines():
                        if self._closed or (stop_event is not None and stop_event.is_set()):
                            break
                        yield line

                yield from parse_sse_lines(_bounded_lines())
        finally:
            with self._sse_lock:
                if self._active_sse_client is sse_client:
                    self._active_sse_client = None
            with contextlib.suppress(Exception):
                sse_client.close()

    def close(self) -> None:
        self._closed = True
        with self._sse_lock:
            active_sse = self._active_sse_client
            self._active_sse_client = None
        if active_sse is not None:
            with contextlib.suppress(Exception):
                active_sse.close()
        with contextlib.suppress(Exception):
            self._client.close()


@dataclass(frozen=True, slots=True)
class AsrStateSnapshot:
    """Snapshot of active transcription job and serial batch queue state."""

    active: bool = False
    job_id: str = ""
    media_key: str = ""
    progress_ratio: float = 0.0
    processed_ms: int = 0
    total_ms: int = 0
    queue_length: int = 0
    status_text: str = ""
    queue_paused: bool = False


@dataclass(frozen=True, slots=True)
class AsrQueueEntry:
    """Point-in-time snapshot of one pending recording inside the serial ASR queue."""

    queue_index: int
    media_key: str
    display_name: str
    rel_path: str
    duration_ms: int | None
    transcript_status: TranscriptStatus
    segment_count: int


@dataclass(frozen=True, slots=True)
class SourceFileDeleteItemResult:
    """Per-item outcome of safely deleting a local media source file to the OS Recycle Bin."""

    media_key: str
    path: Path | None
    display_name: str
    deleted: bool
    already_missing: bool = False
    skipped_active_asr: bool = False
    removed_from_queue: bool = False
    released_player: bool = False
    trashed_path: str | None = None
    error: str | None = None
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class SourceFileDeleteSummary:
    """Aggregate summary for a single or batch safe source-file deletion request."""

    requested_count: int
    deleted_count: int
    missing_removed_count: int
    skipped_active_asr_count: int
    failed_count: int
    items: tuple[SourceFileDeleteItemResult, ...]


@dataclass(frozen=True, slots=True)
class AsrTaskHistoryEntry:
    """In-session completion/failure/cancellation record for the Task Queue view."""

    job_id: str
    media_key: str
    display_name: str
    engine: AsrEngineKind
    model_id: str
    status: Literal["completed", "failed", "cancelled"]
    segment_count: int = 0
    detail: str = ""
    finished_at: str = ""
    history_seq: int = 0


class SubtitleStudioController:
    """Framework-agnostic orchestrator for Subtitle Studio library, playback, ASR, search, and export."""

    def __init__(
        self,
        *,
        media_store: MediaStore,
        glossary_store: GlossaryStore | None = None,
        config: WieldConfig | None = None,
        config_manager: ConfigManager | None = None,
        paths: WieldPaths | None = None,
        player: MediaPlayerBackend | None = None,
        gateway_client: AsrGatewayClient | None = None,
        llm_client: LlmGatewayClient | None = None,
        readiness_checker: Callable[[], DependencyReadiness] | None = None,
        owns_player: bool | None = None,
    ) -> None:
        self._media_store = media_store
        self._glossary_store = glossary_store
        self._store_owner_thread_id: int = threading.get_ident()
        self._store_db_path: Path | None = resolve_media_store_db_path(media_store)
        self._glossary_db_path: Path | None = (
            resolve_glossary_store_db_path(glossary_store) if glossary_store is not None else None
        )
        self._memory_store_lock = threading.RLock()
        self._config_manager = config_manager
        self._config = config if config is not None else (config_manager.load() if config_manager else WieldConfig())
        self._paths = paths
        self._readiness_checker = readiness_checker
        self._injected_gateway = gateway_client is not None
        self._gateway_client: AsrGatewayClient | None = gateway_client
        self._injected_llm_client = llm_client is not None
        self._llm_client: LlmGatewayClient | None = llm_client
        self._translator = SubtitleTranslator()
        self._injected_player = player is not None

        if player is not None:
            self._player: MediaPlayerBackend = player
            self._owns_player = False if owns_player is None else owns_player
        else:
            readiness = self.check_readiness()
            self._player = MpvSubprocessPlayer(
                mpv_path=readiness.mpv_path,
                ffprobe_path=readiness.ffprobe_path,
            )
            self._owns_player = True if owns_player is None else owns_player

        self._lock = threading.RLock()
        self._current_media_key: str | None = None
        self._current_media: MediaFileEntry | None = None
        self._current_media_path: Path | None = None
        self._current_segments: list[TranscriptSegment] = []
        self._current_segment_pos_by_index: dict[int, int] = {}
        self._active_segment_index: int = -1
        self._playback_snapshot: PlaybackSnapshot = self._player.snapshot
        self._pending_seek_target_ms: int | None = None
        self._pending_seek_deadline: float = 0.0
        self._post_seek_pin_idx: int = -1
        self._post_seek_pin_deadline: float = 0.0
        self._in_seek_dispatch: int = 0
        self._seek_dispatch_notified: bool = False

        self._active_asr_job_id: str | None = None
        self._active_asr_media_key: str | None = None
        self._active_asr_engine: AsrEngineKind = self._default_engine()
        self._active_asr_model_id: str = self._default_model_id(self._active_asr_engine)
        self._asr_language_override: str | None = None
        self._asr_prompt: str = ""
        self._asr_queue: list[str] = []
        self._asr_queue_paused: bool = False
        self._asr_history: deque[AsrTaskHistoryEntry] = deque(maxlen=200)
        self._finalized_job_ids: set[str] = set()
        self._job_history_seq: int = 0
        self._job_media_keys: dict[str, str] = {}
        self._job_total_ms: dict[str, int] = {}
        self._job_total_ms_probed: set[str] = set()
        self._asr_state = AsrStateSnapshot()
        self._last_event_sequence: int = 0
        self._last_error: str = ""
        self._last_sse_error: str = ""

        self._external_sse_managed: bool = False
        self._thread_local = threading.local()
        self._event_queue: queue.Queue[GatewayEvent | _EventFlushBarrier | object] = queue.Queue()
        self._consumer_stop = threading.Event()
        self._event_consumer_thread: threading.Thread | None = None
        self._consumer_inline_flush: Callable[[], None] | None = None
        self._segment_batch_max_size: int = SEGMENT_BATCH_MAX_SIZE
        self._segment_batch_flush_interval_sec: float = SEGMENT_BATCH_FLUSH_INTERVAL_SEC

        self._sse_stop = threading.Event()
        self._sse_thread: threading.Thread | None = None
        self._translation_state = TranslationStateSnapshot()
        self._translation_cancel: threading.Event | None = None
        self._translation_thread: threading.Thread | None = None
        self._last_translation_options: dict[str, TranslationOptions] = {}
        self._failed_translation_batches: dict[str, tuple[int, ...]] = {}
        self._selected_translation_provider_id: str = ""
        self._selected_translation_model: str = ""
        self._closed = False

        # Observer lists (all safe to subscribe from UI signal bridges or tests)
        self._roots_listeners: list[Callable[[list[LibraryRoot]], None]] = []
        self._library_listeners: list[Callable[[], None]] = []
        self._media_loaded_listeners: list[Callable[[MediaFileEntry, Path | None, list[TranscriptSegment]], None]] = []
        self._playback_listeners: list[Callable[[PlaybackSnapshot, int, TranscriptSegment | None], None]] = []
        self._segment_appended_listeners: list[Callable[[str, TranscriptSegment, float, int, int], None]] = []
        self._segments_updated_listeners: list[Callable[[str, list[TranscriptSegment]], None]] = []
        self._segments_appended_listeners: list[Callable[[str, list[TranscriptSegment], float, int, int], None]] = []
        self._asr_state_listeners: list[Callable[[AsrStateSnapshot], None]] = []
        self._translation_state_listeners: list[Callable[[TranslationStateSnapshot], None]] = []
        self._display_mode_listeners: list[Callable[[SubtitleDisplayMode], None]] = []
        self._asr_options_listeners: list[Callable[[str, str], None]] = []
        self._glossary_bindings_listeners: list[Callable[[], None]] = []
        self._error_listeners: list[Callable[[str], None]] = []

        self._unsubscribe_player = self._player.add_listener(self._on_player_snapshot)

    # ------------------------------------------------------------------
    # Properties & Listener Registration
    # ------------------------------------------------------------------

    @property
    def media_store(self) -> MediaStore:
        return self._media_store

    @property
    def glossary_store(self) -> GlossaryStore | None:
        return self._glossary_store

    @property
    def config(self) -> WieldConfig:
        return self._config

    @property
    def paths(self) -> WieldPaths | None:
        return self._paths

    @property
    def library_view_mode(self) -> LibraryViewMode:
        """Current persisted left-sidebar directory layout mode (`'tree'` or `'flat'`)."""
        raw = getattr(self._config.subtitle_studio, "library_view_mode", "tree")
        return "flat" if raw == "flat" else "tree"

    def set_library_view_mode(
        self,
        mode: LibraryViewMode,
        *,
        persist_config: bool = True,
    ) -> LibraryViewMode:
        """Update and persist the Subtitle Studio directory layout mode (`'tree'` or `'flat'`)."""
        cleaned = str(mode).strip().lower()
        if cleaned not in ("tree", "flat"):
            raise ValueError(f"Unsupported library_view_mode: {mode!r}; expected 'tree' or 'flat'")
        normalized: LibraryViewMode = "flat" if cleaned == "flat" else "tree"
        changed = self._config.subtitle_studio.library_view_mode != normalized
        self._config.subtitle_studio.library_view_mode = normalized
        if persist_config and changed:
            self._persist_config()
        return normalized

    @property
    def subtitle_display_mode(self) -> SubtitleDisplayMode:
        """Current persisted bilingual subtitle overlay/list display mode."""
        raw = str(getattr(self._config.subtitle_studio, "subtitle_display_mode", "bilingual_tgt_top")).strip()
        if raw == "original":
            return "original"
        if raw == "translation_only":
            return "translation_only"
        if raw == "bilingual_src_top":
            return "bilingual_src_top"
        return "bilingual_tgt_top"

    def set_subtitle_display_mode(
        self,
        mode: SubtitleDisplayMode,
        *,
        persist_config: bool = True,
    ) -> SubtitleDisplayMode:
        """Update and persist the Subtitle Studio subtitle display mode."""
        cleaned = str(mode).strip()
        if cleaned not in VALID_SUBTITLE_DISPLAY_MODES:
            raise ValueError(
                f"Unsupported subtitle_display_mode: {mode!r}; expected one of {sorted(VALID_SUBTITLE_DISPLAY_MODES)}"
            )
        normalized: SubtitleDisplayMode
        if cleaned == "original":
            normalized = "original"
        elif cleaned == "translation_only":
            normalized = "translation_only"
        elif cleaned == "bilingual_src_top":
            normalized = "bilingual_src_top"
        else:
            normalized = "bilingual_tgt_top"
        changed = self._config.subtitle_studio.subtitle_display_mode != normalized
        self._config.subtitle_studio.subtitle_display_mode = normalized
        if persist_config and changed:
            if self._config_manager is not None:

                def _apply_display_mode(cfg: WieldConfig) -> WieldConfig:
                    cfg.subtitle_studio.subtitle_display_mode = normalized
                    return cfg

                with contextlib.suppress(OSError):
                    self._config_manager.update(_apply_display_mode)
            else:
                self._persist_config()
        if changed:
            for cb in list(self._display_mode_listeners):
                cb(normalized)
        return normalized

    @property
    def translation_state(self) -> TranslationStateSnapshot:
        """Current point-in-time snapshot of the AI subtitle polish/translation job."""
        with self._lock:
            return self._translation_state

    @property
    def llm_client(self) -> LlmGatewayClient | None:
        """Configured or lazily constructed L1 LLM gateway client."""
        with self._lock:
            return self._llm_client

    def set_llm_client(self, client: LlmGatewayClient | None, *, owned: bool = False) -> None:
        """Inject or replace the L1 LLM gateway client (closes any previously owned client).

        Pass `owned=True` when the controller should take lifecycle ownership of `client`
        (e.g., an `HttpLlmGatewayClient` bound by `SubtitleStudioModule.set_gateway_base_url`)
        so it is cleanly closed on replacement or `close()`.
        """
        old_owned: LlmGatewayClient | None = None
        with self._lock:
            if self._llm_client is not None and not self._injected_llm_client and self._llm_client is not client:
                old_owned = self._llm_client
            self._llm_client = client
            self._injected_llm_client = (client is not None) and (not owned)
        if old_owned is not None:
            with contextlib.suppress(Exception):
                old_owned.close()

    def refresh_config(self, config: WieldConfig | None = None) -> WieldConfig:
        """Refresh in-memory `WieldConfig` snapshot (e.g. after Settings Center saves `[llm]`)."""
        if config is not None:
            updated = config
        elif self._config_manager is not None:
            updated = self._config_manager.load()
        else:
            updated = self._config
        with self._lock:
            self._config = updated
            if self._selected_translation_provider_id:
                matched = next(
                    (
                        p
                        for p in updated.llm.providers
                        if p.enabled and p.provider_id == self._selected_translation_provider_id
                    ),
                    None,
                )
                if matched is None:
                    self._selected_translation_provider_id = ""
                    self._selected_translation_model = ""
                else:
                    self._selected_translation_model = matched.model.strip()
        return updated

    @property
    def selected_translation_provider_id(self) -> str:
        """Optional session-level LLM provider ID override (`''` means follow Settings default)."""
        with self._lock:
            return self._selected_translation_provider_id

    @property
    def selected_translation_model(self) -> str:
        """Optional session-level LLM model override (`''` means follow selected provider's default model)."""
        with self._lock:
            return self._selected_translation_model

    def list_translation_providers(self) -> list[LlmProviderEntry]:
        """Return enabled LLM provider profiles currently configured in `[llm]`."""
        return [p for p in self._effective_llm_config().providers if p.enabled]

    def set_translation_provider(self, provider_id: str, *, model: str = "") -> tuple[str, str]:
        """Select a session override LLM provider/model (`''` resets to Settings default)."""
        cleaned_pid = provider_id.strip()
        cleaned_model = model.strip()
        if not cleaned_pid:
            with self._lock:
                self._selected_translation_provider_id = ""
                self._selected_translation_model = ""
            return "", ""
        matched = next((p for p in self.list_translation_providers() if p.provider_id == cleaned_pid), None)
        if matched is None:
            with self._lock:
                self._selected_translation_provider_id = ""
                self._selected_translation_model = ""
            return "", ""
        eff_model = cleaned_model or matched.model.strip()
        with self._lock:
            self._selected_translation_provider_id = matched.provider_id
            self._selected_translation_model = eff_model
        return matched.provider_id, eff_model

    def resolve_effective_translation_provider(self) -> tuple[LlmProviderEntry | None, str]:
        """Resolve `(provider, model)` honoring Subtitle Studio menu override then Settings default."""
        llm_cfg = self._effective_llm_config()
        enabled = [p for p in llm_cfg.providers if p.enabled]
        if not enabled:
            return None, ""
        with self._lock:
            override_pid = self._selected_translation_provider_id
            override_model = self._selected_translation_model
        if override_pid:
            matched = next((p for p in enabled if p.provider_id == override_pid), None)
            if matched is not None:
                return matched, override_model or matched.model.strip()
        default_pid = llm_cfg.default_translation_provider_id.strip()
        if default_pid:
            matched = next((p for p in enabled if p.provider_id == default_pid), None)
            if matched is not None:
                return matched, matched.model.strip()
        first = enabled[0]
        return first, first.model.strip()

    @property
    def player(self) -> MediaPlayerBackend:
        return self._player

    @property
    def uses_injected_player(self) -> bool:
        return self._injected_player

    @property
    def uses_injected_gateway(self) -> bool:
        return self._injected_gateway

    @property
    def is_external_sse_managed(self) -> bool:
        with self._lock:
            return self._external_sse_managed

    def set_external_sse_managed(self, managed: bool) -> None:
        """Configure whether an external host (e.g. `WieldDesktopShell`) owns `/internal/events` SSE."""
        with self._lock:
            self._external_sse_managed = bool(managed)

    @property
    def is_event_consumer_active(self) -> bool:
        """Return True while either the background event consumer or standalone SSE thread is alive."""
        with self._lock:
            consumer = self._event_consumer_thread
            sse_thread = self._sse_thread
        return bool(
            (consumer is not None and consumer.is_alive()) or (sse_thread is not None and sse_thread.is_alive())
        )

    @property
    def current_media_key(self) -> str | None:
        with self._lock:
            return self._current_media_key

    @property
    def current_media(self) -> MediaFileEntry | None:
        with self._lock:
            return self._current_media

    @property
    def current_media_path(self) -> Path | None:
        with self._lock:
            return self._current_media_path

    @property
    def current_segments(self) -> tuple[TranscriptSegment, ...]:
        with self._lock:
            return tuple(self._current_segments)

    @property
    def active_segment_index(self) -> int:
        with self._lock:
            return self._active_segment_index

    @property
    def active_segment(self) -> TranscriptSegment | None:
        with self._lock:
            if 0 <= self._active_segment_index < len(self._current_segments):
                return self._current_segments[self._active_segment_index]
            return None

    @property
    def playback_snapshot(self) -> PlaybackSnapshot:
        with self._lock:
            return self._playback_snapshot

    @property
    def asr_state(self) -> AsrStateSnapshot:
        with self._lock:
            return self._asr_state

    @property
    def is_asr_queue_paused(self) -> bool:
        """Whether automatic dispatch of queued offline ASR recordings is paused."""
        with self._lock:
            return self._asr_queue_paused

    @property
    def asr_language_override(self) -> str | None:
        """Per-session source language override (`None` follows global `config.asr.language`)."""
        with self._lock:
            return self._asr_language_override

    @property
    def effective_asr_language(self) -> str:
        """Active source language forwarded to L1 ASR jobs (session override or global config)."""
        with self._lock:
            if self._asr_language_override:
                return self._asr_language_override
            return self._config.asr.language.strip() or "zh"

    @property
    def asr_prompt(self) -> str:
        """Per-session manual ASR hotwords / glossary context prompt."""
        with self._lock:
            return self._asr_prompt

    @property
    def bound_glossary_prompt(self) -> str:
        """Hotwords prompt derived from glossaries bound to the active media or its library root."""
        return self.bound_glossary_prompt_for(self.current_media_key)

    @property
    def effective_asr_prompt(self) -> str:
        """Combined bound-glossary + manual ASR hotwords prompt forwarded to prompt-capable engines."""
        return self.effective_asr_prompt_for(self.current_media_key)

    @property
    def last_error(self) -> str:
        with self._lock:
            return self._last_error

    @property
    def last_sse_error(self) -> str:
        with self._lock:
            return self._last_sse_error

    @contextlib.contextmanager
    def _borrow_media_store(self) -> Iterator[MediaStore]:
        """Yield a thread-safe `MediaStore` handle for the current thread.

        Reuses `self._media_store` on its creator thread (and for `:memory:` stores),
        reuses the persistent consumer-thread `MediaStore` while running on
        `_event_consumer_thread`, and opens a short-lived `MediaStore(db_path)` closed
        with `checkpoint=False` on occasional ad-hoc worker threads.
        """
        if self._store_db_path is None:
            with self._memory_store_lock:
                yield self._media_store
            return
        if threading.get_ident() == self._store_owner_thread_id:
            yield self._media_store
            return
        persistent = getattr(self._thread_local, "media_store", None)
        if isinstance(persistent, MediaStore):
            yield persistent
            return
        worker_store = MediaStore(self._store_db_path)
        try:
            yield worker_store
        finally:
            worker_store.close(checkpoint=False)

    @contextlib.contextmanager
    def _borrow_glossary_store(self) -> Iterator[GlossaryStore | None]:
        """Yield a thread-safe `GlossaryStore` handle (or `None` when glossary binding is unwired)."""
        if self._glossary_store is None:
            yield None
            return
        if threading.get_ident() == self._store_owner_thread_id or self._glossary_db_path is None:
            yield self._glossary_store
            return
        worker_store = GlossaryStore(self._glossary_db_path)
        try:
            yield worker_store
        finally:
            worker_store.close(checkpoint=False)

    def add_roots_listener(self, cb: Callable[[list[LibraryRoot]], None]) -> None:
        self._roots_listeners.append(cb)

    def add_library_listener(self, cb: Callable[[], None]) -> None:
        self._library_listeners.append(cb)

    def add_media_loaded_listener(
        self,
        cb: Callable[[MediaFileEntry, Path | None, list[TranscriptSegment]], None],
    ) -> None:
        self._media_loaded_listeners.append(cb)

    def add_playback_listener(
        self,
        cb: Callable[[PlaybackSnapshot, int, TranscriptSegment | None], None],
    ) -> None:
        self._playback_listeners.append(cb)

    def add_segment_appended_listener(
        self,
        cb: Callable[[str, TranscriptSegment, float, int, int], None],
    ) -> None:
        self._segment_appended_listeners.append(cb)

    def add_segments_appended_listener(
        self,
        cb: Callable[[str, list[TranscriptSegment], float, int, int], None],
    ) -> None:
        """Subscribe to flushed batches of streaming segments `(media_key, segments, ratio, processed_ms, total_ms)`."""
        self._segments_appended_listeners.append(cb)

    def add_asr_state_listener(self, cb: Callable[[AsrStateSnapshot], None]) -> Callable[[], None]:
        self._asr_state_listeners.append(cb)

        def _unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._asr_state_listeners.remove(cb)

        return _unsubscribe

    def add_translation_state_listener(
        self,
        cb: Callable[[TranslationStateSnapshot], None],
    ) -> Callable[[], None]:
        """Subscribe to AI polish/translation progress and failure snapshots."""
        self._translation_state_listeners.append(cb)

        def _unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._translation_state_listeners.remove(cb)

        return _unsubscribe

    def add_segments_updated_listener(
        self,
        cb: Callable[[str, list[TranscriptSegment]], None],
    ) -> Callable[[], None]:
        """Subscribe to full `(media_key, segments)` refreshes after batch translation, edit, or revert."""
        self._segments_updated_listeners.append(cb)

        def _unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._segments_updated_listeners.remove(cb)

        return _unsubscribe

    def add_display_mode_listener(
        self,
        cb: Callable[[SubtitleDisplayMode], None],
    ) -> Callable[[], None]:
        """Subscribe to `SubtitleDisplayMode` changes."""
        self._display_mode_listeners.append(cb)

        def _unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._display_mode_listeners.remove(cb)

        return _unsubscribe

    def add_asr_options_listener(self, cb: Callable[[str, str], None]) -> None:
        """Subscribe to `(effective_language, prompt)` updates triggered by UI or glossary hub."""
        self._asr_options_listeners.append(cb)

    def add_glossary_bindings_listener(self, cb: Callable[[], None]) -> None:
        """Subscribe to glossary binding updates for UI synchronization."""
        self._glossary_bindings_listeners.append(cb)

    def add_error_listener(self, cb: Callable[[str], None]) -> None:
        self._error_listeners.append(cb)

    def _emit_error(self, message: str) -> None:
        if self._closed:
            return
        logger.error("Subtitle Studio error: %s", message)
        with self._lock:
            self._last_error = message
            listeners = list(self._error_listeners)
        for cb in listeners:
            cb(message)

    def _emit_library_changed(self) -> None:
        if self._closed:
            return
        with self._lock:
            listeners = list(self._library_listeners)
        for cb in listeners:
            cb()

    def _emit_roots_changed(self) -> None:
        if self._closed:
            return
        roots = self.list_library_roots()
        with self._lock:
            listeners = list(self._roots_listeners)
        for cb in listeners:
            cb(roots)

    def _emit_asr_state(self) -> None:
        if self._closed:
            return
        with self._lock:
            snap = self._asr_state
            listeners = list(self._asr_state_listeners)
        for cb in listeners:
            cb(snap)

    def _emit_translation_state(self) -> None:
        if self._closed:
            return
        with self._lock:
            snap = self._translation_state
            listeners = list(self._translation_state_listeners)
        for cb in listeners:
            cb(snap)

    def _emit_segments_updated(self, media_key: str, segments: Sequence[TranscriptSegment]) -> None:
        if self._closed:
            return
        copied = list(segments)
        with self._lock:
            listeners = list(self._segments_updated_listeners)
        for cb in listeners:
            cb(media_key, list(copied))

    def _notify_active_playback_caption_if_current(self, media_key: str) -> None:
        with self._lock:
            if media_key != self._current_media_key:
                return
            snap = self._playback_snapshot
            idx = self._active_segment_index
            if not (0 <= idx < len(self._current_segments)):
                idx = find_active_segment_index(self._current_segments, snap.position_ms)
                self._active_segment_index = idx
            seg = self._current_segments[idx] if 0 <= idx < len(self._current_segments) else None
        for cb in list(self._playback_listeners):
            cb(snap, idx, seg)

    def _emit_asr_options(self) -> None:
        with self._lock:
            lang = self._asr_language_override or (self._config.asr.language.strip() or "zh")
            prompt = self._asr_prompt
        for cb in list(self._asr_options_listeners):
            cb(lang, prompt)

    def _emit_glossary_bindings_changed(self) -> None:
        for cb in list(self._glossary_bindings_listeners):
            cb()

    def set_asr_language(self, lang: str | None) -> str:
        """Set per-session source language override (`None`/empty resets to global setting)."""
        cleaned = "" if lang is None else str(lang).strip().lower()
        with self._lock:
            self._asr_language_override = cleaned or None
            effective = self._asr_language_override or (self._config.asr.language.strip() or "zh")
        self._emit_asr_options()
        return effective

    def set_asr_prompt(self, prompt: str | None) -> str:
        """Set per-session ASR hotwords / glossary prompt (normalized, bounded <= 4096 chars)."""
        cleaned = normalize_session_asr_prompt(prompt)
        with self._lock:
            self._asr_prompt = cleaned
        self._emit_asr_options()
        return cleaned

    # ------------------------------------------------------------------
    # Shared Glossary Hub Binding Helpers (via `wield.core.glossary_store`)
    # ------------------------------------------------------------------

    def list_available_glossaries(self) -> list[GlossarySet]:
        """List all persisted glossaries from shared `workspace.db`."""
        with self._borrow_glossary_store() as gstore:
            if gstore is None:
                return []
            return gstore.list_glossaries()

    def media_root_id_for(self, media_key: str | None = None) -> str | None:
        """Resolve the library `root_id` owning `media_key` (or the active media)."""
        target_key = media_key if media_key is not None else self.current_media_key
        if not target_key:
            return None
        with self._borrow_media_store() as mstore:
            return mstore.get_media_root_id(target_key)

    def list_effective_glossaries(
        self,
        media_key: str | None = None,
        *,
        root_id: str | None = None,
    ) -> list[GlossarySet]:
        """Return effective glossaries bound to `media_key` (and its library `root_id`)."""
        with self._borrow_glossary_store() as gstore:
            if gstore is None:
                return []
            target_key = media_key if media_key is not None else (self.current_media_key or "")
            eff_root = root_id if root_id is not None else (self.media_root_id_for(target_key) if target_key else None)
            if not target_key and not eff_root:
                return []
            return gstore.list_effective_glossaries_for_media(target_key, root_id=eff_root)

    def list_bound_glossary_ids(self, scope_kind: GlossaryScopeKind, scope_key: str) -> list[str]:
        """Return ordered glossary IDs explicitly bound to `(scope_kind, scope_key)`."""
        if not scope_key.strip():
            return []
        with self._borrow_glossary_store() as gstore:
            if gstore is None:
                return []
            return [b.glossary_id for b in gstore.list_bindings(scope_kind=scope_kind, scope_key=scope_key)]

    def bind_glossary(
        self,
        scope_kind: GlossaryScopeKind,
        scope_key: str,
        glossary_id: str,
        *,
        priority: int = 0,
    ) -> GlossaryBinding | None:
        """Bind `glossary_id` to a media file or library root and notify UI listeners."""
        with self._borrow_glossary_store() as gstore:
            if gstore is None:
                return None
            binding = gstore.bind_glossary(scope_kind, scope_key, glossary_id, priority=priority)
        self._emit_glossary_bindings_changed()
        self._emit_asr_options()
        return binding

    def unbind_glossary(self, scope_kind: GlossaryScopeKind, scope_key: str, glossary_id: str) -> bool:
        """Remove a specific glossary binding and notify UI listeners."""
        with self._borrow_glossary_store() as gstore:
            if gstore is None:
                return False
            removed = gstore.unbind_glossary(scope_kind, scope_key, glossary_id)
        if removed:
            self._emit_glossary_bindings_changed()
            self._emit_asr_options()
        return removed

    def set_single_bound_glossary(
        self,
        scope_kind: GlossaryScopeKind,
        scope_key: str,
        glossary_id: str | None,
    ) -> GlossaryBinding | None:
        """Set or clear the single glossary bound to `(scope_kind, scope_key)`."""
        cleaned_key = scope_key.strip()
        if not cleaned_key:
            return None
        with self._borrow_glossary_store() as gstore:
            if gstore is None:
                return None
            gstore.clear_bindings(scope_kind, cleaned_key)
            binding: GlossaryBinding | None = None
            if glossary_id and glossary_id.strip():
                binding = gstore.bind_glossary(scope_kind, cleaned_key, glossary_id.strip(), priority=0)
        self._emit_glossary_bindings_changed()
        self._emit_asr_options()
        return binding

    def bound_glossary_prompt_for(
        self,
        media_key: str | None = None,
        *,
        root_id: str | None = None,
        max_chars: int = DEFAULT_ASR_HOTWORDS_MAX_CHARS,
    ) -> str:
        """Build deduplicated ASR hotwords prompt from effective glossaries bound to `media_key`/`root_id`."""
        with self._borrow_glossary_store() as gstore:
            if gstore is None:
                return ""
            target_key = media_key if media_key is not None else (self.current_media_key or "")
            eff_root = root_id if root_id is not None else (self.media_root_id_for(target_key) if target_key else None)
            if not target_key and not eff_root:
                return ""
            entries = gstore.get_effective_entries_for_media(target_key, root_id=eff_root, only_enabled=True)
            if not entries:
                return ""
            return build_asr_hotwords_prompt(entries, max_chars=max_chars, only_enabled=True)

    def effective_asr_prompt_for(
        self,
        media_key: str | None = None,
        *,
        root_id: str | None = None,
    ) -> str:
        """Merge bound-glossary ASR hotwords with manual session hotwords for `media_key`."""
        bound = self.bound_glossary_prompt_for(media_key, root_id=root_id)
        return merge_asr_hotwords_prompts(bound, self.asr_prompt, max_chars=MAX_ASR_PROMPT_CHARS)

    # ------------------------------------------------------------------
    # Dependency Readiness & Config Helpers
    # ------------------------------------------------------------------

    def check_readiness(self) -> DependencyReadiness:
        if self._readiness_checker is not None:
            return self._readiness_checker()
        return inspect_studio_dependencies(self._paths, self._config)

    def check_asr_dependencies(self) -> DependencyReadiness:
        """Inspect playback & ASR dependency readiness (including `whisper_torch` CUDA env)."""
        return self.check_readiness()

    def active_asr_summary(self) -> tuple[str, str, str]:
        """Return `(model_id, display_name, engine_label)` for the active configured ASR model."""
        return describe_active_asr_model(self._config)

    def _default_engine(self) -> AsrEngineKind:
        try:
            return AsrEngineKind(self._config.asr.default_engine)
        except ValueError:
            return AsrEngineKind.SENSEVOICE

    def _default_model_id(self, engine: AsrEngineKind) -> str:
        if engine.value == self._config.asr.default_engine and self._config.asr.default_model_id.strip():
            return self._config.asr.default_model_id.strip()
        return DEFAULT_MODEL_ID_BY_ENGINE.get(engine, "sensevoice-small-int8")

    def _persist_config(self) -> None:
        if self._config_manager is None:
            return
        with contextlib.suppress(OSError):
            self._config_manager.save(self._config)

    def _ensure_gateway_client(self) -> AsrGatewayClient:
        if self._gateway_client is None:
            self._gateway_client = HttpAsrGatewayClient(paths=self._paths)
        return self._gateway_client

    def _ensure_llm_client(self) -> LlmGatewayClient:
        with self._lock:
            if self._llm_client is None:
                self._llm_client = HttpLlmGatewayClient(paths=self._paths)
                self._injected_llm_client = False
            return self._llm_client

    # ------------------------------------------------------------------
    # Library Roots & Media Queries
    # ------------------------------------------------------------------

    def list_library_roots(self) -> list[LibraryRoot]:
        return self._media_store.list_library_roots()

    def add_library_root(
        self,
        root_path: Path | str,
        *,
        label: str | None = None,
        persist_config: bool = True,
    ) -> LibraryRoot:
        root = self._media_store.register_library_root(root_path, label=label)
        if root.root_path not in self._config.subtitle_studio.library_roots:
            updated_roots = [*self._config.subtitle_studio.library_roots, root.root_path]
            self._config.subtitle_studio.library_roots = updated_roots
        self._config.subtitle_studio.last_opened_root = root.root_path
        if persist_config:
            self._persist_config()
        self._emit_roots_changed()
        return root

    def remove_library_root(self, root_id: str, *, delete_media: bool = True) -> bool:
        existing = self._media_store.get_library_root(root_id)
        if delete_media:
            with self._lock:
                candidate_keys = set(self._failed_translation_batches.keys()) | set(
                    self._last_translation_options.keys()
                )
                if self._translation_state.media_key:
                    candidate_keys.add(self._translation_state.media_key)
            targeted_keys = [k for k in candidate_keys if self.media_root_id_for(k) == root_id]
            if targeted_keys:
                self._cancel_translation_if_targeted(targeted_keys)
        removed = self._media_store.remove_library_root(root_id, delete_media=delete_media)
        if existing is not None:
            self._config.subtitle_studio.library_roots = [
                p for p in self._config.subtitle_studio.library_roots if p != existing.root_path
            ]
            if self._config.subtitle_studio.last_opened_root == existing.root_path:
                self._config.subtitle_studio.last_opened_root = (
                    self._config.subtitle_studio.library_roots[0] if self._config.subtitle_studio.library_roots else ""
                )
            self._persist_config()
        if removed:
            self._emit_roots_changed()
            self._emit_library_changed()
        return removed

    def scan_root_sync(
        self,
        root_path: Path | str,
        *,
        extensions: Sequence[str] = DEFAULT_MEDIA_EXTENSIONS,
        on_progress: Callable[[int], None] | None = None,
    ) -> ScanResult:
        """Synchronously scan `root_path` into `MediaStore` and notify library listeners."""
        result = self._media_store.scan_directory(root_path, extensions=extensions, on_progress=on_progress)
        self._emit_roots_changed()
        self._emit_library_changed()
        return result

    def sync_scanned_records(
        self,
        root_path: Path | str,
        records: Sequence[ScannedMediaRecord],
    ) -> ScanResult:
        """Apply worker-enumerated records into `MediaStore` and refresh listeners."""
        result = self._media_store.sync_scanned_records(root_path, records)
        self._emit_roots_changed()
        self._emit_library_changed()
        return result

    def query_media_page(
        self,
        *,
        root_id: str | None = None,
        query: str = "",
        status: TranscriptStatus | str | None = None,
        ext: str | None = None,
        sort_by: MediaSortField = "rel_path",
        descending: bool = False,
        limit: int = 200,
        offset: int = 0,
    ) -> list[MediaFileEntry]:
        return self._media_store.query_media_files(
            root_id=root_id,
            query=query,
            status=status,
            ext=ext,
            sort_by=sort_by,
            descending=descending,
            limit=limit,
            offset=offset,
        )

    def count_media(
        self,
        *,
        root_id: str | None = None,
        query: str = "",
        status: TranscriptStatus | str | None = None,
        ext: str | None = None,
    ) -> int:
        return self._media_store.count_media_files(
            root_id=root_id,
            query=query,
            status=status,
            ext=ext,
        )

    # ------------------------------------------------------------------
    # Media Loading, Playback Control & Subtitle Seeking
    # ------------------------------------------------------------------

    def bind_video_surface(self, wid: int | None) -> bool:
        """Start/bind playback backend to native `wid` when desktop-hosted and `mpv` is ready."""
        if not self._injected_player:
            if os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen":
                return False
            readiness = self.check_readiness()
            if not readiness.is_playback_ready:
                return False
        try:
            self._player.start(wid=wid)
        except (FileNotFoundError, MediaPlayerError, OSError) as exc:
            self._emit_error(str(exc))
            return False
        return True

    def _arm_seek_guard_locked(self, target_ms: int, *, pin_segment_idx: int = -1) -> None:
        self._pending_seek_target_ms = max(0, int(target_ms))
        self._pending_seek_deadline = time.monotonic() + SEEK_GUARD_WINDOW_SEC
        if pin_segment_idx >= 0:
            self._post_seek_pin_idx = int(pin_segment_idx)
            self._post_seek_pin_deadline = time.monotonic() + max(SEEK_GUARD_WINDOW_SEC, 0.8)
        else:
            self._post_seek_pin_idx = -1
            self._post_seek_pin_deadline = 0.0

    def _clear_seek_guard_locked(self, *, clear_pin: bool = True) -> None:
        self._pending_seek_target_ms = None
        self._pending_seek_deadline = 0.0
        if clear_pin:
            self._post_seek_pin_idx = -1
            self._post_seek_pin_deadline = 0.0

    def _set_current_segments_locked(self, segments: Sequence[TranscriptSegment]) -> None:
        self._current_segments = list(segments)
        self._current_segment_pos_by_index = {seg.index: pos for pos, seg in enumerate(self._current_segments)}

    def _find_segment_index_for_segment_locked(self, segment: TranscriptSegment, target_ms: int) -> int:
        mapped_pos = self._current_segment_pos_by_index.get(segment.index)
        if mapped_pos is not None and 0 <= mapped_pos < len(self._current_segments):
            cand = self._current_segments[mapped_pos]
            if cand.index == segment.index and cand.start_ms == segment.start_ms:
                return mapped_pos
        if 0 <= segment.index < len(self._current_segments):
            cand = self._current_segments[segment.index]
            if cand.index == segment.index and cand.start_ms == segment.start_ms:
                return segment.index
        for pos, candidate in enumerate(self._current_segments):
            if candidate.index == segment.index and candidate.start_ms == segment.start_ms:
                return pos
        return find_active_segment_index(self._current_segments, target_ms)

    def open_media(
        self,
        media_key: str,
        *,
        autoplay: bool = False,
        seek_ms: int | None = None,
        wid: int | None = None,
    ) -> MediaFileEntry | None:
        """Load `media_key` metadata + persisted subtitles and request playback backend load."""
        self.flush_pending_events()
        entry = self._media_store.get_media_file(media_key)
        if entry is None:
            return None
        media_path = self._media_store.get_media_path(media_key)
        segments = self._media_store.get_segments(media_key)

        target_pos = max(0, int(seek_ms)) if seek_ms is not None else 0
        initial_active_idx = find_active_segment_index(segments, target_pos) if segments else -1

        with self._lock:
            self._current_media_key = media_key
            self._current_media = entry
            self._current_media_path = media_path
            self._set_current_segments_locked(segments)
            self._active_segment_index = initial_active_idx
            if seek_ms is not None:
                self._arm_seek_guard_locked(target_pos)
                self._playback_snapshot = replace(self._playback_snapshot, position_ms=target_pos)
            else:
                self._clear_seek_guard_locked()

        for cb in list(self._media_loaded_listeners):
            cb(entry, media_path, list(segments))

        if media_path is not None:
            can_invoke_player = self._injected_player or (
                os.environ.get("QT_QPA_PLATFORM", "").strip().lower() != "offscreen"
                and self.check_readiness().is_playback_ready
            )
            if can_invoke_player:
                try:
                    if wid is not None and not self._player.is_running:
                        self._player.start(wid=wid)
                    if seek_ms is not None:
                        with self._lock:
                            self._arm_seek_guard_locked(target_pos)
                            self._playback_snapshot = replace(self._playback_snapshot, position_ms=target_pos)
                    self._player.load_file(media_path, autoplay=autoplay)
                    if seek_ms is not None:
                        with self._lock:
                            self._arm_seek_guard_locked(target_pos)
                            self._playback_snapshot = replace(self._playback_snapshot, position_ms=target_pos)
                            self._in_seek_dispatch += 1
                        try:
                            self._player.seek_ms(target_pos, exact=True)
                        finally:
                            with self._lock:
                                self._in_seek_dispatch = max(0, self._in_seek_dispatch - 1)
                except (FileNotFoundError, MediaPlayerError, OSError) as exc:
                    with self._lock:
                        self._clear_seek_guard_locked()
                    self._emit_error(str(exc))

        # Ensure listeners observe the active segment immediately after load/seek.
        with self._lock:
            snap = self._playback_snapshot
            idx = self._active_segment_index
            seg = self._current_segments[idx] if 0 <= idx < len(self._current_segments) else None
        for cb in list(self._playback_listeners):
            cb(snap, idx, seg)

        return entry

    def _on_player_snapshot(self, snapshot: PlaybackSnapshot) -> None:
        with self._lock:
            if self._in_seek_dispatch > 0:
                self._seek_dispatch_notified = True
            effective_snapshot = snapshot
            is_sync_optimistic_echo = self._in_seek_dispatch > 0 and not isinstance(
                self._player, MockMediaPlayerBackend
            )
            player_still_guarding = bool(getattr(self._player, "has_active_seek_guard", False))
            if self._pending_seek_target_ms is not None:
                target_ms = self._pending_seek_target_ms
                if snapshot.state in {PlaybackState.IDLE, PlaybackState.ENDED, PlaybackState.ERROR}:
                    self._clear_seek_guard_locked()
                elif (
                    not is_sync_optimistic_echo
                    and not player_still_guarding
                    and (
                        abs(snapshot.position_ms - target_ms) <= SEEK_GUARD_TOLERANCE_MS
                        or time.monotonic() >= self._pending_seek_deadline
                    )
                ):
                    self._clear_seek_guard_locked(clear_pin=False)
                elif abs(snapshot.position_ms - target_ms) > SEEK_GUARD_TOLERANCE_MS:
                    # Stale in-flight pre-seek `time-pos` from async backend: preserve target position
                    # while accepting non-position updates (state/duration/volume/speed/muted).
                    effective_snapshot = replace(snapshot, position_ms=target_ms)

            self._playback_snapshot = effective_snapshot
            active_idx = find_active_segment_index(self._current_segments, effective_snapshot.position_ms)
            if (
                self._pending_seek_target_ms is not None
                and effective_snapshot.position_ms == self._pending_seek_target_ms
                and 0 <= self._active_segment_index < len(self._current_segments)
            ):
                pinned = self._current_segments[self._active_segment_index]
                if pinned.start_ms <= effective_snapshot.position_ms <= pinned.end_ms:
                    active_idx = self._active_segment_index
            if self._post_seek_pin_idx >= 0:
                if (
                    snapshot.state in {PlaybackState.IDLE, PlaybackState.ENDED, PlaybackState.ERROR}
                    or time.monotonic() >= self._post_seek_pin_deadline
                    or self._post_seek_pin_idx >= len(self._current_segments)
                ):
                    self._post_seek_pin_idx = -1
                    self._post_seek_pin_deadline = 0.0
                else:
                    pinned = self._current_segments[self._post_seek_pin_idx]
                    pos_ms = effective_snapshot.position_ms
                    guard_released = (
                        self._pending_seek_target_ms is None
                        and not is_sync_optimistic_echo
                        and not player_still_guarding
                    )
                    if pinned.start_ms - 350 <= pos_ms < pinned.start_ms:
                        # Exact `mpv` seeks can land 10-40ms before a cue's `start_ms` on an audio/video
                        # frame boundary; hold the clicked highlight steady instead of flickering `-1 -> K`.
                        active_idx = self._post_seek_pin_idx
                    elif not guard_released and pinned.start_ms <= pos_ms <= pinned.end_ms:
                        # Sync optimistic seek echo / active backend guard must NOT prematurely release
                        # the pin before real post-seek `time-pos` from `mpv.exe` arrives.
                        active_idx = self._post_seek_pin_idx
                    elif guard_released and pos_ms >= pinned.start_ms:
                        self._post_seek_pin_idx = -1
                        self._post_seek_pin_deadline = 0.0
            self._active_segment_index = active_idx
            active_seg = self._current_segments[active_idx] if 0 <= active_idx < len(self._current_segments) else None
            media_key = self._current_media_key
            current_entry = self._current_media

        if (
            media_key is not None
            and current_entry is not None
            and effective_snapshot.duration_ms > 0
            and current_entry.duration_ms != effective_snapshot.duration_ms
        ):
            persisted = False
            try:
                with self._borrow_media_store() as store:
                    store.update_media_duration(media_key, effective_snapshot.duration_ms)
                persisted = True
            except Exception:
                persisted = False
            if persisted:
                with self._lock:
                    if self._current_media_key == media_key and self._current_media is not None:
                        self._current_media = replace(self._current_media, duration_ms=effective_snapshot.duration_ms)

        for cb in list(self._playback_listeners):
            cb(effective_snapshot, active_idx, active_seg)

    def jump_to_segment(self, segment: TranscriptSegment, *, autoplay: bool = True) -> None:
        """Seek accurately to `segment.start_ms` (`exact=True`) and start/resume playback."""
        with self._lock:
            target_ms = max(0, int(segment.start_ms))
            if self._playback_snapshot.duration_ms > 0:
                target_ms = min(target_ms, self._playback_snapshot.duration_ms)
            idx = self._find_segment_index_for_segment_locked(segment, target_ms)
            self._arm_seek_guard_locked(target_ms, pin_segment_idx=idx)
            next_state = (
                PlaybackState.PLAYING
                if autoplay and self._playback_snapshot.media_path
                else self._playback_snapshot.state
            )
            self._playback_snapshot = replace(
                self._playback_snapshot,
                position_ms=target_ms,
                state=next_state,
            )
            self._active_segment_index = idx
            optimistic_seg = self._current_segments[idx] if 0 <= idx < len(self._current_segments) else segment
            self._in_seek_dispatch += 1

        try:
            self._player.seek_ms(target_ms, exact=True)
            if autoplay and self._player.snapshot.state != PlaybackState.PLAYING:
                self._player.play()
        except (FileNotFoundError, MediaPlayerError, OSError) as exc:
            with self._lock:
                self._clear_seek_guard_locked()
            self._emit_error(str(exc))
        finally:
            with self._lock:
                self._in_seek_dispatch = max(0, self._in_seek_dispatch - 1)

        with self._lock:
            self._active_segment_index = idx
            snap = self._playback_snapshot
            active_seg = self._current_segments[idx] if 0 <= idx < len(self._current_segments) else optimistic_seg
        for cb in list(self._playback_listeners):
            cb(snap, idx, active_seg)

    def jump_to_search_hit(
        self,
        hit: SubtitleSearchHit,
        *,
        autoplay: bool = True,
        wid: int | None = None,
    ) -> bool:
        """Load the hit's recording (if needed) and seek straight to `hit.start_ms` (`exact=True`)."""
        target_ms = max(0, int(hit.start_ms))
        with self._lock:
            same_file = self._current_media_key == hit.media_key
        if not same_file:
            loaded = self.open_media(hit.media_key, autoplay=autoplay, seek_ms=target_ms, wid=wid)
            if loaded is None:
                return False
            # Ensure highlight pins cleanly to the exact segment index of the hit.
            with self._lock:
                idx = self._find_segment_index_for_hit(hit)
                if idx >= 0:
                    self._active_segment_index = idx
                snap = self._playback_snapshot
                seg = self._current_segments[idx] if 0 <= idx < len(self._current_segments) else None
            for cb in list(self._playback_listeners):
                cb(snap, idx, seg)
            return True

        with self._lock:
            if self._playback_snapshot.duration_ms > 0:
                target_ms = min(target_ms, self._playback_snapshot.duration_ms)
            idx = self._find_segment_index_for_hit(hit)
            self._arm_seek_guard_locked(target_ms, pin_segment_idx=idx)
            next_state = (
                PlaybackState.PLAYING
                if autoplay and self._playback_snapshot.media_path
                else self._playback_snapshot.state
            )
            self._playback_snapshot = replace(
                self._playback_snapshot,
                position_ms=target_ms,
                state=next_state,
            )
            if idx >= 0:
                self._active_segment_index = idx
            self._in_seek_dispatch += 1

        try:
            self._player.seek_ms(target_ms, exact=True)
            if autoplay and self._player.snapshot.state != PlaybackState.PLAYING:
                self._player.play()
        except (FileNotFoundError, MediaPlayerError, OSError) as exc:
            with self._lock:
                self._clear_seek_guard_locked()
            self._emit_error(str(exc))
            return False
        finally:
            with self._lock:
                self._in_seek_dispatch = max(0, self._in_seek_dispatch - 1)

        with self._lock:
            if idx >= 0:
                self._active_segment_index = idx
            snap = self._playback_snapshot
            seg = self._current_segments[idx] if 0 <= idx < len(self._current_segments) else None
        for cb in list(self._playback_listeners):
            cb(snap, idx, seg)
        return True

    def _find_segment_index_for_hit(self, hit: SubtitleSearchHit) -> int:
        mapped_pos = self._current_segment_pos_by_index.get(hit.segment_index)
        if mapped_pos is not None and 0 <= mapped_pos < len(self._current_segments):
            cand = self._current_segments[mapped_pos]
            if cand.index == hit.segment_index and cand.start_ms == hit.start_ms:
                return mapped_pos
        for i, seg in enumerate(self._current_segments):
            if seg.index == hit.segment_index and seg.start_ms == hit.start_ms:
                return i
        return find_active_segment_index(self._current_segments, hit.start_ms)

    def step_subtitle(self, direction: int, *, autoplay: bool = True) -> TranscriptSegment | None:
        """Jump to previous (`direction < 0`) or next (`direction > 0`) subtitle segment."""
        with self._lock:
            segments = list(self._current_segments)
            pos_ms = self._playback_snapshot.position_ms
        target = find_adjacent_segment(segments, pos_ms, direction)
        if target is None:
            return None
        self.jump_to_segment(target, autoplay=autoplay)
        return target

    def play(self) -> None:
        with contextlib.suppress(FileNotFoundError, MediaPlayerError, OSError):
            self._player.play()

    def pause(self) -> None:
        with contextlib.suppress(FileNotFoundError, MediaPlayerError, OSError):
            self._player.pause()

    def toggle_pause(self) -> None:
        with contextlib.suppress(FileNotFoundError, MediaPlayerError, OSError):
            self._player.toggle_pause()

    def seek_ms(self, position_ms: int, *, exact: bool = True) -> None:
        with self._lock:
            target_ms = max(0, int(position_ms))
            if self._playback_snapshot.duration_ms > 0:
                target_ms = min(target_ms, self._playback_snapshot.duration_ms)
            self._arm_seek_guard_locked(target_ms)
            self._playback_snapshot = replace(self._playback_snapshot, position_ms=target_ms)
            idx = find_active_segment_index(self._current_segments, target_ms)
            self._active_segment_index = idx
            optimistic_snap = self._playback_snapshot
            optimistic_seg = self._current_segments[idx] if 0 <= idx < len(self._current_segments) else None
            self._in_seek_dispatch += 1
            self._seek_dispatch_notified = False

        player_notified = False
        try:
            self._player.seek_ms(target_ms, exact=exact)
        except (FileNotFoundError, MediaPlayerError, OSError):
            with self._lock:
                self._clear_seek_guard_locked()
        else:
            with self._lock:
                player_notified = self._seek_dispatch_notified
        finally:
            with self._lock:
                self._in_seek_dispatch = max(0, self._in_seek_dispatch - 1)

        if not player_notified:
            for cb in list(self._playback_listeners):
                cb(optimistic_snap, idx, optimistic_seg)

    def step_ms(self, delta_ms: int) -> None:
        with self._lock:
            target_ms = max(0, self._playback_snapshot.position_ms + int(delta_ms))
            if self._playback_snapshot.duration_ms > 0:
                target_ms = min(target_ms, self._playback_snapshot.duration_ms)
            self._arm_seek_guard_locked(target_ms)
            self._playback_snapshot = replace(self._playback_snapshot, position_ms=target_ms)
            idx = find_active_segment_index(self._current_segments, target_ms)
            self._active_segment_index = idx
            optimistic_snap = self._playback_snapshot
            optimistic_seg = self._current_segments[idx] if 0 <= idx < len(self._current_segments) else None
            self._in_seek_dispatch += 1
            self._seek_dispatch_notified = False

        player_notified = False
        try:
            self._player.step_ms(int(delta_ms))
        except (FileNotFoundError, MediaPlayerError, OSError):
            with self._lock:
                self._clear_seek_guard_locked()
        else:
            with self._lock:
                player_notified = self._seek_dispatch_notified
        finally:
            with self._lock:
                self._in_seek_dispatch = max(0, self._in_seek_dispatch - 1)

        if not player_notified:
            for cb in list(self._playback_listeners):
                cb(optimistic_snap, idx, optimistic_seg)

    def set_speed(self, speed: float) -> None:
        clamped = float(speed)
        self._config.subtitle_studio.default_speed = max(0.25, min(4.0, clamped))
        with contextlib.suppress(FileNotFoundError, MediaPlayerError, OSError, ValueError):
            self._player.set_speed(clamped)

    def step_speed(self, direction: int) -> float:
        next_speed = step_speed(self._player.snapshot.speed, direction)
        self.set_speed(next_speed)
        return next_speed

    def set_volume(self, volume: int) -> None:
        with contextlib.suppress(FileNotFoundError, MediaPlayerError, OSError):
            self._player.set_volume(int(volume))

    def set_muted(self, muted: bool) -> None:
        with contextlib.suppress(FileNotFoundError, MediaPlayerError, OSError):
            self._player.set_muted(bool(muted))

    def toggle_mute(self) -> None:
        self.set_muted(not self._player.snapshot.muted)

    # ------------------------------------------------------------------
    # Cross-File Mandarin FTS5 Search & SRT/TXT Export
    # ------------------------------------------------------------------

    def search_all_subtitles(
        self,
        query: str,
        *,
        root_id: str | None = None,
        limit: int = 200,
    ) -> list[SubtitleSearchHit]:
        cleaned = query.strip()
        if not cleaned:
            return []
        self.flush_pending_events()
        return self._media_store.search_subtitles(cleaned, root_id=root_id, limit=limit)

    def export_current_subtitles(
        self,
        output_path: Path | None = None,
        *,
        fmt: SubtitleExportVariant = "srt",
        include_timestamps: bool = False,
    ) -> Path:
        """Export the active recording's subtitles atomically to `.srt`, `.txt`, or bilingual `.srt`/`.ass`."""
        self.flush_pending_events()
        with self._lock:
            segments = list(self._current_segments)
            current = self._current_media

        title = Path(current.display_name).stem if current is not None else "subtitles"
        content, suffix = export_subtitles_variant(
            segments,
            fmt=fmt,
            include_timestamps=include_timestamps,
            title=title,
        )

        if output_path is None:
            out_dir = default_export_dir(self._paths)
            target = out_dir / f"{title}{suffix}"
        else:
            target = Path(output_path)

        atomic_write_text(target, content)
        return target

    def export_media_subtitles(
        self,
        media_key: str,
        output_path: Path | None = None,
        *,
        fmt: SubtitleExportVariant = "srt",
        include_timestamps: bool = False,
    ) -> Path:
        """Export any indexed recording's cached subtitles (works even if its source video was deleted)."""
        self.flush_pending_events()
        with self._borrow_media_store() as store:
            entry = store.get_media_file(media_key)
            segments = store.get_segments(media_key)
        title = Path(entry.display_name).stem if entry is not None else "subtitles"
        content, suffix = export_subtitles_variant(
            segments,
            fmt=fmt,
            include_timestamps=include_timestamps,
            title=title,
        )
        if output_path is None:
            out_dir = default_export_dir(self._paths)
            target = out_dir / f"{title}{suffix}"
        else:
            target = Path(output_path)
        atomic_write_text(target, content)
        return target

    # ------------------------------------------------------------------
    # Bilingual AI Polish & Translation, Inline Edit & Revert
    # ------------------------------------------------------------------

    def is_media_actively_translating(self, media_key: str) -> bool:
        """Return True iff an AI polish/translation task is currently running for `media_key`."""
        with self._lock:
            return bool(media_key and self._translation_state.active and self._translation_state.media_key == media_key)

    def _effective_llm_config(self) -> LlmConfig:
        cfg_llm = self._config.llm
        if not cfg_llm.providers and self._config_manager is not None:
            with contextlib.suppress(Exception):
                loaded = self._config_manager.load()
                if loaded.llm.providers:
                    self._config.llm = loaded.llm
                    return loaded.llm
        return cfg_llm

    def _resolve_translation_provider_and_options(
        self,
        options: TranslationOptions | None,
    ) -> tuple[LlmProviderEntry | None, TranslationOptions, str]:
        llm_cfg = self._effective_llm_config()
        enabled_providers = [p for p in llm_cfg.providers if p.enabled]
        if not enabled_providers:
            return (
                None,
                options or TranslationOptions(),
                "尚未配置可用的大模型（LLM）服务，请前往「设置中心 → 大模型（LLM）服务」添加提供商",
            )

        with self._lock:
            override_pid = self._selected_translation_provider_id
            override_model = self._selected_translation_model
        requested_pid = (
            options.provider_id.strip()
            if options is not None and options.provider_id.strip()
            else (override_pid or llm_cfg.default_translation_provider_id.strip())
        )
        provider: LlmProviderEntry | None = None
        if requested_pid:
            for cand in enabled_providers:
                if cand.provider_id == requested_pid:
                    provider = cand
                    break
            if provider is None:
                return (
                    None,
                    options or TranslationOptions(),
                    f"未找到已启用的 LLM 提供商「{requested_pid}」，请检查「设置中心 → 大模型（LLM）服务」配置",
                )
        else:
            provider = enabled_providers[0]

        if options is not None and options.model.strip():
            eff_model = options.model.strip()
        elif override_pid and provider.provider_id == override_pid and override_model:
            eff_model = override_model
        else:
            eff_model = provider.model.strip()
        if not eff_model:
            return (
                None,
                options or TranslationOptions(),
                f"LLM 提供商「{provider.display_name}」尚未指定模型名称，请在设置中填写模型 ID",
            )

        eff_src_lang = self.effective_asr_language
        default_src_lang = eff_src_lang if eff_src_lang and eff_src_lang != "auto" else "ja"
        if options is None:
            resolved_opts = TranslationOptions(
                provider_id=provider.provider_id,
                model=eff_model,
                mode=llm_cfg.translation_mode,
                prompt_style=llm_cfg.prompt_style,
                batch_size=llm_cfg.batch_size,
                context_window=llm_cfg.context_window,
                enable_reflection=llm_cfg.enable_reflection,
                resume_unfinished=True,
                target_indices=None,
                source_language=default_src_lang,
                target_language="zh-CN",
            )
        else:
            resolved_opts = TranslationOptions(
                provider_id=provider.provider_id,
                model=eff_model,
                mode=options.mode,
                prompt_style=options.prompt_style,
                batch_size=max(1, int(options.batch_size)),
                context_window=max(0, int(options.context_window)),
                enable_reflection=bool(options.enable_reflection),
                resume_unfinished=bool(options.resume_unfinished),
                target_indices=options.target_indices,
                source_language=options.source_language.strip() or default_src_lang,
                target_language=options.target_language.strip() or "zh-CN",
            )
        return provider, resolved_opts, ""

    def _effective_glossary_entries_for_media(self, media_key: str) -> list[GlossaryEntry]:
        with self._borrow_glossary_store() as gstore:
            if gstore is None:
                return []
            root_id = self.media_root_id_for(media_key)
            return gstore.get_effective_entries_for_media(media_key, root_id=root_id, only_enabled=True)

    def _start_translation_run(
        self,
        *,
        media_key: str | None,
        options: TranslationOptions | None,
        only_batch_indices: Sequence[int] | None = None,
    ) -> bool:
        target_key = media_key if media_key is not None else self.current_media_key
        if not target_key:
            self._emit_error("请先从左侧视频目录选择一个音视频文件")
            return False

        if self.is_media_actively_transcribing(target_key):
            self._emit_error("该视频正在进行离线字幕识别，请等待转写完成后再执行 AI 润色与翻译")
            return False

        with self._lock:
            if self._closed:
                return False
            if self._translation_state.active or (
                self._translation_thread is not None and self._translation_thread.is_alive()
            ):
                self._emit_error("已有正在进行的 AI 润色与翻译任务，请等待完成或先取消当前任务")
                return False

        with self._borrow_media_store() as store:
            existing_segments = store.get_segments(target_key)
        if not existing_segments:
            self._emit_error("当前视频尚未生成字幕，请先执行离线语音识别")
            return False

        provider, resolved_opts, err_msg = self._resolve_translation_provider_and_options(options)
        if provider is None:
            self._emit_error(err_msg)
            return False

        client = self._ensure_llm_client()
        glossary_entries = self._effective_glossary_entries_for_media(target_key)
        cancel_event = threading.Event()
        batch_filter = tuple(int(i) for i in only_batch_indices) if only_batch_indices is not None else None

        initial_snapshot = TranslationStateSnapshot(
            active=True,
            media_key=target_key,
            mode=resolved_opts.mode,
            completed_batches=0,
            total_batches=0,
            completed_segments=0,
            total_segments=len(existing_segments),
            failed_batch_indices=(),
            status_text="正在启动 AI 润色与翻译...",
        )

        with self._lock:
            if self._closed or self._translation_state.active:
                return False
            self._translation_cancel = cancel_event
            self._translation_state = initial_snapshot
            self._last_translation_options[target_key] = resolved_opts

            def _on_state(snap: TranslationStateSnapshot) -> None:
                with self._lock:
                    self._translation_state = snap
                    if not snap.active:
                        self._failed_translation_batches[target_key] = snap.failed_batch_indices
                self._emit_translation_state()

            def _on_segments(updated_key: str, updated_segs: list[TranscriptSegment]) -> None:
                is_current = False
                with self._lock:
                    if updated_key == self._current_media_key:
                        self._set_current_segments_locked(updated_segs)
                        is_current = True
                self._emit_segments_updated(updated_key, updated_segs)
                if is_current:
                    self._notify_active_playback_caption_if_current(updated_key)

            def _worker() -> None:
                final_snap: TranslationStateSnapshot | None = None
                try:
                    final_snap = self._translator.translate_media(
                        media_key=target_key,
                        provider=provider,
                        options=resolved_opts,
                        client=client,
                        store_context=self._borrow_media_store,
                        glossary_entries=glossary_entries,
                        cancel_event=cancel_event,
                        on_state_change=_on_state,
                        on_segments_updated=_on_segments,
                        only_batch_indices=batch_filter,
                    )
                except Exception as exc:
                    err = f"AI 润色与翻译任务异常中止：{exc}"
                    final_snap = TranslationStateSnapshot(
                        active=False,
                        media_key=target_key,
                        mode=resolved_opts.mode,
                        status_text=err,
                        error_message=err,
                    )
                    _on_state(final_snap)
                finally:
                    with self._lock:
                        if self._translation_cancel is cancel_event:
                            self._translation_cancel = None
                        if self._translation_thread is threading.current_thread():
                            self._translation_thread = None
                    self._emit_library_changed()
                    if final_snap is not None and final_snap.error_message and not final_snap.cancelled:
                        self._emit_error(final_snap.error_message)

            worker = threading.Thread(
                target=_worker,
                name="wield-subtitle-translation",
                daemon=True,
            )
            self._translation_thread = worker

        self._emit_translation_state()
        worker.start()
        return True

    def start_translation(
        self,
        media_key: str | None = None,
        *,
        options: TranslationOptions | None = None,
    ) -> bool:
        """Start background 2-stage AI Japanese polish & anime-radio Chinese translation."""
        return self._start_translation_run(media_key=media_key, options=options)

    def cancel_translation(self) -> bool:
        """Request graceful cancellation of the currently active subtitle translation run."""
        with self._lock:
            cancel_event = self._translation_cancel
            active = self._translation_state.active
            if cancel_event is None and not active:
                return False
            if cancel_event is not None:
                cancel_event.set()
            self._translation_state = replace(
                self._translation_state,
                cancelled=True,
                status_text="正在取消 AI 润色与翻译...",
            )
        self._emit_translation_state()
        return True

    def wait_for_translation(self, timeout_sec: float = 10.0) -> bool:
        """Wait up to `timeout_sec` for any active background translation thread to finish."""
        with self._lock:
            thread = self._translation_thread
        if thread is None or thread is threading.current_thread():
            return True
        thread.join(timeout=max(0.0, float(timeout_sec)))
        return not thread.is_alive()

    def translation_state_for_media(self, media_key: str | None) -> TranslationStateSnapshot:
        """Return the active translation state (if running) or failed-batch state strictly for `media_key`."""
        with self._lock:
            if self._translation_state.active:
                return self._translation_state
            if not media_key:
                return TranslationStateSnapshot()
            failed = self._failed_translation_batches.get(media_key, ())
            if not failed:
                return TranslationStateSnapshot()
            if self._translation_state.media_key == media_key and self._translation_state.failed_batch_indices:
                return self._translation_state
            return TranslationStateSnapshot(
                active=False,
                media_key=media_key,
                failed_batch_indices=failed,
                status_text=f"AI 翻译存在 {len(failed)} 个失败批次（可点击「重试」）",
            )

    def _cancel_translation_if_targeted(
        self,
        media_keys: Collection[str],
        *,
        wait_timeout_sec: float = 1.5,
    ) -> bool:
        target_set = {k for k in media_keys if k}
        if not target_set:
            return False
        stale_state_cleared = False
        with self._lock:
            active_key = self._translation_state.media_key if self._translation_state.active else ""
            is_targeted = bool(active_key and active_key in target_set)
            for k in target_set:
                self._failed_translation_batches.pop(k, None)
                self._last_translation_options.pop(k, None)
            if not is_targeted and self._translation_state.media_key in target_set:
                self._translation_state = TranslationStateSnapshot()
                stale_state_cleared = True
        if stale_state_cleared:
            self._emit_translation_state()
        if not is_targeted:
            return False
        self.cancel_translation()
        self.wait_for_translation(timeout_sec=wait_timeout_sec)
        with self._lock:
            for k in target_set:
                self._failed_translation_batches.pop(k, None)
                self._last_translation_options.pop(k, None)
            if not self._translation_state.active and self._translation_state.media_key in target_set:
                self._translation_state = TranslationStateSnapshot()
        self._emit_translation_state()
        return True

    def retry_failed_translation_batches(self, media_key: str | None = None) -> bool:
        """Re-run only the failed batch indices from the most recent translation attempt."""
        with self._lock:
            if media_key is not None:
                target_key: str | None = media_key
            elif self._current_media_key:
                target_key = self._current_media_key
            else:
                target_key = self._translation_state.media_key or None
            if not target_key:
                return False
            failed_indices = self._failed_translation_batches.get(target_key, ())
            if not failed_indices and self._translation_state.media_key == target_key:
                failed_indices = self._translation_state.failed_batch_indices
            saved_opts = self._last_translation_options.get(target_key)
        if not failed_indices:
            return False

        retry_opts = (
            replace(saved_opts, resume_unfinished=False)
            if saved_opts is not None
            else TranslationOptions(resume_unfinished=False)
        )
        return self._start_translation_run(
            media_key=target_key,
            options=retry_opts,
            only_batch_indices=failed_indices,
        )

    def retranslate_segments(
        self,
        segment_indices: Sequence[int],
        *,
        options: TranslationOptions | None = None,
    ) -> bool:
        """Re-polish / re-translate a specific subset of `segment_indices` on the current media."""
        cleaned_indices = tuple(sorted({int(idx) for idx in segment_indices}))
        if not cleaned_indices:
            return False
        target_key = self.current_media_key
        if not target_key:
            self._emit_error("请先从左侧视频目录选择一个音视频文件")
            return False

        llm_cfg = self._effective_llm_config()
        base_opts = (
            options
            if options is not None
            else TranslationOptions(
                provider_id=llm_cfg.default_translation_provider_id,
                mode=llm_cfg.translation_mode,
                prompt_style=llm_cfg.prompt_style,
                batch_size=llm_cfg.batch_size,
                context_window=llm_cfg.context_window,
                enable_reflection=llm_cfg.enable_reflection,
            )
        )
        targeted_opts = replace(
            base_opts,
            target_indices=cleaned_indices,
            resume_unfinished=False,
        )
        return self._start_translation_run(media_key=target_key, options=targeted_opts)

    def edit_segment_text(
        self,
        segment_index: int,
        *,
        polished_text: str | None = None,
        translated_text: str | None = None,
    ) -> TranscriptSegment | None:
        """Persist manual inline edits to one segment's polished/translated text and refresh UI & FTS5."""
        target_key = self.current_media_key
        if not target_key:
            return None
        with self._borrow_media_store() as store:
            updated = store.update_single_segment_text(
                target_key,
                int(segment_index),
                polished_text=polished_text,
                translated_text=translated_text,
            )
            if updated is None:
                return None
            all_segments = store.get_segments(target_key)

        with self._lock:
            if target_key == self._current_media_key:
                self._set_current_segments_locked(all_segments)
        self._emit_segments_updated(target_key, all_segments)
        self._notify_active_playback_caption_if_current(target_key)
        return updated

    def revert_segment_to_raw(self, segment_index: int) -> TranscriptSegment | None:
        """Revert one segment back to raw ASR text (clearing polish/translation & re-indexing FTS5)."""
        target_key = self.current_media_key
        if not target_key:
            return None
        seg_idx = int(segment_index)
        with self._borrow_media_store() as store:
            reverted_count = store.revert_segments_to_raw(target_key, [seg_idx])
            if reverted_count <= 0:
                return None
            all_segments = store.get_segments(target_key)

        reverted_seg: TranscriptSegment | None = None
        for seg in all_segments:
            if seg.index == seg_idx:
                reverted_seg = seg
                break
        with self._lock:
            if target_key == self._current_media_key:
                self._set_current_segments_locked(all_segments)
        self._emit_segments_updated(target_key, all_segments)
        self._notify_active_playback_caption_if_current(target_key)
        return reverted_seg

    # ------------------------------------------------------------------
    # Subtitle Cache Inspection, Orphan Cleanup & Database Compaction
    # ------------------------------------------------------------------

    def inspect_subtitle_cache(self) -> tuple[SubtitleCacheSummary, list[CachedTranscriptEntry]]:
        cache_dir = self._paths.cache if self._paths is not None else None
        with self._borrow_media_store() as store:
            return store.inspect_subtitle_cache(cache_dir=cache_dir)

    def summarize_subtitle_cache(self) -> SubtitleCacheSummary:
        summary, _ = self.inspect_subtitle_cache()
        return summary

    def list_cached_transcripts(
        self,
        *,
        only_missing_source: bool = False,
        include_empty_missing: bool = False,
    ) -> list[CachedTranscriptEntry]:
        with self._borrow_media_store() as store:
            return store.list_cached_transcripts(
                only_missing_source=only_missing_source,
                include_empty_missing=include_empty_missing,
            )

    def is_media_actively_transcribing(self, media_key: str) -> bool:
        with self._lock:
            return bool(media_key and self._active_asr_job_id is not None and self._active_asr_media_key == media_key)

    def is_media_queued(self, media_key: str) -> bool:
        with self._lock:
            return bool(media_key and media_key in self._asr_queue)

    def clear_media_transcript(self, media_key: str) -> int:
        """Delete cached subtitles for `media_key` while keeping its `media_files` row.

        Refuses to clear a recording that is currently actively being transcribed by L1.
        """
        if self.is_media_actively_transcribing(media_key):
            return 0
        self._cancel_translation_if_targeted((media_key,))
        self.flush_pending_events()
        with self._borrow_media_store() as store:
            deleted = store.clear_transcript(media_key)
            refreshed = store.get_media_file(media_key)
        reloaded: tuple[MediaFileEntry, Path | None] | None = None
        with self._lock:
            if media_key == self._current_media_key:
                self._set_current_segments_locked(())
                self._active_segment_index = -1
                if refreshed is not None:
                    self._current_media = refreshed
                    reloaded = (refreshed, self._current_media_path)
        if reloaded is not None:
            for cb in list(self._media_loaded_listeners):
                cb(reloaded[0], reloaded[1], [])
        self._emit_library_changed()
        return deleted

    def delete_media_entries(self, media_keys: Sequence[str]) -> int:
        """Delete indexed media rows and cascaded subtitle caches, skipping any actively transcribing item."""
        with self._lock:
            active_key = self._active_asr_media_key if self._active_asr_job_id is not None else None
        target_set = {k for k in media_keys if k and k != active_key}
        if not target_set:
            return 0
        self._cancel_translation_if_targeted(target_set)
        self.flush_pending_events()
        queue_changed = False
        with self._lock:
            before_q = len(self._asr_queue)
            self._asr_queue = [k for k in self._asr_queue if k not in target_set]
            queue_changed = len(self._asr_queue) != before_q
            unpaused = self._sync_empty_pause_guard_locked()
            if queue_changed or unpaused:
                next_status = "" if (unpaused and not self._asr_state.active) else self._asr_state.status_text
                self._asr_state = replace(
                    self._asr_state,
                    queue_length=len(self._asr_queue),
                    queue_paused=self._asr_queue_paused,
                    status_text=next_status,
                )
                queue_changed = True
        with self._borrow_media_store() as store:
            deleted = store.delete_media_entries(list(target_set))
        with self._lock:
            if self._current_media_key in target_set:
                self._current_media_key = None
                self._current_media = None
                self._current_media_path = None
                self._set_current_segments_locked(())
                self._active_segment_index = -1
        self._emit_library_changed()
        if queue_changed:
            self._emit_asr_state()
        return deleted

    def _is_player_holding_media(self, media_key: str, media_path: Path | None) -> bool:
        with self._lock:
            is_current = bool(media_key and media_key == self._current_media_key)
            cur_path_norm = _normalize_path_key(self._current_media_path)
        snap = self._player.snapshot
        player_path_norm = _normalize_path_key(snap.media_path)
        target_path_norm = _normalize_path_key(media_path)
        player_active = self._player.is_running or bool(player_path_norm) or snap.state != PlaybackState.IDLE
        if target_path_norm and player_path_norm and target_path_norm == player_path_norm:
            return True
        if is_current and player_active:
            return True
        return bool(target_path_norm and is_current and cur_path_norm == target_path_norm and player_active)

    def release_media_for_delete(
        self,
        media_key: str,
        media_path: Path | None = None,
        *,
        wait_timeout_sec: float = 1.5,
    ) -> bool:
        """Stop (and escalate to closing) the playback backend if it holds `media_key` / `media_path`."""
        resolved_path = media_path
        if resolved_path is None and media_key:
            with self._borrow_media_store() as store:
                resolved_path = store.get_media_path(media_key)
        if not self._is_player_holding_media(media_key, resolved_path):
            return False

        with self._lock:
            self._clear_seek_guard_locked()

        try:
            self._player.stop()
        except (FileNotFoundError, MediaPlayerError, OSError):
            with contextlib.suppress(Exception):
                self._player.close()
            return True

        timeout = max(0.0, float(wait_timeout_sec))
        deadline = time.monotonic() + timeout
        while self._player.is_running and (
            self._player.snapshot.state != PlaybackState.IDLE or bool(self._player.snapshot.media_path)
        ):
            if time.monotonic() >= deadline:
                with contextlib.suppress(Exception):
                    self._player.close()
                return True
            time.sleep(0.02)

        # Real `mpv.exe` handles IPC `stop` asynchronously after optimistic IDLE update;
        # wait briefly so the demuxer closes its Win32 file handle before moving to Recycle Bin.
        if (
            isinstance(self._player, MpvSubprocessPlayer)
            and not self._injected_player
            and self._player.is_running
            and timeout > 0.0
        ):
            time.sleep(min(0.08, timeout))
        return True

    def delete_source_files(
        self,
        media_keys: Sequence[str],
        *,
        trash_handler: Callable[[Path], TrashResult] | None = None,
    ) -> SourceFileDeleteSummary:
        """Safely move local source media files to the OS Recycle Bin and remove their DB entries.

        Guards active ASR jobs, dequeues pending items first, releases `mpv.exe` file handles
        (escalating to `player.close()` if Windows reports `file_locked` right after stopping),
        and removes SQLite rows only when trashing succeeds or the file is already missing on disk.
        """
        dedup_keys = list(dict.fromkeys(str(k).strip() for k in media_keys if isinstance(k, str) and str(k).strip()))
        if not dedup_keys:
            return SourceFileDeleteSummary(
                requested_count=0,
                deleted_count=0,
                missing_removed_count=0,
                skipped_active_asr_count=0,
                failed_count=0,
                items=(),
            )

        with self._borrow_media_store() as store:
            entries_map = store.get_media_files_by_keys(dedup_keys)
            paths_map: dict[str, Path | None] = {k: store.get_media_path(k) for k in dedup_keys}

        active_asr_keys: set[str] = set()
        removed_from_queue_keys: set[str] = set()
        queue_changed = False
        with self._lock:
            active_key = self._active_asr_media_key if self._active_asr_job_id is not None else None
            for k in dedup_keys:
                if active_key and k == active_key:
                    active_asr_keys.add(k)
            non_active_set = {k for k in dedup_keys if k not in active_asr_keys}
            if non_active_set:
                before_q = len(self._asr_queue)
                removed_from_queue_keys = {k for k in self._asr_queue if k in non_active_set}
                if removed_from_queue_keys:
                    self._asr_queue = [k for k in self._asr_queue if k not in non_active_set]
                unpaused = self._sync_empty_pause_guard_locked()
                if len(self._asr_queue) != before_q or unpaused:
                    next_status = "" if (unpaused and not self._asr_state.active) else self._asr_state.status_text
                    self._asr_state = replace(
                        self._asr_state,
                        queue_length=len(self._asr_queue),
                        queue_paused=self._asr_queue_paused,
                        status_text=next_status,
                    )
                    queue_changed = True

        if non_active_set := {k for k in dedup_keys if k not in active_asr_keys}:
            self._cancel_translation_if_targeted(non_active_set)

        effective_trash: Callable[[Path], TrashResult] = (
            trash_handler if trash_handler is not None else move_path_to_trash
        )
        is_real_mpv = isinstance(self._player, MpvSubprocessPlayer) and not self._injected_player

        def _invoke_trash(target_path: Path) -> TrashResult:
            try:
                return effective_trash(target_path)
            except OSError as exc:
                return TrashResult(ok=False, error=str(exc), error_code="trash_failed")

        results: list[SourceFileDeleteItemResult] = []
        db_keys_to_delete: list[str] = []

        for k in dedup_keys:
            entry = entries_map.get(k)
            media_path = paths_map.get(k)
            display_name = entry.display_name if entry is not None else (media_path.name if media_path else k)
            was_queued = k in removed_from_queue_keys

            if k in active_asr_keys or self.is_media_actively_transcribing(k):
                results.append(
                    SourceFileDeleteItemResult(
                        media_key=k,
                        path=media_path,
                        display_name=display_name,
                        deleted=False,
                        skipped_active_asr=True,
                        removed_from_queue=was_queued,
                        error="该视频正在进行离线字幕识别，无法删除源文件，请先取消识别任务",
                        error_code="active_asr",
                    )
                )
                continue

            released_player = self.release_media_for_delete(k, media_path)

            if media_path is None:
                if entry is not None:
                    db_keys_to_delete.append(k)
                results.append(
                    SourceFileDeleteItemResult(
                        media_key=k,
                        path=None,
                        display_name=display_name,
                        deleted=True,
                        already_missing=True,
                        removed_from_queue=was_queued,
                        released_player=released_player,
                    )
                )
                continue

            trash_res = _invoke_trash(media_path)
            if not trash_res.ok and trash_res.error_code == "file_locked" and released_player:
                if is_real_mpv:
                    time.sleep(0.12)
                trash_res = _invoke_trash(media_path)
                if not trash_res.ok and trash_res.error_code == "file_locked" and self._player.is_running:
                    with contextlib.suppress(Exception):
                        self._player.close()
                    if is_real_mpv:
                        time.sleep(0.15)
                    trash_res = _invoke_trash(media_path)

            if trash_res.ok:
                if entry is not None:
                    db_keys_to_delete.append(k)
                results.append(
                    SourceFileDeleteItemResult(
                        media_key=k,
                        path=media_path,
                        display_name=display_name,
                        deleted=True,
                        already_missing=False,
                        removed_from_queue=was_queued,
                        released_player=released_player,
                        trashed_path=trash_res.trashed_path,
                    )
                )
            elif trash_res.error_code == "not_found":
                if entry is not None:
                    db_keys_to_delete.append(k)
                results.append(
                    SourceFileDeleteItemResult(
                        media_key=k,
                        path=media_path,
                        display_name=display_name,
                        deleted=True,
                        already_missing=True,
                        removed_from_queue=was_queued,
                        released_player=released_player,
                    )
                )
            else:
                results.append(
                    SourceFileDeleteItemResult(
                        media_key=k,
                        path=media_path,
                        display_name=display_name,
                        deleted=False,
                        already_missing=False,
                        removed_from_queue=was_queued,
                        released_player=released_player,
                        error=_format_trash_error_zh(trash_res.error_code, trash_res.error),
                        error_code=trash_res.error_code,
                    )
                )

        deleted_key_set: set[str] = {item.media_key for item in results if item.deleted}
        if db_keys_to_delete:
            with self._borrow_media_store() as store:
                store.delete_media_entries(db_keys_to_delete)

        cleared_active = False
        if deleted_key_set:
            with self._lock:
                if self._current_media_key in deleted_key_set:
                    self._current_media_key = None
                    self._current_media = None
                    self._current_media_path = None
                    self._set_current_segments_locked(())
                    self._active_segment_index = -1
                    self._clear_seek_guard_locked()
                    cleared_active = True

        if db_keys_to_delete or cleared_active:
            self._emit_library_changed()
        if queue_changed:
            self._emit_asr_state()

        deleted_count = sum(1 for item in results if item.deleted and not item.already_missing)
        missing_removed_count = sum(1 for item in results if item.deleted and item.already_missing)
        skipped_active_asr_count = sum(1 for item in results if item.skipped_active_asr)
        failed_count = sum(1 for item in results if not item.deleted and not item.skipped_active_asr)

        return SourceFileDeleteSummary(
            requested_count=len(dedup_keys),
            deleted_count=deleted_count,
            missing_removed_count=missing_removed_count,
            skipped_active_asr_count=skipped_active_asr_count,
            failed_count=failed_count,
            items=tuple(results),
        )

    def purge_missing_source_media(
        self,
        *,
        media_keys: Sequence[str] | None = None,
        vacuum: bool = False,
    ) -> int:
        """Remove missing-source entries (and their orphaned subtitle caches) with optional `VACUUM`."""
        with self._borrow_media_store() as store:
            missing = store.list_cached_transcripts(only_missing_source=True, include_empty_missing=True)
        missing_keys = {item.media_key for item in missing}
        targets = [k for k in media_keys if k in missing_keys] if media_keys is not None else list(missing_keys)
        if not targets:
            return 0
        deleted = self.delete_media_entries(targets)
        if vacuum and deleted > 0:
            self.compact_subtitle_database()
        return deleted

    def compact_subtitle_database(self) -> tuple[int, int]:
        """Checkpoint WAL and run `VACUUM` on `workspace.db` to reclaim freed disk space."""
        with self._borrow_media_store() as store:
            return store.compact_database()

    def clear_temp_cache_dir(self) -> int:
        """Remove temporary files inside `paths.cache` without touching models, envs, or `workspace.db`."""
        if self._paths is None:
            return 0
        cache_dir = self._paths.cache.resolve()
        if not cache_dir.is_dir():
            return 0
        reclaimed = 0
        try:
            entries = list(cache_dir.iterdir())
        except OSError:
            return 0
        for child in entries:
            try:
                resolved = child.resolve()
                if not resolved.is_relative_to(cache_dir):
                    continue
                if child.is_symlink() or child.is_file():
                    reclaimed += max(0, int(child.stat().st_size)) if child.is_file() else 0
                    child.unlink(missing_ok=True)
                elif child.is_dir():
                    for sub in child.rglob("*"):
                        if sub.is_file() and not sub.is_symlink():
                            with contextlib.suppress(OSError):
                                reclaimed += max(0, int(sub.stat().st_size))
                    shutil.rmtree(child, ignore_errors=True)
            except OSError:
                continue
        return reclaimed

    # ------------------------------------------------------------------
    # Serial Offline ASR Queue & Live SSE Streaming Ingestion
    # ------------------------------------------------------------------

    def _mark_job_finalized_locked(self, job_id: str) -> bool:
        """Mark `job_id` finalized once; returns False if already finalized (prevents duplicate history/state)."""
        if not job_id:
            return True
        if job_id in self._finalized_job_ids:
            return False
        if len(self._finalized_job_ids) >= 512:
            self._finalized_job_ids.clear()
        self._finalized_job_ids.add(job_id)
        return True

    def _record_asr_history(
        self,
        *,
        job_id: str,
        media_key: str,
        status: Literal["completed", "failed", "cancelled"],
        segment_count: int = 0,
        detail: str = "",
        display_name: str = "",
    ) -> None:
        resolved_name = display_name
        if not resolved_name and media_key:
            with contextlib.suppress(Exception), self._borrow_media_store() as store:
                entry = store.get_media_file(media_key)
                if entry is not None:
                    resolved_name = entry.display_name
        finished_utc = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        with self._lock:
            self._job_history_seq += 1
            seq = self._job_history_seq
            self._asr_history.appendleft(
                AsrTaskHistoryEntry(
                    job_id=job_id or f"asr-{uuid.uuid4().hex[:8]}",
                    media_key=media_key,
                    display_name=resolved_name or media_key or "未命名视频",
                    engine=self._active_asr_engine,
                    model_id=self._active_asr_model_id,
                    status=status,
                    segment_count=max(0, int(segment_count)),
                    detail=detail,
                    finished_at=finished_utc,
                    history_seq=seq,
                )
            )

    def active_asr_context(self) -> tuple[AsrStateSnapshot, MediaFileEntry | None, AsrEngineKind, str]:
        """Return `(asr_state, active_media_entry, active_engine, active_model_id)` for task queue UI."""
        with self._lock:
            snap = self._asr_state
            active_key = self._active_asr_media_key or snap.media_key
            engine = self._active_asr_engine
            model_id = self._active_asr_model_id
        entry: MediaFileEntry | None = None
        if snap.active and active_key:
            with contextlib.suppress(Exception), self._borrow_media_store() as store:
                entry = store.get_media_file(active_key)
        return snap, entry, engine, model_id

    def list_asr_queue_entries(self) -> list[AsrQueueEntry]:
        """Return ordered metadata for every pending recording in the serial ASR queue."""
        with self._lock:
            queued_keys = list(self._asr_queue)
        if not queued_keys:
            return []
        with self._borrow_media_store() as store:
            entries_map = store.get_media_files_by_keys(queued_keys)
        out: list[AsrQueueEntry] = []
        for idx, key in enumerate(queued_keys):
            entry = entries_map.get(key)
            out.append(
                AsrQueueEntry(
                    queue_index=idx,
                    media_key=key,
                    display_name=entry.display_name if entry is not None else key,
                    rel_path=entry.rel_path if entry is not None else "",
                    duration_ms=entry.duration_ms if entry is not None else None,
                    transcript_status=entry.transcript_status if entry is not None else TranscriptStatus.UNTRANSCRIBED,
                    segment_count=entry.segment_count if entry is not None else 0,
                )
            )
        return out

    def list_asr_history(self) -> list[AsrTaskHistoryEntry]:
        with self._lock:
            return list(self._asr_history)

    def clear_asr_history(self) -> None:
        with self._lock:
            self._asr_history.clear()
        self._emit_asr_state()

    def _sync_empty_pause_guard_locked(self) -> bool:
        """Auto-clear `_asr_queue_paused` whenever both active job and pending queue are empty."""
        if self._asr_queue_paused and self._active_asr_job_id is None and not self._asr_queue:
            self._asr_queue_paused = False
            return True
        return False

    def remove_from_asr_queue(self, media_keys: Sequence[str]) -> int:
        """Remove specified pending `media_keys` from the serial ASR queue without interrupting active job."""
        target_set = {k for k in media_keys if k}
        if not target_set:
            return 0
        with self._lock:
            before = len(self._asr_queue)
            self._asr_queue = [k for k in self._asr_queue if k not in target_set]
            removed = before - len(self._asr_queue)
            unpaused = self._sync_empty_pause_guard_locked()
            if removed > 0 or unpaused:
                next_status = "" if (unpaused and not self._asr_state.active) else self._asr_state.status_text
                self._asr_state = replace(
                    self._asr_state,
                    queue_length=len(self._asr_queue),
                    queue_paused=self._asr_queue_paused,
                    status_text=next_status,
                )
        if removed > 0 or unpaused:
            self._emit_asr_state()
        return removed

    def move_asr_queue_item(
        self,
        media_key: str,
        *,
        target_index: int | None = None,
        delta: int = 0,
    ) -> bool:
        """Reorder a pending ASR item by absolute `target_index` (e.g. `0` for top) or relative `delta`."""
        with self._lock:
            if media_key not in self._asr_queue:
                return False
            cur_idx = self._asr_queue.index(media_key)
            if target_index is not None:
                dst = max(0, min(len(self._asr_queue) - 1, int(target_index)))
            else:
                dst = max(0, min(len(self._asr_queue) - 1, cur_idx + int(delta)))
            if dst == cur_idx:
                return False
            self._asr_queue.pop(cur_idx)
            self._asr_queue.insert(dst, media_key)
        self._emit_asr_state()
        return True

    def clear_asr_queue(self) -> int:
        """Remove all pending items from the serial ASR queue while letting any active job finish."""
        with self._lock:
            cleared = len(self._asr_queue)
            self._asr_queue.clear()
            unpaused = self._sync_empty_pause_guard_locked()
            if cleared == 0 and not unpaused:
                return 0
            next_status = (
                "" if (not self._asr_state.active and not self._asr_queue_paused) else self._asr_state.status_text
            )
            self._asr_state = replace(
                self._asr_state,
                queue_length=0,
                queue_paused=self._asr_queue_paused,
                status_text=next_status,
            )
        self._emit_asr_state()
        return cleared

    def pause_asr_queue(self, *, stop_current: bool = False) -> bool:
        """Pause automatic serial ASR queue dispatch without losing pending items.

        - Returns `False` immediately when idle with an empty queue (never latches empty pause).
        - `stop_current=False` (graceful): keeps any active ASR job running to completion and
          halts advancing `_asr_queue` afterward.
        - `stop_current=True` (immediate): cancels the active L1 gateway ASR job to free
          GPU/CPU immediately, re-inserts its recording at index `0` of `_asr_queue` (preserving
          remaining queue order), and clears partial streaming segments via `clear_transcript()`
          so status returns cleanly to `UNTRANSCRIBED` with `segment_count=0` and zero failure
          history entries.
        """
        stopped_job_id: str | None = None
        stopped_media_key: str | None = None
        with self._lock:
            if self._active_asr_job_id is None and not self._asr_queue:
                if self._asr_queue_paused:
                    self._asr_queue_paused = False
                    self._asr_state = replace(self._asr_state, queue_paused=False)
                return False
            was_paused = self._asr_queue_paused
            self._asr_queue_paused = True
            if stop_current and self._active_asr_job_id is not None and self._active_asr_media_key is not None:
                stopped_job_id = self._active_asr_job_id
                stopped_media_key = self._active_asr_media_key
                # Mark finalized FIRST so late SSE `failed`/`cancelled`/`segment` events never mutate state.
                self._mark_job_finalized_locked(stopped_job_id)
                self._active_asr_job_id = None
                self._active_asr_media_key = None
                self._asr_queue = [k for k in self._asr_queue if k != stopped_media_key]
                self._asr_queue.insert(0, stopped_media_key)
                self._asr_state = AsrStateSnapshot(
                    active=False,
                    job_id="",
                    media_key="",
                    progress_ratio=0.0,
                    processed_ms=0,
                    total_ms=0,
                    queue_length=len(self._asr_queue),
                    status_text="队列已暂停 · 当前任务已放回队首",
                    queue_paused=True,
                )
            else:
                if was_paused:
                    return False
                next_status = self._asr_state.status_text if self._asr_state.active else "队列已暂停"
                self._asr_state = replace(
                    self._asr_state,
                    queue_length=len(self._asr_queue),
                    queue_paused=True,
                    status_text=next_status,
                )

        if stopped_job_id is not None and stopped_media_key is not None:
            client = self._ensure_gateway_client()
            with contextlib.suppress(Exception):
                client.cancel_asr_job(stopped_job_id)
            # Drain any in-flight consumer batch after marking `stopped_job_id` finalized so
            # stale partial segments can never write back after `clear_transcript()`.
            self.flush_pending_events()
            refreshed_entry: MediaFileEntry | None = None
            with contextlib.suppress(KeyError), self._borrow_media_store() as store:
                store.clear_transcript(stopped_media_key)
                refreshed_entry = store.get_media_file(stopped_media_key)
            reloaded_current: tuple[MediaFileEntry, Path | None] | None = None
            with self._lock:
                if stopped_media_key == self._current_media_key:
                    self._set_current_segments_locked(())
                    self._active_segment_index = -1
                    if refreshed_entry is not None:
                        self._current_media = refreshed_entry
                        reloaded_current = (refreshed_entry, self._current_media_path)
                    elif self._current_media is not None:
                        reloaded_current = (self._current_media, self._current_media_path)
            if reloaded_current is not None:
                for cb in list(self._media_loaded_listeners):
                    cb(reloaded_current[0], reloaded_current[1], [])
            self._emit_library_changed()
            self._emit_asr_state()
            return True

        self._emit_asr_state()
        return True

    def resume_asr_queue(self, *, start_sse: bool = True) -> bool:
        """Clear queue pause state and immediately start the next queued item if idle."""
        with self._lock:
            was_paused = self._asr_queue_paused
            idle = self._active_asr_job_id is None
            has_queued = len(self._asr_queue) > 0
            if not was_paused and not (idle and has_queued):
                return False
            self._asr_queue_paused = False
            next_status = (
                self._asr_state.status_text
                if self._asr_state.active
                else ("队列已继续，准备识别..." if has_queued else "")
            )
            self._asr_state = replace(
                self._asr_state,
                queue_length=len(self._asr_queue),
                queue_paused=False,
                status_text=next_status,
            )
        self._emit_asr_state()
        if idle and has_queued:
            self._advance_asr_queue(start_sse=start_sse)
        return True

    def retry_asr_media(self, media_key: str, *, start_sse: bool = True) -> bool:
        """Re-enqueue (or immediately start if idle) a failed/cancelled recording."""
        if not media_key:
            return False
        return self.enqueue_batch_transcription([media_key], start_sse=start_sse) > 0

    def start_transcription(
        self,
        media_key: str | None = None,
        *,
        engine: AsrEngineKind | None = None,
        model_id: str | None = None,
        language: str | None = None,
        prompt: str | None = None,
        start_sse: bool = True,
    ) -> str | None:
        """Submit an offline ASR job to the L1 gateway for `media_key` (or active media)."""
        return self._start_transcription_impl(
            media_key=media_key,
            engine=engine,
            model_id=model_id,
            language=language,
            prompt=prompt,
            start_sse=start_sse,
            from_queue=False,
        )

    def _start_transcription_impl(
        self,
        media_key: str | None = None,
        *,
        engine: AsrEngineKind | None = None,
        model_id: str | None = None,
        language: str | None = None,
        prompt: str | None = None,
        start_sse: bool = True,
        from_queue: bool = False,
    ) -> str | None:
        """Internal ASR job submission with atomic queue pop+claim and mid-submit pause/cancel guards."""
        job_id = f"asr-{uuid.uuid4().hex[:12]}"
        should_enqueue_instead = False
        with self._lock:
            if self._closed:
                return None
            if from_queue:
                if self._asr_queue_paused or self._active_asr_job_id is not None or not self._asr_queue:
                    return None
                target_key = self._asr_queue.pop(0)
                eff_engine = engine if engine is not None else self._active_asr_engine
                eff_model_id = model_id if model_id else self._active_asr_model_id
                self._active_asr_job_id = job_id
                self._active_asr_media_key = target_key
                self._active_asr_engine = eff_engine
                self._active_asr_model_id = eff_model_id
                self._job_media_keys[job_id] = target_key
            else:
                eff_engine = engine if engine is not None else self._default_engine()
                eff_model_id = model_id if model_id else self._default_model_id(eff_engine)
                target_key = media_key if media_key is not None else self._current_media_key
                if not target_key:
                    target_key = ""
                elif self._active_asr_job_id is not None:
                    if target_key == self._active_asr_media_key:
                        return self._active_asr_job_id
                    should_enqueue_instead = True
                else:
                    # Claim the active ASR slot atomically under `_lock` to prevent concurrent UI vs queue races.
                    if target_key in self._asr_queue:
                        self._asr_queue = [k for k in self._asr_queue if k != target_key]
                    if self._asr_queue_paused and not self._asr_queue:
                        self._asr_queue_paused = False
                    self._active_asr_job_id = job_id
                    self._active_asr_media_key = target_key
                    self._active_asr_engine = eff_engine
                    self._active_asr_model_id = eff_model_id
                    self._job_media_keys[job_id] = target_key

        if not target_key:
            self._emit_error("请先从左侧视频目录选择一个音视频文件")
            return None

        if should_enqueue_instead:
            self.enqueue_batch_transcription([target_key], engine=engine, start_sse=start_sse)
            return None

        def _is_job_aborted_locked() -> bool:
            return job_id in self._finalized_job_ids or self._active_asr_job_id != job_id

        def _release_claimed_slot(status_text: str = "", *, requeue_front: bool = False) -> bool:
            with self._lock:
                if self._active_asr_job_id != job_id:
                    return False
                self._active_asr_job_id = None
                self._active_asr_media_key = None
                if requeue_front and target_key:
                    self._asr_queue = [k for k in self._asr_queue if k != target_key]
                    self._asr_queue.insert(0, target_key)
                self._sync_empty_pause_guard_locked()
                self._asr_state = AsrStateSnapshot(
                    active=False,
                    queue_length=len(self._asr_queue),
                    status_text=status_text,
                    queue_paused=self._asr_queue_paused,
                )
                return True

        if not self._injected_gateway:
            readiness = self.check_readiness()
            if not readiness.is_asr_ready:
                released = _release_claimed_slot(requeue_front=from_queue)
                if released:
                    self._emit_asr_state()
                detail = readiness.asr_readiness_hint or (
                    f"缺少：{'、'.join(format_missing_asr_dependency_zh(item) for item in readiness.missing_for_asr)}；"
                    "请前往「模型与组件中心」安装。"
                )
                self._emit_error(f"离线语音识别依赖未就绪（{detail}）")
                return None

        with self._borrow_media_store() as store:
            media_path = store.get_media_path(target_key)
        if media_path is None:
            if not _release_claimed_slot("未找到对应的媒体文件路径"):
                return None
            self._record_asr_history(
                job_id=job_id,
                media_key=target_key,
                status="failed",
                detail="未找到对应的媒体文件路径",
            )
            self._emit_asr_state()
            self._emit_error("未找到对应的媒体文件路径")
            self._advance_asr_queue(start_sse=start_sse)
            return None

        with self._lock:
            if _is_job_aborted_locked():
                return None

        self._cancel_translation_if_targeted((target_key,))
        eff_language = (
            language.strip().lower() if language is not None and language.strip() else self.effective_asr_language
        )

        with self._borrow_media_store() as store:
            store.begin_transcription(target_key, eff_engine, eff_model_id)
            with contextlib.suppress(RuntimeError, KeyError):
                store.set_media_translation_status(
                    target_key,
                    "none",
                    model="",
                    source_language=eff_language or "zh",
                )
            refreshed_entry = store.get_media_file(target_key)

        aborted_before_submit = False
        requeued_while_paused = False
        reloaded_current: tuple[MediaFileEntry, Path | None] | None = None
        with self._lock:
            if _is_job_aborted_locked():
                aborted_before_submit = True
                requeued_while_paused = self._asr_queue_paused and target_key in self._asr_queue
            else:
                if target_key == self._current_media_key:
                    self._set_current_segments_locked(())
                    self._active_segment_index = -1
                    if self._current_media is not None:
                        self._current_media = refreshed_entry or self._current_media
                        reloaded_current = (self._current_media, self._current_media_path)
                self._asr_state = AsrStateSnapshot(
                    active=True,
                    job_id=job_id,
                    media_key=target_key,
                    progress_ratio=0.0,
                    processed_ms=0,
                    total_ms=0,
                    queue_length=len(self._asr_queue),
                    status_text="正在提交离线 AI 字幕识别任务...",
                    queue_paused=self._asr_queue_paused,
                )

        if aborted_before_submit:
            with self._lock:
                restarted = self._active_asr_job_id is not None and self._active_asr_media_key == target_key
            if not restarted:
                restored_entry: MediaFileEntry | None = None
                with contextlib.suppress(KeyError), self._borrow_media_store() as store:
                    if requeued_while_paused:
                        store.clear_transcript(target_key)
                    else:
                        store.finish_transcription(target_key, TranscriptStatus.CANCELLED)
                    restored_entry = store.get_media_file(target_key)
                if restored_entry is not None:
                    with self._lock:
                        if target_key == self._current_media_key:
                            self._current_media = restored_entry
                self._emit_library_changed()
            return None

        if reloaded_current is not None:
            for cb in list(self._media_loaded_listeners):
                cb(reloaded_current[0], reloaded_current[1], [])

        client = self._ensure_gateway_client()
        eff_prompt = (
            normalize_session_asr_prompt(prompt) if prompt is not None else self.effective_asr_prompt_for(target_key)
        )
        req = AsrJobRequest(
            job_id=job_id,
            media_path=str(media_path),
            language=eff_language or "zh",
            engine=eff_engine,
            model_id=eff_model_id,
            vad_enabled=bool(self._config.asr.vad_enabled),
            use_forced_aligner=bool(self._config.asr.use_forced_aligner),
            prompt=eff_prompt,
        )
        try:
            progress = client.submit_asr_job(req, media_key=target_key)
        except Exception as exc:
            with self._lock:
                already_finalized = _is_job_aborted_locked()
            if already_finalized:
                return None
            with contextlib.suppress(KeyError), self._borrow_media_store() as store:
                store.finish_transcription(target_key, TranscriptStatus.FAILED)
            _release_claimed_slot(f"提交识别失败：{exc}")
            self._record_asr_history(
                job_id=job_id,
                media_key=target_key,
                status="failed",
                detail=f"提交识别失败：{exc}",
                display_name=refreshed_entry.display_name if refreshed_entry is not None else "",
            )
            self._emit_library_changed()
            self._emit_asr_state()
            self._emit_error(f"无法连接本地 AI 网关提交转写任务：{exc}")
            return None

        resolved_job_id = progress.job_id or job_id
        aborted_mid_submit = False
        with self._lock:
            if _is_job_aborted_locked():
                aborted_mid_submit = True
                # Mark gateway-assigned job_id finalized too so late SSE events never pollute history or state.
                if resolved_job_id:
                    self._mark_job_finalized_locked(resolved_job_id)
            else:
                self._active_asr_job_id = resolved_job_id
                self._job_media_keys[resolved_job_id] = target_key
                self._asr_state = AsrStateSnapshot(
                    active=True,
                    job_id=resolved_job_id,
                    media_key=target_key,
                    progress_ratio=progress.progress_ratio,
                    processed_ms=progress.processed_ms,
                    total_ms=progress.total_ms,
                    queue_length=len(self._asr_queue),
                    status_text="离线 AI 字幕识别进行中...",
                    queue_paused=self._asr_queue_paused,
                )
        if aborted_mid_submit:
            with contextlib.suppress(Exception):
                client.cancel_asr_job(resolved_job_id)
            return None

        self._emit_library_changed()
        self._emit_asr_state()
        if start_sse:
            self.start_sse_listener()
        return resolved_job_id

    def enqueue_batch_transcription(
        self,
        media_keys: Sequence[str],
        *,
        engine: AsrEngineKind | None = None,
        skip_completed: bool = False,
        start_sse: bool = True,
    ) -> int:
        """Append media keys to the serial offline ASR queue and start if idle and not paused."""
        candidates = list(media_keys)
        if skip_completed and candidates:
            with self._borrow_media_store() as store:
                existing_map = store.get_media_files_by_keys(candidates)
            candidates = [
                k
                for k in candidates
                if (entry := existing_map.get(k)) is None
                or (entry.transcript_status != TranscriptStatus.COMPLETED and entry.segment_count <= 0)
            ]

        added = 0
        with self._lock:
            existing = set(self._asr_queue)
            if self._active_asr_media_key:
                existing.add(self._active_asr_media_key)
            for key in candidates:
                if key and key not in existing:
                    self._asr_queue.append(key)
                    existing.add(key)
                    added += 1
            if engine is not None:
                self._active_asr_engine = engine
                self._active_asr_model_id = self._default_model_id(engine)
            idle = self._active_asr_job_id is None
            paused = self._asr_queue_paused
            default_status = (
                f"队列已暂停 · 等待 {len(self._asr_queue)} 个任务"
                if (paused and not self._asr_state.active and len(self._asr_queue) > 0)
                else (f"已加入 {len(self._asr_queue)} 个待识别任务" if added else "")
            )
            self._asr_state = AsrStateSnapshot(
                active=self._asr_state.active,
                job_id=self._asr_state.job_id,
                media_key=self._asr_state.media_key,
                progress_ratio=self._asr_state.progress_ratio,
                processed_ms=self._asr_state.processed_ms,
                total_ms=self._asr_state.total_ms,
                queue_length=len(self._asr_queue),
                status_text=self._asr_state.status_text or default_status,
                queue_paused=paused,
            )
        if added > 0:
            self._emit_asr_state()
        if idle and not paused:
            self._advance_asr_queue(start_sse=start_sse)
        return added

    def _advance_asr_queue(self, *, start_sse: bool = True) -> str | None:
        return self._start_transcription_impl(None, start_sse=start_sse, from_queue=True)

    def cancel_active_transcription(self, *, clear_queue: bool = False) -> bool:
        """Cancel the currently active ASR job via L1 gateway `DELETE /internal/asr/jobs/{id}`.

        When `clear_queue=False`, not paused, and pending items remain in `_asr_queue`,
        automatically advances to the next queued item so single-task cancellation never
        strands the queue. When paused, strictly halts without auto-advancing.
        """
        self.flush_pending_events()
        cleared_while_idle = False
        first_finalization = False
        has_next = False
        with self._lock:
            job_id = self._active_asr_job_id
            media_key = self._active_asr_media_key
            if clear_queue:
                had_queued = len(self._asr_queue) > 0
                was_paused = self._asr_queue_paused
                self._asr_queue.clear()
                if not job_id and (had_queued or was_paused):
                    self._asr_queue_paused = False
                    self._asr_state = replace(
                        self._asr_state,
                        queue_length=0,
                        queue_paused=False,
                        status_text="" if not self._asr_state.active else self._asr_state.status_text,
                    )
                    cleared_while_idle = True
            if not job_id:
                job_to_cancel = None
            else:
                job_to_cancel = job_id
                first_finalization = self._mark_job_finalized_locked(job_id)
                self._active_asr_job_id = None
                self._active_asr_media_key = None
                self._sync_empty_pause_guard_locked()
                has_next = not clear_queue and not self._asr_queue_paused and len(self._asr_queue) > 0
                self._asr_state = AsrStateSnapshot(
                    active=False,
                    job_id="",
                    media_key="",
                    progress_ratio=0.0,
                    processed_ms=0,
                    total_ms=0,
                    queue_length=len(self._asr_queue),
                    status_text="已取消字幕识别",
                    queue_paused=self._asr_queue_paused,
                )

        if job_to_cancel is None:
            if cleared_while_idle:
                self._emit_asr_state()
            return False

        client = self._ensure_gateway_client()
        with contextlib.suppress(Exception):
            client.cancel_asr_job(job_to_cancel)

        self.flush_pending_events()

        refreshed_cancelled: MediaFileEntry | None = None
        if media_key is not None:
            with contextlib.suppress(KeyError), self._borrow_media_store() as store:
                store.finish_transcription(media_key, TranscriptStatus.CANCELLED)
                refreshed_cancelled = store.get_media_file(media_key)
        if refreshed_cancelled is not None and media_key is not None:
            with self._lock:
                if media_key == self._current_media_key:
                    self._current_media = refreshed_cancelled

        if first_finalization and media_key is not None:
            self._record_asr_history(
                job_id=job_to_cancel,
                media_key=media_key,
                status="cancelled",
                detail="用户手动取消",
            )
        self._emit_library_changed()
        self._emit_asr_state()
        if has_next:
            self._advance_asr_queue(start_sse=True)
        return True

    def _ensure_event_consumer_started_locked(self) -> None:
        if self._closed:
            return
        if self._event_consumer_thread is not None and self._event_consumer_thread.is_alive():
            return
        self._consumer_stop.clear()
        thread = threading.Thread(
            target=self._event_consumer_loop,
            name="wield-subtitle-studio-event-consumer",
            daemon=True,
        )
        self._event_consumer_thread = thread
        thread.start()

    def enqueue_gateway_event(self, event: GatewayEvent) -> None:
        """Enqueue a `GatewayEvent` for batched background consumption (O(1) non-blocking)."""
        with self._lock:
            if self._closed:
                return
            self._event_queue.put_nowait(event)
            self._ensure_event_consumer_started_locked()

    def flush_pending_events(self, *, timeout_sec: float = 2.0) -> bool:
        """Wait until all currently queued ASR events and buffered segment batches are persisted."""
        with self._lock:
            consumer = self._event_consumer_thread
            if consumer is None or not consumer.is_alive():
                return True
            if threading.current_thread() is consumer:
                flush_fn = self._consumer_inline_flush
                barrier: _EventFlushBarrier | None = None
            else:
                flush_fn = None
                barrier = _EventFlushBarrier(done=threading.Event())
                self._event_queue.put_nowait(barrier)
        if flush_fn is not None:
            flush_fn()
            return True
        assert barrier is not None
        deadline = time.monotonic() + max(0.05, float(timeout_sec))
        while not barrier.done.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return False
            if not consumer.is_alive():
                return True
            barrier.done.wait(timeout=min(0.05, remaining))
        return True

    def start_sse_listener(self) -> None:
        """Start background ASR event consumer (and standalone SSE stream if not host-managed)."""
        with self._lock:
            if self._closed:
                return
            self._ensure_event_consumer_started_locked()
            if self._external_sse_managed:
                return
            if self._sse_thread is not None and self._sse_thread.is_alive():
                return
            self._sse_stop.clear()
            thread = threading.Thread(
                target=self._sse_worker_loop,
                name="wield-subtitle-studio-sse",
                daemon=True,
            )
            self._sse_thread = thread
            thread.start()

    def stop_sse_listener(self, *, timeout_sec: float = 1.5) -> None:
        self._sse_stop.set()
        with self._lock:
            sse_thread = self._sse_thread
            self._sse_thread = None
        if sse_thread is not None and sse_thread.is_alive() and sse_thread is not threading.current_thread():
            sse_thread.join(timeout=timeout_sec)

        with self._lock:
            consumer = self._event_consumer_thread
            self._event_consumer_thread = None
        if consumer is not None and consumer.is_alive():
            self._consumer_stop.set()
            self._event_queue.put_nowait(_EVENT_STOP_SENTINEL)
            if consumer is not threading.current_thread():
                consumer.join(timeout=timeout_sec)

    def _sse_worker_loop(self) -> None:
        client = self._ensure_gateway_client()
        while not self._sse_stop.is_set() and not self._closed:
            try:
                last_id = self._last_event_sequence if self._last_event_sequence > 0 else None
                for event in client.iter_events(last_event_id=last_id, stop_event=self._sse_stop):
                    if self._sse_stop.is_set() or self._closed:
                        break
                    with self._lock:
                        if event.sequence > self._last_event_sequence:
                            self._last_event_sequence = event.sequence
                    self._event_queue.put_nowait(event)
                # Flush any buffered segments promptly when the SSE iterator ends or reconnects.
                self._event_queue.put_nowait(_EVENT_FLUSH_MARKER)
                # Injected finite event iterators finish cleanly once exhausted.
                if self._injected_gateway:
                    break
            except Exception as exc:
                with self._lock:
                    self._last_sse_error = f"{type(exc).__name__}: {exc}"
                if self._injected_gateway or self._sse_stop.is_set() or self._closed:
                    break
                time.sleep(0.5)

    def _event_consumer_loop(self) -> None:
        owned_store: MediaStore | None = None
        on_owner_thread = threading.get_ident() == self._store_owner_thread_id
        if self._store_db_path is not None and not on_owner_thread:
            try:
                owned_store = MediaStore(self._store_db_path)
            except Exception as exc:
                with self._lock:
                    self._last_sse_error = f"{type(exc).__name__}: {exc}"
                logger.exception("Failed to open persistent consumer MediaStore")
            else:
                self._thread_local.media_store = owned_store
        active_store: MediaStore | None = (
            self._media_store if on_owner_thread and self._store_db_path is not None else owned_store
        )

        pending_job_id = ""
        pending_media_key = ""
        pending_events: list[AsrSegmentReadyEvent] = []
        batch_started_at = 0.0

        def _flush_pending() -> None:
            nonlocal pending_job_id, pending_media_key, pending_events, batch_started_at
            if not pending_events:
                return
            job_id = pending_job_id
            media_key = pending_media_key
            batch = pending_events
            pending_job_id = ""
            pending_media_key = ""
            pending_events = []
            batch_started_at = 0.0
            try:
                self._flush_segment_batch(job_id, media_key, batch, store=active_store)
            except Exception as exc:
                with self._lock:
                    self._last_sse_error = f"{type(exc).__name__}: {exc}"
                logger.exception("Error flushing buffered ASR segment batch for job %s", job_id)
                # Finalize before a queued completion event can report a partially saved transcript.
                timestamp = batch[-1].timestamp_utc
                failure = AsrJobFailedEvent(timestamp, job_id, "字幕批量保存失败，请检查存储空间后重试")
                self._handle_gateway_event_impl(
                    GatewayEvent(GatewayEventKind.ASR_JOB_FAILED, timestamp, 0, payload=failure), store=active_store
                )

        with self._lock:
            self._consumer_inline_flush = _flush_pending

        try:
            while True:
                if pending_events:
                    elapsed = time.monotonic() - batch_started_at
                    remaining = self._segment_batch_flush_interval_sec - elapsed
                    if remaining <= 0.0:
                        _flush_pending()
                        continue
                    timeout = remaining
                else:
                    if self._consumer_stop.is_set() and self._event_queue.empty():
                        break
                    timeout = 0.2

                try:
                    item = self._event_queue.get(timeout=timeout)
                except queue.Empty:
                    if pending_events:
                        _flush_pending()
                    elif self._consumer_stop.is_set():
                        break
                    continue

                if item is _EVENT_STOP_SENTINEL:
                    if self._consumer_stop.is_set():
                        _flush_pending()
                        break
                    continue

                if item is _EVENT_FLUSH_MARKER:
                    _flush_pending()
                    continue

                if isinstance(item, _EventFlushBarrier):
                    try:
                        _flush_pending()
                    finally:
                        item.done.set()
                    continue

                if not isinstance(item, GatewayEvent):
                    continue

                try:
                    with self._lock:
                        if item.sequence > self._last_event_sequence:
                            self._last_event_sequence = item.sequence

                    payload = item.payload
                    if item.event_type == GatewayEventKind.ASR_SEGMENT_READY and isinstance(
                        payload, AsrSegmentReadyEvent
                    ):
                        with self._lock:
                            if payload.job_id in self._finalized_job_ids:
                                continue
                            media_key = self._job_media_keys.get(payload.job_id, self._active_asr_media_key or "")
                        if not media_key:
                            continue
                        if pending_events and (pending_job_id != payload.job_id or pending_media_key != media_key):
                            _flush_pending()
                        if not pending_events:
                            pending_job_id = payload.job_id
                            pending_media_key = media_key
                            batch_started_at = time.monotonic()
                        pending_events.append(payload)
                        if (
                            len(pending_events) >= self._segment_batch_max_size
                            or (time.monotonic() - batch_started_at) >= self._segment_batch_flush_interval_sec
                        ):
                            _flush_pending()
                        continue

                    _flush_pending()
                    self._handle_gateway_event_impl(item, store=active_store)
                except Exception as exc:
                    with self._lock:
                        self._last_sse_error = f"{type(exc).__name__}: {exc}"
                    logger.exception("Error consuming gateway event %s", getattr(item, "event_type", item))
        finally:
            _flush_pending()
            while True:
                try:
                    leftover = self._event_queue.get_nowait()
                except queue.Empty:
                    break
                if isinstance(leftover, _EventFlushBarrier):
                    leftover.done.set()
            with self._lock:
                if self._consumer_inline_flush is _flush_pending:
                    self._consumer_inline_flush = None
            if owned_store is not None:
                self._thread_local.media_store = None
                with contextlib.suppress(Exception):
                    owned_store.close(checkpoint=False)

    def _resolve_job_total_ms(
        self,
        job_id: str,
        media_key: str,
        reported_total_ms: int,
        *,
        store: MediaStore | None = None,
    ) -> int:
        with self._lock:
            cached = self._job_total_ms.get(job_id, 0)
            already_probed = bool(job_id and job_id in self._job_total_ms_probed)
        eff = max(int(reported_total_ms or 0), cached)
        if eff <= 0 and media_key and not already_probed:
            with contextlib.suppress(Exception):
                if store is not None:
                    entry = store.get_media_file(media_key)
                else:
                    with self._borrow_media_store() as borrowed:
                        entry = borrowed.get_media_file(media_key)
                if entry is not None and entry.duration_ms and entry.duration_ms > 0:
                    eff = int(entry.duration_ms)
            if job_id:
                with self._lock:
                    if len(self._job_total_ms_probed) >= 512:
                        self._job_total_ms_probed.clear()
                    self._job_total_ms_probed.add(job_id)
        if eff > cached and job_id:
            with self._lock:
                self._job_total_ms[job_id] = eff
                self._job_total_ms_probed.add(job_id)
        return eff

    def _compute_asr_progress_snapshot(
        self,
        *,
        job_id: str,
        media_key: str,
        processed_ms: int,
        total_ms: int,
        reported_ratio: float,
        store: MediaStore | None = None,
    ) -> AsrStateSnapshot | None:
        eff_total = self._resolve_job_total_ms(job_id, media_key, total_ms, store=store)
        with self._lock:
            if job_id in self._finalized_job_ids:
                return None
            if self._active_asr_job_id not in (None, job_id):
                return None
            same_job = self._asr_state.job_id == job_id
            prev_processed = self._asr_state.processed_ms if same_job else 0
            prev_ratio = self._asr_state.progress_ratio if same_job else 0.0
            eff_processed = max(int(processed_ms or 0), prev_processed)
            calc_ratio = (eff_processed / float(eff_total)) if (eff_total > 0 and eff_processed > 0) else 0.0
            eff_ratio = max(0.0, min(1.0, max(float(reported_ratio or 0.0), calc_ratio, prev_ratio)))
            if eff_ratio > 0.0 or (eff_total > 0 and eff_processed > 0):
                pct = int(round(eff_ratio * 100))
                status_text = (
                    f"实时流式识别中 · {pct}% · {format_time_hms(eff_processed)}/{format_time_hms(eff_total)}"
                    if eff_total > 0
                    else f"实时流式识别中 · {pct}%"
                )
            elif eff_processed > 0:
                status_text = f"实时流式识别中 · {format_time_hms(eff_processed)}"
            else:
                status_text = "正在加载模型 / 准备识别..."
            snap = AsrStateSnapshot(
                active=True,
                job_id=job_id,
                media_key=media_key,
                progress_ratio=eff_ratio,
                processed_ms=eff_processed,
                total_ms=eff_total,
                queue_length=len(self._asr_queue),
                status_text=status_text,
                queue_paused=self._asr_queue_paused,
            )
            self._asr_state = snap
        return snap

    def _flush_segment_batch(
        self,
        job_id: str,
        media_key: str,
        events: Sequence[AsrSegmentReadyEvent],
        *,
        store: MediaStore | None = None,
    ) -> None:
        if not events or not media_key:
            return
        with self._lock:
            if job_id in self._finalized_job_ids:
                return

        segments = [ev.segment for ev in events]
        with contextlib.suppress(KeyError):
            if store is not None:
                store.append_segments(media_key, segments)
            else:
                with self._borrow_media_store() as borrowed:
                    borrowed.append_segments(media_key, segments)

        is_current = False
        with self._lock:
            if media_key == self._current_media_key:
                is_current = True
                for seg in segments:
                    self._upsert_current_segment_locked(seg)

        max_processed_ms = max(max(ev.processed_ms, ev.segment.end_ms) for ev in events)
        max_total_ms = max(ev.total_ms for ev in events)
        max_ratio = max(ev.progress_ratio for ev in events)
        snap = self._compute_asr_progress_snapshot(
            job_id=job_id,
            media_key=media_key,
            processed_ms=max_processed_ms,
            total_ms=max_total_ms,
            reported_ratio=max_ratio,
            store=store,
        )

        if is_current:
            ratio_out = snap.progress_ratio if snap is not None else max_ratio
            proc_out = snap.processed_ms if snap is not None else max_processed_ms
            total_out = snap.total_ms if snap is not None else max_total_ms
            batch_listeners = list(self._segments_appended_listeners)
            if batch_listeners:
                seg_batch = list(segments)
                for batch_cb in batch_listeners:
                    batch_cb(media_key, seg_batch, ratio_out, proc_out, total_out)
            single_listeners = list(self._segment_appended_listeners)
            if single_listeners:
                single_item = len(events) == 1
                for ev in events:
                    ev_proc = max(ev.processed_ms, ev.segment.end_ms)
                    for cb in single_listeners:
                        cb(
                            media_key,
                            ev.segment,
                            ratio_out if single_item else ev.progress_ratio,
                            proc_out if single_item else ev_proc,
                            total_out if single_item else ev.total_ms,
                        )
        if snap is not None:
            self._emit_asr_state()

    def handle_gateway_event(self, event: GatewayEvent) -> None:
        """Process one typed L1 SSE `GatewayEvent` synchronously with zero delay."""
        self._handle_gateway_event_impl(event, store=None)

    def _handle_gateway_event_impl(
        self,
        event: GatewayEvent,
        *,
        store: MediaStore | None = None,
    ) -> None:
        """Internal handler for one typed L1 SSE `GatewayEvent`, reusing `store` when provided."""
        with self._lock:
            if event.sequence > self._last_event_sequence:
                self._last_event_sequence = event.sequence

        payload = event.payload
        if event.event_type == GatewayEventKind.ASR_JOB_STARTED and isinstance(payload, AsrJobStartedEvent):
            with self._lock:
                if payload.job_id in self._finalized_job_ids or self._active_asr_job_id not in (None, payload.job_id):
                    return
                media_key = self._job_media_keys.get(payload.job_id, self._active_asr_media_key or "")
            eff_total = self._resolve_job_total_ms(payload.job_id, media_key, payload.total_ms, store=store)
            with self._lock:
                if payload.job_id in self._finalized_job_ids or self._active_asr_job_id not in (None, payload.job_id):
                    return
                self._asr_state = AsrStateSnapshot(
                    active=True,
                    job_id=payload.job_id,
                    media_key=media_key,
                    progress_ratio=0.0,
                    processed_ms=0,
                    total_ms=eff_total,
                    queue_length=len(self._asr_queue),
                    status_text=f"正在识别（{asr_engine_display_name(payload.engine)}）...",
                    queue_paused=self._asr_queue_paused,
                )
            self._emit_asr_state()
            return

        if event.event_type == GatewayEventKind.ASR_JOB_PROGRESS and isinstance(payload, AsrJobProgressEvent):
            with self._lock:
                if payload.job_id in self._finalized_job_ids or self._active_asr_job_id not in (None, payload.job_id):
                    return
                media_key = self._job_media_keys.get(payload.job_id, self._active_asr_media_key or "")
            snap = self._compute_asr_progress_snapshot(
                job_id=payload.job_id,
                media_key=media_key,
                processed_ms=payload.processed_ms,
                total_ms=payload.total_ms,
                reported_ratio=payload.progress_ratio,
                store=store,
            )
            if snap is not None:
                self._emit_asr_state()
            return

        if event.event_type == GatewayEventKind.ASR_SEGMENT_READY and isinstance(payload, AsrSegmentReadyEvent):
            with self._lock:
                if payload.job_id in self._finalized_job_ids:
                    return
                media_key = self._job_media_keys.get(payload.job_id, self._active_asr_media_key or "")
            if not media_key:
                return
            self._flush_segment_batch(payload.job_id, media_key, (payload,), store=store)
            return

        if event.event_type == GatewayEventKind.ASR_JOB_COMPLETED and isinstance(payload, AsrJobCompletedEvent):
            with self._lock:
                if not self._mark_job_finalized_locked(payload.job_id):
                    return
                media_key = (
                    self._job_media_keys.get(payload.job_id) or payload.media_key or self._active_asr_media_key or ""
                )
            refreshed_completed: MediaFileEntry | None = None
            if media_key:
                with contextlib.suppress(KeyError):
                    if store is not None:
                        store.finish_transcription(
                            media_key,
                            TranscriptStatus.COMPLETED,
                            duration_ms=payload.duration_ms if payload.duration_ms > 0 else None,
                        )
                        refreshed_completed = store.get_media_file(media_key)
                    else:
                        with self._borrow_media_store() as borrowed:
                            borrowed.finish_transcription(
                                media_key,
                                TranscriptStatus.COMPLETED,
                                duration_ms=payload.duration_ms if payload.duration_ms > 0 else None,
                            )
                            refreshed_completed = borrowed.get_media_file(media_key)
            should_advance = False
            with self._lock:
                is_current_active = self._active_asr_job_id == payload.job_id or self._active_asr_job_id is None
                if self._active_asr_job_id == payload.job_id:
                    self._active_asr_job_id = None
                    self._active_asr_media_key = None
                    should_advance = True
                self._sync_empty_pause_guard_locked()
                if media_key and media_key == self._current_media_key and refreshed_completed is not None:
                    self._current_media = refreshed_completed
                if is_current_active:
                    self._asr_state = AsrStateSnapshot(
                        active=False,
                        job_id=payload.job_id,
                        media_key=media_key,
                        progress_ratio=1.0,
                        processed_ms=payload.duration_ms,
                        total_ms=payload.duration_ms,
                        queue_length=len(self._asr_queue),
                        status_text=f"字幕识别完成（{payload.segment_count} 条）",
                        queue_paused=self._asr_queue_paused,
                    )
            self._record_asr_history(
                job_id=payload.job_id,
                media_key=media_key,
                status="completed",
                segment_count=payload.segment_count,
                detail=f"识别完成（{payload.segment_count} 条字幕）",
                display_name=refreshed_completed.display_name if refreshed_completed is not None else "",
            )
            self._emit_library_changed()
            self._emit_asr_state()
            if should_advance:
                self._advance_asr_queue(start_sse=False)
            return

        if event.event_type == GatewayEventKind.ASR_JOB_FAILED and isinstance(payload, AsrJobFailedEvent):
            with self._lock:
                if not self._mark_job_finalized_locked(payload.job_id):
                    return
                media_key = self._job_media_keys.get(payload.job_id, self._active_asr_media_key or "")
            final_status = TranscriptStatus.CANCELLED if payload.cancelled else TranscriptStatus.FAILED
            refreshed_failed: MediaFileEntry | None = None
            if media_key:
                with contextlib.suppress(KeyError):
                    if store is not None:
                        store.finish_transcription(media_key, final_status)
                        refreshed_failed = store.get_media_file(media_key)
                    else:
                        with self._borrow_media_store() as borrowed:
                            borrowed.finish_transcription(media_key, final_status)
                            refreshed_failed = borrowed.get_media_file(media_key)
            should_advance = False
            with self._lock:
                is_current_active = self._active_asr_job_id == payload.job_id or self._active_asr_job_id is None
                if self._active_asr_job_id == payload.job_id:
                    self._active_asr_job_id = None
                    self._active_asr_media_key = None
                    should_advance = True
                self._sync_empty_pause_guard_locked()
                if media_key and media_key == self._current_media_key and refreshed_failed is not None:
                    self._current_media = refreshed_failed
                if is_current_active:
                    self._asr_state = AsrStateSnapshot(
                        active=False,
                        job_id=payload.job_id,
                        media_key=media_key,
                        progress_ratio=0.0,
                        processed_ms=0,
                        total_ms=0,
                        queue_length=len(self._asr_queue),
                        status_text="已取消字幕识别" if payload.cancelled else f"识别失败：{payload.error_message}",
                        queue_paused=self._asr_queue_paused,
                    )
            self._record_asr_history(
                job_id=payload.job_id,
                media_key=media_key,
                status="cancelled" if payload.cancelled else "failed",
                detail="已取消" if payload.cancelled else (payload.error_message or "离线字幕识别失败"),
                display_name=refreshed_failed.display_name if refreshed_failed is not None else "",
            )
            self._emit_library_changed()
            self._emit_asr_state()
            if not payload.cancelled:
                self._emit_error(payload.error_message or "离线字幕识别失败")
                if should_advance:
                    self._advance_asr_queue(start_sse=False)

    def _upsert_current_segment_locked(self, segment: TranscriptSegment) -> None:
        existing_pos = self._current_segment_pos_by_index.get(segment.index)
        if existing_pos is not None:
            if (
                0 <= existing_pos < len(self._current_segments)
                and self._current_segments[existing_pos].index == segment.index
            ):
                self._current_segments[existing_pos] = segment
                return
            self._current_segment_pos_by_index = {seg.index: pos for pos, seg in enumerate(self._current_segments)}
            existing_pos = self._current_segment_pos_by_index.get(segment.index)
            if existing_pos is not None:
                self._current_segments[existing_pos] = segment
                return
        if not self._current_segments or segment.start_ms >= self._current_segments[-1].start_ms:
            pos = len(self._current_segments)
            self._current_segments.append(segment)
            self._current_segment_pos_by_index[segment.index] = pos
            return
        pos = bisect_right(self._current_segments, segment.start_ms, key=lambda item: item.start_ms)
        self._current_segments.insert(pos, segment)
        for idx in range(pos, len(self._current_segments)):
            self._current_segment_pos_by_index[self._current_segments[idx].index] = idx

    def set_video_subtitle_overlay(self, ass_data: str, *, res_x: int = 1920, res_y: int = 1080) -> None:
        """Forward live GY/T ASS subtitle overlay directly to the underlying player when supported."""
        fn = getattr(self._player, "set_subtitle_overlay", None)
        if callable(fn):
            with contextlib.suppress(Exception):
                fn(ass_data, res_x=res_x, res_y=res_y)

    def add_player_pointer_listener(self, callback: Callable[[bool], None]) -> Callable[[], None]:
        """Subscribe to native player viewport pointer activity (used to wake immersive playback controls)."""
        fn = getattr(self._player, "add_pointer_listener", None)
        if callable(fn):
            unsub = fn(callback)
            if callable(unsub):
                return unsub  # type: ignore[return-value]
        return lambda: None

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._clear_seek_guard_locked()
            trans_cancel = self._translation_cancel
            llm_client = self._llm_client
            close_llm = llm_client is not None and not self._injected_llm_client
            self._roots_listeners.clear()
            self._library_listeners.clear()
            self._media_loaded_listeners.clear()
            self._playback_listeners.clear()
            self._segment_appended_listeners.clear()
            self._segments_updated_listeners.clear()
            self._asr_state_listeners.clear()
            self._translation_state_listeners.clear()
            self._display_mode_listeners.clear()
            self._asr_options_listeners.clear()
            self._glossary_bindings_listeners.clear()
            self._error_listeners.clear()
        if trans_cancel is not None:
            trans_cancel.set()
        # Close owned HTTP LLM client BEFORE waiting so any in-flight request aborts immediately.
        if close_llm and llm_client is not None:
            with contextlib.suppress(Exception):
                llm_client.close()
        self.wait_for_translation(timeout_sec=1.5)
        self._sse_stop.set()
        if self._gateway_client is not None and not self._injected_gateway:
            with contextlib.suppress(Exception):
                self._gateway_client.close()
        self.stop_sse_listener()
        with contextlib.suppress(Exception):
            self._unsubscribe_player()
        if self._owns_player:
            with contextlib.suppress(Exception):
                self._player.close()


__all__ = [
    "ASR_ENGINE_DISPLAY_NAMES",
    "AsrGatewayClient",
    "AsrQueueEntry",
    "AsrStateSnapshot",
    "AsrTaskHistoryEntry",
    "DEFAULT_MODEL_ID_BY_ENGINE",
    "DEFAULT_STEP_MS",
    "DependencyReadiness",
    "ExportFormat",
    "HttpAsrGatewayClient",
    "HttpLlmGatewayClient",
    "LlmGatewayClient",
    "LlmGatewayError",
    "MAX_ASR_PROMPT_CHARS",
    "OfflinePrivacyLockError",
    "PROMPT_CAPABLE_ASR_ENGINES",
    "QUICK_ASR_LANGUAGE_OPTIONS",
    "SEEK_GUARD_TOLERANCE_MS",
    "SEEK_GUARD_WINDOW_SEC",
    "SEGMENT_BATCH_FLUSH_INTERVAL_SEC",
    "SEGMENT_BATCH_MAX_SIZE",
    "SPEED_PRESETS",
    "SourceFileDeleteItemResult",
    "SourceFileDeleteSummary",
    "SubtitleDisplayMode",
    "SubtitleExportVariant",
    "SubtitleStudioController",
    "SubtitleTranslationMode",
    "SubtitleTranslator",
    "TranslationOptions",
    "TranslationStateSnapshot",
    "asr_engine_display_name",
    "default_export_dir",
    "describe_active_asr_model",
    "discover_gateway_base_url",
    "find_active_segment_index",
    "find_adjacent_segment",
    "format_duration_compact",
    "format_file_size",
    "format_missing_asr_dependency_zh",
    "format_time_hms",
    "inspect_studio_dependencies",
    "merge_asr_hotwords_prompts",
    "normalize_session_asr_prompt",
    "parse_sse_lines",
    "resolve_media_store_db_path",
    "reveal_path_in_file_manager",
    "scan_filesystem_media_records",
    "status_display_label",
    "status_symbol_glyph",
    "step_speed",
    "validate_asr_model_dir",
]
