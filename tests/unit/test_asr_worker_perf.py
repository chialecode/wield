"""Quiet offline unit tests for ASR worker batching, VAD overlap, Torch/Sherpa optimizations, and daemon mode."""

from __future__ import annotations

import contextlib
import importlib
import io
import json
from pathlib import Path
import struct
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from wield.gateway.workers import asr_worker


class _FakeNumpyArray:
    """Lightweight 1D/2D array test double that works with zero third-party numpy installed."""

    def __init__(self, data: list[float], *, ndim: int = 1) -> None:
        self._data = [float(x) for x in data]
        self.ndim = ndim
        self.size = len(self._data)
        self.shape = (len(self._data),) if ndim == 1 else (1, len(self._data))

    def __len__(self) -> int:
        if self.ndim == 0:
            raise TypeError("len() of unsized object")
        return len(self._data)

    def __getitem__(self, key: slice | int) -> Any:
        if isinstance(key, slice):
            return _FakeNumpyArray(self._data[key], ndim=1)
        return self._data[key]

    def reshape(self, *_args: int) -> _FakeNumpyArray:
        return _FakeNumpyArray(self._data, ndim=1)

    def copy(self) -> _FakeNumpyArray:
        return _FakeNumpyArray(self._data, ndim=self.ndim)

    def tolist(self) -> list[float]:
        return list(self._data)


def _make_fake_numpy() -> SimpleNamespace:
    def _asarray(data: Any, dtype: Any = None) -> _FakeNumpyArray:
        del dtype
        if isinstance(data, _FakeNumpyArray):
            return data
        return _FakeNumpyArray(list(data))

    def _frombuffer(view: Any, dtype: Any = None) -> _FakeNumpyArray:
        del dtype
        raw = bytes(view)
        count = len(raw) // 4
        return _FakeNumpyArray(list(struct.unpack(f"<{count}f", raw)))

    def _concatenate(chunks: list[_FakeNumpyArray]) -> _FakeNumpyArray:
        merged: list[float] = []
        for c in chunks:
            merged.extend(c.tolist())
        return _FakeNumpyArray(merged)

    return SimpleNamespace(
        float32="f32",
        asarray=_asarray,
        frombuffer=_frombuffer,
        concatenate=_concatenate,
    )


class _FakeTensor2D:
    def __init__(self, rows: list[list[int]]) -> None:
        self.rows = [list(r) for r in rows]
        self.shape = (len(rows), len(rows[0]) if rows else 0)

    def __getitem__(self, key: tuple[slice, slice]) -> _FakeTensor2D:
        row_slice, col_slice = key
        return _FakeTensor2D([row[col_slice] for row in self.rows[row_slice]])


class _FakeBatchEncoding(dict[str, Any]):
    def to(self, device: object, dtype: object) -> _FakeBatchEncoding:
        self["moved_device"] = device
        self["moved_dtype"] = dtype
        return self


# =============================================================================
# 1. FFmpeg Args, Hoisted NumPy Decode, Chunking, VAD Reset & Probe Overlap
# =============================================================================


