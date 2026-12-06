"""Curated official-source catalog of managed binary tools, VAD/ASR models, and isolated component envs.

Strictly obeys DEC-019 (official sources only, zero preset domestic mirrors) and DEC-023
(arm's-length standalone `ffmpeg`/`ffprobe`/`mpv`, mandatory `silero-vad`, default CPU INT8
`SenseVoiceSmall`, optional `Paraformer-zh`, and isolated `envs/asr-cpu` with zero `av`/`faster-whisper`).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal
from urllib.parse import urlsplit

from wield.core.paths import WieldPaths
from wield.sdk.model_types import AssetKind, ManagedAssetSpec

AssetArchiveFormat = Literal["file", "zip", "tar.bz2", "tar.gz", "tar", "7z", "component_env"]

OFFICIAL_HUGGINGFACE_BASE = "https://huggingface.co"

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
    }
)


@dataclass(frozen=True, slots=True)
class AssetInstallRecipe:
    """Extraction, integrity, and runtime-environment recipe paired with a `ManagedAssetSpec`."""

    asset_id: str
    archive_format: AssetArchiveFormat
    required_rel_paths: tuple[str, ...] = ()
    strip_top_dir: bool = False
    flatten_member_names: frozenset[str] = frozenset()
    env_packages: tuple[str, ...] = ()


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
    ),
    ManagedAssetSpec(
        asset_id="silero-vad-v5",
        kind=AssetKind.VAD_MODEL,
        display_name="Silero VAD v5 (ONNX CPU)",
        engine="silero-vad",
        version="v5",
        license_spdx="MIT",
        size_bytes=2_313_101,
        official_url="https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad_v5.onnx",
        sha256="6b99cbfd39246b6706f98ec13c7c50c6b299181f2474fa05cbc8046acc274396",
        relative_target="models/vad/silero_vad_v5.onnx",
        description=(
            "Mandatory CPU ONNX Voice Activity Detector eliminating silence hallucinations and "
            "segmenting long recordings for streaming subtitle generation."
        ),
        default_recommended=True,
    ),
    ManagedAssetSpec(
        asset_id="sensevoice-small-int8",
        kind=AssetKind.ASR_MODEL,
        display_name="SenseVoiceSmall INT8 (Mandarin / Multilingual)",
        engine="sensevoice",
        version="2025-09-09",
        license_spdx="FunASR Model License",
        size_bytes=165_783_878,
        official_url=(
            "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
            "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09.tar.bz2"
        ),
        sha256="7305f7905bfcf77fa0b39388a313f3da35c68d971661a65475b56fb2162c8e63",
        relative_target="models/asr/sensevoice-small-int8",
        description=(
            "Default recommended offline Mandarin ASR INT8 model with native ITN, punctuation, "
            "and ~20x real-time CPU throughput."
        ),
        default_recommended=True,
    ),
    ManagedAssetSpec(
        asset_id="paraformer-zh-int8",
        kind=AssetKind.ASR_MODEL,
        display_name="Paraformer-zh INT8 (Mandarin High-Accuracy)",
        engine="paraformer",
        version="2025-10-07",
        license_spdx="Apache-2.0",
        size_bytes=228_262_632,
        official_url=(
            "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
            "sherpa-onnx-paraformer-zh-int8-2025-10-07.tar.bz2"
        ),
        sha256="a071ee5419e14adb34d7f970ab98105a45e6608018b168f023ca2e4810744abe",
        relative_target="models/asr/paraformer-zh-int8",
        description=(
            "Optional Mandarin Paraformer INT8 non-autoregressive ASR model optimized for long-form "
            "broadcast robustness."
        ),
        default_recommended=False,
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
    ),
)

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
        archive_format="tar.bz2",
        required_rel_paths=("model.int8.onnx", "tokens.txt"),
        strip_top_dir=True,
    ),
    "paraformer-zh-int8": AssetInstallRecipe(
        asset_id="paraformer-zh-int8",
        archive_format="tar.bz2",
        required_rel_paths=("model.int8.onnx", "tokens.txt"),
        strip_top_dir=True,
    ),
    "asr-env-cpu": AssetInstallRecipe(
        asset_id="asr-env-cpu",
        archive_format="component_env",
        required_rel_paths=("pyvenv.cfg",),
        env_packages=("sherpa-onnx==2.0.3", "numpy>=2.0,<3"),
    ),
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


def infer_archive_format(spec: ManagedAssetSpec) -> AssetArchiveFormat:
    """Resolve install archive format from curated recipes or URL/target suffixes."""
    recipe = ASSET_INSTALL_RECIPES.get(spec.asset_id)
    if recipe is not None:
        return recipe.archive_format
    if spec.kind == AssetKind.COMPONENT_ENV:
        return "component_env"
    url_path = urlsplit(spec.official_url).path.lower()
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


__all__ = [
    "ASSET_INSTALL_RECIPES",
    "AssetArchiveFormat",
    "AssetInstallRecipe",
    "FORBIDDEN_COMPONENT_PACKAGES",
    "MANAGED_ASSETS",
    "OFFICIAL_HUGGINGFACE_BASE",
    "get_asset_spec",
    "get_install_recipe",
    "infer_archive_format",
    "list_assets",
    "resolve_asset_target_path",
    "resolve_download_url",
    "validate_http_url",
]
