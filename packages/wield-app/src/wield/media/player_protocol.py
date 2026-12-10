"""Media player abstraction protocol, arm's-length ffprobe/ffmpeg helpers, and deterministic mock backend.

Strictly zero WebView, zero GPL Python bindings, and zero direct local AI/CUDA imports.
External `ffprobe` / `ffmpeg` executables are invoked strictly as arm's-length child
processes (`shell=False`, `CREATE_NO_WINDOW` on Windows, `encoding="utf-8", errors="replace"`).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from typing import Protocol, runtime_checkable

from wield.sdk.media_types import MediaProbeInfo, PlaybackSnapshot, PlaybackState


@dataclass(frozen=True, slots=True)
class VideoFrameGeometry:
    """Active video frame rectangle inside `mpv`'s OSD coordinate space (`osd-dimensions`)."""

    osd_width: int
    osd_height: int
    margin_left: int = 0
    margin_right: int = 0
    margin_top: int = 0
    margin_bottom: int = 0

    @property
    def frame_x(self) -> int:
        return max(0, int(self.margin_left))

    @property
    def frame_y(self) -> int:
        return max(0, int(self.margin_top))

    @property
    def frame_width(self) -> int:
        return max(0, int(self.osd_width) - max(0, int(self.margin_left)) - max(0, int(self.margin_right)))

    @property
    def frame_height(self) -> int:
        return max(0, int(self.osd_height) - max(0, int(self.margin_top)) - max(0, int(self.margin_bottom)))

    @property
    def is_valid(self) -> bool:
        return int(self.osd_width) > 0 and int(self.osd_height) > 0 and self.frame_width > 0 and self.frame_height > 0

    def as_frame_box(self) -> tuple[int, int, int, int]:
        return (self.frame_x, self.frame_y, self.frame_width, self.frame_height)


PlaybackSnapshotCallback = Callable[[PlaybackSnapshot], None]
PointerActivityCallback = Callable[[bool], None]
FrameGeometryCallback = Callable[[VideoFrameGeometry | None], None]

MIN_PLAYBACK_SPEED = 0.1
MAX_PLAYBACK_SPEED = 8.0
MIN_VOLUME = 0
MAX_VOLUME = 150
_STDERR_TAIL_LIMIT_BYTES = 65_536


class MediaPlayerError(RuntimeError):
    """Base error raised by media playback or inspection operations."""


class MediaProbeError(MediaPlayerError):
    """Raised when `ffprobe` or `ffmpeg` fails to inspect or decode media."""


def _subprocess_creationflags() -> int:
    if sys.platform == "win32":
        return subprocess.CREATE_NO_WINDOW
    return 0


def _validate_speed(speed: float) -> float:
    value = float(speed)
    if not math.isfinite(value) or value < MIN_PLAYBACK_SPEED or value > MAX_PLAYBACK_SPEED:
        raise ValueError(f"Playback speed {speed!r} out of valid range [{MIN_PLAYBACK_SPEED}, {MAX_PLAYBACK_SPEED}]")
    return value


def _clamp_volume(volume: int | float) -> int:
    value = int(round(float(volume)))
    return max(MIN_VOLUME, min(MAX_VOLUME, value))


def _parse_optional_seconds_ms(raw: object) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text or text.upper() == "N/A":
        return None
    try:
        seconds = float(text)
    except ValueError:
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return int(round(seconds * 1000.0))