def test_ffmpeg_command_flags_hoisted_numpy_and_fixed_window_vad(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cmd = asr_worker.build_ffmpeg_pcm_command("ffmpeg", "clip.mkv")
    assert "-sn" in cmd
    assert "-dn" in cmd
    assert cmd.index("-i") < cmd.index("-sn") < cmd.index("-vn")
    assert cmd.index("-i") < cmd.index("-dn") < cmd.index("-vn")
    # Preserve existing contract for trailing 8 arguments.
    assert cmd[-8:] == ["-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "pipe:1"]

    # Hoisted `_NP` decode must NEVER call `importlib.import_module("numpy")` per chunk.
    orig_import = importlib.import_module

    def _forbid_numpy_import(name: str, package: str | None = None) -> object:
        if name == "numpy":
            raise AssertionError("decode_f32le_bytes must not import numpy per chunk")
        return orig_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _forbid_numpy_import)
    monkeypatch.setattr(asr_worker, "_NP", _make_fake_numpy())

    raw_pcm = struct.pack("<5f", 0.0, 0.25, -0.5, 0.75, 1.0) + b"\x01\x02"
    decoded_np = asr_worker.decode_f32le_bytes(raw_pcm, use_numpy=True)
    assert isinstance(decoded_np, _FakeNumpyArray)
    assert decoded_np.tolist() == pytest.approx([0.0, 0.25, -0.5, 0.75, 1.0])

    decoded_py = asr_worker.decode_f32le_bytes(raw_pcm, use_numpy=False)
    assert decoded_py == pytest.approx((0.0, 0.25, -0.5, 0.75, 1.0))

    # FixedWindowPassthroughVad with numpy path + reset()
    vad_np = asr_worker.FixedWindowPassthroughVad(window_samples=512)
    vad_np.accept_waveform(_FakeNumpyArray([0.1] * 300))
    assert vad_np.pop_segments() == []
    vad_np.accept_waveform(_FakeNumpyArray([0.2] * 400))
    segs = vad_np.pop_segments()
    assert len(segs) == 1
    assert segs[0].start_sample == 0
    assert len(segs[0].samples) == 512
    vad_np.flush()
    rem = vad_np.pop_segments()
    assert len(rem) == 1
    assert rem[0].start_sample == 512
    assert len(rem[0].samples) == 188
    vad_np.reset()
    vad_np.accept_waveform(_FakeNumpyArray([0.3] * 600))
    after_reset = vad_np.pop_segments()
    assert len(after_reset) == 1
    assert after_reset[0].start_sample == 0
    assert len(after_reset[0].samples) == 512

    # FixedWindowPassthroughVad with pure-Python array('f') path + reset()
    monkeypatch.setattr(asr_worker, "_NP", None)
    vad_py = asr_worker.FixedWindowPassthroughVad(window_samples=512)
    vad_py.accept_waveform((0.25,) * 1024)
    vad_py.accept_waveform((0.5,) * 100)
    vad_py.flush()
    py_segs = vad_py.pop_segments()
    assert [(s.start_sample, len(s.samples)) for s in py_segs] == [(0, 512), (512, 512), (1024, 100)]
    vad_py.reset()
    vad_py.accept_waveform((0.5,) * 200)
    vad_py.flush()
    py_reset_segs = vad_py.pop_segments()
    assert [(s.start_sample, len(s.samples)) for s in py_reset_segs] == [(0, 200)]

    # Default chunk size raised to 16,384 samples (64 KiB) with clean trailing partial chunk handling.
    assert asr_worker.PCM_STREAM_CHUNK_SAMPLES == 16384
    fake_ffmpeg = tmp_path / "fake_ffmpeg_chunks.py"
    fake_ffmpeg.write_text(
        "\n".join(
            [
                "import struct, sys",
                "n = 16384 + 123",
                "sys.stdout.buffer.write(struct.pack(f'<{n}f', *([0.125] * n)))",
                "sys.stdout.buffer.flush()",
            ]
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    monkeypatch.setattr(
        asr_worker,
        "build_ffmpeg_pcm_command",
        lambda _ff, _media: [sys.executable, "-I", "-X", "utf8", str(fake_ffmpeg)],
    )
    chunks = list(asr_worker.iter_ffmpeg_f32le_chunks("ffmpeg", "clip.mp4"))
    assert [len(c) for c in chunks] == [16384, 123]


def test_sherpa_silero_vad_driver_reset_native_and_recreate_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vad_file = tmp_path / "silero_vad_v5.onnx"
    vad_file.write_bytes(b"vad")

    events: list[str] = []

    class _NativeResetVad:
        def __init__(self, _cfg: object, *, buffer_size_in_seconds: float) -> None:
            del buffer_size_in_seconds
            self._items = [SimpleNamespace(start=0, samples=[0.1])]
            events.append("init_native")

        def accept_waveform(self, _samples: Any) -> None:
            return None

        def flush(self) -> None:
            return None

        def empty(self) -> bool:
            return not self._items

        @property
        def front(self) -> Any:
            return self._items[0]

        def pop(self) -> None:
            self._items.pop(0)
            events.append("pop")

        def reset(self) -> None:
            events.append("native_reset")

    class _NoResetVad:
        def __init__(self, _cfg: object, *, buffer_size_in_seconds: float) -> None:
            del buffer_size_in_seconds
            events.append("init_recreated")

        def accept_waveform(self, _samples: Any) -> None:
            return None

        def flush(self) -> None:
            return None

        def empty(self) -> bool:
            return True

        def pop(self) -> None:
            return None

    active_cls: list[type[Any]] = [_NativeResetVad]
    stub_sherpa = SimpleNamespace(
        SileroVadModelConfig=lambda **kw: SimpleNamespace(**kw),
        VadModelConfig=lambda **kw: SimpleNamespace(**kw),
        VoiceActivityDetector=lambda cfg, buffer_size_in_seconds=60.0: active_cls[0](
            cfg, buffer_size_in_seconds=buffer_size_in_seconds
        ),
    )
    orig_import = importlib.import_module
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda name, package=None: stub_sherpa if name == "sherpa_onnx" else orig_import(name, package),
    )

    drv_native = asr_worker.SherpaSileroVadDriver(vad_file)
    drv_native.reset()
    assert events == ["init_native", "native_reset", "pop"]

    events.clear()
    active_cls[0] = _NoResetVad
    drv_fallback = asr_worker.SherpaSileroVadDriver(vad_file)
    drv_fallback.reset()
    assert events == ["init_recreated", "init_recreated"]


def test_oneshot_main_overlaps_probe_media_duration_with_model_loading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    media_file = tmp_path / "sample.mp4"
    media_file.write_bytes(b"mp4")
    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"ff")
    model_dir = tmp_path / "model"
    model_dir.mkdir()

    probe_started = threading.Event()
    engine_started = threading.Event()
    overlapped = [False]

    def _concurrent_probe(_ff: object, _media: object, *, timeout_sec: float = 5.0) -> int:
        del timeout_sec
        probe_started.set()
        if engine_started.wait(timeout=2.0):
            overlapped[0] = True
        return 42_500

    def _concurrent_create_engine(*_args: object, **_kwargs: object) -> Any:
        engine_started.set()
        assert probe_started.wait(timeout=2.0), "ffprobe did not overlap with model loading"
        return SimpleNamespace(recognize=lambda *_a, **_k: asr_worker.AsrRecognitionResult(text=""))

    stdout_buf = io.StringIO()
    monkeypatch.setattr(asr_worker, "probe_media_duration_ms", _concurrent_probe)
    monkeypatch.setattr(asr_worker, "create_asr_engine", _concurrent_create_engine)
    monkeypatch.setattr(asr_worker, "iter_ffmpeg_f32le_chunks", lambda *_a, **_k: iter(()))
    monkeypatch.setattr(sys, "stdout", stdout_buf)

    rc = asr_worker.main(
        [
            "--media",
            str(media_file),
            "--ffmpeg",
            str(fake_ffmpeg),
            "--model-dir",
            str(model_dir),
            "--no-vad",
        ]
    )
    assert rc == 0
    assert overlapped[0] is True
    events = [json.loads(line) for line in stdout_buf.getvalue().splitlines() if line.strip()]
    assert events[0]["type"] == "progress"
    assert events[0]["status"] == "loading_model"
    ready_ev = next(e for e in events if e["type"] == "ready")
    assert ready_ev["total_ms"] == 42_500
    assert events[-1]["type"] == "done"
    assert events[-1]["duration_ms"] == 42_500


# =============================================================================
# 2. Producer-Consumer Overlap, Error Propagation & Duration-Sorted Batching
# =============================================================================


def test_stream_vad_and_asr_overlaps_producer_and_propagates_errors() -> None:
    # A. Producer runs ahead concurrently while consumer is inside recognize_batch.
    producer_reached_chunk_2 = threading.Event()
    consumer_in_batch = threading.Event()

    class _PassthroughSegVad:
        def __init__(self) -> None:
            self._segs: list[asr_worker.VadSpeechSegment] = []
            self._cursor = 0

        def accept_waveform(self, samples: Any) -> None:
            self._segs.append(asr_worker.VadSpeechSegment(start_sample=self._cursor, samples=samples))
            self._cursor += len(samples)

        def flush(self) -> None:
            return None

        def pop_segments(self) -> list[asr_worker.VadSpeechSegment]:
            out = list(self._segs)
            self._segs.clear()
            return out

    def _slow_chunks() -> Any:
        yield (0.1,) * 8000
        yield (0.2,) * 8000
        # Consumer starts first_window=2 batch right here; producer continues concurrently!
        assert consumer_in_batch.wait(timeout=2.0)
        producer_reached_chunk_2.set()
        yield (0.3,) * 8000

    class _BlockingBatchEngine:
        def recognize(self, samples: Any, sample_rate: int = 16000) -> asr_worker.AsrRecognitionResult:
            del samples, sample_rate
            return asr_worker.AsrRecognitionResult(text="single")

        def recognize_batch(
            self, samples_list: list[Any], sample_rate: int = 16000
        ) -> list[asr_worker.AsrRecognitionResult]:
            del sample_rate
            if not consumer_in_batch.is_set():
                consumer_in_batch.set()
                assert producer_reached_chunk_2.wait(timeout=2.0), "producer did not overlap with consumer"
            return [asr_worker.AsrRecognitionResult(text=f"seg-{len(s)}") for s in samples_list]

    emitted: list[dict[str, object]] = []
    count, _dur = asr_worker.stream_vad_and_asr(
        pcm_chunks=_slow_chunks(),
        vad_driver=_PassthroughSegVad(),
        engine=_BlockingBatchEngine(),
        emit=emitted.append,
        progress_step_ms=0,
        batching_policy=asr_worker.BatchingPolicy(
            first_window_size=2,
            lookahead_window_size=8,
            max_batch_size=4,
            max_batch_audio_sec=60.0,
            window_fill_deadline_sec=0.5,
        ),
    )
    assert count == 3
    assert producer_reached_chunk_2.is_set()

    # B. Producer failure propagates cleanly to consumer and closes generator.
    closed_flag = [False]

    def _failing_chunks() -> Any:
        try:
            yield (0.1,) * 8000
            raise asr_worker._FfmpegExtractionError("ffmpeg corrupt packet boom")
        finally:
            closed_flag[0] = True

    class _NoopEngine:
        def recognize(self, samples: Any, sample_rate: int = 16000) -> asr_worker.AsrRecognitionResult:
            del samples, sample_rate
            return asr_worker.AsrRecognitionResult(text="ok")

    emitted_err: list[dict[str, object]] = []
    with pytest.raises(asr_worker._FfmpegExtractionError, match="ffmpeg corrupt packet boom"):
        asr_worker.stream_vad_and_asr(
            pcm_chunks=_failing_chunks(),
            vad_driver=_PassthroughSegVad(),
            engine=_NoopEngine(),
            emit=emitted_err.append,
            progress_step_ms=0,
        )
    assert closed_flag[0] is True
    assert not any(e.get("type") == "done" for e in emitted_err)

    # C. Consumer failure sets stop_event and cleanly closes/reaps producer generator.
    consumer_abort_closed = threading.Event()

    def _endless_chunks() -> Any:
        try:
            for _ in range(500):
                yield (0.1,) * 16000
        finally:
            consumer_abort_closed.set()

    class _CrashingEngine:
        def recognize(self, samples: Any, sample_rate: int = 16000) -> asr_worker.AsrRecognitionResult:
            del samples, sample_rate
            raise RuntimeError("gpu kernel boom")

        def recognize_batch(
            self, samples_list: list[Any], sample_rate: int = 16000
        ) -> list[asr_worker.AsrRecognitionResult]:
            del samples_list, sample_rate
            raise RuntimeError("gpu kernel boom")

    with pytest.raises(RuntimeError, match="gpu kernel boom"):
        asr_worker.stream_vad_and_asr(
            pcm_chunks=_endless_chunks(),
            vad_driver=_PassthroughSegVad(),
            engine=_CrashingEngine(),
            emit=lambda _e: None,
            progress_step_ms=0,
            producer_queue_size=4,
        )
    assert consumer_abort_closed.wait(timeout=2.0)


def test_duration_sorted_micro_batching_chronological_emission_and_fill_deadline() -> None:
    # Unordered durations (in seconds): first 2 flush quickly (first_window=2),
    # then steady-state window of 8 segments sorted by duration and packed by BOTH
    # max_batch_size=3 and max_batch_audio_sec=10.0 (padded B * max_dur <= 10.0),
    # including a 12s oversized segment admitted as singleton!
    durations_sec = [3.0, 1.0, 9.0, 1.0, 4.0, 2.0, 12.0, 1.5, 4.5, 2.5]
    sample_rate = 16000

    class _ExactSegVad:
        def __init__(self) -> None:
            self._segs: list[asr_worker.VadSpeechSegment] = []
            self._cursor = 0

        def accept_waveform(self, samples: Any) -> None:
            self._segs.append(asr_worker.VadSpeechSegment(start_sample=self._cursor, samples=samples))
            self._cursor += len(samples)

        def flush(self) -> None:
            return None

        def pop_segments(self) -> list[asr_worker.VadSpeechSegment]:
            out = list(self._segs)
            self._segs.clear()
            return out

    recorded_batches: list[list[float]] = []

    class _SpyBatchEngine:
        def recognize(self, samples: Any, sample_rate: int = sample_rate) -> asr_worker.AsrRecognitionResult:
            del sample_rate
            return asr_worker.AsrRecognitionResult(text=f"id={int(round(samples[0] * 100))}")

        def recognize_batch(
            self, items: list[Any], sample_rate: int = sample_rate
        ) -> list[asr_worker.AsrRecognitionResult]:
            durs = [round(len(x) / float(sample_rate), 2) for x in items]
            recorded_batches.append(durs)
            # Every batch passed in MUST be sorted ascending by duration!
            assert durs == sorted(durs)
            return [asr_worker.AsrRecognitionResult(text=f"seg-{int(round(x[0] * 100))}") for x in items]

    # Encode original chronological index `i` in the sample amplitude `i / 100.0`.
    chunks = [((i / 100.0),) * int(dur * sample_rate) for i, dur in enumerate(durations_sec)]
    emitted: list[dict[str, object]] = []
    policy = asr_worker.BatchingPolicy(
        first_window_size=2,
        lookahead_window_size=8,
        max_batch_size=3,
        max_batch_audio_sec=10.0,
        window_fill_deadline_sec=0.5,
    )
    count, _dur = asr_worker.stream_vad_and_asr(
        pcm_chunks=chunks,
        vad_driver=_ExactSegVad(),
        engine=_SpyBatchEngine(),
        emit=emitted.append,
        progress_step_ms=0,
        batching_policy=policy,
    )
    assert count == len(durations_sec)

    # First window flushed [3.0, 1.0] -> sorted [1.0, 3.0] (2 * 3.0 = 6.0 <= 10.0 -> single batch of 2).
    assert recorded_batches[0] == [1.0, 3.0]
    # Steady-state window sorted [1.0, 1.5, 2.0, 2.5, 4.0, 4.5, 9.0, 12.0]:
    # [1.0, 1.5, 2.0] (3*2=6<=10, hits max_batch_size=3)
    # [2.5, 4.0] (2*4=8<=10; adding 4.5 -> 3*4.5=13.5 > 10)
    # [4.5] (adding 9.0 -> 2*9=18 > 10)
    # [9.0] (adding 12.0 -> 2*12=24 > 10)
    # [12.0] (oversized singleton admitted cleanly)
    assert recorded_batches[1:] == [[1.0, 1.5, 2.0], [2.5, 4.0], [4.5], [9.0], [12.0]]

    # Emitted segments MUST be in strict original chronological order with monotonic index 0..N-1!
    seg_events = [e["segment"] for e in emitted if e.get("type") == "segment"]
    assert len(seg_events) == len(durations_sec)
    assert [int(str(s["index"])) for s in seg_events] == list(range(len(durations_sec)))  # type: ignore[index]
    assert [s["text"] for s in seg_events] == [f"seg-{i}" for i in range(len(durations_sec))]  # type: ignore[index]
    starts = [int(str(s["start_ms"])) for s in seg_events]  # type: ignore[index]
    assert starts == sorted(starts)

    # Sparse audio fill-deadline flush: 1 segment arrives, producer sleeps > deadline -> flushes early!
    flushed_before_second = threading.Event()
    allow_second = threading.Event()

    def _sparse_chunks() -> Any:
        yield (0.01,) * 8000
        assert allow_second.wait(timeout=2.0)
        yield (0.02,) * 8000

    sparse_emitted: list[dict[str, object]] = []

    def _on_sparse_emit(ev: dict[str, object]) -> None:
        sparse_emitted.append(ev)
        if ev.get("type") == "segment":
            flushed_before_second.set()
            allow_second.set()

    t0 = time.monotonic()
    sparse_count, _ = asr_worker.stream_vad_and_asr(
        pcm_chunks=_sparse_chunks(),
        vad_driver=_ExactSegVad(),
        engine=_SpyBatchEngine(),
        emit=_on_sparse_emit,
        progress_step_ms=0,
        batching_policy=asr_worker.BatchingPolicy(
            first_window_size=10,
            lookahead_window_size=10,
            max_batch_size=8,
            max_batch_audio_sec=60.0,
            window_fill_deadline_sec=0.05,
        ),
    )
    assert flushed_before_second.is_set()
    assert sparse_count == 2
    assert time.monotonic() - t0 < 2.0


# =============================================================================
# 3. CUDA OOM Batch-Halving Fallback
# =============================================================================


def test_cuda_oom_batch_halving_backoff_down_to_b1() -> None:
    class _FakeCudaOOM(RuntimeError):
        pass

    empty_cache_calls = [0]
    fake_torch = SimpleNamespace(
        cuda=SimpleNamespace(
            OutOfMemoryError=_FakeCudaOOM,
            empty_cache=lambda: empty_cache_calls.__setitem__(0, empty_cache_calls[0] + 1),
        )
    )

    attempted_sizes: list[int] = []

    def _oom_above_two(batch: Any) -> list[str]:
        attempted_sizes.append(len(batch))
        if len(batch) > 2:
            raise _FakeCudaOOM("CUDA out of memory")
        return [f"ok-{x}" for x in batch]

    out = asr_worker._run_batch_with_cuda_oom_backoff(
        _oom_above_two,
        list(range(8)),
        torch_mod=fake_torch,
    )
    assert out == [f"ok-{i}" for i in range(8)]
    # 8 -> OOM -> 4 -> OOM -> 2, 2 -> then right 4 -> OOM -> 2, 2
    assert attempted_sizes == [8, 4, 2, 2, 4, 2, 2]
    assert empty_cache_calls[0] == 3

    # OOM at B=1 re-raises cleanly after clearing cache.
    empty_cache_calls[0] = 0
    with pytest.raises(_FakeCudaOOM):
        asr_worker._run_batch_with_cuda_oom_backoff(
            lambda _b: (_ for _ in ()).throw(_FakeCudaOOM("B=1 OOM")),
            [0, 1],
            torch_mod=fake_torch,
        )
    assert empty_cache_calls[0] == 2


# =============================================================================
# 4. Torch TF32, Hook-Free SDPA, Qwen3 Batched + ForcedAligner, Whisper, Sherpa
# =============================================================================


def test_torch_tf32_hook_free_sdpa_and_attn_implementation_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model_dir = tmp_path / "qwen-model"
    model_dir.mkdir()
    (model_dir / "config.json").write_text("{}", encoding="utf-8")
    (model_dir / "model.safetensors").write_bytes(b"weights")

    aligner_dir = tmp_path / "qwen-aligner"
    aligner_dir.mkdir()
    (aligner_dir / "config.json").write_text("{}", encoding="utf-8")
    (aligner_dir / "model.safetensors").write_bytes(b"aligner")

    calls: list[tuple[str, dict[str, Any]]] = []
    moved_devices: list[str] = []

    class _HookFreeModel:
        def __init__(self) -> None:
            self.device = "cpu"
            self.dtype = "bf16"
            self.eval_called = False
            self.config = SimpleNamespace(timestamp_token_id=151705)

        def to(self, device: str) -> _HookFreeModel:
            self.device = device
            moved_devices.append(device)
            return self

        def eval(self) -> None:
            self.eval_called = True

    class _CondGen:
        @classmethod
        def from_pretrained(cls, path_str: str, **kwargs: Any) -> _HookFreeModel:
            calls.append(("CondGen", {"path": path_str, **kwargs}))
            return _HookFreeModel()

    class _TokenCls:
        @classmethod
        def from_pretrained(cls, path_str: str, **kwargs: Any) -> _HookFreeModel:
            calls.append(("TokenCls", {"path": path_str, **kwargs}))
            if "attn_implementation" in kwargs:
                raise TypeError("unexpected keyword argument 'attn_implementation'")
            return _HookFreeModel()

    class _WhisperCls:
        @classmethod
        def from_pretrained(cls, path_str: str, **kwargs: Any) -> _HookFreeModel:
            calls.append(("Whisper", {"path": path_str, **kwargs}))
            return _HookFreeModel()

    matmul_ns = SimpleNamespace(allow_tf32=False)
    cudnn_ns = SimpleNamespace(allow_tf32=False)
    fake_torch = SimpleNamespace(
        bfloat16="bf16",
        float16="fp16",
        float32="fp32",
        backends=SimpleNamespace(cuda=SimpleNamespace(matmul=matmul_ns), cudnn=cudnn_ns),
        cuda=SimpleNamespace(is_available=lambda: True, is_bf16_supported=lambda: True),
        inference_mode=contextlib.nullcontext,
    )
    fake_transformers = SimpleNamespace(
        AutoProcessor=SimpleNamespace(from_pretrained=lambda *_a, **_k: SimpleNamespace()),
        Qwen3ASRForConditionalGeneration=_CondGen,
        Qwen3ASRForTokenClassification=_TokenCls,
        WhisperForConditionalGeneration=_WhisperCls,
    )
    orig_import = importlib.import_module

    def _fake_import(name: str, package: str | None = None) -> object:
        if name == "torch":
            return fake_torch
        if name == "transformers":
            return fake_transformers
        if name == "numpy":
            return _make_fake_numpy()
        return orig_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _fake_import)

    asr_worker.create_qwen3_asr_torch_engine(model_dir, aligner_dir=aligner_dir, device="auto")
    assert matmul_ns.allow_tf32 is True
    assert cudnn_ns.allow_tf32 is True

    cond_call = next(kw for name, kw in calls if name == "CondGen")
    assert cond_call["dtype"] == "bf16"
    assert cond_call["low_cpu_mem_usage"] is True
    assert cond_call["attn_implementation"] == "sdpa"
    assert cond_call["use_kernels"] is False
    assert cond_call["local_files_only"] is True
    assert "device_map" not in cond_call

    # TokenCls rejected `attn_implementation` -> retried cleanly without it, preserving `use_kernels=False`.
    token_calls = [kw for name, kw in calls if name == "TokenCls"]
    assert len(token_calls) == 2
    assert token_calls[0]["attn_implementation"] == "sdpa"
    assert "attn_implementation" not in token_calls[1]
    assert token_calls[1]["use_kernels"] is False
    assert token_calls[1]["low_cpu_mem_usage"] is True

    # WhisperForConditionalGeneration also loads hook-free with SDPA + .to("cuda").
    asr_worker.create_whisper_torch_engine(model_dir, device="auto")
    whisper_call = next(kw for name, kw in calls if name == "Whisper")
    assert whisper_call["attn_implementation"] == "sdpa"
    assert whisper_call["low_cpu_mem_usage"] is True
    assert whisper_call["use_kernels"] is False
    assert whisper_call["local_files_only"] is True
    assert "device_map" not in whisper_call
    assert moved_devices == ["cuda", "cuda", "cuda"]


