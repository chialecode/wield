"""Curated official Hugging Face GGUF LLM catalog, license checks, and `ai_workbench` bundle specs.

Strictly obeys DEC-019 (official `https://huggingface.co/...` sources ONLY, zero domestic mirror
presets), DEC-003 (Apache-2.0 / MIT green-light curated models with explicit license warnings for
community downloads), and DEC-028 (honest day-1 local GGUF readiness messaging; L1 managed
`llama-server` slots deferred to follow-up PR; manual `tool_paths["llama_server"]` supported).

Kept 100% pure Python (zero `PySide6`, zero local AI/CUDA imports).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import re

from wield.core.config import CustomLlmModelEntry
from wield.sdk.model_types import AppBundleSpec, AssetKind, ManagedAssetSpec

OFFICIAL_HF_BASE = "https://huggingface.co"

LLM_READY_STATUS_HINT_ZH = "已就绪 GGUF 权重 · 可配合本机兼容服务使用；L1 自动托管槽位后续上线"

LLAMA_SERVER_TOOL_KEY = "llama_server"
LLAMA_SERVER_UPSTREAM_REPO = "ggml-org/llama.cpp"
LLAMA_SERVER_LICENSE_SPDX = "MIT"
LLAMA_SERVER_RELATIVE_DIR = "bin/llama-server"

PERMISSIVE_LLM_LICENSES: frozenset[str] = frozenset(
    {
        "mit",
        "apache-2.0",
        "apache 2.0",
        "bsd-2-clause",
        "bsd-3-clause",
        "isc",
        "cc0-1.0",
        "unlicense",
        "0bsd",
    }
)

_HF_REPO_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
_SLUG_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass(frozen=True, slots=True)
class CuratedLlmFileSpec:
    """Single Hugging Face GGUF file entry with verified LFS size and 64-hex SHA-256 digest."""

    rel_path: str
    size_bytes: int
    sha256: str


CURATED_LLM_ASSETS: tuple[ManagedAssetSpec, ...] = (
    ManagedAssetSpec(
        asset_id="qwen3-4b-gguf-q4km",
        kind=AssetKind.LLM_MODEL,
        display_name="Qwen3-4B GGUF (Q4_K_M · 轻量全能)",
        engine="gguf",
        version="bc640142c66e",
        license_spdx="Apache-2.0",
        size_bytes=2_497_280_256,
        official_url="https://huggingface.co/Qwen/Qwen3-4B-GGUF",
        sha256="",
        relative_target="models/llm/qwen3-4b-gguf-q4km",
        description=(
            "Official Apache-2.0 Qwen3-4B Q4_K_M GGUF weights (~2.33 GB) for fast local chat, "
            "reasoning, and bilingual subtitle translation via local OpenAI-compatible runtimes."
        ),
        default_recommended=True,
        hf_repo_id="Qwen/Qwen3-4B-GGUF",
        used_by_apps=("ai_workbench", "subtitle_studio"),
        scene_tags=("zh", "en", "gguf", "q4_k_m", "fast"),
    ),
    ManagedAssetSpec(
        asset_id="qwen3-8b-gguf-q4km",
        kind=AssetKind.LLM_MODEL,
        display_name="Qwen3-8B GGUF (Q4_K_M · 旗舰均衡)",
        engine="gguf",
        version="7c41481f57cb",
        license_spdx="Apache-2.0",
        size_bytes=5_027_783_488,
        official_url="https://huggingface.co/Qwen/Qwen3-8B-GGUF",
        sha256="",
        relative_target="models/llm/qwen3-8b-gguf-q4km",
        description=(
            "Official Apache-2.0 Qwen3-8B Q4_K_M GGUF weights (~4.68 GB) balancing strong Chinese/English "
            "reasoning, coding, and subtitle polishing on 8 GB+ GPUs."
        ),
        default_recommended=True,
        hf_repo_id="Qwen/Qwen3-8B-GGUF",
        used_by_apps=("ai_workbench", "subtitle_studio"),
        scene_tags=("zh", "en", "gguf", "q4_k_m", "gpu"),
    ),
    ManagedAssetSpec(
        asset_id="qwen2.5-7b-instruct-gguf-q4km",
        kind=AssetKind.LLM_MODEL,
        display_name="Qwen2.5-7B-Instruct GGUF (Q4_K_M · 2 分片)",
        engine="gguf",
        version="bb5d59e06d95",
        license_spdx="Apache-2.0",
        size_bytes=4_683_073_632,
        official_url="https://huggingface.co/Qwen/Qwen2.5-7B-Instruct-GGUF",
        sha256="",
        relative_target="models/llm/qwen2.5-7b-instruct-gguf-q4km",
        description=(
            "Official Apache-2.0 Qwen2.5-7B-Instruct Q4_K_M 2-shard GGUF weights (~4.36 GB) for stable "
            "instruction following and structured Chinese-Japanese-English subtitle translation."
        ),
        default_recommended=False,
        hf_repo_id="Qwen/Qwen2.5-7B-Instruct-GGUF",
        used_by_apps=("ai_workbench", "subtitle_studio"),
        scene_tags=("zh", "en", "gguf", "q4_k_m", "gpu"),
    ),
    ManagedAssetSpec(
        asset_id="deepseek-r1-distill-qwen-7b-gguf-q4km",
        kind=AssetKind.LLM_MODEL,
        display_name="DeepSeek-R1-Distill-Qwen-7B GGUF (Q4_K_M · 深度推理)",
        engine="gguf",
        version="097680e4eed7",
        license_spdx="Apache-2.0",
        size_bytes=4_683_073_248,
        official_url="https://huggingface.co/unsloth/DeepSeek-R1-Distill-Qwen-7B-GGUF",
        sha256="",
        relative_target="models/llm/deepseek-r1-distill-qwen-7b-gguf-q4km",
        description=(
            "Apache-2.0 DeepSeek-R1-Distill-Qwen-7B Q4_K_M GGUF weights (~4.36 GB) tuned for step-by-step "
            "reasoning (<think> traces) on local OpenAI-compatible runtimes."
        ),
        default_recommended=False,
        hf_repo_id="unsloth/DeepSeek-R1-Distill-Qwen-7B-GGUF",
        used_by_apps=("ai_workbench", "subtitle_studio"),
        scene_tags=("zh", "reasoning", "gguf", "q4_k_m", "gpu"),
    ),
)

CURATED_LLM_FILES: Mapping[str, tuple[CuratedLlmFileSpec, ...]] = {
    "qwen3-4b-gguf-q4km": (
        CuratedLlmFileSpec(
            rel_path="Qwen3-4B-Q4_K_M.gguf",
            size_bytes=2_497_280_256,
            sha256="7485fe6f11af29433bc51cab58009521f205840f5b4ae3a32fa7f92e8534fdf5",
        ),
    ),
    "qwen3-8b-gguf-q4km": (
        CuratedLlmFileSpec(
            rel_path="Qwen3-8B-Q4_K_M.gguf",
            size_bytes=5_027_783_488,
            sha256="d98cdcbd03e17ce47681435b5150e34c1417f50b5c0019dd560e4882c5745785",
        ),
    ),
    "qwen2.5-7b-instruct-gguf-q4km": (
        CuratedLlmFileSpec(
            rel_path="qwen2.5-7b-instruct-q4_k_m-00001-of-00002.gguf",
            size_bytes=3_993_201_344,
            sha256="dfce12e3862a5283ccfb88221b48480e58745165de856439950d0f22590580db",
        ),
        CuratedLlmFileSpec(
            rel_path="qwen2.5-7b-instruct-q4_k_m-00002-of-00002.gguf",
            size_bytes=689_872_288,
            sha256="539cf93f78e887edea1c04e2d7d8cdaca9d01dae9c9025bcb8accbe29df3d72a",
        ),
    ),
    "deepseek-r1-distill-qwen-7b-gguf-q4km": (
        CuratedLlmFileSpec(
            rel_path="DeepSeek-R1-Distill-Qwen-7B-Q4_K_M.gguf",
            size_bytes=4_683_073_248,
            sha256="78272d8d32084548bd450394a560eb2d70de8232ab96a725769b1f9171235c1c",
        ),
    ),
}

CURATED_LLM_BUNDLES: tuple[AppBundleSpec, ...] = (
    AppBundleSpec(
        bundle_id="ai-workbench-local-gguf",
        app_id="ai_workbench",
        display_name="本地 GGUF 轻量套件（Qwen3-4B）",
        description=(
            "按序安装官方 Apache-2.0 Qwen3-4B Q4_K_M GGUF 权重（约 2.33 GB）；"
            "已就绪后可配合本机兼容服务使用，L1 自动托管槽位后续上线。"
        ),
        asset_ids=("qwen3-4b-gguf-q4km",),
        default_preset=True,
    ),
)


def is_permissive_llm_license(license_spdx: str) -> bool:
    """Return True iff `license_spdx` is a standard permissive open-source license (MIT/Apache-2.0/BSD)."""
    cleaned = license_spdx.strip().lower()
    if not cleaned:
        return False
    return cleaned in PERMISSIVE_LLM_LICENSES


def llm_license_notice_zh(license_spdx: str) -> tuple[str, bool]:
    """Return `(badge_text_zh, is_warning)` describing whether a GGUF repo's license is permissive."""
    spdx = license_spdx.strip()
    if not spdx:
        return ("⚠ 未标注开源许可 · 下载前请确认上游协议", True)
    if is_permissive_llm_license(spdx):
        return (f"● 宽松许可 · {spdx}", False)
    return (f"⚠ 非 MIT / Apache-2.0 许可（{spdx}）· 请先确认上游条款", True)


