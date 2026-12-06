"""Standalone NDJSON Mandarin ASR worker executed inside isolated `envs/asr-*` venvs.

Invoked by the L1 gateway inside a Per-Slot Windows Job Object via:
    python.exe -I -X utf8 asr_worker.py --media <path> --ffmpeg <ffmpeg> --vad-model <onnx> --model-dir <dir>

Key architectural guarantees:
- 100% standalone (zero `wield.*` imports required when launched under `-I` isolated mode).
- Streams `16kHz mono float32` PCM directly from `ffmpeg -f f32le pipe:1` (zero temp WAV files;
  works identically on `.mp4`, `.ts`, `.flv`, `.mkv`, `.mp3`, `.wav`).
- Mandatory CPU `silero-vad` ONNX (`512`-sample window) ahead of ASR to prevent silence hallucinations.
- Default Mandarin engine: `sherpa-onnx` `OfflineRecognizer.from_sense_voice(..., language="zh", use_itn=True)`
  with pluggable adapters for `paraformer` and `whisper`.
- Emits one UTF-8 NDJSON line immediately per completed VAD segment so the UI can render and
  click-to-seek subtitles within seconds of starting a multi-hour recording.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
import importlib
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import threading
from typing import Any, Protocol

SAMPLE_RATE = 16000
VAD_WINDOW_SAMPLES = 512
BYTES_PER_FLOAT32 = 4
MAX_STDERR_BYTES = 64 * 1024
DEFAULT_VAD_THRESHOLD = 0.5
DEFAULT_MIN_SILENCE_SEC = 0.5
DEFAULT_MIN_SPEECH_SEC = 0.25
DEFAULT_MAX_SPEECH_SEC = 20.0
DEFAULT_VAD_BUFFER_SEC = 60.0

_SENSEVOICE_TAG_RE = re.compile(r"<\|[^|>]+\|>")


@dataclass(frozen=True, slots=True)
class VadSpeechSegment:
    """Speech segment emitted by a VAD driver in sample units."""

    start_sample: int
    samples: Any


@dataclass(frozen=True, slots=True)
class AsrRecognitionResult:
    """Normalized recognition output from a pluggable `AsrEngineAdapter`."""

    text: str
    tokens: tuple[str, ...] = ()
    timestamps: tuple[float, ...] = ()
    durations: tuple[float, ...] = ()
    language: str = ""
    confidence: float | None = None


class VadDriverProtocol(Protocol):
    """Minimal protocol over `sherpa_onnx.VoiceActivityDetector` (injectable for tests)."""

    def accept_waveform(self, samples: Any) -> None: ...

    def flush(self) -> None: ...

    def pop_segments(self) -> list[VadSpeechSegment]: ...


class AsrEngineAdapter(Protocol):
    """Pluggable offline ASR engine protocol (`sensevoice` / `paraformer` / `whisper`)."""

    def recognize(self, samples: Any, sample_rate: int = SAMPLE_RATE) -> AsrRecognitionResult: ...


def clean_asr_text(raw_text: str) -> str:
    """Strip SenseVoice inline control tokens (`<|zh|>`, `<|NEUTRAL|>`, etc.) and normalize whitespace."""
    stripped = _SENSEVOICE_TAG_RE.sub("", raw_text)
    return " ".join(stripped.split()).strip()


def map_segment_to_timeline(
    *,
    segment_index: int,
    seg_start_sample: int,
    seg_num_samples: int,
    result: AsrRecognitionResult,
    sample_rate: int = SAMPLE_RATE,
) -> dict[str, object] | None:
    """Map a VAD speech segment and token timestamps back to the original media timeline (ms).

    Exact verified timeline mapping formula:
        abs_ms = int(round((seg.start / 16000.0 + tok_ts) * 1000))
    Returns a dict conforming to `wield.sdk.media_types.TranscriptSegment.to_dict()`,
    or `None` when the cleaned text is empty.
    """
    cleaned_text = clean_asr_text(result.text)
    if not cleaned_text:
        return None

    seg_start_sec = max(0.0, float(seg_start_sample) / float(sample_rate))
    seg_end_sec = max(seg_start_sec, float(seg_start_sample + max(0, seg_num_samples)) / float(sample_rate))
    seg_start_ms = int(round(seg_start_sec * 1000.0))
    seg_end_ms = int(round(seg_end_sec * 1000.0))

    raw_tokens = result.tokens
    raw_timestamps = result.timestamps
    raw_durations = result.durations
    token_count = min(len(raw_tokens), len(raw_timestamps))

    mapped_tokens: list[dict[str, object]] = []
    if token_count > 0:
        abs_starts: list[int] = [
            max(0, int(round((seg_start_sec + max(0.0, float(raw_timestamps[i]))) * 1000.0)))
            for i in range(token_count)
        ]
        for idx in range(token_count):
            tok_text = clean_asr_text(str(raw_tokens[idx]))
            if not tok_text:
                continue
            tok_start_ms = abs_starts[idx]
            if idx < len(raw_durations) and float(raw_durations[idx]) > 0:
                tok_end_ms = max(
                    tok_start_ms,
                    int(
                        round(
                            (seg_start_sec + max(0.0, float(raw_timestamps[idx])) + float(raw_durations[idx])) * 1000.0
                        )
                    ),
                )
            elif idx + 1 < token_count:
                tok_end_ms = max(tok_start_ms, abs_starts[idx + 1])
            else:
                tok_end_ms = max(tok_start_ms, seg_end_ms)
            mapped_tokens.append(
                {
                    "text": tok_text,
                    "start_ms": tok_start_ms,
                    "end_ms": tok_end_ms,
                }
            )

    if mapped_tokens:
        first_tok_start = int(str(mapped_tokens[0]["start_ms"]))
        last_tok_end = int(str(mapped_tokens[-1]["end_ms"]))
        final_start_ms = first_tok_start if first_tok_start >= seg_start_ms else seg_start_ms
        final_end_ms = max(final_start_ms, seg_end_ms, last_tok_end)
    else:
        final_start_ms = seg_start_ms
        final_end_ms = max(seg_start_ms, seg_end_ms)

    return {
        "index": segment_index,
        "start_ms": final_start_ms,
        "end_ms": final_end_ms,
        "text": cleaned_text,
        "confidence": result.confidence,
        "tokens": mapped_tokens,
    }


def build_ffmpeg_pcm_command(ffmpeg_path: Path | str, media_path: Path | str) -> list[str]:
    """Build the arm's-length FFmpeg command that streams 16kHz mono f32le PCM to stdout."""
    return [
        str(ffmpeg_path),
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-i",
        str(media_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(SAMPLE_RATE),
        "-f",
        "f32le",
        "pipe:1",
    ]


def decode_f32le_bytes(raw_bytes: bytes, *, use_numpy: bool = True) -> Any:
    """Decode little-endian float32 PCM bytes into a numpy ndarray (or float tuple fallback)."""
    aligned_len = len(raw_bytes) - (len(raw_bytes) % BYTES_PER_FLOAT32)
    if aligned_len <= 0:
        return ()
    view = memoryview(raw_bytes)[:aligned_len]
    if use_numpy:
        try:
            np = importlib.import_module("numpy")
            return np.frombuffer(view, dtype=np.float32).copy()
        except ImportError:
            pass
    sample_count = aligned_len // BYTES_PER_FLOAT32
    return struct.unpack(f"<{sample_count}f", view)


def _append_bounded_stderr(buf: bytearray, data: bytes, limit: int = MAX_STDERR_BYTES) -> None:
    if not data:
        return
    if len(data) >= limit:
        buf[:] = data[-limit:]
        return
    buf.extend(data)
    overflow = len(buf) - limit
    if overflow > 0:
        del buf[:overflow]


def iter_ffmpeg_f32le_chunks(
    ffmpeg_path: Path | str,
    media_path: Path | str,
    *,
    chunk_samples: int = VAD_WINDOW_SAMPLES,
) -> Iterator[Any]:
    """Stream 16kHz mono float32 PCM chunks directly from `ffmpeg` stdout with zero temp files.

    Concurrently drains `ffmpeg` stderr into a bounded 64 KiB tail buffer on a daemon thread
    so noisy/corrupt `.ts`/`.flv` livestreams never deadlock the 4 KiB Windows pipe buffer.
    """
    cmd = build_ffmpeg_pcm_command(ffmpeg_path, media_path)
    chunk_bytes = chunk_samples * BYTES_PER_FLOAT32
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        creationflags=creationflags,
    )
    assert proc.stdout is not None
    assert proc.stderr is not None

    stderr_buf = bytearray()
    stderr_stream = proc.stderr

    def _drain_stderr() -> None:
        try:
            while True:
                err_chunk = stderr_stream.read(4096)
                if not err_chunk:
                    break
                _append_bounded_stderr(stderr_buf, err_chunk)
        except OSError:
            pass

    stderr_thread = threading.Thread(target=_drain_stderr, name="wield-ffmpeg-stderr", daemon=True)
    stderr_thread.start()

    buf = bytearray()
    try:
        while True:
            data = proc.stdout.read(chunk_bytes * 8)
            if not data:
                break
            buf.extend(data)
            while len(buf) >= chunk_bytes:
                raw_chunk = bytes(buf[:chunk_bytes])
                del buf[:chunk_bytes]
                yield decode_f32le_bytes(raw_chunk)

        if len(buf) >= BYTES_PER_FLOAT32:
            aligned_len = len(buf) - (len(buf) % BYTES_PER_FLOAT32)
            raw_rem = bytes(buf[:aligned_len])
            buf.clear()
            yield decode_f32le_bytes(raw_rem)

        retcode = proc.wait()
        stderr_thread.join(timeout=2.0)
        if retcode != 0:
            err_msg = stderr_buf.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"ffmpeg PCM extraction failed (exit {retcode}): {err_msg}")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        stderr_thread.join(timeout=1.0)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()