def test_qwen3_batched_decode_dynamic_cap_and_forced_aligner_empty_word_prefilter() -> None:
    assert asr_worker.compute_qwen3_max_new_tokens(0.5) == 64
    assert asr_worker.compute_qwen3_max_new_tokens(2.0) == 64
    assert asr_worker.compute_qwen3_max_new_tokens(5.0) == 112
    assert asr_worker.compute_qwen3_max_new_tokens(15.0) == 272
    assert asr_worker.compute_qwen3_max_new_tokens(40.0) == 512

    trace: dict[str, Any] = {
        "apply_calls": [],
        "generate_calls": [],
        "decode_calls": [],
        "align_prepare_calls": [],
    }

    class _BatchedQwenProcessor:
        def apply_transcription_request(
            self,
            *,
            audio: list[Any],
            language: str | None = None,
            prompt: str | None = None,
        ) -> _FakeBatchEncoding:
            trace["apply_calls"].append({"batch_len": len(audio), "language": language, "prompt": prompt})
            rows = [[10, 11, 12] for _ in audio]
            return _FakeBatchEncoding({"input_ids": _FakeTensor2D(rows)})

        def batch_decode(self, *_args: object, **_kwargs: object) -> object:
            raise AssertionError("MUST NEVER call processor.batch_decode(..., return_format='parsed')!")

        def decode(self, generated_ids: _FakeTensor2D, *, return_format: str = "text") -> list[dict[str, str]]:
            assert return_format == "parsed"
            trace["decode_calls"].append(generated_ids.rows)
            # 4 items: Chinese, punctuation-only (empty align words!), Japanese, Korean
            return [
                {"language": "Chinese", "transcription": "你好 世界"},
                {"language": "Chinese", "transcription": "。。。"},
                {"language": "Japanese", "transcription": "テスト"},
                {"language": "Korean", "transcription": "테스트"},
            ][: len(generated_ids.rows)]

    class _BatchedAlignerProcessor:
        def split_words_for_alignment(self, text: str, language: str | None = None) -> list[str]:
            del language
            cleaned = "".join(ch for ch in text if ch.isalnum() or ch.isspace()).strip()
            return cleaned.split() if cleaned else []

        def prepare_forced_aligner_inputs(
            self,
            *,
            audio: list[Any],
            transcript: list[str],
            language: list[str | None],
        ) -> tuple[_FakeBatchEncoding, list[list[str]]]:
            word_lists = [self.split_words_for_alignment(t, lang) for t, lang in zip(transcript, language, strict=True)]
            # Replicate transformers 5.26.0 bug: empty word list crashes with ValueError!
            for wl in word_lists:
                if not wl:
                    raise ValueError("max() iterable argument is empty")
            trace["align_prepare_calls"].append(
                {"batch_len": len(audio), "transcript": list(transcript), "language": list(language)}
            )
            return _FakeBatchEncoding({"input_ids": _FakeTensor2D([[1, 151705]] * len(audio))}), word_lists

        def decode_forced_alignment(
            self,
            *,
            logits: object,
            input_ids: object,
            word_lists: list[list[str]],
            timestamp_token_id: int,
        ) -> list[list[dict[str, object]]]:
            del logits, input_ids
            assert timestamp_token_id == 151705
            return [
                [{"text": w, "start_time": 0.1 * (i + 1), "end_time": 0.1 * (i + 2)} for i, w in enumerate(wl)]
                for wl in word_lists
            ]

    class _FakeCudaOOM(RuntimeError):
        pass

    oom_triggered = [False]
    empty_cache_calls = [0]

    class _BatchedQwenModel:
        device = "cuda"
        dtype = "bf16"

        def generate(self, **kwargs: Any) -> _FakeTensor2D:
            trace["generate_calls"].append(dict(kwargs))
            rows = kwargs["input_ids"].rows
            return _FakeTensor2D([r + [201, 202] for r in rows])

    class _BatchedAlignerModel:
        device = "cuda"
        dtype = "bf16"
        config = SimpleNamespace(timestamp_token_id=151705)

        def __call__(self, **_kwargs: Any) -> SimpleNamespace:
            return SimpleNamespace(logits="batched-logits")

    fake_torch = SimpleNamespace(
        cuda=SimpleNamespace(
            OutOfMemoryError=_FakeCudaOOM,
            empty_cache=lambda: empty_cache_calls.__setitem__(0, empty_cache_calls[0] + 1),
        ),
        inference_mode=contextlib.nullcontext,
    )

    adapter = asr_worker._Qwen3AsrTorchAdapter(
        torch_mod=fake_torch,
        numpy_mod=_make_fake_numpy(),
        processor=_BatchedQwenProcessor(),
        model=_BatchedQwenModel(),
        aligner_processor=_BatchedAlignerProcessor(),
        aligner_model=_BatchedAlignerModel(),
        language="zh",
        prompt="热词列表",
    )

    # 4 valid segments (max dur = 5.0s -> dynamic max_new_tokens = 112) plus 1 empty segment in the middle.
    batch_inputs = [
        [0.1] * (16000 * 2),
        [],
        [0.1] * (16000 * 1),
        [0.1] * (16000 * 5),
        [0.1] * (16000 * 3),
    ]
    results = adapter.recognize_batch(batch_inputs, sample_rate=16000)
    assert len(results) == 5
    assert results[0].text == "你好 世界"
    assert results[0].tokens == ("你好", "世界")
    assert results[1].text == ""
    # Punctuation-only item kept its text without crashing ForcedAligner, with empty tokens!
    assert results[2].text == "。。。"
    assert results[2].tokens == ()
    assert results[3].text == "テスト"
    assert results[3].tokens == ("テスト",)
    assert results[4].text == "테스트"
    assert results[4].tokens == ("테스트",)

    # Verify dynamic cap & greedy do_sample=False.
    assert trace["generate_calls"][-1]["max_new_tokens"] == 112
    assert trace["generate_calls"][-1]["do_sample"] is False
    # Verify aligner received ONLY the 3 alignable items, with language=None for ja & ko (DEC-026)!
    assert trace["align_prepare_calls"][-1] == {
        "batch_len": 3,
        "transcript": ["你好 世界", "テスト", "테스트"],
        "language": ["Chinese", None, None],
    }

    # Disabling aligner via configure_job skips ForcedAligner without unloading weights.
    prev_align_calls = len(trace["align_prepare_calls"])
    adapter.configure_job(language="en", prompt="NewPrompt", use_forced_aligner=False)
    res_no_align = adapter.recognize_batch([[0.1] * 16000], sample_rate=16000)
    assert res_no_align[0].tokens == ()
    assert len(trace["align_prepare_calls"]) == prev_align_calls
    assert trace["apply_calls"][-1]["language"] == "English"
    assert trace["apply_calls"][-1]["prompt"] == "NewPrompt"

    # OOM inside Qwen3 recognize_batch halves batch cleanly.
    orig_gen = adapter._model.generate

    def _oom_once_on_batch(**kwargs: Any) -> _FakeTensor2D:
        if len(kwargs["input_ids"].rows) > 1 and not oom_triggered[0]:
            oom_triggered[0] = True
            raise _FakeCudaOOM("CUDA OOM")
        return orig_gen(**kwargs)

    adapter._model.generate = _oom_once_on_batch
    res_oom = adapter.recognize_batch([[0.1] * 8000, [0.2] * 8000], sample_rate=16000)
    assert len(res_oom) == 2
    assert empty_cache_calls[0] == 1


