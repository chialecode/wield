"""Unit tests for Subtitle Studio SQLite batching, single-SSE handoff, and UI hot-path optimizations."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
from typing import cast

import pytest

from wield.core.media_store import MediaStore, compute_media_key
from wield.core.paths import WieldPaths, resolve_paths
from wield.media.player_protocol import MockMediaPlayerBackend
from wield.sdk.events import (
    AsrJobCompletedEvent,
    AsrJobFailedEvent,
    AsrJobProgressEvent,
    AsrJobStartedEvent,
    AsrSegmentReadyEvent,
    GatewayEvent,
    GatewayEventKind,
)
from wield.sdk.media_types import (
    AsrEngineKind,
    AsrJobProgress,
    AsrJobRequest,
    TranscriptSegment,
    TranscriptStatus,
)
from wield.tools.subtitle_studio.controller import (
    SEGMENT_BATCH_FLUSH_INTERVAL_SEC,
    SEGMENT_BATCH_MAX_SIZE,
    SubtitleStudioController,
)

_SKIP_NO_EGL_EXIT_CODE = 77


class _RecordingGatewayClient:
    """In-process fake ASR gateway tracking submissions, cancellations, and SSE stream opens."""

    def __init__(self) -> None:
        self.submitted: list[tuple[AsrJobRequest, str]] = []
        self.cancelled: list[str] = []
        self.iter_events_calls: int = 0
        self.closed: bool = False

    def submit_asr_job(self, request: AsrJobRequest, *, media_key: str = "") -> AsrJobProgress:
        self.submitted.append((request, media_key))
        return AsrJobProgress(job_id=request.job_id, status=TranscriptStatus.QUEUED)

    def cancel_asr_job(self, job_id: str) -> AsrJobProgress | None:
        self.cancelled.append(job_id)
        return AsrJobProgress(job_id=job_id, status=TranscriptStatus.CANCELLED)

    def iter_events(
        self,
        *,
        last_event_id: int | None = None,
        stop_event: threading.Event | None = None,
    ) -> Iterator[GatewayEvent]:
        del last_event_id, stop_event
        self.iter_events_calls += 1
        return iter(())

    def close(self) -> None:
        self.closed = True


def _make_paths(tmp_path: Path) -> WieldPaths:
    paths = resolve_paths(channel="wield-dev-test", env={"WIELD_HOME": str(tmp_path / "home")})
    paths.ensure_dirs()
    return paths


def _make_segment_event(
    *,
    job_id: str,
    segment: TranscriptSegment,
    sequence: int,
    progress_ratio: float = 0.0,
    processed_ms: int | None = None,
    total_ms: int = 0,
) -> GatewayEvent:
    return GatewayEvent(
        event_type=GatewayEventKind.ASR_SEGMENT_READY,
        timestamp_utc="2026-12-13T12:00:00Z",
        sequence=sequence,
        payload=AsrSegmentReadyEvent(
            timestamp_utc="2026-12-13T12:00:00Z",
            job_id=job_id,
            segment=segment,
            progress_ratio=progress_ratio,
            processed_ms=segment.end_ms if processed_ms is None else processed_ms,
            total_ms=total_ms,
        ),
    )


def _exec_gui_case_in_subprocess(func_name: str, tmp_path: Path) -> None:
    """Execute a real PySide6 offscreen GUI test in a clean child process (keeps parent Qt-free)."""
    runner = (
        "import importlib.util, os, pathlib, sys\n"
        "os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')\n"
        "os.environ.setdefault('WIELD_QUIET', '1')\n"
        "try:\n"
        "    import PySide6.QtWidgets\n"
        "except ImportError as exc:\n"
        "    msg = str(exc)\n"
        "    if sys.platform.startswith('linux') and ('libEGL.so.1' in msg or 'libGL.so.1' in msg):\n"
        "        print(f'headless Linux runner lacks OpenGL/EGL shared library required by PySide6: {msg}')\n"
        f"        raise SystemExit({_SKIP_NO_EGL_EXIT_CODE})\n"
        "    raise\n"
        "spec = importlib.util.spec_from_file_location('_wield_subtitle_perf_gui_child', sys.argv[1])\n"
        "assert spec is not None and spec.loader is not None\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "getattr(mod, sys.argv[2])(pathlib.Path(sys.argv[3]))\n"
    )
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["WIELD_QUIET"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    proc = subprocess.run(
        [sys.executable, "-B", "-c", runner, str(Path(__file__).resolve()), func_name, str(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0,
        timeout=60.0,
        check=False,
    )
    if proc.returncode == _SKIP_NO_EGL_EXIT_CODE and sys.platform.startswith("linux"):
        pytest.skip(proc.stdout.strip() or "headless Linux runner lacks EGL for PySide6")
    if proc.returncode != 0:
        detail = "\n".join(part for part in (proc.stdout.strip(), proc.stderr.strip()) if part)
        pytest.fail(f"Isolated GUI test {func_name} exited with {proc.returncode}:\n{detail}")


# =============================================================================
# 1. MediaStore incremental segment_count (no O(N^2) SELECT COUNT(*) in append)
# =============================================================================


def test_media_store_append_segments_incremental_count_and_reconciliation(tmp_path: Path) -> None:
    """`append_segments` increments `segment_count` without `SELECT COUNT(*)`; `finish_transcription` reconciles."""
    media_root = tmp_path / "media"
    media_root.mkdir()
    sample = media_root / "ep01.mp4"
    sample.write_bytes(b"SYNTH-MP4")

    store = MediaStore(tmp_path / "workspace.db")
    try:
        store.scan_directory(media_root)
        key = compute_media_key(sample)
        store.begin_transcription(key, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")

        executed_sql: list[str] = []
        store._conn.set_trace_callback(executed_sql.append)
        try:
            # Batch 1: 3 brand-new segments
            total = store.append_segments(
                key,
                [
                    TranscriptSegment(index=0, start_ms=0, end_ms=1000, text="第一句台词"),
                    TranscriptSegment(index=1, start_ms=1000, end_ms=2000, text="第二句初版"),
                    TranscriptSegment(index=2, start_ms=2000, end_ms=3000, text="第三句台词"),
                ],
            )
            assert total == 3
            entry = store.get_media_file(key)
            assert entry is not None and entry.segment_count == 3

            # Batch 2: update existing index 1 + insert 2 new segments (indices 3, 4)
            total = store.append_segments(
                key,
                [
                    TranscriptSegment(index=1, start_ms=1000, end_ms=2100, text="第二句修订版量子力学"),
                    TranscriptSegment(index=3, start_ms=3000, end_ms=4000, text="第四句台词"),
                    TranscriptSegment(index=4, start_ms=4000, end_ms=5000, text="第五句台词"),
                ],
            )
            assert total == 5
            entry = store.get_media_file(key)
            assert entry is not None and entry.segment_count == 5

            # Batch 3: duplicate index inside the same batch counts as 1 insert + 1 update
            total = store.append_segments(
                key,
                [
                    TranscriptSegment(index=5, start_ms=5000, end_ms=6000, text="第六句草稿"),
                    TranscriptSegment(index=5, start_ms=5000, end_ms=6200, text="第六句终稿"),
                ],
            )
            assert total == 6

            # Batch 4: empty batch & pure update batch must not change count
            assert store.append_segments(key, ()) == 6
            assert (
                store.append_segments(
                    key,
                    [TranscriptSegment(index=0, start_ms=0, end_ms=1100, text="第一句修订")],
                )
                == 6
            )
        finally:
            store._conn.set_trace_callback(None)

        # Verify zero `SELECT COUNT(*)` statements ran inside `append_segments`.
        count_queries = [
            sql for sql in executed_sql if "count(" in sql.lower() and "transcript_segments" in sql.lower()
        ]
        assert count_queries == [], f"Unexpected SELECT COUNT(*) in append_segments: {count_queries}"

        # Verify stored rows & FTS5 reflect updates accurately.
        segs = store.get_segments(key)
        assert len(segs) == 6
        assert segs[0].text == "第一句修订"
        assert segs[1].text == "第二句修订版量子力学"
        assert segs[5].text == "第六句终稿"
        hits = store.search_subtitles("量子力学", media_key=key)
        assert len(hits) == 1 and hits[0].segment_index == 1

        # Deliberately drift segment_count and verify `finish_transcription` reconciles via exact COUNT(*).
        store._conn.execute("UPDATE media_files SET segment_count = 999 WHERE media_key = ?", (key,))
        reconcile_sql: list[str] = []
        store._conn.set_trace_callback(reconcile_sql.append)
        try:
            store.finish_transcription(key, TranscriptStatus.COMPLETED, duration_ms=6200)
        finally:
            store._conn.set_trace_callback(None)
        assert any("count(" in sql.lower() and "transcript_segments" in sql.lower() for sql in reconcile_sql)
        final_entry = store.get_media_file(key)
        assert final_entry is not None
        assert final_entry.segment_count == 6
        assert final_entry.transcript_status == TranscriptStatus.COMPLETED
    finally:
        store.close()


# =============================================================================
# 2. Background Consumer Batching, Persistent MediaStore & Probe Caching
# =============================================================================


def test_consumer_batching_size_terminal_persistent_store_and_total_ms_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify batch=16 flush, terminal flush, 1 persistent consumer `MediaStore`, and 1-time `total_ms` probe."""
    assert SEGMENT_BATCH_MAX_SIZE == 16
    assert SEGMENT_BATCH_FLUSH_INTERVAL_SEC == pytest.approx(0.15)

    media_root = tmp_path / "media"
    media_root.mkdir()
    rec1 = media_root / "batch_a.mp4"
    rec2 = media_root / "batch_b.mp4"
    rec1.write_bytes(b"MP4-A")
    rec2.write_bytes(b"MP4-B")

    db_path = tmp_path / "workspace.db"
    store = MediaStore(db_path)
    store.scan_directory(media_root)
    key1 = compute_media_key(rec1)
    key2 = compute_media_key(rec2)

    owner_tid = threading.get_ident()
    consumer_store_inits: list[int] = []
    append_batches: list[tuple[int, str, int]] = []
    consumer_get_media_file_calls: list[str] = []

    orig_init = MediaStore.__init__
    orig_append = MediaStore.append_segments
    orig_get_media = MediaStore.get_media_file

    def _spy_init(self_store: MediaStore, *args: object, **kwargs: object) -> None:
        orig_init(self_store, *args, **kwargs)  # type: ignore[arg-type]
        if threading.get_ident() != owner_tid:
            consumer_store_inits.append(id(self_store))

    def _spy_append(self_store: MediaStore, media_key: str, segments: Sequence[TranscriptSegment]) -> int:
        res = orig_append(self_store, media_key, segments)
        if threading.get_ident() != owner_tid:
            append_batches.append((id(self_store), media_key, len(segments)))
        return res

    def _spy_get_media(self_store: MediaStore, media_key: str):
        if threading.get_ident() != owner_tid:
            consumer_get_media_file_calls.append(media_key)
        return orig_get_media(self_store, media_key)

    monkeypatch.setattr(MediaStore, "__init__", _spy_init)
    monkeypatch.setattr(MediaStore, "append_segments", _spy_append)
    monkeypatch.setattr(MediaStore, "get_media_file", _spy_get_media)

    gw = _RecordingGatewayClient()
    ctrl = SubtitleStudioController(
        media_store=store,
        paths=_make_paths(tmp_path),
        player=MockMediaPlayerBackend(),
        gateway_client=gw,
    )
    ctrl.set_external_sse_managed(True)
    # Disable timer trigger for this test to prove batch=16 & terminal flushes deterministically.
    ctrl._segment_batch_flush_interval_sec = 5.0

    try:
        ctrl.open_media(key1, autoplay=False)
        job1 = ctrl.start_transcription(key1, start_sse=True)
        assert job1 is not None
        assert ctrl.is_event_consumer_active is True
        assert ctrl._sse_thread is None
        assert gw.iter_events_calls == 0

        # Started event + 16 segments (all total_ms=0 on a duration_ms=0 media file)
        ctrl.enqueue_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_STARTED,
                timestamp_utc="2026-12-13T12:00:00Z",
                sequence=1,
                payload=AsrJobStartedEvent(
                    timestamp_utc="2026-12-13T12:00:00Z",
                    job_id=job1,
                    media_path=str(rec1),
                    total_ms=0,
                ),
            )
        )
        for idx in range(16):
            ctrl.enqueue_gateway_event(
                _make_segment_event(
                    job_id=job1,
                    segment=TranscriptSegment(
                        index=idx,
                        start_ms=idx * 1000,
                        end_ms=(idx + 1) * 1000,
                        text=f"批量字幕第{idx}句",
                    ),
                    sequence=2 + idx,
                    total_ms=0,
                )
            )

        # Batch of 16 must flush quickly without waiting for the 5.0s timer!
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not append_batches:
            time.sleep(0.01)
        assert len(append_batches) == 1
        assert append_batches[0][1] == key1
        assert append_batches[0][2] == 16
        assert len(store.get_segments(key1)) == 16

        # Multiple progress events with total_ms=0 must NOT re-probe DB for duration_ms.
        for p_idx in range(5):
            ctrl.enqueue_gateway_event(
                GatewayEvent(
                    event_type=GatewayEventKind.ASR_JOB_PROGRESS,
                    timestamp_utc="2026-12-13T12:00:05Z",
                    sequence=18 + p_idx,
                    payload=AsrJobProgressEvent(
                        timestamp_utc="2026-12-13T12:00:05Z",
                        job_id=job1,
                        processed_ms=(16 + p_idx) * 1000,
                        total_ms=0,
                        progress_ratio=0.0,
                    ),
                )
            )
        assert ctrl.flush_pending_events(timeout_sec=2.0) is True
        # Exactly 1 DB probe happened for `job1` even though `duration_ms == 0`!
        assert consumer_get_media_file_calls.count(key1) == 1

        # Enqueue 4 more segments (< 16) followed immediately by ASR_JOB_COMPLETED -> flushes batch of 4 first!
        for idx in range(16, 20):
            ctrl.enqueue_gateway_event(
                _make_segment_event(
                    job_id=job1,
                    segment=TranscriptSegment(
                        index=idx,
                        start_ms=idx * 1000,
                        end_ms=(idx + 1) * 1000,
                        text=f"尾批字幕第{idx}句",
                    ),
                    sequence=23 + (idx - 16),
                    total_ms=20_000,
                )
            )
        ctrl.enqueue_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_COMPLETED,
                timestamp_utc="2026-12-13T12:00:10Z",
                sequence=27,
                payload=AsrJobCompletedEvent(
                    timestamp_utc="2026-12-13T12:00:10Z",
                    job_id=job1,
                    media_key=key1,
                    segment_count=20,
                    duration_ms=20_000,
                ),
            )
        )
        assert ctrl.flush_pending_events(timeout_sec=2.0) is True

        assert len(append_batches) == 2
        assert append_batches[1][1] == key1
        assert append_batches[1][2] == 4
        assert len(store.get_segments(key1)) == 20
        entry1 = store.get_media_file(key1)
        assert entry1 is not None
        assert entry1.transcript_status == TranscriptStatus.COMPLETED
        assert entry1.segment_count == 20

        # Start job 2 and test ASR_JOB_FAILED flushing buffered segments first
        job2 = ctrl.start_transcription(key2, start_sse=True)
        assert job2 is not None
        for idx in range(3):
            ctrl.enqueue_gateway_event(
                _make_segment_event(
                    job_id=job2,
                    segment=TranscriptSegment(
                        index=idx,
                        start_ms=idx * 1000,
                        end_ms=(idx + 1) * 1000,
                        text=f"失败前字幕{idx}",
                    ),
                    sequence=28 + idx,
                    total_ms=10_000,
                )
            )
        ctrl.enqueue_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_FAILED,
                timestamp_utc="2026-12-13T12:00:12Z",
                sequence=31,
                payload=AsrJobFailedEvent(
                    timestamp_utc="2026-12-13T12:00:12Z",
                    job_id=job2,
                    error_message="synthetic failure",
                    cancelled=False,
                ),
            )
        )
        assert ctrl.flush_pending_events(timeout_sec=2.0) is True
        assert len(store.get_segments(key2)) == 3
        entry2 = store.get_media_file(key2)
        assert entry2 is not None and entry2.transcript_status == TranscriptStatus.FAILED

        # Persistent consumer MediaStore: opened ONCE for the entire thread lifetime & reused across all writes!
        assert len(consumer_store_inits) == 1
        assert all(store_id == consumer_store_inits[0] for store_id, _, _ in append_batches)
    finally:
        ctrl.close()
        store.close()