def resolve_vad_model_path(vad_path: Path) -> Path:
    """Resolve `silero_vad_v5.onnx` (preferred) or `silero_vad.onnx` from a file or directory."""
    if vad_path.is_file():
        return vad_path
    if vad_path.is_dir():
        for name in ("silero_vad_v5.onnx", "silero_vad.onnx"):
            candidate = vad_path / name
            if candidate.is_file():
                return candidate
    raise FileNotFoundError(f"Silero VAD ONNX model not found at {vad_path}")


def resolve_model_weights(
    model_dir: Path, *, candidates: Sequence[str] = ("model.int8.onnx", "model.onnx")
) -> tuple[Path, Path]:
    """Locate ONNX model weights (preferring INT8) and `tokens.txt` inside `model_dir`."""
    if not model_dir.is_dir():
        raise FileNotFoundError(f"ASR model directory not found: {model_dir}")

    def _find_in(directory: Path) -> tuple[Path, Path] | None:
        tokens = directory / "tokens.txt"
        if not tokens.is_file():
            return None
        for name in candidates:
            weight = directory / name
            if weight.is_file():
                return weight, tokens
        return None

    direct = _find_in(model_dir)
    if direct is not None:
        return direct
    for child in sorted(model_dir.iterdir()):
        if child.is_dir():
            nested = _find_in(child)
            if nested is not None:
                return nested
    raise FileNotFoundError(f"Could not find {candidates} and tokens.txt inside {model_dir}")