def test_whisper_torch_batched_decode_long_chunks_and_zero_initial_prompt() -> None:
    proc_calls: list[list[int]] = []
    gen_calls: list[dict[str, Any]] = []

    class _FakeFeatTensor:
        def __init__(self, batch_n: int) -> None:
            self.batch_n = batch_n
            self.moved: tuple[object, ...] | None = None

        def to(self, *args: object) -> _FakeFeatTensor:
            self.moved = args
            return self

    class _BatchedWhisperProcessor:
        def __call__(
            self,
            audio: list[_FakeNumpyArray],
            *,
            sampling_rate: int,
            return_tensors: str,
            return_attention_mask: bool = False,
        ) -> dict[str, _FakeFeatTensor]:
            assert sampling_rate == 16000
            assert return_tensors == "pt"
            assert return_attention_mask is True
            assert isinstance(audio, list)
            proc_calls.append([len(a) for a in audio])
            return {
                "input_features": _FakeFeatTensor(len(audio)),
                "attention_mask": _FakeFeatTensor(len(audio)),
            }

        def batch_decode(self, predicted_ids: list[list[int]], *, skip_special_tokens: bool = False) -> list[str]:
            assert skip_special_tokens is True
            return [f"chunk-{row[0]}" for row in predicted_ids]

    class _BatchedWhisperModel:
        device = "cuda"
        dtype = "bf16"

        def generate(self, input_features: _FakeFeatTensor, **kwargs: Any) -> list[list[int]]:
            gen_calls.append(dict(kwargs))
            return [[i + 1] for i in range(input_features.batch_n)]

    adapter = asr_worker._WhisperTorchAdapter(
        torch_mod=SimpleNamespace(inference_mode=contextlib.nullcontext),
        numpy_mod=_make_fake_numpy(),
        processor=_BatchedWhisperProcessor(),
        model=_BatchedWhisperModel(),
        language="ja",
    )
    # configure_job must strictly ignore prompt (DEC-027)!
    adapter.configure_job(language="ja", prompt="FORBIDDEN_PROMPT_MUST_NEVER_APPEAR")

    # Segment 0: 10s (1 chunk), Segment 1: empty, Segment 2: 45s (2 chunks: 30s + 15s) -> 3 chunks in ONE batch!
    results = adapter.recognize_batch(
        [
            [0.05] * (16000 * 10),
            [],
            [0.05] * (16000 * 45),
        ],
        sample_rate=16000,
    )
    assert proc_calls == [[160_000, 480_000, 240_000]]
    assert len(gen_calls) == 1
    gw = gen_calls[0]
    assert gw["language"] == "japanese"
    assert gw["task"] == "transcribe"
    assert gw["do_sample"] is False
    assert gw["num_beams"] == 1
    assert gw["no_repeat_ngram_size"] == 0
    assert gw["repetition_penalty"] == 1.0
    assert gw["max_new_tokens"] == 440  # capped safely below 448 target positions for 30s chunk
    assert "initial_prompt" not in gw
    assert "prompt_ids" not in gw

    assert results[0].text == "chunk-1"
    assert results[1].text == ""
    assert results[2].text == "chunk-2 chunk-3"