def _validate_repo_slug(repo_id: str) -> str:
    cleaned = repo_id.strip().strip("/")
    if not cleaned or ".." in cleaned or not _HF_REPO_ID_RE.match(cleaned):
        raise ValueError(f"Invalid Hugging Face repo_id: {repo_id!r}")
    return cleaned


def _sanitize_segment(raw: str) -> str:
    return _SLUG_UNSAFE_RE.sub("-", raw.strip()).strip(".-")


def custom_llm_asset_id(repo_id: str, quant_label: str = "") -> str:
    """Build a canonical `asset_id` for a user-downloaded custom Hugging Face GGUF variant."""
    validated = _validate_repo_slug(repo_id)
    owner, _, repo = validated.partition("/")
    repo_slug = f"{_sanitize_segment(owner)}--{_sanitize_segment(repo)}"
    quant_slug = _sanitize_segment(quant_label).lower() if quant_label.strip() else ""
    if quant_slug:
        return f"hf-llm-{repo_slug}-{quant_slug}"
    return f"hf-llm-{repo_slug}"


def make_custom_llm_asset_spec(entry: CustomLlmModelEntry) -> ManagedAssetSpec:
    """Convert a persisted `CustomLlmModelEntry` (`[[custom_llm_models]]`) into a `ManagedAssetSpec`."""
    validated_repo = _validate_repo_slug(entry.hf_repo_id)
    owner, _, repo = validated_repo.partition("/")
    repo_slug = f"{_sanitize_segment(owner)}--{_sanitize_segment(repo)}"
    quant_clean = entry.quant_label.strip()
    quant_slug = _sanitize_segment(quant_clean).lower() if quant_clean else ""
    default_dir = f"models/llm/{repo_slug}-{quant_slug}" if quant_slug else f"models/llm/{repo_slug}"
    relative_target = entry.relative_target.strip() or default_dir

    tags: list[str] = ["hf", "gguf"]
    if quant_clean:
        tags.append(quant_clean.lower())

    shard_hint = f" ({len(entry.filenames)} shards)" if len(entry.filenames) > 1 else ""
    quant_hint = f" [{quant_clean}]" if quant_clean else ""
    return ManagedAssetSpec(
        asset_id=entry.asset_id,
        kind=AssetKind.LLM_MODEL,
        display_name=entry.display_name,
        engine="gguf",
        version=quant_clean or "hf",
        license_spdx=entry.license_spdx,
        size_bytes=max(0, int(entry.size_bytes)),
        official_url=f"{OFFICIAL_HF_BASE}/{validated_repo}",
        sha256="",
        relative_target=relative_target,
        description=f"User-downloaded Hugging Face GGUF LLM ({validated_repo}{quant_hint}{shard_hint}).",
        default_recommended=False,
        hf_repo_id=validated_repo,
        used_by_apps=("ai_workbench", "subtitle_studio"),
        scene_tags=tuple(tags),
    )


__all__ = [
    "CURATED_LLM_ASSETS",
    "CURATED_LLM_BUNDLES",
    "CURATED_LLM_FILES",
    "CuratedLlmFileSpec",
    "LLAMA_SERVER_LICENSE_SPDX",
    "LLAMA_SERVER_RELATIVE_DIR",
    "LLAMA_SERVER_TOOL_KEY",
    "LLAMA_SERVER_UPSTREAM_REPO",
    "LLM_READY_STATUS_HINT_ZH",
    "OFFICIAL_HF_BASE",
    "PERMISSIVE_LLM_LICENSES",
    "custom_llm_asset_id",
    "is_permissive_llm_license",
    "llm_license_notice_zh",
    "make_custom_llm_asset_spec",
]
