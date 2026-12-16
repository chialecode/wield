"""Pure-Python controller for Wield's Model & Component Download Management Center (`model_hub`).

Kept strictly free of `PySide6` imports so asset inspection, resumable loopback downloads,
Hugging Face Hub search/tree inspection/multi-file downloads, cancellation, SHA-256 verification,
Offline Privacy Lock enforcement, and atomic `WieldConfig` updates can be unit-tested on headless
Linux CI without Qt GUI dependencies.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import contextlib
from dataclasses import dataclass, replace
import logging
import os
from pathlib import Path
import threading
from typing import Literal
from urllib.parse import urlsplit

from wield.core.config import (
    AsrEngineName,
    ConfigManager,
    CustomAsrModelEntry,
    CustomLlmModelEntry,
    NetworkConfig,
    WieldConfig,
    config_path_for,
)
from wield.core.paths import WieldPaths
from wield.media.asset_catalog import (
    APP_BUNDLES,
    MANAGED_ASSETS,
    OFFICIAL_HUGGINGFACE_BASE,
    AssetInstallRecipe,
    app_display_name_zh,
    custom_llm_asset_id,
    detect_sherpa_engine_from_files,
    get_app_bundles,
    get_install_recipe,
    infer_archive_format_from_url,
    make_custom_hf_asset_spec,
    make_custom_llm_asset_spec,
    make_custom_llm_install_recipe,
    resolve_download_url,
    sanitize_hf_repo_slug,
    validate_hf_repo_id,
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
from wield.media.hf_hub import (
    HuggingFaceHubClient,
    HuggingFaceHubError,
    group_gguf_quant_variants,
    llm_license_notice_zh,
    parse_hf_query_or_repo,
)
from wield.media.llm_catalog import LLM_READY_STATUS_HINT_ZH
from wield.media.local_llm_scanner import (
    assert_not_readonly_llm_path,
    infer_quant_label_from_filename,
    is_path_within_readonly_mounts,
    make_readonly_mount_entry,
    scan_local_llm_models,
)
from wield.sdk.events import (
    AssetDownloadCompletedEvent,
    AssetDownloadFailedEvent,
    AssetDownloadProgressEvent,
    GatewayEvent,
    PrivacyLockChangedEvent,
)
from wield.sdk.model_types import (
    AppBundleSpec,
    AssetDownloadProgress,
    AssetInstallStatus,
    AssetKind,
    ExternalModelMount,
    GgufQuantVariant,
    HfRepoFileEntry,
    HfSearchModelSummary,
    LocalLlmModelRecord,
    ManagedAssetSpec,
)

logger = logging.getLogger("wield.tools.model_hub")

AssetKindFilter = Literal["all", "llm_model", "asr_model", "vad_model", "binary_tool", "component_env"]
AssetCategory = Literal["all", "llm_model", "asr_model", "vad_model", "binary_tool", "component_env", "hf_search"]
HfSearchMode = Literal["all", "gguf"]
StatusTone = Literal["ok", "warn", "err", "accent", "muted"]

DEFAULT_SUBTITLE_BUNDLE_ID = "subtitle-studio-cpu"
DEFAULT_AI_WORKBENCH_BUNDLE_ID = "ai-workbench-local-gguf"

ESSENTIAL_SUBTITLE_BUNDLE_IDS: tuple[str, ...] = (
    "ffmpeg-essentials",
    "mpv-win64",
    "silero-vad-v5",
    "sensevoice-small-int8",
    "asr-env-cpu",
)

KIND_FILTER_ENTRIES: tuple[tuple[AssetKindFilter, str], ...] = (
    ("all", "全部类型"),
    ("llm_model", "大语言模型（GGUF）"),
    ("asr_model", "ASR 语音模型"),
    ("vad_model", "VAD"),
    ("binary_tool", "独立工具"),
    ("component_env", "隔离运行环境"),
)

CATEGORY_ENTRIES: tuple[tuple[AssetCategory, str], ...] = (
    ("all", "全部资产"),
    ("llm_model", "大语言模型（GGUF）"),
    ("asr_model", "ASR 语音模型"),
    ("vad_model", "VAD 语音活动检测"),
    ("binary_tool", "独立工具 (FFmpeg / mpv)"),
    ("component_env", "隔离运行环境 (envs/asr-*)"),
    ("hf_search", "Hugging Face 搜索"),
)

HF_SEARCH_PRESETS: tuple[tuple[str, str], ...] = (
    ("sherpa-onnx 中文", "sherpa-onnx zh int8"),
    ("Qwen3-ASR", "sherpa-onnx qwen3-asr"),
    ("FireRedASR2", "sherpa-onnx fire-red-asr2"),
    ("Fun-ASR-Nano", "sherpa-onnx funasr-nano"),
    ("SenseVoice", "sherpa-onnx sense-voice"),
    ("Whisper", "sherpa-onnx whisper"),
    ("Qwen3-ASR-1.7B HF", "Qwen/Qwen3-ASR"),
    ("动漫日语 Whisper", "anime-whisper"),
)

HF_GGUF_SEARCH_PRESETS: tuple[tuple[str, str], ...] = (
    ("Qwen3-4B GGUF", "Qwen/Qwen3-4B-GGUF"),
    ("Qwen3-8B GGUF", "Qwen/Qwen3-8B-GGUF"),
    ("Qwen2.5-7B GGUF", "Qwen/Qwen2.5-7B-Instruct-GGUF"),
    ("DeepSeek-R1 7B", "unsloth/DeepSeek-R1-Distill-Qwen-7B-GGUF"),
    ("Qwen3 GGUF", "Qwen3 GGUF"),
    ("DeepSeek-R1 GGUF", "DeepSeek-R1 GGUF"),
)

COMPANION_ALIGNER_ENGINE = "qwen3_forced_aligner"
COMPANION_ALIGNER_HINT_ZH = "配套对齐模型 · 自动协同 Qwen3-ASR-1.7B"

PRIVACY_LOCK_BANNER_TEXT = "纯离线隐私锁已开启：已阻断所有外部模型与工具下载，仅可使用本地已安装资产或手动指定路径"
HF_PRIVACY_LOCK_NOTICE = (
    "纯离线隐私锁已开启：已阻断 Hugging Face 在线搜索与模型下载（0 字节外发），请先关闭状态栏纯离线锁后重试。"
)

_TOOL_KEY_BY_ASSET_ID: dict[str, str] = {
    "ffmpeg-essentials": "ffmpeg",
    "mpv-win64": "mpv",
    "llama-server": "llama_server",
}

_ASR_ENGINE_MAP: dict[str, AsrEngineName] = {
    "sensevoice": "sensevoice",
    "paraformer": "paraformer",
    "firered_asr2_ctc": "firered_asr2_ctc",
    "firered_asr2_aed": "firered_asr2_aed",
    "funasr_nano": "funasr_nano",
    "qwen3_asr": "qwen3_asr",
    "qwen3_asr_torch": "qwen3_asr_torch",
    "whisper": "whisper",
    "whisper_torch": "whisper_torch",
    "transducer": "transducer",
    "cohere_transcribe": "cohere_transcribe",
}

_ENGINE_DISPLAY_NAMES: dict[str, str] = {
    "ffmpeg": "FFmpeg",
    "mpv": "mpv",
    "silero-vad": "Silero VAD",
    "sherpa-onnx": "sherpa-onnx",
    "torch-cuda": "PyTorch CUDA",
    "sensevoice": "SenseVoice",
    "paraformer": "Paraformer",
    "firered_asr2_ctc": "FireRedASR2-CTC",
    "firered_asr2_aed": "FireRedASR2-AED",
    "funasr_nano": "Fun-ASR-Nano",
    "qwen3_asr": "Qwen3-ASR",
    "qwen3_asr_torch": "Qwen3-ASR (PyTorch CUDA)",
    "qwen3_forced_aligner": "Qwen3-ForcedAligner",
    "whisper": "Whisper",
    "whisper_torch": "Whisper (PyTorch CUDA)",
    "transducer": "Transducer (Zipformer)",
    "cohere_transcribe": "Cohere Transcribe",
    "gguf": "GGUF",
    "llama_server": "llama-server",
}

_CURATED_DISPLAY_TITLE_ZH: dict[str, str] = {
    "qwen3-asr-1.7b-hf": "Qwen3-ASR-1.7B · PyTorch CUDA 旗舰",
    "qwen3-forced-aligner-0.6b-hf": "Qwen3-ForcedAligner-0.6B · 可选精准字对齐",
    "anime-whisper-hf": "Anime-Whisper · 日文动漫/声优 GPU",
    "asr-env-torch-cuda": "隔离 ASR PyTorch CUDA 环境 · envs/asr-torch-cuda",
    "qwen3-4b-gguf-q4km": "Qwen3-4B GGUF · Q4_K_M 轻量全能",
    "qwen3-8b-gguf-q4km": "Qwen3-8B GGUF · Q4_K_M 旗舰均衡",
    "qwen2.5-7b-instruct-gguf-q4km": "Qwen2.5-7B-Instruct GGUF · Q4_K_M（2 分片）",
    "deepseek-r1-distill-qwen-7b-gguf-q4km": "DeepSeek-R1-Distill-Qwen-7B GGUF · Q4_K_M 推理",
}

_CURATED_CAPABILITY_ZH: dict[str, str] = {
    "ffmpeg-essentials": "官方独立 ffmpeg / ffprobe 子进程解码抽流，按需下载并臂长隔离执行。",
    "mpv-win64": "官方 Windows x64 mpv.exe 硬解播放引擎，支持 .mp4 / .ts / .flv 毫秒级精准跳转。",
    "silero-vad-v5": "必选 CPU 静音切分与防幻觉门控模型（官方 Hugging Face 源），保障长视频流式切段。",
    "sensevoice-small-int8": "轻量极速默认首选 · CPU ~20× 实时，支持中/英/日/韩/粤原生 ITN 与自动标点。",
    "firered-asr2-ctc-int8": "2026 普通话 SOTA · 强于中英混说与 20+ 方言口音，非自回归 CTC 高吞吐。",
    "qwen3-asr-1.7b-hf": "2026 PyTorch CUDA 旗舰 · 需安装隔离 CUDA 环境 · BF16 约 4.5–5.0 GB 显存",
    "qwen3-forced-aligner-0.6b-hf": (
        "配套对齐模型 · 自动协同 Qwen3-ASR-1.7B 提供字/词级毫秒精准时间戳（BF16 约 2.0–2.3 GB 显存）"
    ),
    "anime-whisper-hf": "专精日文动漫/声优高表现力语音，MIT 许可，复用 CUDA 环境",
    "asr-env-cpu": "独立 uv Python 3.12 隔离运行环境（sherpa-onnx 2.0.3 + numpy，零主进程 CUDA 冲突）。",
    "asr-env-torch-cuda": (
        "独立 uv Python 3.12 PyTorch CUDA 隔离运行环境（torch + transformers>=5.13.0 + "
        "accelerate + safetensors + CPU sherpa-onnx VAD；零 qwen-asr / GPL）。"
    ),
    "qwen3-4b-gguf-q4km": "Apache-2.0 官方轻量全能 GGUF（约 2.33 GB），适合日常问答、代码辅助与字幕润色翻译。",
    "qwen3-8b-gguf-q4km": "Apache-2.0 官方 8B 旗舰均衡 GGUF（约 4.68 GB），8 GB+ 显存畅享高质量中英对话与思考链。",
    "qwen2.5-7b-instruct-gguf-q4km": (
        "Apache-2.0 官方 Qwen2.5-7B-Instruct 2 分片 GGUF（约 4.36 GB），指令遵循稳健，适合结构化双语字幕翻译。"
    ),
    "deepseek-r1-distill-qwen-7b-gguf-q4km": (
        "Apache-2.0 深度推理蒸馏 GGUF（约 4.36 GB），原生输出 <think> 思考过程，适合复杂推理与分析任务。"
    ),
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

_SCENE_TAG_LABELS_ZH: dict[str, str] = {
    "zh": "中文",
    "en": "英文",
    "ja": "日文",
    "multilingual": "多语",
    "anime": "动漫/声优",
    "cpu": "CPU",
    "gpu": "GPU",
    "cuda": "CUDA",
    "fast": "轻量高速",
    "vad": "语音检测",
    "media": "音视频",
    "transcode": "转码",
    "playback": "播放",
    "aligner": "字级对齐",
    "runtime": "运行环境",
    "hf": "HF",
    "gguf": "GGUF",
    "q4_k_m": "Q4_K_M",
    "q5_k_m": "Q5_K_M",
    "q8_0": "Q8_0",
    "reasoning": "深度推理",
    "llm": "大语言模型",
}


def format_used_by_apps_zh(used_by_apps: Sequence[str]) -> str:
    """Format an asset's `used_by_apps` tool IDs into concise localized Chinese usage text."""
    names: list[str] = []
    seen: set[str] = set()
    for raw in used_by_apps:
        aid = str(raw).strip()
        if not aid or aid in seen:
            continue
        seen.add(aid)
        names.append(app_display_name_zh(aid))
    if not names:
        return ""
    if len(names) >= 2:
        return f"{' · '.join(names)} 共用"
    return names[0]