def _parse_optional_int(raw: object) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    text = str(raw).strip()
    if not text or text.upper() == "N/A":
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _parse_frame_rate(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text or text in {"0/0", "0", "N/A"}:
        return None
    try:
        if "/" in text:
            num_s, den_s = text.split("/", 1)
            den = int(den_s)
            if den <= 0:
                return None
            val = float(Fraction(int(num_s), den))
        else:
            val = float(text)
    except (ValueError, ZeroDivisionError):
        return None
    if not math.isfinite(val) or val <= 0:
        return None
    return round(val, 4)


def parse_ffprobe_json(raw_json: str | bytes | Mapping[str, object]) -> MediaProbeInfo:
    """Parse `ffprobe -print_format json -show_format -show_streams` output into `MediaProbeInfo`."""
    if isinstance(raw_json, bytes):
        text = raw_json.decode("utf-8", errors="replace")
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise MediaProbeError(f"Invalid ffprobe JSON output: {exc}") from exc
    elif isinstance(raw_json, str):
        try:
            payload = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise MediaProbeError(f"Invalid ffprobe JSON output: {exc}") from exc
    elif isinstance(raw_json, Mapping):
        payload = raw_json
    else:
        raise MediaProbeError(f"Unsupported ffprobe payload type: {type(raw_json).__name__}")

    if not isinstance(payload, Mapping):
        raise MediaProbeError("Expected JSON object from ffprobe output")

    fmt = payload.get("format")
    fmt_map: Mapping[str, object] = fmt if isinstance(fmt, Mapping) else {}
    duration_ms = _parse_optional_seconds_ms(fmt_map.get("duration"))

    raw_streams = payload.get("streams")
    streams: list[Mapping[str, object]] = []
    if isinstance(raw_streams, Sequence) and not isinstance(raw_streams, str | bytes):
        streams = [item for item in raw_streams if isinstance(item, Mapping)]

    video_stream: Mapping[str, object] | None = None
    fallback_video_stream: Mapping[str, object] | None = None
    audio_stream: Mapping[str, object] | None = None

    for stream in streams:
        codec_type = str(stream.get("codec_type", "")).lower()
        if codec_type == "video":
            disposition = stream.get("disposition")
            attached_pic = (
                isinstance(disposition, Mapping) and _parse_optional_int(disposition.get("attached_pic")) == 1
            )
            if attached_pic:
                if fallback_video_stream is None:
                    fallback_video_stream = stream
            elif video_stream is None:
                video_stream = stream
        elif codec_type == "audio" and audio_stream is None:
            audio_stream = stream

    chosen_video = video_stream if video_stream is not None else fallback_video_stream

    if duration_ms is None:
        stream_durations = [
            dur
            for s in (chosen_video, audio_stream)
            if s is not None
            for dur in (_parse_optional_seconds_ms(s.get("duration")),)
            if dur is not None
        ]
        duration_ms = max(stream_durations) if stream_durations else 0

    width: int | None = None
    height: int | None = None
    fps: float | None = None
    video_codec: str | None = None
    if chosen_video is not None:
        width = _parse_optional_int(chosen_video.get("width"))
        height = _parse_optional_int(chosen_video.get("height"))
        fps = _parse_frame_rate(chosen_video.get("avg_frame_rate")) or _parse_frame_rate(
            chosen_video.get("r_frame_rate")
        )
        raw_vcodec = chosen_video.get("codec_name")
        if raw_vcodec is not None and str(raw_vcodec).strip():
            video_codec = str(raw_vcodec).strip()

    audio_codec: str | None = None
    sample_rate: int | None = None
    channels: int | None = None
    if audio_stream is not None:
        raw_acodec = audio_stream.get("codec_name")
        if raw_acodec is not None and str(raw_acodec).strip():
            audio_codec = str(raw_acodec).strip()
        sample_rate = _parse_optional_int(audio_stream.get("sample_rate"))
        channels = _parse_optional_int(audio_stream.get("channels"))

    return MediaProbeInfo(
        duration_ms=duration_ms,
        width=width,
        height=height,
        fps=fps,
        video_codec=video_codec,
        audio_codec=audio_codec,
        sample_rate=sample_rate,
        channels=channels,
    )


def build_ffprobe_command(ffprobe_path: Path | str, media_path: Path) -> list[str]:
    """Build safe argument list (`shell=False`) for JSON media probing via `ffprobe`."""
    return [
        str(ffprobe_path),
        "-hide_banner",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        "-i",
        str(media_path),
    ]


def probe_media(
    path: Path,
    *,
    ffprobe_path: Path | str | None = None,
    timeout_sec: float = 15.0,
) -> MediaProbeInfo:
    """Inspect a local media file via arm's-length `ffprobe` JSON subprocess."""
    resolved_exe: str | None
    if ffprobe_path is not None:
        resolved_exe = str(ffprobe_path)
    else:
        resolved_exe = shutil.which("ffprobe")
    if not resolved_exe:
        raise FileNotFoundError(
            "ffprobe executable not found; install FFmpeg in Model Hub or configure a manual ffprobe path."
        )

    cmd = build_ffprobe_command(resolved_exe, path)
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=timeout_sec,
            creationflags=_subprocess_creationflags(),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise MediaProbeError(f"ffprobe timed out after {timeout_sec:.1f}s for {path.name}") from exc
    except OSError as exc:
        raise MediaProbeError(f"Failed to launch ffprobe ({resolved_exe}): {exc}") from exc

    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or f"exit code {completed.returncode}"
        raise MediaProbeError(f"ffprobe failed for {path.name}: {detail}")
    return parse_ffprobe_json(completed.stdout)


def build_ffmpeg_pcm_command(
    ffmpeg_path: Path | str,
    media_path: Path,
    *,
    sample_rate: int = 16000,
    channels: int = 1,
) -> list[str]:
    """Build safe argument list to stream 16kHz mono float32 little-endian PCM via `ffmpeg`."""
    if sample_rate <= 0:
        raise ValueError(f"sample_rate must be positive, got {sample_rate!r}")
    if channels <= 0:
        raise ValueError(f"channels must be positive, got {channels!r}")
    return [
        str(ffmpeg_path),
        "-hide_banner",
        "-nostdin",
        "-v",
        "error",
        "-i",
        str(media_path),
        "-vn",
        "-ac",
        str(channels),
        "-ar",
        str(sample_rate),
        "-f",
        "f32le",
        "pipe:1",
    ]


def iter_pcm_f32le_chunks(
    path: Path,
    *,
    ffmpeg_path: Path | str | None = None,
    sample_rate: int = 16000,
    channels: int = 1,
    chunk_bytes: int = 65536,
) -> Iterator[bytes]:
    """Stream raw float32 little-endian PCM bytes from `ffmpeg` with zero temp WAV file."""
    resolved_exe = str(ffmpeg_path) if ffmpeg_path is not None else shutil.which("ffmpeg")
    if not resolved_exe:
        raise FileNotFoundError(
            "ffmpeg executable not found; install FFmpeg in Model Hub or configure a manual ffmpeg path."
        )
    if chunk_bytes <= 0 or chunk_bytes % 4 != 0:
        raise ValueError("chunk_bytes must be a positive multiple of 4 (float32 sample width)")

    cmd = build_ffmpeg_pcm_command(resolved_exe, path, sample_rate=sample_rate, channels=channels)
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=_subprocess_creationflags(),
        )
    except OSError as exc:
        raise MediaProbeError(f"Failed to launch ffmpeg ({resolved_exe}): {exc}") from exc

    assert proc.stdout is not None and proc.stderr is not None
    stderr_tail = bytearray()

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        while True:
            data = proc.stderr.read(4096)
            if not data:
                break
            stderr_tail.extend(data)
            if len(stderr_tail) > _STDERR_TAIL_LIMIT_BYTES:
                del stderr_tail[: len(stderr_tail) - _STDERR_TAIL_LIMIT_BYTES]

    stderr_thread = threading.Thread(
        target=_drain_stderr,
        name="wield-ffmpeg-stderr-drain",
        daemon=True,
    )
    stderr_thread.start()

    try:
        while True:
            chunk = proc.stdout.read(chunk_bytes)
            if not chunk:
                break
            yield chunk
        returncode = proc.wait()
        stderr_thread.join(timeout=3.0)
        if returncode != 0:
            detail = bytes(stderr_tail).decode("utf-8", errors="replace").strip() or f"exit code {returncode}"
            raise MediaProbeError(f"ffmpeg PCM extraction failed for {path.name}: {detail}")
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
        stderr_thread.join(timeout=2.0)
        proc.stdout.close()
        proc.stderr.close()


