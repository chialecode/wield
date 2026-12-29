"""Frozen event DTOs emitted over L1 gateway SSE (`/internal/events`) and internal buses."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Literal

from wield.sdk.media_types import AsrEngineKind, AsrJobProgress, TranscriptSegment
from wield.sdk.model_types import AssetDownloadProgress

SlotState = Literal["loading", "ready", "busy", "idle", "evicting", "unloaded", "error"]
_VALID_SLOT_STATES: frozenset[str] = frozenset({"loading", "ready", "busy", "idle", "evicting", "unloaded", "error"})


class GatewayEventKind(StrEnum):
    """Canonical SSE event kinds emitted on `GET /internal/events`."""

    ASR_JOB_STARTED = "asr.job.started"
    ASR_JOB_PROGRESS = "asr.job.progress"
    ASR_SEGMENT_READY = "asr.segment.ready"
    ASR_JOB_COMPLETED = "asr.job.completed"
    ASR_JOB_FAILED = "asr.job.failed"
    ASSET_DOWNLOAD_PROGRESS = "asset.download.progress"
    ASSET_DOWNLOAD_COMPLETED = "asset.download.completed"
    ASSET_DOWNLOAD_FAILED = "asset.download.failed"
    VRAM_UPDATED = "vram.updated"
    PRIVACY_LOCK_CHANGED = "privacy.lock_changed"
    VRAM_TELEMETRY = "vram.telemetry"
    SLOT_STATE_CHANGED = "slot.state_changed"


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


def _coerce_engine(value: object) -> AsrEngineKind:
    if isinstance(value, AsrEngineKind):
        return value
    if value is None:
        return AsrEngineKind.SENSEVOICE
    return AsrEngineKind(str(value))


@dataclass(frozen=True, slots=True)
class VramTelemetryEvent:
    """Snapshot of GPU dedicated/shared VRAM utilization and active managed slots."""

    timestamp_utc: str
    dedicated_used_mb: int
    dedicated_total_mb: int
    shared_used_mb: int = 0
    active_slots: tuple[str, ...] = ()
    event_type: str = GatewayEventKind.VRAM_UPDATED
    gpu_util_percent: int | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "timestamp_utc": self.timestamp_utc,
            "dedicated_used_mb": self.dedicated_used_mb,
            "dedicated_total_mb": self.dedicated_total_mb,
            "shared_used_mb": self.shared_used_mb,
            "active_slots": list(self.active_slots),
            "gpu_util_percent": self.gpu_util_percent,
            "event_type": str(self.event_type),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> VramTelemetryEvent:
        raw_slots = payload.get("active_slots", ())
        slots: tuple[str, ...]
        if isinstance(raw_slots, Sequence) and not isinstance(raw_slots, str | bytes):
            slots = tuple(str(slot) for slot in raw_slots)
        else:
            slots = ()
        raw_util = payload.get("gpu_util_percent")
        gpu_util: int | None = None
        if isinstance(raw_util, (int, float)) and not isinstance(raw_util, bool):
            gpu_util = max(0, min(100, int(raw_util)))
        elif isinstance(raw_util, str) and raw_util.strip():
            try:
                gpu_util = max(0, min(100, int(float(raw_util.strip()))))
            except ValueError:
                gpu_util = None
        raw_event_type = payload.get("event_type")
        event_type = str(raw_event_type) if raw_event_type is not None else GatewayEventKind.VRAM_UPDATED
        return cls(
            timestamp_utc=str(payload.get("timestamp_utc", "")),
            dedicated_used_mb=_coerce_int(payload.get("dedicated_used_mb"), 0),
            dedicated_total_mb=_coerce_int(payload.get("dedicated_total_mb"), 0),
            shared_used_mb=_coerce_int(payload.get("shared_used_mb"), 0),
            active_slots=slots,
            event_type=event_type,
            gpu_util_percent=gpu_util,
        )


@dataclass(frozen=True, slots=True)
class PrivacyLockChangedEvent:
    """Broadcast when the global offline privacy lock transitions state."""

    timestamp_utc: str
    enabled: bool
    reason: str = ""
    event_type: str = GatewayEventKind.PRIVACY_LOCK_CHANGED

    def to_dict(self) -> dict[str, object]:
        return {
            "timestamp_utc": self.timestamp_utc,
            "enabled": self.enabled,
            "reason": self.reason,
            "event_type": str(self.event_type),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> PrivacyLockChangedEvent:
        raw_event_type = payload.get("event_type")
        event_type = str(raw_event_type) if raw_event_type is not None else GatewayEventKind.PRIVACY_LOCK_CHANGED
        return cls(
            timestamp_utc=str(payload.get("timestamp_utc", "")),
            enabled=bool(payload.get("enabled", False)),
            reason=str(payload.get("reason", "")),
            event_type=event_type,
        )


@dataclass(frozen=True, slots=True)
class SlotStateChangedEvent:
    """Broadcast when a managed local compute slot changes lifecycle state."""

    timestamp_utc: str
    slot_id: str
    capability: str
    state: SlotState
    active_leases: int = 0
    event_type: str = GatewayEventKind.SLOT_STATE_CHANGED

    def to_dict(self) -> dict[str, object]:
        return {
            "timestamp_utc": self.timestamp_utc,
            "slot_id": self.slot_id,
            "capability": self.capability,
            "state": self.state,
            "active_leases": self.active_leases,
            "event_type": str(self.event_type),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> SlotStateChangedEvent:
        raw_state = str(payload.get("state", "unloaded"))
        state: SlotState
        if raw_state == "loading":
            state = "loading"
        elif raw_state == "ready":
            state = "ready"
        elif raw_state == "busy":
            state = "busy"
        elif raw_state == "idle":
            state = "idle"
        elif raw_state == "evicting":
            state = "evicting"
        elif raw_state == "error":
            state = "error"
        else:
            state = "unloaded"
        raw_event_type = payload.get("event_type")
        event_type = str(raw_event_type) if raw_event_type is not None else GatewayEventKind.SLOT_STATE_CHANGED
        return cls(
            timestamp_utc=str(payload.get("timestamp_utc", "")),
            slot_id=str(payload.get("slot_id", "")),
            capability=str(payload.get("capability", "")),
            state=state,
            active_leases=_coerce_int(payload.get("active_leases"), 0),
            event_type=event_type,
        )


@dataclass(frozen=True, slots=True)
class AsrJobStartedEvent:
    """Broadcast when an offline ASR job starts processing on an L1 worker slot."""

    timestamp_utc: str
    job_id: str
    media_path: str
    language: str = "zh"
    engine: AsrEngineKind = AsrEngineKind.SENSEVOICE
    model_id: str = ""
    total_ms: int = 0
    event_type: str = GatewayEventKind.ASR_JOB_STARTED

    def to_dict(self) -> dict[str, object]:
        return {
            "timestamp_utc": self.timestamp_utc,
            "job_id": self.job_id,
            "media_path": self.media_path,
            "language": self.language,
            "engine": self.engine.value,
            "model_id": self.model_id,
            "total_ms": self.total_ms,
            "event_type": str(self.event_type),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> AsrJobStartedEvent:
        raw_event_type = payload.get("event_type")
        event_type = str(raw_event_type) if raw_event_type is not None else GatewayEventKind.ASR_JOB_STARTED
        return cls(
            timestamp_utc=str(payload.get("timestamp_utc", "")),
            job_id=str(payload.get("job_id", "")),
            media_path=str(payload.get("media_path", "")),
            language=str(payload.get("language", "zh")),
            engine=_coerce_engine(payload.get("engine")),
            model_id=str(payload.get("model_id", "")),
            total_ms=_coerce_int(payload.get("total_ms"), 0),
            event_type=event_type,
        )


@dataclass(frozen=True, slots=True)
class AsrJobProgressEvent:
    """Broadcast throttled offline ASR progress updates (model load, silent stretches, stream ratio)."""

    timestamp_utc: str
    job_id: str
    progress_ratio: float = 0.0
    processed_ms: int = 0
    total_ms: int = 0
    status: str = ""
    event_type: str = GatewayEventKind.ASR_JOB_PROGRESS

    def to_dict(self) -> dict[str, object]:
        return {
            "timestamp_utc": self.timestamp_utc,
            "job_id": self.job_id,
            "progress_ratio": self.progress_ratio,
            "processed_ms": self.processed_ms,
            "total_ms": self.total_ms,
            "status": self.status,
            "event_type": str(self.event_type),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> AsrJobProgressEvent:
        raw_event_type = payload.get("event_type")
        event_type = str(raw_event_type) if raw_event_type is not None else GatewayEventKind.ASR_JOB_PROGRESS
        return cls(
            timestamp_utc=str(payload.get("timestamp_utc", "")),
            job_id=str(payload.get("job_id", "")),
            progress_ratio=_coerce_float(payload.get("progress_ratio"), 0.0),
            processed_ms=_coerce_int(payload.get("processed_ms"), 0),
            total_ms=_coerce_int(payload.get("total_ms"), 0),
            status=str(payload.get("status", "")),
            event_type=event_type,
        )


@dataclass(frozen=True, slots=True)
class AsrSegmentReadyEvent:
    """Broadcast whenever a completed VAD speech segment has been transcribed."""

    timestamp_utc: str
    job_id: str
    segment: TranscriptSegment
    progress_ratio: float = 0.0
    processed_ms: int = 0
    total_ms: int = 0
    event_type: str = GatewayEventKind.ASR_SEGMENT_READY

    def to_dict(self) -> dict[str, object]:
        return {
            "timestamp_utc": self.timestamp_utc,
            "job_id": self.job_id,
            "segment": self.segment.to_dict(),
            "progress_ratio": self.progress_ratio,
            "processed_ms": self.processed_ms,
            "total_ms": self.total_ms,
            "event_type": str(self.event_type),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> AsrSegmentReadyEvent:
        raw_segment = payload.get("segment")
        if isinstance(raw_segment, TranscriptSegment):
            segment = raw_segment
        elif isinstance(raw_segment, Mapping):
            segment = TranscriptSegment.from_dict(raw_segment)
        else:
            segment = TranscriptSegment(index=0, start_ms=0, end_ms=0, text="")
        raw_event_type = payload.get("event_type")
        event_type = str(raw_event_type) if raw_event_type is not None else GatewayEventKind.ASR_SEGMENT_READY
        return cls(
            timestamp_utc=str(payload.get("timestamp_utc", "")),
            job_id=str(payload.get("job_id", "")),
            segment=segment,
            progress_ratio=_coerce_float(payload.get("progress_ratio"), 0.0),
            processed_ms=_coerce_int(payload.get("processed_ms"), 0),
            total_ms=_coerce_int(payload.get("total_ms"), 0),
            event_type=event_type,
        )


@dataclass(frozen=True, slots=True)
class AsrJobCompletedEvent:
    """Broadcast when an offline ASR job finishes all segments cleanly."""

    timestamp_utc: str
    job_id: str
    media_key: str = ""
    segment_count: int = 0
    duration_ms: int = 0
    engine: AsrEngineKind = AsrEngineKind.SENSEVOICE
    model_id: str = ""
    event_type: str = GatewayEventKind.ASR_JOB_COMPLETED

    def to_dict(self) -> dict[str, object]:
        return {
            "timestamp_utc": self.timestamp_utc,
            "job_id": self.job_id,
            "media_key": self.media_key,
            "segment_count": self.segment_count,
            "duration_ms": self.duration_ms,
            "engine": self.engine.value,
            "model_id": self.model_id,
            "event_type": str(self.event_type),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> AsrJobCompletedEvent:
        raw_event_type = payload.get("event_type")
        event_type = str(raw_event_type) if raw_event_type is not None else GatewayEventKind.ASR_JOB_COMPLETED
        return cls(
            timestamp_utc=str(payload.get("timestamp_utc", "")),
            job_id=str(payload.get("job_id", "")),
            media_key=str(payload.get("media_key", "")),
            segment_count=_coerce_int(payload.get("segment_count"), 0),
            duration_ms=_coerce_int(payload.get("duration_ms"), 0),
            engine=_coerce_engine(payload.get("engine")),
            model_id=str(payload.get("model_id", "")),
            event_type=event_type,
        )


@dataclass(frozen=True, slots=True)
class AsrJobFailedEvent:
    """Broadcast when an offline ASR job fails or is cancelled."""

    timestamp_utc: str
    job_id: str
    error_message: str
    cancelled: bool = False
    event_type: str = GatewayEventKind.ASR_JOB_FAILED

    def to_dict(self) -> dict[str, object]:
        return {
            "timestamp_utc": self.timestamp_utc,
            "job_id": self.job_id,
            "error_message": self.error_message,
            "cancelled": self.cancelled,
            "event_type": str(self.event_type),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> AsrJobFailedEvent:
        raw_event_type = payload.get("event_type")
        event_type = str(raw_event_type) if raw_event_type is not None else GatewayEventKind.ASR_JOB_FAILED
        return cls(
            timestamp_utc=str(payload.get("timestamp_utc", "")),
            job_id=str(payload.get("job_id", "")),
            error_message=str(payload.get("error_message", "")),
            cancelled=bool(payload.get("cancelled", False)),
            event_type=event_type,
        )


@dataclass(frozen=True, slots=True)
class AssetDownloadProgressEvent:
    """Broadcast while downloading, verifying, or installing a managed asset."""

    timestamp_utc: str
    progress: AssetDownloadProgress
    event_type: str = GatewayEventKind.ASSET_DOWNLOAD_PROGRESS

    def to_dict(self) -> dict[str, object]:
        return {
            "timestamp_utc": self.timestamp_utc,
            "progress": self.progress.to_dict(),
            "event_type": str(self.event_type),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> AssetDownloadProgressEvent:
        raw_progress = payload.get("progress")
        if isinstance(raw_progress, AssetDownloadProgress):
            progress = raw_progress
        elif isinstance(raw_progress, Mapping):
            progress = AssetDownloadProgress.from_dict(raw_progress)
        else:
            progress = AssetDownloadProgress(asset_id="")
        raw_event_type = payload.get("event_type")
        event_type = str(raw_event_type) if raw_event_type is not None else GatewayEventKind.ASSET_DOWNLOAD_PROGRESS
        return cls(
            timestamp_utc=str(payload.get("timestamp_utc", "")),
            progress=progress,
            event_type=event_type,
        )


@dataclass(frozen=True, slots=True)
class AssetDownloadCompletedEvent:
    """Broadcast when a managed asset download and SHA-256 verification succeed."""

    timestamp_utc: str
    asset_id: str
    local_path: str = ""
    sha256: str = ""
    size_bytes: int = 0
    event_type: str = GatewayEventKind.ASSET_DOWNLOAD_COMPLETED

    def to_dict(self) -> dict[str, object]:
        return {
            "timestamp_utc": self.timestamp_utc,
            "asset_id": self.asset_id,
            "local_path": self.local_path,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "event_type": str(self.event_type),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> AssetDownloadCompletedEvent:
        raw_event_type = payload.get("event_type")
        event_type = str(raw_event_type) if raw_event_type is not None else GatewayEventKind.ASSET_DOWNLOAD_COMPLETED
        return cls(
            timestamp_utc=str(payload.get("timestamp_utc", "")),
            asset_id=str(payload.get("asset_id", "")),
            local_path=str(payload.get("local_path", "")),
            sha256=str(payload.get("sha256", "")),
            size_bytes=_coerce_int(payload.get("size_bytes"), 0),
            event_type=event_type,
        )


@dataclass(frozen=True, slots=True)
class AssetDownloadFailedEvent:
    """Broadcast when a managed asset download fails verification, network, or cancellation."""

    timestamp_utc: str
    asset_id: str
    error_message: str
    cancelled: bool = False
    event_type: str = GatewayEventKind.ASSET_DOWNLOAD_FAILED

    def to_dict(self) -> dict[str, object]:
        return {
            "timestamp_utc": self.timestamp_utc,
            "asset_id": self.asset_id,
            "error_message": self.error_message,
            "cancelled": self.cancelled,
            "event_type": str(self.event_type),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> AssetDownloadFailedEvent:
        raw_event_type = payload.get("event_type")
        event_type = str(raw_event_type) if raw_event_type is not None else GatewayEventKind.ASSET_DOWNLOAD_FAILED
        return cls(
            timestamp_utc=str(payload.get("timestamp_utc", "")),
            asset_id=str(payload.get("asset_id", "")),
            error_message=str(payload.get("error_message", "")),
            cancelled=bool(payload.get("cancelled", False)),
            event_type=event_type,
        )


GatewayEventPayload = (
    VramTelemetryEvent
    | PrivacyLockChangedEvent
    | SlotStateChangedEvent
    | AsrJobStartedEvent
    | AsrJobProgressEvent
    | AsrSegmentReadyEvent
    | AsrJobCompletedEvent
    | AsrJobFailedEvent
    | AssetDownloadProgressEvent
    | AssetDownloadCompletedEvent
    | AssetDownloadFailedEvent
    | AsrJobProgress
    | AssetDownloadProgress
    | Mapping[str, object]
)


def _decode_event_payload(event_type: str, raw_payload: object) -> GatewayEventPayload:
    if isinstance(
        raw_payload,
        VramTelemetryEvent
        | PrivacyLockChangedEvent
        | SlotStateChangedEvent
        | AsrJobStartedEvent
        | AsrJobProgressEvent
        | AsrSegmentReadyEvent
        | AsrJobCompletedEvent
        | AsrJobFailedEvent
        | AssetDownloadProgressEvent
        | AssetDownloadCompletedEvent
        | AssetDownloadFailedEvent
        | AsrJobProgress
        | AssetDownloadProgress,
    ):
        return raw_payload
    if not isinstance(raw_payload, Mapping):
        return MappingProxyType({})

    if event_type in {GatewayEventKind.VRAM_UPDATED, GatewayEventKind.VRAM_TELEMETRY} and (
        "dedicated_total_mb" in raw_payload
    ):
        return VramTelemetryEvent.from_dict(raw_payload)
    if event_type in {GatewayEventKind.PRIVACY_LOCK_CHANGED, "privacy_lock.changed"} and "enabled" in raw_payload:
        return PrivacyLockChangedEvent.from_dict(raw_payload)
    if event_type == GatewayEventKind.SLOT_STATE_CHANGED and (
        "slot_id" in raw_payload and str(raw_payload.get("state", "")) in _VALID_SLOT_STATES
    ):
        return SlotStateChangedEvent.from_dict(raw_payload)
    if event_type == GatewayEventKind.ASR_JOB_STARTED and "job_id" in raw_payload and "media_path" in raw_payload:
        return AsrJobStartedEvent.from_dict(raw_payload)
    if event_type == GatewayEventKind.ASR_JOB_PROGRESS and "job_id" in raw_payload:
        return AsrJobProgressEvent.from_dict(raw_payload)
    if event_type == GatewayEventKind.ASR_SEGMENT_READY and "job_id" in raw_payload and "segment" in raw_payload:
        return AsrSegmentReadyEvent.from_dict(raw_payload)
    if event_type == GatewayEventKind.ASR_JOB_COMPLETED and "job_id" in raw_payload:
        return AsrJobCompletedEvent.from_dict(raw_payload)
    if event_type == GatewayEventKind.ASR_JOB_FAILED and "job_id" in raw_payload and "error_message" in raw_payload:
        return AsrJobFailedEvent.from_dict(raw_payload)
    if event_type == GatewayEventKind.ASSET_DOWNLOAD_PROGRESS and "progress" in raw_payload:
        return AssetDownloadProgressEvent.from_dict(raw_payload)
    if event_type == GatewayEventKind.ASSET_DOWNLOAD_COMPLETED and "asset_id" in raw_payload:
        return AssetDownloadCompletedEvent.from_dict(raw_payload)
    if (
        event_type == GatewayEventKind.ASSET_DOWNLOAD_FAILED
        and "asset_id" in raw_payload
        and "error_message" in raw_payload
    ):
        return AssetDownloadFailedEvent.from_dict(raw_payload)
    return MappingProxyType(dict(raw_payload))


@dataclass(frozen=True, slots=True)
class GatewayEvent:
    """Envelope carried on the L1 SSE event stream (`GET /internal/events`)."""

    event_type: str
    timestamp_utc: str
    sequence: int
    channel: str = "wield-sandbox"
    payload: GatewayEventPayload = MappingProxyType({})

    def to_dict(self) -> dict[str, object]:
        payload_dict: dict[str, object]
        if isinstance(self.payload, Mapping):
            payload_dict = dict(self.payload)
        else:
            payload_dict = self.payload.to_dict()
        return {
            "event_type": str(self.event_type),
            "timestamp_utc": self.timestamp_utc,
            "sequence": self.sequence,
            "channel": self.channel,
            "payload": payload_dict,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> GatewayEvent:
        event_type = str(payload.get("event_type", ""))
        return cls(
            event_type=event_type,
            timestamp_utc=str(payload.get("timestamp_utc", "")),
            sequence=_coerce_int(payload.get("sequence"), 0),
            channel=str(payload.get("channel", "wield-sandbox")),
            payload=_decode_event_payload(event_type, payload.get("payload")),
        )