class SherpaSileroVadDriver:
    """Production `sherpa_onnx.VoiceActivityDetector` wrapper using CPU Silero VAD ONNX."""

    def __init__(
        self,
        vad_model_path: Path,
        *,
        threshold: float = DEFAULT_VAD_THRESHOLD,
        min_silence_duration: float = DEFAULT_MIN_SILENCE_SEC,
        min_speech_duration: float = DEFAULT_MIN_SPEECH_SEC,
        window_size: int = VAD_WINDOW_SAMPLES,
        max_speech_duration: float = DEFAULT_MAX_SPEECH_SEC,
        buffer_size_in_seconds: float = DEFAULT_VAD_BUFFER_SEC,
    ) -> None:
        sherpa_onnx = importlib.import_module("sherpa_onnx")
        resolved_model = resolve_vad_model_path(vad_model_path)
        silero_cfg = sherpa_onnx.SileroVadModelConfig(
            model=str(resolved_model),
            threshold=threshold,
            min_silence_duration=min_silence_duration,
            min_speech_duration=min_speech_duration,
            window_size=window_size,
            max_speech_duration=max_speech_duration,
        )
        vad_cfg = sherpa_onnx.VadModelConfig(
            silero_vad=silero_cfg,
            sample_rate=SAMPLE_RATE,
            num_threads=1,
            provider="cpu",
        )
        self._vad = sherpa_onnx.VoiceActivityDetector(vad_cfg, buffer_size_in_seconds=buffer_size_in_seconds)

    def accept_waveform(self, samples: Any) -> None:
        self._vad.accept_waveform(samples)

    def flush(self) -> None:
        self._vad.flush()

    def pop_segments(self) -> list[VadSpeechSegment]:
        out: list[VadSpeechSegment] = []
        while not self._vad.empty():
            seg = self._vad.front
            out.append(VadSpeechSegment(start_sample=int(seg.start), samples=seg.samples))
            self._vad.pop()
        return out