def extract_pcm_f32le(
    path: Path,
    *,
    ffmpeg_path: Path | str | None = None,
    sample_rate: int = 16000,
    channels: int = 1,
    timeout_sec: float = 120.0,
) -> bytes:
    """Extract raw 16kHz mono float32 little-endian PCM bytes via arm's-length `ffmpeg` subprocess."""
    resolved_exe = str(ffmpeg_path) if ffmpeg_path is not None else shutil.which("ffmpeg")
    if not resolved_exe:
        raise FileNotFoundError(
            "ffmpeg executable not found; install FFmpeg in Model Hub or configure a manual ffmpeg path."
        )
    cmd = build_ffmpeg_pcm_command(resolved_exe, path, sample_rate=sample_rate, channels=channels)
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout_sec,
            creationflags=_subprocess_creationflags(),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise MediaProbeError(f"ffmpeg PCM extraction timed out after {timeout_sec:.1f}s for {path.name}") from exc
    except OSError as exc:
        raise MediaProbeError(f"Failed to launch ffmpeg ({resolved_exe}): {exc}") from exc

    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip() or f"exit code {completed.returncode}"
        raise MediaProbeError(f"ffmpeg PCM extraction failed for {path.name}: {detail}")
    return completed.stdout


@runtime_checkable
class MediaPlayerBackend(Protocol):
    """Cross-platform arm's-length media playback protocol emitting `PlaybackSnapshot`."""

    @property
    def snapshot(self) -> PlaybackSnapshot: ...

    @property
    def is_running(self) -> bool: ...

    def add_listener(self, callback: PlaybackSnapshotCallback) -> Callable[[], None]: ...

    def add_frame_geometry_listener(self, callback: FrameGeometryCallback) -> Callable[[], None]: ...

    def start(self, wid: int | None = None) -> None: ...

    def load_file(self, path: Path, *, autoplay: bool = True) -> None: ...

    def play(self) -> None: ...

    def pause(self) -> None: ...

    def toggle_pause(self) -> None: ...

    def seek_ms(self, position_ms: int, *, exact: bool = True) -> None: ...

    def step_ms(self, delta_ms: int) -> None: ...

    def set_speed(self, speed: float) -> None: ...

    def set_volume(self, volume: int) -> None: ...

    def set_muted(self, muted: bool) -> None: ...

    def load_subtitle(self, path: Path) -> None: ...

    def stop(self) -> None: ...

    def close(self) -> None: ...

    def probe_media(self, path: Path) -> MediaProbeInfo: ...