def test_sherpa_onnx_recognize_batch_uses_decode_streams_and_falls_back() -> None:
    decode_streams_calls: list[int] = []
    decode_stream_calls: list[int] = []

    class _FakeStream:
        def __init__(self) -> None:
            self.samples_len = 0
            self.result = SimpleNamespace(text="", tokens=(), timestamps=(), durations=(), lang="zh")

        def accept_waveform(self, _sr: int, samples: Any) -> None:
            self.samples_len = len(samples)

    class _BatchedSherpaRecognizer:
        def create_stream(self) -> _FakeStream:
            return _FakeStream()

        def decode_stream(self, stream: _FakeStream) -> None:
            decode_stream_calls.append(stream.samples_len)
            stream.result = SimpleNamespace(text=f"single-{stream.samples_len}", tokens=(), timestamps=(), durations=())

        def decode_streams(self, streams: list[_FakeStream]) -> None:
            decode_streams_calls.append(len(streams))
            for s in streams:
                s.result = SimpleNamespace(
                    text=f"batch-{s.samples_len}", tokens=("t",), timestamps=(0.1,), durations=()
                )

    adapter = asr_worker._SherpaOfflineRecognizerAdapter(_BatchedSherpaRecognizer())
    batch_out = adapter.recognize_batch([[0.1] * 4000, [0.2] * 8000, [0.3] * 12000], sample_rate=16000)
    assert decode_streams_calls == [3]
    assert decode_stream_calls == []
    assert [r.text for r in batch_out] == ["batch-4000", "batch-8000", "batch-12000"]

    class _LegacySherpaRecognizer:
        def create_stream(self) -> _FakeStream:
            return _FakeStream()

        def decode_stream(self, stream: _FakeStream) -> None:
            decode_stream_calls.append(stream.samples_len)
            stream.result = SimpleNamespace(text=f"legacy-{stream.samples_len}", tokens=(), timestamps=(), durations=())

    legacy_adapter = asr_worker._SherpaOfflineRecognizerAdapter(_LegacySherpaRecognizer())
    legacy_out = legacy_adapter.recognize_batch([[0.1] * 4000, [0.2] * 8000], sample_rate=16000)
    assert decode_stream_calls == [4000, 8000]
    assert [r.text for r in legacy_out] == ["legacy-4000", "legacy-8000"]


