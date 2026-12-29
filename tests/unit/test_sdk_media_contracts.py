"""Unit tests for `wield.sdk` media, subtitle, ASR, playback, and SSE contracts."""

from __future__ import annotations

import ast
from dataclasses import FrozenInstanceError
import json
from pathlib import Path
import sys
from types import MappingProxyType
from typing import Any

import pytest

from wield.sdk import (
    GATEWAY_ASR_JOBS_PATH,
    GATEWAY_ASSETS_PATH,
    GATEWAY_PRIVACY_LOCK_PATH,
    GATEWAY_VRAM_PANIC_FREE_PATH,
    GATEWAY_VRAM_STATUS_PATH,
    SSE_EVENT_KINDS,
    AppBundleSpec,
    AsrEngineKind,
    AsrJobCompletedEvent,
    AsrJobFailedEvent,
    AsrJobProgress,
    AsrJobProgressEvent,
    AsrJobRequest,
    AsrJobStartedEvent,
    AsrSegmentReadyEvent,
    AssetDownloadCompletedEvent,
    AssetDownloadFailedEvent,
    AssetDownloadProgress,
    AssetDownloadProgressEvent,
    AssetInstallStatus,
    AssetKind,
    GatewayEvent,
    GatewayEventKind,
    HfRepoFileEntry,
    HfSearchModelSummary,
    ManagedAssetSpec,
    MediaFileEntry,
    MediaProbeInfo,
    PlaybackSnapshot,
    PlaybackState,
    PrivacyLockChangedEvent,
    SlotStateChangedEvent,
    SubtitleSearchHit,
    TranscriptDocument,
    TranscriptSegment,
    TranscriptStatus,
    TranscriptToken,
    VramTelemetryEvent,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SDK_SRC_DIR = REPO_ROOT / "packages" / "wield-sdk" / "src" / "wield" / "sdk"
STDLIB_MODULES: frozenset[str] = frozenset(sys.stdlib_module_names) | {"__future__"}


def _json_roundtrip(payload: dict[str, object]) -> dict[str, object]:
    encoded = json.dumps(payload, ensure_ascii=False)
    decoded = json.loads(encoded)
    assert isinstance(decoded, dict)
    return decoded


def test_enums_match_expected_wire_values() -> None:
    assert [status.value for status in TranscriptStatus] == [
        "untranscribed",
        "queued",
        "running",
        "completed",
        "failed",
        "cancelled",
    ]
    assert [engine.value for engine in AsrEngineKind] == [
        "sensevoice",
        "paraformer",
        "firered_asr2_ctc",
        "firered_asr2_aed",
        "funasr_nano",
        "qwen3_asr",
        "qwen3_asr_torch",
        "whisper",
        "whisper_torch",
        "transducer",
        "cohere_transcribe",
    ]
    assert [state.value for state in PlaybackState] == [
        "idle",
        "loading",
        "playing",
        "paused",
        "ended",
        "error",
    ]
    assert [kind.value for kind in AssetKind] == [
        "asr_model",
        "vad_model",
        "binary_tool",
        "component_env",
        "llm_model",
    ]
    assert [status.value for status in AssetInstallStatus] == [
        "not_installed",
        "downloading",
        "verifying",
        "installed",
        "corrupted",
        "error",
        "cancelled",
    ]
    assert {kind.value for kind in SSE_EVENT_KINDS} == {
        "asr.job.started",
        "asr.job.progress",
        "asr.segment.ready",
        "asr.job.completed",
        "asr.job.failed",
        "asset.download.progress",
        "asset.download.completed",
        "asset.download.failed",
        "vram.updated",
        "privacy.lock_changed",
    }
    assert GATEWAY_ASR_JOBS_PATH == "/internal/asr/jobs"
    assert GATEWAY_ASSETS_PATH == "/internal/assets"
    assert GATEWAY_VRAM_STATUS_PATH == "/internal/vram/status"
    assert GATEWAY_VRAM_PANIC_FREE_PATH == "/internal/vram/panic-free"
    assert GATEWAY_PRIVACY_LOCK_PATH == "/internal/privacy-lock"


def test_media_and_transcript_dtos_json_roundtrip() -> None:
    entry = MediaFileEntry(
        media_key="sha256:abc123",
        display_name="session-01.ts",
        rel_path="2026-12/session-01.ts",
        ext=".ts",
        size_bytes=123_456_789,
        mtime_ns=1_765_000_000_000_000_000,
        duration_ms=3_600_500,
        transcript_status=TranscriptStatus.COMPLETED,
        segment_count=42,
    )
    assert MediaFileEntry.from_dict(_json_roundtrip(entry.to_dict())) == entry

    unprobed_entry = MediaFileEntry(
        media_key="sha256:def456",
        display_name="clip.flv",
        rel_path="clip.flv",
        ext=".flv",
    )
    assert unprobed_entry.duration_ms is None
    assert unprobed_entry.transcript_status is TranscriptStatus.UNTRANSCRIBED
    assert MediaFileEntry.from_dict(_json_roundtrip(unprobed_entry.to_dict())) == unprobed_entry

    probe = MediaProbeInfo(
        duration_ms=185_250,
        width=1920,
        height=1080,
        fps=59.94,
        video_codec="h264",
        audio_codec="aac",
        sample_rate=48_000,
        channels=2,
    )
    assert MediaProbeInfo.from_dict(_json_roundtrip(probe.to_dict())) == probe

    audio_only_probe = MediaProbeInfo(duration_ms=15_000, audio_codec="pcm_s16le", sample_rate=16_000, channels=1)
    assert audio_only_probe.width is None
    assert audio_only_probe.video_codec is None
    assert MediaProbeInfo.from_dict(_json_roundtrip(audio_only_probe.to_dict())) == audio_only_probe

    token_a = TranscriptToken(text="你好", start_ms=120, end_ms=480)
    token_b = TranscriptToken(text="世界", start_ms=500, end_ms=910)
    assert TranscriptToken.from_dict(_json_roundtrip(token_a.to_dict())) == token_a

    seg = TranscriptSegment(
        index=0,
        start_ms=120,
        end_ms=910,
        text="你好，世界。",
        confidence=0.96,
        tokens=(token_a, token_b),
    )
    seg_dict = seg.to_dict()
    assert "translated_text" not in seg_dict
    assert "language" not in seg_dict
    assert TranscriptSegment.from_dict(_json_roundtrip(seg_dict)) == seg

    bilingual_seg = TranscriptSegment(
        index=1,
        start_ms=1000,
        end_ms=4200,
        text="今日はいい天気ですね。",
        confidence=0.98,
        translated_text="今天的天气真不错呢。",
        language="ja",
    )
    bilingual_dict = _json_roundtrip(bilingual_seg.to_dict())
    assert bilingual_dict["translated_text"] == "今天的天气真不错呢。"
    assert bilingual_dict["language"] == "ja"
    assert TranscriptSegment.from_dict(bilingual_dict) == bilingual_seg

    # Backward-compatible decoding when legacy payloads omit or null-fill optional bilingual fields.
    legacy_seg_payload = dict(bilingual_dict)
    legacy_seg_payload["translated_text"] = None
    legacy_seg_payload.pop("language", None)
    restored_legacy_seg = TranscriptSegment.from_dict(legacy_seg_payload)
    assert restored_legacy_seg.translated_text == ""
    assert restored_legacy_seg.language == ""

    doc = TranscriptDocument(
        media_key=entry.media_key,
        language="zh",
        engine=AsrEngineKind.SENSEVOICE,
        model_id="sensevoice-small-int8",
        duration_ms=3_600_500,
        segments=(seg,),
        created_at="2026-12-06T12:00:00Z",
    )
    assert TranscriptDocument.from_dict(_json_roundtrip(doc.to_dict())) == doc

    hit = SubtitleSearchHit(
        media_key=entry.media_key,
        display_name=entry.display_name,
        segment_index=0,
        start_ms=120,
        end_ms=910,
        text="你好，世界。",
    )
    assert SubtitleSearchHit.from_dict(_json_roundtrip(hit.to_dict())) == hit


def test_asr_job_and_playback_dtos_json_roundtrip() -> None:
    req = AsrJobRequest(
        job_id="job-001",
        media_path="media/demo-stream.ts",
        language="zh",
        engine=AsrEngineKind.PARAFORMER,
        model_id="paraformer-zh-int8",
        vad_enabled=True,
    )
    assert AsrJobRequest.from_dict(_json_roundtrip(req.to_dict())) == req

    default_req = AsrJobRequest(job_id="job-002", media_path="media/demo.mp4")
    assert default_req.language == "zh"
    assert default_req.engine is AsrEngineKind.SENSEVOICE
    assert default_req.model_id == ""
    assert default_req.vad_enabled is True
    assert default_req.use_forced_aligner is True
    assert default_req.aligner_model_id == ""
    assert default_req.prompt == ""
    assert AsrJobRequest.from_dict(_json_roundtrip(default_req.to_dict())) == default_req

    torch_req = AsrJobRequest(
        job_id="job-qwen3-torch",
        media_path="media/demo-4k.ts",
        language="ja",
        engine=AsrEngineKind.QWEN3_ASR_TORCH,
        model_id="qwen3-asr-1.7b-hf",
        vad_enabled=True,
        use_forced_aligner=False,
        aligner_model_id="qwen3-forced-aligner-0.6b-hf",
        prompt="千早爱音, 高松灯, MyGO!!!!!",
    )
    assert AsrJobRequest.from_dict(_json_roundtrip(torch_req.to_dict())) == torch_req

    whisper_torch_req = AsrJobRequest(
        job_id="job-anime-whisper",
        media_path="media/seiyuu-radio.mp4",
        language="ja",
        engine=AsrEngineKind.WHISPER_TORCH,
        model_id="anime-whisper-hf",
        vad_enabled=True,
    )
    assert AsrJobRequest.from_dict(_json_roundtrip(whisper_torch_req.to_dict())) == whisper_torch_req

    # Backward-compatible deserialization of legacy payloads omitting aligner & prompt fields.
    legacy_req_payload = _json_roundtrip(req.to_dict())
    legacy_req_payload.pop("use_forced_aligner", None)
    legacy_req_payload.pop("aligner_model_id", None)
    legacy_req_payload.pop("prompt", None)
    restored_legacy = AsrJobRequest.from_dict(legacy_req_payload)
    assert restored_legacy.use_forced_aligner is True
    assert restored_legacy.aligner_model_id == ""
    assert restored_legacy.prompt == ""

    latest = TranscriptSegment(index=3, start_ms=12_000, end_ms=15_400, text="测试片段")
    progress = AsrJobProgress(
        job_id="job-001",
        status=TranscriptStatus.RUNNING,
        progress_ratio=0.45,
        processed_ms=15_400,
        total_ms=34_200,
        latest_segment=latest,
        error_message="",
    )
    assert AsrJobProgress.from_dict(_json_roundtrip(progress.to_dict())) == progress

    failed_progress = AsrJobProgress(
        job_id="job-003",
        status=TranscriptStatus.FAILED,
        error_message="ffmpeg exited with status 1",
    )
    assert failed_progress.latest_segment is None
    assert AsrJobProgress.from_dict(_json_roundtrip(failed_progress.to_dict())) == failed_progress

    snap = PlaybackSnapshot(
        state=PlaybackState.PLAYING,
        media_path="media/demo-stream.flv",
        position_ms=45_250,
        duration_ms=120_000,
        speed=1.5,
        volume=80.0,
        muted=False,
        error_message="",
    )
    assert PlaybackSnapshot.from_dict(_json_roundtrip(snap.to_dict())) == snap


def test_model_hub_asset_dtos_json_roundtrip() -> None:
    spec = ManagedAssetSpec(
        asset_id="sherpa-sensevoice-small-int8",
        kind=AssetKind.ASR_MODEL,
        display_name="SenseVoiceSmall (INT8)",
        engine=AsrEngineKind.SENSEVOICE,
        version="2024-07-17",
        license_spdx="Apache-2.0",
        size_bytes=238_000_000,
        official_url="https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sensevoice.tar.bz2",
        sha256="0" * 64,
        relative_target="asr/sensevoice-small-int8",
        description="Fast Mandarin + multilingual offline ASR with punctuation and ITN.",
        default_recommended=True,
        hf_repo_id="csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09",
        used_by_apps=("subtitle_studio", "media_forge"),
        scene_tags=("zh", "multilingual", "cpu"),
    )
    assert ManagedAssetSpec.from_dict(_json_roundtrip(spec.to_dict())) == spec

    # Backward-compatible deserialization when hf_repo_id / used_by_apps / scene_tags are omitted.
    legacy_payload = _json_roundtrip(spec.to_dict())
    legacy_payload.pop("hf_repo_id", None)
    legacy_payload.pop("used_by_apps", None)
    legacy_payload.pop("scene_tags", None)
    restored_legacy = ManagedAssetSpec.from_dict(legacy_payload)
    assert restored_legacy.hf_repo_id == ""
    assert restored_legacy.used_by_apps == ()
    assert restored_legacy.scene_tags == ()

    bundle = AppBundleSpec(
        bundle_id="subtitle-studio-cpu",
        app_id="subtitle_studio",
        display_name="轻量 CPU 套件",
        description="按序安装 FFmpeg、mpv、Silero VAD、SenseVoice 与 CPU 隔离环境。",
        asset_ids=("ffmpeg-essentials", "mpv-win64", "silero-vad-v5"),
        default_preset=True,
    )
    assert AppBundleSpec.from_dict(_json_roundtrip(bundle.to_dict())) == bundle

    minimal_bundle = AppBundleSpec(
        bundle_id="media-forge-core",
        app_id="media_forge",
        display_name="媒体工坊基础套件",
    )
    assert minimal_bundle.description == ""
    assert minimal_bundle.asset_ids == ()
    assert minimal_bundle.default_preset is False
    assert AppBundleSpec.from_dict(_json_roundtrip(minimal_bundle.to_dict())) == minimal_bundle

    file_entry = HfRepoFileEntry(
        path="model.int8.onnx",
        size_bytes=237_115_547,
        sha256="1" * 64,
        lfs=True,
    )
    assert HfRepoFileEntry.from_dict(_json_roundtrip(file_entry.to_dict())) == file_entry

    hf_summary = HfSearchModelSummary(
        repo_id="csukuangfj2/sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25",
        author="csukuangfj2",
        downloads=12_345,
        likes=88,
        license_spdx="apache-2.0",
        last_modified="2026-04-07T09:52:57.000Z",
        tags=("onnx", "asr", "license:apache-2.0"),
        detected_engine="qwen3_asr",
        estimated_size_bytes=987_015_347,
        files=(file_entry,),
    )
    assert HfSearchModelSummary.from_dict(_json_roundtrip(hf_summary.to_dict())) == hf_summary

    minimal_spec = ManagedAssetSpec(
        asset_id="mpv-win64",
        kind=AssetKind.BINARY_TOOL,
        display_name="mpv",
    )
    assert minimal_spec.default_recommended is False
    assert ManagedAssetSpec.from_dict(_json_roundtrip(minimal_spec.to_dict())) == minimal_spec

    progress = AssetDownloadProgress(
        asset_id=spec.asset_id,
        status=AssetInstallStatus.DOWNLOADING,
        downloaded_bytes=104_857_600,
        total_bytes=238_000_000,
        speed_bps=12_500_000.5,
        message="Downloading archive",
        local_path="models/asr/sensevoice-small-int8.part",
    )
    assert AssetDownloadProgress.from_dict(_json_roundtrip(progress.to_dict())) == progress


def test_sse_events_and_gateway_event_envelope_roundtrip() -> None:
    seg = TranscriptSegment(
        index=1,
        start_ms=1000,
        end_ms=2500,
        text="欢迎收看本次录播。",
        tokens=(TranscriptToken(text="欢迎", start_ms=1000, end_ms=1400),),
    )
    typed_events = [
        AsrJobStartedEvent(
            timestamp_utc="2026-12-06T12:00:00Z",
            job_id="job-10",
            media_path="recordings/a.ts",
            language="zh",
            engine=AsrEngineKind.SENSEVOICE,
            model_id="sensevoice-small-int8",
            total_ms=60_000,
        ),
        AsrJobProgressEvent(
            timestamp_utc="2026-12-06T12:00:01Z",
            job_id="job-10",
            progress_ratio=0.15,
            processed_ms=9_000,
            total_ms=60_000,
            status="running",
        ),
        AsrSegmentReadyEvent(
            timestamp_utc="2026-12-06T12:00:01Z",
            job_id="job-10",
            segment=seg,
            progress_ratio=0.25,
            processed_ms=15_000,
            total_ms=60_000,
        ),
        AsrJobCompletedEvent(
            timestamp_utc="2026-12-06T12:00:05Z",
            job_id="job-10",
            media_key="sha256:media10",
            segment_count=12,
            duration_ms=60_000,
            engine=AsrEngineKind.SENSEVOICE,
            model_id="sensevoice-small-int8",
        ),
        AsrJobFailedEvent(
            timestamp_utc="2026-12-06T12:00:06Z",
            job_id="job-11",
            error_message="cancelled by user",
            cancelled=True,
        ),
        AssetDownloadProgressEvent(
            timestamp_utc="2026-12-06T12:00:06Z",
            progress=AssetDownloadProgress(
                asset_id="silero-vad-onnx",
                status=AssetInstallStatus.DOWNLOADING,
                downloaded_bytes=1_024_000,
                total_bytes=2_048_000,
                speed_bps=512_000.0,
                message="Downloading silero_vad.onnx",
            ),
        ),
        AssetDownloadCompletedEvent(
            timestamp_utc="2026-12-06T12:00:06Z",
            asset_id="silero-vad-onnx",
            local_path="models/vad/silero_vad.onnx",
            sha256="a" * 64,
            size_bytes=2_048_000,
        ),
        AssetDownloadFailedEvent(
            timestamp_utc="2026-12-06T12:00:06Z",
            asset_id="mpv-win64",
            error_message="offline privacy lock active",
            cancelled=False,
        ),
        VramTelemetryEvent(
            timestamp_utc="2026-12-06T12:00:07Z",
            dedicated_used_mb=2048,
            dedicated_total_mb=12288,
            shared_used_mb=128,
            active_slots=("slot:asr-batch",),
        ),
        PrivacyLockChangedEvent(
            timestamp_utc="2026-12-06T12:00:08Z",
            enabled=True,
            reason="status_bar_toggle",
        ),
        SlotStateChangedEvent(
            timestamp_utc="2026-12-06T12:00:09Z",
            slot_id="asr-0",
            capability="slot:asr-batch",
            state="busy",
            active_leases=1,
        ),
    ]

    for seq, evt in enumerate(typed_events, start=1):
        envelope = GatewayEvent(
            event_type=evt.event_type,
            timestamp_utc=evt.timestamp_utc,
            sequence=seq,
            channel="wield-sandbox",
            payload=evt,
        )
        restored = GatewayEvent.from_dict(_json_roundtrip(envelope.to_dict()))
        assert restored == envelope
        assert type(restored.payload) is type(evt)

    custom_envelope = GatewayEvent(
        event_type="custom.ping",
        timestamp_utc="2026-12-06T12:00:10Z",
        sequence=99,
        payload=MappingProxyType({"ok": True}),
    )
    restored_custom = GatewayEvent.from_dict(_json_roundtrip(custom_envelope.to_dict()))
    assert restored_custom == custom_envelope
    assert isinstance(restored_custom.payload, MappingProxyType)


def test_invalid_enum_values_are_rejected() -> None:
    with pytest.raises(ValueError):
        MediaFileEntry.from_dict({"media_key": "k", "transcript_status": "bogus"})
    with pytest.raises(ValueError):
        AsrJobRequest.from_dict({"job_id": "j", "media_path": "p", "engine": "unknown_engine"})
    with pytest.raises(ValueError):
        PlaybackSnapshot.from_dict({"state": "rewinding"})
    with pytest.raises(ValueError):
        ManagedAssetSpec.from_dict({"asset_id": "a", "kind": "unknown_kind", "display_name": "A"})
    with pytest.raises(ValueError):
        AssetDownloadProgress.from_dict({"asset_id": "a", "status": "unknown_status"})


def test_media_and_event_contracts_are_strictly_frozen() -> None:
    instances: list[Any] = [
        MediaFileEntry("k", "n", "r", ".mp4"),
        MediaProbeInfo(duration_ms=1000),
        TranscriptToken("词", 0, 100),
        TranscriptSegment(0, 0, 100, "词"),
        TranscriptDocument("k"),
        SubtitleSearchHit("k", "n", 0, 0, 100, "词"),
        AsrJobRequest("j", "p"),
        AsrJobProgress("j", TranscriptStatus.QUEUED),
        PlaybackSnapshot(),
        AsrJobStartedEvent("2026-12-06T00:00:00Z", "j", "p"),
        AsrJobProgressEvent("2026-12-06T00:00:00Z", "j", 0.25, 1000, 4000, "running"),
        AsrSegmentReadyEvent("2026-12-06T00:00:00Z", "j", TranscriptSegment(0, 0, 10, "a")),
        AsrJobCompletedEvent("2026-12-06T00:00:00Z", "j"),
        AsrJobFailedEvent("2026-12-06T00:00:00Z", "j", "err"),
        ManagedAssetSpec("a", AssetKind.VAD_MODEL, "Silero VAD"),
        AppBundleSpec("b", "subtitle_studio", "Bundle"),
        HfRepoFileEntry("model.int8.onnx", 1024, "a" * 64, True),
        HfSearchModelSummary("owner/repo"),
        AssetDownloadProgress("a", AssetInstallStatus.DOWNLOADING),
        AssetDownloadProgressEvent("2026-12-06T00:00:00Z", AssetDownloadProgress("a")),
        AssetDownloadCompletedEvent("2026-12-06T00:00:00Z", "a"),
        AssetDownloadFailedEvent("2026-12-06T00:00:00Z", "a", "err"),
        GatewayEvent(GatewayEventKind.VRAM_UPDATED, "2026-12-06T00:00:00Z", 1),
    ]
    for obj in instances:
        field_name = next(iter(obj.__dataclass_fields__))
        with pytest.raises(FrozenInstanceError):
            setattr(obj, field_name, "mutated")


def test_wield_sdk_has_strictly_zero_third_party_imports() -> None:
    py_files = sorted(SDK_SRC_DIR.rglob("*.py"))
    assert py_files, "expected Python files under packages/wield-sdk/src/wield/sdk"

    non_stdlib_imports: list[tuple[str, int, str]] = []
    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root_mod = alias.name.split(".")[0]
                    if root_mod not in STDLIB_MODULES and not alias.name.startswith("wield.sdk"):
                        non_stdlib_imports.append((py_file.name, node.lineno, alias.name))
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    continue
                mod = node.module or ""
                root_mod = mod.split(".")[0]
                if root_mod not in STDLIB_MODULES and not mod.startswith("wield.sdk"):
                    non_stdlib_imports.append((py_file.name, node.lineno, mod))

    assert non_stdlib_imports == [], f"wield-sdk must remain stdlib-only, found: {non_stdlib_imports}"


def test_vram_telemetry_gpu_util_percent_roundtrip_and_compat() -> None:
    event = VramTelemetryEvent(
        timestamp_utc="2026-12-08T00:00:00Z",
        dedicated_used_mb=2048,
        dedicated_total_mb=8192,
        shared_used_mb=64,
        active_slots=("asr-1",),
        gpu_util_percent=37,
    )
    payload = _json_roundtrip(event.to_dict())
    assert payload["gpu_util_percent"] == 37
    restored = VramTelemetryEvent.from_dict(payload)
    assert restored == event

    # Backward compatibility: legacy payloads omitting `gpu_util_percent` or passing non-scalars decode cleanly as None
    legacy_payload = dict(payload)
    legacy_payload.pop("gpu_util_percent")
    legacy_restored = VramTelemetryEvent.from_dict(legacy_payload)
    assert legacy_restored.gpu_util_percent is None

    for bad_val in ([1, 2], {"gpu": 10}, "not-a-number", True):
        bad_payload = dict(payload)
        bad_payload["gpu_util_percent"] = bad_val
        assert VramTelemetryEvent.from_dict(bad_payload).gpu_util_percent is None
