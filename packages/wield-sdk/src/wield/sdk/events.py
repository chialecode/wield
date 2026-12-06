"""Frozen event DTOs emitted over L1 gateway SSE (`/internal/events`) and internal buses."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

SlotState = Literal["loading", "ready", "busy", "idle", "evicting", "unloaded", "error"]


@dataclass(frozen=True, slots=True)
class VramTelemetryEvent:
    """Snapshot of GPU dedicated/shared VRAM utilization and active managed slots."""

    timestamp_utc: str
    dedicated_used_mb: int
    dedicated_total_mb: int
    shared_used_mb: int = 0
    active_slots: tuple[str, ...] = ()
    event_type: Literal["vram.telemetry"] = "vram.telemetry"


@dataclass(frozen=True, slots=True)
class PrivacyLockChangedEvent:
    """Broadcast when the global offline privacy lock transitions state."""

    timestamp_utc: str
    enabled: bool
    reason: str = ""
    event_type: Literal["privacy_lock.changed"] = "privacy_lock.changed"


@dataclass(frozen=True, slots=True)
class SlotStateChangedEvent:
    """Broadcast when a managed local compute slot changes lifecycle state."""

    timestamp_utc: str
    slot_id: str
    capability: str
    state: SlotState
    active_leases: int = 0
    event_type: Literal["slot.state_changed"] = "slot.state_changed"


GatewayEventPayload = VramTelemetryEvent | PrivacyLockChangedEvent | SlotStateChangedEvent | Mapping[str, object]


@dataclass(frozen=True, slots=True)
class GatewayEvent:
    """Envelope carried on the L1 SSE event stream (`GET /internal/events`)."""

    event_type: str
    timestamp_utc: str
    sequence: int
    channel: str = "wield-dev"
    payload: GatewayEventPayload = MappingProxyType({})