class FixedWindowPassthroughVad:
    """Fallback fixed-duration chunker when `--no-vad` is explicitly requested."""

    def __init__(self, *, window_samples: int = SAMPLE_RATE * 20) -> None:
        self._window_samples = max(VAD_WINDOW_SAMPLES, window_samples)
        self._cursor = 0
        self._chunk_start = 0
        self._buffer: list[float] = []
        self._ready: list[VadSpeechSegment] = []

    def accept_waveform(self, samples: Any) -> None:
        seq = samples.tolist() if hasattr(samples, "tolist") else list(samples)
        if not self._buffer:
            self._chunk_start = self._cursor
        self._buffer.extend(float(x) for x in seq)
        self._cursor += len(seq)
        while len(self._buffer) >= self._window_samples:
            piece = self._buffer[: self._window_samples]
            del self._buffer[: self._window_samples]
            self._ready.append(VadSpeechSegment(start_sample=self._chunk_start, samples=piece))
            self._chunk_start += len(piece)

    def flush(self) -> None:
        if self._buffer:
            self._ready.append(VadSpeechSegment(start_sample=self._chunk_start, samples=list(self._buffer)))
            self._buffer.clear()

    def pop_segments(self) -> list[VadSpeechSegment]:
        items = list(self._ready)
        self._ready.clear()
        return items


class _SherpaOfflineRecognizerAdapter:
    """Shared stream-decoding wrapper for `sherpa_onnx.OfflineRecognizer` backends."""

    def __init__(self, recognizer: Any) -> None:
        self._recognizer = recognizer

    def recognize(self, samples: Any, sample_rate: int = SAMPLE_RATE) -> AsrRecognitionResult:
        stream = self._recognizer.create_stream()
        stream.accept_waveform(sample_rate, samples)
        self._recognizer.decode_stream(stream)
        res = stream.result
        raw_tokens = tuple(str(tok) for tok in getattr(res, "tokens", ()))
        raw_timestamps = tuple(float(ts) for ts in getattr(res, "timestamps", ()))
        raw_durations = tuple(float(dur) for dur in getattr(res, "durations", ()))
        return AsrRecognitionResult(
            text=str(getattr(res, "text", "")),
            tokens=raw_tokens,
            timestamps=raw_timestamps,
            durations=raw_durations,
            language=str(getattr(res, "lang", "")),
            confidence=None,
        )


def create_sensevoice_engine(
    model_dir: Path,
    *,
    language: str = "zh",
    num_threads: int = 4,
    provider: str = "cpu",
    use_itn: bool = True,
) -> AsrEngineAdapter:
    """Create the default Mandarin `SenseVoiceSmall` recognizer with exact verified `use_itn=True` API."""
    sherpa_onnx = importlib.import_module("sherpa_onnx")
    model_file, tokens_file = resolve_model_weights(model_dir)
    recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=str(model_file),
        tokens=str(tokens_file),
        num_threads=num_threads,
        sample_rate=SAMPLE_RATE,
        feature_dim=80,
        decoding_method="greedy_search",
        debug=False,
        provider=provider,
        language=language,
        use_itn=use_itn,
    )
    return _SherpaOfflineRecognizerAdapter(recognizer)


