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
from array import array
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
import importlib
import inspect
import json
import math
import os
from pathlib import Path
import queue
import re
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Protocol

_NP: Any = None
try:
    _NP = importlib.import_module("numpy")
except ImportError:
    _NP = None

SAMPLE_RATE = 16000
VAD_WINDOW_SAMPLES = 512
PCM_STREAM_CHUNK_SAMPLES = 16384
BYTES_PER_FLOAT32 = 4
MAX_STDERR_BYTES = 64 * 1024
MAX_DAEMON_STDIN_LINE_BYTES = 64 * 1024
DEFAULT_PRODUCER_QUEUE_SIZE = 96
DEFAULT_VAD_THRESHOLD = 0.5
DEFAULT_MIN_SILENCE_SEC = 0.5
DEFAULT_MIN_SPEECH_SEC = 0.25
DEFAULT_MAX_SPEECH_SEC = 20.0
DEFAULT_VAD_BUFFER_SEC = 60.0
WHISPER_MAX_CHUNK_SECONDS = 30
QWEN3_MAX_NEW_TOKENS_CAP = 512
WHISPER_MAX_NEW_TOKENS_CAP = 440
DAEMON_PROTOCOL_VERSION = 1

SUPPORTED_ASR_ENGINES: tuple[str, ...] = (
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
)

_QWEN3_TORCH_LANGUAGE_MAP: dict[str, str] = {
    "zh": "Chinese",
    "zh-cn": "Chinese",
    "zh_cn": "Chinese",
    "zh-hans": "Chinese",
    "zh-tw": "Chinese",
    "zh-hant": "Chinese",
    "chinese": "Chinese",
    "cmn": "Chinese",
    "en": "English",
    "en-us": "English",
    "en-gb": "English",
    "english": "English",
    "yue": "Cantonese",
    "cantonese": "Cantonese",
    "ja": "Japanese",
    "jp": "Japanese",
    "japanese": "Japanese",
    "ko": "Korean",
    "kr": "Korean",
    "korean": "Korean",
    "fr": "French",
    "de": "German",
    "es": "Spanish",
    "pt": "Portuguese",
    "ru": "Russian",
    "it": "Italian",
    "ar": "Arabic",
    "th": "Thai",
    "vi": "Vietnamese",
    "id": "Indonesian",
    "tr": "Turkish",
    "hi": "Hindi",
    "ms": "Malay",
    "nl": "Dutch",
    "sv": "Swedish",
    "da": "Danish",
    "fi": "Finnish",
    "pl": "Polish",
    "cs": "Czech",
    "fil": "Filipino",
    "fa": "Persian",
    "el": "Greek",
    "hu": "Hungarian",
    "mk": "Macedonian",
    "ro": "Romanian",
}

_WHISPER_TORCH_LANGUAGE_MAP: dict[str, str] = {
    "ja": "japanese",
    "jp": "japanese",
    "japanese": "japanese",
    "zh": "chinese",
    "zh-cn": "chinese",
    "zh_cn": "chinese",
    "zh-hans": "chinese",
    "zh-tw": "chinese",
    "zh-hant": "chinese",
    "chinese": "chinese",
    "cmn": "chinese",
    "yue": "cantonese",
    "cantonese": "cantonese",
    "en": "english",
    "en-us": "english",
    "en-gb": "english",
    "english": "english",
    "ko": "korean",
    "kr": "korean",
    "korean": "korean",
    "fr": "french",
    "de": "german",
    "es": "spanish",
    "pt": "portuguese",
    "ru": "russian",
    "it": "italian",
}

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


@dataclass(frozen=True, slots=True)
class BatchingPolicy:
    """Lookahead window and duration-sorted micro-batching limits for an ASR engine."""

    first_window_size: int = 2
    lookahead_window_size: int = 24
    max_batch_size: int = 8
    max_batch_audio_sec: float = 60.0
    window_fill_deadline_sec: float = 1.0


TORCH_QWEN3_BATCHING_POLICY = BatchingPolicy(
    first_window_size=2,
    lookahead_window_size=48,
    max_batch_size=12,
    max_batch_audio_sec=60.0,
    window_fill_deadline_sec=1.0,
)
TORCH_WHISPER_BATCHING_POLICY = BatchingPolicy(
    first_window_size=2,
    lookahead_window_size=48,
    max_batch_size=12,
    max_batch_audio_sec=180.0,
    window_fill_deadline_sec=1.0,
)
SHERPA_ONNX_BATCHING_POLICY = BatchingPolicy(
    first_window_size=2,
    lookahead_window_size=24,
    max_batch_size=8,
    max_batch_audio_sec=120.0,
    window_fill_deadline_sec=1.0,
)
DEFAULT_BATCHING_POLICY = BatchingPolicy()


class _FfmpegExtractionError(RuntimeError):
    """Recoverable media decode failure raised when FFmpeg fails on a specific input file."""


class VadDriverProtocol(Protocol):
    """Minimal protocol over `sherpa_onnx.VoiceActivityDetector` (injectable for tests)."""

    def accept_waveform(self, samples: Any) -> None: ...

    def flush(self) -> None: ...

    def pop_segments(self) -> list[VadSpeechSegment]: ...


class ResettableVadDriverProtocol(VadDriverProtocol, Protocol):
    """Extended VAD protocol supporting inter-job state reset in `--daemon` mode."""

    def reset(self) -> None: ...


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
        "-sn",
        "-dn",
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(SAMPLE_RATE),
        "-f",
        "f32le",
        "pipe:1",
    ]


def decode_f32le_bytes(raw_bytes: bytes | bytearray | memoryview, *, use_numpy: bool = True) -> Any:
    """Decode little-endian float32 PCM bytes into a numpy ndarray (or float tuple fallback)."""
    aligned_len = len(raw_bytes) - (len(raw_bytes) % BYTES_PER_FLOAT32)
    if aligned_len <= 0:
        return ()
    with memoryview(raw_bytes) as base_view:
        with base_view[:aligned_len] as view:
            if use_numpy and _NP is not None:
                return _NP.frombuffer(view, dtype=_NP.float32).copy()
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


_FFMPEG_DURATION_RE = re.compile(r"Duration:\s*(\d{1,4}):(\d{2}):(\d{2}(?:\.\d+)?)")


def parse_ffmpeg_duration_ms(stderr_text: str) -> int:
    """Parse media duration in milliseconds from `ffmpeg` stderr `Duration: HH:MM:SS.xx`."""
    match = _FFMPEG_DURATION_RE.search(stderr_text)
    if match is None:
        return 0
    try:
        hours = int(match.group(1))
        minutes = int(match.group(2))
        seconds = float(match.group(3))
        total_sec = (hours * 3600.0) + (minutes * 60.0) + seconds
        if total_sec <= 0.0:
            return 0
        return int(round(total_sec * 1000.0))
    except (TypeError, ValueError):
        return 0