# =============================================================================
# 5. `--daemon` NDJSON Stdin/Stdout Lifecycle (Contract 1)
# =============================================================================


def test_daemon_cli_parsing_and_utf8_stdin_reconfigure(monkeypatch: pytest.MonkeyPatch) -> None:
    # One-shot mode still requires --media and --ffmpeg.
    with pytest.raises(SystemExit):
        asr_worker.parse_worker_args(["--model-dir", "m", "--ffmpeg", "ff"])
    with pytest.raises(SystemExit):
        asr_worker.parse_worker_args(["--model-dir", "m", "--media", "a.mp4"])

    # Daemon mode allows omitting --media and --ffmpeg.
    parsed = asr_worker.parse_worker_args(["--daemon", "--model-dir", "m", "--engine", "qwen3_asr_torch"])
    assert parsed.daemon is True
    assert parsed.media is None
    assert parsed.ffmpeg is None

    # `_configure_utf8_stdio` reconfigures stdin, stdout, and stderr.
    reconfigured: list[tuple[str, str, str]] = []

    class _StreamStub:
        def __init__(self, name: str) -> None:
            self._name = name

        def reconfigure(self, *, encoding: str, errors: str) -> None:
            reconfigured.append((self._name, encoding, errors))

    monkeypatch.setattr(sys, "stdin", _StreamStub("stdin"))
    monkeypatch.setattr(sys, "stdout", _StreamStub("stdout"))
    monkeypatch.setattr(sys, "stderr", _StreamStub("stderr"))
    asr_worker._configure_utf8_stdio()
    assert reconfigured == [
        ("stdin", "utf-8", "replace"),
        ("stdout", "utf-8", "replace"),
        ("stderr", "utf-8", "replace"),
    ]


