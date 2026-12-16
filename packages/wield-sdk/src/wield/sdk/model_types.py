"""Zero-dependency frozen contracts for Model Hub & managed component asset downloads."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum


class AssetKind(StrEnum):
    """Category of an on-demand managed runtime asset in Model Hub."""

    ASR_MODEL = "asr_model"
    VAD_MODEL = "vad_model"
    BINARY_TOOL = "binary_tool"
    COMPONENT_ENV = "component_env"
    LLM_MODEL = "llm_model"


class AssetInstallStatus(StrEnum):
    """Installation and download lifecycle status for a managed asset."""

    NOT_INSTALLED = "not_installed"
    DOWNLOADING = "downloading"
    VERIFYING = "verifying"
    INSTALLED = "installed"
    CORRUPTED = "corrupted"
    ERROR = "error"
    CANCELLED = "cancelled"


def _coerce_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        return int(value)
    return default


def _coerce_float(value: object, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        return float(value)
    return default


def _coerce_bool(value: object, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return bool(value)


def _coerce_str_tuple(value: object) -> tuple[str, ...]:
    if isinstance(value, Sequence) and not isinstance(value, str | bytes):
        parsed: list[str] = []
        for item in value:
            cleaned = str(item).strip()
            if cleaned:
                parsed.append(cleaned)
        return tuple(parsed)
    return ()


def _coerce_asset_kind(value: object, default: AssetKind = AssetKind.ASR_MODEL) -> AssetKind:
    if value is None:
        return default
    if isinstance(value, AssetKind):
        return value
    return AssetKind(str(value))


def _coerce_install_status(
    value: object,
    default: AssetInstallStatus = AssetInstallStatus.NOT_INSTALLED,
) -> AssetInstallStatus:
    if value is None:
        return default
    if isinstance(value, AssetInstallStatus):
        return value
    return AssetInstallStatus(str(value))


@dataclass(frozen=True, slots=True)
class ManagedAssetSpec:
    """Declarative catalog entry for an on-demand model, binary tool, or component env."""

    asset_id: str
    kind: AssetKind
    display_name: str
    engine: str = ""
    version: str = ""
    license_spdx: str = ""
    size_bytes: int = 0
    official_url: str = ""
    sha256: str = ""
    relative_target: str = ""
    description: str = ""
    default_recommended: bool = False
    hf_repo_id: str = ""
    used_by_apps: tuple[str, ...] = ()
    scene_tags: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "asset_id": self.asset_id,
            "kind": self.kind.value,
            "display_name": self.display_name,
            "engine": self.engine,
            "version": self.version,
            "license_spdx": self.license_spdx,
            "size_bytes": self.size_bytes,
            "official_url": self.official_url,
            "sha256": self.sha256,
            "relative_target": self.relative_target,
            "description": self.description,
            "default_recommended": self.default_recommended,
            "hf_repo_id": self.hf_repo_id,
            "used_by_apps": list(self.used_by_apps),
            "scene_tags": list(self.scene_tags),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> ManagedAssetSpec:
        return cls(
            asset_id=str(payload.get("asset_id", "")),
            kind=_coerce_asset_kind(payload.get("kind"), AssetKind.ASR_MODEL),
            display_name=str(payload.get("display_name", "")),
            engine=str(payload.get("engine", "")),
            version=str(payload.get("version", "")),
            license_spdx=str(payload.get("license_spdx", "")),
            size_bytes=_coerce_int(payload.get("size_bytes"), 0),
            official_url=str(payload.get("official_url", "")),
            sha256=str(payload.get("sha256", "")),
            relative_target=str(payload.get("relative_target", "")),
            description=str(payload.get("description", "")),
            default_recommended=_coerce_bool(payload.get("default_recommended"), False),
            hf_repo_id=str(payload.get("hf_repo_id", "")),
            used_by_apps=_coerce_str_tuple(payload.get("used_by_apps", ())),
            scene_tags=_coerce_str_tuple(payload.get("scene_tags", ())),
        )


@dataclass(frozen=True, slots=True)
class AppBundleSpec:
    """Declarative recommended asset bundle preset registered for a Wield application/module."""

    bundle_id: str
    app_id: str
    display_name: str
    description: str = ""
    asset_ids: tuple[str, ...] = ()
    default_preset: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "bundle_id": self.bundle_id,
            "app_id": self.app_id,
            "display_name": self.display_name,
            "description": self.description,
            "asset_ids": list(self.asset_ids),
            "default_preset": self.default_preset,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> AppBundleSpec:
        return cls(
            bundle_id=str(payload.get("bundle_id", "")),
            app_id=str(payload.get("app_id", "")),
            display_name=str(payload.get("display_name", "")),
            description=str(payload.get("description", "")),
            asset_ids=_coerce_str_tuple(payload.get("asset_ids", ())),
            default_preset=_coerce_bool(payload.get("default_preset"), False),
        )


@dataclass(frozen=True, slots=True)
class HfRepoFileEntry:
    """Single verified file entry inside a Hugging Face model repository tree."""

    path: str
    size_bytes: int = 0
    sha256: str = ""
    lfs: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "lfs": self.lfs,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> HfRepoFileEntry:
        return cls(
            path=str(payload.get("path", "")),
            size_bytes=_coerce_int(payload.get("size_bytes"), 0),
            sha256=str(payload.get("sha256", "")),
            lfs=_coerce_bool(payload.get("lfs"), False),
        )


@dataclass(frozen=True, slots=True)
class HfSearchModelSummary:
    """Normalized summary of a Hugging Face model repository returned by search or lookup."""

    repo_id: str
    author: str = ""
    downloads: int = 0
    likes: int = 0
    license_spdx: str = ""
    last_modified: str = ""
    tags: tuple[str, ...] = ()
    detected_engine: str = ""
    estimated_size_bytes: int = 0
    files: tuple[HfRepoFileEntry, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "repo_id": self.repo_id,
            "author": self.author,
            "downloads": self.downloads,
            "likes": self.likes,
            "license_spdx": self.license_spdx,
            "last_modified": self.last_modified,
            "tags": list(self.tags),
            "detected_engine": self.detected_engine,
            "estimated_size_bytes": self.estimated_size_bytes,
            "files": [entry.to_dict() for entry in self.files],
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> HfSearchModelSummary:
        raw_tags = payload.get("tags", ())
        parsed_tags: list[str] = []
        if isinstance(raw_tags, Sequence) and not isinstance(raw_tags, str | bytes):
            parsed_tags = [str(tag) for tag in raw_tags]

        raw_files = payload.get("files", ())
        parsed_files: list[HfRepoFileEntry] = []
        if isinstance(raw_files, Sequence) and not isinstance(raw_files, str | bytes):
            for item in raw_files:
                if isinstance(item, HfRepoFileEntry):
                    parsed_files.append(item)
                elif isinstance(item, Mapping):
                    parsed_files.append(HfRepoFileEntry.from_dict(item))

        return cls(
            repo_id=str(payload.get("repo_id", "")),
            author=str(payload.get("author", "")),
            downloads=_coerce_int(payload.get("downloads"), 0),
            likes=_coerce_int(payload.get("likes"), 0),
            license_spdx=str(payload.get("license_spdx", "")),
            last_modified=str(payload.get("last_modified", "")),
            tags=tuple(parsed_tags),
            detected_engine=str(payload.get("detected_engine", "")),
            estimated_size_bytes=_coerce_int(payload.get("estimated_size_bytes"), 0),
            files=tuple(parsed_files),
        )


@dataclass(frozen=True, slots=True)
class AssetDownloadProgress:
    """Point-in-time transfer, verification, or installation status for a managed asset."""

    asset_id: str
    status: AssetInstallStatus = AssetInstallStatus.NOT_INSTALLED
    downloaded_bytes: int = 0
    total_bytes: int = 0
    speed_bps: float = 0.0
    message: str = ""
    local_path: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "asset_id": self.asset_id,
            "status": self.status.value,
            "downloaded_bytes": self.downloaded_bytes,
            "total_bytes": self.total_bytes,
            "speed_bps": self.speed_bps,
            "message": self.message,
            "local_path": self.local_path,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> AssetDownloadProgress:
        return cls(
            asset_id=str(payload.get("asset_id", "")),
            status=_coerce_install_status(payload.get("status"), AssetInstallStatus.NOT_INSTALLED),
            downloaded_bytes=_coerce_int(payload.get("downloaded_bytes"), 0),
            total_bytes=_coerce_int(payload.get("total_bytes"), 0),
            speed_bps=_coerce_float(payload.get("speed_bps"), 0.0),
            message=str(payload.get("message", "")),
            local_path=str(payload.get("local_path", "")),
        )


@dataclass(frozen=True, slots=True)
class GgufQuantVariant:
    """Single quantization variant (single file or split shards) inside a Hugging Face GGUF repository."""

    quant_label: str
    files: tuple[HfRepoFileEntry, ...] = ()
    total_size_bytes: int = 0
    recommended: bool = False
    estimated_vram_mib: int = 0
    notes: str = ""

    @property
    def shard_count(self) -> int:
        return len(self.files)

    @property
    def is_split(self) -> bool:
        return len(self.files) > 1

    def to_dict(self) -> dict[str, object]:
        return {
            "quant_label": self.quant_label,
            "files": [entry.to_dict() for entry in self.files],
            "total_size_bytes": self.total_size_bytes,
            "recommended": self.recommended,
            "estimated_vram_mib": self.estimated_vram_mib,
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> GgufQuantVariant:
        raw_files = payload.get("files", ())
        parsed_files: list[HfRepoFileEntry] = []
        if isinstance(raw_files, Sequence) and not isinstance(raw_files, str | bytes):
            for item in raw_files:
                if isinstance(item, HfRepoFileEntry):
                    parsed_files.append(item)
                elif isinstance(item, Mapping):
                    parsed_files.append(HfRepoFileEntry.from_dict(item))
        files_tuple = tuple(parsed_files)
        raw_total = payload.get("total_size_bytes")
        total_size = (
            max(0, _coerce_int(raw_total, 0))
            if raw_total is not None
            else sum(max(0, entry.size_bytes) for entry in files_tuple)
        )
        return cls(
            quant_label=str(payload.get("quant_label", "")).strip(),
            files=files_tuple,
            total_size_bytes=total_size,
            recommended=_coerce_bool(payload.get("recommended"), False),
            estimated_vram_mib=max(0, _coerce_int(payload.get("estimated_vram_mib"), 0)),
            notes=str(payload.get("notes", "")),
        )


@dataclass(frozen=True, slots=True)
class LocalLlmModelRecord:
    """Discovered local GGUF model weight (managed under Wield models dir or read-only external mount)."""

    model_id: str
    display_name: str
    primary_path: str
    shard_paths: tuple[str, ...] = ()
    quant_label: str = ""
    size_bytes: int = 0
    source: str = "managed"
    readonly: bool = False
    mount_id: str = ""
    hf_repo_id: str = ""
    license_spdx: str = ""
    architecture: str = ""
    context_length: int = 0
    parameter_label: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "model_id": self.model_id,
            "display_name": self.display_name,
            "primary_path": self.primary_path,
            "shard_paths": list(self.shard_paths),
            "quant_label": self.quant_label,
            "size_bytes": self.size_bytes,
            "source": self.source,
            "readonly": self.readonly,
            "mount_id": self.mount_id,
            "hf_repo_id": self.hf_repo_id,
            "license_spdx": self.license_spdx,
            "architecture": self.architecture,
            "context_length": self.context_length,
            "parameter_label": self.parameter_label,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> LocalLlmModelRecord:
        return cls(
            model_id=str(payload.get("model_id", "")).strip(),
            display_name=str(payload.get("display_name", "")).strip(),
            primary_path=str(payload.get("primary_path", "")).strip(),
            shard_paths=_coerce_str_tuple(payload.get("shard_paths", ())),
            quant_label=str(payload.get("quant_label", "")).strip(),
            size_bytes=max(0, _coerce_int(payload.get("size_bytes"), 0)),
            source=str(payload.get("source", "managed")).strip() or "managed",
            readonly=_coerce_bool(payload.get("readonly"), False),
            mount_id=str(payload.get("mount_id", "")).strip(),
            hf_repo_id=str(payload.get("hf_repo_id", "")).strip(),
            license_spdx=str(payload.get("license_spdx", "")).strip(),
            architecture=str(payload.get("architecture", "")).strip(),
            context_length=max(0, _coerce_int(payload.get("context_length"), 0)),
            parameter_label=str(payload.get("parameter_label", "")).strip(),
        )


@dataclass(frozen=True, slots=True)
class ExternalModelMount:
    """Zero-copy read-only external local model directory mount (`readonly` is strictly locked to True)."""

    mount_id: str
    path: str
    label: str = ""
    readonly: bool = True
    enabled: bool = True
    discovered_count: int = 0
    total_size_bytes: int = 0

    def __post_init__(self) -> None:
        if self.readonly is not True:
            raise ValueError("ExternalModelMount must always enforce readonly=True (DEC-011)")

    def to_dict(self) -> dict[str, object]:
        return {
            "mount_id": self.mount_id,
            "path": self.path,
            "label": self.label,
            "readonly": self.readonly,
            "enabled": self.enabled,
            "discovered_count": self.discovered_count,
            "total_size_bytes": self.total_size_bytes,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> ExternalModelMount:
        raw_readonly = payload.get("readonly", True)
        if raw_readonly is not True:
            raise ValueError("ExternalModelMount must always enforce readonly=True (DEC-011)")
        return cls(
            mount_id=str(payload.get("mount_id", "")).strip(),
            path=str(payload.get("path", "")).strip(),
            label=str(payload.get("label", "")).strip(),
            readonly=True,
            enabled=_coerce_bool(payload.get("enabled"), True),
            discovered_count=max(0, _coerce_int(payload.get("discovered_count"), 0)),
            total_size_bytes=max(0, _coerce_int(payload.get("total_size_bytes"), 0)),
        )


__all__ = [
    "AppBundleSpec",
    "AssetDownloadProgress",
    "AssetInstallStatus",
    "AssetKind",
    "ExternalModelMount",
    "GgufQuantVariant",
    "HfRepoFileEntry",
    "HfSearchModelSummary",
    "LocalLlmModelRecord",
    "ManagedAssetSpec",
]