def scene_tag_label_zh(tag: str) -> str:
    """Return a concise localized label for one asset `scene_tags` entry."""
    cleaned = tag.strip()
    if not cleaned:
        return ""
    return _SCENE_TAG_LABELS_ZH.get(cleaned.lower(), cleaned)


def format_scene_tags_zh(scene_tags: Sequence[str]) -> str:
    """Format an asset's `scene_tags` sequence into quiet card metadata text."""
    labels: list[str] = []
    seen: set[str] = set()
    for raw in scene_tags:
        label = scene_tag_label_zh(str(raw))
        if not label or label in seen:
            continue
        seen.add(label)
        labels.append(label)
    return " / ".join(labels)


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


def format_count(count: int) -> str:
    """Format download / like counts concisely (e.g. `12.4k`, `1.2M`)."""
    val = max(0, int(count))
    if val < 1_000:
        return str(val)
    if val < 1_000_000:
        return f"{val / 1_000.0:.1f}k" if val < 100_000 else f"{val / 1_000.0:.0f}k"
    return f"{val / 1_000_000.0:.2f}M"


def is_companion_aligner_engine(raw_engine: str) -> bool:
    """Return True iff `raw_engine` is an optional companion aligner (not a standalone ASR model)."""
    return raw_engine.strip().lower() == COMPANION_ALIGNER_ENGINE


def asset_display_title(spec: ManagedAssetSpec) -> str:
    """Return localized Model Hub card/inspector title for `spec`."""
    return _CURATED_DISPLAY_TITLE_ZH.get(spec.asset_id, spec.display_name)


def engine_display_name(raw_engine: str) -> str:
    """Return a clean human-readable display name for any engine identifier."""
    cleaned = raw_engine.strip()
    if not cleaned:
        return "通用文件"
    return _ENGINE_DISPLAY_NAMES.get(cleaned.lower(), cleaned)


def asset_capability_zh(spec: ManagedAssetSpec, *, is_custom_hf: bool = False) -> str:
    """Return a concise localized Chinese capability summary for a catalog card."""
    curated = _CURATED_CAPABILITY_ZH.get(spec.asset_id)
    if curated:
        return curated
    if is_custom_hf and spec.hf_repo_id:
        if spec.kind == AssetKind.LLM_MODEL:
            quant_suffix = f" · 量化 {spec.version}" if spec.version and spec.version != "hf" else ""
            return f"用户从 Hugging Face 下载的本地 GGUF 大语言模型（{spec.hf_repo_id}{quant_suffix}）。"
        eng = engine_display_name(spec.engine)
        if spec.engine.strip().lower() in {"qwen3_asr_torch", "whisper_torch"}:
            return f"用户从 Hugging Face 安装的 {eng} 离线语音模型（{spec.hf_repo_id} · 需安装隔离 CUDA 环境）。"
        return f"用户从 Hugging Face 安装的 {eng} 离线语音模型（{spec.hf_repo_id}）。"
    return spec.description


def custom_hf_asset_id(repo_id: str) -> str:
    """Return the canonical custom `asset_id` for a Hugging Face `owner/repo` slug."""
    return f"hf-{sanitize_hf_repo_slug(repo_id)}"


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


def _directory_disk_bytes(
    root: Path,
    *,
    max_entries: int = 50_000,
    cancel_event: threading.Event | None = None,
) -> int:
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
        if cancel_event is not None and cancel_event.is_set():
            return total
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    seen += 1
                    if seen > max_entries:
                        break
                    if cancel_event is not None and (seen & 255) == 0 and cancel_event.is_set():
                        return total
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
    matched = _ASR_ENGINE_MAP.get(cleaned)
    if matched is not None:
        return matched
    supported = ", ".join(sorted(_ASR_ENGINE_MAP))
    raise ValueError(f"Unsupported ASR engine {raw_engine!r}; expected one of: {supported}")


def _normalize_tool_key(asset_id_or_tool: str) -> str:
    cleaned = asset_id_or_tool.strip().lower()
    if cleaned in _TOOL_KEY_BY_ASSET_ID:
        return _TOOL_KEY_BY_ASSET_ID[cleaned]
    if cleaned in {"ffmpeg", "ffprobe", "mpv", "llama_server"}:
        return cleaned
    raise ValueError(f"Unsupported binary tool identifier: {asset_id_or_tool!r}")


@dataclass(frozen=True, slots=True)
class AssetItemState:
    """Point-in-time view model for a single managed or custom-HF asset card & inspector."""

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
    is_custom_hf: bool = False
    is_companion_aligner: bool = False
    is_default_llm: bool = False


@dataclass(frozen=True, slots=True)
class BundleReadiness:
    """Per-bundle installation readiness snapshot computed from current local asset states."""

    bundle: AppBundleSpec
    ready_asset_ids: tuple[str, ...]
    missing_asset_ids: tuple[str, ...]
    ready_count: int
    total_count: int
    missing_size_bytes: int
    is_running: bool
    is_blocked_by_privacy_lock: bool

    @property
    def all_ready(self) -> bool:
        return self.total_count > 0 and len(self.missing_asset_ids) == 0


@dataclass(frozen=True, slots=True)
class HubSummary:
    """Aggregate status summary rendered in the left sidebar and contextual bundle strips."""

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
    app_counts: dict[str, int]
    discovered_apps: tuple[str, ...]
    bundle_readiness: dict[str, BundleReadiness]
    active_bundle_id: str | None = None
    readonly_mount_count: int = 0
    mounted_llm_count: int = 0


@dataclass(frozen=True, slots=True)
class HfSearchState:
    """Point-in-time state for LM Studio-style Hugging Face model search."""

    query: str = ""
    sort: str = "downloads"
    loading: bool = False
    results: tuple[HfSearchModelSummary, ...] = ()
    error: str = ""
    blocked_by_privacy_lock: bool = False
    search_mode: HfSearchMode = "all"


@dataclass(frozen=True, slots=True)
class HfRepoInspectState:
    """Point-in-time file-tree inspection state for a selected Hugging Face repo."""

    repo_id: str = ""
    loading: bool = False
    summary: HfSearchModelSummary | None = None
    files: tuple[HfRepoFileEntry, ...] = ()
    detected_engine: str = ""
    total_size_bytes: int = 0
    license_spdx: str = ""
    error: str = ""
    blocked_by_privacy_lock: bool = False
    gguf_variants: tuple[GgufQuantVariant, ...] = ()
    selected_quant_label: str = ""
    license_notice: str = ""
    license_warning: bool = False


@dataclass(slots=True)
class ModelHubListener:
    """Optional callback hooks registered by UI bridges or pure-Python observers."""

    on_progress: Callable[[AssetDownloadProgress], None] | None = None
    on_state_changed: Callable[[], None] | None = None
    on_asset_changed: Callable[[str], None] | None = None
    on_config_changed: Callable[[WieldConfig], None] | None = None
    on_privacy_lock_changed: Callable[[bool], None] | None = None
    on_error: Callable[[str, str], None] | None = None
    on_hf_search_updated: Callable[[HfSearchState], None] | None = None
    on_hf_inspect_updated: Callable[[HfRepoInspectState], None] | None = None
    on_hf_download_progress: Callable[[str, AssetDownloadProgress], None] | None = None


