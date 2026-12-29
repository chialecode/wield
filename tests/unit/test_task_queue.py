"""Unit & offscreen GUI tests for Task Queue (`task_queue`), overwrite confirmation guards,
missing-source subtitle cache management, and compact Subtitle Studio left sidebar (Issue #63).

Pure-Python controller and MediaStore tests carry zero top-level `PySide6` imports so they run
on headless Linux CI without `libEGL.so.1`. `@pytest.mark.gui` tests execute offscreen in an
isolated child process on Windows (and skip gracefully on headless Linux lacking EGL).
"""

from __future__ import annotations

from collections.abc import Iterator
import os
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from wield.core.media_store import MediaStore, compute_media_key
from wield.core.paths import resolve_paths
from wield.media.player_protocol import MockMediaPlayerBackend
from wield.sdk.events import (
    AsrJobCompletedEvent,
    AsrJobFailedEvent,
    AsrJobProgressEvent,
    AsrSegmentReadyEvent,
    GatewayEvent,
    GatewayEventKind,
)
from wield.sdk.media_types import (
    AsrEngineKind,
    AsrJobProgress,
    AsrJobRequest,
    MediaFileEntry,
    TranscriptSegment,
    TranscriptStatus,
)
from wield.tools.subtitle_studio.controller import DependencyReadiness, SubtitleStudioController
from wield.tools.task_queue.controller import (
    TaskQueueActions,
    TaskQueueController,
    TaskQueueItem,
    build_task_queue_snapshot,
)

_SKIP_NO_EGL_EXIT_CODE = 86


class _RecordingGatewayClient:
    """In-memory ASR gateway double tracking submitted & cancelled jobs without network I/O."""

    def __init__(self) -> None:
        self.submitted: list[tuple[AsrJobRequest, str]] = []
        self.cancelled: list[str] = []

    def submit_asr_job(self, request: AsrJobRequest, *, media_key: str = "") -> AsrJobProgress:
        self.submitted.append((request, media_key))
        return AsrJobProgress(
            job_id=request.job_id,
            status=TranscriptStatus.RUNNING,
            progress_ratio=0.0,
            processed_ms=0,
            total_ms=60_000,
        )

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
        return iter(())

    def close(self) -> None:
        pass


# =============================================================================
# 1. Pure-Python TaskQueueController & SubtitleStudioController Queue Tests
# =============================================================================


def test_task_queue_controller_snapshot_filter_reorder_remove_clear_retry() -> None:
    queued_order = ["k1", "k2", "k3"]
    running_active = True
    cancelled_ids: list[str] = []
    retried_ids: list[str] = []
    history = [
        TaskQueueItem(
            task_id="asr:hist:fail-1",
            category="asr",
            state="failed",
            title="broken_clip.mp4",
            subtitle="SenseVoice",
            detail="decoder error",
            media_key="k_fail",
            can_retry=True,
            can_open=True,
        ),
        TaskQueueItem(
            task_id="asr:hist:ok-1",
            category="asr",
            state="completed",
            title="done_clip.mp4",
            subtitle="Qwen3-ASR",
            detail="识别完成（42 条字幕）",
            progress_ratio=1.0,
            media_key="k_done",
            can_open=True,
        ),
    ]

    def _provider() -> list[TaskQueueItem]:
        out: list[TaskQueueItem] = []
        if running_active:
            out.append(
                TaskQueueItem(
                    task_id="asr:active:job-1",
                    category="asr",
                    state="running",
                    title="live_stream.mp4",
                    subtitle="Qwen3-ASR-1.7B",
                    detail="实时流式识别中 · 35%",
                    progress_ratio=0.35,
                    media_key="k0",
                    can_cancel=True,
                    can_open=True,
                )
            )
        for idx, mk in enumerate(queued_order):
            out.append(
                TaskQueueItem(
                    task_id=f"asr:queue:{mk}",
                    category="asr",
                    state="queued",
                    title=f"queued_{mk}.mp4",
                    subtitle=f"folder/{mk}.mp4",
                    detail="等待串行识别",
                    media_key=mk,
                    queue_index=idx,
                    can_remove=True,
                    can_reorder=True,
                    can_open=True,
                )
            )
        out.extend(history)
        return out

    def _cancel(item: TaskQueueItem) -> bool:
        nonlocal running_active
        cancelled_ids.append(item.task_id)
        running_active = False
        return True

    def _remove(items: object) -> int:
        assert isinstance(items, (list, tuple))
        keys = {it.media_key for it in items if isinstance(it, TaskQueueItem) and it.media_key}
        before = len(queued_order)
        queued_order[:] = [k for k in queued_order if k not in keys]
        return before - len(queued_order)

    def _move(item: TaskQueueItem, target_index: int | None, delta: int) -> bool:
        if not item.media_key or item.media_key not in queued_order:
            return False
        cur = queued_order.index(item.media_key)
        dst = target_index if target_index is not None else cur + delta
        dst = max(0, min(len(queued_order) - 1, dst))
        if dst == cur:
            return False
        queued_order.pop(cur)
        queued_order.insert(dst, item.media_key)
        return True

    def _clear() -> int:
        n = len(queued_order)
        queued_order.clear()
        return n

    def _retry(item: TaskQueueItem) -> bool:
        if item.media_key:
            retried_ids.append(item.media_key)
            queued_order.append(item.media_key)
            return True
        return False

    ctrl = TaskQueueController(
        TaskQueueActions(
            snapshot_provider=_provider,
            cancel_task=_cancel,
            remove_queued_tasks=_remove,
            move_queued_task=_move,
            clear_queued_tasks=_clear,
            retry_task=_retry,
            clear_history=history.clear,
        )
    )
    snap = ctrl.refresh()
    assert snap.running_count == 1
    assert snap.queued_count == 3
    assert snap.completed_count == 1
    assert snap.failed_count == 1
    assert snap.total_active_badge_count == 4

    assert len(ctrl.filtered_items(state_filter="queued")) == 3
    assert [it.title for it in ctrl.filtered_items(state_filter="queued", query="k2")] == ["queued_k2.mp4"]

    # Move k3 to top -> order becomes [k3, k1, k2]
    k3_item = next(it for it in ctrl.snapshot.items if it.media_key == "k3")
    assert ctrl.move_queued_task(k3_item, target_index=0) is True
    assert queued_order == ["k3", "k1", "k2"]

    # Move k3 down by 1 -> [k1, k3, k2]
    k3_item = next(it for it in ctrl.snapshot.items if it.media_key == "k3")
    assert ctrl.move_queued_task(k3_item, delta=1) is True
    assert queued_order == ["k1", "k3", "k2"]

    # Remove k1
    k1_item = next(it for it in ctrl.snapshot.items if it.media_key == "k1")
    assert ctrl.remove_queued_tasks([k1_item]) == 1
    assert queued_order == ["k3", "k2"]

    # Retry failed item
    fail_item = next(it for it in ctrl.snapshot.items if it.state == "failed")
    assert ctrl.retry_task(fail_item) is True
    assert retried_ids == ["k_fail"]
    assert "k_fail" in queued_order

    # Cancel active & clear queue & clear history
    active_item = next(it for it in ctrl.snapshot.items if it.state == "running")
    assert ctrl.cancel_task(active_item) is True
    assert cancelled_ids == ["asr:active:job-1"]
    assert ctrl.clear_queued_tasks() == 3
    ctrl.clear_history()
    assert len(ctrl.snapshot.items) == 0
    assert ctrl.snapshot.total_active_badge_count == 0


