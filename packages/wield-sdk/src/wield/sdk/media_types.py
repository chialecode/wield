"""Zero-dependency frozen contracts for Subtitle Studio media indexing, ASR, and playback."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum


class TranscriptStatus(StrEnum):
    """Lifecycle status of an offline transcription record or ASR job."""

    UNTRANSCRIBED = "untranscribed"
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class AsrEngineKind(StrEnum):
    """Supported offline ASR engine backends hosted in isolated L1 worker slots."""

    SENSEVOICE = "sensevoice"
    PARAFORMER = "paraformer"
    FIRERED_ASR2_CTC = "firered_asr2_ctc"
    FIRERED_ASR2_AED = "firered_asr2_aed"
    FUNASR_NANO = "funasr_nano"
    QWEN3_ASR = "qwen3_asr"
    QWEN3_ASR_TORCH = "qwen3_asr_torch"
    WHISPER = "whisper"
    WHISPER_TORCH = "whisper_torch"
    TRANSDUCER = "transducer"
    COHERE_TRANSCRIBE = "cohere_transcribe"


class PlaybackState(StrEnum):
    """Normalized playback state emitted by a MediaPlayerBackend implementation."""

    IDLE = "idle"
    LOADING = "loading"
    PLAYING = "playing"
    PAUSED = "paused"
    ENDED = "ended"
    ERROR = "error"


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


def _coerce_optional_int(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        return int(value)
    return None


def _coerce_float(value: object, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        return float(value)
    return default


def _coerce_optional_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        return float(value)
    return None


def _coerce_optional_str(value: object) -> str | None:
    if value is None:
        return None
    return str(value)


def _coerce_bool(value: object, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return bool(value)


def _coerce_transcript_status(
    value: object,
    default: TranscriptStatus = TranscriptStatus.UNTRANSCRIBED,
) -> TranscriptStatus:
    if value is None:
        return default
    if isinstance(value, TranscriptStatus):
        return value
    return TranscriptStatus(str(value))


def _coerce_asr_engine(
    value: object,
    default: AsrEngineKind = AsrEngineKind.SENSEVOICE,
) -> AsrEngineKind:
    if value is None:
        return default
    if isinstance(value, AsrEngineKind):
        return value
    return AsrEngineKind(str(value))


def _coerce_playback_state(
    value: object,
    default: PlaybackState = PlaybackState.IDLE,
) -> PlaybackState:
    if value is None:
        return default
    if isinstance(value, PlaybackState):
        return value
    return PlaybackState(str(value))


@dataclass(frozen=True, slots=True)
class MediaFileEntry:
    """Indexed local audio/video file metadata stored in `workspace.db`."""

    media_key: str
    display_name: str
    rel_path: str
    ext: str
    size_bytes: int = 0
    mtime_ns: int = 0
    duration_ms: int | None = None
    transcript_status: TranscriptStatus = TranscriptStatus.UNTRANSCRIBED
    segment_count: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "media_key": self.media_key,
            "display_name": self.display_name,
            "rel_path": self.rel_path,
            "ext": self.ext,
            "size_bytes": self.size_bytes,
            "mtime_ns": self.mtime_ns,
            "duration_ms": self.duration_ms,
            "transcript_status": self.transcript_status.value,
            "segment_count": self.segment_count,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> MediaFileEntry:
        return cls(
            media_key=str(payload.get("media_key", "")),
            display_name=str(payload.get("display_name", "")),
            rel_path=str(payload.get("rel_path", "")),
            ext=str(payload.get("ext", "")),
            size_bytes=_coerce_int(payload.get("size_bytes"), 0),
            mtime_ns=_coerce_int(payload.get("mtime_ns"), 0),
            duration_ms=_coerce_optional_int(payload.get("duration_ms")),
            transcript_status=_coerce_transcript_status(
                payload.get("transcript_status"),
                TranscriptStatus.UNTRANSCRIBED,
            ),
            segment_count=_coerce_int(payload.get("segment_count"), 0),
        )


@dataclass(frozen=True, slots=True)
class MediaProbeInfo:
    """Normalized media stream metadata extracted by `ffprobe`."""

    duration_ms: int = 0
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    video_codec: str | None = None
    audio_codec: str | None = None
    sample_rate: int | None = None
    channels: int | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "duration_ms": self.duration_ms,
            "width": self.width,
            "height": self.height,
            "fps": self.fps,
            "video_codec": self.video_codec,
            "audio_codec": self.audio_codec,
            "sample_rate": self.sample_rate,
            "channels": self.channels,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> MediaProbeInfo:
        return cls(
            duration_ms=_coerce_int(payload.get("duration_ms"), 0),
            width=_coerce_optional_int(payload.get("width")),
            height=_coerce_optional_int(payload.get("height")),
            fps=_coerce_optional_float(payload.get("fps")),
            video_codec=_coerce_optional_str(payload.get("video_codec")),
            audio_codec=_coerce_optional_str(payload.get("audio_codec")),
            sample_rate=_coerce_optional_int(payload.get("sample_rate")),
            channels=_coerce_optional_int(payload.get("channels")),
        )


@dataclass(frozen=True, slots=True)
class TranscriptToken:
    """Single word or character-level timestamped ASR token."""

    text: str
    start_ms: int
    end_ms: int

    def to_dict(self) -> dict[str, object]:
        return {
            "text": self.text,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> TranscriptToken:
        return cls(
            text=str(payload.get("text", "")),
            start_ms=_coerce_int(payload.get("start_ms"), 0),
            end_ms=_coerce_int(payload.get("end_ms"), 0),
        )


@dataclass(frozen=True, slots=True)
class TranscriptSegment:
    """Single timestamped subtitle/transcript segment with optional token timings and bilingual translation."""

    index: int
    start_ms: int
    end_ms: int
    text: str
    confidence: float | None = None
    tokens: tuple[TranscriptToken, ...] = ()
    translated_text: str = ""
    language: str = ""
    polished_text: str = ""

    @property
    def effective_source_text(self) -> str:
        """Return polished source text when present, otherwise raw ASR `text`."""
        return self.polished_text if self.polished_text.strip() else self.text

    @property
    def has_polish(self) -> bool:
        """Return True when this segment carries non-empty AI-polished source text."""
        return bool(self.polished_text.strip())

    @property
    def has_translation(self) -> bool:
        """Return True when this segment carries non-empty translated text."""
        return bool(self.translated_text.strip())

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "index": self.index,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "text": self.text,
            "confidence": self.confidence,
            "tokens": [token.to_dict() for token in self.tokens],
        }
        if self.polished_text:
            payload["polished_text"] = self.polished_text
        if self.translated_text:
            payload["translated_text"] = self.translated_text
        if self.language:
            payload["language"] = self.language
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> TranscriptSegment:
        raw_tokens = payload.get("tokens", ())
        parsed_tokens: list[TranscriptToken] = []
        if isinstance(raw_tokens, Sequence) and not isinstance(raw_tokens, str | bytes):
            for item in raw_tokens:
                if isinstance(item, TranscriptToken):
                    parsed_tokens.append(item)
                elif isinstance(item, Mapping):
                    parsed_tokens.append(TranscriptToken.from_dict(item))
        raw_translated = payload.get("translated_text")
        raw_language = payload.get("language")
        raw_polished = payload.get("polished_text")
        return cls(
            index=_coerce_int(payload.get("index"), 0),
            start_ms=_coerce_int(payload.get("start_ms"), 0),
            end_ms=_coerce_int(payload.get("end_ms"), 0),
            text=str(payload.get("text", "")),
            confidence=_coerce_optional_float(payload.get("confidence")),
            tokens=tuple(parsed_tokens),
            translated_text="" if raw_translated is None else str(raw_translated),
            language="" if raw_language is None else str(raw_language),
            polished_text="" if raw_polished is None else str(raw_polished),
        )


@dataclass(frozen=True, slots=True)
class TranscriptDocument:
    """Complete persisted transcript for an indexed local media file."""

    media_key: str
    language: str = "zh"
    engine: AsrEngineKind = AsrEngineKind.SENSEVOICE
    model_id: str = ""
    duration_ms: int = 0
    segments: tuple[TranscriptSegment, ...] = ()
    created_at: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "media_key": self.media_key,
            "language": self.language,
            "engine": self.engine.value,
            "model_id": self.model_id,
            "duration_ms": self.duration_ms,
            "segments": [segment.to_dict() for segment in self.segments],
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> TranscriptDocument:
        raw_segments = payload.get("segments", ())
        parsed_segments: list[TranscriptSegment] = []
        if isinstance(raw_segments, Sequence) and not isinstance(raw_segments, str | bytes):
            for item in raw_segments:
                if isinstance(item, TranscriptSegment):
                    parsed_segments.append(item)
                elif isinstance(item, Mapping):
                    parsed_segments.append(TranscriptSegment.from_dict(item))
        return cls(
            media_key=str(payload.get("media_key", "")),
            language=str(payload.get("language", "zh")),
            engine=_coerce_asr_engine(payload.get("engine"), AsrEngineKind.SENSEVOICE),
            model_id=str(payload.get("model_id", "")),
            duration_ms=_coerce_int(payload.get("duration_ms"), 0),
            segments=tuple(parsed_segments),
            created_at=str(payload.get("created_at", "")),
        )


@dataclass(frozen=True, slots=True)
class SubtitleSearchHit:
    """Cross-file FTS5 subtitle search match pointing to a jumpable timestamp."""

    media_key: str
    display_name: str
    segment_index: int
    start_ms: int
    end_ms: int
    text: str
    polished_text: str = ""
    translated_text: str = ""

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "media_key": self.media_key,
            "display_name": self.display_name,
            "segment_index": self.segment_index,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "text": self.text,
        }
        if self.polished_text:
            payload["polished_text"] = self.polished_text
        if self.translated_text:
            payload["translated_text"] = self.translated_text
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> SubtitleSearchHit:
        raw_polished = payload.get("polished_text")
        raw_translated = payload.get("translated_text")
        return cls(
            media_key=str(payload.get("media_key", "")),
            display_name=str(payload.get("display_name", "")),
            segment_index=_coerce_int(payload.get("segment_index"), 0),
            start_ms=_coerce_int(payload.get("start_ms"), 0),
            end_ms=_coerce_int(payload.get("end_ms"), 0),
            text=str(payload.get("text", "")),
            polished_text="" if raw_polished is None else str(raw_polished),
            translated_text="" if raw_translated is None else str(raw_translated),
        )


@dataclass(frozen=True, slots=True)
class AsrJobRequest:
    """Offline ASR transcription job request dispatched to L1 gateway."""

    job_id: str
    media_path: str
    language: str = "zh"
    engine: AsrEngineKind = AsrEngineKind.SENSEVOICE
    model_id: str = ""
    vad_enabled: bool = True
    use_forced_aligner: bool = True
    aligner_model_id: str = ""
    prompt: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "job_id": self.job_id,
            "media_path": self.media_path,
            "language": self.language,
            "engine": self.engine.value,
            "model_id": self.model_id,
            "vad_enabled": self.vad_enabled,
            "use_forced_aligner": self.use_forced_aligner,
            "aligner_model_id": self.aligner_model_id,
            "prompt": self.prompt,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> AsrJobRequest:
        raw_aligner_id = payload.get("aligner_model_id")
        raw_prompt = payload.get("prompt")
        return cls(
            job_id=str(payload.get("job_id", "")),
            media_path=str(payload.get("media_path", "")),
            language=str(payload.get("language", "zh")),
            engine=_coerce_asr_engine(payload.get("engine"), AsrEngineKind.SENSEVOICE),
            model_id=str(payload.get("model_id", "")),
            vad_enabled=_coerce_bool(payload.get("vad_enabled"), True),
            use_forced_aligner=_coerce_bool(payload.get("use_forced_aligner"), True),
            aligner_model_id="" if raw_aligner_id is None else str(raw_aligner_id),
            prompt="" if raw_prompt is None else str(raw_prompt),
        )


@dataclass(frozen=True, slots=True)
class AsrJobProgress:
    """Incremental progress snapshot for an active or completed ASR job."""

    job_id: str
    status: TranscriptStatus = TranscriptStatus.QUEUED
    progress_ratio: float = 0.0
    processed_ms: int = 0
    total_ms: int = 0
    latest_segment: TranscriptSegment | None = None
    error_message: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "job_id": self.job_id,
            "status": self.status.value,
            "progress_ratio": self.progress_ratio,
            "processed_ms": self.processed_ms,
            "total_ms": self.total_ms,
            "latest_segment": self.latest_segment.to_dict() if self.latest_segment is not None else None,
            "error_message": self.error_message,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> AsrJobProgress:
        raw_latest = payload.get("latest_segment")
        latest_segment: TranscriptSegment | None = None
        if isinstance(raw_latest, TranscriptSegment):
            latest_segment = raw_latest
        elif isinstance(raw_latest, Mapping):
            latest_segment = TranscriptSegment.from_dict(raw_latest)
        return cls(
            job_id=str(payload.get("job_id", "")),
            status=_coerce_transcript_status(payload.get("status"), TranscriptStatus.QUEUED),
            progress_ratio=_coerce_float(payload.get("progress_ratio"), 0.0),
            processed_ms=_coerce_int(payload.get("processed_ms"), 0),
            total_ms=_coerce_int(payload.get("total_ms"), 0),
            latest_segment=latest_segment,
            error_message=str(payload.get("error_message", "")),
        )


@dataclass(frozen=True, slots=True)
class PlaybackSnapshot:
    """Point-in-time playback state emitted by a MediaPlayerBackend implementation."""

    state: PlaybackState = PlaybackState.IDLE
    media_path: str = ""
    position_ms: int = 0
    duration_ms: int = 0
    speed: float = 1.0
    volume: float = 100.0
    muted: bool = False
    error_message: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "state": self.state.value,
            "media_path": self.media_path,
            "position_ms": self.position_ms,
            "duration_ms": self.duration_ms,
            "speed": self.speed,
            "volume": self.volume,
            "muted": self.muted,
            "error_message": self.error_message,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> PlaybackSnapshot:
        return cls(
            state=_coerce_playback_state(payload.get("state"), PlaybackState.IDLE),
            media_path=str(payload.get("media_path", "")),
            position_ms=_coerce_int(payload.get("position_ms"), 0),
            duration_ms=_coerce_int(payload.get("duration_ms"), 0),
            speed=_coerce_float(payload.get("speed"), 1.0),
            volume=_coerce_float(payload.get("volume"), 100.0),
            muted=_coerce_bool(payload.get("muted"), False),
            error_message=str(payload.get("error_message", "")),
        )