def test_daemon_full_lifecycle_multi_job_reuse_recoverable_and_fatal_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model_dir = tmp_path / "qwen-model"
    model_dir.mkdir()
    vad_file = tmp_path / "silero_vad_v5.onnx"
    vad_file.write_bytes(b"vad")
    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"ff")
    clip1 = tmp_path / "clip1.mp4"
    clip1.write_bytes(b"mp4-1")
    clip2 = tmp_path / "clip2.mp4"
    clip2.write_bytes(b"mp4-2")
    clip_bad_ffmpeg = tmp_path / "corrupt.mp4"
    clip_bad_ffmpeg.write_bytes(b"bad")
    clip3 = tmp_path / "clip3.mp4"
    clip3.write_bytes(b"mp4-3")

    engine_loads = [0]
    vad_reset_calls = [0]
    job_configs: list[tuple[str, str, bool]] = []

    class _ReusableEngine:
        has_aligner = True

        def __init__(self) -> None:
            self.language = "zh"
            self.prompt = ""
            self.use_aligner = True

        def configure_job(
            self,
            *,
            language: str | None = None,
            prompt: str | None = None,
            use_forced_aligner: bool | None = None,
        ) -> None:
            if language is not None:
                self.language = language
            if prompt is not None:
                self.prompt = prompt
            if use_forced_aligner is not None:
                self.use_aligner = use_forced_aligner
            job_configs.append((self.language, self.prompt, self.use_aligner))

        def recognize(self, _s: Any, _sr: int = 16000) -> asr_worker.AsrRecognitionResult:
            return asr_worker.AsrRecognitionResult(text=f"{self.language}|{self.prompt}|align={self.use_aligner}")

        def recognize_batch(self, items: list[Any], _sr: int = 16000) -> list[asr_worker.AsrRecognitionResult]:
            return [
                asr_worker.AsrRecognitionResult(text=f"{self.language}|{self.prompt}|align={self.use_aligner}")
                for _ in items
            ]

    class _ResetTrackingVad:
        def __init__(self, _path: Path) -> None:
            self._segs: list[asr_worker.VadSpeechSegment] = []

        def accept_waveform(self, samples: Any) -> None:
            self._segs.append(asr_worker.VadSpeechSegment(start_sample=0, samples=samples))

        def flush(self) -> None:
            return None

        def pop_segments(self) -> list[asr_worker.VadSpeechSegment]:
            out = list(self._segs)
            self._segs.clear()
            return out

        def reset(self) -> None:
            vad_reset_calls[0] += 1
            self._segs.clear()

    def _create_engine(*_a: object, **_k: object) -> _ReusableEngine:
        engine_loads[0] += 1
        return _ReusableEngine()

    def _fake_pcm_chunks(
        _ff: Path | str,
        media: Path | str,
        *,
        chunk_samples: int = 16384,
        on_duration_ms: Any = None,
        stop_event: Any = None,
    ) -> Any:
        del chunk_samples, on_duration_ms, stop_event
        if Path(media) == clip_bad_ffmpeg:
            raise asr_worker._FfmpegExtractionError("ffmpeg decode failed on corrupt clip")
        yield (0.1,) * 16000

    monkeypatch.setattr(asr_worker, "create_asr_engine", _create_engine)
    monkeypatch.setattr(asr_worker, "SherpaSileroVadDriver", _ResetTrackingVad)
    monkeypatch.setattr(asr_worker, "iter_ffmpeg_f32le_chunks", _fake_pcm_chunks)
    monkeypatch.setattr(asr_worker, "probe_media_duration_ms", lambda _ff, _m: 7777)

    commands = [
        {"type": "ping", "id": "p-1"},
        {
            "type": "transcribe",
            "job_id": "job-1",
            "media_path": str(clip1),
            "ffmpeg": str(fake_ffmpeg),
            "language": "zh",
            "prompt": "词表A",
            "vad_enabled": True,
            "use_forced_aligner": True,
            "total_ms": 5000,
        },
        # Recoverable error #1: missing media file
        {
            "type": "transcribe",
            "job_id": "job-missing",
            "media_path": str(tmp_path / "does_not_exist.mp4"),
            "ffmpeg": str(fake_ffmpeg),
        },
        # Recoverable error #2: FFmpeg non-zero exit
        {
            "type": "transcribe",
            "job_id": "job-corrupt",
            "media_path": str(clip_bad_ffmpeg),
            "ffmpeg": str(fake_ffmpeg),
            "total_ms": 1000,
        },
        # Job 2 switches language/prompt/aligner & probes duration (total_ms=0) on SAME warm worker!
        {
            "type": "transcribe",
            "job_id": "job-2",
            "media_path": str(clip2),
            "ffmpeg": str(fake_ffmpeg),
            "language": "ja",
            "prompt": "詞表B",
            "vad_enabled": True,
            "use_forced_aligner": False,
            "total_ms": 0,
        },
        # Job 3 omits prompt & aligner -> defaults cleanly without leaking Job 2's prompt/aligner!
        {
            "type": "transcribe",
            "job_id": "job-3",
            "media_path": str(clip3),
            "ffmpeg": str(fake_ffmpeg),
            "vad_enabled": False,
            "total_ms": 2000,
        },
        {"type": "shutdown"},
    ]
    stdin_buf = io.StringIO("\n".join(json.dumps(c, ensure_ascii=False) for c in commands) + "\n")
    stdout_buf = io.StringIO()
    monkeypatch.setattr(sys, "stdin", stdin_buf)
    monkeypatch.setattr(sys, "stdout", stdout_buf)

    rc = asr_worker.main(
        [
            "--daemon",
            "--model-dir",
            str(model_dir),
            "--vad-model",
            str(vad_file),
            "--engine",
            "qwen3_asr_torch",
            "--model-id",
            "qwen3-asr-1.7b-hf",
        ]
    )
    assert rc == 0
    # Model loaded ONCE across all 5 transcribe attempts!
    assert engine_loads[0] == 1
    assert vad_reset_calls[0] >= 4

    events = [json.loads(line) for line in stdout_buf.getvalue().splitlines() if line.strip()]
    assert events[0] == {
        "type": "progress",
        "processed_ms": 0,
        "total_ms": 0,
        "progress_ratio": 0.0,
        "status": "loading_model",
    }
    assert events[1]["type"] == "worker_ready"
    assert events[1]["protocol_version"] == 1
    assert events[1]["engine"] == "qwen3_asr_torch"
    assert events[1]["model_id"] == "qwen3-asr-1.7b-hf"
    assert events[1]["has_aligner"] is True
    assert events[2] == {"type": "pong", "id": "p-1"}

    # Job 1 events all carry job_id="job-1"
    job1_events = [e for e in events if e.get("job_id") == "job-1"]
    assert [e["type"] for e in job1_events] == ["ready", "segment", "done"]
    assert job1_events[0]["total_ms"] == 5000
    assert job1_events[1]["segment"]["text"] == "zh|词表A|align=True"

    # Recoverable errors carry fatal=False and do NOT kill the daemon!
    missing_err = [e for e in events if e.get("job_id") == "job-missing"]
    assert len(missing_err) == 1
    assert missing_err[0]["type"] == "error" and missing_err[0]["fatal"] is False

    corrupt_err = [e for e in events if e.get("job_id") == "job-corrupt" and e.get("type") == "error"]
    assert len(corrupt_err) == 1 and corrupt_err[0]["fatal"] is False

    # Job 2 used probed duration 7777 and switched language/prompt/aligner without reload
    job2_events = [e for e in events if e.get("job_id") == "job-2"]
    assert [e["type"] for e in job2_events] == ["ready", "segment", "done"]
    assert job2_events[0]["total_ms"] == 7777
    assert job2_events[1]["segment"]["text"] == "ja|詞表B|align=False"

    # Job 3 did not leak Job 2's prompt or aligner=False
    job3_events = [e for e in events if e.get("job_id") == "job-3"]
    assert [e["type"] for e in job3_events] == ["ready", "segment", "done"]
    assert job3_events[1]["segment"]["text"] == "zh||align=True"

    assert events[-1] == {"type": "shutdown_ack"}

    # Clean EOF on stdin exits 0 cleanly without needing explicit shutdown.
    eof_stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    monkeypatch.setattr(sys, "stdout", eof_stdout)
    assert (
        asr_worker.main(
            [
                "--daemon",
                "--model-dir",
                str(model_dir),
                "--no-vad",
                "--engine",
                "qwen3_asr_torch",
            ]
        )
        == 0
    )

    # Fatal inference error emits fatal=True and exits 1.
    class _FatalCrashEngine:
        has_aligner = False

        def recognize(self, _s: Any, _sr: int = 16000) -> asr_worker.AsrRecognitionResult:
            raise RuntimeError("CUDA illegal memory access")

        def recognize_batch(self, _items: list[Any], _sr: int = 16000) -> list[asr_worker.AsrRecognitionResult]:
            raise RuntimeError("CUDA illegal memory access")

    monkeypatch.setattr(asr_worker, "create_asr_engine", lambda *_a, **_k: _FatalCrashEngine())
    fatal_stdout = io.StringIO()
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {
                    "type": "transcribe",
                    "job_id": "job-fatal",
                    "media_path": str(clip1),
                    "ffmpeg": str(fake_ffmpeg),
                    "vad_enabled": False,
                    "total_ms": 1000,
                }
            )
            + "\n"
        ),
    )
    monkeypatch.setattr(sys, "stdout", fatal_stdout)
    rc_fatal = asr_worker.main(["--daemon", "--model-dir", str(model_dir), "--no-vad"])
    assert rc_fatal == 1
    fatal_events = [json.loads(line) for line in fatal_stdout.getvalue().splitlines() if line.strip()]
    assert fatal_events[-1]["type"] == "error"
    assert fatal_events[-1]["job_id"] == "job-fatal"
    assert fatal_events[-1]["fatal"] is True

    # Protocol desync (invalid JSON) emits fatal=True and exits 1.
    bad_json_stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO("{not valid json\n"))
    monkeypatch.setattr(sys, "stdout", bad_json_stdout)
    rc_bad = asr_worker.main(["--daemon", "--model-dir", str(model_dir), "--no-vad"])
    assert rc_bad == 1
    bad_events = [json.loads(line) for line in bad_json_stdout.getvalue().splitlines() if line.strip()]
    assert bad_events[-1]["type"] == "error" and bad_events[-1]["fatal"] is True

    # Oversized (> 64 KiB) stdin command line triggers protocol desync fatal=True and exits 1.
    huge_stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"type":"ping","id":"' + ("x" * 70_000) + '"}\n'))
    monkeypatch.setattr(sys, "stdout", huge_stdout)
    rc_huge = asr_worker.main(["--daemon", "--model-dir", str(model_dir), "--no-vad"])
    assert rc_huge == 1
    huge_events = [json.loads(line) for line in huge_stdout.getvalue().splitlines() if line.strip()]
    assert huge_events[-1]["type"] == "error" and huge_events[-1]["fatal"] is True