def test_subtitle_controller_queue_management_and_active_job_guard(tmp_path: Path) -> None:
    paths = resolve_paths(channel="wield-sandbox", env={"WIELD_HOME": str(tmp_path / "home")})
    paths.ensure_dirs()
    store = MediaStore(paths.workspace / "workspace.db")
    root = tmp_path / "recs"
    root.mkdir()
    files = []
    for name in ("01_done.mp4", "02_a.mp4", "03_b.mp4", "04_c.mp4"):
        p = root / name
        p.write_bytes(b"mp4-" + name.encode("utf-8"))
        files.append(p)
    store.scan_directory(root)
    k_done, k_a, k_b, k_c = (compute_media_key(p) for p in files)

    # Pre-populate k_done as COMPLETED
    store.begin_transcription(k_done, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
    store.append_segments(k_done, [TranscriptSegment(0, 0, 2_000, "已有字幕内容")])
    store.finish_transcription(k_done, TranscriptStatus.COMPLETED)

    gw = _RecordingGatewayClient()
    ctrl = SubtitleStudioController(
        media_store=store,
        paths=paths,
        player=MockMediaPlayerBackend(),
        gateway_client=gw,
    )
    try:
        # skip_completed=True must skip k_done and preserve its existing transcript!
        added = ctrl.enqueue_batch_transcription([k_done, k_a, k_b], skip_completed=True, start_sse=False)
        assert added == 2
        assert len(gw.submitted) == 1
        assert gw.submitted[0][1] == k_a
        assert len(store.get_segments(k_done)) == 1
        assert [e.media_key for e in ctrl.list_asr_queue_entries()] == [k_b]

        # Starting another recording while k_a is active must ENQUEUE k_c instead of clobbering k_a!
        assert ctrl.start_transcription(k_c, start_sse=False) is None
        assert len(gw.submitted) == 1
        assert ctrl.asr_state.media_key == k_a
        assert [e.media_key for e in ctrl.list_asr_queue_entries()] == [k_b, k_c]

        # Reorder queue: move k_c to top -> [k_c, k_b]
        assert ctrl.move_asr_queue_item(k_c, target_index=0) is True
        assert [e.media_key for e in ctrl.list_asr_queue_entries()] == [k_c, k_b]

        # Remove k_b -> [k_c]
        assert ctrl.remove_from_asr_queue([k_b]) == 1
        assert [e.media_key for e in ctrl.list_asr_queue_entries()] == [k_c]

        # Complete k_a -> recorded in history & automatically starts k_c!
        job_a = gw.submitted[0][0].job_id
        ctrl.handle_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_COMPLETED,
                timestamp_utc="2026-12-08T00:00:01Z",
                sequence=1,
                payload=AsrJobCompletedEvent(
                    timestamp_utc="2026-12-08T00:00:01Z",
                    job_id=job_a,
                    media_key=k_a,
                    segment_count=5,
                    duration_ms=30_000,
                ),
            )
        )
        assert len(gw.submitted) == 2
        assert gw.submitted[1][1] == k_c
        assert any(h.media_key == k_a and h.status == "completed" for h in ctrl.list_asr_history())

        # Fail k_c -> recorded in history; retry_asr_media re-submits cleanly
        job_c = gw.submitted[1][0].job_id
        ctrl.handle_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_FAILED,
                timestamp_utc="2026-12-08T00:00:02Z",
                sequence=2,
                payload=AsrJobFailedEvent(
                    timestamp_utc="2026-12-08T00:00:02Z",
                    job_id=job_c,
                    error_message="oom",
                    cancelled=False,
                ),
            )
        )
        assert any(h.media_key == k_c and h.status == "failed" for h in ctrl.list_asr_history())
        assert ctrl.retry_asr_media(k_c, start_sse=False) is True
        assert len(gw.submitted) == 3
        assert gw.submitted[2][1] == k_c

        # Cancel active + clear queue cleanly
        assert ctrl.cancel_active_transcription(clear_queue=True) is True
        assert any(h.media_key == k_c and h.status == "cancelled" for h in ctrl.list_asr_history())

        # Single-task cancel (`clear_queue=False`) advances queue to next item & deduplicates late SSE cancel!
        ctrl.clear_asr_history()
        assert ctrl.enqueue_batch_transcription([k_a, k_b], start_sse=False) == 2
        active_job_a = gw.submitted[-1][0].job_id
        assert ctrl.asr_state.media_key == k_a
        assert ctrl.clear_media_transcript(k_a) == 0  # Active ASR cannot be cleared while running
        assert ctrl.delete_media_entries([k_a]) == 0  # Active ASR cannot be deleted while running

        assert ctrl.cancel_active_transcription(clear_queue=False) is True
        # Queue immediately advanced to k_b!
        assert ctrl.asr_state.active is True
        assert ctrl.asr_state.media_key == k_b
        assert len([h for h in ctrl.list_asr_history() if h.job_id == active_job_a]) == 1

        # Late gateway `ASR_JOB_FAILED(cancelled=True)` for old job_a MUST NOT duplicate history or clobber k_b!
        ctrl.handle_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_FAILED,
                timestamp_utc="2026-12-08T00:00:05Z",
                sequence=5,
                payload=AsrJobFailedEvent(
                    timestamp_utc="2026-12-08T00:00:05Z",
                    job_id=active_job_a,
                    error_message="cancelled",
                    cancelled=True,
                ),
            )
        )
        assert ctrl.asr_state.active is True
        assert ctrl.asr_state.media_key == k_b
        assert len([h for h in ctrl.list_asr_history() if h.job_id == active_job_a]) == 1

        # Unsubscribe returned by add_asr_state_listener works cleanly
        seen_states: list[bool] = []
        unsub = ctrl.add_asr_state_listener(lambda st: seen_states.append(st.active))
        unsub()
        ctrl.cancel_active_transcription(clear_queue=True)
        assert seen_states == []
    finally:
        ctrl.close()
        store.close()


def test_task_queue_controller_pause_resume_and_draining_snapshot() -> None:
    paused = False
    running = True
    pause_calls: list[bool] = []
    resume_calls = 0

    def _provider() -> list[TaskQueueItem]:
        out: list[TaskQueueItem] = []
        if running:
            out.append(
                TaskQueueItem(
                    task_id="asr:active:job-1",
                    category="asr",
                    state="running",
                    title="ep01.mp4",
                    detail="实时流式识别中 · 40%",
                    progress_ratio=0.4,
                    media_key="k1",
                    can_cancel=True,
                )
            )
        out.append(
            TaskQueueItem(
                task_id="asr:queue:k2",
                category="asr",
                state="queued",
                title="ep02.mp4",
                detail="已暂停 · 等待继续" if paused else "等待串行识别",
                media_key="k2",
                queue_index=0,
                can_remove=True,
                can_reorder=True,
            )
        )
        return out

    def _pause(stop_current: bool) -> bool:
        nonlocal paused, running
        pause_calls.append(stop_current)
        changed = (not paused) or (stop_current and running)
        paused = True
        if stop_current:
            running = False
        return changed

    def _resume() -> bool:
        nonlocal paused, running, resume_calls
        resume_calls += 1
        if not paused:
            return False
        paused = False
        running = True
        return True

    ctrl = TaskQueueController(
        TaskQueueActions(
            snapshot_provider=_provider,
            is_queue_paused=lambda: paused,
            pause_queue=_pause,
            resume_queue=_resume,
        )
    )
    snap0 = ctrl.refresh()
    assert snap0.queue_paused is False
    assert snap0.pausing_draining is False
    assert snap0.asr_running_count == 1
    assert snap0.asr_queued_count == 1

    # Graceful toggle -> draining state (paused=True, running=1)
    assert ctrl.toggle_queue_pause() is True
    assert pause_calls == [False]
    assert ctrl.snapshot.queue_paused is True
    assert ctrl.snapshot.pausing_draining is True

    # Immediate stop-current -> fully paused (paused=True, running=0)
    assert ctrl.pause_queue(stop_current=True) is True
    assert pause_calls == [False, True]
    assert ctrl.snapshot.queue_paused is True
    assert ctrl.snapshot.pausing_draining is False
    assert ctrl.snapshot.asr_running_count == 0

    # Toggle while paused -> resumes cleanly
    assert ctrl.toggle_queue_pause() is True
    assert resume_calls == 1
    assert ctrl.snapshot.queue_paused is False
    assert ctrl.snapshot.pausing_draining is False
    assert ctrl.snapshot.asr_running_count == 1

    # Helper snapshot builder matches exact pausing_draining invariant
    built = build_task_queue_snapshot(_provider(), queue_paused=True)
    assert built.queue_paused is True
    assert built.pausing_draining is True


