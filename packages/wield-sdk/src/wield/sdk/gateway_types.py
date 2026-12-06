"""Zero-dependency L1 gateway contract types, semantic capability slots, and discovery DTOs."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

DEFAULT_GATEWAY_HOST = "127.0.0.1"
DEFAULT_GATEWAY_PORT = 11480
GATEWAY_HEALTH_PATH = "/healthz"
GATEWAY_EVENTS_PATH = "/internal/events"

HealthStatus = Literal["ok", "degraded"]
LaunchOrigin = Literal["core", "standalone", "cli"]


class CapabilitySlot(StrEnum):
    """Semantic capability slots routed by the L1 local AI gateway."""

    CHAT_PRIMARY = "slot:chat-primary"
    FAST_TRANSLATE = "slot:fast-translate"
    VISION_OCR = "slot:vision-ocr"
    ASR_BATCH = "slot:asr-batch"
    ASR_REALTIME = "slot:asr-realtime"
    EMBEDDING = "slot:embedding"
    RERANK = "slot:rerank"


class RoutingPolicy(StrEnum):
    """Hybrid local/cloud routing policies enforced by the L1 gateway."""

    LOCAL_ONLY = "local_only"
    LOCAL_FIRST = "local_first"
    CLOUD_FIRST = "cloud_first"
    CLOUD_ONLY = "cloud_only"


class SlotResidency(StrEnum):
    """VRAM residency classes managed by the cross-modal VRAM arbitrator."""

    PINNED = "pinned"
    JIT_TTL = "jit_ttl"
    MANUAL = "manual"


@dataclass(frozen=True, slots=True)
class GatewayHealth:
    """Standardized response contract for `GET /healthz`."""

    status: HealthStatus
    version: str
    channel: str
    privacy_lock: bool
    pid: int
    instance_id: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "version": self.version,
            "channel": self.channel,
            "privacy_lock": self.privacy_lock,
            "pid": self.pid,
            "instance_id": self.instance_id,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> GatewayHealth:
        raw_status = str(payload.get("status", "degraded"))
        status: HealthStatus = "ok" if raw_status == "ok" else "degraded"
        raw_pid = payload.get("pid", 0)
        pid = int(raw_pid) if isinstance(raw_pid, int | str) else 0
        return cls(
            status=status,
            version=str(payload.get("version", "")),
            channel=str(payload.get("channel", "")),
            privacy_lock=bool(payload.get("privacy_lock", False)),
            pid=pid,
            instance_id=str(payload.get("instance_id", "")),
        )


@dataclass(frozen=True, slots=True)
class GatewayDiscovery:
    """Atomic runtime discovery payload written to `run/gateway.json`."""

    host: str = DEFAULT_GATEWAY_HOST
    port: int = DEFAULT_GATEWAY_PORT
    pid: int = 0
    create_time: float = 0.0
    instance_id: str = ""
    channel: str = "wield-dev"
    launched_by: LaunchOrigin = "core"

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def to_dict(self) -> dict[str, object]:
        return {
            "host": self.host,
            "port": self.port,
            "pid": self.pid,
            "create_time": self.create_time,
            "instance_id": self.instance_id,
            "channel": self.channel,
            "launched_by": self.launched_by,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> GatewayDiscovery:
        raw_origin = str(payload.get("launched_by", "core"))
        launched_by: LaunchOrigin
        if raw_origin == "standalone":
            launched_by = "standalone"
        elif raw_origin == "cli":
            launched_by = "cli"
        else:
            launched_by = "core"
        raw_port = payload.get("port", DEFAULT_GATEWAY_PORT)
        raw_pid = payload.get("pid", 0)
        raw_ctime = payload.get("create_time", 0.0)
        return cls(
            host=str(payload.get("host", DEFAULT_GATEWAY_HOST)),
            port=int(raw_port) if isinstance(raw_port, int | str) else DEFAULT_GATEWAY_PORT,
            pid=int(raw_pid) if isinstance(raw_pid, int | str) else 0,
            create_time=float(raw_ctime) if isinstance(raw_ctime, int | float | str) else 0.0,
            instance_id=str(payload.get("instance_id", "")),
            channel=str(payload.get("channel", "wield-dev")),
            launched_by=launched_by,
        )
