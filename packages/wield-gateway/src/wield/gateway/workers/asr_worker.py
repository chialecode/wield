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
import inspect
import json
import math
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import threading
import time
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
WHISPER_MAX_CHUNK_SECONDS = 30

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
    chunk_samples: int = VAD_WINDOW_SAMPLES,
    on_duration_ms: Callable[[int], None] | None = None,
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

    def recognize(self, samples: Any, sample_rate: int = SAMPLE_RATE) -> AsrRecognitionResult:
        del sample_rate  # Upstream ffmpeg pipe always streams 16 kHz mono float32 PCM.
        arr = self._np.asarray(samples, dtype=self._np.float32)
        if getattr(arr, "ndim", 1) > 1:
            arr = arr.reshape(-1)
        if getattr(arr, "size", len(arr)) <= 0:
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
            output_ids = self._model.generate(**inputs, max_new_tokens=512)

        prompt_len = int(inputs["input_ids"].shape[1])
        generated_ids = output_ids[:, prompt_len:]
        decoded_batch = self._processor.decode(generated_ids, return_format="parsed")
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

        if self._aligner_processor is not None and self._aligner_model is not None and text:
            effective_lang = detected_lang or norm_lang
            # CRITICAL (Red Line #2): pass language=None for Japanese/Korean so Transformers
            # uses pure-stdlib unicodedata splitting with zero nagisa and zero GPL soynlp!
            align_lang = (
                None
                if (effective_lang or "").strip().lower() in {"ja", "japanese", "ko", "korean"}
                else (effective_lang or None)
            )
            aligner_inputs, word_lists = self._aligner_processor.prepare_forced_aligner_inputs(
                audio=arr,
                transcript=text,
                language=align_lang,
            )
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
            tok_list: list[str] = []
            ts_list: list[float] = []
            dur_list: list[float] = []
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
            tokens = tuple(tok_list)
            timestamps = tuple(ts_list)
            durations = tuple(dur_list)

        return AsrRecognitionResult(
            text=text,
            tokens=tokens,
            timestamps=timestamps,
            durations=durations,
            language=detected_lang,
            confidence=None,
        )