class ModelHubController:
    """Thread-safe pure-Python orchestrator for Model Hub downloads, HF search, config, and inspection."""

    def __init__(
        self,
        paths: WieldPaths,
        *,
        config_manager: ConfigManager | None = None,
        downloader: AssetDownloader | None = None,
        hf_client: HuggingFaceHubClient | None = None,
        catalog: Sequence[ManagedAssetSpec] | None = None,
        app_bundles: Sequence[AppBundleSpec] | None = None,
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
        self._custom_bundles_provided = app_bundles is not None
        self._app_bundles: tuple[AppBundleSpec, ...] = tuple(app_bundles) if app_bundles is not None else APP_BUNDLES

        self._custom_asset_ids: set[str] = set()
        self._custom_llm_asset_ids: set[str] = set()
        self._extra_recipes: dict[str, AssetInstallRecipe] = {}
        self._local_llm_records: list[LocalLlmModelRecord] = []
        self._external_model_mounts: list[ExternalModelMount] = []

        if downloader is not None:
            self._base_catalog: tuple[ManagedAssetSpec, ...] = (
                tuple(catalog) if catalog is not None else downloader.catalog
            )
            self._effective_paths = downloader.paths
            self._downloader = downloader
            self._downloader.set_privacy_lock(self._config.privacy_lock)
            for mount in self._all_readonly_mount_paths_locked():
                self._downloader.add_readonly_mount(mount)
        else:
            self._base_catalog = tuple(catalog) if catalog is not None else MANAGED_ASSETS
            self._effective_paths = self._compute_effective_paths(self._config)
            self._catalog: tuple[ManagedAssetSpec, ...] = self._base_catalog
            self._specs_by_id: dict[str, ManagedAssetSpec] = {}
            self._rebuild_catalog_locked()
            self._downloader = self._build_owned_downloader(self._effective_paths, self._config)

        if downloader is not None:
            self._catalog = self._base_catalog
            self._specs_by_id = {}
            self._rebuild_catalog_locked()

        if hf_client is not None:
            self._hf_client = hf_client
        else:
            self._hf_client = HuggingFaceHubClient(
                privacy_lock_getter=self._get_privacy_lock,
                network_config_getter=self._get_network_config,
                hf_endpoint_getter=self._get_hf_endpoint,
            )

        self._progress_by_id: dict[str, AssetDownloadProgress] = {}
        self._target_path_cache: dict[tuple[Path, Path, Path, str, str], Path] = {}
        self._cached_models_bin_usage: tuple[int, int] | None = None
        self._cached_envs_bytes: int | None = None
        self._disk_scan_gen: int = 0
        self._disk_scan_thread: threading.Thread | None = None
        self._disk_scan_rerun: bool = False
        self._disk_scan_cancel: threading.Event = threading.Event()
        self._cancel_events: dict[str, threading.Event] = {}
        self._worker_threads: dict[str, threading.Thread] = {}
        self._active_downloads: set[str] = set()
        self._queued_ids: list[str] = []
        self._bundle_cancel: threading.Event | None = None
        self._bundle_thread: threading.Thread | None = None
        self._active_bundle_id: str | None = None
        self._bundle_active_asset_id: str | None = None
        self._listeners: list[ModelHubListener] = []

        # Hugging Face search, inspection, and ad-hoc repo download state
        self._hf_search_state = HfSearchState()
        self._hf_inspect_state = HfRepoInspectState()
        self._hf_summaries_by_repo: dict[str, HfSearchModelSummary] = {}
        self._hf_inspect_cache: dict[str, HfRepoInspectState] = {}
        self._hf_download_progress: dict[str, AssetDownloadProgress] = {}
        self._hf_cancel_events: dict[str, threading.Event] = {}
        self._hf_download_threads: dict[str, threading.Thread] = {}
        self._hf_active_repos: set[str] = set()
        self._hf_search_seq = 0
        self._hf_inspect_seq = 0
        self._hf_search_thread: threading.Thread | None = None
        self._hf_inspect_thread: threading.Thread | None = None

        self.refresh_all()

    # ------------------------------------------------------------------
    # Properties & Listener Subscription
    # ------------------------------------------------------------------

    def _get_privacy_lock(self) -> bool:
        with self._lock:
            return bool(self._config.privacy_lock)

    def _get_network_config(self) -> NetworkConfig:
        with self._lock:
            return self._config.network

    def _get_hf_endpoint(self) -> str:
        with self._lock:
            return self._config.custom_hf_endpoint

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
    def hf_client(self) -> HuggingFaceHubClient:
        return self._hf_client

    @property
    def catalog(self) -> tuple[ManagedAssetSpec, ...]:
        with self._lock:
            return self._catalog

    @property
    def app_bundles(self) -> tuple[AppBundleSpec, ...]:
        with self._lock:
            return self._active_bundles_locked()

    @property
    def privacy_lock(self) -> bool:
        with self._lock:
            return bool(self._config.privacy_lock)

    @property
    def hf_search_state(self) -> HfSearchState:
        with self._lock:
            return self._hf_search_state

    @property
    def hf_inspect_state(self) -> HfRepoInspectState:
        with self._lock:
            return self._hf_inspect_state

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
        logger.error("Model Hub error (asset_id=%s): %s", asset_id, message)
        for listener in self._snapshot_listeners():
            if listener.on_error is not None:
                listener.on_error(asset_id, message)

    def _notify_hf_search_updated(self, state: HfSearchState) -> None:
        for listener in self._snapshot_listeners():
            if listener.on_hf_search_updated is not None:
                listener.on_hf_search_updated(state)

    def _notify_hf_inspect_updated(self, state: HfRepoInspectState) -> None:
        for listener in self._snapshot_listeners():
            if listener.on_hf_inspect_updated is not None:
                listener.on_hf_inspect_updated(state)

    def _notify_hf_download_progress(self, repo_id: str, progress: AssetDownloadProgress) -> None:
        for listener in self._snapshot_listeners():
            if listener.on_hf_download_progress is not None:
                listener.on_hf_download_progress(repo_id, progress)

    # ------------------------------------------------------------------
    # Catalog Merging, Downloader & Effective Path Sync
    # ------------------------------------------------------------------

    def _all_readonly_mount_paths_locked(self) -> list[Path]:
        merged: list[Path] = []
        for mount in self._readonly_mounts:
            if mount not in merged:
                merged.append(mount)
        for entry in self._config.readonly_model_mounts:
            raw = entry.path.strip()
            if not raw:
                continue
            try:
                resolved = Path(raw).expanduser().resolve()
            except OSError:
                continue
            if resolved not in merged:
                merged.append(resolved)
        return merged

    def _rebuild_catalog_locked(self) -> None:
        merged: list[ManagedAssetSpec] = list(self._base_catalog)
        seen_ids: set[str] = {spec.asset_id for spec in merged}
        custom_ids: set[str] = set()
        custom_llm_ids: set[str] = set()
        extra_recipes: dict[str, AssetInstallRecipe] = {}

        for entry in self._config.custom_asr_models:
            try:
                spec = make_custom_hf_asset_spec(entry)
            except ValueError:
                continue
            if spec.asset_id in seen_ids:
                continue
            merged.append(spec)
            seen_ids.add(spec.asset_id)
            custom_ids.add(spec.asset_id)

        for llm_entry in self._config.custom_llm_models:
            try:
                spec = make_custom_llm_asset_spec(llm_entry)
            except ValueError:
                continue
            if spec.asset_id in seen_ids:
                continue
            merged.append(spec)
            seen_ids.add(spec.asset_id)
            custom_ids.add(spec.asset_id)
            custom_llm_ids.add(spec.asset_id)
            extra_recipes[spec.asset_id] = make_custom_llm_install_recipe(llm_entry)

        self._catalog = tuple(merged)
        self._specs_by_id = {spec.asset_id: spec for spec in self._catalog}
        self._custom_asset_ids = custom_ids
        self._custom_llm_asset_ids = custom_llm_ids
        self._extra_recipes = extra_recipes
        if hasattr(self, "_target_path_cache"):
            self._target_path_cache.clear()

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
            readonly_mounts=self._all_readonly_mount_paths_locked(),
            catalog=self._catalog,
            extra_recipes=self._extra_recipes,
            network_config_getter=self._get_network_config,
            trust_env=False,
        )

    def _sync_downloader_with_config(self, cfg: WieldConfig, *, rebuild_for_paths: bool = False) -> None:
        new_paths = self._compute_effective_paths(cfg)
        paths_changed = new_paths.models != self._effective_paths.models
        self._effective_paths = new_paths
        self._target_path_cache.clear()
        if paths_changed:
            self._invalidate_disk_usage_cache_locked()

        if not self._injected_downloader or rebuild_for_paths or paths_changed:
            self._downloader = self._build_owned_downloader(self._effective_paths, cfg)
            self._injected_downloader = False
            return

        self._downloader.set_privacy_lock(cfg.privacy_lock)
        for tool_key in ("ffmpeg", "ffprobe", "mpv", "llama_server"):
            self._downloader.set_manual_tool_path(tool_key, cfg.tool_paths.get(tool_key))
        for mount in self._all_readonly_mount_paths_locked():
            self._downloader.add_readonly_mount(mount)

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

    def _cached_target_path_locked(self, spec: ManagedAssetSpec) -> Path:
        cache_key = (
            self._effective_paths.models,
            self._effective_paths.bin,
            self._effective_paths.envs,
            spec.asset_id,
            spec.relative_target,
        )
        cached = self._target_path_cache.get(cache_key)
        if cached is not None:
            return cached
        resolved = self._downloader.target_path_for(spec)
        self._target_path_cache[cache_key] = resolved
        return resolved

    def _partial_bytes_for_spec_locked(self, spec: ManagedAssetSpec, *, target_path: Path | None = None) -> int:
        base_target = target_path if target_path is not None else self._cached_target_path_locked(spec)
        part_path = base_target.with_name(f"{base_target.name}.wield.part")
        if part_path.is_file():
            try:
                size = int(part_path.stat().st_size)
                if size > 0:
                    return size
            except OSError:
                pass
        staging_dir = base_target.parent / f"{base_target.name}.wield-staging"
        if staging_dir.is_dir():
            return _directory_disk_bytes(staging_dir)
        return 0

    def _build_item_state_locked(self, spec: ManagedAssetSpec) -> AssetItemState:
        progress = self._progress_by_id.get(spec.asset_id)
        if progress is None:
            progress = self._downloader.inspect_asset(spec)
            self._progress_by_id[spec.asset_id] = progress

        effective_url = self._resolve_url_locked(spec)
        custom_url = self._config.custom_download_urls.get(spec.asset_id, "").strip()
        target_path = self._cached_target_path_locked(spec)
        part_path = target_path.with_name(f"{target_path.name}.wield.part")
        staging_dir = target_path.parent / f"{target_path.name}.wield-staging"
        is_active = progress.status in (AssetInstallStatus.DOWNLOADING, AssetInstallStatus.VERIFYING)
        if is_active or progress.status == AssetInstallStatus.INSTALLED:
            partial_bytes = 0
            has_partial = False
        else:
            partial_bytes = self._partial_bytes_for_spec_locked(spec, target_path=target_path)
            has_partial = partial_bytes > 0

        manual_override = False
        if spec.kind == AssetKind.BINARY_TOOL:
            tool_key = spec.engine.strip().lower()
            manual_override = bool(self._config.tool_paths.get(tool_key, "").strip()) or (
                self._downloader.get_manual_tool_path(tool_key) is not None
            )

        local_path_str = progress.local_path or str(target_path)
        all_mounts = self._all_readonly_mount_paths_locked()
        if not all_mounts:
            is_readonly = False
        elif is_active:
            is_readonly = any(target_path.is_relative_to(mount) for mount in all_mounts)
        else:
            local_path_obj = Path(local_path_str)
            is_readonly = self._downloader.is_readonly_path(target_path) or self._downloader.is_readonly_path(
                local_path_obj
            )
        managed_exists = (not is_active) and (target_path.exists() or part_path.is_file() or staging_dir.is_dir())
        is_custom_hf = spec.asset_id in self._custom_asset_ids
        is_deletable = (not is_readonly and not is_active and managed_exists) or (
            is_custom_hf and not is_readonly and not is_active
        )
        is_companion_aligner = is_companion_aligner_engine(spec.engine)
        is_default_asr = (
            spec.kind == AssetKind.ASR_MODEL
            and not is_companion_aligner
            and self._config.asr.default_model_id.strip() == spec.asset_id
        )
        is_default_llm = (
            spec.kind == AssetKind.LLM_MODEL and self._config.llm.default_llm_model_id.strip() == spec.asset_id
        )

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
            is_custom_hf=is_custom_hf,
            is_companion_aligner=is_companion_aligner,
            is_default_llm=is_default_llm,
        )

    def _refresh_local_llm_mounts_locked(self) -> None:
        llm_specs = tuple(spec for spec in self._catalog if spec.kind == AssetKind.LLM_MODEL)
        records, mounts = scan_local_llm_models(
            self._effective_paths.models,
            self._config.readonly_model_mounts,
            managed_specs=llm_specs,
        )
        self._local_llm_records = records
        self._external_model_mounts = mounts

    def refresh_all(self, *, verify_integrity: bool = False) -> dict[str, AssetItemState]:
        """Re-inspect all managed and custom-HF assets from disk without overwriting active transfers."""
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
            self._refresh_local_llm_mounts_locked()
            self._invalidate_disk_usage_cache_locked()
            self._refresh_models_bin_usage_locked()
        self._notify_state_changed()
        return states

    def get_state(self, asset_id: str) -> AssetItemState:
        with self._lock:
            spec = self._specs_by_id[asset_id]
            return self._build_item_state_locked(spec)

    def _active_bundles_locked(self) -> tuple[AppBundleSpec, ...]:
        if self._custom_bundles_provided:
            return self._app_bundles
        return tuple(
            bundle for bundle in self._app_bundles if any(aid in self._specs_by_id for aid in bundle.asset_ids)
        )

    def _discovered_app_ids_locked(self) -> tuple[str, ...]:
        ordered: list[str] = []
        seen: set[str] = set()
        for bundle in self._active_bundles_locked():
            aid = bundle.app_id.strip()
            if aid and aid not in seen:
                seen.add(aid)
                ordered.append(aid)
        for spec in self._catalog:
            for raw_app in spec.used_by_apps:
                aid = raw_app.strip()
                if aid and aid not in seen:
                    seen.add(aid)
                    ordered.append(aid)
        return tuple(ordered)

    def discovered_app_ids(self) -> tuple[str, ...]:
        """Return ordered Wield application/module IDs derived from catalog `used_by_apps` and active bundles."""
        with self._lock:
            return self._discovered_app_ids_locked()

    def get_bundles_for_app(self, app_id: str) -> tuple[AppBundleSpec, ...]:
        """Return declarative `AppBundleSpec` presets active for `app_id`, default preset first."""
        with self._lock:
            return get_app_bundles(app_id, bundles=self._active_bundles_locked())

    def kind_counts_for_app(self, app_id: str = "all") -> dict[str, int]:
        """Return per-`AssetKindFilter` counts scoped to `app_id` (`"all"` or a specific module ID)."""
        with self._lock:
            if app_id == "all":
                scoped = list(self._catalog)
            else:
                scoped = [spec for spec in self._catalog if app_id in spec.used_by_apps]
            counts: dict[str, int] = {"all": len(scoped)}
            for kind in AssetKind:
                counts[kind.value] = sum(1 for spec in scoped if spec.kind == kind)
            return counts

    def _compute_bundle_readiness_locked(
        self,
        bundle: AppBundleSpec,
        by_id: Mapping[str, AssetItemState],
        *,
        bundle_running: bool,
    ) -> BundleReadiness:
        effective_ids = tuple(aid for aid in bundle.asset_ids if aid in by_id)
        ready_ids = tuple(aid for aid in effective_ids if by_id[aid].progress.status == AssetInstallStatus.INSTALLED)
        missing_ids = tuple(aid for aid in effective_ids if by_id[aid].progress.status != AssetInstallStatus.INSTALLED)
        missing_size = sum(max(0, by_id[aid].spec.size_bytes) for aid in missing_ids)
        is_blocked = any(self._is_url_blocked_locked(by_id[aid].effective_url) for aid in missing_ids)
        is_running = bundle_running and (self._active_bundle_id == bundle.bundle_id)
        return BundleReadiness(
            bundle=bundle,
            ready_asset_ids=ready_ids,
            missing_asset_ids=missing_ids,
            ready_count=len(ready_ids),
            total_count=len(effective_ids),
            missing_size_bytes=missing_size,
            is_running=is_running,
            is_blocked_by_privacy_lock=is_blocked,
        )

    def get_bundle_readiness_for_app(
        self,
        app_id: str,
        *,
        summary: HubSummary | None = None,
    ) -> tuple[BundleReadiness, ...]:
        """Return `BundleReadiness` entries for `app_id` in canonical preset order (default first)."""
        snap = summary if summary is not None else self.summary()
        ordered_specs = self.get_bundles_for_app(app_id)
        return tuple(
            snap.bundle_readiness[spec.bundle_id] for spec in ordered_specs if spec.bundle_id in snap.bundle_readiness
        )

    def list_states(
        self,
        category: AssetCategory = "all",
        *,
        app_id: str = "all",
        kind_filter: AssetKindFilter = "all",
    ) -> list[AssetItemState]:
        """Return asset states filtered by app/module ID and/or asset kind (preserving legacy `category`)."""
        if category == "hf_search" or app_id == "hf_search":
            return []
        with self._lock:
            result: list[AssetItemState] = []
            for spec in self._catalog:
                if app_id != "all" and app_id not in spec.used_by_apps:
                    continue
                if category != "all" and spec.kind.value != category:
                    continue
                if kind_filter != "all" and spec.kind.value != kind_filter:
                    continue
                result.append(self._build_item_state_locked(spec))
            return result

    def _invalidate_disk_usage_cache_locked(self) -> None:
        """Invalidate cached disk totals; `models/`+`bin/` stay cheap while `envs/` scans asynchronously."""
        self._cached_models_bin_usage = None
        self._cached_envs_bytes = None
        self._disk_scan_gen += 1

    def _refresh_models_bin_usage_locked(self) -> tuple[int, int]:
        """Measure `models/` and `bin/` quickly via `os.scandir` (~1 ms; never walks `envs/`)."""
        models_path = self._effective_paths.models.resolve()
        bin_path = self._effective_paths.bin.resolve()
        models_bytes = _directory_disk_bytes(models_path)
        bin_bytes = 0 if bin_path == models_path else _directory_disk_bytes(bin_path)
        self._cached_models_bin_usage = (models_bytes, bin_bytes)
        return models_bytes, bin_bytes

    def _estimate_envs_bytes_locked(self, states: Sequence[AssetItemState]) -> int:
        """Fast O(1) estimate for `envs/` from inspected `COMPONENT_ENV` assets (zero venv walk)."""
        envs_bytes = 0
        for st in states:
            if st.spec.kind != AssetKind.COMPONENT_ENV or st.progress.status != AssetInstallStatus.INSTALLED:
                continue
            envs_bytes += max(0, int(st.progress.downloaded_bytes or st.progress.total_bytes or 0))
        return envs_bytes

    def refresh_disk_usage(self, *, sync: bool = False) -> tuple[int, int, int]:
        """Compute exact `(models_bytes, bin_bytes, envs_bytes)` on disk (sync or async daemon worker)."""
        if sync:
            with self._lock:
                gen = self._disk_scan_gen
                models_path = self._effective_paths.models.resolve()
                bin_path = self._effective_paths.bin.resolve()
                envs_path = self._effective_paths.envs.resolve()
            models_bytes = _directory_disk_bytes(models_path)
            bin_bytes = 0 if bin_path == models_path else _directory_disk_bytes(bin_path)
            envs_bytes = 0 if envs_path in {models_path, bin_path} else _directory_disk_bytes(envs_path)
            changed = False
            with self._lock:
                if self._disk_scan_gen == gen:
                    changed = (
                        self._cached_models_bin_usage != (models_bytes, bin_bytes)
                        or self._cached_envs_bytes != envs_bytes
                    )
                    self._cached_models_bin_usage = (models_bytes, bin_bytes)
                    self._cached_envs_bytes = envs_bytes
            if changed:
                self._notify_state_changed()
            return models_bytes, bin_bytes, envs_bytes

        self.schedule_disk_usage_refresh()
        with self._lock:
            models_bytes, bin_bytes = (
                self._cached_models_bin_usage
                if self._cached_models_bin_usage is not None
                else self._refresh_models_bin_usage_locked()
            )
            if self._cached_envs_bytes is not None:
                envs_bytes = self._cached_envs_bytes
            else:
                states = [self._build_item_state_locked(spec) for spec in self._catalog]
                envs_bytes = self._estimate_envs_bytes_locked(states)
            return models_bytes, bin_bytes, envs_bytes

    def schedule_disk_usage_refresh(self) -> None:
        """Schedule a debounced non-blocking background `os.scandir` measurement (including `envs/`)."""
        with self._lock:
            self._disk_scan_cancel.clear()
            if self._disk_scan_thread is not None and self._disk_scan_thread.is_alive():
                self._disk_scan_rerun = True
                return

            cancel_ev = self._disk_scan_cancel

            def _scan_worker() -> None:
                while True:
                    if cancel_ev.is_set():
                        with self._lock:
                            self._disk_scan_rerun = False
                            self._disk_scan_thread = None
                        return
                    with self._lock:
                        self._disk_scan_rerun = False
                        gen = self._disk_scan_gen
                        models_path = self._effective_paths.models.resolve()
                        bin_path = self._effective_paths.bin.resolve()
                        envs_path = self._effective_paths.envs.resolve()
                    models_bytes = _directory_disk_bytes(models_path, cancel_event=cancel_ev)
                    if cancel_ev.is_set():
                        with self._lock:
                            self._disk_scan_rerun = False
                            self._disk_scan_thread = None
                        return
                    bin_bytes = (
                        0 if bin_path == models_path else _directory_disk_bytes(bin_path, cancel_event=cancel_ev)
                    )
                    if cancel_ev.is_set():
                        with self._lock:
                            self._disk_scan_rerun = False
                            self._disk_scan_thread = None
                        return
                    envs_bytes = (
                        0
                        if envs_path in {models_path, bin_path}
                        else _directory_disk_bytes(envs_path, cancel_event=cancel_ev)
                    )
                    if cancel_ev.is_set():
                        with self._lock:
                            self._disk_scan_rerun = False
                            self._disk_scan_thread = None
                        return
                    changed = False
                    should_continue = False
                    with self._lock:
                        if self._disk_scan_gen == gen:
                            changed = (
                                self._cached_models_bin_usage != (models_bytes, bin_bytes)
                                or self._cached_envs_bytes != envs_bytes
                            )
                            self._cached_models_bin_usage = (models_bytes, bin_bytes)
                            self._cached_envs_bytes = envs_bytes
                        if self._disk_scan_rerun and not cancel_ev.is_set():
                            should_continue = True
                        else:
                            self._disk_scan_thread = None
                    if changed:
                        self._notify_state_changed()
                    if not should_continue:
                        return

            thread = threading.Thread(
                target=_scan_worker,
                name="wield-model-hub-disk-scan",
                daemon=True,
            )
            self._disk_scan_thread = thread
            thread.start()

    def summary(self) -> HubSummary:
        with self._lock:
            states = [self._build_item_state_locked(spec) for spec in self._catalog]
            by_id = {st.spec.asset_id: st for st in states}
            ready_count = sum(1 for st in states if st.progress.status == AssetInstallStatus.INSTALLED)
            active_count = sum(1 for st in states if st.is_active_download) + len(self._hf_active_repos)
            bundle_running = (
                self._active_bundle_id is not None
                and self._bundle_thread is not None
                and self._bundle_thread.is_alive()
            )
            active_bundle_id = self._active_bundle_id if bundle_running else None

            active_bundles = self._active_bundles_locked()
            bundle_readiness: dict[str, BundleReadiness] = {
                bundle.bundle_id: self._compute_bundle_readiness_locked(
                    bundle,
                    by_id,
                    bundle_running=bundle_running,
                )
                for bundle in active_bundles
            }

            default_readiness = bundle_readiness.get(DEFAULT_SUBTITLE_BUNDLE_ID)
            if default_readiness is not None:
                missing_essential = default_readiness.missing_asset_ids
            else:
                missing_essential = tuple(
                    aid
                    for aid in ESSENTIAL_SUBTITLE_BUNDLE_IDS
                    if aid in by_id and by_id[aid].progress.status != AssetInstallStatus.INSTALLED
                )

            counts: dict[str, int] = {"all": len(states)}
            for kind in AssetKind:
                counts[kind.value] = sum(1 for st in states if st.spec.kind == kind)

            discovered_apps = self._discovered_app_ids_locked()
            app_counts: dict[str, int] = {"all": len(states)}
            for aid in discovered_apps:
                app_counts[aid] = sum(1 for st in states if aid in st.spec.used_by_apps)

            # Never synchronously walk 30,000+ `envs/` files inside `summary()`; use cached
            # `models/`+`bin/` counts and cached/O(1)-estimated `envs/` totals.
            if self._cached_models_bin_usage is not None:
                models_bytes, bin_bytes = self._cached_models_bin_usage
            else:
                models_bytes, bin_bytes = self._refresh_models_bin_usage_locked()
            envs_bytes = (
                self._cached_envs_bytes
                if self._cached_envs_bytes is not None
                else self._estimate_envs_bytes_locked(states)
            )
            privacy_lock = bool(self._config.privacy_lock)
            readonly_mount_count = len(self._external_model_mounts)
            mounted_llm_count = sum(1 for rec in self._local_llm_records if rec.readonly)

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
            app_counts=app_counts,
            discovered_apps=discovered_apps,
            bundle_readiness=bundle_readiness,
            active_bundle_id=active_bundle_id,
            readonly_mount_count=readonly_mount_count,
            mounted_llm_count=mounted_llm_count,
        )

    def resolved_open_directory(self, asset_id: str) -> Path:
        """Return the directory that `打开目录` should reveal for `asset_id`."""
        with self._lock:
            spec = self._specs_by_id[asset_id]
            state = self._build_item_state_locked(spec)
            target = self._downloader.target_path_for(spec)
        candidate = Path(state.local_path)
        if candidate.is_dir():
            return candidate
        if candidate.is_file():
            return candidate.parent
        if target.is_dir():
            return target
        return target.parent

    def installed_hf_repos(self) -> dict[str, str]:
        """Return `{repo_id_lower: asset_id}` for every curated or custom HF asset currently installed."""
        with self._lock:
            installed: dict[str, str] = {}
            for spec in self._catalog:
                if not spec.hf_repo_id.strip():
                    continue
                st = self._build_item_state_locked(spec)
                if st.progress.status == AssetInstallStatus.INSTALLED:
                    installed[spec.hf_repo_id.strip().lower()] = spec.asset_id
            return installed

    def get_cached_hf_inspect(self, repo_id: str) -> HfRepoInspectState | None:
        with self._lock:
            return self._hf_inspect_cache.get(repo_id.strip())

    def get_hf_download_progress(self, repo_id: str) -> AssetDownloadProgress | None:
        with self._lock:
            return self._hf_download_progress.get(repo_id.strip())

    def active_hf_downloads(self) -> dict[str, AssetDownloadProgress]:
        with self._lock:
            return dict(self._hf_download_progress)

    # ------------------------------------------------------------------
    # Read-Only External GGUF Model Mounts & Local LLM Discovery
    # ------------------------------------------------------------------

    def list_readonly_mounts(self) -> list[ExternalModelMount]:
        """Return all configured external read-only local model directory mounts (`readonly=True`)."""
        with self._lock:
            return list(self._external_model_mounts)

    def list_local_llm_models(self, *, readonly_only: bool = False) -> list[LocalLlmModelRecord]:
        """Return discovered local GGUF models (managed `<models_dir>/llm/` and/or read-only mounts)."""
        with self._lock:
            if readonly_only:
                return [rec for rec in self._local_llm_records if rec.readonly]
            return list(self._local_llm_records)

    def add_readonly_model_mount(self, path: str | Path, *, label: str = "") -> ExternalModelMount:
        """Mount an existing external local GGUF folder read-only (`readonly=True`) in `config.toml`."""
        raw = str(path).strip()
        if not raw:
            raise ValueError("挂载目录路径不能为空。")
        candidate = Path(raw).expanduser()
        if candidate.is_symlink():
            raise ValueError(f"出于安全隔离要求，不支持直接挂载符号链接目录：{candidate}")
        resolved = candidate.resolve()
        if not resolved.is_dir():
            raise ValueError(f"挂载目录不存在或不是文件夹：{resolved}")

        updated_cfg: WieldConfig | None = None
        with self._lock:
            # Reuse existing mount entry if the same resolved directory is already mounted.
            for existing_entry in self._config.readonly_model_mounts:
                try:
                    existing_resolved = Path(existing_entry.path).expanduser().resolve()
                except OSError:
                    continue
                if existing_resolved == resolved:
                    self._refresh_local_llm_mounts_locked()
                    for mount_summary in self._external_model_mounts:
                        if mount_summary.mount_id == existing_entry.mount_id:
                            return mount_summary

            existing_ids = [item.mount_id for item in self._config.readonly_model_mounts]
            new_entry = make_readonly_mount_entry(resolved, label=label, existing_ids=existing_ids)

            def _apply(cfg: WieldConfig) -> WieldConfig:
                next_mounts = list(cfg.readonly_model_mounts)
                next_mounts.append(new_entry)
                cfg.readonly_model_mounts = next_mounts
                return cfg

            updated_cfg = self._config_manager.update(_apply)
            self._config = updated_cfg
            self._sync_downloader_with_config(updated_cfg)
            self._downloader.add_readonly_mount(resolved)
            self._refresh_local_llm_mounts_locked()
            mount_result = next(
                (m for m in self._external_model_mounts if m.mount_id == new_entry.mount_id),
                ExternalModelMount(
                    mount_id=new_entry.mount_id,
                    path=new_entry.path,
                    label=new_entry.label,
                    readonly=True,
                ),
            )

        if updated_cfg is not None:
            self._notify_config_changed(updated_cfg)
        self._notify_state_changed()
        return mount_result

    def remove_readonly_model_mount(self, mount_id: str) -> bool:
        """Remove a read-only mount entry from `config.toml` ONLY — NEVER touches any file on disk."""
        cleaned_id = mount_id.strip()
        if not cleaned_id:
            return False

        updated_cfg: WieldConfig | None = None
        removed_path: Path | None = None
        with self._lock:
            target_entry = next(
                (item for item in self._config.readonly_model_mounts if item.mount_id == cleaned_id),
                None,
            )
            if target_entry is None:
                return False
            try:
                removed_path = Path(target_entry.path).expanduser().resolve()
            except OSError:
                removed_path = None

            def _apply(cfg: WieldConfig) -> WieldConfig:
                cfg.readonly_model_mounts = [item for item in cfg.readonly_model_mounts if item.mount_id != cleaned_id]
                return cfg

            updated_cfg = self._config_manager.update(_apply)
            self._config = updated_cfg
            self._sync_downloader_with_config(updated_cfg)
            if removed_path is not None and removed_path not in self._readonly_mounts:
                self._downloader.remove_readonly_mount(removed_path)
            self._refresh_local_llm_mounts_locked()

        if updated_cfg is not None:
            self._notify_config_changed(updated_cfg)
        self._notify_state_changed()
        return True

    def delete_local_llm_model(self, model_id_or_path: str | Path) -> bool:
        """Hard safety fence for local LLM deletion: ALWAYS raises `ReadOnlyAssetError` for mounted files."""
        raw = str(model_id_or_path).strip()
        if not raw:
            return False
        with self._lock:
            mounts = self._all_readonly_mount_paths_locked()
            matched_record = next(
                (
                    rec
                    for rec in self._local_llm_records
                    if rec.model_id == raw or rec.primary_path == raw or raw in rec.shard_paths
                ),
                None,
            )
            if matched_record is not None:
                if matched_record.readonly or matched_record.mount_id or matched_record.source == "readonly_mount":
                    raise ReadOnlyAssetError(
                        f"只读外部挂载目录受硬保护，禁止删除原始 GGUF 文件：{matched_record.primary_path}"
                    )
                for shard in matched_record.shard_paths or (matched_record.primary_path,):
                    assert_not_readonly_llm_path(shard, mounts)
                if matched_record.model_id in self._specs_by_id:
                    return self.delete_asset(matched_record.model_id)
                raise ReadOnlyAssetError(f"拒绝直接删除未纳入托管清单的本地模型路径：{matched_record.primary_path}")

            if is_path_within_readonly_mounts(raw, mounts):
                raise ReadOnlyAssetError(f"只读外部挂载目录受硬保护，禁止删除原始文件：{raw}")
            if raw in self._specs_by_id:
                return self.delete_asset(raw)
        return False

    # ------------------------------------------------------------------
    # Hugging Face Search, Tree Inspection & Ad-Hoc Multi-File Downloads
    # ------------------------------------------------------------------

    def _build_hf_inspect_snapshot(
        self,
        repo_id: str,
        files: tuple[HfRepoFileEntry, ...],
        existing_summary: HfSearchModelSummary | None,
    ) -> tuple[HfSearchModelSummary, HfRepoInspectState]:
        detected = detect_sherpa_engine_from_files([f.path for f in files], repo_id=repo_id)
        if not detected and existing_summary is not None:
            detected = existing_summary.detected_engine
        gguf_variants = group_gguf_quant_variants(files)
        if not detected and gguf_variants:
            detected = "gguf"

        selected_quant = gguf_variants[0].quant_label if gguf_variants else ""
        if gguf_variants:
            total_size = gguf_variants[0].total_size_bytes
        else:
            total_size = sum(max(0, int(f.size_bytes)) for f in files)

        license_spdx = existing_summary.license_spdx if existing_summary is not None else ""
        author = existing_summary.author if existing_summary is not None else repo_id.partition("/")[0]
        lic_notice, lic_warning = llm_license_notice_zh(license_spdx) if gguf_variants else ("", False)

        enriched_summary = HfSearchModelSummary(
            repo_id=repo_id,
            author=author,
            downloads=existing_summary.downloads if existing_summary is not None else 0,
            likes=existing_summary.likes if existing_summary is not None else 0,
            license_spdx=license_spdx,
            last_modified=existing_summary.last_modified if existing_summary is not None else "",
            tags=existing_summary.tags if existing_summary is not None else (),
            detected_engine=detected,
            estimated_size_bytes=total_size,
            files=files,
        )
        inspected_state = HfRepoInspectState(
            repo_id=repo_id,
            loading=False,
            summary=enriched_summary,
            files=files,
            detected_engine=detected,
            total_size_bytes=total_size,
            license_spdx=license_spdx,
            error="",
            blocked_by_privacy_lock=False,
            gguf_variants=gguf_variants,
            selected_quant_label=selected_quant,
            license_notice=lic_notice,
            license_warning=lic_warning,
        )
        return enriched_summary, inspected_state

    def search_huggingface(
        self,
        query: str,
        *,
        sort: str = "downloads",
        limit: int = 20,
        gguf_only: bool = False,
    ) -> list[HfSearchModelSummary]:
        """Synchronously search Hugging Face Hub (ASR or GGUF) or resolve a pasted `owner/repo` / URL."""
        cleaned_query = query.strip()
        cleaned_sort = sort.strip() or "downloads"
        mode: HfSearchMode = "gguf" if gguf_only else "all"

        if self.privacy_lock:
            blocked_state = HfSearchState(
                query=cleaned_query,
                sort=cleaned_sort,
                loading=False,
                results=(),
                error=HF_PRIVACY_LOCK_NOTICE,
                blocked_by_privacy_lock=True,
                search_mode=mode,
            )
            with self._lock:
                self._hf_search_state = blocked_state
            self._notify_hf_search_updated(blocked_state)
            raise OfflinePrivacyBlockedError(HF_PRIVACY_LOCK_NOTICE)

        direct_repo, free_query = parse_hf_query_or_repo(cleaned_query)
        try:
            if direct_repo is not None:
                try:
                    direct_summary = self._hf_client.fetch_repo_summary(direct_repo)
                    results = [direct_summary]
                    if direct_summary.files:
                        _enriched, inspect_snapshot = self._build_hf_inspect_snapshot(
                            direct_summary.repo_id,
                            direct_summary.files,
                            direct_summary,
                        )
                        with self._lock:
                            self._hf_inspect_cache[direct_summary.repo_id] = inspect_snapshot
                except HuggingFaceHubError:
                    if gguf_only:
                        results = self._hf_client.search_gguf_repos(direct_repo, limit=limit, sort=cleaned_sort)
                    else:
                        results = self._hf_client.search_models(direct_repo, limit=limit, sort=cleaned_sort)
            elif gguf_only:
                results = self._hf_client.search_gguf_repos(free_query, limit=limit, sort=cleaned_sort)
            else:
                results = self._hf_client.search_models(free_query, limit=limit, sort=cleaned_sort)
        except OfflinePrivacyBlockedError:
            blocked_state = HfSearchState(
                query=cleaned_query,
                sort=cleaned_sort,
                loading=False,
                results=(),
                error=HF_PRIVACY_LOCK_NOTICE,
                blocked_by_privacy_lock=True,
                search_mode=mode,
            )
            with self._lock:
                self._hf_search_state = blocked_state
            self._notify_hf_search_updated(blocked_state)
            raise
        except (HuggingFaceHubError, ValueError) as exc:
            err_state = HfSearchState(
                query=cleaned_query,
                sort=cleaned_sort,
                loading=False,
                results=(),
                error=f"搜索 Hugging Face 模型失败：{exc}",
                blocked_by_privacy_lock=False,
                search_mode=mode,
            )
            with self._lock:
                self._hf_search_state = err_state
            self._notify_hf_search_updated(err_state)
            raise

        next_state = HfSearchState(
            query=cleaned_query,
            sort=cleaned_sort,
            loading=False,
            results=tuple(results),
            error="",
            blocked_by_privacy_lock=False,
            search_mode=mode,
        )
        with self._lock:
            for item in results:
                self._hf_summaries_by_repo[item.repo_id] = item
            self._hf_search_state = next_state
        self._notify_hf_search_updated(next_state)
        return results

    def start_hf_search(
        self,
        query: str,
        *,
        sort: str = "downloads",
        limit: int = 20,
        gguf_only: bool = False,
    ) -> bool:
        """Start a non-blocking Hugging Face search on a daemon thread (UI entry point)."""
        cleaned_query = query.strip()
        cleaned_sort = sort.strip() or "downloads"
        mode: HfSearchMode = "gguf" if gguf_only else "all"

        if self.privacy_lock:
            blocked_state = HfSearchState(
                query=cleaned_query,
                sort=cleaned_sort,
                loading=False,
                results=(),
                error=HF_PRIVACY_LOCK_NOTICE,
                blocked_by_privacy_lock=True,
                search_mode=mode,
            )
            with self._lock:
                self._hf_search_seq += 1
                self._hf_search_state = blocked_state
            self._notify_hf_search_updated(blocked_state)
            return False

        with self._lock:
            self._hf_search_seq += 1
            seq = self._hf_search_seq
            loading_state = HfSearchState(
                query=cleaned_query,
                sort=cleaned_sort,
                loading=True,
                results=self._hf_search_state.results,
                error="",
                blocked_by_privacy_lock=False,
                search_mode=mode,
            )
            self._hf_search_state = loading_state

        self._notify_hf_search_updated(loading_state)

        def _worker() -> None:
            try:
                direct_repo, free_query = parse_hf_query_or_repo(cleaned_query)
                if self.privacy_lock:
                    raise OfflinePrivacyBlockedError(HF_PRIVACY_LOCK_NOTICE)
                if direct_repo is not None:
                    try:
                        direct_summary = self._hf_client.fetch_repo_summary(direct_repo)
                        results = [direct_summary]
                        if direct_summary.files:
                            _enriched, snap = self._build_hf_inspect_snapshot(
                                direct_summary.repo_id,
                                direct_summary.files,
                                direct_summary,
                            )
                            with self._lock:
                                self._hf_inspect_cache[direct_summary.repo_id] = snap
                    except HuggingFaceHubError:
                        if gguf_only:
                            results = self._hf_client.search_gguf_repos(direct_repo, limit=limit, sort=cleaned_sort)
                        else:
                            results = self._hf_client.search_models(direct_repo, limit=limit, sort=cleaned_sort)
                elif gguf_only:
                    results = self._hf_client.search_gguf_repos(free_query, limit=limit, sort=cleaned_sort)
                else:
                    results = self._hf_client.search_models(free_query, limit=limit, sort=cleaned_sort)
                final_state = HfSearchState(
                    query=cleaned_query,
                    sort=cleaned_sort,
                    loading=False,
                    results=tuple(results),
                    error="",
                    blocked_by_privacy_lock=False,
                    search_mode=mode,
                )
            except OfflinePrivacyBlockedError:
                results = []
                final_state = HfSearchState(
                    query=cleaned_query,
                    sort=cleaned_sort,
                    loading=False,
                    results=(),
                    error=HF_PRIVACY_LOCK_NOTICE,
                    blocked_by_privacy_lock=True,
                    search_mode=mode,
                )
            except Exception as exc:
                results = []
                final_state = HfSearchState(
                    query=cleaned_query,
                    sort=cleaned_sort,
                    loading=False,
                    results=(),
                    error=f"搜索 Hugging Face 模型失败：{exc}",
                    blocked_by_privacy_lock=False,
                    search_mode=mode,
                )

            should_notify = False
            with self._lock:
                if seq == self._hf_search_seq:
                    for item in results:
                        self._hf_summaries_by_repo[item.repo_id] = item
                    self._hf_search_state = final_state
                    should_notify = True
            if should_notify:
                self._notify_hf_search_updated(final_state)

        thread = threading.Thread(target=_worker, name="wield-hf-search", daemon=True)
        with self._lock:
            self._hf_search_thread = thread
        thread.start()
        return True

    def inspect_hf_repo(self, repo_id: str) -> HfRepoInspectState:
        """Synchronously inspect a Hugging Face repository's runtime file tree & detected ASR engine."""
        validated_repo = validate_hf_repo_id(repo_id)
        with self._lock:
            existing_summary = self._hf_summaries_by_repo.get(validated_repo)

        if self.privacy_lock:
            blocked_state = HfRepoInspectState(
                repo_id=validated_repo,
                loading=False,
                summary=existing_summary,
                files=(),
                detected_engine=existing_summary.detected_engine if existing_summary else "",
                total_size_bytes=existing_summary.estimated_size_bytes if existing_summary else 0,
                license_spdx=existing_summary.license_spdx if existing_summary else "",
                error=HF_PRIVACY_LOCK_NOTICE,
                blocked_by_privacy_lock=True,
            )
            with self._lock:
                self._hf_inspect_state = blocked_state
            self._notify_hf_inspect_updated(blocked_state)
            raise OfflinePrivacyBlockedError(HF_PRIVACY_LOCK_NOTICE)

        try:
            if existing_summary is None:
                try:
                    fetched_summary = self._hf_client.fetch_repo_summary(validated_repo)
                    existing_summary = fetched_summary
                    files = fetched_summary.files
                except HuggingFaceHubError:
                    files = self._hf_client.fetch_repo_tree(validated_repo, include_all=False)
            else:
                files = self._hf_client.fetch_repo_tree(validated_repo, include_all=False)
        except OfflinePrivacyBlockedError:
            blocked_state = HfRepoInspectState(
                repo_id=validated_repo,
                loading=False,
                summary=existing_summary,
                error=HF_PRIVACY_LOCK_NOTICE,
                blocked_by_privacy_lock=True,
            )
            with self._lock:
                self._hf_inspect_state = blocked_state
            self._notify_hf_inspect_updated(blocked_state)
            raise
        except (HuggingFaceHubError, ValueError) as exc:
            err_state = HfRepoInspectState(
                repo_id=validated_repo,
                loading=False,
                summary=existing_summary,
                error=f"读取仓库文件列表失败：{exc}",
                blocked_by_privacy_lock=False,
            )
            with self._lock:
                self._hf_inspect_state = err_state
            self._notify_hf_inspect_updated(err_state)
            raise

        enriched_summary, inspected_state = self._build_hf_inspect_snapshot(validated_repo, files, existing_summary)
        with self._lock:
            self._hf_summaries_by_repo[validated_repo] = enriched_summary
            self._hf_inspect_cache[validated_repo] = inspected_state
            self._hf_inspect_state = inspected_state
            # Refresh matching entry inside latest search results so card shows updated size & engine.
            if self._hf_search_state.results:
                updated_results = tuple(
                    enriched_summary if item.repo_id == validated_repo else item
                    for item in self._hf_search_state.results
                )
                self._hf_search_state = replace(self._hf_search_state, results=updated_results)
        self._notify_hf_inspect_updated(inspected_state)
        return inspected_state

    def start_hf_inspect(self, repo_id: str, *, force_refresh: bool = False) -> bool:
        """Start a non-blocking Hugging Face file-tree inspection on a daemon thread."""
        validated_repo = validate_hf_repo_id(repo_id)

        with self._lock:
            existing_summary = self._hf_summaries_by_repo.get(validated_repo)
            cached = self._hf_inspect_cache.get(validated_repo)

        if not force_refresh and cached is not None and cached.files and not cached.error:
            with self._lock:
                self._hf_inspect_seq += 1
                self._hf_inspect_state = cached
            self._notify_hf_inspect_updated(cached)
            return True

        if self.privacy_lock:
            blocked_state = HfRepoInspectState(
                repo_id=validated_repo,
                loading=False,
                summary=existing_summary,
                files=(),
                detected_engine=existing_summary.detected_engine if existing_summary else "",
                total_size_bytes=existing_summary.estimated_size_bytes if existing_summary else 0,
                license_spdx=existing_summary.license_spdx if existing_summary else "",
                error=HF_PRIVACY_LOCK_NOTICE,
                blocked_by_privacy_lock=True,
            )
            with self._lock:
                self._hf_inspect_seq += 1
                self._hf_inspect_state = blocked_state
            self._notify_hf_inspect_updated(blocked_state)
            return False

        with self._lock:
            self._hf_inspect_seq += 1
            seq = self._hf_inspect_seq
            loading_state = HfRepoInspectState(
                repo_id=validated_repo,
                loading=True,
                summary=existing_summary,
                files=existing_summary.files if existing_summary is not None else (),
                detected_engine=existing_summary.detected_engine if existing_summary is not None else "",
                total_size_bytes=existing_summary.estimated_size_bytes if existing_summary is not None else 0,
                license_spdx=existing_summary.license_spdx if existing_summary is not None else "",
                error="",
                blocked_by_privacy_lock=False,
            )
            self._hf_inspect_state = loading_state

        self._notify_hf_inspect_updated(loading_state)

        def _worker() -> None:
            try:
                if self.privacy_lock:
                    raise OfflinePrivacyBlockedError(HF_PRIVACY_LOCK_NOTICE)
                with self._lock:
                    summary_now = self._hf_summaries_by_repo.get(validated_repo)
                if summary_now is None:
                    try:
                        fetched_summary = self._hf_client.fetch_repo_summary(validated_repo)
                        summary_now = fetched_summary
                        files = fetched_summary.files
                    except HuggingFaceHubError:
                        files = self._hf_client.fetch_repo_tree(validated_repo, include_all=False)
                else:
                    files = self._hf_client.fetch_repo_tree(validated_repo, include_all=False)
                enriched, final_state = self._build_hf_inspect_snapshot(validated_repo, files, summary_now)
            except OfflinePrivacyBlockedError:
                enriched = None
                final_state = HfRepoInspectState(
                    repo_id=validated_repo,
                    loading=False,
                    summary=existing_summary,
                    error=HF_PRIVACY_LOCK_NOTICE,
                    blocked_by_privacy_lock=True,
                )
            except Exception as exc:
                enriched = None
                final_state = HfRepoInspectState(
                    repo_id=validated_repo,
                    loading=False,
                    summary=existing_summary,
                    error=f"读取仓库文件列表失败：{exc}",
                    blocked_by_privacy_lock=False,
                )

            should_notify = False
            with self._lock:
                if enriched is not None:
                    self._hf_summaries_by_repo[validated_repo] = enriched
                    self._hf_inspect_cache[validated_repo] = final_state
                    if self._hf_search_state.results:
                        updated_results = tuple(
                            enriched if item.repo_id == validated_repo else item
                            for item in self._hf_search_state.results
                        )
                        self._hf_search_state = replace(self._hf_search_state, results=updated_results)
                if seq == self._hf_inspect_seq:
                    self._hf_inspect_state = final_state
                    should_notify = True
            if should_notify:
                self._notify_hf_inspect_updated(final_state)

        thread = threading.Thread(target=_worker, name="wield-hf-inspect", daemon=True)
        with self._lock:
            self._hf_inspect_thread = thread
        thread.start()
        return True

    def _resolve_custom_asset_id_for_repo_locked(self, repo_id: str, *, quant_label: str = "") -> str:
        repo_lower = repo_id.strip().lower()
        quant_lower = quant_label.strip().lower()
        if quant_lower:
            for llm_entry in self._config.custom_llm_models:
                if (
                    llm_entry.hf_repo_id.strip().lower() == repo_lower
                    and llm_entry.quant_label.strip().lower() == quant_lower
                ):
                    return llm_entry.asset_id
            return custom_llm_asset_id(repo_id, quant_label)
        for entry in self._config.custom_asr_models:
            if entry.hf_repo_id.strip().lower() == repo_lower:
                return entry.asset_id
        for llm_entry in self._config.custom_llm_models:
            if llm_entry.hf_repo_id.strip().lower() == repo_lower:
                return llm_entry.asset_id
        return custom_hf_asset_id(repo_id)

    def _run_hf_repo_download(
        self,
        repo_id: str,
        *,
        files: Sequence[HfRepoFileEntry] | None = None,
        quant_label: str = "",
        display_name: str = "",
        engine: str = "",
        license_spdx: str = "",
        cancel_event: threading.Event,
    ) -> AssetDownloadProgress:
        validated_repo = validate_hf_repo_id(repo_id)
        slug = sanitize_hf_repo_slug(validated_repo)

        with self._lock:
            initial_asset_id = self._resolve_custom_asset_id_for_repo_locked(validated_repo, quant_label=quant_label)
            cached_inspect = self._hf_inspect_cache.get(validated_repo)
            cached_summary = self._hf_summaries_by_repo.get(validated_repo)
            downloader = self._downloader
            effective_models = self._effective_paths.models
            hf_endpoint = self._config.custom_hf_endpoint
            privacy_lock = bool(self._config.privacy_lock)

        if privacy_lock:
            blocked = AssetDownloadProgress(
                asset_id=initial_asset_id,
                status=AssetInstallStatus.ERROR,
                message=HF_PRIVACY_LOCK_NOTICE,
            )
            with self._lock:
                self._hf_download_progress[validated_repo] = blocked
            self._notify_hf_download_progress(validated_repo, blocked)
            self._notify_error(initial_asset_id, HF_PRIVACY_LOCK_NOTICE)
            self._notify_state_changed()
            raise OfflinePrivacyBlockedError(HF_PRIVACY_LOCK_NOTICE)

        resolved_files: tuple[HfRepoFileEntry, ...]
        if files is not None and len(files) > 0:
            resolved_files = tuple(files)
        elif cached_inspect is not None and cached_inspect.files:
            resolved_files = cached_inspect.files
        elif cached_summary is not None and cached_summary.files:
            resolved_files = cached_summary.files
        else:
            resolved_files = self._hf_client.fetch_repo_tree(validated_repo, include_all=False)

        if not resolved_files:
            err = AssetDownloadError(f"仓库 {validated_repo} 中未找到可下载的运行时模型文件。")
            failed = AssetDownloadProgress(
                asset_id=initial_asset_id,
                status=AssetInstallStatus.ERROR,
                message=str(err),
            )
            with self._lock:
                self._hf_download_progress[validated_repo] = failed
            self._notify_hf_download_progress(validated_repo, failed)
            self._notify_error(initial_asset_id, str(err))
            self._notify_state_changed()
            raise err

        eff_engine = engine.strip().lower()
        if not eff_engine:
            eff_engine = detect_sherpa_engine_from_files(
                [f.path for f in resolved_files],
                repo_id=validated_repo,
            ).lower()
        if not eff_engine and cached_inspect is not None:
            eff_engine = cached_inspect.detected_engine.strip().lower()
        if not eff_engine and cached_summary is not None:
            eff_engine = cached_summary.detected_engine.strip().lower()

        is_asr = eff_engine in _ASR_ENGINE_MAP
        gguf_variants = group_gguf_quant_variants(resolved_files) if not is_asr else ()
        is_llm_gguf = (not is_asr) and (eff_engine == "gguf" or bool(quant_label.strip()) or bool(gguf_variants))

        selected_variant: GgufQuantVariant | None = None
        if is_llm_gguf:
            if not gguf_variants:
                err = AssetDownloadError(f"仓库 {validated_repo} 中未找到可下载的 GGUF 量化权重文件。")
                failed = AssetDownloadProgress(
                    asset_id=initial_asset_id,
                    status=AssetInstallStatus.ERROR,
                    message=str(err),
                )
                with self._lock:
                    self._hf_download_progress[validated_repo] = failed
                self._notify_hf_download_progress(validated_repo, failed)
                self._notify_error(initial_asset_id, str(err))
                self._notify_state_changed()
                raise err

            wanted_quant = quant_label.strip().lower()
            if wanted_quant:
                selected_variant = next(
                    (v for v in gguf_variants if v.quant_label.strip().lower() == wanted_quant),
                    None,
                )
                if selected_variant is None:
                    err = AssetDownloadError(f"仓库 {validated_repo} 中未找到量化版本 {quant_label!r}。")
                    failed = AssetDownloadProgress(
                        asset_id=initial_asset_id,
                        status=AssetInstallStatus.ERROR,
                        message=str(err),
                    )
                    with self._lock:
                        self._hf_download_progress[validated_repo] = failed
                    self._notify_hf_download_progress(validated_repo, failed)
                    self._notify_error(initial_asset_id, str(err))
                    self._notify_state_changed()
                    raise err
            else:
                selected_variant = gguf_variants[0]

            resolved_files = selected_variant.files
            eff_engine = "gguf"
            eff_quant = selected_variant.quant_label or infer_quant_label_from_filename(resolved_files[0].path)
            with self._lock:
                asset_id = self._resolve_custom_asset_id_for_repo_locked(validated_repo, quant_label=eff_quant)
            quant_slug = sanitize_hf_repo_slug(f"q/{eff_quant}").partition("--")[2].lower() if eff_quant else ""
            llm_dir_name = f"{slug}-{quant_slug}" if quant_slug else slug
            relative_target = f"models/llm/{llm_dir_name}"
            target_dir = effective_models / "llm" / llm_dir_name
            base_name = display_name.strip() or validated_repo.partition("/")[2]
            eff_display_name = (
                f"{base_name} ({eff_quant})" if eff_quant and eff_quant.lower() not in base_name.lower() else base_name
            )
        else:
            asset_id = initial_asset_id
            eff_quant = ""
            relative_target = f"models/asr/hf/{slug}" if is_asr else f"models/hf/{slug}"
            target_dir = (effective_models / "asr" / "hf" / slug) if is_asr else (effective_models / "hf" / slug)
            eff_display_name = display_name.strip() or validated_repo.partition("/")[2]

        eff_license = (
            license_spdx.strip()
            or (cached_inspect.license_spdx if cached_inspect is not None else "")
            or (cached_summary.license_spdx if cached_summary is not None else "")
        )
        total_expected = sum(max(0, int(f.size_bytes)) for f in resolved_files)
        high_water_bytes = 0

        def _on_progress(raw: AssetDownloadProgress) -> None:
            nonlocal high_water_bytes
            if raw.status == AssetInstallStatus.DOWNLOADING:
                if raw.downloaded_bytes >= high_water_bytes:
                    high_water_bytes = raw.downloaded_bytes
                eff_downloaded = max(high_water_bytes, raw.downloaded_bytes)
                eff_total = max(raw.total_bytes, total_expected, eff_downloaded)
                normalized = AssetDownloadProgress(
                    asset_id=asset_id,
                    status=raw.status,
                    downloaded_bytes=eff_downloaded,
                    total_bytes=eff_total,
                    speed_bps=raw.speed_bps,
                    message=raw.message,
                    local_path=raw.local_path,
                )
            else:
                normalized = AssetDownloadProgress(
                    asset_id=asset_id,
                    status=raw.status,
                    downloaded_bytes=raw.downloaded_bytes,
                    total_bytes=max(raw.total_bytes, total_expected),
                    speed_bps=raw.speed_bps,
                    message=raw.message,
                    local_path=raw.local_path,
                )
            with self._lock:
                self._hf_download_progress[validated_repo] = normalized
                if asset_id in self._specs_by_id:
                    self._progress_by_id[asset_id] = normalized
            self._notify_hf_download_progress(validated_repo, normalized)
            if asset_id in self._specs_by_id:
                self._notify_progress(normalized)

        try:
            if selected_variant is not None:
                final_progress = downloader.download_gguf_variant(
                    validated_repo,
                    selected_variant,
                    target_dir,
                    asset_id=asset_id,
                    hf_endpoint=hf_endpoint,
                    license_spdx=eff_license,
                    progress_cb=_on_progress,
                    cancel_event=cancel_event,
                    privacy_lock=None,
                    chunk_size=self._chunk_size,
                )
            else:
                final_progress = downloader.download_hf_repo_files(
                    validated_repo,
                    resolved_files,
                    target_dir,
                    asset_id=asset_id,
                    hf_endpoint=hf_endpoint,
                    engine=eff_engine,
                    version="hf",
                    license_spdx=eff_license,
                    progress_cb=_on_progress,
                    cancel_event=cancel_event,
                    privacy_lock=None,
                    chunk_size=self._chunk_size,
                )
        except AssetDownloadCancelledError:
            staging_dir = target_dir.parent / f"{target_dir.name}.wield-staging"
            staged_bytes = _directory_disk_bytes(staging_dir) if staging_dir.is_dir() else 0
            msg = "已取消下载（已保留断点文件，可随时继续）" if staged_bytes > 0 else "已取消下载"
            cancelled = AssetDownloadProgress(
                asset_id=asset_id,
                status=AssetInstallStatus.CANCELLED,
                downloaded_bytes=staged_bytes,
                total_bytes=max(total_expected, staged_bytes),
                speed_bps=0.0,
                message=msg,
                local_path=str(target_dir),
            )
            with self._lock:
                self._hf_download_progress[validated_repo] = cancelled
            self._notify_hf_download_progress(validated_repo, cancelled)
            self._notify_state_changed()
            raise
        except OfflinePrivacyBlockedError as exc:
            blocked = AssetDownloadProgress(
                asset_id=asset_id,
                status=AssetInstallStatus.ERROR,
                total_bytes=total_expected,
                message=HF_PRIVACY_LOCK_NOTICE,
                local_path=str(target_dir),
            )
            with self._lock:
                self._hf_download_progress[validated_repo] = blocked
            self._notify_hf_download_progress(validated_repo, blocked)
            self._notify_error(asset_id, str(exc))
            self._notify_state_changed()
            raise
        except Exception as exc:
            with self._lock:
                latest = self._hf_download_progress.get(validated_repo)
                if latest is None or latest.status not in (
                    AssetInstallStatus.CORRUPTED,
                    AssetInstallStatus.ERROR,
                ):
                    latest = AssetDownloadProgress(
                        asset_id=asset_id,
                        status=AssetInstallStatus.ERROR,
                        total_bytes=total_expected,
                        message=str(exc),
                        local_path=str(target_dir),
                    )
                    self._hf_download_progress[validated_repo] = latest
            self._notify_hf_download_progress(validated_repo, latest)
            self._notify_error(asset_id, str(exc))
            self._notify_state_changed()
            raise

        updated_cfg: WieldConfig | None = None
        installed_bytes = max(
            final_progress.downloaded_bytes,
            final_progress.total_bytes,
            _directory_disk_bytes(target_dir),
        )
        completed = AssetDownloadProgress(
            asset_id=asset_id,
            status=AssetInstallStatus.INSTALLED,
            downloaded_bytes=installed_bytes,
            total_bytes=installed_bytes,
            speed_bps=0.0,
            message=LLM_READY_STATUS_HINT_ZH if is_llm_gguf else "已下载并完成 SHA-256 校验",
            local_path=str(target_dir),
        )

        if is_asr:
            new_entry = CustomAsrModelEntry(
                asset_id=asset_id,
                display_name=eff_display_name,
                hf_repo_id=validated_repo,
                engine=eff_engine,
                license_spdx=eff_license,
                relative_target=relative_target,
                size_bytes=installed_bytes,
            )

            with self._lock:

                def _register_custom(cfg: WieldConfig) -> WieldConfig:
                    next_entries = [
                        item
                        for item in cfg.custom_asr_models
                        if item.asset_id != asset_id and item.hf_repo_id.strip().lower() != validated_repo.lower()
                    ]
                    next_entries.append(new_entry)
                    cfg.custom_asr_models = next_entries
                    return cfg

                updated_cfg = self._config_manager.update(_register_custom)
                self._config = updated_cfg
                self._rebuild_catalog_locked()
                self._sync_downloader_with_config(updated_cfg)
                self._progress_by_id[asset_id] = completed
                self._hf_download_progress[validated_repo] = completed
                self._invalidate_disk_usage_cache_locked()
        elif is_llm_gguf:
            new_llm_entry = CustomLlmModelEntry(
                asset_id=asset_id,
                display_name=eff_display_name,
                hf_repo_id=validated_repo,
                quant_label=eff_quant,
                filenames=[f.path for f in resolved_files],
                license_spdx=eff_license,
                relative_target=relative_target,
                size_bytes=installed_bytes,
            )

            with self._lock:

                def _register_custom_llm(cfg: WieldConfig) -> WieldConfig:
                    next_entries = [item for item in cfg.custom_llm_models if item.asset_id != asset_id]
                    next_entries.append(new_llm_entry)
                    cfg.custom_llm_models = next_entries
                    return cfg

                updated_cfg = self._config_manager.update(_register_custom_llm)
                self._config = updated_cfg
                self._rebuild_catalog_locked()
                self._sync_downloader_with_config(updated_cfg)
                self._progress_by_id[asset_id] = completed
                self._hf_download_progress[validated_repo] = completed
                self._refresh_local_llm_mounts_locked()
                self._invalidate_disk_usage_cache_locked()
        else:
            with self._lock:
                self._hf_download_progress[validated_repo] = completed
                self._invalidate_disk_usage_cache_locked()

        self.schedule_disk_usage_refresh()
        if updated_cfg is not None:
            self._notify_config_changed(updated_cfg)
            self._notify_asset_changed(asset_id)
        self._notify_hf_download_progress(validated_repo, completed)
        self._notify_state_changed()
        return completed

    def download_hf_repo_sync(
        self,
        repo_id: str,
        *,
        files: Sequence[HfRepoFileEntry] | None = None,
        quant_label: str = "",
        display_name: str = "",
        engine: str = "",
        license_spdx: str = "",
        cancel_event: threading.Event | None = None,
    ) -> AssetDownloadProgress:
        """Synchronously download a Hugging Face repo's runtime files (or selected GGUF quant variant)."""
        validated_repo = validate_hf_repo_id(repo_id)
        token = cancel_event if cancel_event is not None else threading.Event()
        with self._lock:
            self._hf_active_repos.add(validated_repo)
            self._hf_cancel_events[validated_repo] = token
        try:
            return self._run_hf_repo_download(
                validated_repo,
                files=files,
                quant_label=quant_label,
                display_name=display_name,
                engine=engine,
                license_spdx=license_spdx,
                cancel_event=token,
            )
        finally:
            with self._lock:
                self._hf_active_repos.discard(validated_repo)
                if self._hf_cancel_events.get(validated_repo) is token:
                    self._hf_cancel_events.pop(validated_repo, None)

    def start_hf_repo_download(
        self,
        repo_id: str,
        *,
        files: Sequence[HfRepoFileEntry] | None = None,
        quant_label: str = "",
        display_name: str = "",
        engine: str = "",
        license_spdx: str = "",
    ) -> bool:
        """Start a non-blocking background multi-file download for a Hugging Face repository (or GGUF variant)."""
        validated_repo = validate_hf_repo_id(repo_id)
        blocked: AssetDownloadProgress | None = None

        with self._lock:
            asset_id = self._resolve_custom_asset_id_for_repo_locked(validated_repo, quant_label=quant_label)
            existing = self._hf_download_threads.get(validated_repo)
            if validated_repo in self._hf_active_repos or (existing is not None and existing.is_alive()):
                return False

            if self._config.privacy_lock:
                blocked = AssetDownloadProgress(
                    asset_id=asset_id,
                    status=AssetInstallStatus.ERROR,
                    message=HF_PRIVACY_LOCK_NOTICE,
                )
                self._hf_download_progress[validated_repo] = blocked

        if blocked is not None:
            self._notify_hf_download_progress(validated_repo, blocked)
            self._notify_error(blocked.asset_id, HF_PRIVACY_LOCK_NOTICE)
            self._notify_state_changed()
            return False

        cancel_event = threading.Event()
        files_snapshot = tuple(files) if files is not None else None
        starting = AssetDownloadProgress(
            asset_id=asset_id,
            status=AssetInstallStatus.DOWNLOADING,
            downloaded_bytes=0,
            total_bytes=sum(max(0, int(f.size_bytes)) for f in files_snapshot) if files_snapshot else 0,
            speed_bps=0.0,
            message="正在准备从 Hugging Face 下载...",
        )

        def _worker() -> None:
            try:
                self._run_hf_repo_download(
                    validated_repo,
                    files=files_snapshot,
                    quant_label=quant_label,
                    display_name=display_name,
                    engine=engine,
                    license_spdx=license_spdx,
                    cancel_event=cancel_event,
                )
            except Exception:
                # Error / cancel state has already been recorded and notified.
                pass
            finally:
                with self._lock:
                    self._hf_active_repos.discard(validated_repo)
                    if self._hf_cancel_events.get(validated_repo) is cancel_event:
                        self._hf_cancel_events.pop(validated_repo, None)
                    if self._hf_download_threads.get(validated_repo) is thread:
                        self._hf_download_threads.pop(validated_repo, None)

        thread = threading.Thread(
            target=_worker,
            name=f"wield-hf-dl-{sanitize_hf_repo_slug(validated_repo)[:24]}",
            daemon=True,
        )
        with self._lock:
            self._hf_active_repos.add(validated_repo)
            self._hf_cancel_events[validated_repo] = cancel_event
            self._hf_download_threads[validated_repo] = thread
            self._hf_download_progress[validated_repo] = starting
        self._notify_hf_download_progress(validated_repo, starting)
        self._notify_state_changed()
        thread.start()
        return True

    def running_hf_downloads(self) -> list[tuple[str, AssetDownloadProgress]]:
        """Return `(repo_id, progress)` pairs for currently running custom Hugging Face repo downloads."""
        with self._lock:
            out: list[tuple[str, AssetDownloadProgress]] = []
            for repo_id in sorted(self._hf_active_repos):
                prog = self._hf_download_progress.get(repo_id)
                if prog is None:
                    prog = AssetDownloadProgress(
                        asset_id=self._resolve_custom_asset_id_for_repo_locked(repo_id),
                        status=AssetInstallStatus.DOWNLOADING,
                        message=f"正在下载 {repo_id}...",
                    )
                out.append((repo_id, prog))
            return out

    def active_and_queued_download_counts(self) -> tuple[int, int]:
        """O(1) in-memory count of `(active_downloads, queued_downloads)` with zero disk I/O."""
        with self._lock:
            active_curated = len(self._active_downloads)
            active_hf = len(self._hf_active_repos)
            queued = sum(1 for aid in self._queued_ids if aid not in self._active_downloads)
            return active_curated + active_hf, queued

    def cancel_hf_repo_download(self, repo_id: str) -> bool:
        """Request cancellation of an active Hugging Face repository download."""
        cleaned = repo_id.strip()
        cancelled = False
        with self._lock:
            ev = self._hf_cancel_events.get(cleaned)
            if ev is not None:
                ev.set()
                cancelled = True
        if cancelled:
            self._notify_state_changed()
        return cancelled

    # ------------------------------------------------------------------
    # Managed Asset Download, Cancel, Resume & Essential Bundle Queue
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
            custom_url = self._config.custom_download_urls.get(asset_id, "").strip()
            hf_endpoint = self._config.custom_hf_endpoint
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
            recipe = self._extra_recipes.get(spec.asset_id) or get_install_recipe(spec)
            if (
                recipe.archive_format == "hf_repo"
                and not recipe.hf_files
                and spec.hf_repo_id.strip()
                and infer_archive_format_from_url(url) is None
            ):
                fetched_files = self._hf_client.fetch_repo_tree(spec.hf_repo_id, include_all=False)
                if spec.kind == AssetKind.LLM_MODEL and recipe.required_rel_paths:
                    wanted_set = {p.lower() for p in recipe.required_rel_paths}
                    filtered_files = tuple(f for f in fetched_files if f.path.lower() in wanted_set)
                    if filtered_files:
                        fetched_files = filtered_files
                final_progress = downloader.download_hf_repo_files(
                    spec.hf_repo_id,
                    fetched_files,
                    downloader.target_path_for(spec),
                    asset_id=spec.asset_id,
                    hf_endpoint=hf_endpoint,
                    base_override_url=custom_url,
                    engine=spec.engine,
                    version=spec.version,
                    license_spdx=spec.license_spdx,
                    required_rel_paths=recipe.required_rel_paths,
                    progress_cb=_on_progress,
                    cancel_event=cancel_event,
                    privacy_lock=None,
                    chunk_size=self._chunk_size,
                )
            else:
                effective_url_override: str | None = (
                    url if url.strip().rstrip("/") != spec.official_url.strip().rstrip("/") else None
                )
                final_progress = downloader.download_asset(
                    spec,
                    url_override=effective_url_override,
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
            with self._lock:
                part_size = self._partial_bytes_for_spec_locked(spec)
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
            if spec.kind == AssetKind.LLM_MODEL:
                self._refresh_local_llm_mounts_locked()
            self._invalidate_disk_usage_cache_locked()
        self._notify_asset_changed(asset_id)
        self._notify_state_changed()
        self.schedule_disk_usage_refresh()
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
        with self._lock:
            initial_bytes = self._partial_bytes_for_spec_locked(spec)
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

    def install_bundle(
        self,
        bundle_id: str,
        *,
        allow_unverified: bool = False,
    ) -> list[str]:
        """Sequentially queue and install missing assets for declarative bundle `bundle_id`."""
        cleaned_id = bundle_id.strip()
        with self._lock:
            bundle = next((b for b in self._app_bundles if b.bundle_id == cleaned_id), None)
            if bundle is None:
                raise KeyError(f"Unknown app bundle_id: {bundle_id!r}")

            if self._bundle_thread is not None and self._bundle_thread.is_alive():
                return list(self._queued_ids)

            missing: list[str] = []
            for aid in bundle.asset_ids:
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
        target_bundle_id = bundle.bundle_id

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
                        self._bundle_active_asset_id = aid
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
                            if self._bundle_active_asset_id == aid:
                                self._bundle_active_asset_id = None
                            if aid in self._queued_ids:
                                self._queued_ids.remove(aid)
            finally:
                with self._lock:
                    self._queued_ids.clear()
                    if self._bundle_cancel is bundle_cancel:
                        self._bundle_cancel = None
                    if self._bundle_thread is thread:
                        self._bundle_thread = None
                        self._active_bundle_id = None
                        self._bundle_active_asset_id = None
                self._notify_state_changed()

        thread = threading.Thread(
            target=_bundle_worker,
            name=f"wield-asset-bundle-{target_bundle_id[:24]}",
            daemon=True,
        )
        with self._lock:
            self._bundle_cancel = bundle_cancel
            self._bundle_thread = thread
            self._active_bundle_id = target_bundle_id
            self._bundle_active_asset_id = None
            self._queued_ids = list(missing)
        thread.start()
        self._notify_state_changed()
        return list(missing)

    def install_essential_bundle(
        self,
        *,
        allow_unverified: bool = False,
    ) -> list[str]:
        """Install the default Subtitle Studio CPU bundle (`subtitle-studio-cpu`)."""
        return self.install_bundle(DEFAULT_SUBTITLE_BUNDLE_ID, allow_unverified=allow_unverified)

    def start_essential_bundle(
        self,
        *,
        allow_unverified: bool = False,
    ) -> list[str]:
        """Backward-compatible alias delegating to `install_essential_bundle()`."""
        return self.install_essential_bundle(allow_unverified=allow_unverified)

    def cancel_bundle(self) -> None:
        """Cancel the sequential app bundle queue and its currently active download."""
        with self._lock:
            if self._bundle_cancel is not None:
                self._bundle_cancel.set()
            cancel_ids = list(self._queued_ids)
            if self._bundle_active_asset_id and self._bundle_active_asset_id not in cancel_ids:
                cancel_ids.append(self._bundle_active_asset_id)
            for aid in cancel_ids:
                ev = self._cancel_events.get(aid)
                if ev is not None:
                    ev.set()
            self._queued_ids.clear()
        self._notify_state_changed()

    def cancel_all(self) -> None:
        """Cancel all active single downloads, HF repo downloads, background disk scans, and bundle queues."""
        with self._lock:
            self._disk_scan_cancel.set()
            self._disk_scan_rerun = False
            if self._bundle_cancel is not None:
                self._bundle_cancel.set()
            for ev in self._cancel_events.values():
                ev.set()
            for ev in self._hf_cancel_events.values():
                ev.set()
            self._queued_ids.clear()
        self._notify_state_changed()

    def wait_for_idle(self, timeout: float = 5.0) -> bool:
        """Wait for all background download/search/inspect/bundle threads to finish."""
        with self._lock:
            threads: list[threading.Thread] = list(self._worker_threads.values())
            threads.extend(self._hf_download_threads.values())
            if self._bundle_thread is not None:
                threads.append(self._bundle_thread)
            if self._hf_search_thread is not None:
                threads.append(self._hf_search_thread)
            if self._hf_inspect_thread is not None:
                threads.append(self._hf_inspect_thread)
            if self._disk_scan_thread is not None:
                threads.append(self._disk_scan_thread)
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
                hf_base = self._config.custom_hf_endpoint.strip() or OFFICIAL_HUGGINGFACE_BASE
                if self._is_url_blocked_locked(hf_base):
                    for ev in list(self._hf_cancel_events.values()):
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
        """Persist `asset_id` as `WieldConfig.asr.default_model_id` and update `default_engine` atomically."""
        with self._lock:
            spec = self._specs_by_id[asset_id]
            if spec.kind != AssetKind.ASR_MODEL:
                raise ValueError(f"Asset {asset_id!r} is not an ASR model (kind={spec.kind.value})")
            if is_companion_aligner_engine(spec.engine):
                raise ValueError(
                    f"「{asset_display_title(spec)}」是可选配套对齐模型（{spec.engine}），"
                    "不能设为默认主 ASR 模型；请选用 Qwen3-ASR-1.7B 等独立识别模型。"
                )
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

    def set_default_llm_model(self, asset_id: str) -> WieldConfig:
        """Persist `asset_id` as `WieldConfig.llm.default_llm_model_id` atomically."""
        with self._lock:
            spec = self._specs_by_id[asset_id]
            if spec.kind != AssetKind.LLM_MODEL:
                raise ValueError(f"Asset {asset_id!r} is not an LLM model (kind={spec.kind.value})")

            def _apply(cfg: WieldConfig) -> WieldConfig:
                cfg.llm.default_llm_model_id = spec.asset_id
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
        """Delete a Wield-managed or custom-HF asset; refuses active downloads & read-only paths."""
        updated_cfg: WieldConfig | None = None
        with self._lock:
            spec = self._specs_by_id[asset_id]
            state = self._build_item_state_locked(spec)
            if state.is_active_download:
                raise AssetDownloadError(f"Cannot delete {asset_id!r} while download is active; cancel first.")
            if state.is_readonly:
                raise ReadOnlyAssetError(f"Refusing to delete read-only external asset: {state.local_path}")
            is_custom = asset_id in self._custom_asset_ids
            is_custom_llm = asset_id in self._custom_llm_asset_ids
            removed = self._downloader.delete_asset(spec)

            if is_custom:

                def _remove_custom(cfg: WieldConfig) -> WieldConfig:
                    cfg.custom_asr_models = [item for item in cfg.custom_asr_models if item.asset_id != asset_id]
                    cfg.custom_llm_models = [item for item in cfg.custom_llm_models if item.asset_id != asset_id]
                    if asset_id in cfg.custom_download_urls:
                        next_urls = dict(cfg.custom_download_urls)
                        next_urls.pop(asset_id, None)
                        cfg.custom_download_urls = next_urls
                    if cfg.asr.default_model_id.strip() == asset_id:
                        cfg.asr.default_model_id = "sensevoice-small-int8"
                        cfg.asr.default_engine = "sensevoice"
                    if is_custom_llm and cfg.llm.default_llm_model_id.strip() == asset_id:
                        cfg.llm.default_llm_model_id = ""
                    return cfg

                updated_cfg = self._config_manager.update(_remove_custom)
                self._config = updated_cfg
                self._rebuild_catalog_locked()
                self._sync_downloader_with_config(updated_cfg)
                self._progress_by_id.pop(asset_id, None)
                if spec.hf_repo_id:
                    self._hf_download_progress.pop(spec.hf_repo_id, None)
                removed = True
            else:
                self._progress_by_id[asset_id] = self._downloader.inspect_asset(spec)
            if spec.kind == AssetKind.LLM_MODEL:
                self._refresh_local_llm_mounts_locked()
            self._invalidate_disk_usage_cache_locked()

        if updated_cfg is not None:
            self._notify_config_changed(updated_cfg)
        if removed:
            self._notify_asset_changed(asset_id)
        self._notify_state_changed()
        self.schedule_disk_usage_refresh()
        return removed

    def reload_config(self) -> WieldConfig:
        """Reload `config.toml` from disk and resynchronize catalog, downloader & asset states."""
        with self._lock:
            loaded = self._config_manager.load()
            self._config = loaded
            self._rebuild_catalog_locked()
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
                    self._invalidate_disk_usage_cache_locked()
                self._notify_progress(done)
                self._notify_asset_changed(payload.asset_id)
                self._notify_state_changed()
                self.schedule_disk_usage_refresh()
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
    "AssetKindFilter",
    "BundleReadiness",
    "CATEGORY_ENTRIES",
    "COMPANION_ALIGNER_ENGINE",
    "COMPANION_ALIGNER_HINT_ZH",
    "DEFAULT_AI_WORKBENCH_BUNDLE_ID",
    "DEFAULT_SUBTITLE_BUNDLE_ID",
    "ESSENTIAL_SUBTITLE_BUNDLE_IDS",
    "HF_GGUF_SEARCH_PRESETS",
    "HF_PRIVACY_LOCK_NOTICE",
    "HF_SEARCH_PRESETS",
    "HfRepoInspectState",
    "HfSearchMode",
    "HfSearchState",
    "HubSummary",
    "KIND_FILTER_ENTRIES",
    "LLM_READY_STATUS_HINT_ZH",
    "ModelHubController",
    "ModelHubListener",
    "PRIVACY_LOCK_BANNER_TEXT",
    "StatusTone",
    "asset_capability_zh",
    "asset_display_title",
    "custom_hf_asset_id",
    "custom_llm_asset_id",
    "engine_display_name",
    "format_bytes",
    "format_count",
    "format_scene_tags_zh",
    "format_speed",
    "format_used_by_apps_zh",
    "is_companion_aligner_engine",
    "license_pill_text",
    "scene_tag_label_zh",
    "status_label_zh",
    "status_pill_text",
    "status_semantic_tone",
]