def test_subtitle_controller_pause_graceful_immediate_requeue_guards_and_resume(tmp_path: Path) -> None:
    paths = resolve_paths(channel="wield-sandbox", env={"WIELD_HOME": str(tmp_path / "home")})
    paths.ensure_dirs()
    store = MediaStore(paths.workspace / "workspace.db")
    root = tmp_path / "batch"
    root.mkdir()
    files = []
    for name in ("01_a.mp4", "02_b.mp4", "03_c.mp4", "04_d.mp4", "05_e.mp4"):
        p = root / name
        p.write_bytes(b"mp4-" + name.encode("utf-8"))
        files.append(p)
    store.scan_directory(root)
    k_a, k_b, k_c, k_d, k_e = (compute_media_key(p) for p in files)

    gw = _RecordingGatewayClient()
    ctrl = SubtitleStudioController(
        media_store=store,
        paths=paths,
        player=MockMediaPlayerBackend(),
        gateway_client=gw,
    )
    try:
        # 1. Enqueue [k_a, k_b, k_c] -> k_a starts, [k_b, k_c] queued.
        assert ctrl.enqueue_batch_transcription([k_a, k_b, k_c], start_sse=False) == 3
        assert len(gw.submitted) == 1
        job_a = gw.submitted[0][0].job_id
        assert gw.submitted[0][1] == k_a
        assert [e.media_key for e in ctrl.list_asr_queue_entries()] == [k_b, k_c]

        # 2. Graceful pause (`stop_current=False`): active job keeps running, queue_paused=True.
        assert ctrl.pause_asr_queue(stop_current=False) is True
        assert ctrl.pause_asr_queue(stop_current=False) is False  # idempotent
        assert ctrl.is_asr_queue_paused is True
        assert ctrl.asr_state.active is True
        assert ctrl.asr_state.queue_paused is True
        assert gw.cancelled == []

        # Progress event while draining MUST propagate queue_paused=True.
        ctrl.handle_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_PROGRESS,
                timestamp_utc="2026-12-10T00:00:01Z",
                sequence=1,
                payload=AsrJobProgressEvent(
                    timestamp_utc="2026-12-10T00:00:01Z",
                    job_id=job_a,
                    progress_ratio=0.5,
                    processed_ms=30_000,
                    total_ms=60_000,
                ),
            )
        )
        assert ctrl.asr_state.queue_paused is True
        assert ctrl.asr_state.progress_ratio == pytest.approx(0.5)

        # Completing k_a while gracefully paused MUST NOT start k_b!
        ctrl.handle_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_COMPLETED,
                timestamp_utc="2026-12-10T00:00:02Z",
                sequence=2,
                payload=AsrJobCompletedEvent(
                    timestamp_utc="2026-12-10T00:00:02Z",
                    job_id=job_a,
                    media_key=k_a,
                    segment_count=4,
                    duration_ms=60_000,
                ),
            )
        )
        assert len(gw.submitted) == 1
        assert ctrl.asr_state.active is False
        assert ctrl.asr_state.queue_paused is True
        assert ctrl.asr_state.queue_length == 2
        assert [e.media_key for e in ctrl.list_asr_queue_entries()] == [k_b, k_c]

        # 3. Enqueue & retry while paused MUST append without starting or unpausing!
        assert ctrl.enqueue_batch_transcription([k_d], start_sse=False) == 1
        assert ctrl.retry_asr_media(k_e, start_sse=False) is True
        assert len(gw.submitted) == 1
        assert ctrl.is_asr_queue_paused is True
        assert ctrl.asr_state.active is False
        assert ctrl.asr_state.queue_paused is True
        assert [e.media_key for e in ctrl.list_asr_queue_entries()] == [k_b, k_c, k_d, k_e]

        # 4. Resume starts index-0 item (k_b) immediately and clears queue_paused.
        assert ctrl.resume_asr_queue(start_sse=False) is True
        assert ctrl.resume_asr_queue(start_sse=False) is False  # already unpaused & active
        assert ctrl.is_asr_queue_paused is False
        assert ctrl.asr_state.active is True
        assert ctrl.asr_state.queue_paused is False
        assert len(gw.submitted) == 2
        job_b = gw.submitted[1][0].job_id
        assert gw.submitted[1][1] == k_b
        assert [e.media_key for e in ctrl.list_asr_queue_entries()] == [k_c, k_d, k_e]

        # 5. Stream partial segments into active k_b, then trigger immediate pause (`stop_current=True`):
        #    MUST cancel gateway job, put k_b back at index 0, clear partial segments & FTS5 via
        #    `clear_transcript()` so status=UNTRANSCRIBED and segment_count=0 (leaving skip_completed=True
        #    intact), notify media_loaded_listeners for open k_b, record ZERO failure/cancel history,
        #    and suppress all late SSE events for job_b!
        ctrl.open_media(k_b, autoplay=False)
        reloaded_seg_counts: list[int] = []
        ctrl.add_media_loaded_listener(lambda _e, _p, segs: reloaded_seg_counts.append(len(segs)))
        for seg_idx, seg_text in ((0, "第一句流式字幕内容"), (1, "第二句流式字幕内容")):
            ctrl.handle_gateway_event(
                GatewayEvent(
                    event_type=GatewayEventKind.ASR_SEGMENT_READY,
                    timestamp_utc="2026-12-10T00:00:02Z",
                    sequence=3 + seg_idx,
                    payload=AsrSegmentReadyEvent(
                        timestamp_utc="2026-12-10T00:00:02Z",
                        job_id=job_b,
                        segment=TranscriptSegment(seg_idx, seg_idx * 2_000, (seg_idx + 1) * 2_000, seg_text),
                        progress_ratio=0.1 * (seg_idx + 1),
                        processed_ms=(seg_idx + 1) * 2_000,
                        total_ms=60_000,
                    ),
                )
            )
        assert len(store.get_segments(k_b)) == 2
        assert len(store.search_subtitles("流式字幕")) == 2
        assert len(ctrl.current_segments) == 2

        history_before = len(ctrl.list_asr_history())
        assert ctrl.pause_asr_queue(stop_current=True) is True
        assert ctrl.pause_asr_queue(stop_current=True) is False  # already paused & nothing active
        assert gw.cancelled == [job_b]
        assert ctrl.is_asr_queue_paused is True
        assert ctrl.asr_state.active is False
        assert ctrl.asr_state.queue_paused is True
        assert "当前任务已放回队首" in ctrl.asr_state.status_text
        assert [e.media_key for e in ctrl.list_asr_queue_entries()] == [k_b, k_c, k_d, k_e]
        assert len(ctrl.list_asr_history()) == history_before

        entry_b = store.get_media_file(k_b)
        assert entry_b is not None
        assert entry_b.transcript_status == TranscriptStatus.UNTRANSCRIBED
        assert entry_b.segment_count == 0
        assert store.get_segments(k_b) == []
        assert store.search_subtitles("流式字幕") == []
        assert ctrl.current_segments == ()
        assert reloaded_seg_counts and reloaded_seg_counts[-1] == 0

        # Late SSE events (segment, progress, failed/cancelled, completed) for finalized job_b are ignored!
        for seq, ev in (
            (
                10,
                GatewayEvent(
                    event_type=GatewayEventKind.ASR_SEGMENT_READY,
                    timestamp_utc="2026-12-10T00:00:03Z",
                    sequence=10,
                    payload=AsrSegmentReadyEvent(
                        timestamp_utc="2026-12-10T00:00:03Z",
                        job_id=job_b,
                        segment=TranscriptSegment(0, 0, 1_500, "迟到分片"),
                        progress_ratio=0.1,
                        processed_ms=1_500,
                        total_ms=60_000,
                    ),
                ),
            ),
            (
                11,
                GatewayEvent(
                    event_type=GatewayEventKind.ASR_JOB_FAILED,
                    timestamp_utc="2026-12-10T00:00:04Z",
                    sequence=11,
                    payload=AsrJobFailedEvent(
                        timestamp_utc="2026-12-10T00:00:04Z",
                        job_id=job_b,
                        error_message="cancelled",
                        cancelled=True,
                    ),
                ),
            ),
            (
                12,
                GatewayEvent(
                    event_type=GatewayEventKind.ASR_JOB_COMPLETED,
                    timestamp_utc="2026-12-10T00:00:05Z",
                    sequence=12,
                    payload=AsrJobCompletedEvent(
                        timestamp_utc="2026-12-10T00:00:05Z",
                        job_id=job_b,
                        media_key=k_b,
                        segment_count=1,
                        duration_ms=60_000,
                    ),
                ),
            ),
        ):
            del seq
            ctrl.handle_gateway_event(ev)

        assert len(ctrl.list_asr_history()) == history_before
        entry_b_after = store.get_media_file(k_b)
        assert entry_b_after is not None
        assert entry_b_after.transcript_status == TranscriptStatus.UNTRANSCRIBED
        assert store.get_segments(k_b) == []
        assert [e.media_key for e in ctrl.list_asr_queue_entries()] == [k_b, k_c, k_d, k_e]
        assert len(gw.submitted) == 2

        # Verify skip_completed=True still treats k_b as pending if re-enqueued after removal.
        assert ctrl.remove_from_asr_queue([k_b]) == 1
        assert ctrl.enqueue_batch_transcription([k_b], skip_completed=True, start_sse=False) == 1
        assert ctrl.move_asr_queue_item(k_b, target_index=0) is True
        assert [e.media_key for e in ctrl.list_asr_queue_entries()] == [k_b, k_c, k_d, k_e]

        # 6. Resume starts k_b first; then graceful pause + cancel_active(clear_queue=False) MUST NOT advance!
        assert ctrl.resume_asr_queue(start_sse=False) is True
        assert len(gw.submitted) == 3
        assert gw.submitted[2][1] == k_b
        assert ctrl.pause_asr_queue(stop_current=False) is True
        assert ctrl.cancel_active_transcription(clear_queue=False) is True
        assert len(gw.submitted) == 3  # k_c MUST NOT auto-start while paused!
        assert ctrl.asr_state.active is False
        assert ctrl.asr_state.queue_paused is True
        assert [e.media_key for e in ctrl.list_asr_queue_entries()] == [k_c, k_d, k_e]

        # 7. Explicit single-file start_transcription while paused runs k_e without unpausing [k_c, k_d]!
        job_e = ctrl.start_transcription(k_e, start_sse=False)
        assert job_e is not None
        assert ctrl.is_asr_queue_paused is True
        assert [e.media_key for e in ctrl.list_asr_queue_entries()] == [k_c, k_d]
        ctrl.handle_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_COMPLETED,
                timestamp_utc="2026-12-10T00:00:06Z",
                sequence=20,
                payload=AsrJobCompletedEvent(
                    timestamp_utc="2026-12-10T00:00:06Z",
                    job_id=job_e,
                    media_key=k_e,
                    segment_count=2,
                    duration_ms=20_000,
                ),
            )
        )
        assert ctrl.asr_state.active is False
        assert ctrl.is_asr_queue_paused is True
        assert [e.media_key for e in ctrl.list_asr_queue_entries()] == [k_c, k_d]

        # 8. clear_asr_queue() while idle resets paused state cleanly!
        assert ctrl.clear_asr_queue() == 2
        assert ctrl.is_asr_queue_paused is False
        assert ctrl.asr_state.queue_paused is False
        assert ctrl.asr_state.queue_length == 0

        # 9. cancel_active_transcription(clear_queue=True) while active+paused also resets paused state!
        assert ctrl.enqueue_batch_transcription([k_c, k_d], start_sse=False) == 2
        assert ctrl.pause_asr_queue(stop_current=False) is True
        assert ctrl.cancel_active_transcription(clear_queue=True) is True
        assert ctrl.is_asr_queue_paused is False
        assert ctrl.asr_state.queue_paused is False
        assert ctrl.list_asr_queue_entries() == []
    finally:
        ctrl.close()
        store.close()