def _from_pretrained_offline(model_cls: Any, model_dir: Path | str, **kwargs: Any) -> Any:
    """Load a local Transformers model strictly offline with `use_kernels=False`.

    Transformers 5.x enables Hugging Face `kernels` auto-dispatch by default, which can
    trigger hidden Hub lookups and import `triton` (unavailable on Windows). Always passes
    `use_kernels=False` for real Transformers classes, stripping it only when a lightweight
    unit-test stub's `from_pretrained` does not accept `use_kernels`.
    """
    call_kwargs: dict[str, Any] = dict(kwargs)
    call_kwargs.setdefault("local_files_only", True)
    call_kwargs["use_kernels"] = False
    try:
        return model_cls.from_pretrained(str(model_dir), **call_kwargs)
    except TypeError as exc:
        if "use_kernels" not in str(exc):
            raise
        call_kwargs.pop("use_kernels", None)
        return model_cls.from_pretrained(str(model_dir), **call_kwargs)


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

    processor = transformers.AutoProcessor.from_pretrained(str(resolved_model_dir), local_files_only=True)
    model = _from_pretrained_offline(
        transformers.Qwen3ASRForConditionalGeneration,
        resolved_model_dir,
        dtype=dtype,
        device_map=resolved_device,
        local_files_only=True,
    )
    eval_fn = getattr(model, "eval", None)
    if callable(eval_fn):
        eval_fn()

    aligner_processor: Any | None = None
    aligner_model: Any | None = None
    if aligner_dir is not None and aligner_dir.exists():
        resolved_aligner_dir = _resolve_hf_torch_model_dir(aligner_dir)
        aligner_processor = transformers.AutoProcessor.from_pretrained(
            str(resolved_aligner_dir),
            local_files_only=True,
        )
        aligner_model = _from_pretrained_offline(
            transformers.Qwen3ASRForTokenClassification,
            resolved_aligner_dir,
            dtype=dtype,
            device_map=resolved_device,
            local_files_only=True,
        )
        aligner_eval = getattr(aligner_model, "eval", None)
        if callable(aligner_eval):
            aligner_eval()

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

    def recognize(self, samples: Any, sample_rate: int = SAMPLE_RATE) -> AsrRecognitionResult:
        arr = self._np.asarray(samples, dtype=self._np.float32)
        ndim = getattr(arr, "ndim", 1)
        if ndim == 0:
            return AsrRecognitionResult(text="")
        if ndim > 1:
            arr = arr.reshape(-1)
        raw_size = getattr(arr, "size", None)
        total_samples = int(raw_size) if raw_size is not None else len(arr)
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

    processor = transformers.AutoProcessor.from_pretrained(str(resolved_model_dir), local_files_only=True)
    model_cls = getattr(transformers, "AutoModelForSpeechSeq2Seq", None) or transformers.WhisperForConditionalGeneration
    model = _from_pretrained_offline(
        model_cls,
        resolved_model_dir,
        dtype=dtype,
        device_map=resolved_device,
        local_files_only=True,
    )
    eval_fn = getattr(model, "eval", None)
    if callable(eval_fn):
        eval_fn()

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
) -> tuple[int, int]:
    """Run streaming VAD -> ASR -> timeline mapping, emitting NDJSON dicts immediately per segment.

    Returns `(segment_count, duration_ms)`.
    """
    processed_samples = 0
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

    def _drain_ready_segments() -> None:
        nonlocal segment_index, last_emit_mono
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
            eff_total = _effective_total_ms()
            if mapped is None:
                # Emit progress even on empty/music/laughter VAD segments so watchdog and UI stay live.
                cur_ms = int(round((processed_samples / float(sample_rate)) * 1000.0))
                if heartbeat_interval_sec > 0.0 and (time.monotonic() - last_emit_mono) >= heartbeat_interval_sec:
                    _emit_progress(cur_ms)
                continue
            seg_end_ms = int(str(mapped["end_ms"]))
            processed_ms = max(seg_end_ms, int(round((processed_samples / float(sample_rate)) * 1000.0)))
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

    for chunk in pcm_chunks:
        chunk_len = len(chunk)
        if chunk_len <= 0:
            continue
        vad_driver.accept_waveform(chunk)
        processed_samples += chunk_len
        _drain_ready_segments()

        processed_ms = int(round((processed_samples / float(sample_rate)) * 1000.0))
        due_by_audio = progress_step_ms > 0 and processed_ms - last_progress_ms >= progress_step_ms
        due_by_time = heartbeat_interval_sec > 0.0 and (time.monotonic() - last_emit_mono) >= heartbeat_interval_sec
        if due_by_audio or due_by_time:
            _emit_progress(processed_ms)

    vad_driver.flush()
    _drain_ready_segments()

    duration_ms = max(_effective_total_ms(), int(round((processed_samples / float(sample_rate)) * 1000.0)))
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
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Sequence[str] | None = None) -> int:
    _configure_utf8_stdio()
    args = parse_worker_args(argv)
    try:
        if not args.media.is_file():
            raise FileNotFoundError(f"Media file not found: {args.media}")
        if not args.ffmpeg.is_file():
            raise FileNotFoundError(f"FFmpeg executable not found: {args.ffmpeg}")

        resolved_total_ms = max(0, int(args.total_ms))
        if resolved_total_ms <= 0:
            resolved_total_ms = probe_media_duration_ms(args.ffmpeg, args.media)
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

        pcm_iter = iter_ffmpeg_f32le_chunks(
            args.ffmpeg,
            args.media,
            chunk_samples=VAD_WINDOW_SAMPLES,
            on_duration_ms=_on_ffmpeg_duration,
        )
        stream_vad_and_asr(
            pcm_chunks=pcm_iter,
            vad_driver=vad_driver,
            engine=engine,
            emit=_emit_ndjson_stdout,
            total_ms=total_ms_holder[0],
            total_ms_getter=lambda: total_ms_holder[0],
        )
        return 0
    except Exception as exc:
        _emit_ndjson_stdout({"type": "error", "message": str(exc)})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