def test_stream_vad_and_asr_oom_backoff_and_single_item_engine_fallback() -> None:
    class _PassthroughSegVad:
        def __init__(self) -> None:
            self._segs: list[asr_worker.VadSpeechSegment] = []
            self._cursor = 0

        def accept_waveform(self, samples: Any) -> None:
            self._segs.append(asr_worker.VadSpeechSegment(start_sample=self._cursor, samples=samples))
            self._cursor += len(samples)

        def flush(self) -> None:
            return None

        def pop_segments(self) -> list[asr_worker.VadSpeechSegment]:
            out = list(self._segs)
            self._segs.clear()
            return out

    # 1. Generic batch engine hitting CUDA OutOfMemoryError splits batches automatically inside stream_vad_and_asr.
    class OutOfMemoryError(RuntimeError):
        pass

    empty_calls = [0]
    batch_sizes_seen: list[int] = []

    class _OomBatchEngine:
        _torch = SimpleNamespace(
            cuda=SimpleNamespace(
                OutOfMemoryError=OutOfMemoryError,
                empty_cache=lambda: empty_calls.__setitem__(0, empty_calls[0] + 1),
            )
        )

        def recognize(self, samples: Any, sample_rate: int = 16000) -> asr_worker.AsrRecognitionResult:
            del sample_rate
            return asr_worker.AsrRecognitionResult(text=f"s-{len(samples)}")

        def recognize_batch(self, items: list[Any], sample_rate: int = 16000) -> list[asr_worker.AsrRecognitionResult]:
            del sample_rate
            batch_sizes_seen.append(len(items))
            if len(items) > 2:
                raise OutOfMemoryError("CUDA out of memory")
            return [asr_worker.AsrRecognitionResult(text=f"ok-{int(round(x[0] * 100))}") for x in items]

    emitted: list[dict[str, object]] = []
    chunks = [((i / 100.0),) * (8000 * ((i % 3) + 1)) for i in range(6)]
    count, _ = asr_worker.stream_vad_and_asr(
        pcm_chunks=chunks,
        vad_driver=_PassthroughSegVad(),
        engine=_OomBatchEngine(),
        emit=emitted.append,
        progress_step_ms=0,
        batching_policy=asr_worker.BatchingPolicy(
            first_window_size=6,
            lookahead_window_size=6,
            max_batch_size=6,
            max_batch_audio_sec=60.0,
            window_fill_deadline_sec=0.5,
        ),
    )
    assert count == 6
    assert 6 in batch_sizes_seen
    assert empty_calls[0] >= 1
    segs = [e["segment"] for e in emitted if e.get("type") == "segment"]
    assert [s["text"] for s in segs] == [f"ok-{i}" for i in range(6)]  # type: ignore[index]

    # 2. Legacy engine lacking `recognize_batch` gracefully falls back to `recognize()` in chronological order.
    single_order: list[int] = []

    class _LegacyOnlyEngine:
        def recognize(self, samples: Any, sample_rate: int = 16000) -> asr_worker.AsrRecognitionResult:
            del sample_rate
            idx = int(round(samples[0] * 100))
            single_order.append(idx)
            return asr_worker.AsrRecognitionResult(text=f"legacy-{idx}")

    legacy_emitted: list[dict[str, object]] = []
    legacy_chunks = [((i / 100.0),) * (8000 * (4 - i)) for i in range(4)]
    legacy_count, _ = asr_worker.stream_vad_and_asr(
        pcm_chunks=legacy_chunks,
        vad_driver=_PassthroughSegVad(),
        engine=_LegacyOnlyEngine(),
        emit=legacy_emitted.append,
        progress_step_ms=0,
    )
    assert legacy_count == 4
    assert single_order == [0, 1, 2, 3]
    legacy_segs = [e["segment"] for e in legacy_emitted if e.get("type") == "segment"]
    assert [s["text"] for s in legacy_segs] == ["legacy-0", "legacy-1", "legacy-2", "legacy-3"]  # type: ignore[index]


def test_heartbeat_never_leaps_progress_and_whisper_token_budget_covers_fast_japanese() -> None:
    """Verify heartbeats never leap progress to 100%, progress stays monotonic, and Whisper covers fast Japanese."""
    # 1. Whisper token budget floor (96) and slope (24 tok/s + 48, capped at 440) prevent fast Japanese truncation.
    assert asr_worker.compute_whisper_max_new_tokens(0.0) == 96
    assert asr_worker.compute_whisper_max_new_tokens(0.5) == 96
    assert asr_worker.compute_whisper_max_new_tokens(2.0) == 96
    assert asr_worker.compute_whisper_max_new_tokens(5.0) == 168
    assert asr_worker.compute_whisper_max_new_tokens(10.0) == 288
    assert asr_worker.compute_whisper_max_new_tokens(15.0) == 408
    assert asr_worker.compute_whisper_max_new_tokens(18.0) == 440
    assert asr_worker.compute_whisper_max_new_tokens(30.0) == 440

    # 2. Fast producer reaching 100% read-ahead while GPU recognizes window 1 must emit `heartbeat`, NOT 100% progress,
    #    and any progress event flushed after a window must never jump backwards below emitted segments.
    class _FastSegVad:
        def __init__(self) -> None:
            self._segs: list[asr_worker.VadSpeechSegment] = []
            self._cursor = 0

        def accept_waveform(self, samples: Any) -> None:
            self._segs.append(asr_worker.VadSpeechSegment(start_sample=self._cursor, samples=samples))
            self._cursor += len(samples)

        def flush(self) -> None:
            return None

        def pop_segments(self) -> list[asr_worker.VadSpeechSegment]:
            out = list(self._segs)
            self._segs.clear()
            return out

    class _SlowBatchEngine:
        def recognize(self, samples: Any, sample_rate: int = 16000) -> asr_worker.AsrRecognitionResult:
            del samples, sample_rate
            return asr_worker.AsrRecognitionResult(text="ok")

        def recognize_batch(self, items: list[Any], sample_rate: int = 16000) -> list[asr_worker.AsrRecognitionResult]:
            del sample_rate
            time.sleep(0.08)
            return [asr_worker.AsrRecognitionResult(text=f"seg-{int(round(x[0] * 100))}") for x in items]

    emitted: list[dict[str, object]] = []
    # 4 x 5s chunks = 20s total. Producer finishes all 20s almost instantaneously (100% read-ahead) while
    # consumer processes first_window_size=2 with max_batch_size=1 so _maybe_emit_heartbeat runs mid-window.
    chunks = [((i / 100.0),) * (16000 * 5) for i in range(4)]
    count, dur = asr_worker.stream_vad_and_asr(
        pcm_chunks=chunks,
        vad_driver=_FastSegVad(),
        engine=_SlowBatchEngine(),
        emit=emitted.append,
        total_ms=20000,
        progress_step_ms=5000,
        heartbeat_interval_sec=0.04,
        batching_policy=asr_worker.BatchingPolicy(
            first_window_size=2,
            lookahead_window_size=2,
            max_batch_size=1,
            max_batch_audio_sec=60.0,
            window_fill_deadline_sec=0.2,
        ),
    )
    assert count == 4
    assert dur == 20000

    heartbeats = [e for e in emitted if e.get("type") == "heartbeat"]
    assert len(heartbeats) >= 1

    # No progress event may prematurely hit 100% before the last segment is emitted, and processed_ms never decreases!
    last_seg_pos = max(idx for idx, e in enumerate(emitted) if e.get("type") == "segment")
    max_seen_processed_ms = 0
    for idx, ev in enumerate(emitted):
        ev_type = ev.get("type")
        if ev_type == "progress":
            proc_ms = int(str(ev["processed_ms"]))
            ratio = float(str(ev["progress_ratio"]))
            assert proc_ms > max_seen_processed_ms
            if idx < last_seg_pos:
                assert ratio < 1.0
            max_seen_processed_ms = proc_ms
        elif ev_type == "segment":
            proc_ms = int(str(ev["processed_ms"]))
            max_seen_processed_ms = max(max_seen_processed_ms, proc_ms)
