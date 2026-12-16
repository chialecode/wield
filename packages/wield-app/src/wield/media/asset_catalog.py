"""Curated official-source catalog of managed binary tools, VAD/ASR models, and isolated component envs.

Strictly obeys DEC-019 (official sources only, zero preset domestic mirrors), DEC-023
(arm's-length standalone `ffmpeg`/`ffprobe`/`mpv`, mandatory `silero-vad`, isolated `envs/asr-cpu`
with zero `av`/`faster-whisper`), and DEC-025 (official Hugging Face repos as default VAD/ASR
source with verified per-file SHA-256 digests and resumable multi-file downloads).
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import re
from typing import Literal
from urllib.parse import quote, urlsplit

from wield.core.config import CustomAsrModelEntry, CustomLlmModelEntry
from wield.core.paths import WieldPaths
from wield.media.llm_catalog import (
    CURATED_LLM_ASSETS,
    CURATED_LLM_BUNDLES,
    CURATED_LLM_FILES,
    custom_llm_asset_id,
    make_custom_llm_asset_spec,
)
from wield.sdk.manifest import TOOL_MANIFESTS
from wield.sdk.media_types import AsrEngineKind
from wield.sdk.model_types import AppBundleSpec, AssetKind, HfRepoFileEntry, ManagedAssetSpec

AssetArchiveFormat = Literal["file", "zip", "tar.bz2", "tar.gz", "tar", "7z", "hf_repo", "component_env"]

OFFICIAL_HUGGINGFACE_BASE = "https://huggingface.co"

_HF_REPO_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
_HF_SLUG_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
_IGNORED_HF_TOP_DIRS: frozenset[str] = frozenset(
    {
        "test_wavs",
        "test_audio",
        "tests",
        "examples",
        "samples",
        "images",
        "assets",
        "docs",
        ".git",
        ".github",
    }
)
_IGNORED_HF_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".md",
        ".rst",
        ".py",
        ".sh",
        ".bat",
        ".cmd",
        ".ps1",
        ".wav",
        ".mp3",
        ".flac",
        ".ogg",
        ".m4a",
        ".mp4",
        ".mov",
        ".mkv",
        ".webm",
        ".srt",
        ".vtt",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".svg",
        ".pdf",
        ".ipynb",
        ".yaml",
        ".yml",
    }
)
_IGNORED_HF_BASENAMES: frozenset[str] = frozenset(
    {
        "readme",
        "readme.md",
        "readme.txt",
        "license",
        "license.txt",
        "license.md",
        "notice",
        "notice.txt",
        "trans.txt",
        "transcript.txt",
    }
)
_RUNTIME_HF_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".onnx",
        ".data",
        ".weights",
        ".ort",
        ".model",
        ".json",
        ".fst",
        ".far",
        ".mvn",
        ".safetensors",
        ".jinja",
    }
)
_WHISPER_SIZE_PREFIXES: tuple[str, ...] = (
    "turbo-",
    "tiny-",
    "tiny.en-",
    "base-",
    "base.en-",
    "small-",
    "small.en-",
    "medium-",
    "medium.en-",
    "large-",
    "large-v2-",
    "large-v3-",
    "distil-",
)

FORBIDDEN_COMPONENT_PACKAGES: frozenset[str] = frozenset(
    {
        "av",
        "faster-whisper",
        "pymupdf",
        "fitz",
        "pymupdf4llm",
        "translators",
        "litellm",
        "pyqt6",
        "pyqt5",
        "pyside6",
        "pyside6-fluent-widgets",
        "pyqt-frameless-window",
        "pyside6-addons",
        "pyside6-webengine",
        "pywebview",
        "llama-cpp-python",
        "modelscope",
        "soundcard",
        "jieba",
        "onnxruntime-gpu",
        "qwen-asr",
        "soynlp",
        "qwen-omni-utils",
        "librosa",
        "soundfile",
        "soxr",
    }
)


@dataclass(frozen=True, slots=True)
class AssetFileEntry:
    """Single verified file inside a multi-file Hugging Face repository install recipe."""

    rel_path: str
    size_bytes: int
    sha256: str = ""


@dataclass(frozen=True, slots=True)
class AssetInstallRecipe:
    """Extraction, integrity, and runtime-environment recipe paired with a `ManagedAssetSpec`."""

    asset_id: str
    archive_format: AssetArchiveFormat
    required_rel_paths: tuple[str, ...] = ()
    strip_top_dir: bool = False
    flatten_member_names: frozenset[str] = frozenset()
    env_packages: tuple[str, ...] = ()
    hf_files: tuple[AssetFileEntry, ...] = ()
    torch_backend: str = ""


MANAGED_ASSETS: tuple[ManagedAssetSpec, ...] = (
    ManagedAssetSpec(
        asset_id="ffmpeg-essentials",
        kind=AssetKind.BINARY_TOOL,
        display_name="FFmpeg 9.1 Essentials (ffmpeg / ffprobe)",
        engine="ffmpeg",
        version="9.1-essentials",
        license_spdx="GPL-3.0-or-later",
        size_bytes=119_467_219,
        official_url="https://www.gyan.dev/ffmpeg/builds/packages/ffmpeg-9.1-essentials_build.zip",
        sha256="b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd",
        relative_target="bin/ffmpeg",
        description=(
            "Official gyan.dev FFmpeg 9.1 essentials build containing standalone ffmpeg.exe and "
            "ffprobe.exe invoked strictly as arm's-length child processes."
        ),
        default_recommended=True,
        used_by_apps=("subtitle_studio", "media_forge"),
        scene_tags=("media", "transcode"),
    ),
    ManagedAssetSpec(
        asset_id="mpv-win64",
        kind=AssetKind.BINARY_TOOL,
        display_name="mpv Media Player (Windows x64)",
        engine="mpv",
        version="v0.42.0-20261204",
        license_spdx="GPL-2.0-or-later",
        size_bytes=34_453_524,
        official_url=(
            "https://github.com/shinchiro/mpv-winbuild-cmake/releases/download/"
            "20261204/mpv-x86_64-20261204-git-97f1d50712.7z"
        ),
        sha256="6c80424a11a5efd1f08b2a444af4111eec2d480ee5eef0992c2103d5058a9325",
        relative_target="bin/mpv",
        description=(
            "Official Windows x64 mpv.exe build (linked from mpv.io/installation) for arm's-length "
            "--wid playback with D3D11VA decoding and exact .mp4/.ts/.flv seeking."
        ),
        default_recommended=True,
        used_by_apps=("subtitle_studio",),
        scene_tags=("playback",),
    ),
    ManagedAssetSpec(
        asset_id="silero-vad-v5",
        kind=AssetKind.VAD_MODEL,
        display_name="Silero VAD v5 (ONNX CPU)",
        engine="silero-vad",
        version="v5",
        license_spdx="MIT",
        size_bytes=2_313_101,
        official_url="https://huggingface.co/csukuangfj/vad/resolve/main/silero_vad_v5.onnx",
        sha256="6b99cbfd39246b6706f98ec13c7c50c6b299181f2474fa05cbc8046acc274396",
        relative_target="models/vad/silero_vad_v5.onnx",
        description=(
            "Mandatory CPU ONNX Voice Activity Detector (official Hugging Face source) eliminating "
            "silence hallucinations and segmenting long recordings for streaming subtitle generation."
        ),
        default_recommended=True,
        hf_repo_id="csukuangfj/vad",
        used_by_apps=("subtitle_studio",),
        scene_tags=("cpu", "vad"),
    ),
    ManagedAssetSpec(
        asset_id="sensevoice-small-int8",
        kind=AssetKind.ASR_MODEL,
        display_name="SenseVoiceSmall INT8 (Mandarin / Multilingual · Fast)",
        engine="sensevoice",
        version="2025-09-09",
        license_spdx="Apache-2.0",
        size_bytes=237_431_441,
        official_url="https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09",
        sha256="",
        relative_target="models/asr/sensevoice-small-int8",
        description=(
            "Default fast offline Mandarin/Multilingual INT8 model with native ITN, punctuation, "
            "and ~20x real-time CPU throughput."
        ),
        default_recommended=True,
        hf_repo_id="csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09",
        used_by_apps=("subtitle_studio",),
        scene_tags=("zh", "multilingual", "cpu", "fast"),
    ),
    ManagedAssetSpec(
        asset_id="firered-asr2-ctc-int8",
        kind=AssetKind.ASR_MODEL,
        display_name="FireRedASR2-CTC INT8 (Mandarin + English SOTA)",
        engine="firered_asr2_ctc",
        version="2026-02-25",
        license_spdx="Apache-2.0",
        size_bytes=775_940_592,
        official_url="https://huggingface.co/csukuangfj2/sherpa-onnx-fire-red-asr2-ctc-zh_en-int8-2026-02-25",
        sha256="",
        relative_target="models/asr/firered-asr2-ctc-int8",
        description=(
            "2026 SOTA Mandarin & Chinese-English CTC INT8 model converted from FireRedASR2 with "
            "strong dialect/accent robustness and fast non-autoregressive decoding."
        ),
        default_recommended=True,
        hf_repo_id="csukuangfj2/sherpa-onnx-fire-red-asr2-ctc-zh_en-int8-2026-02-25",
        used_by_apps=("subtitle_studio",),
        scene_tags=("zh", "en", "cpu"),
    ),
    ManagedAssetSpec(
        asset_id="qwen3-asr-1.7b-hf",
        kind=AssetKind.ASR_MODEL,
        display_name="Qwen3-ASR 1.7B HF (GPU PyTorch · SOTA Multilingual)",
        engine="qwen3_asr_torch",
        version="2026-07-22",
        license_spdx="Apache-2.0",
        size_bytes=4_087_628_216,
        official_url="https://huggingface.co/Qwen/Qwen3-ASR-1.7B-hf",
        sha256="",
        relative_target="models/asr/qwen3-asr-1.7b-hf",
        description=(
            "Official Transformers-native Qwen3-ASR 1.7B BF16 checkpoint for isolated PyTorch CUDA "
            "slots (high-accuracy Mandarin, Cantonese, dialects, and 30+ languages; zero qwen-asr)."
        ),
        default_recommended=True,
        hf_repo_id="Qwen/Qwen3-ASR-1.7B-hf",
        used_by_apps=("subtitle_studio",),
        scene_tags=("zh", "ja", "multilingual", "gpu"),
    ),
    ManagedAssetSpec(
        asset_id="qwen3-forced-aligner-0.6b-hf",
        kind=AssetKind.ASR_MODEL,
        display_name="Qwen3-ForcedAligner 0.6B HF (GPU Word-Level Timestamps)",
        engine="qwen3_forced_aligner",
        version="2026-06-26",
        license_spdx="Apache-2.0",
        size_bytes=1_847_225_867,
        official_url="https://huggingface.co/Qwen/Qwen3-ForcedAligner-0.6B-hf",
        sha256="",
        relative_target="models/asr/qwen3-forced-aligner-0.6b-hf",
        description=(
            "Optional Transformers-native forced aligner companion for Qwen3-ASR 1.7B providing "
            "word/character-level millisecond subtitle timestamps (pure stdlib tokenizer fallback)."
        ),
        default_recommended=False,
        hf_repo_id="Qwen/Qwen3-ForcedAligner-0.6B-hf",
        used_by_apps=("subtitle_studio",),
        scene_tags=("aligner", "gpu"),
    ),
    ManagedAssetSpec(
        asset_id="anime-whisper-hf",
        kind=AssetKind.ASR_MODEL,
        display_name="Anime-Whisper HF (GPU PyTorch · 日文动漫/声优)",
        engine="whisper_torch",
        version="22e2008a8182",
        license_spdx="MIT",
        size_bytes=3_027_594_672,
        official_url="https://huggingface.co/litagin/anime-whisper",
        sha256="",
        relative_target="models/asr/anime-whisper-hf",
        description=(
            "MIT-licensed Japanese anime, game, and seiyuu radio Whisper checkpoint (litagin/anime-whisper) "
            "reusing isolated PyTorch CUDA env with strict offline loading and anti-hallucination decoding."
        ),
        default_recommended=False,
        hf_repo_id="litagin/anime-whisper",
        used_by_apps=("subtitle_studio",),
        scene_tags=("ja", "anime", "gpu"),
    ),
    ManagedAssetSpec(
        asset_id="asr-env-cpu",
        kind=AssetKind.COMPONENT_ENV,
        display_name="Isolated ASR Runtime Env (CPU, sherpa-onnx)",
        engine="sherpa-onnx",
        version="2.0.3",
        license_spdx="Apache-2.0",
        size_bytes=85_000_000,
        official_url="https://pypi.org/simple",
        sha256="",
        relative_target="envs/asr-cpu",
        description=(
            "Isolated uv Python 3.12 virtual environment with sherpa-onnx and numpy "
            "(zero av, zero faster-whisper, zero CUDA conflicts)."
        ),
        default_recommended=True,
        used_by_apps=("subtitle_studio",),
        scene_tags=("cpu", "runtime"),
    ),
    ManagedAssetSpec(
        asset_id="asr-env-torch-cuda",
        kind=AssetKind.COMPONENT_ENV,
        display_name="Isolated ASR Runtime Env (PyTorch CUDA, Qwen3-ASR)",
        engine="torch-cuda",
        version="torch-cu-transformers5",
        license_spdx="Apache-2.0 / BSD-3-Clause",
        size_bytes=2_180_000_000,
        official_url="https://pypi.org/simple",
        sha256="",
        relative_target="envs/asr-torch-cuda",
        description=(
            "Optional isolated uv Python 3.12 PyTorch CUDA environment (torch + transformers>=5.13.0 + "
            "accelerate + safetensors + CPU sherpa-onnx VAD; zero qwen-asr, zero av, zero GPL/LGPL)."
        ),
        default_recommended=False,
        used_by_apps=("subtitle_studio",),
        scene_tags=("gpu", "cuda", "runtime"),
    ),
    *CURATED_LLM_ASSETS,
)

APP_BUNDLES: tuple[AppBundleSpec, ...] = (
    AppBundleSpec(
        bundle_id="subtitle-studio-cpu",
        app_id="subtitle_studio",
        display_name="轻量 CPU 套件",
        description=(
            "按序安装 FFmpeg、mpv、Silero VAD、SenseVoiceSmall INT8 与 CPU 隔离 ASR 环境，零独显即可开箱转写。"
        ),
        asset_ids=(
            "ffmpeg-essentials",
            "mpv-win64",
            "silero-vad-v5",
            "sensevoice-small-int8",
            "asr-env-cpu",
        ),
        default_preset=True,
    ),
    AppBundleSpec(
        bundle_id="subtitle-studio-gpu",
        app_id="subtitle_studio",
        display_name="GPU 高精度套件（Qwen3-ASR）",
        description=(
            "按序安装 FFmpeg、mpv、Silero VAD、Qwen3-ASR-1.7B HF 与隔离 PyTorch CUDA 环境，"
            "适合高准确率中文/日文/多语转写。"
        ),
        asset_ids=(
            "ffmpeg-essentials",
            "mpv-win64",
            "silero-vad-v5",
            "qwen3-asr-1.7b-hf",
            "asr-env-torch-cuda",
        ),
        default_preset=False,
    ),
    AppBundleSpec(
        bundle_id="subtitle-studio-ja-anime",
        app_id="subtitle_studio",
        display_name="日文动漫/声优套件（Anime-Whisper）",
        description=(
            "按序安装 FFmpeg、mpv、Silero VAD、Anime-Whisper HF（MIT）与隔离 PyTorch CUDA 环境，"
            "专精日文动漫、游戏与声优电台高表现力语音。"
        ),
        asset_ids=(
            "ffmpeg-essentials",
            "mpv-win64",
            "silero-vad-v5",
            "anime-whisper-hf",
            "asr-env-torch-cuda",
        ),
        default_preset=False,
    ),
    *CURATED_LLM_BUNDLES,
)

_APP_DISPLAY_NAMES_ZH: Mapping[str, str] = {
    "subtitle_studio": "字幕工坊",
    "media_forge": "媒体工坊",
    "lingua_ocr": "划词与截图 OCR",
    "batch_ocr": "批量离线 OCR",
    "voice_dictation": "实时语音听写",
    "ai_workbench": "大模型工作台",
    "quick_chat": "快捷浮窗",
    "snap_pin": "截图与贴图",
    "ai_gateway": "AI 模型网关",
    "glossary_hub": "术语库",
}

_ASSETS_BY_ID: Mapping[str, ManagedAssetSpec] = {spec.asset_id: spec for spec in MANAGED_ASSETS}

ASSET_INSTALL_RECIPES: Mapping[str, AssetInstallRecipe] = {
    "ffmpeg-essentials": AssetInstallRecipe(
        asset_id="ffmpeg-essentials",
        archive_format="zip",
        required_rel_paths=("ffmpeg.exe", "ffprobe.exe"),
        strip_top_dir=False,
        flatten_member_names=frozenset({"ffmpeg.exe", "ffprobe.exe", "license", "readme.txt"}),
    ),
    "mpv-win64": AssetInstallRecipe(
        asset_id="mpv-win64",
        archive_format="7z",
        required_rel_paths=("mpv.exe",),
        strip_top_dir=False,
    ),
    "silero-vad-v5": AssetInstallRecipe(
        asset_id="silero-vad-v5",
        archive_format="file",
        required_rel_paths=(),
    ),
    "sensevoice-small-int8": AssetInstallRecipe(
        asset_id="sensevoice-small-int8",
        archive_format="hf_repo",
        required_rel_paths=("model.int8.onnx", "tokens.txt"),
        hf_files=(
            AssetFileEntry(
                rel_path="model.int8.onnx",
                size_bytes=237_115_547,
                sha256="12ca1a2ae7ecf3e0019ef2822307ee0b5cadc9196569e379b4c4026f8205276d",
            ),
            AssetFileEntry(
                rel_path="tokens.txt",
                size_bytes=315_894,
                sha256="f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc",
            ),
        ),
    ),
    "firered-asr2-ctc-int8": AssetInstallRecipe(
        asset_id="firered-asr2-ctc-int8",
        archive_format="hf_repo",
        required_rel_paths=("model.int8.onnx", "tokens.txt"),
        hf_files=(
            AssetFileEntry(
                rel_path="model.int8.onnx",
                size_bytes=775_861_420,
                sha256="ca3dbabd82170110cc0b343c2890866d449984bc9cd92b9a18371ff80a81bb99",
            ),
            AssetFileEntry(
                rel_path="tokens.txt",
                size_bytes=79_172,
                sha256="1bc613de2112d257e61a349c3e72d1b1a9cf19c33d3ca954197ad2171e5ea07b",
            ),
        ),
    ),
    "qwen3-asr-1.7b-hf": AssetInstallRecipe(
        asset_id="qwen3-asr-1.7b-hf",
        archive_format="hf_repo",
        required_rel_paths=(
            "chat_template.jinja",
            "config.json",
            "generation_config.json",
            "model.safetensors",
            "processor_config.json",
            "tokenizer.json",
            "tokenizer_config.json",
        ),
        hf_files=(
            AssetFileEntry(
                rel_path="chat_template.jinja",
                size_bytes=1_434,
                sha256="f50e6b694fbf4a683206e37869990d68333fe95d285730f084c838a34b0d98c2",
            ),
            AssetFileEntry(
                rel_path="config.json",
                size_bytes=2_399,
                sha256="117ac8e63e2af7cae3665e5a632d6eb03f5f384915519ceb6403c15ec6533f63",
            ),
            AssetFileEntry(
                rel_path="generation_config.json",
                size_bytes=165,
                sha256="9939fc9388b79bd70757f938b87381e817173d6a6158f5af6506c0b73e775c3c",
            ),
            AssetFileEntry(
                rel_path="model.safetensors",
                size_bytes=4_076_193_080,
                sha256="2db53c7d81bd9b8cbc6a074e89be2c968a0d373fb4ee68bb1b1e14f7042dfee1",
            ),
            AssetFileEntry(
                rel_path="processor_config.json",
                size_bytes=487,
                sha256="bc0b230081b44e629dd5b9045b78495615c1831b4b9f4cffe97bd37e82a6156a",
            ),
            AssetFileEntry(
                rel_path="tokenizer.json",
                size_bytes=11_429_653,
                sha256="fe1fad59be22a41ee293363fcf95fdedbc7c93f3b49270b1d2e18bd1399a7a05",
            ),
            AssetFileEntry(
                rel_path="tokenizer_config.json",
                size_bytes=998,
                sha256="945e980986de2ca7768f3326bfdbb4fbea3406f972b8ae0be233089f2b253c11",
            ),
        ),
    ),
    "qwen3-forced-aligner-0.6b-hf": AssetInstallRecipe(
        asset_id="qwen3-forced-aligner-0.6b-hf",
        archive_format="hf_repo",
        required_rel_paths=(
            "chat_template.jinja",
            "config.json",
            "model.safetensors",
            "processor_config.json",
            "tokenizer.json",
            "tokenizer_config.json",
        ),
        hf_files=(
            AssetFileEntry(
                rel_path="chat_template.jinja",
                size_bytes=551,
                sha256="59b5ae119bda7c00089bba5f49af775791ea67c7aeb7d2b828cddda9463121bf",
            ),
            AssetFileEntry(
                rel_path="config.json",
                size_bytes=248_029,
                sha256="82ac390b36a8f80c5a0c4e202367debd149e5d8c30abe4cf5eed439101b1c5ce",
            ),
            AssetFileEntry(
                rel_path="model.safetensors",
                size_bytes=1_835_545_960,
                sha256="00568245ceca5af1991d28562a75fe1ddc9bfeb041c27fda66947ea05c47fb86",
            ),
            AssetFileEntry(
                rel_path="processor_config.json",
                size_bytes=487,
                sha256="bc0b230081b44e629dd5b9045b78495615c1831b4b9f4cffe97bd37e82a6156a",
            ),
            AssetFileEntry(
                rel_path="tokenizer.json",
                size_bytes=11_429_842,
                sha256="cadfb9cbd9ff8f4e309075ec6a71b063295ff796afb4b5dbc0fd2873fbb301f2",
            ),
            AssetFileEntry(
                rel_path="tokenizer_config.json",
                size_bytes=998,
                sha256="945e980986de2ca7768f3326bfdbb4fbea3406f972b8ae0be233089f2b253c11",
            ),
        ),
    ),
    "anime-whisper-hf": AssetInstallRecipe(
        asset_id="anime-whisper-hf",
        archive_format="hf_repo",
        required_rel_paths=(
            "added_tokens.json",
            "config.json",
            "generation_config.json",
            "merges.txt",
            "model.safetensors",
            "normalizer.json",
            "preprocessor_config.json",
            "special_tokens_map.json",
            "tokenizer_config.json",
            "vocab.json",
        ),
        hf_files=(
            AssetFileEntry(
                rel_path="added_tokens.json",
                size_bytes=34_648,
                sha256="3c51f66c4c21f9e126970078f11ae77a78c74aee8df606ee9daba86e467108e0",
            ),
            AssetFileEntry(
                rel_path="config.json",
                size_bytes=1_268,
                sha256="1b0bf54206d648763dbadbab3fc7ff0577b0f80224f002dbbe8d8c2caa147360",
            ),
            AssetFileEntry(
                rel_path="generation_config.json",
                size_bytes=3_898,
                sha256="4e5bccc702f2322fcb497967cff54f890dcb3053c2993884e44313655fa951e0",
            ),
            AssetFileEntry(
                rel_path="merges.txt",
                size_bytes=493_869,
                sha256="2df2990a395e35e8dfbc7511e08c12d56018d8d04691e0133e5d63b21e154dc6",
            ),
            AssetFileEntry(
                rel_path="model.safetensors",
                size_bytes=3_025_686_376,
                sha256="15c672f0bf687b1c67aa14325f9c382c6919f1fce976f990513618b464a3c626",
            ),
            AssetFileEntry(
                rel_path="normalizer.json",
                size_bytes=52_666,
                sha256="bf1c507dc8724ca9cf9903640dacfb69dae2f00edee4f21ceba106a7392f26dd",
            ),
            AssetFileEntry(
                rel_path="preprocessor_config.json",
                size_bytes=340,
                sha256="7ccc62c6f2765af1f3b46c00c9b5894426835a05021c8b9c01eecb6dfb542711",
            ),
            AssetFileEntry(
                rel_path="special_tokens_map.json",
                size_bytes=2_186,
                sha256="baea4ea09372eb4fca86b4e4346139fd73cb807d5087e9de0948e971739c3e74",
            ),
            AssetFileEntry(
                rel_path="tokenizer_config.json",
                size_bytes=282_863,
                sha256="c86c7398ba7f81f784569ea0ae165e252c4a006acc56906f04e5ee3300cf043e",
            ),
            AssetFileEntry(
                rel_path="vocab.json",
                size_bytes=1_036_558,
                sha256="e2aa043ef015641d363d8288e7c241c85e36a5c761fb303598e0710233344387",
            ),
        ),
    ),
    "asr-env-cpu": AssetInstallRecipe(
        asset_id="asr-env-cpu",
        archive_format="component_env",
        required_rel_paths=("pyvenv.cfg",),
        env_packages=("sherpa-onnx==2.0.3", "numpy>=2.0,<3"),
    ),
    "asr-env-torch-cuda": AssetInstallRecipe(
        asset_id="asr-env-torch-cuda",
        archive_format="component_env",
        required_rel_paths=("pyvenv.cfg",),
        torch_backend="auto",
        env_packages=(
            "torch>=2.6",
            "transformers>=5.13.0",
            "accelerate>=1.1.0",
            "safetensors>=0.8.0",
            "sherpa-onnx>=2.0.3",
            "numpy>=2.0",
        ),
    ),
    **{
        asset_id: AssetInstallRecipe(
            asset_id=asset_id,
            archive_format="hf_repo",
            required_rel_paths=tuple(entry.rel_path for entry in file_specs),
            hf_files=tuple(
                AssetFileEntry(
                    rel_path=entry.rel_path,
                    size_bytes=entry.size_bytes,
                    sha256=entry.sha256,
                )
                for entry in file_specs
            ),
        )
        for asset_id, file_specs in CURATED_LLM_FILES.items()
    },
}


def get_asset_spec(asset_id: str) -> ManagedAssetSpec:
    """Return the curated `ManagedAssetSpec` for `asset_id` or raise `KeyError`."""
    try:
        return _ASSETS_BY_ID[asset_id]
    except KeyError as exc:
        raise KeyError(f"Unknown managed asset_id: {asset_id!r}") from exc


def list_assets(kind: AssetKind | None = None) -> tuple[ManagedAssetSpec, ...]:
    """List curated managed assets, optionally filtered by `AssetKind`."""
    if kind is None:
        return MANAGED_ASSETS
    return tuple(spec for spec in MANAGED_ASSETS if spec.kind == kind)


def get_app_bundles(
    app_id: str,
    *,
    bundles: Sequence[AppBundleSpec] = APP_BUNDLES,
) -> tuple[AppBundleSpec, ...]:
    """Return declarative `AppBundleSpec` presets registered for `app_id`, default preset first."""
    cleaned = app_id.strip()
    if not cleaned:
        return ()
    matched = [bundle for bundle in bundles if bundle.app_id == cleaned]
    matched.sort(key=lambda bundle: (not bundle.default_preset,))
    return tuple(matched)


def app_display_name_zh(app_id: str) -> str:
    """Return a concise localized Chinese display name for a Wield application/module `tool_id`."""
    cleaned = app_id.strip()
    if not cleaned:
        return ""
    if cleaned in _APP_DISPLAY_NAMES_ZH:
        return _APP_DISPLAY_NAMES_ZH[cleaned]
    manifest = TOOL_MANIFESTS.get(cleaned)
    if manifest is not None:
        return manifest.display_name
    return cleaned


def infer_archive_format_from_url(url: str) -> AssetArchiveFormat | None:
    """Infer an archive format from a URL path suffix, or return `None` for non-archive URLs."""
    url_path = urlsplit(url).path.lower()
    if url_path.endswith(".zip"):
        return "zip"
    if url_path.endswith(".tar.bz2") or url_path.endswith(".tbz2"):
        return "tar.bz2"
    if url_path.endswith(".tar.gz") or url_path.endswith(".tgz"):
        return "tar.gz"
    if url_path.endswith(".tar"):
        return "tar"
    if url_path.endswith(".7z"):
        return "7z"
    return None


def infer_archive_format(spec: ManagedAssetSpec) -> AssetArchiveFormat:
    """Resolve install archive format from curated recipes or URL/target suffixes."""
    recipe = ASSET_INSTALL_RECIPES.get(spec.asset_id)
    if recipe is not None:
        return recipe.archive_format
    if spec.kind == AssetKind.COMPONENT_ENV:
        return "component_env"
    from_url = infer_archive_format_from_url(spec.official_url)
    if from_url is not None:
        return from_url
    if spec.hf_repo_id.strip() and "/resolve/" not in urlsplit(spec.official_url).path.lower():
        return "hf_repo"
    return "file"


def get_install_recipe(spec: ManagedAssetSpec) -> AssetInstallRecipe:
    """Return the install recipe for `spec` (falling back to a safe inferred recipe)."""
    recipe = ASSET_INSTALL_RECIPES.get(spec.asset_id)
    if recipe is not None:
        return recipe
    return AssetInstallRecipe(
        asset_id=spec.asset_id,
        archive_format=infer_archive_format(spec),
    )


def resolve_asset_target_path(spec: ManagedAssetSpec, paths: WieldPaths) -> Path:
    """Resolve `spec.relative_target` into the matching `WieldPaths` root with traversal checks.

    Maps `models/...` under `paths.models` (honoring `WIELD_MODELS_DIR`), `bin/...` under
    `paths.bin`, and `envs/...` under `paths.envs`.
    """
    raw = spec.relative_target.replace("\\", "/").strip()
    if not raw or "\x00" in raw:
        raise ValueError(f"Invalid relative_target for asset {spec.asset_id!r}: {spec.relative_target!r}")
    rel = PurePosixPath(raw)
    if rel.is_absolute() or any(part in ("", ".", "..") or ":" in part for part in rel.parts):
        raise ValueError(f"Unsafe relative_target for asset {spec.asset_id!r}: {spec.relative_target!r}")

    head = rel.parts[0]
    tail = rel.parts[1:]
    if head == "models":
        base = paths.models.resolve()
        sub = tail
    elif head == "bin":
        base = paths.bin.resolve()
        sub = tail
    elif head == "envs":
        base = paths.envs.resolve()
        sub = tail
    else:
        base = paths.root.resolve()
        sub = rel.parts

    if not sub:
        raise ValueError(f"relative_target must point inside a subdirectory: {spec.relative_target!r}")

    resolved = base.joinpath(*sub).resolve()
    if not resolved.is_relative_to(base):
        raise ValueError(f"relative_target escapes managed base directory: {spec.relative_target!r}")
    return resolved


def validate_http_url(url: str) -> str:
    """Validate that a download URL uses http/https with an explicit host and no embedded credentials."""
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("Download URL must not be empty")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError(f"Unsupported download URL scheme: {parsed.scheme!r}")
    if not parsed.hostname:
        raise ValueError(f"Download URL is missing hostname: {cleaned!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Credentials embedded in download URL are not allowed")
    return cleaned


def validate_hf_repo_id(repo_id: str) -> str:
    """Validate a Hugging Face repository slug (`owner/repo`)."""
    cleaned = repo_id.strip().strip("/")
    if not cleaned or ".." in cleaned or not _HF_REPO_ID_RE.match(cleaned):
        raise ValueError(f"Invalid Hugging Face repo_id: {repo_id!r}")
    return cleaned


def sanitize_hf_repo_slug(repo_id: str) -> str:
    """Convert a Hugging Face `owner/repo` into a portable single directory segment."""
    validated = validate_hf_repo_id(repo_id)
    owner, _, repo = validated.partition("/")
    safe_owner = _HF_SLUG_UNSAFE_RE.sub("-", owner).strip(".-")
    safe_repo = _HF_SLUG_UNSAFE_RE.sub("-", repo).strip(".-")
    if not safe_owner or not safe_repo:
        raise ValueError(f"Unable to sanitize Hugging Face repo_id: {repo_id!r}")
    return f"{safe_owner}--{safe_repo}"


def build_hf_file_url(
    repo_id: str,
    rel_path: str,
    *,
    hf_endpoint: str = "",
    base_override_url: str = "",
) -> str:
    """Construct an official (or endpoint/override-rewritten) Hugging Face file download URL."""
    cleaned_rel = rel_path.replace("\\", "/").strip()
    if not cleaned_rel or "\x00" in cleaned_rel:
        raise ValueError(f"Invalid Hugging Face relative file path: {rel_path!r}")
    posix_rel = PurePosixPath(cleaned_rel)
    if posix_rel.is_absolute() or any(part in ("", ".", "..") or ":" in part for part in posix_rel.parts):
        raise ValueError(f"Unsafe Hugging Face relative file path: {rel_path!r}")
    quoted_rel = "/".join(quote(part, safe="") for part in posix_rel.parts)

    override = base_override_url.strip().rstrip("/")
    if override:
        validated_override = validate_http_url(override)
        override_path = urlsplit(validated_override).path.rstrip("/")
        if re.search(r"/resolve/[^/]+$", override_path):
            return f"{validated_override}/{quoted_rel}"
        return f"{validated_override}/resolve/main/{quoted_rel}"

    validated_repo = validate_hf_repo_id(repo_id)
    endpoint = validate_http_url(hf_endpoint.strip().rstrip("/")) if hf_endpoint.strip() else OFFICIAL_HUGGINGFACE_BASE
    return f"{endpoint}/{validated_repo}/resolve/main/{quoted_rel}"


def resolve_download_url(
    spec: ManagedAssetSpec,
    *,
    custom_download_urls: Mapping[str, str] | None = None,
    hf_endpoint: str = "",
) -> str:
    """Resolve the active download URL, honoring user overrides while defaulting to official sources."""
    if custom_download_urls:
        override = custom_download_urls.get(spec.asset_id, "").strip()
        if override:
            return validate_http_url(override)

    base_url = validate_http_url(spec.official_url)
    cleaned_hf = hf_endpoint.strip().rstrip("/")
    if cleaned_hf and base_url.lower().startswith(f"{OFFICIAL_HUGGINGFACE_BASE}/"):
        validate_http_url(cleaned_hf)
        suffix = base_url[len(OFFICIAL_HUGGINGFACE_BASE) :]
        return f"{cleaned_hf}{suffix}"
    return base_url


def detect_sherpa_engine_from_files(file_paths: Sequence[str], repo_id: str = "") -> str:
    """Detect a supported `sherpa-onnx` offline ASR engine kind from repository file paths and slug."""
    repo_lower = repo_id.strip().lower()
    active_paths: list[PurePosixPath] = []
    for raw in file_paths:
        cleaned = raw.replace("\\", "/").strip()
        if not cleaned:
            continue
        rel = PurePosixPath(cleaned)
        if not rel.parts:
            continue
        if rel.parts[0].lower() in _IGNORED_HF_TOP_DIRS or any(part.startswith(".") for part in rel.parts):
            continue
        active_paths.append(rel)

    basenames = {p.name.lower() for p in active_paths}
    onnx_names = {name for name in basenames if name.endswith(".onnx")}
    has_tokens = any(name.endswith(".txt") and "tokens" in name for name in basenames)

    has_conv_frontend = any(name.startswith("conv_frontend") for name in onnx_names)
    has_encoder_adaptor = any(name.startswith("encoder_adaptor") for name in onnx_names)
    has_llm = any(name.startswith("llm") for name in onnx_names)
    has_embedding = any(name.startswith("embedding") for name in onnx_names)
    has_encoder = any("encoder" in name and not name.startswith("encoder_adaptor") for name in onnx_names)
    has_decoder = any("decoder" in name for name in onnx_names)
    has_joiner = any("joiner" in name for name in onnx_names)
    has_single_model = any(name.startswith("model") for name in onnx_names)

    if has_conv_frontend and has_encoder and has_decoder:
        return "qwen3_asr"
    if has_encoder_adaptor and has_llm and has_embedding:
        return "funasr_nano"
    if has_encoder and has_decoder and has_joiner and has_tokens:
        return "transducer"

    if has_encoder and has_decoder and has_tokens:
        if "cohere" in repo_lower:
            return "cohere_transcribe"
        if "whisper" in repo_lower or any(
            name.startswith(_WHISPER_SIZE_PREFIXES) or "whisper" in name for name in onnx_names
        ):
            return "whisper"
        if "fire-red" in repo_lower or "firered" in repo_lower:
            return "firered_asr2_aed"

    if has_single_model and has_tokens:
        if "fire-red" in repo_lower or "firered" in repo_lower:
            return "firered_asr2_ctc"
        if "sense-voice" in repo_lower or "sensevoice" in repo_lower:
            return "sensevoice"
        if "paraformer" in repo_lower:
            return "paraformer"

    has_config_json = "config.json" in basenames
    has_safetensors = any(name.endswith(".safetensors") for name in basenames)
    is_hf_native_slug = (
        repo_lower.endswith("-hf") or repo_lower.endswith("_hf") or "-hf-" in repo_lower or "-hf/" in repo_lower
    )
    if has_config_json and has_safetensors and is_hf_native_slug:
        if "forcedaligner" in repo_lower or "forced-aligner" in repo_lower or "forced_aligner" in repo_lower:
            return "qwen3_forced_aligner"
        if "qwen3-asr" in repo_lower or "qwen3_asr" in repo_lower:
            return "qwen3_asr_torch"

    if (
        has_config_json
        and has_safetensors
        and not onnx_names
        and "whisper" in repo_lower
        and ("preprocessor_config.json" in basenames or "vocab.json" in basenames or "tokenizer.json" in basenames)
    ):
        return "whisper_torch"

    return ""


def _onnx_int8_stem(filename_lower: str) -> str | None:
    if filename_lower.endswith(".int8.onnx"):
        return filename_lower[: -len(".int8.onnx")]
    return None


def _is_redundant_fp32_companion(filename_lower: str, int8_stems: set[str]) -> bool:
    for suffix in (".onnx", ".onnx.data", ".weights", ".fp16.onnx", ".fp16.onnx.data"):
        if filename_lower.endswith(suffix) and not filename_lower.endswith(".int8.onnx"):
            stem = filename_lower[: -len(suffix)]
            if stem in int8_stems:
                return True
    return False


def select_runtime_hf_files(
    files: Sequence[HfRepoFileEntry],
    detected_engine: str = "",
) -> tuple[HfRepoFileEntry, ...]:
    """Filter a Hugging Face repo file tree down to required runtime files, preferring INT8 weights."""
    del detected_engine  # Reserved for engine-specific pruning hooks while staying layout-driven.
    candidates: list[tuple[PurePosixPath, HfRepoFileEntry]] = []
    int8_stems_by_dir: dict[str, set[str]] = {}

    for entry in files:
        cleaned = entry.path.replace("\\", "/").strip()
        if not cleaned or "\x00" in cleaned:
            continue
        rel = PurePosixPath(cleaned)
        if rel.is_absolute() or any(part in ("", ".", "..") or ":" in part for part in rel.parts):
            continue
        if rel.parts[0].lower() in _IGNORED_HF_TOP_DIRS:
            continue
        if any(part.startswith(".") for part in rel.parts):
            continue

        name_lower = rel.name.lower()
        if name_lower in _IGNORED_HF_BASENAMES:
            continue
        suffix = rel.suffix.lower()
        if suffix in _IGNORED_HF_EXTENSIONS:
            continue

        is_runtime_txt = suffix == ".txt" and (
            "tokens" in name_lower or name_lower in {"merges.txt", "vocab.txt", "lexicon.txt", "hotwords.txt"}
        )
        is_runtime = (suffix in _RUNTIME_HF_EXTENSIONS) or is_runtime_txt
        if not is_runtime:
            continue

        parent_key = str(rel.parent).lower()
        stem = _onnx_int8_stem(name_lower)
        if stem is not None:
            int8_stems_by_dir.setdefault(parent_key, set()).add(stem)
        candidates.append((rel, entry))

    selected: list[HfRepoFileEntry] = []
    for rel, entry in candidates:
        parent_key = str(rel.parent).lower()
        int8_stems = int8_stems_by_dir.get(parent_key, set())
        if int8_stems and _is_redundant_fp32_companion(rel.name.lower(), int8_stems):
            continue
        selected.append(entry)

    selected.sort(key=lambda item: item.path)
    return tuple(selected)


def select_gguf_hf_files(
    files: Sequence[HfRepoFileEntry],
    *,
    include_mmproj: bool = False,
) -> tuple[HfRepoFileEntry, ...]:
    """Filter a Hugging Face repository file tree down to valid `.gguf` LLM weight files."""
    candidates: list[HfRepoFileEntry] = []
    mmproj_entries: list[HfRepoFileEntry] = []

    for entry in files:
        cleaned = entry.path.replace("\\", "/").strip()
        if not cleaned or "\x00" in cleaned:
            continue
        rel = PurePosixPath(cleaned)
        if rel.is_absolute() or any(part in ("", ".", "..") or ":" in part for part in rel.parts):
            continue
        if rel.parts[0].lower() in _IGNORED_HF_TOP_DIRS:
            continue
        if any(part.startswith(".") for part in rel.parts):
            continue
        name_lower = rel.name.lower()
        if not name_lower.endswith(".gguf"):
            continue
        if "mmproj" in name_lower:
            mmproj_entries.append(entry)
            if include_mmproj:
                candidates.append(entry)
            continue
        candidates.append(entry)

    selected = candidates if candidates else mmproj_entries
    selected.sort(key=lambda item: item.path.lower())
    return tuple(selected)


def make_custom_llm_install_recipe(entry: CustomLlmModelEntry) -> AssetInstallRecipe:
    """Build an `AssetInstallRecipe` for a persisted custom Hugging Face GGUF LLM entry."""
    return AssetInstallRecipe(
        asset_id=entry.asset_id,
        archive_format="hf_repo",
        required_rel_paths=tuple(entry.filenames),
    )


def validate_llm_model_dir(model_dir: Path, required_filenames: Sequence[str] = ()) -> bool:
    """Validate that `model_dir` contains expected (or at least one non-empty) `.gguf` weight files."""
    if not model_dir.is_dir():
        return False
    if required_filenames:
        root_resolved = model_dir.resolve()
        for rel_name in required_filenames:
            cleaned = rel_name.replace("\\", "/").strip()
            if not cleaned:
                continue
            candidate = (model_dir / cleaned).resolve()
            if not candidate.is_relative_to(root_resolved) or not _is_nonempty_file(candidate):
                return False
        return True
    for candidate in model_dir.rglob("*.gguf"):
        if not candidate.is_symlink() and _is_nonempty_file(candidate):
            return True
    return False


def make_custom_hf_asset_spec(entry: CustomAsrModelEntry) -> ManagedAssetSpec:
    """Convert a persisted `CustomAsrModelEntry` into a `ManagedAssetSpec` for Model Hub & Settings."""
    validated_repo = validate_hf_repo_id(entry.hf_repo_id)
    relative_target = entry.relative_target.strip() or f"models/asr/hf/{sanitize_hf_repo_slug(validated_repo)}"
    eng_lower = entry.engine.strip().lower()
    scene_tags = ("hf", "gpu") if eng_lower in {"qwen3_asr_torch", "qwen3_forced_aligner", "whisper_torch"} else ("hf",)
    return ManagedAssetSpec(
        asset_id=entry.asset_id,
        kind=AssetKind.ASR_MODEL,
        display_name=entry.display_name,
        engine=entry.engine,
        version="hf",
        license_spdx=entry.license_spdx,
        size_bytes=max(0, int(entry.size_bytes)),
        official_url=f"{OFFICIAL_HUGGINGFACE_BASE}/{validated_repo}",
        sha256="",
        relative_target=relative_target,
        description=f"User-installed Hugging Face ASR model ({validated_repo}).",
        default_recommended=False,
        hf_repo_id=validated_repo,
        used_by_apps=("subtitle_studio",),
        scene_tags=scene_tags,
    )


def _iter_asr_model_search_dirs(model_dir: Path) -> Iterator[Path]:
    if not model_dir.is_dir():
        return
    yield model_dir
    try:
        children = sorted(model_dir.iterdir())
    except OSError:
        return
    for child in children:
        if child.is_dir():
            yield child


def _is_nonempty_file(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _has_onnx_file(
    directory: Path,
    *,
    exact_candidates: Sequence[str] = (),
    glob_patterns: Sequence[str] = (),
    exclude_prefixes: Sequence[str] = (),
) -> bool:
    for name in exact_candidates:
        if _is_nonempty_file(directory / name):
            return True
    excluded = tuple(prefix.lower() for prefix in exclude_prefixes)
    for pattern in glob_patterns:
        for candidate in directory.glob(pattern):
            lower = candidate.name.lower()
            if not lower.endswith(".onnx"):
                continue
            if excluded and any(lower.startswith(prefix) for prefix in excluded):
                continue
            if _is_nonempty_file(candidate):
                return True
    return False


def _has_tokens_file(directory: Path) -> bool:
    if _is_nonempty_file(directory / "tokens.txt"):
        return True
    return any(_is_nonempty_file(p) for p in directory.glob("*tokens*.txt"))


def _is_valid_tokenizer_dir(directory: Path) -> bool:
    if not directory.is_dir():
        return False
    return _is_nonempty_file(directory / "tokenizer.json") or _is_nonempty_file(directory / "vocab.json")


def _has_tokenizer_dir(directory: Path) -> bool:
    for preferred in ("tokenizer", "Qwen3-0.6B"):
        if _is_valid_tokenizer_dir(directory / preferred):
            return True
    try:
        children = sorted(directory.iterdir())
    except OSError:
        children = []
    for child in children:
        if child.is_dir() and _is_valid_tokenizer_dir(child):
            return True
    return _is_valid_tokenizer_dir(directory)


def validate_asr_model_dir(model_dir: Path, engine: AsrEngineKind | str) -> bool:
    """Validate that `model_dir` contains the required runtime weight layout for `engine`."""
    if not model_dir.is_dir():
        return False
    eng = engine.value if isinstance(engine, AsrEngineKind) else str(engine).strip().lower()
    if eng == "firered":
        eng = AsrEngineKind.FIRERED_ASR2_CTC.value
    elif eng == "funasr-nano":
        eng = AsrEngineKind.FUNASR_NANO.value
    elif eng == "qwen3-asr":
        eng = AsrEngineKind.QWEN3_ASR.value
    elif eng == "qwen3-asr-torch":
        eng = AsrEngineKind.QWEN3_ASR_TORCH.value
    elif eng == "whisper-torch":
        eng = AsrEngineKind.WHISPER_TORCH.value

    for directory in _iter_asr_model_search_dirs(model_dir):
        if eng in {
            AsrEngineKind.SENSEVOICE.value,
            AsrEngineKind.PARAFORMER.value,
            AsrEngineKind.FIRERED_ASR2_CTC.value,
        }:
            if _has_onnx_file(
                directory,
                exact_candidates=("model.int8.onnx", "model.onnx"),
                glob_patterns=("*model*.onnx",),
            ) and _has_tokens_file(directory):
                return True
        elif eng in {
            AsrEngineKind.FIRERED_ASR2_AED.value,
            AsrEngineKind.WHISPER.value,
            AsrEngineKind.COHERE_TRANSCRIBE.value,
        }:
            has_enc = _has_onnx_file(
                directory,
                exact_candidates=("encoder.int8.onnx", "encoder.onnx"),
                glob_patterns=("*encoder*.onnx",),
                exclude_prefixes=("encoder_adaptor",),
            )
            has_dec = _has_onnx_file(
                directory,
                exact_candidates=("decoder.int8.onnx", "decoder.onnx"),
                glob_patterns=("*decoder*.onnx",),
            )
            if has_enc and has_dec and _has_tokens_file(directory):
                return True
        elif eng == AsrEngineKind.FUNASR_NANO.value:
            has_adaptor = _has_onnx_file(
                directory,
                exact_candidates=("encoder_adaptor.int8.onnx", "encoder_adaptor.onnx"),
                glob_patterns=("*encoder_adaptor*.onnx",),
            )
            has_llm = _has_onnx_file(
                directory,
                exact_candidates=("llm.int8.onnx", "llm.onnx"),
                glob_patterns=("*llm*.onnx",),
            )
            has_emb = _has_onnx_file(
                directory,
                exact_candidates=("embedding.int8.onnx", "embedding.onnx"),
                glob_patterns=("*embedding*.onnx",),
            )
            if has_adaptor and has_llm and has_emb and _has_tokenizer_dir(directory):
                return True
        elif eng == AsrEngineKind.QWEN3_ASR.value:
            has_cf = _has_onnx_file(
                directory,
                exact_candidates=("conv_frontend.int8.onnx", "conv_frontend.onnx"),
                glob_patterns=("*conv_frontend*.onnx",),
            )
            has_enc = _has_onnx_file(
                directory,
                exact_candidates=("encoder.int8.onnx", "encoder.onnx"),
                glob_patterns=("*encoder*.onnx",),
                exclude_prefixes=("encoder_adaptor",),
            )
            has_dec = _has_onnx_file(
                directory,
                exact_candidates=("decoder.int8.onnx", "decoder.onnx"),
                glob_patterns=("*decoder*.onnx",),
            )
            if has_cf and has_enc and has_dec and _has_tokenizer_dir(directory):
                return True
        elif eng in {AsrEngineKind.QWEN3_ASR_TORCH.value, AsrEngineKind.WHISPER_TORCH.value, "qwen3_forced_aligner"}:
            has_config = _is_nonempty_file(directory / "config.json")
            has_weights = any(_is_nonempty_file(p) for p in directory.glob("*.safetensors"))
            has_tokenizer = _is_valid_tokenizer_dir(directory)
            if has_config and has_weights and has_tokenizer:
                return True
        elif eng == AsrEngineKind.TRANSDUCER.value:
            has_enc = _has_onnx_file(
                directory,
                exact_candidates=("encoder.int8.onnx", "encoder.onnx"),
                glob_patterns=("*encoder*.onnx",),
                exclude_prefixes=("encoder_adaptor",),
            )
            has_dec = _has_onnx_file(
                directory,
                exact_candidates=("decoder.int8.onnx", "decoder.onnx"),
                glob_patterns=("*decoder*.onnx",),
            )
            has_joiner = _has_onnx_file(
                directory,
                exact_candidates=("joiner.int8.onnx", "joiner.onnx"),
                glob_patterns=("*joiner*.onnx",),
            )
            if has_enc and has_dec and has_joiner and _has_tokens_file(directory):
                return True
    return False


__all__ = [
    "APP_BUNDLES",
    "ASSET_INSTALL_RECIPES",
    "AssetArchiveFormat",
    "AssetFileEntry",
    "AssetInstallRecipe",
    "CURATED_LLM_ASSETS",
    "CURATED_LLM_BUNDLES",
    "FORBIDDEN_COMPONENT_PACKAGES",
    "MANAGED_ASSETS",
    "OFFICIAL_HUGGINGFACE_BASE",
    "app_display_name_zh",
    "build_hf_file_url",
    "custom_llm_asset_id",
    "detect_sherpa_engine_from_files",
    "get_app_bundles",
    "get_asset_spec",
    "get_install_recipe",
    "infer_archive_format",
    "infer_archive_format_from_url",
    "list_assets",
    "make_custom_hf_asset_spec",
    "make_custom_llm_asset_spec",
    "make_custom_llm_install_recipe",
    "resolve_asset_target_path",
    "resolve_download_url",
    "sanitize_hf_repo_slug",
    "select_gguf_hf_files",
    "select_runtime_hf_files",
    "validate_asr_model_dir",
    "validate_hf_repo_id",
    "validate_http_url",
    "validate_llm_model_dir",
]