def create_paraformer_engine(
    model_dir: Path,
    *,
    num_threads: int = 4,
    provider: str = "cpu",
) -> AsrEngineAdapter:
    """Create the optional Mandarin `Paraformer-zh` recognizer via `sherpa-onnx`."""
    sherpa_onnx = importlib.import_module("sherpa_onnx")
    model_file, tokens_file = resolve_model_weights(model_dir)
    recognizer = sherpa_onnx.OfflineRecognizer.from_paraformer(
        paraformer=str(model_file),
        tokens=str(tokens_file),
        num_threads=num_threads,
        sample_rate=SAMPLE_RATE,
        feature_dim=80,
        decoding_method="greedy_search",
        debug=False,
        provider=provider,
    )
    return _SherpaOfflineRecognizerAdapter(recognizer)


def create_whisper_engine(
    model_dir: Path,
    *,
    language: str = "zh",
    num_threads: int = 4,
    provider: str = "cpu",
) -> AsrEngineAdapter:
    """Create the pluggable Whisper adapter (ONNX via `sherpa-onnx`, zero `av`/`faster-whisper`)."""
    if not model_dir.is_dir():
        raise FileNotFoundError(f"Whisper model directory not found: {model_dir}")
    encoder = next(iter(sorted(model_dir.glob("*encoder*.onnx"))), None)
    decoder = next(iter(sorted(model_dir.glob("*decoder*.onnx"))), None)
    tokens = next(iter(sorted(model_dir.glob("*tokens*.txt"))), None)
    if encoder is None or decoder is None or tokens is None:
        raise NotImplementedError(
            "Whisper engine adapter requires ONNX encoder/decoder/tokens files inside model_dir "
            "(or a future zero-av ctranslate2 + tokenizers runner)."
        )
    sherpa_onnx = importlib.import_module("sherpa_onnx")
    recognizer = sherpa_onnx.OfflineRecognizer.from_whisper(
        encoder=str(encoder),
        decoder=str(decoder),
        tokens=str(tokens),
        language=language,
        task="transcribe",
        num_threads=num_threads,
        debug=False,
        provider=provider,
    )
    return _SherpaOfflineRecognizerAdapter(recognizer)


def create_asr_engine(
    engine_kind: str,
    *,
    model_dir: Path,
    language: str = "zh",
    num_threads: int = 4,
    provider: str = "cpu",
) -> AsrEngineAdapter:
    """Dispatch `AsrEngineKind` (`sensevoice` / `paraformer` / `whisper`) to its adapter."""
    normalized = engine_kind.strip().lower()
    if normalized == "sensevoice":
        return create_sensevoice_engine(
            model_dir,
            language=language,
            num_threads=num_threads,
            provider=provider,
            use_itn=True,
        )
    if normalized == "paraformer":
        return create_paraformer_engine(
            model_dir,
            num_threads=num_threads,
            provider=provider,
        )
    if normalized == "whisper":
        return create_whisper_engine(
            model_dir,
            language=language,
            num_threads=num_threads,
            provider=provider,
        )
    raise ValueError(f"Unsupported ASR engine kind: {engine_kind!r}")


