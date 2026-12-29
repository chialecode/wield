"""Real-process loopback tests across real `asr_worker.py --daemon`, warm slots, and subtitle store."""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Mapping
import json
from pathlib import Path
import sys
import time
from typing import Any

import psutil

from wield.core.config import WieldConfig
from wield.core.media_store import MediaStore, compute_media_key
from wield.core.paths import resolve_paths
from wield.gateway import (
    ArbitratorSlotState,
    AsrService,
    ComponentEnvManager,
    GatewayConfig,
    GatewayEventBus,
    GlobalVramReading,
    HardwareTelemetryProvider,
    PerSlotJobManager,
    ProcessGpuMemory,
    SubprocessAsrWorkerRunner,
    VramArbitrator,
)
from wield.gateway.workers import ASR_WORKER_SCRIPT
from wield.media.player_protocol import MockMediaPlayerBackend
from wield.sdk.events import GatewayEventKind
from wield.sdk.media_types import AsrEngineKind, AsrJobProgress, AsrJobRequest, TranscriptStatus
from wield.tools.subtitle_studio.controller import SubtitleStudioController


class _FakeTelemetry:
    """Deterministic offline GPU telemetry double (zero NVML/CUDA calls)."""

    def __init__(self, total_mib: float = 12288.0, used_mib: float = 1000.0) -> None:
        self.total_mib = total_mib
        self.used_mib = used_mib

    def read_global_vram_mib(self) -> GlobalVramReading:
        return GlobalVramReading(
            total_mib=self.total_mib,
            used_mib=self.used_mib,
            free_mib=max(0.0, self.total_mib - self.used_mib),
            gpu_name="Synthetic Integration GPU",
            available=True,
            backend="nvml+pdh",
        )

    def read_process_vram_mib(self, pids: Collection[int]) -> Mapping[int, ProcessGpuMemory]:
        del pids
        return {}


