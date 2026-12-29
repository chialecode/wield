"""Quiet offline unit tests for warm JIT_TTL ASR worker slot reuse, stdin pipe, and SSE burst capacity."""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Mapping
import io
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any

import psutil
import pytest

from wield.gateway import (
    ArbitratorSlotState,
    AsrJobCancelledError,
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
    spawn_slot_process,
)
from wield.gateway.asr_service import (
    DEFAULT_WARM_SLOT_IDLE_TTL_SEC,
    QWEN3_TORCH_VRAM_NO_ALIGNER_MIB,
    QWEN3_TORCH_VRAM_WITH_ALIGNER_MIB,
    WHISPER_TORCH_VRAM_MIB,
)
from wield.gateway.events_sse import (
    DEFAULT_EVENT_BUS_MAX_HISTORY,
    DEFAULT_EVENT_BUS_MAX_QUEUE_SIZE,
)
from wield.gateway.vram_arbitrator import PosixSlotProcess
from wield.sdk.events import AsrSegmentReadyEvent, GatewayEventKind
from wield.sdk.media_types import AsrEngineKind, AsrJobRequest, TranscriptSegment, TranscriptStatus


class _MutableTelemetry:
    """Thread-safe deterministic GPU telemetry double with live VRAM adjustment."""

    def __init__(self, total_mib: float, used_mib: float, *, available: bool = True) -> None:
        self.total_mib = total_mib
        self.used_mib = used_mib
        self.available = available
        self.read_calls = 0

    def read_global_vram_mib(self) -> GlobalVramReading:
        self.read_calls += 1
        return GlobalVramReading(
            total_mib=self.total_mib,
            used_mib=self.used_mib,
            free_mib=max(0.0, self.total_mib - self.used_mib),
            gpu_name="Synthetic Warm-Slot GPU",
            available=self.available,
            backend="nvml+pdh" if self.available else "cpu-only",
        )

    def read_process_vram_mib(self, pids: Collection[int]) -> Mapping[int, ProcessGpuMemory]:
        del pids
        return {}