class MockMediaPlayerBackend:
    """Deterministic in-memory `MediaPlayerBackend` test double requiring zero `mpv.exe` or GPU."""

    def __init__(
        self,
        *,
        default_duration_ms: int = 60_000,
        probe_results: Mapping[str, MediaProbeInfo] | None = None,
    ) -> None:
        self._default_duration_ms = max(0, int(default_duration_ms))
        self._probe_results: dict[str, MediaProbeInfo] = dict(probe_results or {})
        self._snapshot = PlaybackSnapshot()
        self._running = False
        self._listeners: list[PlaybackSnapshotCallback] = []
        self._pointer_listeners: list[PointerActivityCallback] = []
        self._frame_geometry_listeners: list[FrameGeometryCallback] = []
        self._frame_geometry: VideoFrameGeometry | None = None
        self.started_wid: int | None = None
        self.loaded_subtitles: list[Path] = []
        self.last_subtitle_overlay: str = ""
        self.last_subtitle_overlay_res: tuple[int, int] = (1920, 1080)
        self.subtitle_overlays: list[str] = []
        self.commands: list[tuple[object, ...]] = []

    @property
    def frame_geometry(self) -> VideoFrameGeometry | None:
        return self._frame_geometry

    @property
    def snapshot(self) -> PlaybackSnapshot:
        return self._snapshot

    @property
    def is_running(self) -> bool:
        return self._running

    def add_listener(self, callback: PlaybackSnapshotCallback) -> Callable[[], None]:
        self._listeners.append(callback)

        def _unsubscribe() -> None:
            if callback in self._listeners:
                self._listeners.remove(callback)

        return _unsubscribe

    def _emit(self, new_snapshot: PlaybackSnapshot) -> None:
        self._snapshot = new_snapshot
        for listener in list(self._listeners):
            listener(new_snapshot)

    def start(self, wid: int | None = None) -> None:
        self.started_wid = wid
        self._running = True
        self.commands.append(("start", wid))
        self._emit(replace(self._snapshot, state=PlaybackState.IDLE, error_message=""))

    def load_file(self, path: Path, *, autoplay: bool = True) -> None:
        if not self._running:
            self.start(self.started_wid)
        self.commands.append(("load_file", str(path), autoplay))
        if self._frame_geometry is not None:
            self._frame_geometry = None
            for cb in list(self._frame_geometry_listeners):
                cb(None)
        probe = self._probe_results.get(str(path)) or self._probe_results.get(path.name)
        duration = probe.duration_ms if probe is not None else self._default_duration_ms
        next_state = PlaybackState.PLAYING if autoplay else PlaybackState.PAUSED
        self._emit(
            replace(
                self._snapshot,
                state=next_state,
                media_path=str(path),
                position_ms=0,
                duration_ms=duration,
                error_message="",
            )
        )

    def play(self) -> None:
        self.commands.append(("play",))
        if not self._snapshot.media_path:
            return
        pos = 0 if self._snapshot.state == PlaybackState.ENDED else self._snapshot.position_ms
        self._emit(replace(self._snapshot, state=PlaybackState.PLAYING, position_ms=pos, error_message=""))

    def pause(self) -> None:
        self.commands.append(("pause",))
        if not self._snapshot.media_path:
            return
        self._emit(replace(self._snapshot, state=PlaybackState.PAUSED))

    def toggle_pause(self) -> None:
        self.commands.append(("toggle_pause",))
        if self._snapshot.state == PlaybackState.PLAYING:
            self.pause()
        elif self._snapshot.media_path:
            self.play()

    def seek_ms(self, position_ms: int, *, exact: bool = True) -> None:
        clamped = max(0, int(position_ms))
        if self._snapshot.duration_ms > 0:
            clamped = min(clamped, self._snapshot.duration_ms)
        self.commands.append(("seek_ms", clamped, exact))
        next_state = PlaybackState.PAUSED if self._snapshot.state == PlaybackState.ENDED else self._snapshot.state
        self._emit(replace(self._snapshot, position_ms=clamped, state=next_state))

    def step_ms(self, delta_ms: int) -> None:
        self.commands.append(("step_ms", int(delta_ms)))
        self.seek_ms(self._snapshot.position_ms + int(delta_ms), exact=True)

    def set_speed(self, speed: float) -> None:
        validated = _validate_speed(speed)
        self.commands.append(("set_speed", validated))
        self._emit(replace(self._snapshot, speed=validated))

    def set_volume(self, volume: int) -> None:
        clamped = _clamp_volume(volume)
        self.commands.append(("set_volume", clamped))
        self._emit(replace(self._snapshot, volume=float(clamped)))

    def set_muted(self, muted: bool) -> None:
        flag = bool(muted)
        self.commands.append(("set_muted", flag))
        self._emit(replace(self._snapshot, muted=flag))

    def load_subtitle(self, path: Path) -> None:
        self.loaded_subtitles.append(path)
        self.commands.append(("load_subtitle", str(path)))

    def set_subtitle_overlay(self, ass_data: str, *, res_x: int = 1920, res_y: int = 1080) -> None:
        self.last_subtitle_overlay = ass_data
        self.last_subtitle_overlay_res = (int(res_x), int(res_y))
        self.subtitle_overlays.append(ass_data)
        self.commands.append(("set_subtitle_overlay", ass_data, res_x, res_y))

    def add_pointer_listener(self, callback: PointerActivityCallback) -> Callable[[], None]:
        self._pointer_listeners.append(callback)

        def _unsubscribe() -> None:
            if callback in self._pointer_listeners:
                self._pointer_listeners.remove(callback)

        return _unsubscribe

    def simulate_pointer_activity(self, *, hover: bool = True) -> None:
        for cb in list(self._pointer_listeners):
            cb(bool(hover))

    def add_frame_geometry_listener(self, callback: FrameGeometryCallback) -> Callable[[], None]:
        self._frame_geometry_listeners.append(callback)

        def _unsubscribe() -> None:
            if callback in self._frame_geometry_listeners:
                self._frame_geometry_listeners.remove(callback)

        return _unsubscribe

    def simulate_frame_geometry(self, geometry: VideoFrameGeometry | None) -> None:
        normalized = geometry if (geometry is not None and geometry.is_valid) else None
        if normalized == self._frame_geometry:
            return
        self._frame_geometry = normalized
        for cb in list(self._frame_geometry_listeners):
            cb(normalized)

    def stop(self) -> None:
        self.commands.append(("stop",))
        self.last_subtitle_overlay = ""
        if self._frame_geometry is not None:
            self._frame_geometry = None
            for cb in list(self._frame_geometry_listeners):
                cb(None)
        self._emit(
            replace(
                self._snapshot,
                state=PlaybackState.IDLE,
                media_path="",
                position_ms=0,
                duration_ms=0,
                error_message="",
            )
        )

    def close(self) -> None:
        self.commands.append(("close",))
        self._running = False
        self.last_subtitle_overlay = ""
        self._frame_geometry = None
        self._emit(
            replace(
                self._snapshot,
                state=PlaybackState.IDLE,
                media_path="",
                position_ms=0,
                duration_ms=0,
            )
        )

    def probe_media(self, path: Path) -> MediaProbeInfo:
        self.commands.append(("probe_media", str(path)))
        if str(path) in self._probe_results:
            return self._probe_results[str(path)]
        if path.name in self._probe_results:
            return self._probe_results[path.name]
        return MediaProbeInfo(
            duration_ms=self._default_duration_ms,
            width=1280,
            height=720,
            fps=30.0,
            video_codec="h264",
            audio_codec="aac",
            sample_rate=48000,
            channels=2,
        )

    # Test simulation helpers
    def simulate_position_ms(self, position_ms: int) -> None:
        clamped = max(0, int(position_ms))
        if self._snapshot.duration_ms > 0:
            clamped = min(clamped, self._snapshot.duration_ms)
        self._emit(replace(self._snapshot, position_ms=clamped))

    def simulate_eof(self) -> None:
        self._emit(
            replace(
                self._snapshot,
                state=PlaybackState.ENDED,
                position_ms=self._snapshot.duration_ms,
            )
        )

    def simulate_error(self, message: str) -> None:
        self._emit(replace(self._snapshot, state=PlaybackState.ERROR, error_message=message))


__all__ = [
    "FrameGeometryCallback",
    "MAX_PLAYBACK_SPEED",
    "MAX_VOLUME",
    "MIN_PLAYBACK_SPEED",
    "MIN_VOLUME",
    "MediaPlayerBackend",
    "MediaPlayerError",
    "MediaProbeError",
    "MockMediaPlayerBackend",
    "PlaybackSnapshotCallback",
    "PointerActivityCallback",
    "VideoFrameGeometry",
    "build_ffmpeg_pcm_command",
    "build_ffprobe_command",
    "extract_pcm_f32le",
    "iter_pcm_f32le_chunks",
    "parse_ffprobe_json",
    "probe_media",
]