def _write_real_asr_worker_harness(harness_path: Path, spawn_log_path: Path) -> None:
    """Write a minimal `-I`-safe harness that loads and runs the REAL `asr_worker.py` `main()`.

    Only `create_asr_engine`, `probe_media_duration_ms`, and `iter_ffmpeg_f32le_chunks` are
    substituted with lightweight synthetic doubles so the real CLI parser, UTF-8 stdio
    reconfigure, `--daemon` NDJSON loop, `FixedWindowPassthroughVad` (including `reset()`),
    producer/consumer `stream_vad_and_asr()`, duration-sorted batching, and timeline mapper
    all execute verbatim in a real Per-Slot child process without GPU or model weights.
    """
    real_worker = str(ASR_WORKER_SCRIPT.resolve())
    spawn_log = str(spawn_log_path.resolve())
    harness_source = f"""
from __future__ import annotations

from array import array
import importlib.util
import json
import os
from pathlib import Path
import sys

SPEC = importlib.util.spec_from_file_location("wield_real_asr_worker", {real_worker!r})
assert SPEC is not None and SPEC.loader is not None
asr_worker = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = asr_worker
SPEC.loader.exec_module(asr_worker)

with open({spawn_log!r}, "a", encoding="utf-8") as _f:
    _f.write(json.dumps({{"pid": os.getpid(), "argv": sys.argv[1:]}}) + "\\n")


class _SyntheticBatchEngine:
    def __init__(self, *, engine_kind: str, has_aligner: bool, language: str, prompt: str) -> None:
        self._engine_kind = engine_kind
        self.has_aligner = has_aligner
        self._language = language
        self._prompt = prompt
        self._use_aligner = has_aligner
        self._current_media = ""
        self.batching_policy = asr_worker.BatchingPolicy(
            first_window_size=2,
            lookahead_window_size=8,
            max_batch_size=4,
            max_batch_audio_sec=120.0,
            window_fill_deadline_sec=0.05,
        )

    def configure_job(
        self,
        *,
        language: str | None = None,
        prompt: str | None = None,
        use_forced_aligner: bool | None = None,
    ) -> None:
        if language is not None:
            self._language = language
        if prompt is not None:
            self._prompt = prompt
        if use_forced_aligner is not None:
            self._use_aligner = bool(use_forced_aligner)

    def recognize(self, samples: object, sample_rate: int = 16000) -> object:
        return self.recognize_batch([samples], sample_rate)[0]

    def recognize_batch(self, samples_list: list[object], sample_rate: int = 16000) -> list[object]:
        del sample_rate
        if "fatal_oom" in self._current_media:
            raise RuntimeError("CUDA out of memory while decoding synthetic batch")
        out = []
        for idx, samples in enumerate(samples_list):
            n = len(samples)  # type: ignore[arg-type]
            payload = {{
                "pid": os.getpid(),
                "lang": self._language,
                "prompt": self._prompt,
                "aligner": self._use_aligner,
                "batch_len": len(samples_list),
                "samples": n,
                "pos": idx,
            }}
            out.append(
                asr_worker.AsrRecognitionResult(
                    text=json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    tokens=("tok",),
                    timestamps=(0.0,),
                    durations=(0.5,),
                    language=self._language,
                )
            )
        return out


_ACTIVE_ENGINE: list[_SyntheticBatchEngine] = []


def _fake_create_asr_engine(
    engine_kind: str,
    *,
    model_dir: Path,
    language: str = "zh",
    num_threads: int = 4,
    provider: str = "cpu",
    aligner_dir: Path | None = None,
    device: str = "auto",
    prompt: str = "",
) -> _SyntheticBatchEngine:
    del model_dir, num_threads, provider, device
    eng = _SyntheticBatchEngine(
        engine_kind=engine_kind,
        has_aligner=aligner_dir is not None,
        language=language,
        prompt=prompt,
    )
    _ACTIVE_ENGINE.clear()
    _ACTIVE_ENGINE.append(eng)
    return eng


def _fake_probe_media_duration_ms(ffmpeg_path: Path | str, media_path: Path | str, *, timeout_sec: float = 5.0) -> int:
    del ffmpeg_path, media_path, timeout_sec
    return 25000


def _fake_iter_ffmpeg_f32le_chunks(
    ffmpeg_path: Path | str,
    media_path: Path | str,
    *,
    chunk_samples: int = 16384,
    on_duration_ms: object = None,
    stop_event: object = None,
):
    del ffmpeg_path, chunk_samples, on_duration_ms, stop_event
    media_name = Path(str(media_path)).name
    if _ACTIVE_ENGINE:
        _ACTIVE_ENGINE[0]._current_media = media_name
    if "ffmpeg_fail" in media_name:
        raise asr_worker._FfmpegExtractionError("synthetic ffmpeg decode error (exit 1)")
    # Emit 25s of float32 PCM (20s full FixedWindowPassthroughVad window + 5s flush tail = 2 segments).
    chunk_20s = array("f", [0.05]) * (asr_worker.SAMPLE_RATE * 20)
    chunk_5s = array("f", [0.05]) * (asr_worker.SAMPLE_RATE * 5)
    yield chunk_20s
    yield chunk_5s


asr_worker.create_asr_engine = _fake_create_asr_engine
asr_worker.probe_media_duration_ms = _fake_probe_media_duration_ms
asr_worker.iter_ffmpeg_f32le_chunks = _fake_iter_ffmpeg_f32le_chunks

raise SystemExit(asr_worker.main())
"""
    harness_path.write_text(harness_source.lstrip(), encoding="utf-8", newline="\n")


def _setup_fixtures(tmp_path: Path) -> tuple[GatewayConfig, ComponentEnvManager, Path, Path, Path]:
    models_dir = tmp_path / "models"
    for rel, files in (
        ("asr/qwen3-asr-1.7b-hf", ("config.json", "model.safetensors")),
        ("asr/qwen3-forced-aligner-0.6b-hf", ("config.json", "model.safetensors")),
        ("asr/sensevoice-small-int8", ("model.int8.onnx", "tokens.txt")),
    ):
        d = models_dir / rel
        d.mkdir(parents=True, exist_ok=True)
        for fname in files:
            (d / fname).write_bytes(b"stub")

    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"stub-ffmpeg")

    envs_dir = tmp_path / "envs"
    envs_dir.mkdir(parents=True, exist_ok=True)

    config_file = tmp_path / "config.toml"
    config_file.write_text("[asr]\nuse_forced_aligner = true\n", encoding="utf-8", newline="\n")

    cfg = GatewayConfig(
        channel="wield-dev-test",
        data_dir=tmp_path,
        models_dir=models_dir,
        envs_dir=envs_dir,
        config_file=config_file,
        ffmpeg_path=fake_ffmpeg,
    )
    env_mgr = ComponentEnvManager(envs_dir=envs_dir)
    harness_script = tmp_path / "real_asr_worker_harness.py"
    spawn_log = tmp_path / "spawns.jsonl"
    _write_real_asr_worker_harness(harness_script, spawn_log)
    return cfg, env_mgr, harness_script, spawn_log, fake_ffmpeg