def _write_mock_daemon_worker(script_path: Path, spawn_log_path: Path) -> None:
    """Write a lightweight quiet Python mock ASR daemon implementing Contract 1 NDJSON protocol."""
    script_path.write_text(
        "\n".join(
            [
                "import json, os, subprocess, sys, time",
                "for _s in (sys.stdin, sys.stdout, sys.stderr):",
                "    _reconf = getattr(_s, 'reconfigure', None)",
                "    if callable(_reconf):",
                "        try:",
                "            _reconf(encoding='utf-8', errors='replace')",
                "        except Exception:",
                "            pass",
                f"SPAWN_LOG = {str(spawn_log_path)!r}",
                "with open(SPAWN_LOG, 'a', encoding='utf-8') as f:",
                "    f.write(json.dumps({'pid': os.getpid(), 'argv': sys.argv[1:]}) + '\\n')",
                "def emit(obj):",
                "    sys.stdout.write(json.dumps(obj, ensure_ascii=False, separators=(',', ':')) + '\\n')",
                "    sys.stdout.flush()",
                "is_daemon = '--daemon' in sys.argv",
                "has_aligner = '--aligner-dir' in sys.argv",
                "engine = sys.argv[sys.argv.index('--engine') + 1] if '--engine' in sys.argv else 'sensevoice'",
                "model_id = sys.argv[sys.argv.index('--model-id') + 1] if '--model-id' in sys.argv else ''",
                "if not is_daemon:",
                "    media = sys.argv[sys.argv.index('--media') + 1] if '--media' in sys.argv else ''",
                "    emit({'type': 'ready', 'pid': os.getpid(), 'total_ms': 2000})",
                "    seg = {'index': 0, 'start_ms': 0, 'end_ms': 1000,",
                "           'text': f'oneshot|pid={os.getpid()}|media={media}', 'tokens': []}",
                "    emit({'type': 'segment', 'segment': seg, 'processed_ms': 1000,",
                "          'total_ms': 2000, 'progress_ratio': 0.5})",
                "    emit({'type': 'done', 'segment_count': 1, 'duration_ms': 2000})",
                "    raise SystemExit(0)",
                "emit({'type': 'progress', 'processed_ms': 0, 'total_ms': 0,",
                "      'progress_ratio': 0.0, 'status': 'loading_model'})",
                "emit({'type': 'worker_ready', 'protocol_version': 1, 'pid': os.getpid(),",
                "      'engine': engine, 'model_id': model_id, 'has_aligner': has_aligner})",
                "child_procs = []",
                "for raw_line in sys.stdin:",
                "    line = raw_line.strip()",
                "    if not line:",
                "        continue",
                "    cmd = json.loads(line)",
                "    ctype = cmd.get('type')",
                "    if ctype == 'ping':",
                "        emit({'type': 'pong', 'id': cmd.get('id', '')})",
                "        continue",
                "    if ctype == 'shutdown':",
                "        emit({'type': 'shutdown_ack'})",
                "        break",
                "    if ctype != 'transcribe':",
                "        emit({'type': 'error', 'message': f'unknown command {ctype}', 'fatal': False})",
                "        continue",
                "    job_id = str(cmd['job_id'])",
                "    media = str(cmd.get('media_path', ''))",
                "    lang = str(cmd.get('language', ''))",
                "    prompt = str(cmd.get('prompt', ''))",
                "    use_aligner = bool(cmd.get('use_forced_aligner', False))",
                "    if media == '__RECOVERABLE_ERROR__':",
                "        emit({'type': 'error', 'job_id': job_id, 'message': 'recoverable media missing',",
                "              'fatal': False})",
                "        continue",
                "    if media == '__FATAL_ERROR__':",
                "        sys.stderr.write('RuntimeError: synthetic CUDA OOM\\n')",
                "        sys.stderr.flush()",
                "        emit({'type': 'error', 'job_id': job_id, 'message': 'synthetic CUDA OOM', 'fatal': True})",
                "        raise SystemExit(1)",
                "    if media == '__WRONG_JOB_ID__':",
                "        emit({'type': 'ready', 'job_id': 'wrong-other-job', 'total_ms': 1000})",
                "        continue",
                "    if media == '__UNEXPECTED_EOF__':",
                "        emit({'type': 'ready', 'job_id': job_id, 'total_ms': 1000})",
                "        raise SystemExit(0)",
                "    if media == '__HOLD_UNTIL_KILL__':",
                "        emit({'type': 'ready', 'job_id': job_id, 'total_ms': 5000})",
                "        emit({'type': 'heartbeat', 'job_id': job_id})",
                "        time.sleep(30)",
                "        continue",
                "    if media.startswith('__SPAWN_GRANDCHILD__:'):",
                "        gc_file = media.split(':', 1)[1]",
                "        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)",
                "        gc_cmd = [sys.executable, '-I', '-X', 'utf8', '-c', 'import time; time.sleep(60)']",
                "        gc = subprocess.Popen(gc_cmd,",
                "                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,",
                "                              stderr=subprocess.DEVNULL, creationflags=flags)",
                "        child_procs.append(gc)",
                "        with open(gc_file, 'w', encoding='utf-8') as f:",
                "            f.write(str(gc.pid))",
                "    emit({'type': 'ready', 'job_id': job_id, 'total_ms': 2000})",
                "    emit({'type': 'heartbeat', 'job_id': job_id})",
                "    text = json.dumps({'pid': os.getpid(), 'job_id': job_id, 'media': media,",
                "                       'lang': lang, 'prompt': prompt, 'aligner': use_aligner,",
                "                       'has_aligner': has_aligner}, ensure_ascii=False, sort_keys=True)",
                "    seg = {'index': 0, 'start_ms': 0, 'end_ms': 1500, 'text': text, 'tokens': []}",
                "    emit({'type': 'segment', 'job_id': job_id, 'segment': seg,",
                "          'processed_ms': 1500, 'total_ms': 2000, 'progress_ratio': 0.75})",
                "    emit({'type': 'done', 'job_id': job_id, 'segment_count': 1, 'duration_ms': 2000})",
                "raise SystemExit(0)",
            ]
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _setup_asr_env_fixtures(tmp_path: Path) -> tuple[GatewayConfig, ComponentEnvManager, Path, Path]:
    models_dir = tmp_path / "models"
    for rel, files in (
        ("asr/qwen3-asr-1.7b-hf", ("config.json", "model.safetensors")),
        ("asr/qwen3-forced-aligner-0.6b-hf", ("config.json", "model.safetensors")),
        ("asr/anime-whisper-hf", ("config.json", "model.safetensors")),
        ("asr/sensevoice-small-int8", ("model.int8.onnx", "tokens.txt")),
        ("asr/paraformer-zh-int8", ("model.int8.onnx", "tokens.txt")),
    ):
        d = models_dir / rel
        d.mkdir(parents=True, exist_ok=True)
        for fname in files:
            (d / fname).write_bytes(b"stub")

    vad_file = models_dir / "vad" / "silero_vad_v5.onnx"
    vad_file.parent.mkdir(parents=True, exist_ok=True)
    vad_file.write_bytes(b"vad")

    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"ff")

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
    worker_script = tmp_path / "mock_daemon_worker.py"
    spawn_log = tmp_path / "spawns.jsonl"
    _write_mock_daemon_worker(worker_script, spawn_log)
    return cfg, env_mgr, worker_script, spawn_log


def _read_spawn_records(spawn_log: Path) -> list[dict[str, Any]]:
    if not spawn_log.is_file():
        return []
    return [json.loads(line) for line in spawn_log.read_text(encoding="utf-8").splitlines() if line.strip()]


def _wait_pid_gone(pid: int, *, timeout_sec: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if not psutil.pid_exists(pid):
            return True
        try:
            proc = psutil.Process(pid)
            if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.Error:
            return True
        time.sleep(0.02)
    return not psutil.pid_exists(pid)


# =============================================================================
# 1. ManagedSlotProcess Optional Stdin Pipe & Job Object Teardown
# =============================================================================


def test_managed_slot_process_stdin_pipe_utf8_large_line_eof_and_job_teardown(tmp_path: Path) -> None:
    echo_script = tmp_path / "stdin_echo.py"
    echo_script.write_text(
        "\n".join(
            [
                "import json, sys",
                "for s in (sys.stdin, sys.stdout):",
                "    r = getattr(s, 'reconfigure', None)",
                "    if callable(r): r(encoding='utf-8', errors='replace')",
                "for line in sys.stdin:",
                "    obj = json.loads(line)",
                "    sys.stdout.write(json.dumps({'echo': obj['msg'], 'len': len(obj['msg'])},",
                "                                ensure_ascii=False) + '\\n')",
                "    sys.stdout.flush()",
            ]
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )

    # 1. enable_stdin=True supports UTF-8 CJK lines, >8 KiB multi-chunk writes, and clean EOF on close_stdin().
    job_mgr = PerSlotJobManager()
    proc = job_mgr.spawn_process_in_slot(
        "slot-stdin-echo",
        [sys.executable, "-I", "-X", "utf8", str(echo_script)],
        enable_stdin=True,
    )
    try:
        small_msg = "你好，千早爱音！日本語テスト"
        proc.write_stdin_line(json.dumps({"msg": small_msg}, ensure_ascii=False))
        reply1 = proc.read_stdout_line(timeout_sec=5.0)
        assert reply1 is not None
        assert json.loads(reply1) == {"echo": small_msg, "len": len(small_msg)}

        # Exceed Windows 4 KiB default anonymous pipe buffer to verify looped WriteFile!
        large_msg = "声优电台术语表_" * 1200  # >20 KiB UTF-8
        proc.write_stdin_line(json.dumps({"msg": large_msg}, ensure_ascii=False))
        reply2 = proc.read_stdout_line(timeout_sec=5.0)
        assert reply2 is not None
        parsed2 = json.loads(reply2)
        assert parsed2["len"] == len(large_msg)
        assert parsed2["echo"] == large_msg

        # Idempotent close_stdin signals clean EOF so child exits with code 0.
        proc.close_stdin()
        proc.close_stdin()
        assert proc.read_stdout_line(timeout_sec=5.0) is None
        assert proc.wait(timeout_sec=5.0) == 0

        with pytest.raises(BrokenPipeError):
            proc.write_stdin_line('{"msg": "after-close"}')
    finally:
        job_mgr.terminate_slot("slot-stdin-echo")

    # 2. Default enable_stdin=False keeps stdin closed and rejects write_stdin_line cleanly.
    proc_no_stdin = spawn_slot_process([sys.executable, "-I", "-X", "utf8", "-c", "print('ok', flush=True)"])
    try:
        assert proc_no_stdin.read_stdout_line(timeout_sec=5.0) == "ok"
        assert proc_no_stdin.wait(timeout_sec=5.0) == 0
        with pytest.raises(BrokenPipeError):
            proc_no_stdin.write_stdin_line("blocked")
        proc_no_stdin.close_stdin()
    finally:
        proc_no_stdin.close()

    # 3. Job Object teardown with enable_stdin=True kills child + grandchild in <1.5s with 0 orphans.
    tree_script = tmp_path / "stdin_tree.py"
    tree_script.write_text(
        "\n".join(
            [
                "import json, os, subprocess, sys, time",
                "flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)",
                "gc = subprocess.Popen([sys.executable, '-I', '-X', 'utf8', '-c', 'import time; time.sleep(60)'],",
                "                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,",
                "                      stderr=subprocess.DEVNULL, creationflags=flags)",
                "print(json.dumps({'pid': os.getpid(), 'gc_pid': gc.pid}), flush=True)",
                "sys.stdin.read()",
            ]
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    proc_tree = job_mgr.spawn_process_in_slot(
        "slot-stdin-tree",
        [sys.executable, "-I", "-X", "utf8", str(tree_script)],
        enable_stdin=True,
    )
    meta_line = proc_tree.read_stdout_line(timeout_sec=5.0)
    assert meta_line is not None
    meta = json.loads(meta_line)
    parent_pid, gc_pid = int(meta["pid"]), int(meta["gc_pid"])
    assert psutil.pid_exists(parent_pid) and psutil.pid_exists(gc_pid)

    t0 = time.perf_counter()
    job_mgr.terminate_slot("slot-stdin-tree")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 1500.0
    assert _wait_pid_gone(parent_pid)
    assert _wait_pid_gone(gc_pid)


def test_posix_slot_process_stdin_pipe_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify PosixSlotProcess stdin wiring (`PIPE` vs `DEVNULL`), `write_stdin_line`, `close_stdin`, and `close`."""
    import subprocess as _subprocess

    captured_kwargs: list[dict[str, Any]] = []

    class _FakeBytesPipe(io.BytesIO):
        def __init__(self) -> None:
            super().__init__()
            self.flushed = 0

        def flush(self) -> None:
            self.flushed += 1
            super().flush()

    class _FakePopen:
        def __init__(self, argv: list[str], **kwargs: Any) -> None:
            del argv
            captured_kwargs.append(dict(kwargs))
            self.pid = 42424
            self.stdin = _FakeBytesPipe() if kwargs.get("stdin") == _subprocess.PIPE else None
            self.stdout = _FakeBytesPipe()
            self.stderr = _FakeBytesPipe()

        def poll(self) -> int | None:
            return None

    monkeypatch.setattr(_subprocess, "Popen", _FakePopen)

    p_no_in = PosixSlotProcess(["python", "-c", "pass"], enable_stdin=False)
    assert captured_kwargs[-1]["stdin"] == _subprocess.DEVNULL
    with pytest.raises(BrokenPipeError):
        p_no_in.write_stdin_line("hi")
    p_no_in.close_stdin()
    p_no_in.close()

    p_in = PosixSlotProcess(["python", "-c", "pass"], enable_stdin=True)
    assert captured_kwargs[-1]["stdin"] == _subprocess.PIPE
    p_in.write_stdin_line('{"type":"ping","id":"1"}')
    assert p_in._proc.stdin is not None
    assert p_in._proc.stdin.getvalue() == b'{"type":"ping","id":"1"}\n'  # type: ignore[attr-defined]
    assert p_in._proc.stdin.flushed == 1  # type: ignore[attr-defined]
    p_in.close_stdin()
    assert p_in._proc.stdin.closed
    with pytest.raises(BrokenPipeError):
        p_in.write_stdin_line("after-eof")
    p_in.close()
    assert p_in._proc.stdout is not None and p_in._proc.stdout.closed
    assert p_in._proc.stderr is not None and p_in._proc.stderr.closed


# =============================================================================
# 2. Exact Reuse Key & Launch Plan Contract
# =============================================================================


def test_reuse_key_contract_torch_vs_sherpa_and_build_command_default(tmp_path: Path) -> None:
    cfg, env_mgr, worker_script, _ = _setup_asr_env_fixtures(tmp_path)
    arb = VramArbitrator(
        job_backend=PerSlotJobManager(),
        telemetry=_MutableTelemetry(total_mib=12288.0, used_mib=1000.0),
    )
    runner = SubprocessAsrWorkerRunner(
        config=cfg,
        vram_arbitrator=arb,
        env_manager=env_mgr,
        worker_script=worker_script,
        python_override=Path(sys.executable),
    )
    assert runner._warm_slot_idle_ttl_sec == DEFAULT_WARM_SLOT_IDLE_TTL_SEC == 120.0

    # Default plan_worker_launch(req) & build_command(req) remain one-shot (daemon=False).
    req_qwen_zh = AsrJobRequest(
        job_id="k1",
        media_path="a.mp4",
        language="zh",
        engine=AsrEngineKind.QWEN3_ASR_TORCH,
        prompt="术语A",
        use_forced_aligner=True,
    )
    one_shot_plan = runner.plan_worker_launch(req_qwen_zh)
    assert one_shot_plan.daemon is False
    assert "--daemon" not in one_shot_plan.argv
    assert "--media" in one_shot_plan.argv
    assert "--prompt=术语A" in one_shot_plan.argv

    daemon_plan = runner.plan_worker_launch(req_qwen_zh, daemon=True)
    assert daemon_plan.daemon is True
    assert "--daemon" in daemon_plan.argv
    assert "--media" not in daemon_plan.argv
    assert "--ffmpeg" in daemon_plan.argv
    assert not any(a == "--prompt" or a.startswith("--prompt=") for a in daemon_plan.argv)

    # Torch reuse_key excludes language & prompt, includes model_dir, aligner_dir, vad_path, "device:auto".
    req_qwen_ja = AsrJobRequest(
        job_id="k2",
        media_path="b.mp4",
        language="ja",
        engine=AsrEngineKind.QWEN3_ASR_TORCH,
        prompt="千早爱音, 高松灯",
        use_forced_aligner=True,
    )
    req_qwen_no_aligner = AsrJobRequest(
        job_id="k3",
        media_path="c.mp4",
        language="zh",
        engine=AsrEngineKind.QWEN3_ASR_TORCH,
        use_forced_aligner=False,
    )
    req_qwen_no_vad = AsrJobRequest(
        job_id="k4",
        media_path="d.mp4",
        language="zh",
        engine=AsrEngineKind.QWEN3_ASR_TORCH,
        vad_enabled=False,
        use_forced_aligner=True,
    )
    plan_ja = runner.plan_worker_launch(req_qwen_ja, daemon=True)
    plan_no_align = runner.plan_worker_launch(req_qwen_no_aligner, daemon=True)
    plan_no_vad = runner.plan_worker_launch(req_qwen_no_vad, daemon=True)

    assert daemon_plan.reuse_key == plan_ja.reuse_key
    assert daemon_plan.reuse_key[-1] == "device:auto"
    assert daemon_plan.reuse_key != plan_no_align.reuse_key
    assert plan_no_align.reuse_key[3] == ""
    assert daemon_plan.reuse_key != plan_no_vad.reuse_key
    assert plan_no_vad.reuse_key[4] is None

    # Whisper Torch also excludes language & prompt.
    p_w1 = runner.plan_worker_launch(
        AsrJobRequest(job_id="w1", media_path="a.mp4", language="ja", engine=AsrEngineKind.WHISPER_TORCH, prompt="x"),
        daemon=True,
    )
    p_w2 = runner.plan_worker_launch(
        AsrJobRequest(job_id="w2", media_path="b.mp4", language="en", engine=AsrEngineKind.WHISPER_TORCH, prompt="y"),
        daemon=True,
    )
    assert p_w1.reuse_key == p_w2.reuse_key

    # sherpa-onnx language-baked engines (sensevoice, funasr_nano, cohere_transcribe, whisper) include baked_lang!
    p_sv_zh = runner.plan_worker_launch(
        AsrJobRequest(job_id="s1", media_path="a.mp4", language="zh", engine=AsrEngineKind.SENSEVOICE),
        daemon=True,
    )
    p_sv_ja = runner.plan_worker_launch(
        AsrJobRequest(job_id="s2", media_path="b.mp4", language="ja", engine=AsrEngineKind.SENSEVOICE),
        daemon=True,
    )
    assert p_sv_zh.reuse_key != p_sv_ja.reuse_key
    assert p_sv_zh.reuse_key[3] == "zh"
    assert p_sv_ja.reuse_key[3] == "ja"
    assert p_sv_zh.reuse_key[4] == "threads:4"
    assert p_sv_zh.reuse_key[5] == "provider:cpu"

    # sherpa-onnx non-language-baked engines (paraformer, firered) use "" so language switches keep reuse_key equal!
    p_pf_zh = runner.plan_worker_launch(
        AsrJobRequest(job_id="p1", media_path="a.mp4", language="zh", engine=AsrEngineKind.PARAFORMER),
        daemon=True,
    )
    p_pf_en = runner.plan_worker_launch(
        AsrJobRequest(job_id="p2", media_path="b.mp4", language="en", engine=AsrEngineKind.PARAFORMER),
        daemon=True,
    )
    assert p_pf_zh.reuse_key == p_pf_en.reuse_key
    assert p_pf_zh.reuse_key[3] == ""


# =============================================================================
# 3. Warm Slot Reuse Across Jobs + Borderline NVML Aligner Skip Guard
# =============================================================================


async def test_warm_slot_reuses_torch_worker_and_skips_borderline_aligner_downgrade(tmp_path: Path) -> None:
    cfg, env_mgr, worker_script, spawn_log = _setup_asr_env_fixtures(tmp_path)
    telemetry = _MutableTelemetry(total_mib=12288.0, used_mib=1000.0)
    arb = VramArbitrator(job_backend=PerSlotJobManager(), telemetry=telemetry)
    runner = SubprocessAsrWorkerRunner(
        config=cfg,
        vram_arbitrator=arb,
        env_manager=env_mgr,
        worker_script=worker_script,
        python_override=Path(sys.executable),
        warm_slot_idle_ttl_sec=60.0,
    )

    try:
        # Job 1: Cold boot Qwen3-ASR + ForcedAligner (zh + prompt A)
        segs1: list[TranscriptSegment] = []
        progs1: list[tuple[int, int, float]] = []
        res1 = await runner.run(
            AsrJobRequest(
                job_id="warm-q1",
                media_path="ep01.mp4",
                language="zh",
                engine=AsrEngineKind.QWEN3_ASR_TORCH,
                prompt="专业词汇A",
                use_forced_aligner=True,
            ),
            cancel_event=asyncio.Event(),
            on_segment=lambda seg, _p, _t, _r: segs1.append(seg),
            on_progress=lambda p, t, r: progs1.append((p, t, r)),
        )
        assert res1.segment_count == 1
        assert len(segs1) == 1
        info1 = json.loads(segs1[0].text)
        assert info1["job_id"] == "warm-q1"
        assert info1["lang"] == "zh"
        assert info1["prompt"] == "专业词汇A"
        assert info1["aligner"] is True
        assert info1["has_aligner"] is True
        assert (0, 0, 0.0) in progs1  # loading_model progress forwarded on cold boot

        # Slot must be IDLE (ACTIVE -> IDLE), human-readable model_id preserved, PID still alive!
        snap_after_1 = arb.status_snapshot()
        assert len(snap_after_1.slots) == 1
        slot1 = snap_after_1.slots[0]
        assert slot1.state == ArbitratorSlotState.IDLE
        assert slot1.active_leases == 0
        assert slot1.model_id == "qwen3_asr_torch:qwen3-asr-1.7b-hf"
        assert slot1.estimated_vram_mib == QWEN3_TORCH_VRAM_WITH_ALIGNER_MIB
        warm_pid = int(info1["pid"])
        assert psutil.pid_exists(warm_pid)

        # Simulate external desktop GPU usage dropping headroom into borderline [5200, 7200) MiB range!
        # Because the IDLE warm slot ALREADY holds aligner_dir, Job 2 MUST skip downgrade and reuse the slot.
        telemetry.used_mib = 5500.0  # 12288 - 5500 - 1228.8 = 5559.2 MiB (borderline!)
        segs2: list[TranscriptSegment] = []
        res2 = await runner.run(
            AsrJobRequest(
                job_id="warm-q2",
                media_path="ep02.mp4",
                language="ja",
                engine=AsrEngineKind.QWEN3_ASR_TORCH,
                prompt="千早爱音, 高松灯",
                use_forced_aligner=True,
            ),
            cancel_event=asyncio.Event(),
            on_segment=lambda seg, _p, _t, _r: segs2.append(seg),
            on_progress=lambda *_a: None,
        )
        assert res2.segment_count == 1
        info2 = json.loads(segs2[0].text)
        assert info2["pid"] == warm_pid  # SAME OS process reused!
        assert info2["job_id"] == "warm-q2"
        assert info2["media"] == "ep02.mp4"
        assert info2["lang"] == "ja"
        assert info2["prompt"] == "千早爱音, 高松灯"
        assert info2["aligner"] is True

        # Job 3: Third file switching back to English with empty prompt -> STILL 1 spawn total!
        segs3: list[TranscriptSegment] = []
        await runner.run(
            AsrJobRequest(
                job_id="warm-q3",
                media_path="ep03.mp4",
                language="en",
                engine=AsrEngineKind.QWEN3_ASR_TORCH,
                prompt="",
                use_forced_aligner=True,
            ),
            cancel_event=asyncio.Event(),
            on_segment=lambda seg, _p, _t, _r: segs3.append(seg),
            on_progress=lambda *_a: None,
        )
        info3 = json.loads(segs3[0].text)
        assert info3["pid"] == warm_pid
        assert info3["lang"] == "en"
        assert info3["prompt"] == ""

        spawns = _read_spawn_records(spawn_log)
        assert len(spawns) == 1
        assert arb.status_snapshot().active_slot_ids == (slot1.slot_id,)
    finally:
        runner.shutdown()

    assert arb.status_snapshot().active_slot_ids == ()
    assert runner.warm_slot_ids == ()
    assert _wait_pid_gone(warm_pid)


async def test_warm_slot_whisper_torch_strips_prompt_in_daemon_transcribe(tmp_path: Path) -> None:
    """DEC-027: whisper_torch warm reuse strips prompt to empty string in per-job stdin JSON."""
    cfg, env_mgr, worker_script, spawn_log = _setup_asr_env_fixtures(tmp_path)
    arb = VramArbitrator(
        job_backend=PerSlotJobManager(),
        telemetry=_MutableTelemetry(total_mib=8192.0, used_mib=1000.0),
    )
    runner = SubprocessAsrWorkerRunner(
        config=cfg,
        vram_arbitrator=arb,
        env_manager=env_mgr,
        worker_script=worker_script,
        python_override=Path(sys.executable),
        warm_slot_idle_ttl_sec=60.0,
    )
    try:
        segs: list[TranscriptSegment] = []
        for idx, lang in enumerate(("ja", "en"), start=1):
            await runner.run(
                AsrJobRequest(
                    job_id=f"wt-{idx}",
                    media_path=f"radio_{idx}.mp4",
                    language=lang,
                    engine=AsrEngineKind.WHISPER_TORCH,
                    prompt="MUST_BE_STRIPPED",
                ),
                cancel_event=asyncio.Event(),
                on_segment=lambda seg, _p, _t, _r: segs.append(seg),
                on_progress=lambda *_a: None,
            )
        assert len(segs) == 2
        d1, d2 = json.loads(segs[0].text), json.loads(segs[1].text)
        assert d1["pid"] == d2["pid"]
        assert d1["prompt"] == "" and d2["prompt"] == ""
        assert d1["lang"] == "ja" and d2["lang"] == "en"
        assert len(_read_spawn_records(spawn_log)) == 1
        assert arb.status_snapshot().slots[0].estimated_vram_mib == WHISPER_TORCH_VRAM_MIB
    finally:
        runner.shutdown()


# =============================================================================
# 4. Mismatched Reuse Key Eviction & Disabled TTL (One-Shot) Mode
# =============================================================================


async def test_warm_slot_evicts_mismatched_reuse_key_with_same_model_id_and_supports_oneshot_disable(
    tmp_path: Path,
) -> None:
    cfg, env_mgr, worker_script, spawn_log = _setup_asr_env_fixtures(tmp_path)
    arb = VramArbitrator(
        job_backend=PerSlotJobManager(),
        telemetry=_MutableTelemetry(total_mib=12288.0, used_mib=1000.0),
    )
    runner = SubprocessAsrWorkerRunner(
        config=cfg,
        vram_arbitrator=arb,
        env_manager=env_mgr,
        worker_script=worker_script,
        python_override=Path(sys.executable),
        warm_slot_idle_ttl_sec=60.0,
    )
    try:
        # 1. SenseVoice zh -> ja: SAME ManagedSlot.model_id, DIFFERENT baked_lang reuse_key -> must evict & respawn!
        segs_sv1: list[TranscriptSegment] = []
        await runner.run(
            AsrJobRequest(job_id="sv-1", media_path="a.mp4", language="zh", engine=AsrEngineKind.SENSEVOICE),
            cancel_event=asyncio.Event(),
            on_segment=lambda seg, *_a: segs_sv1.append(seg),
            on_progress=lambda *_a: None,
        )
        pid_sv1 = int(json.loads(segs_sv1[0].text)["pid"])
        assert psutil.pid_exists(pid_sv1)

        segs_sv2: list[TranscriptSegment] = []
        await runner.run(
            AsrJobRequest(job_id="sv-2", media_path="b.mp4", language="ja", engine=AsrEngineKind.SENSEVOICE),
            cancel_event=asyncio.Event(),
            on_segment=lambda seg, *_a: segs_sv2.append(seg),
            on_progress=lambda *_a: None,
        )
        pid_sv2 = int(json.loads(segs_sv2[0].text)["pid"])
        assert pid_sv2 != pid_sv1
        assert _wait_pid_gone(pid_sv1)
        assert len(_read_spawn_records(spawn_log)) == 2

        # 2. Qwen3-ASR aligner=True -> aligner=False: SAME model_id, DIFFERENT reuse_key -> evict & respawn!
        segs_q1: list[TranscriptSegment] = []
        await runner.run(
            AsrJobRequest(
                job_id="qm-1",
                media_path="c.mp4",
                engine=AsrEngineKind.QWEN3_ASR_TORCH,
                use_forced_aligner=True,
            ),
            cancel_event=asyncio.Event(),
            on_segment=lambda seg, *_a: segs_q1.append(seg),
            on_progress=lambda *_a: None,
        )
        q1_info = json.loads(segs_q1[0].text)
        assert q1_info["has_aligner"] is True

        segs_q2: list[TranscriptSegment] = []
        await runner.run(
            AsrJobRequest(
                job_id="qm-2",
                media_path="d.mp4",
                engine=AsrEngineKind.QWEN3_ASR_TORCH,
                use_forced_aligner=False,
            ),
            cancel_event=asyncio.Event(),
            on_segment=lambda seg, *_a: segs_q2.append(seg),
            on_progress=lambda *_a: None,
        )
        q2_info = json.loads(segs_q2[0].text)
        assert q2_info["pid"] != q1_info["pid"]
        assert q2_info["has_aligner"] is False
        assert _wait_pid_gone(int(q1_info["pid"]))
        # Active Qwen3 slot now reserves no-aligner VRAM (5120 MiB).
        qwen_slots = [s for s in arb.status_snapshot().slots if s.model_id == "qwen3_asr_torch:qwen3-asr-1.7b-hf"]
        assert len(qwen_slots) == 1
        assert qwen_slots[0].estimated_vram_mib == QWEN3_TORCH_VRAM_NO_ALIGNER_MIB
    finally:
        runner.shutdown()

    # 3. warm_slot_idle_ttl_sec <= 0 disables daemon reuse and preserves legacy one-shot behavior.
    spawn_log.unlink(missing_ok=True)
    arb_oneshot = VramArbitrator(
        job_backend=PerSlotJobManager(),
        telemetry=HardwareTelemetryProvider(enable_native_probes=False),
    )
    runner_oneshot = SubprocessAsrWorkerRunner(
        config=cfg,
        vram_arbitrator=arb_oneshot,
        env_manager=env_mgr,
        worker_script=worker_script,
        python_override=Path(sys.executable),
        warm_slot_idle_ttl_sec=0.0,
    )
    segs_os: list[TranscriptSegment] = []
    for idx in (1, 2):
        await runner_oneshot.run(
            AsrJobRequest(job_id=f"os-{idx}", media_path=f"m{idx}.mp4", engine=AsrEngineKind.SENSEVOICE),
            cancel_event=asyncio.Event(),
            on_segment=lambda seg, *_a: segs_os.append(seg),
            on_progress=lambda *_a: None,
        )
    assert len(segs_os) == 2
    assert segs_os[0].text.startswith("oneshot|")
    assert segs_os[1].text.startswith("oneshot|")
    assert len(_read_spawn_records(spawn_log)) == 2
    assert arb_oneshot.status_snapshot().active_slot_ids == ()


# =============================================================================
# 5. Idle TTL Auto-Eviction, VRAM Pressure Eviction & Panic Free VRAM
# =============================================================================


async def test_warm_slot_idle_ttl_eviction_vram_pressure_and_panic_free(tmp_path: Path) -> None:
    cfg, env_mgr, worker_script, spawn_log = _setup_asr_env_fixtures(tmp_path)

    # 1. Idle TTL automatically evicts IDLE warm daemon with 0 orphans.
    arb_ttl = VramArbitrator(
        job_backend=PerSlotJobManager(),
        telemetry=HardwareTelemetryProvider(enable_native_probes=False),
    )
    runner_ttl = SubprocessAsrWorkerRunner(
        config=cfg,
        vram_arbitrator=arb_ttl,
        env_manager=env_mgr,
        worker_script=worker_script,
        python_override=Path(sys.executable),
        warm_slot_idle_ttl_sec=0.35,
    )
    try:
        segs: list[TranscriptSegment] = []
        await runner_ttl.run(
            AsrJobRequest(job_id="ttl-1", media_path="a.mp4", engine=AsrEngineKind.SENSEVOICE),
            cancel_event=asyncio.Event(),
            on_segment=lambda seg, *_a: segs.append(seg),
            on_progress=lambda *_a: None,
        )
        ttl_pid = int(json.loads(segs[0].text)["pid"])
        assert len(arb_ttl.status_snapshot().active_slot_ids) == 1
        assert psutil.pid_exists(ttl_pid)

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and arb_ttl.status_snapshot().active_slot_ids:
            await asyncio.sleep(0.05)

        assert arb_ttl.status_snapshot().active_slot_ids == ()
        assert runner_ttl.warm_slot_ids == ()
        assert _wait_pid_gone(ttl_pid)
    finally:
        runner_ttl.shutdown()

    # 2. VRAM pressure on 8 GB GPU deterministically evicts IDLE warm Qwen3 (5120 MiB) to fit Whisper (3072 MiB).
    telemetry_8g = _MutableTelemetry(total_mib=8192.0, used_mib=800.0)
    arb_8g = VramArbitrator(job_backend=PerSlotJobManager(), telemetry=telemetry_8g)
    runner_8g = SubprocessAsrWorkerRunner(
        config=cfg,
        vram_arbitrator=arb_8g,
        env_manager=env_mgr,
        worker_script=worker_script,
        python_override=Path(sys.executable),
        warm_slot_idle_ttl_sec=60.0,
    )
    try:
        segs_q: list[TranscriptSegment] = []
        await runner_8g.run(
            AsrJobRequest(
                job_id="vp-qwen",
                media_path="q.mp4",
                engine=AsrEngineKind.QWEN3_ASR_TORCH,
                use_forced_aligner=False,
            ),
            cancel_event=asyncio.Event(),
            on_segment=lambda seg, *_a: segs_q.append(seg),
            on_progress=lambda *_a: None,
        )
        qwen_pid = int(json.loads(segs_q[0].text)["pid"])
        qwen_slot_id = arb_8g.status_snapshot().active_slot_ids[0]
        assert psutil.pid_exists(qwen_pid)

        # Now request Whisper Torch (3072 MiB): net available with 5120 MiB warm slot = 1248 < 3072 -> auto-evict!
        segs_w: list[TranscriptSegment] = []
        await runner_8g.run(
            AsrJobRequest(job_id="vp-whisper", media_path="w.mp4", engine=AsrEngineKind.WHISPER_TORCH),
            cancel_event=asyncio.Event(),
            on_segment=lambda seg, *_a: segs_w.append(seg),
            on_progress=lambda *_a: None,
        )
        whisper_pid = int(json.loads(segs_w[0].text)["pid"])
        assert whisper_pid != qwen_pid
        assert _wait_pid_gone(qwen_pid)
        assert qwen_slot_id not in arb_8g.status_snapshot().active_slot_ids
        assert qwen_slot_id not in runner_8g.warm_slot_ids

        # 3. panic_free_vram() kills IDLE warm daemon AND its grandchild process in <1.5s with 0 orphans!
        gc_pid_file = tmp_path / "gc_pid.txt"
        await runner_8g.run(
            AsrJobRequest(
                job_id="vp-gc",
                media_path=f"__SPAWN_GRANDCHILD__:{gc_pid_file}",
                engine=AsrEngineKind.WHISPER_TORCH,
            ),
            cancel_event=asyncio.Event(),
            on_segment=lambda *_a: None,
            on_progress=lambda *_a: None,
        )
        gc_pid = int(gc_pid_file.read_text(encoding="utf-8").strip())
        assert psutil.pid_exists(whisper_pid) and psutil.pid_exists(gc_pid)

        t0 = time.perf_counter()
        panic = arb_8g.panic_free_vram()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 1500.0
        assert panic.orphans_remaining == 0
        assert _wait_pid_gone(whisper_pid)
        assert _wait_pid_gone(gc_pid)

        # After panic_free_vram(), next job cold-boots cleanly without stale warm-slot failures.
        spawns_before = len(_read_spawn_records(spawn_log))
        segs_after: list[TranscriptSegment] = []
        await runner_8g.run(
            AsrJobRequest(job_id="vp-after-panic", media_path="after.mp4", engine=AsrEngineKind.WHISPER_TORCH),
            cancel_event=asyncio.Event(),
            on_segment=lambda seg, *_a: segs_after.append(seg),
            on_progress=lambda *_a: None,
        )
        assert len(_read_spawn_records(spawn_log)) == spawns_before + 1
        assert int(json.loads(segs_after[0].text)["pid"]) != whisper_pid
    finally:
        runner_8g.shutdown()


# =============================================================================
# 6. Recoverable vs Fatal Errors, Cancel, job_id Mismatch, EOF & Broken Pipe
# =============================================================================


async def test_warm_slot_recoverable_vs_fatal_cancel_mismatch_eof_and_broken_pipe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, env_mgr, worker_script, _ = _setup_asr_env_fixtures(tmp_path)
    telemetry = _MutableTelemetry(total_mib=12288.0, used_mib=1000.0)
    arb = VramArbitrator(job_backend=PerSlotJobManager(), telemetry=telemetry)
    runner = SubprocessAsrWorkerRunner(
        config=cfg,
        vram_arbitrator=arb,
        env_manager=env_mgr,
        worker_script=worker_script,
        python_override=Path(sys.executable),
        warm_slot_idle_ttl_sec=60.0,
    )
    try:
        # 1. Boot warm CUDA daemon (Job 1)
        segs1: list[TranscriptSegment] = []
        await runner.run(
            AsrJobRequest(
                job_id="err-1",
                media_path="ok1.mp4",
                engine=AsrEngineKind.QWEN3_ASR_TORCH,
                use_forced_aligner=False,
            ),
            cancel_event=asyncio.Event(),
            on_segment=lambda seg, *_a: segs1.append(seg),
            on_progress=lambda *_a: None,
        )
        pid1 = int(json.loads(segs1[0].text)["pid"])

        # 2. Recoverable error (`fatal: false`): fails job, releases slot to IDLE, and Job 3 REUSES PID 1!
        with pytest.raises(RuntimeError, match="recoverable media missing"):
            await runner.run(
                AsrJobRequest(
                    job_id="err-2-rec",
                    media_path="__RECOVERABLE_ERROR__",
                    engine=AsrEngineKind.QWEN3_ASR_TORCH,
                    use_forced_aligner=False,
                ),
                cancel_event=asyncio.Event(),
                on_segment=lambda *_a: None,
                on_progress=lambda *_a: None,
            )
        assert len(arb.status_snapshot().active_slot_ids) == 1
        assert arb.status_snapshot().slots[0].state == ArbitratorSlotState.IDLE
        assert psutil.pid_exists(pid1)

        segs3: list[TranscriptSegment] = []
        await runner.run(
            AsrJobRequest(
                job_id="err-3-reuse",
                media_path="ok3.mp4",
                engine=AsrEngineKind.QWEN3_ASR_TORCH,
                use_forced_aligner=False,
            ),
            cancel_event=asyncio.Event(),
            on_segment=lambda seg, *_a: segs3.append(seg),
            on_progress=lambda *_a: None,
        )
        assert int(json.loads(segs3[0].text)["pid"]) == pid1

        # 3. Fatal error (`fatal: true`): EVICTS slot, kills PID 1, updates _last_cuda_release_monotonic!
        runner._last_cuda_release_monotonic = 0.0
        with pytest.raises(RuntimeError, match="synthetic CUDA OOM"):
            await runner.run(
                AsrJobRequest(
                    job_id="err-4-fatal",
                    media_path="__FATAL_ERROR__",
                    engine=AsrEngineKind.QWEN3_ASR_TORCH,
                    use_forced_aligner=False,
                ),
                cancel_event=asyncio.Event(),
                on_segment=lambda *_a: None,
                on_progress=lambda *_a: None,
            )
        assert arb.status_snapshot().active_slot_ids == ()
        assert runner.warm_slot_ids == ()
        assert runner._last_cuda_release_monotonic > 0.0
        assert _wait_pid_gone(pid1)

        # 4. Cancellation during active warm daemon job -> ALWAYS evicts & kills process!
        segs5: list[TranscriptSegment] = []
        await runner.run(
            AsrJobRequest(
                job_id="err-5-boot",
                media_path="ok5.mp4",
                engine=AsrEngineKind.QWEN3_ASR_TORCH,
                use_forced_aligner=False,
            ),
            cancel_event=asyncio.Event(),
            on_segment=lambda seg, *_a: segs5.append(seg),
            on_progress=lambda *_a: None,
        )
        pid2 = int(json.loads(segs5[0].text)["pid"])
        assert pid2 != pid1

        cancel_ev = asyncio.Event()

        async def _trigger_cancel() -> None:
            await asyncio.sleep(0.15)
            cancel_ev.set()

        cancel_task = asyncio.create_task(_trigger_cancel())
        try:
            with pytest.raises(AsrJobCancelledError):
                await runner.run(
                    AsrJobRequest(
                        job_id="err-6-cancel",
                        media_path="__HOLD_UNTIL_KILL__",
                        engine=AsrEngineKind.QWEN3_ASR_TORCH,
                        use_forced_aligner=False,
                    ),
                    cancel_event=cancel_ev,
                    on_segment=lambda *_a: None,
                    on_progress=lambda *_a: None,
                )
        finally:
            await cancel_task
        assert arb.status_snapshot().active_slot_ids == ()
        assert _wait_pid_gone(pid2)

        # 5. job_id mismatch -> ALWAYS evicts!
        with pytest.raises(RuntimeError, match="protocol mismatch"):
            await runner.run(
                AsrJobRequest(
                    job_id="err-7-mismatch",
                    media_path="__WRONG_JOB_ID__",
                    engine=AsrEngineKind.SENSEVOICE,
                ),
                cancel_event=asyncio.Event(),
                on_segment=lambda *_a: None,
                on_progress=lambda *_a: None,
            )
        assert arb.status_snapshot().active_slot_ids == ()

        # 6. Unexpected EOF mid-job -> ALWAYS evicts!
        with pytest.raises(RuntimeError, match="未收到 done"):
            await runner.run(
                AsrJobRequest(
                    job_id="err-8-eof",
                    media_path="__UNEXPECTED_EOF__",
                    engine=AsrEngineKind.SENSEVOICE,
                ),
                cancel_event=asyncio.Event(),
                on_segment=lambda *_a: None,
                on_progress=lambda *_a: None,
            )
        assert arb.status_snapshot().active_slot_ids == ()

        # 7. Broken stdin pipe on warm slot -> ALWAYS evicts!
        await runner.run(
            AsrJobRequest(job_id="err-9-prime", media_path="ok9.mp4", engine=AsrEngineKind.SENSEVOICE),
            cancel_event=asyncio.Event(),
            on_segment=lambda *_a: None,
            on_progress=lambda *_a: None,
        )
        warm_slot_id = runner.warm_slot_ids[0]
        warm_proc = runner._warm_slots[warm_slot_id].proc
        broken_pid = warm_proc.pid

        def _raise_broken_pipe(_line: str) -> None:
            raise BrokenPipeError("synthetic broken stdin pipe")

        monkeypatch.setattr(warm_proc, "write_stdin_line", _raise_broken_pipe)
        with pytest.raises(RuntimeError, match="stdin"):
            await runner.run(
                AsrJobRequest(job_id="err-10-broken", media_path="ok10.mp4", engine=AsrEngineKind.SENSEVOICE),
                cancel_event=asyncio.Event(),
                on_segment=lambda *_a: None,
                on_progress=lambda *_a: None,
            )
        assert arb.status_snapshot().active_slot_ids == ()
        assert runner.warm_slot_ids == ()
        assert _wait_pid_gone(broken_pid)

        # 8. Warm daemon dying unexpectedly while IDLE -> pruned & cold-respawned cleanly on next job!
        await runner.run(
            AsrJobRequest(job_id="err-11-prime", media_path="ok11.mp4", engine=AsrEngineKind.SENSEVOICE),
            cancel_event=asyncio.Event(),
            on_segment=lambda *_a: None,
            on_progress=lambda *_a: None,
        )
        dying_slot_id = runner.warm_slot_ids[0]
        dying_proc = runner._warm_slots[dying_slot_id].proc
        dying_pid = dying_proc.pid
        dying_proc.close_stdin()
        assert dying_proc.wait(timeout_sec=5.0) == 0
        assert _wait_pid_gone(dying_pid)

        segs_recover: list[TranscriptSegment] = []
        await runner.run(
            AsrJobRequest(job_id="err-12-respawn", media_path="ok12.mp4", engine=AsrEngineKind.SENSEVOICE),
            cancel_event=asyncio.Event(),
            on_segment=lambda seg, *_a: segs_recover.append(seg),
            on_progress=lambda *_a: None,
        )
        new_pid = int(json.loads(segs_recover[0].text)["pid"])
        assert new_pid != dying_pid
        assert dying_slot_id not in arb.status_snapshot().active_slot_ids

        # 9. Daemon inactivity timeout -> ALWAYS evicts & terminates process!
        timeout_arb = VramArbitrator(
            job_backend=PerSlotJobManager(),
            telemetry=HardwareTelemetryProvider(enable_native_probes=False),
        )
        timeout_runner = SubprocessAsrWorkerRunner(
            config=cfg,
            vram_arbitrator=timeout_arb,
            env_manager=env_mgr,
            worker_script=worker_script,
            python_override=Path(sys.executable),
            line_timeout_sec=0.35,
            warm_slot_idle_ttl_sec=60.0,
        )
        try:
            with pytest.raises(TimeoutError):
                await timeout_runner.run(
                    AsrJobRequest(
                        job_id="err-13-timeout",
                        media_path="__HOLD_UNTIL_KILL__",
                        engine=AsrEngineKind.SENSEVOICE,
                    ),
                    cancel_event=asyncio.Event(),
                    on_segment=lambda *_a: None,
                    on_progress=lambda *_a: None,
                )
            assert timeout_arb.status_snapshot().active_slot_ids == ()
            assert timeout_runner.warm_slot_ids == ()
        finally:
            timeout_runner.shutdown()
    finally:
        runner.shutdown()


# =============================================================================
# 7. AsrService.shutdown() Integration & Warm Reuse Across Serial Queue
# =============================================================================


async def test_asr_service_reuses_warm_slot_and_shutdown_evicts_cleanly(tmp_path: Path) -> None:
    cfg, env_mgr, worker_script, spawn_log = _setup_asr_env_fixtures(tmp_path)
    bus = GatewayEventBus(channel="wield-dev-test")
    arb = VramArbitrator(
        job_backend=PerSlotJobManager(),
        telemetry=HardwareTelemetryProvider(enable_native_probes=False),
    )
    runner = SubprocessAsrWorkerRunner(
        config=cfg,
        vram_arbitrator=arb,
        env_manager=env_mgr,
        worker_script=worker_script,
        python_override=Path(sys.executable),
        warm_slot_idle_ttl_sec=60.0,
    )
    svc = AsrService(event_bus=bus, worker_runner=runner)

    try:
        svc.submit_job(
            AsrJobRequest(job_id="svc-1", media_path="f1.mp4", engine=AsrEngineKind.PARAFORMER, language="zh"),
            media_key="mk-1",
        )
        svc.submit_job(
            AsrJobRequest(job_id="svc-2", media_path="f2.mp4", engine=AsrEngineKind.PARAFORMER, language="en"),
            media_key="mk-2",
        )

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            p1 = svc.get_job("svc-1")
            p2 = svc.get_job("svc-2")
            if (
                p1 is not None
                and p2 is not None
                and p1.status == TranscriptStatus.COMPLETED
                and p2.status == TranscriptStatus.COMPLETED
            ):
                break
            await asyncio.sleep(0.03)

        segs1 = svc.get_job_segments("svc-1")
        segs2 = svc.get_job_segments("svc-2")
        assert segs1 is not None and len(segs1) == 1
        assert segs2 is not None and len(segs2) == 1
        pid1 = int(json.loads(segs1[0].text)["pid"])
        pid2 = int(json.loads(segs2[0].text)["pid"])
        assert pid1 == pid2
        assert len(_read_spawn_records(spawn_log)) == 1
        assert len(arb.status_snapshot().active_slot_ids) == 1
        assert psutil.pid_exists(pid1)
    finally:
        await svc.shutdown()

    # AsrService.shutdown() invoked runner.shutdown() and evicted the warm daemon cleanly!
    assert arb.status_snapshot().active_slot_ids == ()
    assert runner.warm_slot_ids == ()
    assert _wait_pid_gone(pid1)


# =============================================================================
# 8. GatewayEventBus High-Throughput SSE Burst Hardening (4096 queue / 1024 history)
# =============================================================================


async def test_gateway_event_bus_burst_defaults_handle_over_256_events_without_drops() -> None:
    assert DEFAULT_EVENT_BUS_MAX_QUEUE_SIZE == 4096
    assert DEFAULT_EVENT_BUS_MAX_HISTORY == 1024

    bus = GatewayEventBus(channel="wield-dev-test")
    sub = bus.open_subscription()
    burst_count = 1200  # >4x old 256 limit, also tests 1024 history retention!

    try:
        for idx in range(burst_count):
            seg = TranscriptSegment(index=idx, start_ms=idx * 1000, end_ms=(idx + 1) * 1000, text=f"seg-{idx}")
            bus.publish(
                GatewayEventKind.ASR_SEGMENT_READY,
                AsrSegmentReadyEvent(
                    timestamp_utc="2026-12-13T00:00:00Z",
                    job_id="burst-job",
                    segment=seg,
                    progress_ratio=round((idx + 1) / burst_count, 4),
                    processed_ms=(idx + 1) * 1000,
                    total_ms=burst_count * 1000,
                ),
            )

        # Live subscriber receives ALL 1200 burst events with ZERO drops!
        received_seqs: list[int] = []
        for _ in range(burst_count):
            timed_out, ev = await sub.next_event(timeout=1.0)
            assert timed_out is False
            assert ev is not None
            received_seqs.append(ev.sequence)
        assert received_seqs == list(range(1, burst_count + 1))

        # Replay subscriber from Last-Event-ID=0 retains the latest 1024 events (not old 256).
        replay_sub = bus.open_subscription(last_event_id=0)
        try:
            replayed: list[int] = []
            for _ in range(DEFAULT_EVENT_BUS_MAX_HISTORY):
                timed_out, ev = await replay_sub.next_event(timeout=1.0)
                assert timed_out is False
                assert ev is not None
                replayed.append(ev.sequence)
            assert len(replayed) == 1024
            assert replayed[0] == burst_count - 1024 + 1
            assert replayed[-1] == burst_count
        finally:
            replay_sub.close()
    finally:
        sub.close()
        bus.close()


# =============================================================================
# 9. Review Regressions: Stdin Lock Serialization, POSIX Wait Parity & External Eviction TTL
# =============================================================================


def test_stdin_write_close_serialization_and_posix_wait_timeout_eviction_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `_stdin_lock` serializes write vs close without blocking `terminate_job`, and POSIX `wait` parity."""
    # 1. PosixSlotProcess: concurrent write_stdin_line vs close()/close_stdin() never races on BufferedWriter,
    #    while terminate_job() remains unblocked while _stdin_lock is held.
    write_entered = threading.Event()
    allow_write_finish = threading.Event()
    close_order: list[str] = []

    class _BlockingStdin(io.BytesIO):
        def write(self, b: Any) -> int:
            write_entered.set()
            assert allow_write_finish.wait(timeout=3.0)
            close_order.append("write_done")
            return super().write(b)

        def close(self) -> None:
            close_order.append("stdin_closed")
            super().close()

    class _SlowExitPopen:
        def __init__(self, argv: list[str], **kwargs: Any) -> None:
            del argv, kwargs
            self.pid = 51515
            self.stdin = _BlockingStdin()
            self.stdout = io.BytesIO()
            self.stderr = io.BytesIO()
            self._exited = False
            self.kill_calls = 0

        def poll(self) -> int | None:
            return 0 if self._exited else None

        def wait(self, timeout: float | None = None) -> int:
            if not self._exited:
                raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout or 0.0)
            return 0

        def kill(self) -> None:
            self.kill_calls += 1
            self._exited = True

    monkeypatch.setattr(subprocess, "Popen", _SlowExitPopen)
    posix_proc = PosixSlotProcess(["python", "-c", "pass"], enable_stdin=True)

    # wait() must translate subprocess.TimeoutExpired -> TimeoutError for ManagedSlotProcess parity.
    with pytest.raises(TimeoutError):
        posix_proc.wait(timeout_sec=0.05)

    writer_err: list[BaseException] = []

    def _writer() -> None:
        try:
            posix_proc.write_stdin_line('{"type":"ping","id":"1"}')
        except BaseException as exc:
            writer_err.append(exc)

    t_write = threading.Thread(target=_writer, daemon=True)
    t_write.start()
    assert write_entered.wait(timeout=3.0)

    # terminate_job() must NOT deadlock on _stdin_lock while write_stdin_line() is in flight!
    posix_proc.terminate_job(1)
    assert posix_proc.is_exited()

    t_close = threading.Thread(target=posix_proc.close, daemon=True)
    t_close.start()
    time.sleep(0.05)
    # close() must NOT have closed stdin while write_stdin_line() still holds _stdin_lock!
    assert "stdin_closed" not in close_order
    allow_write_finish.set()
    t_write.join(timeout=3.0)
    t_close.join(timeout=3.0)
    assert not writer_err
    assert close_order == ["write_done", "stdin_closed"]

    # 2. SubprocessAsrWorkerRunner.shutdown() with a PosixSlotProcess whose graceful wait() hits TimeoutExpired
    #    must catch TimeoutError, force-terminate via terminate_job(1), and continue evicting remaining warm slots.
    cfg, env_mgr, worker_script, _ = _setup_asr_env_fixtures(tmp_path)
    arb = VramArbitrator(
        job_backend=PerSlotJobManager(),
        telemetry=HardwareTelemetryProvider(enable_native_probes=False),
    )
    runner = SubprocessAsrWorkerRunner(
        config=cfg,
        vram_arbitrator=arb,
        env_manager=env_mgr,
        worker_script=worker_script,
        python_override=Path(sys.executable),
        warm_slot_idle_ttl_sec=60.0,
    )

    class _HungShutdownPopen:
        def __init__(self, argv: list[str], **kwargs: Any) -> None:
            del argv, kwargs
            self.pid = 61616
            self.stdin = io.BytesIO()
            self.stdout = io.BytesIO()
            self.stderr = io.BytesIO()
            self._exited = False
            self.killed = False

        def poll(self) -> int | None:
            return 0 if self._exited else None

        def wait(self, timeout: float | None = None) -> int:
            if not self._exited:
                raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout or 0.0)
            return 0

        def kill(self) -> None:
            self.killed = True
            self._exited = True

    monkeypatch.setattr(subprocess, "Popen", _HungShutdownPopen)
    p1 = PosixSlotProcess(["python", "-c", "pass"], enable_stdin=True)
    p2 = PosixSlotProcess(["python", "-c", "pass"], enable_stdin=True)
    acq1 = arb.acquire_slot("sensevoice:m1", 0.0, allow_reuse=False, spawn_fn=lambda _sid: p1.pid)
    acq2 = arb.acquire_slot("paraformer:m2", 0.0, allow_reuse=False, spawn_fn=lambda _sid: p2.pid)
    assert isinstance(arb.job_backend, PerSlotJobManager)
    arb.job_backend.attach_process(acq1.slot.slot_id, p1)
    arb.job_backend.attach_process(acq2.slot.slot_id, p2)
    assert runner._park_warm_slot(
        slot_id=acq1.slot.slot_id,
        arbitrator_model_id="sensevoice:m1",
        reuse_key=("k1",),
        proc=p1,
        estimated_vram_mib=0.0,
        aligner_dir=None,
        env_name="asr-cpu",
    )
    assert runner._park_warm_slot(
        slot_id=acq2.slot.slot_id,
        arbitrator_model_id="paraformer:m2",
        reuse_key=("k2",),
        proc=p2,
        estimated_vram_mib=0.0,
        aligner_dir=None,
        env_name="asr-cpu",
    )
    runner.shutdown()
    assert runner.warm_slot_ids == ()
    assert arb.status_snapshot().active_slot_ids == ()
    assert p1.is_exited() and p2.is_exited()
    assert p1._proc.stdin is not None and p1._proc.stdin.closed
    assert p2._proc.stdin is not None and p2._proc.stdin.closed

    # 3. Win32 PerSlotJobProcess: close() releases _lock before close_stdin(), and terminate_job() never blocks.
    if sys.platform == "win32":
        win_proc = spawn_slot_process(
            [sys.executable, "-I", "-X", "utf8", "-c", "import sys; sys.stdin.read()"],
            enable_stdin=True,
        )
        try:
            with win_proc._stdin_lock:  # type: ignore[attr-defined]
                win_proc.terminate_job(1)
            assert win_proc.is_exited()
        finally:
            win_proc.close()
        assert getattr(win_proc, "h_stdin_write", None) is None


async def test_idle_ttl_cleans_up_stale_warm_slot_after_external_panic_free_eviction(tmp_path: Path) -> None:
    """When `panic_free_vram()` evicts an IDLE warm slot externally, the TTL timer pops the stale entry."""
    cfg, env_mgr, worker_script, _ = _setup_asr_env_fixtures(tmp_path)
    arb = VramArbitrator(
        job_backend=PerSlotJobManager(),
        telemetry=_MutableTelemetry(total_mib=12288.0, used_mib=1000.0),
    )
    runner = SubprocessAsrWorkerRunner(
        config=cfg,
        vram_arbitrator=arb,
        env_manager=env_mgr,
        worker_script=worker_script,
        python_override=Path(sys.executable),
        warm_slot_idle_ttl_sec=0.25,
    )
    try:
        await runner.run(
            AsrJobRequest(
                job_id="ext-evict-1",
                media_path="ep01.mp4",
                engine=AsrEngineKind.QWEN3_ASR_TORCH,
                use_forced_aligner=False,
            ),
            cancel_event=asyncio.Event(),
            on_segment=lambda *_a: None,
            on_progress=lambda *_a: None,
        )
        assert len(runner.warm_slot_ids) == 1

        # External panic_free_vram() marks the slot TERMINATED outside SubprocessAsrWorkerRunner.
        panic = arb.panic_free_vram()
        assert len(panic.evicted_slot_ids) == 1
        runner._last_cuda_release_monotonic = 0.0

        # TTL timer fires and must purge the stale entry from _warm_slots and record CUDA release timestamp.
        deadline = time.monotonic() + 2.5
        while runner.warm_slot_ids and time.monotonic() < deadline:
            await asyncio.sleep(0.03)
        assert runner.warm_slot_ids == ()
        assert runner._last_cuda_release_monotonic > 0.0
    finally:
        runner.shutdown()