def test_subtitle_controller_pause_empty_exit_paths_and_mid_submit_races(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression coverage for empty-queue pause auto-reset and mid-submit/queue-dispatch races."""
    paths = resolve_paths(channel="wield-sandbox", env={"WIELD_HOME": str(tmp_path / "home")})
    paths.ensure_dirs()
    store = MediaStore(paths.workspace / "workspace.db")
    root = tmp_path / "races"
    root.mkdir()
    files = []
    for name in ("01_r.mp4", "02_r.mp4", "03_r.mp4"):
        p = root / name
        p.write_bytes(b"mp4-" + name.encode("utf-8"))
        files.append(p)
    store.scan_directory(root)
    k1, k2, k3 = (compute_media_key(p) for p in files)

    gw = _RecordingGatewayClient()
    ctrl = SubtitleStudioController(
        media_store=store,
        paths=paths,
        player=MockMediaPlayerBackend(),
        gateway_client=gw,
    )
    try:
        # (a) Idle + empty queue: pause_asr_queue MUST return False and never latch queue_paused=True.
        assert ctrl.pause_asr_queue(stop_current=False) is False
        assert ctrl.pause_asr_queue(stop_current=True) is False
        assert ctrl.is_asr_queue_paused is False
        assert ctrl.asr_state.queue_paused is False

        # (b) Solo active job paused -> completes -> auto-resets queue_paused=False!
        j1 = ctrl.start_transcription(k1, start_sse=False)
        assert j1 is not None
        assert ctrl.pause_asr_queue(stop_current=False) is True
        assert ctrl.is_asr_queue_paused is True
        ctrl.handle_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_COMPLETED,
                timestamp_utc="2026-12-10T01:00:00Z",
                sequence=1,
                payload=AsrJobCompletedEvent(
                    timestamp_utc="2026-12-10T01:00:00Z",
                    job_id=j1,
                    media_key=k1,
                    segment_count=1,
                    duration_ms=10_000,
                ),
            )
        )
        assert ctrl.is_asr_queue_paused is False
        assert ctrl.asr_state.queue_paused is False

        # (c) Solo active job paused -> fails -> auto-resets queue_paused=False!
        j2 = ctrl.start_transcription(k2, start_sse=False)
        assert j2 is not None
        assert ctrl.pause_asr_queue(stop_current=False) is True
        ctrl.handle_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_FAILED,
                timestamp_utc="2026-12-10T01:00:01Z",
                sequence=2,
                payload=AsrJobFailedEvent(
                    timestamp_utc="2026-12-10T01:00:01Z",
                    job_id=j2,
                    error_message="boom",
                    cancelled=False,
                ),
            )
        )
        assert ctrl.is_asr_queue_paused is False
        assert ctrl.asr_state.queue_paused is False

        # (d) Solo active job paused -> cancel_active_transcription(clear_queue=False) -> auto-resets!
        j3 = ctrl.start_transcription(k2, start_sse=False)
        assert j3 is not None
        assert ctrl.pause_asr_queue(stop_current=False) is True
        assert ctrl.cancel_active_transcription(clear_queue=False) is True
        assert ctrl.is_asr_queue_paused is False
        assert ctrl.asr_state.queue_paused is False

        # (e) Emptying a paused idle queue via remove_from_asr_queue resets queue_paused=False!
        assert ctrl.enqueue_batch_transcription([k2], start_sse=False) == 1
        assert ctrl.pause_asr_queue(stop_current=True) is True
        assert ctrl.is_asr_queue_paused is True
        assert ctrl.remove_from_asr_queue([k2]) == 1
        assert ctrl.is_asr_queue_paused is False
        assert ctrl.asr_state.queue_paused is False

        # (f) Emptying a paused idle queue via delete_media_entries resets queue_paused=False!
        assert ctrl.enqueue_batch_transcription([k3], start_sse=False) == 1
        assert ctrl.pause_asr_queue(stop_current=True) is True
        assert ctrl.is_asr_queue_paused is True
        assert ctrl.delete_media_entries([k3]) == 1
        assert ctrl.is_asr_queue_paused is False
        assert ctrl.asr_state.queue_paused is False

        # (g) Mid-submit race #1: pause_asr_queue(stop_current=True) fires during store.begin_transcription!
        orig_begin = store.begin_transcription
        fired_begin_race = False

        def _racy_begin(mk: str, eng: AsrEngineKind | str, mid: str) -> None:
            nonlocal fired_begin_race
            orig_begin(mk, eng, mid)
            if not fired_begin_race:
                fired_begin_race = True
                ctrl.pause_asr_queue(stop_current=True)

        with monkeypatch.context() as mp:
            mp.setattr(store, "begin_transcription", _racy_begin)
            assert ctrl.start_transcription(k2, start_sse=False) is None
        assert fired_begin_race is True
        assert ctrl.asr_state.active is False
        assert ctrl.is_asr_queue_paused is True
        assert [e.media_key for e in ctrl.list_asr_queue_entries()] == [k2]
        entry_k2 = store.get_media_file(k2)
        assert entry_k2 is not None and entry_k2.transcript_status == TranscriptStatus.UNTRANSCRIBED
        assert ctrl.clear_asr_queue() == 1

        # (h) Mid-submit race #2: pause_asr_queue(stop_current=True) fires during submit_asr_job
        #     AND gateway returns a DIFFERENT resolved_job_id -> finalized + cancelled, late SSE ignored!
        class _RewritingRacyGateway(_RecordingGatewayClient):
            def submit_asr_job(self, request: AsrJobRequest, *, media_key: str = "") -> AsrJobProgress:
                self.submitted.append((request, media_key))
                ctrl.pause_asr_queue(stop_current=True)
                return AsrJobProgress(
                    job_id="gw-assigned-999",
                    status=TranscriptStatus.RUNNING,
                    progress_ratio=0.0,
                )

        racy_gw = _RewritingRacyGateway()
        ctrl._gateway_client = racy_gw
        hist_before = len(ctrl.list_asr_history())
        assert ctrl.start_transcription(k2, start_sse=False) is None
        assert "gw-assigned-999" in racy_gw.cancelled
        assert ctrl.asr_state.active is False
        assert ctrl.is_asr_queue_paused is True
        assert "当前任务已放回队首" in ctrl.asr_state.status_text
        # Late cancelled event with gateway-assigned ID MUST be suppressed cleanly!
        ctrl.handle_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_FAILED,
                timestamp_utc="2026-12-10T01:00:09Z",
                sequence=99,
                payload=AsrJobFailedEvent(
                    timestamp_utc="2026-12-10T01:00:09Z",
                    job_id="gw-assigned-999",
                    error_message="cancelled",
                    cancelled=True,
                ),
            )
        )
        assert len(ctrl.list_asr_history()) == hist_before
        assert "当前任务已放回队首" in ctrl.asr_state.status_text
        assert ctrl.clear_asr_queue() == 1

        # (i) Readiness failure during _advance_asr_queue MUST requeue next_key at index 0 & emit state!
        unready_ctrl = SubtitleStudioController(
            media_store=store,
            paths=paths,
            player=MockMediaPlayerBackend(),
            gateway_client=None,
            readiness_checker=lambda: DependencyReadiness(missing_for_asr=("ffmpeg-essentials",)),
        )
        try:
            state_events: list[int] = []
            unready_ctrl.add_asr_state_listener(lambda st: state_events.append(st.queue_length))
            assert unready_ctrl.enqueue_batch_transcription([k1, k2], start_sse=False) == 2
            assert [e.media_key for e in unready_ctrl.list_asr_queue_entries()] == [k1, k2]
            assert unready_ctrl.asr_state.active is False
            assert unready_ctrl.asr_state.queue_length == 2
            assert state_events and state_events[-1] == 2
        finally:
            unready_ctrl.close()
    finally:
        ctrl.close()
        store.close()


# =============================================================================
# 2. Pure-Python Missing-Source Subtitle Cache & Compaction Tests
# =============================================================================


def test_media_store_missing_source_cache_summary_clear_purge_and_compact(tmp_path: Path) -> None:
    paths = resolve_paths(channel="wield-sandbox", env={"WIELD_HOME": str(tmp_path / "home")})
    paths.ensure_dirs()
    db_file = paths.workspace / "workspace.db"
    store = MediaStore(db_file)
    root = tmp_path / "videos"
    root.mkdir()
    keep_vid = root / "keep_video.mp4"
    deleted_vid = root / "deleted_video.mp4"
    keep_vid.write_bytes(b"KEEP")
    deleted_vid.write_bytes(b"DEL")
    store.scan_directory(root)
    k_keep = compute_media_key(keep_vid)
    k_del = compute_media_key(deleted_vid)

    store.begin_transcription(k_keep, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
    store.append_segments(k_keep, [TranscriptSegment(0, 0, 3_000, "保留视频的缓存字幕")])
    store.finish_transcription(k_keep, TranscriptStatus.COMPLETED)

    store.begin_transcription(k_del, AsrEngineKind.QWEN3_ASR_TORCH, "qwen3-asr-1.7b-hf")
    store.append_segments(
        k_del,
        [
            TranscriptSegment(0, 0, 2_000, "已删除源视频的孤立字幕缓存"),
            TranscriptSegment(1, 2_000, 5_000, "删除后依然可以导出并手动清理"),
        ],
    )
    store.finish_transcription(k_del, TranscriptStatus.COMPLETED)

    # Place a dummy temp file in paths.cache
    (paths.cache / "temp_probe.tmp").write_bytes(b"T" * 4096)

    # Simulate user deleting the source video file outside Wield without rescanning
    deleted_vid.unlink()

    ctrl = SubtitleStudioController(
        media_store=store,
        paths=paths,
        player=MockMediaPlayerBackend(),
        gateway_client=_RecordingGatewayClient(),
    )
    try:
        summary = ctrl.summarize_subtitle_cache()
        assert summary.db_path is not None and summary.db_path.resolve() == db_file.resolve()
        assert summary.db_bytes > 0
        assert summary.cache_dir_bytes == 4096
        assert summary.total_media_count == 2
        assert summary.cached_transcript_count == 2
        assert summary.total_segment_count == 3
        assert summary.missing_source_count == 1
        assert summary.missing_source_transcript_count == 1
        assert summary.missing_source_text_bytes > 0

        missing_list = ctrl.list_cached_transcripts(only_missing_source=True)
        assert [e.media_key for e in missing_list] == [k_del]
        assert missing_list[0].source_exists is False
        assert missing_list[0].segment_count == 2

        # Export SRT even after source video deletion
        exported = ctrl.export_media_subtitles(k_del, output_path=tmp_path / "rescued.srt", fmt="srt")
        assert "孤立字幕缓存" in exported.read_text(encoding="utf-8")

        # Clear transcript on kept video: segments & FTS5 removed, media row preserved!
        cleared = ctrl.clear_media_transcript(k_keep)
        assert cleared == 1
        kept_entry = store.get_media_file(k_keep)
        assert kept_entry is not None
        assert kept_entry.transcript_status == TranscriptStatus.UNTRANSCRIBED
        assert kept_entry.segment_count == 0
        assert store.search_subtitles("保留视频") == []

        # Purge missing-source records with VACUUM
        purged = ctrl.purge_missing_source_media(vacuum=True)
        assert purged == 1
        assert store.get_media_file(k_del) is None
        assert store.search_subtitles("孤立字幕") == []
        assert ctrl.summarize_subtitle_cache().missing_source_count == 0

        # Clear temporary cache dir
        reclaimed = ctrl.clear_temp_cache_dir()
        assert reclaimed == 4096
        assert ctrl.summarize_subtitle_cache().cache_dir_bytes == 0
    finally:
        ctrl.close()
        store.close()


# =============================================================================
# 3. Offscreen GUI Tests (Isolated Child Process, Zero Top-Level PySide6)
# =============================================================================


def _gui_case_task_queue_overwrite_guard_cache_dialog_and_compact_sidebar(tmp_path: Path) -> None:
    from PySide6.QtCore import QCoreApplication, QItemSelectionModel
    from PySide6.QtWidgets import QApplication

    from wield.core.glossary_store import GlossaryStore
    from wield.platform import NullWindowChromeBackend
    from wield.tools.settings_center.panel import SettingsCenterPanel
    from wield.tools.subtitle_studio.module import BatchOverwriteChoice, SubtitleStudioModule
    from wield.tools.task_queue.module import TaskQueueModule
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench.main_dock import MainDockWindow

    app = QApplication.instance()
    if app is None:
        app = QApplication(["wield-test-task-queue"])

    paths = resolve_paths(channel="wield-sandbox", env={"WIELD_HOME": str(tmp_path / "home")})
    paths.ensure_dirs()
    db_path = paths.workspace / "workspace.db"
    store = MediaStore(db_path)
    glossary_store = GlossaryStore(db_path)
    root = tmp_path / "streams"
    root.mkdir()
    vid_done = root / "already_done.mp4"
    vid_new = root / "fresh_clip.mp4"
    vid_gone = root / "deleted_clip.mp4"
    vid_done.write_bytes(b"DONE")
    vid_new.write_bytes(b"NEW")
    vid_gone.write_bytes(b"GONE")
    store.scan_directory(root)
    k_done = compute_media_key(vid_done)
    k_new = compute_media_key(vid_new)
    k_gone = compute_media_key(vid_gone)

    store.begin_transcription(k_done, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
    store.append_segments(k_done, [TranscriptSegment(0, 0, 2_000, "珍贵的旧字幕")])
    store.finish_transcription(k_done, TranscriptStatus.COMPLETED)

    store.begin_transcription(k_gone, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
    store.append_segments(k_gone, [TranscriptSegment(0, 0, 2_000, "已删源视频的缓存字幕")])
    store.finish_transcription(k_gone, TranscriptStatus.COMPLETED)
    vid_gone.unlink()

    overwrite_prompts: list[str] = []
    allow_overwrite = False
    batch_choice: BatchOverwriteChoice = "cancel"
    batch_prompts: list[tuple[int, int]] = []

    def _confirm_single(entry: MediaFileEntry) -> bool:
        overwrite_prompts.append(entry.media_key)
        return allow_overwrite

    def _confirm_batch(total: int, completed: int) -> BatchOverwriteChoice:
        batch_prompts.append((total, completed))
        return batch_choice

    gw = _RecordingGatewayClient()
    theme = WieldTheme(mode="light", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    dock = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend())
    studio = SubtitleStudioModule(
        media_store=store,
        glossary_store=glossary_store,
        theme=theme,
        paths=paths,
        player=MockMediaPlayerBackend(),
        gateway_client=gw,
        confirm_overwrite_handler=_confirm_single,
        confirm_batch_overwrite_handler=_confirm_batch,
        confirm_cache_action_handler=lambda _t, _m: True,
    )
    studio.register_on(dock, position="top")

    # (a) Compact left sidebar check: icon buttons in header, NO stacked 2-row filter chip grid!
    left = studio.left_sidebar
    assert left.add_root_button is not None
    assert left.filter_button is not None
    assert left.rescan_button is not None
    filter_menu = left.build_filter_menu()
    menu_texts = [act.text() for act in filter_menu.actions() if not act.isSeparator()]
    assert "全部" in menu_texts and "已转写" in menu_texts and "字幕缓存与失效记录管理..." in menu_texts
    filter_menu.deleteLater()

    assert left.set_status_filter(TranscriptStatus.COMPLETED) == 2
    assert left.filter_button.isChecked() is True
    assert left.active_filter_pill.text() == "已转写 ×"
    left.active_filter_pill.click()
    QCoreApplication.processEvents()
    assert left.current_status_filter is None
    assert left.filter_button.isChecked() is False

    # Right-click context menu exposes cache clearing & library removal actions
    done_entry = store.get_media_file(k_done)
    assert done_entry is not None
    ctx = left.build_file_context_menu(done_entry)
    ctx_texts = [act.text() for act in ctx.actions() if not act.isSeparator()]
    assert "清除此视频字幕缓存" in ctx_texts
    assert "从字幕库中移除此记录" in ctx_texts
    ctx.deleteLater()

    # (b) Single-file overwrite confirmation guard
    studio.open_media(k_done, autoplay=False)
    QCoreApplication.processEvents()
    studio.right_sidebar.transcribe_clicked.emit()
    QCoreApplication.processEvents()
    assert overwrite_prompts == [k_done]
    assert len(gw.submitted) == 0, "Cancelling overwrite prompt MUST NOT submit ASR or wipe existing subtitles"
    assert len(store.get_segments(k_done)) == 1

    # (c) Batch overwrite confirmation: cancel -> 0; skip -> only k_new!
    left.batch_transcribe_requested.emit([k_done, k_new])
    QCoreApplication.processEvents()
    assert batch_prompts == [(2, 1)]
    assert len(gw.submitted) == 0

    batch_choice = "skip"
    left.batch_transcribe_requested.emit([k_done, k_new])
    QCoreApplication.processEvents()
    assert len(gw.submitted) == 1
    assert gw.submitted[0][1] == k_new
    assert len(store.get_segments(k_done)) == 1

    # (d) Confirmed overwrite while k_new is active safely ENQUEUES k_done without clobbering k_new!
    allow_overwrite = True
    studio.right_sidebar.transcribe_clicked.emit()
    QCoreApplication.processEvents()
    assert len(gw.submitted) == 1
    assert [e.media_key for e in studio.controller.list_asr_queue_entries()] == [k_done]

    # (e) TaskQueueModule GUI: displays running + queued items, allows removal & clear
    opened_targets: list[str] = []

    def _collect_items() -> list[TaskQueueItem]:
        out: list[TaskQueueItem] = []
        st, entry, _eng, _mid = studio.controller.active_asr_context()
        if st.active:
            out.append(
                TaskQueueItem(
                    task_id=f"asr:active:{st.job_id}",
                    category="asr",
                    state="running",
                    title=entry.display_name if entry else st.media_key,
                    media_key=st.media_key,
                    can_cancel=True,
                    can_open=True,
                )
            )
        for q in studio.controller.list_asr_queue_entries():
            out.append(
                TaskQueueItem(
                    task_id=f"asr:queue:{q.media_key}",
                    category="asr",
                    state="queued",
                    title=q.display_name,
                    media_key=q.media_key,
                    queue_index=q.queue_index,
                    can_remove=True,
                    can_reorder=True,
                    can_open=True,
                )
            )
        return out

    tq = TaskQueueModule(
        theme=theme,
        actions=TaskQueueActions(
            snapshot_provider=_collect_items,
            remove_queued_tasks=lambda items: studio.controller.remove_from_asr_queue(
                [it.media_key for it in items if it.media_key]
            ),
            open_task_target=lambda item: opened_targets.append(item.task_id),
        ),
        confirm_handler=lambda _t, _m: True,
    )
    tq.register_on(dock, position="bottom")
    tq.refresh()
    QCoreApplication.processEvents()
    assert tq.panel.list_model.rowCount() == 2

    # Select queued row (#1) and click Remove -> queue empties cleanly
    sel = tq.panel.list_view.selectionModel()
    assert sel is not None
    sel.select(tq.panel.list_model.index(1, 0), QItemSelectionModel.SelectionFlag.ClearAndSelect)
    QCoreApplication.processEvents()
    assert tq.panel.remove_button.isEnabled() is True
    tq.panel.remove_button.click()
    QCoreApplication.processEvents()
    assert studio.controller.list_asr_queue_entries() == []
    assert tq.panel.list_model.rowCount() == 1

    # (e2) In-place dataChanged on progress update (no modelReset!) & safe widget teardown before theme switch
    reset_events: list[int] = []
    tq.panel.list_model.modelReset.connect(lambda: reset_events.append(1))
    tq.refresh()
    QCoreApplication.processEvents()
    assert reset_events == [], "Same task_id order update must emit dataChanged without resetting scroll/model"

    # (e3) Managed status_bar badge is NOT clobbered by gateway SSE AsrJobStartedEvent
    from wield.sdk.events import AsrJobStartedEvent

    dock.status_bar.set_jobs_badge_managed(True)
    dock.status_bar.set_active_jobs(7, tooltip="运行中 1 · 等待队列 6")
    dock.status_bar.apply_gateway_event(
        GatewayEvent(
            event_type=GatewayEventKind.ASR_JOB_STARTED,
            timestamp_utc="2026-12-08T00:00:00Z",
            sequence=99,
            payload=AsrJobStartedEvent(
                timestamp_utc="2026-12-08T00:00:00Z",
                job_id="gw-job-1",
                media_path="x.mp4",
            ),
        )
    )
    assert dock.status_bar.active_job_count == 7
    assert "等待队列 6" in dock.status_bar.jobs_button.toolTip()

    # (f) SubtitleCacheManagerDialog lists missing-source video and purges it cleanly;
    # deleting open media clears UI AND refreshes glossary hotword indicator!
    gset = glossary_store.create_glossary("声优测试词表")
    glossary_store.add_entry(gset.glossary_id, source_term="羊宮妃那", target_term="羊宫妃那")
    glossary_store.bind_glossary(scope_kind="media", scope_key=k_gone, glossary_id=gset.glossary_id)
    studio.refresh_glossaries()
    studio.open_media(k_gone, autoplay=False)
    QCoreApplication.processEvents()
    assert studio.right_sidebar.subtitle_model.rowCount() == 1
    assert studio.right_sidebar.hotwords_button.property("active") is True
    dlg = studio.open_cache_manager()
    try:
        assert "workspace.db" in dlg.db_path_label.text()
        assert dlg.entry_list.count() == 1
        assert "deleted_clip.mp4" in dlg.entry_list.item(0).text()
        dlg.purge_missing_button.click()
        QCoreApplication.processEvents()
        assert dlg.entry_list.count() == 0
        assert store.get_media_file(k_gone) is None
        assert studio.right_sidebar.subtitle_model.rowCount() == 0
        assert studio.right_sidebar.hotwords_button.property("active") is False
    finally:
        dlg.close()
        dlg.deleteLater()

    # (g) SettingsCenter storage page displays workspace.db and routes to subtitle_studio:cache
    settings_panel = SettingsCenterPanel(paths=paths, theme=theme)
    routed: list[str] = []
    settings_panel.open_module_requested.connect(routed.append)
    assert settings_panel.workspace_db_field.text().endswith("workspace.db")
    settings_panel.manage_subtitle_cache_button.click()
    QCoreApplication.processEvents()
    assert routed == ["subtitle_studio:cache"]

    settings_panel.close()
    settings_panel.deleteLater()
    tq.close()
    tq.panel.deleteLater()
    tq.sidebar.deleteLater()
    QCoreApplication.processEvents()
    # Theme switch after TaskQueue widgets destroyed MUST NOT raise RuntimeError!
    theme.set_mode("dark")
    QCoreApplication.processEvents()
    studio.close()
    dock.force_close()
    dock.deleteLater()
    glossary_store.close()
    store.close()


def _exec_gui_case_in_subprocess(func_name: str, tmp_path: Path) -> None:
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
        "spec = importlib.util.spec_from_file_location('_wield_task_queue_gui_child', sys.argv[1])\n"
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


def _gui_case_task_queue_pause_resume_and_requeue(tmp_path: Path) -> None:
    from PySide6.QtCore import QCoreApplication
    from PySide6.QtWidgets import QApplication

    from wield.platform import NullWindowChromeBackend
    from wield.workbench.app_shell import WieldDesktopShell

    app = QApplication.instance()
    if app is None:
        app = QApplication(["wield-test-task-queue-pause"])

    paths = resolve_paths(channel="wield-sandbox", env={"WIELD_HOME": str(tmp_path / "home")})
    paths.ensure_dirs()
    root = tmp_path / "streams"
    root.mkdir()
    clips = []
    for name in ("01_ep.mp4", "02_ep.mp4", "03_ep.mp4"):
        p = root / name
        p.write_bytes(b"MP4-" + name.encode("utf-8"))
        clips.append(p)

    shell = WieldDesktopShell(
        paths=paths,
        hide_on_close=True,
        chrome_backend=NullWindowChromeBackend(),
        backdrop="none",
        auto_start_gateway=False,
    )
    gw = _RecordingGatewayClient()
    try:
        studio = shell.subtitle_studio
        studio_ctrl = studio.controller
        studio_ctrl._gateway_client = gw
        studio_ctrl._injected_gateway = True
        studio_ctrl.scan_root_sync(root)
        k1, k2, k3 = (compute_media_key(p) for p in clips)

        # Idle state: pause buttons disabled, paused banner hidden.
        tq_panel = shell.task_queue.panel
        tq_sidebar = shell.task_queue.sidebar
        right_sb = studio.right_sidebar
        status_bar = shell.main_dock.status_bar
        shell.main_dock.activate_module("task_queue")
        QCoreApplication.processEvents()
        assert tq_panel.pause_resume_button.isEnabled() is False
        assert tq_sidebar.pause_resume_button.isEnabled() is False
        assert tq_panel.paused_banner.isVisible() is False

        # Enqueue 3 recordings -> k1 active, [k2, k3] queued.
        assert studio_ctrl.enqueue_batch_transcription([k1, k2, k3], start_sse=False) == 3
        shell._refresh_task_queue_and_badge(force_panel_refresh=True)
        QCoreApplication.processEvents()
        assert len(gw.submitted) == 1
        assert gw.submitted[0][1] == k1
        assert tq_panel.pause_resume_button.isEnabled() is True
        assert tq_panel.pause_resume_button.text() == "暂停队列"
        assert tq_sidebar.pause_resume_button.isEnabled() is True
        assert tq_sidebar.pause_resume_button.text() == "暂停队列"
        assert right_sb.progress_box.isHidden() is False
        assert right_sb.pause_queue_button.text() == "暂停"
        assert "队列已暂停" not in status_bar.jobs_button.toolTip()

        # 1. Click TaskQueuePanel header `暂停队列` -> graceful draining pause!
        tq_panel.pause_resume_button.click()
        QCoreApplication.processEvents()
        assert studio_ctrl.is_asr_queue_paused is True
        assert studio_ctrl.asr_state.active is True
        assert tq_panel.pause_resume_button.text() == "继续队列"
        assert tq_sidebar.pause_resume_button.text() == "继续队列"
        assert "当前收尾中" in tq_sidebar.asr_stat_label.text()
        assert tq_panel.paused_banner.isHidden() is False
        assert "当前识别完成后将停止继续派发" in tq_panel.paused_banner_label.text()
        assert tq_panel.stop_requeue_button.isHidden() is False
        assert right_sb.pause_queue_button.text() == "继续"
        assert "当前完成后暂停" in right_sb.progress_label.full_text()
        assert right_sb.progress_label.toolTip() == right_sb.progress_label.full_text()
        assert "（队列已暂停）" in status_bar.jobs_button.toolTip()

        # Geometry & zero-overlap checks at 960x640 (panel header, banner, narrow 180px sidebar, 240px right sidebar)
        shell.main_dock.resize(960, 640)
        shell.main_dock.show()
        QCoreApplication.processEvents()
        assert tq_panel.minimumSizeHint().width() <= tq_panel.width()
        header_widgets = (
            tq_panel._title_label,
            tq_panel.search_input,
            tq_panel.pause_resume_button,
            tq_panel._clear_history_btn,
            tq_panel._refresh_btn,
        )
        for idx, widget in enumerate(header_widgets):
            geom = widget.geometry()
            if idx > 0:
                prev_geom = header_widgets[idx - 1].geometry()
                assert prev_geom.right() < geom.left(), (
                    f"Header overlap at 960x640: {header_widgets[idx - 1].objectName()} vs {widget.objectName()}"
                )
            if widget is not tq_panel.search_input:
                assert geom.width() >= widget.sizeHint().width()
        assert tq_panel.paused_banner_label.geometry().right() < tq_panel.stop_requeue_button.geometry().left()
        assert tq_panel.stop_requeue_button.geometry().right() < tq_panel.banner_resume_button.geometry().left()
        assert tq_panel.stop_requeue_button.height() >= 32
        assert tq_panel.banner_resume_button.height() >= 32
        assert tq_sidebar.asr_stat_label.wordWrap() is True
        assert tq_sidebar.minimumSizeHint().width() <= 180

        # Switch to subtitle_studio at 960x640 and verify 240px right sidebar progress card geometry
        shell.main_dock.activate_module("subtitle_studio")
        right_sb.resize(240, 560)
        QCoreApplication.processEvents()
        assert right_sb.minimumSizeHint().width() <= 240
        assert right_sb.pause_queue_button.height() >= 32
        assert right_sb.manage_queue_button.height() >= 32
        assert right_sb.pause_queue_button.width() >= right_sb.pause_queue_button.sizeHint().width()
        assert right_sb.manage_queue_button.width() >= right_sb.manage_queue_button.sizeHint().width()
        assert right_sb.progress_label.geometry().bottom() < right_sb.pause_queue_button.geometry().top()
        assert right_sb.pause_queue_button.geometry().right() < right_sb.manage_queue_button.geometry().left()
        shell.main_dock.activate_module("task_queue")
        QCoreApplication.processEvents()

        # Check item details in TaskQueuePanel reflect draining/paused state.
        items_draining = list(shell.task_queue.controller.snapshot.items)
        running_item = next(it for it in items_draining if it.state == "running")
        queued_items = [it for it in items_draining if it.state == "queued"]
        assert "当前完成后暂停" in running_item.detail
        assert all(it.detail == "已暂停 · 等待继续" for it in queued_items)

        # 2. Click `立即停止当前并放回队首` -> cancels k1, puts k1 at index 0, switches banner to fully paused!
        job1 = gw.submitted[0][0].job_id
        tq_panel.stop_requeue_button.click()
        QCoreApplication.processEvents()
        assert gw.cancelled == [job1]
        assert studio_ctrl.asr_state.active is False
        assert studio_ctrl.is_asr_queue_paused is True
        assert [e.media_key for e in studio_ctrl.list_asr_queue_entries()] == [k1, k2, k3]
        assert tq_panel.paused_banner.isHidden() is False
        assert "剩余 3 项等待任务保留原顺序" in tq_panel.paused_banner_label.text()
        assert tq_panel.stop_requeue_button.isHidden() is True
        assert "已暂停 · 排队 3" in tq_sidebar.asr_stat_label.text()
        assert right_sb.progress_box.isHidden() is False
        assert "队列已暂停 · 剩余 3" in right_sb.progress_label.full_text()
        assert right_sb.progress_label.toolTip() == right_sb.progress_label.full_text()
        assert right_sb.progress_bar.maximum() == 100
        assert right_sb.progress_bar.value() == 0
        assert "（队列已暂停）" in status_bar.jobs_button.toolTip()

        # 3. Click SubtitleRightSidebar quick `继续` -> resumes k1 (index 0) and hides paused banner!
        right_sb.pause_queue_button.click()
        shell._refresh_task_queue_and_badge(force_panel_refresh=True)
        QCoreApplication.processEvents()
        assert studio_ctrl.is_asr_queue_paused is False
        assert studio_ctrl.asr_state.active is True
        assert len(gw.submitted) == 2
        assert gw.submitted[1][1] == k1
        assert [e.media_key for e in studio_ctrl.list_asr_queue_entries()] == [k2, k3]
        assert tq_panel.paused_banner.isHidden() is True
        assert tq_panel.pause_resume_button.text() == "暂停队列"
        assert right_sb.pause_queue_button.text() == "暂停"
        assert "队列已暂停" not in status_bar.jobs_button.toolTip()

        # 4. Click TaskQueueSidebar `暂停队列` then banner `继续队列` round-trip!
        tq_sidebar.pause_resume_button.click()
        QCoreApplication.processEvents()
        assert studio_ctrl.is_asr_queue_paused is True
        assert tq_panel.paused_banner.isHidden() is False
        tq_panel.banner_resume_button.click()
        QCoreApplication.processEvents()
        assert studio_ctrl.is_asr_queue_paused is False
        assert tq_panel.paused_banner.isHidden() is True
    finally:
        shell.close_all()


@pytest.mark.gui
def test_task_queue_overwrite_guard_cache_dialog_and_compact_sidebar_gui(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess("_gui_case_task_queue_overwrite_guard_cache_dialog_and_compact_sidebar", tmp_path)


@pytest.mark.gui
def test_task_queue_pause_resume_and_requeue_gui(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess("_gui_case_task_queue_pause_resume_and_requeue", tmp_path)