def stream_vad_and_asr(
    *,
    pcm_chunks: Iterable[Any],
    vad_driver: VadDriverProtocol,
    engine: AsrEngineAdapter,
    emit: Callable[[dict[str, object]], None],
    total_ms: int = 0,
    sample_rate: int = SAMPLE_RATE,
    progress_step_ms: int = 5000,
) -> tuple[int, int]:
    """Run streaming VAD -> ASR -> timeline mapping, emitting NDJSON dicts immediately per segment.

    Returns `(segment_count, duration_ms)`.
    """
    processed_samples = 0
    segment_index = 0
    last_progress_ms = 0

    def _compute_ratio(processed_ms: int) -> float:
        if total_ms <= 0:
            return 0.0
        return round(min(1.0, max(0.0, processed_ms / float(total_ms))), 4)

    def _drain_ready_segments() -> None:
        nonlocal segment_index
        for speech_seg in vad_driver.pop_segments():
            seg_len = len(speech_seg.samples)
            if seg_len <= 0:
                continue
            rec = engine.recognize(speech_seg.samples, sample_rate)
            mapped = map_segment_to_timeline(
                segment_index=segment_index,
                seg_start_sample=speech_seg.start_sample,
                seg_num_samples=seg_len,
                result=rec,
                sample_rate=sample_rate,
            )
            if mapped is None:
                continue
            seg_end_ms = int(str(mapped["end_ms"]))
            processed_ms = max(seg_end_ms, int(round((processed_samples / float(sample_rate)) * 1000.0)))
            emit(
                {
                    "type": "segment",
                    "segment": mapped,
                    "processed_ms": processed_ms,
                    "total_ms": total_ms,
                    "progress_ratio": _compute_ratio(processed_ms),
                }
            )
            segment_index += 1

    for chunk in pcm_chunks:
        chunk_len = len(chunk)
        if chunk_len <= 0:
            continue
        vad_driver.accept_waveform(chunk)
        processed_samples += chunk_len
        _drain_ready_segments()

        processed_ms = int(round((processed_samples / float(sample_rate)) * 1000.0))
        if progress_step_ms > 0 and processed_ms - last_progress_ms >= progress_step_ms:
            last_progress_ms = processed_ms
            emit(
                {
                    "type": "progress",
                    "processed_ms": processed_ms,
                    "total_ms": total_ms,
                    "progress_ratio": _compute_ratio(processed_ms),
                }
            )

    vad_driver.flush()
    _drain_ready_segments()

    duration_ms = max(total_ms, int(round((processed_samples / float(sample_rate)) * 1000.0)))
    emit(
        {
            "type": "done",
            "segment_count": segment_index,
            "duration_ms": duration_ms,
        }
    )
    return segment_index, duration_ms


def _emit_ndjson_stdout(payload: dict[str, object]) -> None:
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def parse_worker_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Wield isolated Mandarin ASR worker (NDJSON stdout)")
    parser.add_argument("--media", type=Path, required=True, help="Local audio/video file path")
    parser.add_argument("--ffmpeg", type=Path, required=True, help="Path to standalone ffmpeg executable")
    parser.add_argument("--model-dir", type=Path, required=True, help="ASR model directory")
    parser.add_argument("--vad-model", type=Path, default=None, help="Silero VAD ONNX file or directory")
    parser.add_argument("--engine", type=str, default="sensevoice", choices=("sensevoice", "paraformer", "whisper"))
    parser.add_argument("--model-id", type=str, default="")
    parser.add_argument("--language", type=str, default="zh")
    parser.add_argument("--provider", type=str, default="cpu")
    parser.add_argument("--num-threads", type=int, default=4)
    parser.add_argument("--total-ms", type=int, default=0)
    parser.add_argument("--no-vad", action="store_true", help="Disable Silero VAD and use fixed windows")
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Sequence[str] | None = None) -> int:
    _configure_utf8_stdio()
    args = parse_worker_args(argv)
    try:
        if not args.media.is_file():
            raise FileNotFoundError(f"Media file not found: {args.media}")
        if not args.ffmpeg.is_file():
            raise FileNotFoundError(f"FFmpeg executable not found: {args.ffmpeg}")

        engine = create_asr_engine(
            args.engine,
            model_dir=args.model_dir,
            language=args.language,
            num_threads=max(1, int(args.num_threads)),
            provider=args.provider,
        )
        vad_driver: VadDriverProtocol
        if args.no_vad:
            vad_driver = FixedWindowPassthroughVad()
        else:
            if args.vad_model is None:
                raise ValueError("--vad-model is required when VAD is enabled")
            vad_driver = SherpaSileroVadDriver(args.vad_model)

        _emit_ndjson_stdout(
            {
                "type": "ready",
                "pid": os.getpid(),
                "engine": args.engine,
                "model_id": args.model_id,
                "total_ms": max(0, int(args.total_ms)),
            }
        )

        pcm_iter = iter_ffmpeg_f32le_chunks(args.ffmpeg, args.media, chunk_samples=VAD_WINDOW_SAMPLES)
        stream_vad_and_asr(
            pcm_chunks=pcm_iter,
            vad_driver=vad_driver,
            engine=engine,
            emit=_emit_ndjson_stdout,
            total_ms=max(0, int(args.total_ms)),
        )
        return 0
    except Exception as exc:
        _emit_ndjson_stdout({"type": "error", "message": str(exc)})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