def _read_spawns(spawn_log: Path) -> list[dict[str, Any]]:
    if not spawn_log.is_file():
        return []
    return [json.loads(line) for line in spawn_log.read_text(encoding="utf-8").splitlines() if line.strip()]


def _wait_pid_gone(pid: int, *, timeout_sec: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if not psutil.pid_exists(pid):
            return True
        try:
            p = psutil.Process(pid)
            if not p.is_running() or p.status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.Error:
            return True
        time.sleep(0.02)
    return not psutil.pid_exists(pid)


async def _wait_job_terminal(service: AsrService, job_id: str, *, timeout_sec: float = 10.0) -> AsrJobProgress:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        snap = service.get_job(job_id)
        if snap is not None and snap.status in {
            TranscriptStatus.COMPLETED,
            TranscriptStatus.FAILED,
            TranscriptStatus.CANCELLED,
        }:
            return snap
        await asyncio.sleep(0.02)
    raise AssertionError(f"Timed out waiting for ASR job {job_id!r} to reach terminal status")


def test_real_asr_worker_daemon_ping_shutdown_over_per_slot_stdin_pipe(tmp_path: Path) -> None:
    """Verify exact boot -> ping/pong -> shutdown/shutdown_ack wire contract on real `asr_worker.py --daemon`."""
    cfg, _env_mgr, harness_script, _spawn_log, fake_ffmpeg = _setup_fixtures(tmp_path)
    assert cfg.models_dir is not None
    model_dir = cfg.models_dir / "asr" / "qwen3-asr-1.7b-hf"
    aligner_dir = cfg.models_dir / "asr" / "qwen3-forced-aligner-0.6b-hf"

    job_mgr = PerSlotJobManager()
    proc = job_mgr.spawn_process_in_slot(
        "slot-real-daemon-wire",
        [
            sys.executable,
            "-I",
            "-X",
            "utf8",
            str(harness_script),
            "--daemon",
            "--ffmpeg",
            str(fake_ffmpeg),
            "--model-dir",
            str(model_dir),
            "--aligner-dir",
            str(aligner_dir),
            "--engine",
            "qwen3_asr_torch",
            "--model-id",
            "qwen3-asr-1.7b-hf",
            "--no-vad",
        ],
        enable_stdin=True,
    )
    try:
        line1 = proc.read_stdout_line(timeout_sec=10.0)
        assert line1 is not None
        msg1 = json.loads(line1)
        assert msg1 == {
            "type": "progress",
            "processed_ms": 0,
            "total_ms": 0,
            "progress_ratio": 0.0,
            "status": "loading_model",
        }

        line2 = proc.read_stdout_line(timeout_sec=10.0)
        assert line2 is not None
        msg2 = json.loads(line2)
        worker_pid = msg2.get("pid")
        assert isinstance(worker_pid, int) and worker_pid > 0
        assert psutil.pid_exists(worker_pid)
        assert msg2 == {
            "type": "worker_ready",
            "protocol_version": 1,
            "pid": worker_pid,
            "engine": "qwen3_asr_torch",
            "model_id": "qwen3-asr-1.7b-hf",
            "has_aligner": True,
        }

        proc.write_stdin_line(json.dumps({"type": "ping", "id": "health-42"}, separators=(",", ":")))
        pong_line = proc.read_stdout_line(timeout_sec=5.0)
        assert pong_line is not None
        assert json.loads(pong_line) == {"type": "pong", "id": "health-42"}

        proc.write_stdin_line(json.dumps({"type": "shutdown"}, separators=(",", ":")))
        ack_line = proc.read_stdout_line(timeout_sec=5.0)
        assert ack_line is not None
        assert json.loads(ack_line) == {"type": "shutdown_ack"}
        assert proc.wait(timeout_sec=5.0) == 0
        assert _wait_pid_gone(worker_pid)
    finally:
        job_mgr.terminate_slot("slot-real-daemon-wire")


async def test_real_asr_worker_daemon_reuse_recoverable_and_fatal_with_subprocess_runner(tmp_path: Path) -> None:
    """Verify real `asr_worker.py --daemon` <-> `SubprocessAsrWorkerRunner` & `AsrService` end-to-end."""
    cfg, env_mgr, harness_script, spawn_log, _ffmpeg = _setup_fixtures(tmp_path)
    arb = VramArbitrator(job_backend=PerSlotJobManager(), telemetry=_FakeTelemetry())
    bus = GatewayEventBus(channel="wield-dev-test")
    runner = SubprocessAsrWorkerRunner(
        config=cfg,
        vram_arbitrator=arb,
        env_manager=env_mgr,
        worker_script=harness_script,
        python_override=Path(sys.executable),
        warm_slot_idle_ttl_sec=60.0,
    )
    service = AsrService(event_bus=bus, worker_runner=runner)

    media_1 = tmp_path / "ep01.mp4"
    media_2 = tmp_path / "ep02.mp4"
    media_ffmpeg_fail = tmp_path / "ep03_ffmpeg_fail.mp4"
    media_4 = tmp_path / "ep04.mp4"
    media_fatal = tmp_path / "ep05_fatal_oom.mp4"
    media_6 = tmp_path / "ep06.mp4"
    for media_file in (media_1, media_2, media_ffmpeg_fail, media_4, media_fatal, media_6):
        media_file.write_bytes(b"synthetic-media")

    try:
        # 1. Cold boot Qwen3-ASR + ForcedAligner (zh + prompt A) -> 2 chronological segments (0..20s, 20..25s).
        service.submit_job(
            AsrJobRequest(
                job_id="real-1",
                media_path=str(media_1),
                language="zh",
                engine=AsrEngineKind.QWEN3_ASR_TORCH,
                prompt="千早爱音",
                vad_enabled=False,
                use_forced_aligner=True,
            ),
            media_key="mk-1",
        )
        res1 = await _wait_job_terminal(service, "real-1")
        assert res1.status == TranscriptStatus.COMPLETED
        segs1 = service.get_job_segments("real-1")
        assert segs1 is not None and len(segs1) == 2
        assert [s.index for s in segs1] == [0, 1]
        assert (segs1[0].start_ms, segs1[0].end_ms) == (0, 20000)
        assert (segs1[1].start_ms, segs1[1].end_ms) == (20000, 25000)
        meta1 = json.loads(segs1[0].text)
        warm_pid = int(meta1["pid"])
        assert meta1["lang"] == "zh"
        assert meta1["prompt"] == "千早爱音"
        assert meta1["aligner"] is True
        assert meta1["batch_len"] == 2  # first_window_size=2 packed both segments into one batch!
        snap1 = arb.status_snapshot()
        assert len(snap1.slots) == 1
        assert snap1.slots[0].state == ArbitratorSlotState.IDLE
        assert psutil.pid_exists(warm_pid)

        # 2. Switch language + prompt -> reuses SAME warm daemon PID and resets VAD cursor back to 0ms!
        service.submit_job(
            AsrJobRequest(
                job_id="real-2",
                media_path=str(media_2),
                language="ja",
                engine=AsrEngineKind.QWEN3_ASR_TORCH,
                prompt="高松灯",
                vad_enabled=False,
                use_forced_aligner=True,
            ),
            media_key="mk-2",
        )
        res2 = await _wait_job_terminal(service, "real-2")
        assert res2.status == TranscriptStatus.COMPLETED
        segs2 = service.get_job_segments("real-2")
        assert segs2 is not None and len(segs2) == 2
        assert (segs2[0].start_ms, segs2[0].end_ms) == (0, 20000)
        assert (segs2[1].start_ms, segs2[1].end_ms) == (20000, 25000)
        meta2 = json.loads(segs2[0].text)
        assert int(meta2["pid"]) == warm_pid
        assert meta2["lang"] == "ja"
        assert meta2["prompt"] == "高松灯"
        assert len(_read_spawns(spawn_log)) == 1

        # 3a. Recoverable error (missing file): real worker emits fatal=False and stays alive in IDLE slot.
        service.submit_job(
            AsrJobRequest(
                job_id="real-3a",
                media_path=str(tmp_path / "does_not_exist.mp4"),
                language="zh",
                engine=AsrEngineKind.QWEN3_ASR_TORCH,
                vad_enabled=False,
                use_forced_aligner=True,
            ),
            media_key="mk-3a",
        )
        res3a = await _wait_job_terminal(service, "real-3a")
        assert res3a.status == TranscriptStatus.FAILED
        assert "not found" in res3a.error_message.lower()
        assert arb.status_snapshot().slots[0].state == ArbitratorSlotState.IDLE
        assert psutil.pid_exists(warm_pid)

        # 3b. Recoverable FFmpeg decode error: real worker emits fatal=False and keeps warm slot alive.
        service.submit_job(
            AsrJobRequest(
                job_id="real-3b",
                media_path=str(media_ffmpeg_fail),
                language="zh",
                engine=AsrEngineKind.QWEN3_ASR_TORCH,
                vad_enabled=False,
                use_forced_aligner=True,
            ),
            media_key="mk-3b",
        )
        res3b = await _wait_job_terminal(service, "real-3b")
        assert res3b.status == TranscriptStatus.FAILED
        assert "synthetic ffmpeg decode error" in res3b.error_message
        assert arb.status_snapshot().slots[0].state == ArbitratorSlotState.IDLE
        assert psutil.pid_exists(warm_pid)

        # 4. Subsequent normal job still reuses the SAME warm daemon PID!
        service.submit_job(
            AsrJobRequest(
                job_id="real-4",
                media_path=str(media_4),
                language="en",
                engine=AsrEngineKind.QWEN3_ASR_TORCH,
                vad_enabled=False,
                use_forced_aligner=True,
            ),
            media_key="mk-4",
        )
        res4 = await _wait_job_terminal(service, "real-4")
        assert res4.status == TranscriptStatus.COMPLETED
        segs4 = service.get_job_segments("real-4")
        assert segs4 is not None and int(json.loads(segs4[0].text)["pid"]) == warm_pid
        assert len(_read_spawns(spawn_log)) == 1

        # 5. Fatal CUDA OOM error: real worker emits fatal=True and exits 1 -> gateway evicts slot!
        service.submit_job(
            AsrJobRequest(
                job_id="real-5",
                media_path=str(media_fatal),
                language="zh",
                engine=AsrEngineKind.QWEN3_ASR_TORCH,
                vad_enabled=False,
                use_forced_aligner=True,
            ),
            media_key="mk-5",
        )
        res5 = await _wait_job_terminal(service, "real-5")
        assert res5.status == TranscriptStatus.FAILED
        assert "CUDA out of memory" in res5.error_message
        assert arb.status_snapshot().active_slot_ids == ()
        assert _wait_pid_gone(warm_pid)

        # 6. Next job spawns a fresh daemon PID cleanly after eviction.
        service.submit_job(
            AsrJobRequest(
                job_id="real-6",
                media_path=str(media_6),
                language="zh",
                engine=AsrEngineKind.QWEN3_ASR_TORCH,
                vad_enabled=False,
                use_forced_aligner=True,
            ),
            media_key="mk-6",
        )
        res6 = await _wait_job_terminal(service, "real-6")
        assert res6.status == TranscriptStatus.COMPLETED
        segs6 = service.get_job_segments("real-6")
        assert segs6 is not None
        new_pid = int(json.loads(segs6[0].text)["pid"])
        assert new_pid != warm_pid
        assert len(_read_spawns(spawn_log)) == 2
    finally:
        await service.shutdown()
        bus.close()

    assert arb.status_snapshot().active_slot_ids == ()
    assert runner.warm_slot_ids == ()
    assert _wait_pid_gone(new_pid)


async def test_cross_worker_real_daemon_sse_to_subtitle_controller_and_media_store(tmp_path: Path) -> None:
    """End-to-end loopback across real `asr_worker.py`, `AsrService` SSE, and `SubtitleStudioController`."""
    cfg, env_mgr, harness_script, _spawn_log, _ffmpeg = _setup_fixtures(tmp_path)
    arb = VramArbitrator(
        job_backend=PerSlotJobManager(),
        telemetry=HardwareTelemetryProvider(enable_native_probes=False),
    )
    bus = GatewayEventBus(channel="wield-dev-test")
    runner = SubprocessAsrWorkerRunner(
        config=cfg,
        vram_arbitrator=arb,
        env_manager=env_mgr,
        worker_script=harness_script,
        python_override=Path(sys.executable),
        warm_slot_idle_ttl_sec=60.0,
    )
    service = AsrService(event_bus=bus, worker_runner=runner)

    media_dir = tmp_path / "recordings"
    media_dir.mkdir(parents=True, exist_ok=True)
    media_file = media_dir / "cross_worker_demo.mp4"
    media_file.write_bytes(b"synthetic-mp4")

    paths = resolve_paths(channel="wield-dev-test", env={"WIELD_HOME": str(tmp_path / "app_home")})
    paths.ensure_dirs()
    app_cfg = WieldConfig()
    store = MediaStore(paths.workspace / "workspace.db")
    store.scan_directory(media_dir)
    media_key = compute_media_key(media_file)

    ctrl = SubtitleStudioController(
        media_store=store,
        paths=paths,
        config=app_cfg,
        player=MockMediaPlayerBackend(),
    )
    ctrl.set_external_sse_managed(True)
    ctrl.open_media(media_key)
    ctrl.start_sse_listener()
    store.begin_transcription(media_key, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
    with ctrl._lock:
        ctrl._active_asr_job_id = "e2e-job-1"
        ctrl._active_asr_media_key = media_key
        ctrl._job_media_keys["e2e-job-1"] = media_key

    sub = bus.open_subscription()
    completed_seen = asyncio.Event()

    async def _forward_sse() -> None:
        while True:
            _timed_out, ev = await sub.next_event(timeout=5.0)
            if ev is None:
                break
            if ev.event_type in {
                GatewayEventKind.ASR_JOB_STARTED,
                GatewayEventKind.ASR_JOB_PROGRESS,
                GatewayEventKind.ASR_SEGMENT_READY,
                GatewayEventKind.ASR_JOB_COMPLETED,
                GatewayEventKind.ASR_JOB_FAILED,
            }:
                ctrl.enqueue_gateway_event(ev)
                if ev.event_type in {GatewayEventKind.ASR_JOB_COMPLETED, GatewayEventKind.ASR_JOB_FAILED}:
                    completed_seen.set()
                    break

    fwd_task = asyncio.create_task(_forward_sse())
    try:
        service.submit_job(
            AsrJobRequest(
                job_id="e2e-job-1",
                media_path=str(media_file),
                language="zh",
                engine=AsrEngineKind.SENSEVOICE,
                vad_enabled=False,
            ),
            media_key=media_key,
        )
        job_res = await _wait_job_terminal(service, "e2e-job-1")
        assert job_res.status == TranscriptStatus.COMPLETED
        await asyncio.wait_for(completed_seen.wait(), timeout=5.0)
        await asyncio.wait_for(fwd_task, timeout=5.0)
        assert ctrl.flush_pending_events(timeout_sec=3.0) is True

        persisted_segs = store.get_segments(media_key)
        assert len(persisted_segs) == 2
        assert [s.index for s in persisted_segs] == [0, 1]
        assert (persisted_segs[0].start_ms, persisted_segs[0].end_ms) == (0, 20000)
        assert (persisted_segs[1].start_ms, persisted_segs[1].end_ms) == (20000, 25000)

        refreshed = store.get_media_file(media_key)
        assert refreshed is not None
        assert refreshed.transcript_status == TranscriptStatus.COMPLETED
        assert refreshed.segment_count == 2
        assert "PySide6" not in sys.modules
    finally:
        sub.close()
        if not fwd_task.done():
            fwd_task.cancel()
        ctrl.close()
        store.close()
        await service.shutdown()
        bus.close()