def test_consumer_batching_150ms_timer_flush(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fewer than 16 segments flush automatically in one batch after ~150ms without terminal events."""
    media_root = tmp_path / "media"
    media_root.mkdir()
    rec = media_root / "timer.mp4"
    rec.write_bytes(b"MP4-TIMER")

    store = MediaStore(tmp_path / "workspace.db")
    store.scan_directory(media_root)
    key = compute_media_key(rec)

    owner_tid = threading.get_ident()
    batch_sizes: list[int] = []
    orig_append = MediaStore.append_segments

    def _spy_append(self_store: MediaStore, media_key: str, segments: Sequence[TranscriptSegment]) -> int:
        res = orig_append(self_store, media_key, segments)
        if threading.get_ident() != owner_tid:
            batch_sizes.append(len(segments))
        return res

    monkeypatch.setattr(MediaStore, "append_segments", _spy_append)

    ctrl = SubtitleStudioController(
        media_store=store,
        paths=_make_paths(tmp_path),
        player=MockMediaPlayerBackend(),
        gateway_client=_RecordingGatewayClient(),
    )
    ctrl.set_external_sse_managed(True)
    try:
        ctrl.open_media(key, autoplay=False)
        job_id = ctrl.start_transcription(key, start_sse=True)
        assert job_id is not None

        for idx in range(5):
            ctrl.enqueue_gateway_event(
                _make_segment_event(
                    job_id=job_id,
                    segment=TranscriptSegment(
                        index=idx,
                        start_ms=idx * 1000,
                        end_ms=(idx + 1) * 1000,
                        text=f"定时刷盘字幕{idx}",
                    ),
                    sequence=idx + 1,
                    total_ms=10_000,
                )
            )

        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and sum(batch_sizes) < 5:
            time.sleep(0.02)

        assert sum(batch_sizes) == 5
        assert len(batch_sizes) == 1
        assert len(store.get_segments(key)) == 5
        assert len(ctrl.current_segments) == 5
    finally:
        ctrl.close()
        store.close()


# =============================================================================
# 3. Direct-Call Zero-Delay Compatibility & Explicit Flush Barriers
# =============================================================================


def test_flush_pending_events_barriers_and_direct_handle_zero_delay(tmp_path: Path) -> None:
    """Direct `handle_gateway_event` flushes synchronously; barriers flush buffered events before read/mutate."""
    media_root = tmp_path / "media"
    media_root.mkdir()
    rec1 = media_root / "barrier_1.mp4"
    rec2 = media_root / "barrier_2.mp4"
    rec1.write_bytes(b"B1")
    rec2.write_bytes(b"B2")

    store = MediaStore(tmp_path / "workspace.db")
    store.scan_directory(media_root)
    key1 = compute_media_key(rec1)
    key2 = compute_media_key(rec2)

    ctrl = SubtitleStudioController(
        media_store=store,
        paths=_make_paths(tmp_path),
        player=MockMediaPlayerBackend(),
        gateway_client=_RecordingGatewayClient(),
    )
    ctrl.set_external_sse_managed(True)
    ctrl._segment_batch_flush_interval_sec = 5.0
    try:
        ctrl.open_media(key1, autoplay=False)

        # (a) Direct `handle_gateway_event` without consumer thread flushes synchronously with zero delay.
        job_direct = ctrl.start_transcription(key1, start_sse=False)
        assert job_direct is not None
        assert ctrl.is_event_consumer_active is False
        seg_direct = TranscriptSegment(index=0, start_ms=0, end_ms=1500, text="直调立即落盘")
        ctrl.handle_gateway_event(_make_segment_event(job_id=job_direct, segment=seg_direct, sequence=1))
        assert store.get_segments(key1) == [seg_direct]
        assert list(ctrl.current_segments) == [seg_direct]
        ctrl.cancel_active_transcription()

        # (b) Re-entrant flush_pending_events from inside a consumer listener must never deadlock.
        reentrant_results: list[bool] = []
        ctrl.add_segments_appended_listener(
            lambda _mk, _segs, _r, _p, _t: reentrant_results.append(ctrl.flush_pending_events(timeout_sec=1.0))
        )

        # (c) Barriers: search_all_subtitles, export_current_subtitles, export_media_subtitles, open_media
        job_b1 = ctrl.start_transcription(key1, start_sse=True)
        assert job_b1 is not None
        ctrl.enqueue_gateway_event(
            _make_segment_event(
                job_id=job_b1,
                segment=TranscriptSegment(index=0, start_ms=1000, end_ms=3000, text="屏障检索独占词条甲"),
                sequence=10,
            )
        )
        hits = ctrl.search_all_subtitles("独占词条甲")
        assert len(hits) == 1 and hits[0].media_key == key1
        assert reentrant_results and all(reentrant_results)

        ctrl.enqueue_gateway_event(
            _make_segment_event(
                job_id=job_b1,
                segment=TranscriptSegment(index=1, start_ms=3000, end_ms=5000, text="屏障导出验证台词乙"),
                sequence=11,
            )
        )
        srt_path = ctrl.export_current_subtitles(output_path=tmp_path / "cur.srt", fmt="srt")
        assert "屏障导出验证台词乙" in srt_path.read_text(encoding="utf-8")

        ctrl.enqueue_gateway_event(
            _make_segment_event(
                job_id=job_b1,
                segment=TranscriptSegment(index=2, start_ms=5000, end_ms=7000, text="屏障媒体导出台词丙"),
                sequence=12,
            )
        )
        txt_path = ctrl.export_media_subtitles(key1, output_path=tmp_path / "m1.txt", fmt="txt")
        assert "屏障媒体导出台词丙" in txt_path.read_text(encoding="utf-8")

        # (d) cancel_active_transcription barrier flushes buffered segments before CANCELLED reconciliation
        ctrl.enqueue_gateway_event(
            _make_segment_event(
                job_id=job_b1,
                segment=TranscriptSegment(index=3, start_ms=7000, end_ms=9000, text="取消前缓冲台词丁"),
                sequence=13,
            )
        )
        assert ctrl.cancel_active_transcription() is True
        entry1 = store.get_media_file(key1)
        assert entry1 is not None
        assert entry1.transcript_status == TranscriptStatus.CANCELLED
        assert entry1.segment_count == 4
        assert len(store.get_segments(key1)) == 4

        # (e) clear_media_transcript barrier
        assert ctrl.clear_media_transcript(key1) == 4
        assert store.get_segments(key1) == []

        # (f) open_media barrier loads buffered segments for background recording
        job_b2 = ctrl.start_transcription(key2, start_sse=True)
        assert job_b2 is not None
        ctrl.enqueue_gateway_event(
            _make_segment_event(
                job_id=job_b2,
                segment=TranscriptSegment(index=0, start_ms=2000, end_ms=4000, text="打开媒体前落盘戊"),
                sequence=20,
            )
        )
        opened = ctrl.open_media(key2, autoplay=False)
        assert opened is not None
        assert len(ctrl.current_segments) == 1
        assert ctrl.current_segments[0].text == "打开媒体前落盘戊"

        # (g) pause_asr_queue(stop_current=True) drops stale partial segments & leaves 0 ghost rows
        ctrl.enqueue_gateway_event(
            _make_segment_event(
                job_id=job_b2,
                segment=TranscriptSegment(index=1, start_ms=4000, end_ms=6000, text="暂停清空前不应残留"),
                sequence=21,
            )
        )
        assert ctrl.pause_asr_queue(stop_current=True) is True
        assert ctrl.flush_pending_events(timeout_sec=2.0) is True
        assert store.get_segments(key2) == []
        paused_entry = store.get_media_file(key2)
        assert paused_entry is not None
        assert paused_entry.segment_count == 0
        assert paused_entry.transcript_status == TranscriptStatus.UNTRANSCRIBED

        # (h) close() flushes remaining buffered segments cleanly before exit
        ctrl.resume_asr_queue(start_sse=True)
        job_close = ctrl.asr_state.job_id
        assert job_close
        ctrl.enqueue_gateway_event(
            _make_segment_event(
                job_id=job_close,
                segment=TranscriptSegment(index=0, start_ms=500, end_ms=1500, text="关闭前落盘己"),
                sequence=30,
            )
        )
        ctrl.close()
        assert [s.text for s in store.get_segments(key2)] == ["关闭前落盘己"]
    finally:
        ctrl.close()
        store.close()


# =============================================================================
# 4. O(1) Controller Upsert Index Map & Batched + Single Listener Compatibility
# =============================================================================


def test_controller_o1_upsert_index_map_and_listener_compatibility(tmp_path: Path) -> None:
    """`_current_segment_pos_by_index` stays exact across inserts/updates/bisect; both listener APIs fire."""
    media_root = tmp_path / "media"
    media_root.mkdir()
    rec = media_root / "o1.mp4"
    rec.write_bytes(b"O1")

    store = MediaStore(tmp_path / "workspace.db")
    store.scan_directory(media_root)
    key = compute_media_key(rec)

    ctrl = SubtitleStudioController(
        media_store=store,
        paths=_make_paths(tmp_path),
        player=MockMediaPlayerBackend(),
        gateway_client=_RecordingGatewayClient(),
    )
    ctrl.set_external_sse_managed(True)
    ctrl._segment_batch_flush_interval_sec = 5.0
    try:
        ctrl.open_media(key, autoplay=False)
        job_id = ctrl.start_transcription(key, start_sse=True)
        assert job_id is not None

        batch_callbacks: list[list[TranscriptSegment]] = []
        single_callbacks: list[TranscriptSegment] = []
        ctrl.add_segments_appended_listener(lambda _mk, batch, _r, _p, _t: batch_callbacks.append(list(batch)))
        ctrl.add_segment_appended_listener(lambda _mk, seg, _r, _p, _t: single_callbacks.append(seg))

        # Enqueue 16 segments including an in-place update and an out-of-order timestamp insert
        for idx in range(14):
            ctrl.enqueue_gateway_event(
                _make_segment_event(
                    job_id=job_id,
                    segment=TranscriptSegment(
                        index=idx,
                        start_ms=(idx + 1) * 1000,
                        end_ms=(idx + 1) * 1000 + 800,
                        text=f"台词-{idx}",
                    ),
                    sequence=idx + 1,
                )
            )
        # Update existing index 3
        ctrl.enqueue_gateway_event(
            _make_segment_event(
                job_id=job_id,
                segment=TranscriptSegment(index=3, start_ms=4000, end_ms=4900, text="台词-3-修订"),
                sequence=15,
            )
        )
        # Out-of-order start_ms (500ms < 1000ms) -> bisect insert at pos 0, shifting index map cleanly
        ctrl.enqueue_gateway_event(
            _make_segment_event(
                job_id=job_id,
                segment=TranscriptSegment(index=99, start_ms=500, end_ms=900, text="开场插播"),
                sequence=16,
            )
        )
        assert ctrl.flush_pending_events(timeout_sec=2.0) is True

        # Batched listener fired ONCE with 16 items; backward-compatible single listener received all 16!
        assert len(batch_callbacks) == 1
        assert len(batch_callbacks[0]) == 16
        assert len(single_callbacks) == 16

        segs = ctrl.current_segments
        assert len(segs) == 15
        assert segs[0].index == 99 and segs[0].text == "开场插播"
        expected_map = {seg.index: pos for pos, seg in enumerate(segs)}
        assert ctrl._current_segment_pos_by_index == expected_map
        assert segs[expected_map[3]].text == "台词-3-修订"

        # Update shifted segment via O(1) index map
        ctrl.handle_gateway_event(
            _make_segment_event(
                job_id=job_id,
                segment=TranscriptSegment(index=5, start_ms=6000, end_ms=6900, text="台词-5-再修订"),
                sequence=17,
            )
        )
        assert ctrl.current_segments[ctrl._current_segment_pos_by_index[5]].text == "台词-5-再修订"
        assert ctrl._current_segment_pos_by_index == {seg.index: pos for pos, seg in enumerate(ctrl.current_segments)}

        # Re-open and clear keep index map synced
        ctrl.cancel_active_transcription()
        ctrl.clear_media_transcript(key)
        assert ctrl._current_segment_pos_by_index == {}
    finally:
        ctrl.close()
        store.close()


# =============================================================================
# 5. Isolated Offscreen GUI: SubtitleListModel Batching, Guarded Repolish &
#    WieldDesktopShell Single-SSE Handoff
# =============================================================================


def _gui_case_ui_batching_guarded_repolish_and_single_sse(tmp_path: Path) -> None:
    from PySide6.QtCore import QCoreApplication
    from PySide6.QtWidgets import QApplication

    from wield.platform import NullWindowChromeBackend
    from wield.sdk.gateway_types import (
        GATEWAY_ASR_JOBS_PATH,
        GATEWAY_EVENTS_PATH,
        GATEWAY_PRIVACY_LOCK_PATH,
        GATEWAY_VRAM_STATUS_PATH,
        GatewayDiscovery,
    )
    from wield.tools.subtitle_studio import right_sidebar as right_sidebar_mod
    from wield.tools.subtitle_studio.controller import AsrStateSnapshot
    from wield.tools.subtitle_studio.right_sidebar import SubtitleListModel, SubtitleRightSidebar
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench import status_bar as status_bar_mod
    from wield.workbench.app_shell import WieldDesktopShell
    from wield.workbench.status_bar import GlobalStatusBar

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    app = cast(QApplication, app)

    # ---- Part A: SubtitleListModel.append_segments O(1) batch insert ----
    model = SubtitleListModel()
    inserted_ranges: list[tuple[int, int]] = []
    changed_rows: list[int] = []
    reset_count = 0

    def _on_rows_inserted(_parent: object, first: int, last: int) -> None:
        inserted_ranges.append((first, last))

    def _on_data_changed(top_left: object, _bottom_right: object, _roles: object = None) -> None:
        changed_rows.append(int(top_left.row()))  # type: ignore[attr-defined]

    def _on_model_reset() -> None:
        nonlocal reset_count
        reset_count += 1

    model.rowsInserted.connect(_on_rows_inserted)
    model.dataChanged.connect(_on_data_changed)
    model.modelReset.connect(_on_model_reset)

    batch1 = [TranscriptSegment(index=i, start_ms=i * 1000, end_ms=(i + 1) * 1000, text=f"台词{i}") for i in range(16)]
    assert model.append_segments(batch1) == 16
    assert inserted_ranges == [(0, 15)]
    assert reset_count == 0
    assert model.rowCount() == 16

    # Mixed batch: update existing indices 2 & 5 + duplicate new index 16 + new indices 17..19
    mixed_batch = [
        TranscriptSegment(index=2, start_ms=2000, end_ms=3000, text="台词2-更新"),
        TranscriptSegment(index=5, start_ms=5000, end_ms=6000, text="台词5-更新"),
        TranscriptSegment(index=16, start_ms=16000, end_ms=17000, text="台词16-初版"),
        TranscriptSegment(index=16, start_ms=16000, end_ms=17000, text="台词16-终版"),
        TranscriptSegment(index=17, start_ms=17000, end_ms=18000, text="台词17-量子"),
        TranscriptSegment(index=18, start_ms=18000, end_ms=19000, text="台词18"),
        TranscriptSegment(index=19, start_ms=19000, end_ms=20000, text="台词19-量子"),
    ]
    assert model.append_segments(mixed_batch) == 4
    assert inserted_ranges == [(0, 15), (16, 19)]
    assert changed_rows == [2, 5]
    assert reset_count == 0
    assert model.rowCount() == 20
    seg_r2 = model.segment_at_row(2)
    seg_r16 = model.segment_at_row(16)
    assert seg_r2 is not None and seg_r2.text == "台词2-更新"
    assert seg_r16 is not None and seg_r16.text == "台词16-终版"

    # Filtered mode: single batch insert of matching tail rows + O(1) visible_row_for_raw_index
    assert model.set_filter_query("量子") == 2
    inserted_ranges.clear()
    reset_before = reset_count
    filtered_batch = [
        TranscriptSegment(index=20, start_ms=20000, end_ms=21000, text="普通台词20"),
        TranscriptSegment(index=21, start_ms=21000, end_ms=22000, text="量子台词21"),
        TranscriptSegment(index=22, start_ms=22000, end_ms=23000, text="普通台词22"),
        TranscriptSegment(index=23, start_ms=23000, end_ms=24000, text="量子台词23"),
    ]
    assert model.append_segments(filtered_batch) == 4
    assert inserted_ranges == [(2, 3)]
    assert reset_count == reset_before
    assert model.rowCount() == 4
    assert model.visible_row_for_raw_index(21) == 2
    assert model.visible_row_for_raw_index(23) == 3
    assert model.visible_row_for_raw_index(20) == -1

    # ---- Part B: Guarded repolish_widget() in SubtitleRightSidebar & GlobalStatusBar ----
    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    sidebar = SubtitleRightSidebar(theme=theme)
    status_bar = GlobalStatusBar(theme=theme)

    sidebar_repolishes: list[object] = []
    status_repolishes: list[object] = []
    orig_sidebar_repolish = right_sidebar_mod.repolish_widget
    orig_status_repolish = status_bar_mod.repolish_widget

    def _spy_sidebar_repolish(widget: object) -> None:
        sidebar_repolishes.append(widget)
        orig_sidebar_repolish(widget)  # type: ignore[arg-type]

    def _spy_status_repolish(widget: object) -> None:
        status_repolishes.append(widget)
        orig_status_repolish(widget)  # type: ignore[arg-type]

    right_sidebar_mod.repolish_widget = _spy_sidebar_repolish
    status_bar_mod.repolish_widget = _spy_status_repolish
    try:
        # Unchanged False -> 0 repolishes
        sidebar.update_asr_state(AsrStateSnapshot(active=False))
        assert len(sidebar_repolishes) == 0
        # False -> True: 1 repolish
        sidebar.update_asr_state(AsrStateSnapshot(active=True, progress_ratio=0.1, processed_ms=1000, total_ms=10000))
        assert len(sidebar_repolishes) == 1
        # Repeated active=True progress updates: 0 additional repolishes
        for step in range(2, 22):
            sidebar.update_asr_state(
                AsrStateSnapshot(
                    active=True,
                    progress_ratio=step / 25.0,
                    processed_ms=step * 400,
                    total_ms=10000,
                )
            )
        assert len(sidebar_repolishes) == 1
        # True -> False: 1 more repolish (total 2)
        sidebar.update_asr_state(AsrStateSnapshot(active=False))
        assert len(sidebar_repolishes) == 2

        # GlobalStatusBar.set_active_jobs: unchanged False -> 0 repolishes
        status_bar.set_active_jobs(0)
        assert len(status_repolishes) == 0
        # 0 -> 1 (False -> True): 1 repolish
        status_bar.set_active_jobs(1)
        assert len(status_repolishes) == 1
        assert status_bar.jobs_button.text() == "后台: 1"
        # 1 -> 2 -> 5 -> 1 (True -> True): 0 additional repolishes
        status_bar.set_active_jobs(2)
        status_bar.set_active_jobs(5)
        status_bar.set_active_jobs(1)
        assert len(status_repolishes) == 1
        assert status_bar.jobs_button.text() == "后台: 1"
        # 1 -> 0 (True -> False): 1 more repolish (total 2)
        status_bar.set_active_jobs(0)
        assert len(status_repolishes) == 2
        assert status_bar.jobs_button.text() == "后台: 0"
    finally:
        right_sidebar_mod.repolish_widget = orig_sidebar_repolish
        status_bar_mod.repolish_widget = orig_status_repolish
        sidebar.shutdown()
        sidebar.deleteLater()
        status_bar.deleteLater()

    # ---- Part C: WieldDesktopShell single-SSE handoff (no 2nd stream, no double handling) ----
    sse_queue: queue.Queue[GatewayEvent | None] = queue.Queue()
    sse_connections = 0
    sse_connected = threading.Event()
    sse_lock = threading.Lock()
    submitted_jobs: list[dict[str, object]] = []

    class _MockGatewayHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            del format, args

        def do_GET(self) -> None:
            nonlocal sse_connections
            if self.path.startswith(GATEWAY_PRIVACY_LOCK_PATH):
                body = json.dumps({"enabled": False}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.startswith(GATEWAY_VRAM_STATUS_PATH):
                body = json.dumps({"telemetry": {"available": False}, "active_slots": []}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.startswith(GATEWAY_EVENTS_PATH):
                with sse_lock:
                    sse_connections += 1
                    sse_connected.set()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(b": connected\n\n")
                self.wfile.flush()
                while True:
                    ev = sse_queue.get()
                    if ev is None:
                        break
                    frame = (
                        f"id: {ev.sequence}\n"
                        f"event: {ev.event_type}\n"
                        f"data: {json.dumps(ev.to_dict(), ensure_ascii=False)}\n\n"
                    )
                    try:
                        self.wfile.write(frame.encode("utf-8"))
                        self.wfile.flush()
                    except OSError:
                        break
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length) if length > 0 else b"{}"
            data = json.loads(raw.decode("utf-8"))
            if self.path.startswith(GATEWAY_ASR_JOBS_PATH):
                submitted_jobs.append(data)
                resp_body = json.dumps(
                    {
                        "job_id": data.get("job_id", "asr-mock-1"),
                        "status": "queued",
                        "progress_ratio": 0.0,
                        "processed_ms": 0,
                        "total_ms": 0,
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp_body)))
                self.end_headers()
                self.wfile.write(resp_body)
                return
            resp_body = b"{}"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            self.wfile.write(resp_body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockGatewayHandler)
    server_port = int(server.server_address[1])
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    paths = _make_paths(tmp_path / "shell_run")
    media_root = tmp_path / "shell_media"
    media_root.mkdir()
    clip = media_root / "handoff.mp4"
    clip.write_bytes(b"CLIP")

    class _StubCoordinator:
        preferred_port = server_port

        def ensure_running(self, *, privacy_lock: bool = False, models_dir: Path | None = None) -> GatewayDiscovery:
            del privacy_lock, models_dir
            return GatewayDiscovery(
                host="127.0.0.1",
                port=server_port,
                pid=os.getpid(),
                create_time=1.0,
                instance_id="mock-gw-instance",
                channel="wield-dev-test",
            )

        def shutdown_discovered(self, *, timeout_s: float = 3.0) -> bool:
            del timeout_s
            return True

        def shutdown_owned(self, *, timeout_s: float = 3.0) -> bool:
            del timeout_s
            return True

    shell = WieldDesktopShell(
        paths=paths,
        version="0.1.0-dev.202612130000",
        hide_on_close=True,
        chrome_backend=NullWindowChromeBackend(),
        backdrop="none",
        auto_start_gateway=False,
        gateway_coordinator=_StubCoordinator(),  # type: ignore[arg-type]
        gateway_preferred_port=server_port,
    )
    try:
        ctrl = shell.subtitle_studio.controller
        # Mark readiness ready for this synthetic gateway test without real binaries.
        from wield.tools.subtitle_studio.controller import DependencyReadiness

        ctrl._readiness_checker = lambda: DependencyReadiness(
            mpv_path=None,
            ffprobe_path=None,
            ffmpeg_path=Path("ffmpeg"),
            vad_model_path=Path("vad"),
            asr_model_dir=Path("asr"),
            asr_env_python=Path("python"),
            active_asr_engine="sensevoice",
            active_asr_model_id="sensevoice-small-int8",
            active_asr_display_name="SenseVoice",
        )

        # Track Qt GUI-thread gateway_event_received signals and UI model row insertions
        gui_event_kinds: list[str] = []
        shell.gateway_event_received.connect(
            lambda ev: gui_event_kinds.append(str(ev.event_type)) if isinstance(ev, GatewayEvent) else None
        )
        ui_insert_calls: list[tuple[int, int]] = []
        shell.subtitle_studio.right_sidebar.subtitle_model.rowsInserted.connect(
            lambda _parent, first, last: ui_insert_calls.append((first, last))
        )

        # Index & open clip, then start gateway bootstrap (opens single shell SSE stream)
        ctrl.scan_root_sync(media_root)
        key = compute_media_key(clip)
        shell.subtitle_studio.open_media(key, autoplay=False)
        QCoreApplication.processEvents()

        shell.start_gateway_bootstrap()
        assert sse_connected.wait(timeout=4.0), "Shell SSE worker did not connect to mock gateway"
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and shell.gateway_discovery is None:
            QCoreApplication.processEvents()
            time.sleep(0.02)
        QCoreApplication.processEvents()
        assert ctrl.is_external_sse_managed is True

        # Start transcription -> must NOT open a 2nd `/internal/events` SSE connection!
        job_id = ctrl.start_transcription(key, start_sse=True)
        assert job_id is not None
        assert ctrl.is_event_consumer_active is True
        assert ctrl._sse_thread is None

        # Stream STARTED + 16 SEGMENT_READY + 3 PROGRESS + COMPLETED over shell's single SSE stream
        sse_queue.put(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_STARTED,
                timestamp_utc="2026-12-13T12:00:00Z",
                sequence=1,
                payload=AsrJobStartedEvent(
                    timestamp_utc="2026-12-13T12:00:00Z",
                    job_id=job_id,
                    media_path=str(clip),
                    total_ms=16_000,
                ),
            )
        )
        for i in range(16):
            sse_queue.put(
                _make_segment_event(
                    job_id=job_id,
                    segment=TranscriptSegment(
                        index=i,
                        start_ms=i * 1000,
                        end_ms=(i + 1) * 1000,
                        text=f"单SSE透传字幕{i}",
                    ),
                    sequence=2 + i,
                    progress_ratio=(i + 1) / 16.0,
                    total_ms=16_000,
                )
            )
        for p in range(3):
            sse_queue.put(
                GatewayEvent(
                    event_type=GatewayEventKind.ASR_JOB_PROGRESS,
                    timestamp_utc="2026-12-13T12:00:02Z",
                    sequence=18 + p,
                    payload=AsrJobProgressEvent(
                        timestamp_utc="2026-12-13T12:00:02Z",
                        job_id=job_id,
                        processed_ms=16_000,
                        total_ms=16_000,
                        progress_ratio=1.0,
                    ),
                )
            )
        sse_queue.put(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_COMPLETED,
                timestamp_utc="2026-12-13T12:00:03Z",
                sequence=21,
                payload=AsrJobCompletedEvent(
                    timestamp_utc="2026-12-13T12:00:03Z",
                    job_id=job_id,
                    media_key=key,
                    segment_count=16,
                    duration_ms=16_000,
                ),
            )
        )

        # Wait until completion reaches both SQLite and Qt GUI thread
        done_deadline = time.monotonic() + 5.0
        while time.monotonic() < done_deadline:
            QCoreApplication.processEvents()
            ent = shell.media_store.get_media_file(key)
            if (
                ent is not None
                and ent.transcript_status == TranscriptStatus.COMPLETED
                and shell.subtitle_studio.right_sidebar.subtitle_model.rowCount() == 16
                and GatewayEventKind.ASR_JOB_COMPLETED in gui_event_kinds
            ):
                break
            time.sleep(0.02)
        QCoreApplication.processEvents()

        # Verify single SSE connection (never opened a 2nd `/internal/events` stream!)
        assert sse_connections == 1
        # High-frequency ASR_SEGMENT_READY and ASR_JOB_PROGRESS must be filtered off Qt GUI signal!
        assert GatewayEventKind.ASR_SEGMENT_READY not in gui_event_kinds
        assert GatewayEventKind.ASR_JOB_PROGRESS not in gui_event_kinds
        assert GatewayEventKind.ASR_JOB_STARTED in gui_event_kinds
        assert GatewayEventKind.ASR_JOB_COMPLETED in gui_event_kinds

        # Verify SQLite and UI received all 16 segments with zero duplicates & batched UI insert
        persisted = shell.media_store.get_segments(key)
        assert len(persisted) == 16
        assert [s.index for s in persisted] == list(range(16))
        assert shell.subtitle_studio.right_sidebar.subtitle_model.rowCount() == 16
        assert len(ui_insert_calls) <= 2  # batched insertion instead of 16 single-row inserts
        # Calling apply_gateway_event with an already-seen sequence must never double-handle
        shell.apply_gateway_event(
            _make_segment_event(
                job_id=job_id,
                segment=TranscriptSegment(index=0, start_ms=0, end_ms=1000, text="重复事件不应覆盖"),
                sequence=2,
            )
        )
        QCoreApplication.processEvents()
        assert shell.media_store.get_segments(key)[0].text == "单SSE透传字幕0"
    finally:
        sse_queue.put(None)
        shell.close_all()
        server.shutdown()
        server.server_close()

    # ---- Part D: Direct `apply_gateway_event()` unit-test compatibility (no consumer active) ----
    paths2 = _make_paths(tmp_path / "shell_direct")
    shell2 = WieldDesktopShell(
        paths=paths2,
        version="0.1.0-dev.202612130000",
        hide_on_close=True,
        chrome_backend=NullWindowChromeBackend(),
        backdrop="none",
        auto_start_gateway=False,
        gateway_preferred_port=0,
    )
    try:
        ctrl2 = shell2.subtitle_studio.controller
        assert ctrl2.is_event_consumer_active is False
        ctrl2.scan_root_sync(media_root)
        key2 = compute_media_key(clip)
        shell2.subtitle_studio.open_media(key2, autoplay=False)
        ctrl2._job_media_keys["direct-job-1"] = key2
        ctrl2._active_asr_job_id = "direct-job-1"
        ctrl2._active_asr_media_key = key2
        shell2.media_store.begin_transcription(key2, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")

        shell2.apply_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_STARTED,
                timestamp_utc="2026-12-13T12:00:00Z",
                sequence=50,
                payload=AsrJobStartedEvent(
                    timestamp_utc="2026-12-13T12:00:00Z",
                    job_id="direct-job-1",
                    media_path=str(clip),
                ),
            )
        )
        QCoreApplication.processEvents()
        assert shell2.main_dock.status_bar.active_job_count == 1

        seg_direct = TranscriptSegment(index=0, start_ms=0, end_ms=2000, text="直接注入兼容测试")
        shell2.apply_gateway_event(_make_segment_event(job_id="direct-job-1", segment=seg_direct, sequence=51))
        # Re-sending seq=51 with different text must be ignored by `_last_forwarded_asr_seq` dedup!
        shell2.apply_gateway_event(
            _make_segment_event(
                job_id="direct-job-1",
                segment=TranscriptSegment(index=0, start_ms=0, end_ms=2000, text="重复序列不应覆写"),
                sequence=51,
            )
        )
        QCoreApplication.processEvents()
        assert [s.text for s in shell2.media_store.get_segments(key2)] == ["直接注入兼容测试"]

        shell2.apply_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_COMPLETED,
                timestamp_utc="2026-12-13T12:00:02Z",
                sequence=52,
                payload=AsrJobCompletedEvent(
                    timestamp_utc="2026-12-13T12:00:02Z",
                    job_id="direct-job-1",
                    media_key=key2,
                    segment_count=1,
                    duration_ms=2000,
                ),
            )
        )
        QCoreApplication.processEvents()
        assert shell2.main_dock.status_bar.active_job_count == 0
    finally:
        shell2.close_all()


@pytest.mark.gui
def test_single_sse_handoff_ui_batching_and_guarded_repolish_offscreen(tmp_path: Path) -> None:
    """Verify UI model batching, guarded repolish, and single-SSE handoff cleanly in an isolated Qt child."""
    previous_qt = sys.modules.get("PySide6")
    _exec_gui_case_in_subprocess("_gui_case_ui_batching_guarded_repolish_and_single_sse", tmp_path)
    assert sys.modules.get("PySide6") is previous_qt


def test_event_consumer_persistent_open_failure_falls_back_to_borrowed_store_never_main_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Consumer persistent `MediaStore` open failure must fall back to `_borrow_media_store()`, never main store."""
    import wield.tools.subtitle_studio.controller as ctrl_mod

    paths = _make_paths(tmp_path)
    media_root = tmp_path / "recordings"
    media_root.mkdir()
    clip = media_root / "fallback_demo.mp4"
    clip.write_bytes(b"SYNTH-MP4")

    main_tid = threading.get_ident()
    store = MediaStore(paths.workspace / "workspace.db")
    store.scan_directory(media_root)
    key = compute_media_key(clip)
    store.begin_transcription(key, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")

    # Guard main-thread `store`: any cross-thread touch would raise sqlite3.ProgrammingError in production.
    main_store_cross_thread_calls: list[str] = []
    orig_append = store.append_segments
    orig_finish = store.finish_transcription

    def _guarded_append(*args: object, **kwargs: object) -> int:
        if threading.get_ident() != main_tid:
            main_store_cross_thread_calls.append("append_segments")
        return orig_append(*args, **kwargs)  # type: ignore[arg-type]

    def _guarded_finish(*args: object, **kwargs: object) -> None:
        if threading.get_ident() != main_tid:
            main_store_cross_thread_calls.append("finish_transcription")
        return orig_finish(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(store, "append_segments", _guarded_append)
    monkeypatch.setattr(store, "finish_transcription", _guarded_finish)

    # Simulate transient failure ONLY on the very first consumer-thread MediaStore() open.
    bg_open_attempts = [0]

    class _FlakyMediaStore(MediaStore):
        def __init__(self, *args: object, **kwargs: object) -> None:
            if threading.get_ident() != main_tid:
                bg_open_attempts[0] += 1
                if bg_open_attempts[0] == 1:
                    raise OSError("transient consumer open failure")
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(ctrl_mod, "MediaStore", _FlakyMediaStore)

    ctrl = SubtitleStudioController(
        media_store=store,
        paths=paths,
        player=MockMediaPlayerBackend(),
    )
    try:
        ctrl.set_external_sse_managed(True)
        with ctrl._lock:
            ctrl._active_asr_job_id = "fallback-job-1"
            ctrl._active_asr_media_key = key
            ctrl._job_media_keys["fallback-job-1"] = key

        ctrl.enqueue_gateway_event(
            _make_segment_event(
                job_id="fallback-job-1",
                segment=TranscriptSegment(index=0, start_ms=0, end_ms=1500, text="降级借用连接成功"),
                sequence=1,
                total_ms=3000,
            )
        )
        ctrl.enqueue_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_COMPLETED,
                timestamp_utc="2026-12-13T12:00:05Z",
                sequence=2,
                payload=AsrJobCompletedEvent(
                    timestamp_utc="2026-12-13T12:00:05Z",
                    job_id="fallback-job-1",
                    media_key=key,
                    segment_count=1,
                    duration_ms=3000,
                ),
            )
        )
        assert ctrl.flush_pending_events(timeout_sec=3.0) is True
        assert bg_open_attempts[0] >= 2  # 1 failed persistent open + >=1 successful _borrow_media_store() fallback!
        assert main_store_cross_thread_calls == []

        segs = store.get_segments(key)
        assert [s.text for s in segs] == ["降级借用连接成功"]
        refreshed = store.get_media_file(key)
        assert refreshed is not None
        assert refreshed.transcript_status == TranscriptStatus.COMPLETED
        assert refreshed.segment_count == 1
    finally:
        ctrl.close()
        store.close()


def test_batch_write_error_prevents_false_completion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sqlite3

    def fail_batch(*args: object, **kwargs: object) -> None:
        raise sqlite3.OperationalError("disk full")

    media = tmp_path / "media"
    media.mkdir()
    recording = media / "failure.mp4"
    recording.write_bytes(b"MP4")
    store = MediaStore(tmp_path / "workspace.db")
    store.scan_directory(media)
    key = compute_media_key(recording)
    ctrl = SubtitleStudioController(
        media_store=store,
        paths=_make_paths(tmp_path),
        player=MockMediaPlayerBackend(),
        gateway_client=_RecordingGatewayClient(),
    )
    ctrl.set_external_sse_managed(True)
    try:
        ctrl.open_media(key, autoplay=False)
        job = ctrl.start_transcription(key, start_sse=True)
        assert job is not None
        monkeypatch.setattr(MediaStore, "append_segments", fail_batch)
        segment = TranscriptSegment(index=0, start_ms=0, end_ms=1000, text="test")
        ctrl.enqueue_gateway_event(_make_segment_event(job_id=job, segment=segment, sequence=1))
        now = "2026-12-13T12:00:10Z"
        ctrl.enqueue_gateway_event(
            GatewayEvent(
                GatewayEventKind.ASR_JOB_COMPLETED,
                now,
                2,
                payload=AsrJobCompletedEvent(
                    timestamp_utc=now, job_id=job, media_key=key, segment_count=1, duration_ms=1000
                ),
            )
        )
        assert ctrl.flush_pending_events(timeout_sec=2.0)
        entry = store.get_media_file(key)
        assert entry is not None and entry.transcript_status == TranscriptStatus.FAILED
    finally:
        ctrl.close()
        store.close()