def _probe_duration_via_ffmpeg(
    ffmpeg_path: Path | str,
    media_path: Path | str,
    *,
    timeout_sec: float = 5.0,
) -> int:
    """Fallback header duration probe via `ffmpeg -hide_banner -nostdin -i <media>` when `ffprobe` is unavailable."""
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        completed = subprocess.run(
            [
                str(ffmpeg_path),
                "-hide_banner",
                "-nostdin",
                "-i",
                str(media_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            creationflags=creationflags,
            timeout=timeout_sec,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 0
    return parse_ffmpeg_duration_ms(completed.stderr)


def probe_media_duration_ms(
    ffmpeg_path: Path | str,
    media_path: Path | str,
    *,
    timeout_sec: float = 5.0,
) -> int:
    """Fast container-header duration probe via sibling `ffprobe`, falling back to `ffmpeg -i` (`0` if unavailable)."""
    ffmpeg_resolved = Path(ffmpeg_path).expanduser().resolve()
    ffmpeg_dir = ffmpeg_resolved.parent
    ffprobe_exe: Path | None = None
    for name in ("ffprobe.exe", "ffprobe"):
        cand = ffmpeg_dir / name
        if cand.is_file():
            ffprobe_exe = cand
            break
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    if ffprobe_exe is not None:
        try:
            completed = subprocess.run(
                [
                    str(ffprobe_exe),
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    "-i",
                    str(media_path),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
                creationflags=creationflags,
                timeout=timeout_sec,
                check=False,
            )
            if completed.returncode == 0:
                for line in completed.stdout.splitlines():
                    cleaned = line.strip()
                    if not cleaned or cleaned.upper() == "N/A":
                        continue
                    try:
                        sec = float(cleaned)
                        if math.isfinite(sec) and sec > 0.0:
                            return int(round(sec * 1000.0))
                    except ValueError:
                        continue
        except (OSError, subprocess.TimeoutExpired):
            pass
    return _probe_duration_via_ffmpeg(ffmpeg_path, media_path, timeout_sec=timeout_sec)


def iter_ffmpeg_f32le_chunks(
    ffmpeg_path: Path | str,
    media_path: Path | str,
    *,
    chunk_samples: int = PCM_STREAM_CHUNK_SAMPLES,
    on_duration_ms: Callable[[int], None] | None = None,
    stop_event: threading.Event | None = None,
) -> Iterator[Any]:
    """Stream 16kHz mono float32 PCM chunks directly from `ffmpeg` stdout with zero temp files.

    Concurrently drains `ffmpeg` stderr into a bounded 64 KiB tail buffer on a daemon thread
    so noisy/corrupt `.ts`/`.flv` livestreams never deadlock the 4 KiB Windows pipe buffer.
    """
    cmd = build_ffmpeg_pcm_command(ffmpeg_path, media_path)
    eff_chunk_samples = max(1, int(chunk_samples))
    chunk_bytes = eff_chunk_samples * BYTES_PER_FLOAT32
    read_bytes = min(max(chunk_bytes * 2, 64 * 1024), 512 * 1024)
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            creationflags=creationflags,
        )
    except OSError as exc:
        raise _FfmpegExtractionError(f"Failed to spawn ffmpeg ({ffmpeg_path}): {exc}") from exc
    assert proc.stdout is not None
    assert proc.stderr is not None

    stderr_buf = bytearray()
    stderr_stream = proc.stderr
    duration_reported = False
    scanned_bytes = 0

    def _drain_stderr() -> None:
        nonlocal duration_reported, scanned_bytes
        try:
            while True:
                err_chunk = stderr_stream.read(4096)
                if not err_chunk:
                    break
                _append_bounded_stderr(stderr_buf, err_chunk)
                if on_duration_ms is not None and not duration_reported and scanned_bytes < 16_384:
                    scanned_bytes += len(err_chunk)
                    dur = parse_ffmpeg_duration_ms(stderr_buf.decode("utf-8", errors="replace"))
                    if dur > 0:
                        duration_reported = True
                        try:
                            on_duration_ms(dur)
                        except Exception:
                            pass
        except OSError:
            pass

    stderr_thread = threading.Thread(target=_drain_stderr, name="wield-ffmpeg-stderr", daemon=True)
    stderr_thread.start()

    buf = bytearray()
    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                break
            data = proc.stdout.read(read_bytes)
            if not data:
                break
            if stop_event is not None and stop_event.is_set():
                break
            if not buf and len(data) == chunk_bytes:
                yield decode_f32le_bytes(data)
                continue
            buf.extend(data)
            offset = 0
            buf_len = len(buf)
            while buf_len - offset >= chunk_bytes:
                if stop_event is not None and stop_event.is_set():
                    break
                with memoryview(buf) as buf_view:
                    with buf_view[offset : offset + chunk_bytes] as chunk_view:
                        decoded_chunk = decode_f32le_bytes(chunk_view)
                offset += chunk_bytes
                yield decoded_chunk
            if offset > 0:
                del buf[:offset]

        if (stop_event is None or not stop_event.is_set()) and len(buf) >= BYTES_PER_FLOAT32:
            aligned_len = len(buf) - (len(buf) % BYTES_PER_FLOAT32)
            with memoryview(buf) as buf_view:
                with buf_view[:aligned_len] as rem_view:
                    decoded_rem = decode_f32le_bytes(rem_view)
            buf.clear()
            yield decoded_rem

        if stop_event is not None and stop_event.is_set():
            return

        retcode = proc.wait()
        stderr_thread.join(timeout=2.0)
        if retcode != 0:
            err_msg = stderr_buf.decode("utf-8", errors="replace").strip()
            raise _FfmpegExtractionError(f"ffmpeg PCM extraction failed (exit {retcode}): {err_msg}")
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


def _iter_model_dirs(model_dir: Path) -> Iterator[Path]:
    """Yield `model_dir` followed by immediate child directories in deterministic order."""
    if not model_dir.is_dir():
        raise FileNotFoundError(f"ASR model directory not found: {model_dir}")
    yield model_dir
    for child in sorted(model_dir.iterdir()):
        if child.is_dir():
            yield child


def _find_onnx_file(
    directory: Path,
    *,
    exact_candidates: Sequence[str] = (),
    glob_patterns: Sequence[str] = (),
    exclude_prefixes: Sequence[str] = (),
) -> Path | None:
    """Locate an ONNX file inside `directory`, strictly preferring `.int8.onnx` over FP32."""
    for name in exact_candidates:
        candidate = directory / name
        if candidate.is_file():
            return candidate

    excluded_lower = tuple(prefix.lower() for prefix in exclude_prefixes)
    matched: list[Path] = []
    seen: set[Path] = set()
    for pattern in glob_patterns:
        for candidate in directory.glob(pattern):
            if not candidate.is_file() or candidate in seen:
                continue
            lower_name = candidate.name.lower()
            if not lower_name.endswith(".onnx"):
                continue
            if excluded_lower and any(lower_name.startswith(prefix) for prefix in excluded_lower):
                continue
            seen.add(candidate)
            matched.append(candidate)

    if not matched:
        return None
    matched.sort(key=lambda p: (0 if p.name.lower().endswith(".int8.onnx") else 1, p.name.lower()))
    return matched[0]


def _find_tokens_file(directory: Path) -> Path | None:
    direct = directory / "tokens.txt"
    if direct.is_file():
        return direct
    candidates = sorted(p for p in directory.glob("*tokens*.txt") if p.is_file())
    return candidates[0] if candidates else None


def _is_tokenizer_dir(directory: Path) -> bool:
    if not directory.is_dir():
        return False
    if (directory / "tokenizer.json").is_file():
        return True
    if (directory / "vocab.json").is_file():
        return True
    return False


def _find_tokenizer_dir(directory: Path) -> Path | None:
    """Auto-locate a tokenizer directory (`tokenizer`, `Qwen3-0.6B`, or containing tokenizer/vocab JSON)."""
    preferred_names = ("tokenizer", "Qwen3-0.6B")
    for name in preferred_names:
        candidate = directory / name
        if _is_tokenizer_dir(candidate):
            return candidate
    for child in sorted(directory.iterdir()):
        if child.is_dir() and _is_tokenizer_dir(child):
            return child
    if _is_tokenizer_dir(directory):
        return directory
    return None


def resolve_model_weights(
    model_dir: Path, *, candidates: Sequence[str] = ("model.int8.onnx", "model.onnx")
) -> tuple[Path, Path]:
    """Locate single-file ONNX model weights (preferring INT8) and `tokens.txt` inside `model_dir`."""
    for directory in _iter_model_dirs(model_dir):
        tokens = _find_tokens_file(directory)
        if tokens is None:
            continue
        model_file = _find_onnx_file(directory, exact_candidates=candidates, glob_patterns=("*model*.onnx",))
        if model_file is not None:
            return model_file, tokens
    raise FileNotFoundError(f"Could not find {candidates} and tokens.txt inside {model_dir}")


def _resolve_encoder_decoder_tokens(model_dir: Path) -> tuple[Path, Path, Path]:
    for directory in _iter_model_dirs(model_dir):
        tokens = _find_tokens_file(directory)
        encoder = _find_onnx_file(
            directory,
            exact_candidates=("encoder.int8.onnx", "encoder.onnx"),
            glob_patterns=("*encoder*.onnx",),
            exclude_prefixes=("encoder_adaptor",),
        )
        decoder = _find_onnx_file(
            directory,
            exact_candidates=("decoder.int8.onnx", "decoder.onnx"),
            glob_patterns=("*decoder*.onnx",),
        )
        if encoder is not None and decoder is not None and tokens is not None:
            return encoder, decoder, tokens
    raise FileNotFoundError(f"Could not find encoder/decoder ONNX models and tokens.txt inside {model_dir}")


def _resolve_funasr_nano_files(model_dir: Path) -> tuple[Path, Path, Path, Path]:
    for directory in _iter_model_dirs(model_dir):
        encoder_adaptor = _find_onnx_file(
            directory,
            exact_candidates=("encoder_adaptor.int8.onnx", "encoder_adaptor.onnx"),
            glob_patterns=("*encoder_adaptor*.onnx",),
        )
        llm = _find_onnx_file(
            directory,
            exact_candidates=("llm.int8.onnx", "llm.onnx"),
            glob_patterns=("*llm*.onnx",),
        )
        embedding = _find_onnx_file(
            directory,
            exact_candidates=("embedding.int8.onnx", "embedding.onnx"),
            glob_patterns=("*embedding*.onnx",),
        )
        tokenizer_dir = _find_tokenizer_dir(directory)
        if encoder_adaptor is not None and llm is not None and embedding is not None and tokenizer_dir is not None:
            return encoder_adaptor, llm, embedding, tokenizer_dir
    raise FileNotFoundError(
        f"Could not find FunASR-Nano files (encoder_adaptor, llm, embedding, tokenizer dir) inside {model_dir}"
    )


def _resolve_qwen3_asr_files(model_dir: Path) -> tuple[Path, Path, Path, Path]:
    for directory in _iter_model_dirs(model_dir):
        conv_frontend = _find_onnx_file(
            directory,
            exact_candidates=("conv_frontend.int8.onnx", "conv_frontend.onnx"),
            glob_patterns=("*conv_frontend*.onnx",),
        )
        encoder = _find_onnx_file(
            directory,
            exact_candidates=("encoder.int8.onnx", "encoder.onnx"),
            glob_patterns=("*encoder*.onnx",),
            exclude_prefixes=("encoder_adaptor",),
        )
        decoder = _find_onnx_file(
            directory,
            exact_candidates=("decoder.int8.onnx", "decoder.onnx"),
            glob_patterns=("*decoder*.onnx",),
        )
        tokenizer_dir = _find_tokenizer_dir(directory)
        if conv_frontend is not None and encoder is not None and decoder is not None and tokenizer_dir is not None:
            return conv_frontend, encoder, decoder, tokenizer_dir
    raise FileNotFoundError(
        f"Could not find Qwen3-ASR files (conv_frontend, encoder, decoder, tokenizer dir) inside {model_dir}"
    )


def _resolve_transducer_files(model_dir: Path) -> tuple[Path, Path, Path, Path]:
    for directory in _iter_model_dirs(model_dir):
        tokens = _find_tokens_file(directory)
        encoder = _find_onnx_file(
            directory,
            exact_candidates=("encoder.int8.onnx", "encoder.onnx"),
            glob_patterns=("*encoder*.onnx",),
            exclude_prefixes=("encoder_adaptor",),
        )
        decoder = _find_onnx_file(
            directory,
            exact_candidates=("decoder.int8.onnx", "decoder.onnx"),
            glob_patterns=("*decoder*.onnx",),
        )
        joiner = _find_onnx_file(
            directory,
            exact_candidates=("joiner.int8.onnx", "joiner.onnx"),
            glob_patterns=("*joiner*.onnx",),
        )
        if encoder is not None and decoder is not None and joiner is not None and tokens is not None:
            return encoder, decoder, joiner, tokens
    raise FileNotFoundError(
        f"Could not find transducer files (encoder, decoder, joiner, tokens.txt) inside {model_dir}"
    )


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
        self._sherpa_onnx = sherpa_onnx
        self._vad_cfg = vad_cfg
        self._buffer_size_in_seconds = buffer_size_in_seconds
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

    def reset(self) -> None:
        reset_fn = getattr(self._vad, "reset", None)
        if callable(reset_fn):
            reset_fn()
            empty_fn = getattr(self._vad, "empty", None)
            pop_fn = getattr(self._vad, "pop", None)
            if callable(empty_fn) and callable(pop_fn):
                while not empty_fn():
                    pop_fn()
        else:
            self._vad = self._sherpa_onnx.VoiceActivityDetector(
                self._vad_cfg,
                buffer_size_in_seconds=self._buffer_size_in_seconds,
            )


class FixedWindowPassthroughVad:
    """Fallback fixed-duration chunker when `--no-vad` is explicitly requested."""

    def __init__(self, *, window_samples: int = SAMPLE_RATE * 20) -> None:
        self._window_samples = max(VAD_WINDOW_SAMPLES, window_samples)
        self._cursor = 0
        self._chunk_start = 0
        self._np_chunks: list[Any] = []
        self._np_buffered = 0
        self._py_buffer: array[float] = array("f")
        self._ready: list[VadSpeechSegment] = []

    def accept_waveform(self, samples: Any) -> None:
        if _NP is not None:
            arr = _NP.asarray(samples, dtype=_NP.float32)
            if getattr(arr, "ndim", 1) == 0:
                return
            if getattr(arr, "ndim", 1) > 1:
                arr = arr.reshape(-1)
            n_samples = int(getattr(arr, "size", len(arr)))
            if n_samples <= 0:
                return
            if self._np_buffered == 0:
                self._chunk_start = self._cursor
            self._np_chunks.append(arr)
            self._np_buffered += n_samples
            self._cursor += n_samples
            if self._np_buffered >= self._window_samples:
                combined = self._np_chunks[0] if len(self._np_chunks) == 1 else _NP.concatenate(self._np_chunks)
                ws = self._window_samples
                offset = 0
                total_len = len(combined)
                while total_len - offset >= ws:
                    piece = combined[offset : offset + ws]
                    self._ready.append(VadSpeechSegment(start_sample=self._chunk_start, samples=piece))
                    self._chunk_start += ws
                    offset += ws
                rem = combined[offset:]
                if len(rem) > 0:
                    copy_fn = getattr(rem, "copy", None)
                    self._np_chunks = [copy_fn() if callable(copy_fn) else rem]
                    self._np_buffered = len(rem)
                else:
                    self._np_chunks.clear()
                    self._np_buffered = 0
            return

        if not self._py_buffer:
            self._chunk_start = self._cursor
        prev_len = len(self._py_buffer)
        try:
            self._py_buffer.extend(samples)
        except TypeError:
            seq = samples.tolist() if hasattr(samples, "tolist") else list(samples)
            self._py_buffer.extend(seq)
        added = len(self._py_buffer) - prev_len
        if added <= 0:
            return
        self._cursor += added
        ws = self._window_samples
        offset = 0
        buf_len = len(self._py_buffer)
        while buf_len - offset >= ws:
            piece = self._py_buffer[offset : offset + ws]
            self._ready.append(VadSpeechSegment(start_sample=self._chunk_start, samples=piece))
            self._chunk_start += ws
            offset += ws
        if offset > 0:
            del self._py_buffer[:offset]

    def flush(self) -> None:
        if _NP is not None:
            if self._np_buffered > 0:
                combined = self._np_chunks[0] if len(self._np_chunks) == 1 else _NP.concatenate(self._np_chunks)
                self._ready.append(VadSpeechSegment(start_sample=self._chunk_start, samples=combined))
                self._np_chunks.clear()
                self._np_buffered = 0
            return
        if self._py_buffer:
            self._ready.append(VadSpeechSegment(start_sample=self._chunk_start, samples=array("f", self._py_buffer)))
            del self._py_buffer[:]

    def pop_segments(self) -> list[VadSpeechSegment]:
        items = list(self._ready)
        self._ready.clear()
        return items

    def reset(self) -> None:
        self._cursor = 0
        self._chunk_start = 0
        self._np_chunks.clear()
        self._np_buffered = 0
        del self._py_buffer[:]
        self._ready.clear()


def _extract_sherpa_stream_result(stream: Any) -> AsrRecognitionResult:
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


class _SherpaOfflineRecognizerAdapter:
    """Shared stream-decoding wrapper for `sherpa_onnx.OfflineRecognizer` backends."""

    batching_policy: BatchingPolicy = SHERPA_ONNX_BATCHING_POLICY

    def __init__(self, recognizer: Any) -> None:
        self._recognizer = recognizer

    def recognize(self, samples: Any, sample_rate: int = SAMPLE_RATE) -> AsrRecognitionResult:
        stream = self._recognizer.create_stream()
        stream.accept_waveform(sample_rate, samples)
        self._recognizer.decode_stream(stream)
        return _extract_sherpa_stream_result(stream)

    def recognize_batch(
        self,
        samples_list: Sequence[Any],
        sample_rate: int = SAMPLE_RATE,
    ) -> list[AsrRecognitionResult]:
        if not samples_list:
            return []
        streams: list[Any] = []
        for samples in samples_list:
            stream = self._recognizer.create_stream()
            stream.accept_waveform(sample_rate, samples)
            streams.append(stream)

        decode_streams_fn = getattr(self._recognizer, "decode_streams", None)
        if callable(decode_streams_fn):
            decode_streams_fn(streams)
        else:
            for stream in streams:
                self._recognizer.decode_stream(stream)
        return [_extract_sherpa_stream_result(stream) for stream in streams]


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


def create_firered_asr2_ctc_engine(
    model_dir: Path,
    *,
    num_threads: int = 4,
    provider: str = "cpu",
) -> AsrEngineAdapter:
    """Create the FireRedASR2-CTC offline recognizer via `sherpa-onnx`."""
    sherpa_onnx = importlib.import_module("sherpa_onnx")
    model_file, tokens_file = resolve_model_weights(model_dir)
    recognizer = sherpa_onnx.OfflineRecognizer.from_fire_red_asr_ctc(
        model=str(model_file),
        tokens=str(tokens_file),
        num_threads=num_threads,
        decoding_method="greedy_search",
        debug=False,
        provider=provider,
    )
    return _SherpaOfflineRecognizerAdapter(recognizer)


def create_firered_asr2_aed_engine(
    model_dir: Path,
    *,
    num_threads: int = 4,
    provider: str = "cpu",
) -> AsrEngineAdapter:
    """Create the FireRedASR2-AED (encoder + decoder) offline recognizer via `sherpa-onnx`."""
    sherpa_onnx = importlib.import_module("sherpa_onnx")
    encoder, decoder, tokens = _resolve_encoder_decoder_tokens(model_dir)
    recognizer = sherpa_onnx.OfflineRecognizer.from_fire_red_asr(
        encoder=str(encoder),
        decoder=str(decoder),
        tokens=str(tokens),
        num_threads=num_threads,
        decoding_method="greedy_search",
        debug=False,
        provider=provider,
    )
    return _SherpaOfflineRecognizerAdapter(recognizer)


def create_funasr_nano_engine(
    model_dir: Path,
    *,
    language: str = "zh",
    num_threads: int = 4,
    provider: str = "cpu",
    itn: bool = True,
) -> AsrEngineAdapter:
    """Create the Fun-ASR-Nano LLM-ASR offline recognizer via `sherpa-onnx`."""
    sherpa_onnx = importlib.import_module("sherpa_onnx")
    encoder_adaptor, llm, embedding, tokenizer_dir = _resolve_funasr_nano_files(model_dir)
    effective_lang = "" if language.strip().lower() == "auto" else language.strip()
    recognizer = sherpa_onnx.OfflineRecognizer.from_funasr_nano(
        encoder_adaptor=str(encoder_adaptor),
        llm=str(llm),
        embedding=str(embedding),
        tokenizer=str(tokenizer_dir),
        num_threads=num_threads,
        sample_rate=SAMPLE_RATE,
        feature_dim=80,
        decoding_method="greedy_search",
        debug=False,
        provider=provider,
        language=effective_lang,
        itn=itn,
    )
    return _SherpaOfflineRecognizerAdapter(recognizer)


def create_qwen3_asr_engine(
    model_dir: Path,
    *,
    num_threads: int = 4,
    provider: str = "cpu",
) -> AsrEngineAdapter:
    """Create the Qwen3-ASR offline recognizer via `sherpa-onnx` (`feature_dim=128`)."""
    sherpa_onnx = importlib.import_module("sherpa_onnx")
    conv_frontend, encoder, decoder, tokenizer_dir = _resolve_qwen3_asr_files(model_dir)
    recognizer = sherpa_onnx.OfflineRecognizer.from_qwen3_asr(
        conv_frontend=str(conv_frontend),
        encoder=str(encoder),
        decoder=str(decoder),
        tokenizer=str(tokenizer_dir),
        num_threads=num_threads,
        sample_rate=SAMPLE_RATE,
        feature_dim=128,
        decoding_method="greedy_search",
        debug=False,
        provider=provider,
    )
    return _SherpaOfflineRecognizerAdapter(recognizer)


def create_transducer_engine(
    model_dir: Path,
    *,
    num_threads: int = 4,
    provider: str = "cpu",
) -> AsrEngineAdapter:
    """Create a Zipformer / RNN-T transducer offline recognizer via `sherpa-onnx`."""
    sherpa_onnx = importlib.import_module("sherpa_onnx")
    encoder, decoder, joiner, tokens = _resolve_transducer_files(model_dir)
    recognizer = sherpa_onnx.OfflineRecognizer.from_transducer(
        encoder=str(encoder),
        decoder=str(decoder),
        joiner=str(joiner),
        tokens=str(tokens),
        num_threads=num_threads,
        sample_rate=SAMPLE_RATE,
        feature_dim=80,
        decoding_method="greedy_search",
        debug=False,
        provider=provider,
    )
    return _SherpaOfflineRecognizerAdapter(recognizer)


def create_cohere_transcribe_engine(
    model_dir: Path,
    *,
    language: str = "zh",
    num_threads: int = 4,
    provider: str = "cpu",
    use_punct: bool = True,
    use_itn: bool = True,
) -> AsrEngineAdapter:
    """Create the Cohere Transcribe offline recognizer via `sherpa-onnx`."""
    sherpa_onnx = importlib.import_module("sherpa_onnx")
    encoder, decoder, tokens = _resolve_encoder_decoder_tokens(model_dir)
    effective_lang = "" if language.strip().lower() == "auto" else language.strip()
    recognizer = sherpa_onnx.OfflineRecognizer.from_cohere_transcribe(
        encoder=str(encoder),
        decoder=str(decoder),
        tokens=str(tokens),
        num_threads=num_threads,
        language=effective_lang,
        use_punct=use_punct,
        use_itn=use_itn,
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
    try:
        encoder, decoder, tokens = _resolve_encoder_decoder_tokens(model_dir)
    except FileNotFoundError as exc:
        raise NotImplementedError(
            "Whisper engine adapter requires ONNX encoder/decoder/tokens files inside model_dir "
            "(or a future zero-av ctranslate2 + tokenizers runner)."
        ) from exc

    sherpa_onnx = importlib.import_module("sherpa_onnx")
    factory = sherpa_onnx.OfflineRecognizer.from_whisper
    effective_lang = "" if language.strip().lower() == "auto" else language.strip()
    base_kwargs: dict[str, object] = {
        "encoder": str(encoder),
        "decoder": str(decoder),
        "tokens": str(tokens),
        "language": effective_lang,
        "task": "transcribe",
        "num_threads": num_threads,
        "debug": False,
        "provider": provider,
    }
    ts_kwargs = {
        "enable_token_timestamps": True,
        "enable_segment_timestamps": True,
    }

    supports_ts = False
    try:
        sig = inspect.signature(factory)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        supports_ts = has_var_kw or ("enable_token_timestamps" in params and "enable_segment_timestamps" in params)
    except (TypeError, ValueError):
        supports_ts = True

    if supports_ts:
        try:
            recognizer = factory(**base_kwargs, **ts_kwargs)
            return _SherpaOfflineRecognizerAdapter(recognizer)
        except TypeError:
            pass

    recognizer = factory(**base_kwargs)
    return _SherpaOfflineRecognizerAdapter(recognizer)


def normalize_qwen3_torch_language(language: str) -> str | None:
    """Normalize an ISO / user language string for Transformers `Qwen3ASRProcessor`."""
    cleaned = language.strip()
    if not cleaned:
        return None
    lower = cleaned.lower()
    if lower == "auto":
        return None
    mapped = _QWEN3_TORCH_LANGUAGE_MAP.get(lower)
    if mapped is not None:
        return mapped
    return cleaned.title()


def normalize_whisper_torch_language(language: str) -> str:
    """Normalize a language hint for Transformers Whisper Torch (defaulting empty/`auto`/`ja` to `japanese`)."""
    cleaned = language.strip().lower()
    if not cleaned or cleaned == "auto":
        return "japanese"
    mapped = _WHISPER_TORCH_LANGUAGE_MAP.get(cleaned)
    if mapped is not None:
        return mapped
    return cleaned


def _select_torch_device_and_dtype(torch_mod: Any, device: str) -> tuple[str, Any]:
    cleaned_device = device.strip().lower() if device else "auto"
    if cleaned_device in {"", "auto"}:
        resolved_device = "cuda" if torch_mod.cuda.is_available() else "cpu"
    else:
        resolved_device = cleaned_device

    is_cuda = resolved_device.startswith("cuda")
    bf16_checker = getattr(getattr(torch_mod, "cuda", None), "is_bf16_supported", None)
    if is_cuda and callable(bf16_checker) and bool(bf16_checker()):
        dtype = torch_mod.bfloat16
    elif is_cuda:
        dtype = torch_mod.float16
    else:
        dtype = torch_mod.float32
    return resolved_device, dtype


def _enable_cuda_tf32(torch_mod: Any, resolved_device: str) -> None:
    """Enable TF32 matmul & cuDNN math on CUDA devices (guarded for stubs and CPU)."""
    if not resolved_device.startswith("cuda"):
        return
    backends = getattr(torch_mod, "backends", None)
    cuda_backend = getattr(backends, "cuda", None)
    matmul = getattr(cuda_backend, "matmul", None)
    if matmul is not None and hasattr(matmul, "allow_tf32"):
        try:
            matmul.allow_tf32 = True
        except Exception:
            pass
    cudnn = getattr(backends, "cudnn", None)
    if cudnn is not None and hasattr(cudnn, "allow_tf32"):
        try:
            cudnn.allow_tf32 = True
        except Exception:
            pass


def _is_cuda_oom_error(exc: BaseException, torch_mod: Any | None = None) -> bool:
    """Return True when `exc` represents a PyTorch CUDA out-of-memory error."""
    if torch_mod is not None:
        cuda_mod = getattr(torch_mod, "cuda", None)
        oom_cls = getattr(cuda_mod, "OutOfMemoryError", None)
        if isinstance(oom_cls, type) and issubclass(oom_cls, BaseException) and isinstance(exc, oom_cls):
            return True
        top_oom = getattr(torch_mod, "OutOfMemoryError", None)
        if isinstance(top_oom, type) and issubclass(top_oom, BaseException) and isinstance(exc, top_oom):
            return True
    if type(exc).__name__ == "OutOfMemoryError":
        return True
    if isinstance(exc, RuntimeError):
        msg = str(exc).lower()
        if "out of memory" in msg and "cuda" in msg:
            return True
    return False


def _clear_cuda_cache(torch_mod: Any | None = None) -> None:
    if torch_mod is None:
        return
    cuda_mod = getattr(torch_mod, "cuda", None)
    empty_cache = getattr(cuda_mod, "empty_cache", None)
    if callable(empty_cache):
        try:
            empty_cache()
        except Exception:
            pass


def _run_batch_with_cuda_oom_backoff(
    fn: Callable[[Sequence[Any]], list[Any]],
    items: Sequence[Any],
    *,
    torch_mod: Any | None = None,
) -> list[Any]:
    """Run a batched Torch CUDA call, halving batch size on CUDA OOM down to `B=1`."""
    item_list = list(items)
    if not item_list:
        return []
    try:
        return fn(item_list)
    except BaseException as exc:
        if not _is_cuda_oom_error(exc, torch_mod):
            raise
        _clear_cuda_cache(torch_mod)
        if len(item_list) <= 1:
            raise
        mid = len(item_list) // 2
        left = _run_batch_with_cuda_oom_backoff(fn, item_list[:mid], torch_mod=torch_mod)
        right = _run_batch_with_cuda_oom_backoff(fn, item_list[mid:], torch_mod=torch_mod)
        return left + right


def compute_qwen3_max_new_tokens(max_duration_sec: float) -> int:
    """Compute duration-scaled generation token cap for Qwen3-ASR (`[64, 512]`)."""
    if not math.isfinite(max_duration_sec) or max_duration_sec <= 0.0:
        return 64
    return min(QWEN3_MAX_NEW_TOKENS_CAP, max(64, int(max_duration_sec * 16.0) + 32))


def compute_whisper_max_new_tokens(max_duration_sec: float) -> int:
    """Compute duration-scaled generation token cap for Whisper (`[96, 440]`)."""
    if not math.isfinite(max_duration_sec) or max_duration_sec <= 0.0:
        return 96
    return min(WHISPER_MAX_NEW_TOKENS_CAP, max(96, int(max_duration_sec * 24.0) + 48))


def _resolve_align_language(effective_lang: str | None) -> str | None:
    """Return forced-aligner language (`None` for Japanese/Korean per DEC-026)."""
    lowered = (effective_lang or "").strip().lower()
    if lowered in {"ja", "japanese", "ko", "korean"}:
        return None
    return effective_lang or None


def _has_alignable_words(aligner_processor: Any, text: str, align_lang: str | None) -> bool:
    """Pre-filter transcripts that produce empty word lists so ForcedAligner never hits `max([])`."""
    cleaned = text.strip()
    if not cleaned:
        return False
    splitter = getattr(aligner_processor, "split_words_for_alignment", None)
    if callable(splitter):
        try:
            words = splitter(cleaned, align_lang)
        except TypeError:
            words = splitter(cleaned)
        if not words:
            return False
        if isinstance(words, Sequence) and not isinstance(words, str | bytes):
            return any(bool(str(w).strip()) for w in words)
        return True
    return any(ch.isalnum() for ch in cleaned)


def _parse_aligned_items(items: Any) -> tuple[tuple[str, ...], tuple[float, ...], tuple[float, ...]]:
    tok_list: list[str] = []
    ts_list: list[float] = []
    dur_list: list[float] = []
    if not items:
        return (), (), ()
    for item in items:
        if not isinstance(item, dict):
            continue
        tok_text = str(item.get("text", "")).strip()
        if not tok_text:
            continue
        start_sec = max(0.0, float(item.get("start_time", 0.0)))
        end_sec = max(start_sec, float(item.get("end_time", start_sec)))
        tok_list.append(tok_text)
        ts_list.append(start_sec)
        dur_list.append(max(0.0, end_sec - start_sec))
    return tuple(tok_list), tuple(ts_list), tuple(dur_list)


def _normalize_audio_array(numpy_mod: Any, samples: Any) -> tuple[Any, int]:
    arr = numpy_mod.asarray(samples, dtype=numpy_mod.float32)
    ndim = getattr(arr, "ndim", 1)
    if ndim == 0:
        return arr, 0
    if ndim > 1:
        arr = arr.reshape(-1)
    raw_size = getattr(arr, "size", None)
    total_samples = int(raw_size) if raw_size is not None else len(arr)
    return arr, total_samples


def _resolve_hf_torch_model_dir(model_dir: Path) -> Path:
    """Locate a local Transformers safetensors checkpoint directory (`config.json` + `*.safetensors`)."""
    for directory in _iter_model_dirs(model_dir):
        if (directory / "config.json").is_file() and any(p.is_file() for p in directory.glob("*.safetensors")):
            return directory
    raise FileNotFoundError(
        f"Could not find Transformers safetensors checkpoint (config.json + *.safetensors) inside {model_dir}"
    )


class _Qwen3AsrTorchAdapter:
    """Transformers-native `Qwen3ASRForConditionalGeneration` + optional `Qwen3ASRForTokenClassification` adapter."""

    batching_policy: BatchingPolicy = TORCH_QWEN3_BATCHING_POLICY
    _handles_oom_backoff: bool = True

    def __init__(
        self,
        *,
        torch_mod: Any,
        numpy_mod: Any,
        processor: Any,
        model: Any,
        aligner_processor: Any | None = None,
        aligner_model: Any | None = None,
        language: str = "zh",
        prompt: str = "",
    ) -> None:
        self._torch = torch_mod
        self._np = numpy_mod
        self._processor = processor
        self._model = model
        self._aligner_processor = aligner_processor
        self._aligner_model = aligner_model
        self._language = language
        self._prompt = prompt
        self._use_forced_aligner = aligner_processor is not None and aligner_model is not None

    @property
    def has_aligner(self) -> bool:
        return self._aligner_processor is not None and self._aligner_model is not None

    def configure_job(
        self,
        *,
        language: str | None = None,
        prompt: str | None = None,
        use_forced_aligner: bool | None = None,
    ) -> None:
        """Apply per-job language, prompt, and aligner toggle without reloading weights."""
        if language is not None:
            self._language = language
        if prompt is not None:
            self._prompt = prompt
        if use_forced_aligner is not None:
            self._use_forced_aligner = bool(use_forced_aligner)

    def recognize(self, samples: Any, sample_rate: int = SAMPLE_RATE) -> AsrRecognitionResult:
        del sample_rate  # Upstream ffmpeg pipe always streams 16 kHz mono float32 PCM.
        arr, total_samples = _normalize_audio_array(self._np, samples)
        if total_samples <= 0:
            return AsrRecognitionResult(text="")

        norm_lang = normalize_qwen3_torch_language(self._language)
        prompt_val = self._prompt.strip() or None
        inputs = self._processor.apply_transcription_request(
            audio=arr,
            language=norm_lang,
            prompt=prompt_val,
        )
        inputs = inputs.to(self._model.device, self._model.dtype)

        with self._torch.inference_mode():
            output_ids = self._model.generate(**inputs, max_new_tokens=QWEN3_MAX_NEW_TOKENS_CAP)

        prompt_len = int(inputs["input_ids"].shape[1])
        generated_ids = output_ids[:, prompt_len:]
        decoded_batch = self._processor.decode(generated_ids, return_format="parsed")
        if isinstance(decoded_batch, dict):
            parsed: Any = decoded_batch
        else:
            parsed = decoded_batch[0] if decoded_batch else {}
        if isinstance(parsed, dict):
            text = str(parsed.get("transcription") or parsed.get("text") or "").strip()
            detected_lang = str(parsed.get("language") or norm_lang or "")
        else:
            text = str(parsed or "").strip()
            detected_lang = str(norm_lang or "")

        tokens: tuple[str, ...] = ()
        timestamps: tuple[float, ...] = ()
        durations: tuple[float, ...] = ()

        if (
            self._use_forced_aligner
            and self._aligner_processor is not None
            and self._aligner_model is not None
            and text
        ):
            effective_lang = detected_lang or norm_lang
            # CRITICAL (Red Line #2 / DEC-026): pass language=None for Japanese/Korean so Transformers
            # uses pure-stdlib unicodedata splitting with zero nagisa and zero GPL soynlp!
            align_lang = _resolve_align_language(effective_lang)
            if _has_alignable_words(self._aligner_processor, text, align_lang):
                aligner_inputs, word_lists = self._aligner_processor.prepare_forced_aligner_inputs(
                    audio=arr,
                    transcript=text,
                    language=align_lang,
                )
                if word_lists and all(bool(wl) for wl in word_lists):
                    aligner_inputs = aligner_inputs.to(self._aligner_model.device, self._aligner_model.dtype)
                    with self._torch.inference_mode():
                        logits = self._aligner_model(**aligner_inputs).logits
                    aligned_batch = self._aligner_processor.decode_forced_alignment(
                        logits=logits,
                        input_ids=aligner_inputs["input_ids"],
                        word_lists=word_lists,
                        timestamp_token_id=self._aligner_model.config.timestamp_token_id,
                    )
                    items = aligned_batch[0] if aligned_batch else []
                    tokens, timestamps, durations = _parse_aligned_items(items)

        return AsrRecognitionResult(
            text=text,
            tokens=tokens,
            timestamps=timestamps,
            durations=durations,
            language=detected_lang,
            confidence=None,
        )

    def _recognize_valid_batch(
        self,
        entries: Sequence[tuple[int, Any, int]],
        sample_rate: int,
    ) -> list[AsrRecognitionResult]:
        wavs = [arr for _, arr, _ in entries]
        eff_sr = max(1, int(sample_rate))
        max_dur_sec = max(num_samples / float(eff_sr) for _, _, num_samples in entries)
        max_new_tokens = compute_qwen3_max_new_tokens(max_dur_sec)

        norm_lang = normalize_qwen3_torch_language(self._language)
        prompt_val = self._prompt.strip() or None
        inputs = self._processor.apply_transcription_request(
            audio=wavs,
            language=norm_lang,
            prompt=prompt_val,
        )
        inputs = inputs.to(self._model.device, self._model.dtype)
        prompt_len = int(inputs["input_ids"].shape[1])

        with self._torch.inference_mode():
            output_ids = self._model.generate(
                **inputs,
                max_new_tokens=max_new_tokens,
                do_sample=False,
            )

        generated_ids = output_ids[:, prompt_len:]
        # CRITICAL (transformers 5.26.0): MUST use `processor.decode(..., return_format="parsed")`,
        # NEVER `batch_decode(..., return_format="parsed")` which ignores `return_format` and leaves `<|im_end|>`.
        decoded_batch = self._processor.decode(generated_ids, return_format="parsed")
        if isinstance(decoded_batch, dict):
            parsed_items: list[Any] = [decoded_batch]
        else:
            parsed_items = list(decoded_batch) if decoded_batch else []

        texts: list[str] = []
        detected_langs: list[str] = []
        for idx in range(len(entries)):
            parsed = parsed_items[idx] if idx < len(parsed_items) else {}
            if isinstance(parsed, dict):
                text = str(parsed.get("transcription") or parsed.get("text") or "").strip()
                detected_lang = str(parsed.get("language") or norm_lang or "")
            else:
                text = str(parsed or "").strip()
                detected_lang = str(norm_lang or "")
            texts.append(text)
            detected_langs.append(detected_lang)

        tokens_per_item: list[tuple[str, ...]] = [() for _ in entries]
        timestamps_per_item: list[tuple[float, ...]] = [() for _ in entries]
        durations_per_item: list[tuple[float, ...]] = [() for _ in entries]

        if self._use_forced_aligner and self._aligner_processor is not None and self._aligner_model is not None:
            align_indices: list[int] = []
            align_wavs: list[Any] = []
            align_texts: list[str] = []
            align_langs: list[str | None] = []
            for idx, (_, arr, _) in enumerate(entries):
                text = texts[idx]
                if not text:
                    continue
                effective_lang = detected_langs[idx] or norm_lang
                align_lang = _resolve_align_language(effective_lang)
                if not _has_alignable_words(self._aligner_processor, text, align_lang):
                    continue
                align_indices.append(idx)
                align_wavs.append(arr)
                align_texts.append(text)
                align_langs.append(align_lang)

            if align_indices:
                aligner_inputs, word_lists = self._aligner_processor.prepare_forced_aligner_inputs(
                    audio=align_wavs,
                    transcript=align_texts,
                    language=align_langs,
                )
                if word_lists and all(bool(wl) for wl in word_lists):
                    aligner_inputs = aligner_inputs.to(self._aligner_model.device, self._aligner_model.dtype)
                    with self._torch.inference_mode():
                        logits = self._aligner_model(**aligner_inputs).logits
                    aligned_batch = self._aligner_processor.decode_forced_alignment(
                        logits=logits,
                        input_ids=aligner_inputs["input_ids"],
                        word_lists=word_lists,
                        timestamp_token_id=self._aligner_model.config.timestamp_token_id,
                    )
                    for align_pos, item_idx in enumerate(align_indices):
                        aligned_items = aligned_batch[align_pos] if align_pos < len(aligned_batch) else []
                        toks, tss, durs = _parse_aligned_items(aligned_items)
                        tokens_per_item[item_idx] = toks
                        timestamps_per_item[item_idx] = tss
                        durations_per_item[item_idx] = durs

        return [
            AsrRecognitionResult(
                text=texts[idx],
                tokens=tokens_per_item[idx],
                timestamps=timestamps_per_item[idx],
                durations=durations_per_item[idx],
                language=detected_langs[idx],
                confidence=None,
            )
            for idx in range(len(entries))
        ]

    def recognize_batch(
        self,
        samples_list: Sequence[Any],
        sample_rate: int = SAMPLE_RATE,
    ) -> list[AsrRecognitionResult]:
        if not samples_list:
            return []
        results: list[AsrRecognitionResult] = [AsrRecognitionResult(text="") for _ in samples_list]
        valid_entries: list[tuple[int, Any, int]] = []
        for idx, samples in enumerate(samples_list):
            arr, total_samples = _normalize_audio_array(self._np, samples)
            if total_samples > 0:
                valid_entries.append((idx, arr, total_samples))
        if not valid_entries:
            return results

        batch_results = _run_batch_with_cuda_oom_backoff(
            lambda sub: self._recognize_valid_batch(sub, sample_rate),
            valid_entries,
            torch_mod=self._torch,
        )
        for (orig_idx, _, _), rec in zip(valid_entries, batch_results, strict=True):
            results[orig_idx] = rec
        return results


def _from_pretrained_offline(
    model_cls: Any,
    model_dir: Path | str,
    *,
    optional_keys: Sequence[str] = ("use_kernels", "attn_implementation", "low_cpu_mem_usage"),
    **kwargs: Any,
) -> Any:
    """Load a local Transformers model strictly offline with `use_kernels=False`.

    Transformers 5.x enables Hugging Face `kernels` auto-dispatch by default, which can
    trigger hidden Hub lookups and import `triton` (unavailable on Windows). Always passes
    `use_kernels=False` for real Transformers classes, stripping optional kwargs only when
    a lightweight wrapper or unit-test stub rejects them with `TypeError`.
    """
    call_kwargs: dict[str, Any] = dict(kwargs)
    call_kwargs.setdefault("local_files_only", True)
    call_kwargs.setdefault("use_kernels", False)

    try:
        sig = inspect.signature(model_cls.from_pretrained)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if not has_var_kw:
            call_kwargs = {k: v for k, v in call_kwargs.items() if k in params}
    except (TypeError, ValueError):
        pass

    while True:
        try:
            return model_cls.from_pretrained(str(model_dir), **call_kwargs)
        except TypeError as exc:
            err_msg = str(exc)
            removed = False
            for key in optional_keys:
                if key in call_kwargs and key in err_msg:
                    call_kwargs.pop(key, None)
                    removed = True
                    break
            if not removed:
                raise


def _requires_device_map_kwarg(model_cls: Any) -> bool:
    try:
        sig = inspect.signature(model_cls.from_pretrained)
    except (TypeError, ValueError):
        return False
    param = sig.parameters.get("device_map")
    return param is not None and param.default is inspect.Parameter.empty


def _load_torch_model_offline(
    model_cls: Any,
    model_dir: Path | str,
    *,
    dtype: Any,
    device: str,
    legacy_device_map: bool = False,
) -> Any:
    """Hook-free single-GPU offline loader with SDPA, `.to(device)`, and `.eval()`."""
    if legacy_device_map or _requires_device_map_kwarg(model_cls):
        model = _from_pretrained_offline(
            model_cls,
            model_dir,
            dtype=dtype,
            device_map=device,
            local_files_only=True,
            use_kernels=False,
        )
    else:
        model = _from_pretrained_offline(
            model_cls,
            model_dir,
            dtype=dtype,
            low_cpu_mem_usage=True,
            attn_implementation="sdpa",
            use_kernels=False,
            local_files_only=True,
        )
        to_fn = getattr(model, "to", None)
        if callable(to_fn):
            moved = to_fn(device)
            if moved is not None:
                model = moved

    eval_fn = getattr(model, "eval", None)
    if callable(eval_fn):
        eval_fn()
    return model


def _disable_transformers_progress_bars(transformers_mod: Any) -> None:
    os.environ.setdefault("TQDM_DISABLE", "1")
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    utils_mod = getattr(transformers_mod, "utils", None)
    logging_mod = getattr(utils_mod, "logging", None)
    disable_fn = getattr(logging_mod, "disable_progress_bar", None)
    if callable(disable_fn):
        try:
            disable_fn()
        except Exception:
            pass


def create_qwen3_asr_torch_engine(
    model_dir: Path,
    *,
    aligner_dir: Path | None = None,
    language: str = "zh",
    device: str = "auto",
    prompt: str = "",
) -> AsrEngineAdapter:
    """Create the Transformers-native PyTorch `Qwen3-ASR-*-hf` engine (100% offline, lazy imports)."""
    # Hard offline + no-kernels guard before importing/calling transformers 5.x (prevents
    # hidden Hub fetches and Windows `No module named 'triton'` crashes).
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["USE_KERNELS"] = "0"
    os.environ["TQDM_DISABLE"] = "1"
    os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"

    resolved_model_dir = _resolve_hf_torch_model_dir(model_dir)
    torch = importlib.import_module("torch")
    transformers = importlib.import_module("transformers")
    _disable_transformers_progress_bars(transformers)
    np = importlib.import_module("numpy")

    resolved_device, dtype = _select_torch_device_and_dtype(torch, device)
    _enable_cuda_tf32(torch, resolved_device)

    processor = transformers.AutoProcessor.from_pretrained(str(resolved_model_dir), local_files_only=True)
    model = _load_torch_model_offline(
        transformers.Qwen3ASRForConditionalGeneration,
        resolved_model_dir,
        dtype=dtype,
        device=resolved_device,
    )

    aligner_processor: Any | None = None
    aligner_model: Any | None = None
    if aligner_dir is not None and aligner_dir.exists():
        resolved_aligner_dir = _resolve_hf_torch_model_dir(aligner_dir)
        aligner_processor = transformers.AutoProcessor.from_pretrained(
            str(resolved_aligner_dir),
            local_files_only=True,
        )
        aligner_model = _load_torch_model_offline(
            transformers.Qwen3ASRForTokenClassification,
            resolved_aligner_dir,
            dtype=dtype,
            device=resolved_device,
        )

    return _Qwen3AsrTorchAdapter(
        torch_mod=torch,
        numpy_mod=np,
        processor=processor,
        model=model,
        aligner_processor=aligner_processor,
        aligner_model=aligner_model,
        language=language,
        prompt=prompt,
    )


class _WhisperTorchAdapter:
    """Transformers-native Whisper PyTorch adapter (`litagin/anime-whisper` & compatible checkpoints).

    Anti-hallucination hard invariant (DEC-027 / Issue #55):
    MUST NEVER pass `initial_prompt` or `prompt_ids` into `model.generate(...)`, and feeds raw
    16 kHz float32 numpy PCM directly into `AutoProcessor` (zero `librosa` / `soundfile`).
    """

    batching_policy: BatchingPolicy = TORCH_WHISPER_BATCHING_POLICY
    _handles_oom_backoff: bool = True

    def __init__(
        self,
        *,
        torch_mod: Any,
        numpy_mod: Any,
        processor: Any,
        model: Any,
        language: str = "ja",
    ) -> None:
        self._torch = torch_mod
        self._np = numpy_mod
        self._processor = processor
        self._model = model
        self._language = language

    @property
    def has_aligner(self) -> bool:
        return False

    def configure_job(
        self,
        *,
        language: str | None = None,
        prompt: str | None = None,
        use_forced_aligner: bool | None = None,
    ) -> None:
        """Apply per-job language without reloading weights (strictly ignores `prompt` per DEC-027)."""
        del prompt, use_forced_aligner
        if language is not None:
            self._language = language

    def recognize(self, samples: Any, sample_rate: int = SAMPLE_RATE) -> AsrRecognitionResult:
        arr, total_samples = _normalize_audio_array(self._np, samples)
        if total_samples <= 0:
            return AsrRecognitionResult(text="")

        eff_sample_rate = max(1, int(sample_rate))
        max_chunk_samples = WHISPER_MAX_CHUNK_SECONDS * eff_sample_rate
        if total_samples <= max_chunk_samples:
            chunks: list[Any] = [arr]
        else:
            chunks = [arr[offset : offset + max_chunk_samples] for offset in range(0, total_samples, max_chunk_samples)]

        resolved_lang = normalize_whisper_torch_language(self._language)
        decoded_parts: list[str] = []

        for chunk in chunks:
            try:
                inputs = self._processor(
                    chunk,
                    sampling_rate=eff_sample_rate,
                    return_tensors="pt",
                    return_attention_mask=True,
                )
            except TypeError as exc:
                if "return_attention_mask" not in str(exc):
                    raise
                inputs = self._processor(
                    chunk,
                    sampling_rate=eff_sample_rate,
                    return_tensors="pt",
                )

            input_features = inputs["input_features"]
            to_fn = getattr(input_features, "to", None)
            if callable(to_fn):
                input_features = to_fn(self._model.device, self._model.dtype)

            generate_kwargs: dict[str, Any] = {
                "language": resolved_lang,
                "task": "transcribe",
                "no_repeat_ngram_size": 0,
                "repetition_penalty": 1.0,
            }
            get_fn = getattr(inputs, "get", None)
            attention_mask = get_fn("attention_mask") if callable(get_fn) else None
            if attention_mask is not None:
                mask_to = getattr(attention_mask, "to", None)
                if callable(mask_to):
                    attention_mask = mask_to(self._model.device)
                generate_kwargs["attention_mask"] = attention_mask

            with self._torch.inference_mode():
                predicted_ids = self._model.generate(input_features, **generate_kwargs)

            decoded_batch = self._processor.batch_decode(predicted_ids, skip_special_tokens=True)
            chunk_text = str(decoded_batch[0]).strip() if decoded_batch else ""
            if chunk_text:
                decoded_parts.append(chunk_text)

        return AsrRecognitionResult(
            text=" ".join(decoded_parts),
            language=resolved_lang,
            confidence=None,
        )

    def _decode_chunk_subbatch(
        self,
        subbatch: Sequence[tuple[int, Any, int]],
        *,
        eff_sample_rate: int,
        resolved_lang: str,
    ) -> list[str]:
        chunk_wavs = [chunk for _, chunk, _ in subbatch]
        max_dur_sec = max(num_samples / float(eff_sample_rate) for _, _, num_samples in subbatch)
        max_new_tokens = compute_whisper_max_new_tokens(max_dur_sec)

        try:
            inputs = self._processor(
                chunk_wavs,
                sampling_rate=eff_sample_rate,
                return_tensors="pt",
                return_attention_mask=True,
            )
        except TypeError as exc:
            if "return_attention_mask" not in str(exc):
                raise
            inputs = self._processor(
                chunk_wavs,
                sampling_rate=eff_sample_rate,
                return_tensors="pt",
            )

        input_features = inputs["input_features"]
        to_fn = getattr(input_features, "to", None)
        if callable(to_fn):
            input_features = to_fn(self._model.device, self._model.dtype)

        # STRICT DEC-027 invariant: NEVER pass `initial_prompt` or `prompt_ids`.
        generate_kwargs: dict[str, Any] = {
            "language": resolved_lang,
            "task": "transcribe",
            "do_sample": False,
            "num_beams": 1,
            "max_new_tokens": max_new_tokens,
            "no_repeat_ngram_size": 0,
            "repetition_penalty": 1.0,
        }
        get_fn = getattr(inputs, "get", None)
        attention_mask = get_fn("attention_mask") if callable(get_fn) else None
        if attention_mask is not None:
            mask_to = getattr(attention_mask, "to", None)
            if callable(mask_to):
                attention_mask = mask_to(self._model.device)
            generate_kwargs["attention_mask"] = attention_mask

        with self._torch.inference_mode():
            predicted_ids = self._model.generate(input_features, **generate_kwargs)

        decoded_batch = self._processor.batch_decode(predicted_ids, skip_special_tokens=True)
        return [str(decoded_batch[i]).strip() if i < len(decoded_batch) else "" for i in range(len(subbatch))]

    def recognize_batch(
        self,
        samples_list: Sequence[Any],
        sample_rate: int = SAMPLE_RATE,
    ) -> list[AsrRecognitionResult]:
        if not samples_list:
            return []

        eff_sample_rate = max(1, int(sample_rate))
        max_chunk_samples = WHISPER_MAX_CHUNK_SECONDS * eff_sample_rate
        resolved_lang = normalize_whisper_torch_language(self._language)

        flattened_chunks: list[tuple[int, Any, int]] = []
        non_empty_indices: set[int] = set()
        for idx, samples in enumerate(samples_list):
            arr, total_samples = _normalize_audio_array(self._np, samples)
            if total_samples <= 0:
                continue
            non_empty_indices.add(idx)
            if total_samples <= max_chunk_samples:
                flattened_chunks.append((idx, arr, total_samples))
            else:
                for offset in range(0, total_samples, max_chunk_samples):
                    end = min(total_samples, offset + max_chunk_samples)
                    flattened_chunks.append((idx, arr[offset:end], end - offset))

        if not flattened_chunks:
            return [AsrRecognitionResult(text="") for _ in samples_list]

        parts_by_idx: list[list[str]] = [[] for _ in samples_list]
        subbatch_limit = max(1, self.batching_policy.max_batch_size)
        for start in range(0, len(flattened_chunks), subbatch_limit):
            subbatch = flattened_chunks[start : start + subbatch_limit]
            decoded_texts = _run_batch_with_cuda_oom_backoff(
                lambda sub: self._decode_chunk_subbatch(
                    sub,
                    eff_sample_rate=eff_sample_rate,
                    resolved_lang=resolved_lang,
                ),
                subbatch,
                torch_mod=self._torch,
            )
            for (orig_idx, _, _), text in zip(subbatch, decoded_texts, strict=True):
                if text:
                    parts_by_idx[orig_idx].append(text)

        return [
            AsrRecognitionResult(
                text=" ".join(parts_by_idx[idx]),
                language=resolved_lang if idx in non_empty_indices else "",
                confidence=None,
            )
            for idx in range(len(samples_list))
        ]


def create_whisper_torch_engine(
    model_dir: Path,
    *,
    language: str = "ja",
    device: str = "auto",
) -> AsrEngineAdapter:
    """Create the Transformers-native PyTorch Whisper engine (`anime-whisper`, 100% offline, lazy imports)."""
    # Hard offline + no-kernels guard before importing/calling transformers 5.x (prevents
    # hidden Hub fetches and Windows `No module named 'triton'` crashes).
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["USE_KERNELS"] = "0"
    os.environ["TQDM_DISABLE"] = "1"
    os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"

    resolved_model_dir = _resolve_hf_torch_model_dir(model_dir)
    torch = importlib.import_module("torch")
    transformers = importlib.import_module("transformers")
    _disable_transformers_progress_bars(transformers)
    np = importlib.import_module("numpy")

    resolved_device, dtype = _select_torch_device_and_dtype(torch, device)
    _enable_cuda_tf32(torch, resolved_device)

    processor = transformers.AutoProcessor.from_pretrained(str(resolved_model_dir), local_files_only=True)
    whisper_cls = getattr(transformers, "WhisperForConditionalGeneration", None)
    if whisper_cls is not None:
        model = _load_torch_model_offline(
            whisper_cls,
            resolved_model_dir,
            dtype=dtype,
            device=resolved_device,
        )
    else:
        model = _load_torch_model_offline(
            transformers.AutoModelForSpeechSeq2Seq,
            resolved_model_dir,
            dtype=dtype,
            device=resolved_device,
            legacy_device_map=True,
        )

    # Clear legacy `forced_decoder_ids` so explicit `language=` / `task="transcribe"` never conflicts.
    gen_cfg = getattr(model, "generation_config", None)
    if gen_cfg is not None and getattr(gen_cfg, "forced_decoder_ids", None) is not None:
        gen_cfg.forced_decoder_ids = None
    model_cfg = getattr(model, "config", None)
    if model_cfg is not None and getattr(model_cfg, "forced_decoder_ids", None) is not None:
        model_cfg.forced_decoder_ids = None

    return _WhisperTorchAdapter(
        torch_mod=torch,
        numpy_mod=np,
        processor=processor,
        model=model,
        language=language,
    )


def create_asr_engine(
    engine_kind: str,
    *,
    model_dir: Path,
    language: str = "zh",
    num_threads: int = 4,
    provider: str = "cpu",
    aligner_dir: Path | None = None,
    device: str = "auto",
    prompt: str = "",
) -> AsrEngineAdapter:
    """Dispatch `AsrEngineKind` (and safe aliases) to its offline ASR adapter."""
    normalized = engine_kind.strip().lower().replace("-", "_")
    if normalized in {"sensevoice", "sense_voice"}:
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
    if normalized in {"firered_asr2_ctc", "firered", "firered_ctc"}:
        return create_firered_asr2_ctc_engine(
            model_dir,
            num_threads=num_threads,
            provider=provider,
        )
    if normalized in {"firered_asr2_aed", "firered_aed"}:
        return create_firered_asr2_aed_engine(
            model_dir,
            num_threads=num_threads,
            provider=provider,
        )
    if normalized == "funasr_nano":
        return create_funasr_nano_engine(
            model_dir,
            language=language,
            num_threads=num_threads,
            provider=provider,
            itn=True,
        )
    if normalized == "qwen3_asr":
        return create_qwen3_asr_engine(
            model_dir,
            num_threads=num_threads,
            provider=provider,
        )
    if normalized == "qwen3_asr_torch":
        return create_qwen3_asr_torch_engine(
            model_dir,
            aligner_dir=aligner_dir,
            language=language,
            device=device,
            prompt=prompt,
        )
    if normalized == "whisper":
        return create_whisper_engine(
            model_dir,
            language=language,
            num_threads=num_threads,
            provider=provider,
        )
    if normalized == "whisper_torch":
        # Intentionally never pass `prompt` into Whisper Torch (`anime-whisper` hallucination guard).
        return create_whisper_torch_engine(
            model_dir,
            language=language,
            device=device,
        )
    if normalized == "transducer":
        return create_transducer_engine(
            model_dir,
            num_threads=num_threads,
            provider=provider,
        )
    if normalized == "cohere_transcribe":
        return create_cohere_transcribe_engine(
            model_dir,
            language=language,
            num_threads=num_threads,
            provider=provider,
            use_punct=True,
            use_itn=True,
        )
    raise ValueError(f"Unsupported ASR engine kind: {engine_kind!r}")


@dataclass(frozen=True, slots=True)
class _QueuedSpeechSegment:
    seq: int
    segment: VadSpeechSegment
    processed_samples: int


@dataclass(frozen=True, slots=True)
class _QueuedProgress:
    processed_samples: int


@dataclass(frozen=True, slots=True)
class _ProducerDone:
    processed_samples: int


@dataclass(frozen=True, slots=True)
class _ProducerError:
    exc: BaseException


_ProducerQueueItem = _QueuedSpeechSegment | _QueuedProgress | _ProducerDone | _ProducerError


def _resolve_batching_policy(engine: Any, override: BatchingPolicy | None) -> BatchingPolicy:
    if override is not None:
        return override
    policy = getattr(engine, "batching_policy", None)
    if isinstance(policy, BatchingPolicy):
        return policy
    return DEFAULT_BATCHING_POLICY


def pack_duration_sorted_batches(
    items: Sequence[_QueuedSpeechSegment],
    *,
    max_batch_size: int,
    max_batch_audio_sec: float,
    sample_rate: int = SAMPLE_RATE,
) -> list[list[_QueuedSpeechSegment]]:
    """Sort window items by duration ascending and pack micro-batches bounded by size & padded audio duration."""
    if not items:
        return []
    eff_max_batch = max(1, int(max_batch_size))
    eff_max_audio = max(0.0, float(max_batch_audio_sec))
    eff_sr = max(1, int(sample_rate))

    sorted_items = sorted(items, key=lambda item: (len(item.segment.samples), item.seq))
    batches: list[list[_QueuedSpeechSegment]] = []
    current: list[_QueuedSpeechSegment] = []

    for item in sorted_items:
        item_dur_sec = len(item.segment.samples) / float(eff_sr)
        if current:
            next_count = len(current) + 1
            # Items are sorted ascending, so `item_dur_sec` is the batch max duration (padded encoder/KV footprint).
            projected_padded_sec = next_count * item_dur_sec
            if next_count > eff_max_batch or (eff_max_audio > 0.0 and projected_padded_sec > eff_max_audio):
                batches.append(current)
                current = []
        current.append(item)

    if current:
        batches.append(current)
    return batches


def _reset_vad_driver(vad_driver: Any) -> None:
    reset_fn = getattr(vad_driver, "reset", None)
    if callable(reset_fn):
        reset_fn()


def _open_pcm_stream(
    ffmpeg_path: Path | str,
    media_path: Path | str,
    *,
    chunk_samples: int = PCM_STREAM_CHUNK_SAMPLES,
    on_duration_ms: Callable[[int], None] | None = None,
    stop_event: threading.Event | None = None,
) -> Iterable[Any]:
    try:
        return iter_ffmpeg_f32le_chunks(
            ffmpeg_path,
            media_path,
            chunk_samples=chunk_samples,
            on_duration_ms=on_duration_ms,
            stop_event=stop_event,
        )
    except TypeError as exc:
        if "stop_event" not in str(exc):
            raise
        return iter_ffmpeg_f32le_chunks(
            ffmpeg_path,
            media_path,
            chunk_samples=chunk_samples,
            on_duration_ms=on_duration_ms,
        )


def stream_vad_and_asr(
    *,
    pcm_chunks: Iterable[Any],
    vad_driver: VadDriverProtocol,
    engine: AsrEngineAdapter,
    emit: Callable[[dict[str, object]], None],
    total_ms: int = 0,
    total_ms_getter: Callable[[], int] | None = None,
    sample_rate: int = SAMPLE_RATE,
    progress_step_ms: int = 5000,
    heartbeat_interval_sec: float = 2.0,
    batching_policy: BatchingPolicy | None = None,
    producer_queue_size: int = DEFAULT_PRODUCER_QUEUE_SIZE,
    stop_event: threading.Event | None = None,
) -> tuple[int, int]:
    """Run overlapped producer (PCM + VAD) and duration-sorted micro-batched ASR consumer.

    Emits NDJSON events in strict chronological order (`segment_index = 0, 1, 2, ...`).
    Returns `(segment_count, duration_ms)`.
    """
    policy = _resolve_batching_policy(engine, batching_policy)
    eff_sample_rate = max(1, int(sample_rate))
    eff_queue_size = max(4, int(producer_queue_size))
    seg_queue: queue.Queue[_ProducerQueueItem] = queue.Queue(maxsize=eff_queue_size)
    cancel_event = stop_event if stop_event is not None else threading.Event()
    latest_processed_samples = [0]

    def _put_item(item: _ProducerQueueItem) -> bool:
        while not cancel_event.is_set():
            try:
                seg_queue.put(item, timeout=0.1)
                return True
            except queue.Full:
                continue
        return False

    def _producer() -> None:
        producer_samples = 0
        next_seq = 0
        last_producer_progress_ms = 0
        pcm_iter = iter(pcm_chunks)
        try:
            for chunk in pcm_iter:
                if cancel_event.is_set():
                    return
                chunk_len = len(chunk)
                if chunk_len <= 0:
                    continue
                vad_driver.accept_waveform(chunk)
                producer_samples += chunk_len
                latest_processed_samples[0] = producer_samples

                for speech_seg in vad_driver.pop_segments():
                    if len(speech_seg.samples) <= 0:
                        continue
                    if not _put_item(
                        _QueuedSpeechSegment(
                            seq=next_seq,
                            segment=speech_seg,
                            processed_samples=producer_samples,
                        )
                    ):
                        return
                    next_seq += 1

                if progress_step_ms > 0:
                    cur_ms = int(round((producer_samples / float(eff_sample_rate)) * 1000.0))
                    if cur_ms - last_producer_progress_ms >= progress_step_ms:
                        last_producer_progress_ms = cur_ms
                        if not _put_item(_QueuedProgress(processed_samples=producer_samples)):
                            return

            if cancel_event.is_set():
                return

            vad_driver.flush()
            for speech_seg in vad_driver.pop_segments():
                if len(speech_seg.samples) <= 0:
                    continue
                if not _put_item(
                    _QueuedSpeechSegment(
                        seq=next_seq,
                        segment=speech_seg,
                        processed_samples=producer_samples,
                    )
                ):
                    return
                next_seq += 1

            _put_item(_ProducerDone(processed_samples=producer_samples))
        except BaseException as exc:
            if not cancel_event.is_set():
                _put_item(_ProducerError(exc=exc))
        finally:
            close_fn = getattr(pcm_iter, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    producer_thread = threading.Thread(target=_producer, name="wield-asr-vad-producer", daemon=True)
    producer_thread.start()

    segment_index = 0
    last_progress_ms = 0
    last_emit_mono = time.monotonic()

    def _effective_total_ms() -> int:
        dynamic = 0
        if total_ms_getter is not None:
            try:
                dynamic = max(0, int(total_ms_getter()))
            except Exception:
                dynamic = 0
        return max(total_ms, dynamic)

    def _compute_ratio(processed_ms: int, eff_total: int) -> float:
        if eff_total <= 0:
            return 0.0
        return round(min(1.0, max(0.0, processed_ms / float(eff_total))), 4)

    def _emit_progress(processed_ms: int) -> None:
        nonlocal last_progress_ms, last_emit_mono
        eff_total = _effective_total_ms()
        last_progress_ms = max(last_progress_ms, processed_ms)
        last_emit_mono = time.monotonic()
        emit(
            {
                "type": "progress",
                "processed_ms": processed_ms,
                "total_ms": eff_total,
                "progress_ratio": _compute_ratio(processed_ms, eff_total),
            }
        )

    def _maybe_emit_heartbeat() -> None:
        nonlocal last_emit_mono
        if heartbeat_interval_sec <= 0.0:
            return
        if (time.monotonic() - last_emit_mono) < heartbeat_interval_sec:
            return
        last_emit_mono = time.monotonic()
        emit({"type": "heartbeat"})

    recognize_batch_raw: Any = getattr(engine, "recognize_batch", None)
    batch_fn: Any = recognize_batch_raw if callable(recognize_batch_raw) else None
    engine_handles_oom = bool(getattr(engine, "_handles_oom_backoff", False))
    engine_torch_mod = getattr(engine, "_torch", None)

    def _recognize_window(window_items: Sequence[_QueuedSpeechSegment]) -> dict[int, AsrRecognitionResult]:
        results_by_seq: dict[int, AsrRecognitionResult] = {}
        if batch_fn is not None:
            batches = pack_duration_sorted_batches(
                window_items,
                max_batch_size=policy.max_batch_size,
                max_batch_audio_sec=policy.max_batch_audio_sec,
                sample_rate=eff_sample_rate,
            )
            for batch in batches:
                batch_samples = [item.segment.samples for item in batch]
                if engine_handles_oom:
                    batch_results: list[AsrRecognitionResult] = list(batch_fn(batch_samples, eff_sample_rate))
                else:
                    batch_results = _run_batch_with_cuda_oom_backoff(
                        lambda sub: list(batch_fn(sub, eff_sample_rate)),
                        batch_samples,
                        torch_mod=engine_torch_mod,
                    )
                for item, rec in zip(batch, batch_results, strict=True):
                    results_by_seq[item.seq] = rec
                _maybe_emit_heartbeat()
        else:
            for item in window_items:
                results_by_seq[item.seq] = engine.recognize(item.segment.samples, eff_sample_rate)
                _maybe_emit_heartbeat()
        return results_by_seq

    def _flush_window(window_items: list[_QueuedSpeechSegment]) -> None:
        nonlocal segment_index, last_progress_ms, last_emit_mono
        if not window_items:
            return
        results_by_seq = _recognize_window(window_items)
        # Re-sort back into strict original chronological order before emitting!
        for item in sorted(window_items, key=lambda it: it.seq):
            rec = results_by_seq[item.seq]
            seg_len = len(item.segment.samples)
            mapped = map_segment_to_timeline(
                segment_index=segment_index,
                seg_start_sample=item.segment.start_sample,
                seg_num_samples=seg_len,
                result=rec,
                sample_rate=eff_sample_rate,
            )
            eff_total = _effective_total_ms()
            if mapped is None:
                cur_ms = int(round((item.processed_samples / float(eff_sample_rate)) * 1000.0))
                if heartbeat_interval_sec > 0.0 and (time.monotonic() - last_emit_mono) >= heartbeat_interval_sec:
                    if cur_ms > last_progress_ms:
                        _emit_progress(cur_ms)
                    else:
                        last_emit_mono = time.monotonic()
                        emit({"type": "heartbeat"})
                continue
            seg_end_ms = int(str(mapped["end_ms"]))
            processed_ms = max(seg_end_ms, int(round((item.processed_samples / float(eff_sample_rate)) * 1000.0)))
            last_progress_ms = max(last_progress_ms, processed_ms)
            last_emit_mono = time.monotonic()
            emit(
                {
                    "type": "segment",
                    "segment": mapped,
                    "processed_ms": processed_ms,
                    "total_ms": eff_total,
                    "progress_ratio": _compute_ratio(processed_ms, eff_total),
                }
            )
            segment_index += 1

    producer_eof = False
    producer_final_samples = 0
    first_window_flushed = False
    window: list[_QueuedSpeechSegment] = []
    window_start_mono: float | None = None
    pending_progress_samples = 0

    try:
        while not producer_eof or window:
            target_window = (
                max(1, policy.first_window_size) if not first_window_flushed else max(1, policy.lookahead_window_size)
            )
            while not producer_eof and len(window) < target_window:
                if window and window_start_mono is not None:
                    remaining_fill = policy.window_fill_deadline_sec - (time.monotonic() - window_start_mono)
                    if remaining_fill <= 0.0:
                        break
                    wait_timeout = min(remaining_fill, 0.25)
                else:
                    wait_timeout = min(0.25, heartbeat_interval_sec) if heartbeat_interval_sec > 0.0 else 0.25

                try:
                    item = seg_queue.get(timeout=max(0.005, wait_timeout))
                except queue.Empty:
                    _maybe_emit_heartbeat()
                    if (
                        window
                        and window_start_mono is not None
                        and (time.monotonic() - window_start_mono) >= policy.window_fill_deadline_sec
                    ):
                        break
                    continue

                if isinstance(item, _ProducerError):
                    raise item.exc
                if isinstance(item, _ProducerDone):
                    producer_eof = True
                    producer_final_samples = item.processed_samples
                    break
                if isinstance(item, _QueuedProgress):
                    if not window:
                        prog_ms = int(round((item.processed_samples / float(eff_sample_rate)) * 1000.0))
                        if prog_ms > last_progress_ms:
                            _emit_progress(prog_ms)
                    else:
                        pending_progress_samples = max(pending_progress_samples, item.processed_samples)
                    continue

                if not window:
                    window_start_mono = time.monotonic()
                window.append(item)

            if window:
                _flush_window(window)
                first_window_flushed = True
                window.clear()
                window_start_mono = None

            if pending_progress_samples > 0:
                prog_ms = int(round((pending_progress_samples / float(eff_sample_rate)) * 1000.0))
                pending_progress_samples = 0
                if prog_ms > last_progress_ms:
                    _emit_progress(prog_ms)

        final_samples = max(producer_final_samples, latest_processed_samples[0])
        duration_ms = max(_effective_total_ms(), int(round((final_samples / float(eff_sample_rate)) * 1000.0)))
        emit(
            {
                "type": "done",
                "segment_count": segment_index,
                "duration_ms": duration_ms,
            }
        )
        return segment_index, duration_ms
    finally:
        cancel_event.set()
        while True:
            try:
                seg_queue.get_nowait()
            except queue.Empty:
                break
        producer_thread.join(timeout=5.0)


def _emit_ndjson_stdout(payload: dict[str, object]) -> None:
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def parse_worker_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Wield isolated Mandarin ASR worker (NDJSON stdout)")
    parser.add_argument(
        "--media",
        type=Path,
        default=None,
        help="Local audio/video file path (required unless --daemon)",
    )
    parser.add_argument(
        "--ffmpeg",
        type=Path,
        default=None,
        help="Path to standalone ffmpeg executable (required unless --daemon)",
    )
    parser.add_argument("--model-dir", type=Path, required=True, help="ASR model directory")
    parser.add_argument("--vad-model", type=Path, default=None, help="Silero VAD ONNX file or directory")
    parser.add_argument("--engine", type=str, default="sensevoice", choices=SUPPORTED_ASR_ENGINES)
    parser.add_argument("--model-id", type=str, default="")
    parser.add_argument("--language", type=str, default="zh")
    parser.add_argument("--provider", type=str, default="cpu")
    parser.add_argument("--device", type=str, default="auto", help="Compute device for PyTorch ASR engines")
    parser.add_argument(
        "--aligner-dir",
        type=Path,
        default=None,
        help="Optional Transformers forced aligner model directory (Qwen3-ForcedAligner)",
    )
    parser.add_argument("--prompt", type=str, default="", help="Optional context prompt for LLM-based ASR engines")
    parser.add_argument("--num-threads", type=int, default=4)
    parser.add_argument("--total-ms", type=int, default=0)
    parser.add_argument("--no-vad", action="store_true", help="Disable Silero VAD and use fixed windows")
    parser.add_argument(
        "--daemon",
        action="store_true",
        help="Run persistent NDJSON stdin/stdout worker loop for warm slot reuse",
    )
    parsed = parser.parse_args(list(argv) if argv is not None else None)
    if not parsed.daemon:
        if parsed.media is None:
            parser.error("the following arguments are required: --media")
        if parsed.ffmpeg is None:
            parser.error("the following arguments are required: --ffmpeg")
    return parsed


def _parse_nonneg_int(raw: object, *, field_name: str, default: int = 0) -> int:
    if raw is None:
        return default
    if isinstance(raw, bool):
        raise ValueError(f"Invalid {field_name}: boolean not allowed")
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, float):
        if not math.isfinite(raw):
            raise ValueError(f"Invalid {field_name}: non-finite number")
        val = int(round(raw))
    elif isinstance(raw, str):
        val = int(raw.strip())
    else:
        raise ValueError(f"Invalid {field_name}: unsupported type {type(raw).__name__}")
    if val < 0:
        raise ValueError(f"Invalid {field_name}: must be >= 0")
    return val


def _run_daemon_loop(args: argparse.Namespace) -> int:
    """Execute persistent NDJSON stdin/stdout daemon loop (Contract 1)."""
    try:
        _emit_ndjson_stdout(
            {
                "type": "progress",
                "processed_ms": 0,
                "total_ms": 0,
                "progress_ratio": 0.0,
                "status": "loading_model",
            }
        )
        engine = create_asr_engine(
            args.engine,
            model_dir=args.model_dir,
            language=args.language,
            num_threads=max(1, int(args.num_threads)),
            provider=args.provider,
            aligner_dir=args.aligner_dir,
            device=args.device,
            prompt=args.prompt,
        )
        silero_vad: VadDriverProtocol | None = None
        if not args.no_vad:
            if args.vad_model is None:
                raise ValueError("--vad-model is required when VAD is enabled")
            silero_vad = SherpaSileroVadDriver(args.vad_model)
        passthrough_vad = FixedWindowPassthroughVad()
        has_aligner = bool(getattr(engine, "has_aligner", False))

        _emit_ndjson_stdout(
            {
                "type": "worker_ready",
                "protocol_version": DAEMON_PROTOCOL_VERSION,
                "pid": os.getpid(),
                "engine": args.engine,
                "model_id": args.model_id,
                "has_aligner": has_aligner,
            }
        )
    except Exception as exc:
        _emit_ndjson_stdout({"type": "error", "message": str(exc), "fatal": True})
        return 1

    while True:
        raw_line = sys.stdin.readline(MAX_DAEMON_STDIN_LINE_BYTES + 1)
        if raw_line == "":
            return 0
        if (
            len(raw_line) > MAX_DAEMON_STDIN_LINE_BYTES
            or len(raw_line.encode("utf-8", errors="replace")) > MAX_DAEMON_STDIN_LINE_BYTES
        ):
            _emit_ndjson_stdout(
                {
                    "type": "error",
                    "message": f"Daemon command line exceeded {MAX_DAEMON_STDIN_LINE_BYTES} bytes",
                    "fatal": True,
                }
            )
            return 1

        stripped = raw_line.strip()
        if not stripped:
            continue

        try:
            cmd = json.loads(stripped)
        except json.JSONDecodeError as exc:
            _emit_ndjson_stdout(
                {
                    "type": "error",
                    "message": f"Invalid JSON daemon command: {exc}",
                    "fatal": True,
                }
            )
            return 1

        if not isinstance(cmd, dict):
            _emit_ndjson_stdout(
                {
                    "type": "error",
                    "message": f"Invalid daemon command: expected JSON object, got {type(cmd).__name__}",
                    "fatal": True,
                }
            )
            return 1

        cmd_type = str(cmd.get("type", "")).strip()
        if cmd_type == "ping":
            ping_id = cmd.get("id", "")
            _emit_ndjson_stdout({"type": "pong", "id": "" if ping_id is None else str(ping_id)})
            continue

        if cmd_type == "shutdown":
            _emit_ndjson_stdout({"type": "shutdown_ack"})
            return 0

        if cmd_type != "transcribe":
            _emit_ndjson_stdout(
                {
                    "type": "error",
                    "message": f"Unknown daemon command type: {cmd_type!r}",
                    "fatal": True,
                }
            )
            return 1

        raw_job_id = cmd.get("job_id")
        job_id = str(raw_job_id).strip() if isinstance(raw_job_id, str) else ""
        if not job_id:
            _emit_ndjson_stdout(
                {
                    "type": "error",
                    "job_id": "",
                    "message": "Missing or invalid 'job_id' in transcribe request",
                    "fatal": False,
                }
            )
            continue

        def _emit_job(payload: dict[str, object], _job_id: str = job_id) -> None:
            tagged = dict(payload)
            tagged["job_id"] = _job_id
            _emit_ndjson_stdout(tagged)

        try:
            raw_media = cmd.get("media_path")
            if not isinstance(raw_media, str) or not raw_media.strip():
                raise ValueError("Missing or invalid 'media_path' in transcribe request")
            media_path = Path(raw_media.strip())
            if not media_path.is_file():
                raise FileNotFoundError(f"Media file not found: {media_path}")

            raw_ffmpeg = cmd.get("ffmpeg")
            if isinstance(raw_ffmpeg, str) and raw_ffmpeg.strip():
                ffmpeg_path = Path(raw_ffmpeg.strip())
            elif args.ffmpeg is not None:
                ffmpeg_path = args.ffmpeg
            else:
                raise ValueError("Missing 'ffmpeg' path in transcribe request")
            if not ffmpeg_path.is_file():
                raise FileNotFoundError(f"FFmpeg executable not found: {ffmpeg_path}")

            job_total_ms = _parse_nonneg_int(cmd.get("total_ms"), field_name="total_ms", default=0)
            raw_lang = cmd.get("language")
            job_language = str(raw_lang) if isinstance(raw_lang, str) else args.language
            raw_prompt = cmd.get("prompt")
            job_prompt = str(raw_prompt) if isinstance(raw_prompt, str) else ""
            raw_vad_enabled = cmd.get("vad_enabled")
            if raw_vad_enabled is not None and not isinstance(raw_vad_enabled, bool):
                raise ValueError("Invalid 'vad_enabled': expected boolean")
            job_vad_enabled = raw_vad_enabled if isinstance(raw_vad_enabled, bool) else (not args.no_vad)
            raw_use_aligner = cmd.get("use_forced_aligner")
            if raw_use_aligner is not None and not isinstance(raw_use_aligner, bool):
                raise ValueError("Invalid 'use_forced_aligner': expected boolean")
            job_use_aligner = raw_use_aligner if isinstance(raw_use_aligner, bool) else has_aligner

            active_vad: VadDriverProtocol
            if job_vad_enabled:
                if silero_vad is None:
                    if args.vad_model is None:
                        raise ValueError("VAD requested for transcribe job but worker has no --vad-model")
                    silero_vad = SherpaSileroVadDriver(args.vad_model)
                _reset_vad_driver(silero_vad)
                active_vad = silero_vad
            else:
                passthrough_vad.reset()
                active_vad = passthrough_vad
        except (FileNotFoundError, ValueError) as exc:
            _emit_job({"type": "error", "message": str(exc), "fatal": False})
            continue

        job_stop_event = threading.Event()
        try:
            configure_fn = getattr(engine, "configure_job", None)
            if callable(configure_fn):
                configure_fn(
                    language=job_language,
                    prompt=job_prompt,
                    use_forced_aligner=job_use_aligner,
                )

            if job_total_ms <= 0:
                job_total_ms = probe_media_duration_ms(ffmpeg_path, media_path)
            total_ms_holder = [job_total_ms]

            _emit_job(
                {
                    "type": "ready",
                    "pid": os.getpid(),
                    "engine": args.engine,
                    "model_id": args.model_id,
                    "total_ms": total_ms_holder[0],
                }
            )

            def _on_ffmpeg_duration(dur_ms: int, _holder: list[int] = total_ms_holder) -> None:
                if dur_ms > _holder[0]:
                    _holder[0] = dur_ms

            pcm_iter = _open_pcm_stream(
                ffmpeg_path,
                media_path,
                chunk_samples=PCM_STREAM_CHUNK_SAMPLES,
                on_duration_ms=_on_ffmpeg_duration,
                stop_event=job_stop_event,
            )
            stream_vad_and_asr(
                pcm_chunks=pcm_iter,
                vad_driver=active_vad,
                engine=engine,
                emit=_emit_job,
                total_ms=total_ms_holder[0],
                total_ms_getter=lambda _holder=total_ms_holder: _holder[0],
                stop_event=job_stop_event,
            )
        except _FfmpegExtractionError as exc:
            _emit_job({"type": "error", "message": str(exc), "fatal": False})
        except Exception as exc:
            _emit_job({"type": "error", "message": str(exc), "fatal": True})
            return 1
        finally:
            job_stop_event.set()
            try:
                _reset_vad_driver(active_vad)
            except Exception:
                pass


def main(argv: Sequence[str] | None = None) -> int:
    _configure_utf8_stdio()
    args = parse_worker_args(argv)
    if args.daemon:
        return _run_daemon_loop(args)

    probe_thread: threading.Thread | None = None
    try:
        assert args.media is not None
        assert args.ffmpeg is not None
        if not args.media.is_file():
            raise FileNotFoundError(f"Media file not found: {args.media}")
        if not args.ffmpeg.is_file():
            raise FileNotFoundError(f"FFmpeg executable not found: {args.ffmpeg}")

        resolved_total_ms = max(0, int(args.total_ms))
        total_ms_holder = [resolved_total_ms]

        _emit_ndjson_stdout(
            {
                "type": "progress",
                "processed_ms": 0,
                "total_ms": total_ms_holder[0],
                "progress_ratio": 0.0,
                "status": "loading_model",
            }
        )

        # Overlap container-header duration probe with model loading so `ffprobe` adds 0ms to startup.
        if resolved_total_ms <= 0:

            def _probe_duration_bg() -> None:
                try:
                    probed = probe_media_duration_ms(args.ffmpeg, args.media)
                    if probed > total_ms_holder[0]:
                        total_ms_holder[0] = probed
                except Exception:
                    pass

            probe_thread = threading.Thread(
                target=_probe_duration_bg,
                name="wield-ffprobe-duration",
                daemon=True,
            )
            probe_thread.start()

        engine = create_asr_engine(
            args.engine,
            model_dir=args.model_dir,
            language=args.language,
            num_threads=max(1, int(args.num_threads)),
            provider=args.provider,
            aligner_dir=args.aligner_dir,
            device=args.device,
            prompt=args.prompt,
        )
        vad_driver: VadDriverProtocol
        if args.no_vad:
            vad_driver = FixedWindowPassthroughVad()
        else:
            if args.vad_model is None:
                raise ValueError("--vad-model is required when VAD is enabled")
            vad_driver = SherpaSileroVadDriver(args.vad_model)

        if probe_thread is not None:
            probe_thread.join(timeout=5.0)

        _emit_ndjson_stdout(
            {
                "type": "ready",
                "pid": os.getpid(),
                "engine": args.engine,
                "model_id": args.model_id,
                "total_ms": total_ms_holder[0],
            }
        )

        def _on_ffmpeg_duration(dur_ms: int) -> None:
            if dur_ms > total_ms_holder[0]:
                total_ms_holder[0] = dur_ms

        job_stop_event = threading.Event()
        pcm_iter = _open_pcm_stream(
            args.ffmpeg,
            args.media,
            chunk_samples=PCM_STREAM_CHUNK_SAMPLES,
            on_duration_ms=_on_ffmpeg_duration,
            stop_event=job_stop_event,
        )
        stream_vad_and_asr(
            pcm_chunks=pcm_iter,
            vad_driver=vad_driver,
            engine=engine,
            emit=_emit_ndjson_stdout,
            total_ms=total_ms_holder[0],
            total_ms_getter=lambda: total_ms_holder[0],
            stop_event=job_stop_event,
        )
        return 0
    except Exception as exc:
        if probe_thread is not None:
            probe_thread.join(timeout=0.5)
        _emit_ndjson_stdout({"type": "error", "message": str(exc)})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
