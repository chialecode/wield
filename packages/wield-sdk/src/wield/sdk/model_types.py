"""Zero-dependency frozen contracts for Model Hub & managed component asset downloads."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum


class AssetKind(StrEnum):
    """Category of an on-demand managed runtime asset in Model Hub."""

    ASR_MODEL = "asr_model"
    VAD_MODEL = "vad_model"
    BINARY_TOOL = "binary_tool"
    COMPONENT_ENV = "component_env"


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
