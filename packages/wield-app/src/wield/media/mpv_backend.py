"""Arm's-length isolated `mpv.exe` media playback backend with Windows Job Object and Named Pipe JSON IPC.

Applies all Windows 11 real-machine probe findings:
- Launches `mpv.exe` inside a dedicated non-inheritable Windows Job Object
  (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, `CREATE_SUSPENDED -> AssignProcessToJobObject -> ResumeThread`,
  `CREATE_NO_WINDOW`) so closing or crashing Wield leaves zero orphan `mpv.exe` processes.
- Always passes `--hr-seek=yes` and `--hr-seek-demuxer-offset=1.5` so unindexed `.ts` livestreams
  achieve <=1-frame exact seeking instead of overshooting to the next keyframe.
- Guards `--wid=<hwnd>` with `user32.IsWindow(wid)` on Windows; when `wid` is `None` or not a real
  native HWND (e.g. `QT_QPA_PLATFORM=offscreen` returns fake handle `1`), omits `--wid` and passes
  `--vo=null --ao=null` so quiet tests never crash with `0xC0000005`.
- Provides both a Qt event-loop `QLocalSocket` bridge (`MpvQtIpcBridge`, zero worker threads) and a
  headless Win32 `FILE_FLAG_OVERLAPPED` + `CancelIoEx` Named Pipe transport (zero sync pipe deadlocks),
  plus an injectable `InMemoryIpcTransport` for deterministic offline unit tests.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import contextlib
import ctypes
from dataclasses import replace
import json
import math
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Protocol
import uuid

from wield.media.player_protocol import (
    FrameGeometryCallback,
    MediaPlayerError,
    PlaybackSnapshotCallback,
    PointerActivityCallback,
    VideoFrameGeometry,
    _clamp_volume,
    _validate_speed,
    probe_media as _probe_media_subprocess,
)
from wield.sdk.media_types import MediaProbeInfo, PlaybackSnapshot, PlaybackState

OBSERVED_PROPERTIES: tuple[tuple[int, str], ...] = (
    (1, "time-pos"),
    (2, "duration"),
    (3, "pause"),
    (4, "speed"),
    (5, "volume"),
    (6, "mute"),
    (7, "eof-reached"),
    (8, "path"),
    (9, "idle-active"),
    (10, "mouse-pos"),
    (11, "osd-dimensions"),
)


def parse_osd_dimensions(raw: object) -> VideoFrameGeometry | None:
    """Parse mpv `osd-dimensions` property dict (`w, h, ml, mr, mt, mb`) into `VideoFrameGeometry`."""
    if not isinstance(raw, Mapping):
        return None

    def _as_int(key: str) -> int | None:
        val = raw.get(key)
        if isinstance(val, bool) or not isinstance(val, int | float):
            return None
        fval = float(val)
        if not math.isfinite(fval):
            return None
        return int(round(fval))

    w = _as_int("w")
    h = _as_int("h")
    if w is None or h is None or w <= 0 or h <= 0:
        return None
    ml = max(0, _as_int("ml") or 0)
    mr = max(0, _as_int("mr") or 0)
    mt = max(0, _as_int("mt") or 0)
    mb = max(0, _as_int("mb") or 0)
    geom = VideoFrameGeometry(
        osd_width=w,
        osd_height=h,
        margin_left=ml,
        margin_right=mr,
        margin_top=mt,
        margin_bottom=mb,
    )
    return geom if geom.is_valid else None


HR_SEEK_DEMUXER_OFFSET_SECONDS = "1.5"
SEEK_GUARD_WINDOW_SEC: float = 0.65
SEEK_GUARD_TOLERANCE_MS: int = 1_500


def is_valid_native_window(wid: int | None) -> bool:
    """Return True iff `wid` is a live native OS window handle safe to pass to `mpv --wid`."""
    if wid is None or isinstance(wid, bool) or wid <= 0:
        return False
    if os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen":
        return False
    if sys.platform == "win32":
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32.dll", use_last_error=True)
        user32.IsWindow.argtypes = [wintypes.HWND]
        user32.IsWindow.restype = wintypes.BOOL
        return bool(user32.IsWindow(wintypes.HWND(int(wid))))
    return True


def build_mpv_ipc_address(pipe_id: str | None = None, *, platform: str | None = None) -> str:
    """Build a unique IPC server address (Windows Named Pipe or POSIX Unix domain socket)."""
    token = (pipe_id or uuid.uuid4().hex).strip()
    if not token or any(ch in token for ch in ("\\", "/", "\x00", " ")):
        raise ValueError(f"Invalid mpv IPC token: {pipe_id!r}")
    target_platform = platform if platform is not None else sys.platform
    if target_platform == "win32":
        return rf"\\.\pipe\wield-mpv-{token}"
    return str(Path(tempfile.gettempdir()) / f"wield-mpv-{token}.sock")


def build_mpv_command(
    mpv_path: Path | str,
    ipc_address: str,
    *,
    wid: int | None = None,
    null_output: bool = False,
    window_validator: Callable[[int | None], bool] | None = None,
    extra_args: Sequence[str] = (),
) -> list[str]:
    """Build the verified arm's-length `mpv.exe` argument vector (`shell=False`)."""
    exe = str(mpv_path).strip()
    if not exe:
        raise ValueError("mpv_path must not be empty")
    if not ipc_address or "\x00" in ipc_address:
        raise ValueError(f"Invalid ipc_address: {ipc_address!r}")

    argv: list[str] = [
        exe,
        "--idle=yes",
        "--no-osd-bar",
        "--keep-open=yes",
        "--hwdec=auto",
        "--hr-seek=yes",
        f"--hr-seek-demuxer-offset={HR_SEEK_DEMUXER_OFFSET_SECONDS}",
        "--input-default-bindings=no",
        "--input-vo-keyboard=no",
        "--terminal=no",
        f"--input-ipc-server={ipc_address}",
    ]

    validator = window_validator if window_validator is not None else is_valid_native_window
    if not null_output and wid is not None and validator(wid):
        argv.append(f"--wid={int(wid)}")
    else:
        argv.extend(["--vo=null", "--ao=null"])

    for arg in extra_args:
        if not isinstance(arg, str) or "\x00" in arg:
            raise ValueError(f"Invalid mpv extra argument: {arg!r}")
        if arg:
            argv.append(arg)
    return argv


def encode_ipc_command(
    command: Sequence[object] | Mapping[str, object],
    *,
    request_id: int | None = None,
) -> bytes:
    """Encode an mpv JSON IPC command (positional list or named dict) as a newline-terminated UTF-8 frame."""
    encoded_cmd: object = dict(command) if isinstance(command, Mapping) else list(command)
    payload: dict[str, object] = {"command": encoded_cmd}
    if request_id is not None:
        payload["request_id"] = request_id
    return (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


class MpvIpcFramer:
    """Incremental newline-delimited JSON decoder for mpv IPC byte streams."""

    def __init__(self) -> None:
        self._buffer = bytearray()

    def feed(self, chunk: bytes) -> list[dict[str, object]]:
        if not chunk:
            return []
        self._buffer.extend(chunk)
        messages: list[dict[str, object]] = []
        while True:
            newline_idx = self._buffer.find(b"\n")
            if newline_idx < 0:
                break
            raw_line = bytes(self._buffer[:newline_idx]).rstrip(b"\r")
            del self._buffer[: newline_idx + 1]
            if not raw_line:
                continue
            try:
                decoded = json.loads(raw_line.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                continue
            if isinstance(decoded, dict):
                messages.append(decoded)
        return messages

    def clear(self) -> None:
        self._buffer.clear()


class MpvStateMachine:
    """Pure state reducer translating mpv IPC events into immutable `PlaybackSnapshot` values."""

    def __init__(self) -> None:
        self._snapshot = PlaybackSnapshot()
        self._paused = False
        self._eof_reached = False
        self._idle_active = True
        self._seek_guard_target_ms: int | None = None
        self._seek_guard_deadline: float = 0.0
        self._seek_guard_deferred: bool = False
        self._seek_guard_just_cleared: bool = False

    @property
    def snapshot(self) -> PlaybackSnapshot:
        return self._snapshot

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def has_active_seek_guard(self) -> bool:
        return self._seek_guard_target_ms is not None

    def arm_seek_guard(self, position_ms: int, *, deferred: bool = False) -> None:
        """Arm stale `time-pos` suppression for an in-flight or deferred `mpv` seek."""
        clamped = max(0, int(position_ms))
        if self._snapshot.duration_ms > 0:
            clamped = min(clamped, self._snapshot.duration_ms)
        self._seek_guard_target_ms = clamped
        self._seek_guard_deferred = bool(deferred)
        self._seek_guard_deadline = 0.0 if deferred else (time.monotonic() + SEEK_GUARD_WINDOW_SEC)

    def clear_seek_guard(self) -> None:
        """Disarm any active or deferred `time-pos` seek guard."""
        self._seek_guard_target_ms = None
        self._seek_guard_deferred = False
        self._seek_guard_deadline = 0.0

    def reset(self) -> PlaybackSnapshot:
        self._paused = False
        self._eof_reached = False
        self._idle_active = True
        self.clear_seek_guard()
        self._snapshot = PlaybackSnapshot()
        return self._snapshot

    def on_load_requested(self, media_path: str, *, autoplay: bool) -> PlaybackSnapshot:
        self._paused = not autoplay
        self._eof_reached = False
        self._idle_active = False
        self.clear_seek_guard()
        self._snapshot = replace(
            self._snapshot,
            state=PlaybackState.LOADING,
            media_path=media_path,
            position_ms=0,
            duration_ms=0,
            error_message="",
        )
        return self._snapshot

    def on_optimistic_seek(self, position_ms: int, *, deferred: bool = False) -> PlaybackSnapshot:
        clamped = max(0, int(position_ms))
        if self._snapshot.duration_ms > 0:
            clamped = min(clamped, self._snapshot.duration_ms)
        self._eof_reached = False
        self.arm_seek_guard(clamped, deferred=deferred)
        next_state = PlaybackState.PAUSED if self._snapshot.state == PlaybackState.ENDED else self._snapshot.state
        self._snapshot = replace(self._snapshot, position_ms=clamped, state=next_state)
        return self._snapshot

    def on_optimistic_pause(self, paused: bool) -> PlaybackSnapshot:
        self._paused = bool(paused)
        if self._snapshot.state in {PlaybackState.PLAYING, PlaybackState.PAUSED}:
            self._snapshot = replace(
                self._snapshot,
                state=PlaybackState.PAUSED if self._paused else PlaybackState.PLAYING,
            )
        elif not self._paused and self._snapshot.state == PlaybackState.ENDED and self._snapshot.media_path:
            self._eof_reached = False
            self._snapshot = replace(self._snapshot, state=PlaybackState.PLAYING)
        return self._snapshot

    def on_optimistic_speed(self, speed: float) -> PlaybackSnapshot:
        self._snapshot = replace(self._snapshot, speed=float(speed))
        return self._snapshot

    def on_optimistic_volume(self, volume: int) -> PlaybackSnapshot:
        self._snapshot = replace(self._snapshot, volume=float(volume))
        return self._snapshot

    def on_optimistic_muted(self, muted: bool) -> PlaybackSnapshot:
        self._snapshot = replace(self._snapshot, muted=bool(muted))
        return self._snapshot

    def on_optimistic_stop(self) -> PlaybackSnapshot:
        self._paused = False
        self._eof_reached = False
        self._idle_active = True
        self.clear_seek_guard()
        self._snapshot = replace(
            self._snapshot,
            state=PlaybackState.IDLE,
            media_path="",
            position_ms=0,
            duration_ms=0,
            error_message="",
        )
        return self._snapshot

    def apply_message(self, message: Mapping[str, object]) -> PlaybackSnapshot | None:
        """Apply one parsed mpv IPC JSON object; return updated snapshot if state changed."""
        prev = self._snapshot
        self._seek_guard_just_cleared = False
        event = message.get("event")

        if event == "property-change":
            name = str(message.get("name", ""))
            data = message.get("data")
            self._apply_property(name, data)
        elif event == "start-file":
            self._eof_reached = False
            self._idle_active = False
            self._snapshot = replace(self._snapshot, state=PlaybackState.LOADING, error_message="")
        elif event == "file-loaded":
            self._eof_reached = False
            self._idle_active = False
            next_state = PlaybackState.PAUSED if self._paused else PlaybackState.PLAYING
            self._snapshot = replace(self._snapshot, state=next_state, error_message="")
        elif event == "end-file":
            reason = str(message.get("reason", "")).lower()
            if reason == "eof":
                self._eof_reached = True
                self.clear_seek_guard()
                self._snapshot = replace(self._snapshot, state=PlaybackState.ENDED)
            elif reason == "stop":
                self._eof_reached = False
                self._idle_active = True
                self.clear_seek_guard()
                self._snapshot = replace(
                    self._snapshot,
                    state=PlaybackState.IDLE,
                    media_path="",
                    position_ms=0,
                    duration_ms=0,
                )
            elif reason == "error":
                self.clear_seek_guard()
                detail = str(message.get("file_error") or "mpv playback error")
                self._snapshot = replace(self._snapshot, state=PlaybackState.ERROR, error_message=detail)
        elif "error" in message and "event" not in message:
            err_val = str(message.get("error", ""))
            if err_val and err_val != "success":
                self._snapshot = replace(self._snapshot, error_message=f"mpv IPC error: {err_val}")

        if self._snapshot != prev or self._seek_guard_just_cleared:
            return self._snapshot
        return None

    def _apply_property(self, name: str, data: object) -> None:
        if name == "time-pos":
            if isinstance(data, int | float) and not isinstance(data, bool):
                ms = max(0, int(round(float(data) * 1000.0)))
                if self._seek_guard_target_ms is not None:
                    if self._seek_guard_deferred:
                        return
                    target_ms = self._seek_guard_target_ms
                    if abs(ms - target_ms) <= SEEK_GUARD_TOLERANCE_MS or time.monotonic() >= self._seek_guard_deadline:
                        self.clear_seek_guard()
                        self._seek_guard_just_cleared = True
                    else:
                        return
                self._snapshot = replace(self._snapshot, position_ms=ms)
        elif name == "duration":
            if isinstance(data, int | float) and not isinstance(data, bool):
                ms = max(0, int(round(float(data) * 1000.0)))
                self._snapshot = replace(self._snapshot, duration_ms=ms)
                if ms > 0 and self._seek_guard_target_ms is not None and self._seek_guard_target_ms > ms:
                    self._seek_guard_target_ms = ms
                    if self._snapshot.position_ms > ms:
                        self._snapshot = replace(self._snapshot, position_ms=ms)
        elif name == "pause":
            if isinstance(data, bool):
                self._paused = data
                if not self._idle_active and not self._eof_reached and self._snapshot.state != PlaybackState.ERROR:
                    if self._snapshot.media_path or self._snapshot.state in {
                        PlaybackState.PLAYING,
                        PlaybackState.PAUSED,
                    }:
                        self._snapshot = replace(
                            self._snapshot,
                            state=PlaybackState.PAUSED if data else PlaybackState.PLAYING,
                        )
        elif name == "speed":
            if isinstance(data, int | float) and not isinstance(data, bool) and float(data) > 0:
                self._snapshot = replace(self._snapshot, speed=float(data))
        elif name == "volume":
            if isinstance(data, int | float) and not isinstance(data, bool):
                self._snapshot = replace(self._snapshot, volume=float(data))
        elif name == "mute":
            if isinstance(data, bool):
                self._snapshot = replace(self._snapshot, muted=data)
        elif name == "eof-reached":
            if isinstance(data, bool):
                self._eof_reached = data
                if data:
                    self.clear_seek_guard()
                    self._snapshot = replace(self._snapshot, state=PlaybackState.ENDED)
                elif not self._idle_active and self._snapshot.state == PlaybackState.ENDED:
                    self._snapshot = replace(
                        self._snapshot,
                        state=PlaybackState.PAUSED if self._paused else PlaybackState.PLAYING,
                    )
        elif name == "path":
            if isinstance(data, str):
                self._snapshot = replace(self._snapshot, media_path=data)
            elif data is None and self._idle_active:
                self._snapshot = replace(self._snapshot, media_path="")
        elif name == "idle-active":
            if isinstance(data, bool):
                self._idle_active = data
                if data and self._snapshot.state not in {PlaybackState.ERROR, PlaybackState.LOADING}:
                    self._eof_reached = False
                    self.clear_seek_guard()
                    self._snapshot = replace(
                        self._snapshot,
                        state=PlaybackState.IDLE,
                        media_path="",
                        position_ms=0,
                        duration_ms=0,
                    )


# =============================================================================
# Managed Subprocess & Windows Job Object Isolation
# =============================================================================


class ManagedProcess(Protocol):
    """Abstract child process handle with deterministic tree termination."""

    @property
    def pid(self) -> int: ...

    @property
    def is_running(self) -> bool: ...

    def terminate(self, timeout_sec: float = 2.0) -> None: ...

    def close(self) -> None: ...


class ProcessLauncher(Protocol):
    """Factory spawning an arm's-length child process bound to OS lifetime isolation."""

    def spawn(self, argv: list[str]) -> ManagedProcess: ...


if sys.platform == "win32":
    from ctypes import wintypes

    _CREATE_SUSPENDED = 0x00000004
    _CREATE_NO_WINDOW = 0x08000000
    _HANDLE_FLAG_INHERIT = 0x00000001
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _WAIT_OBJECT_0 = 0x00000000
    _GENERIC_READ = 0x80000000
    _GENERIC_WRITE = 0x40000000
    _OPEN_EXISTING = 3
    _FILE_FLAG_OVERLAPPED = 0x40000000
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _ERROR_IO_PENDING = 997
    _ERROR_OPERATION_ABORTED = 995
    _ERROR_BROKEN_PIPE = 109
    _ERROR_PIPE_NOT_CONNECTED = 233
    _ERROR_PIPE_BUSY = 231
    _ERROR_FILE_NOT_FOUND = 2

    class _SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        ]

    class _STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD),
            ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD),
            ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD),
            ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.c_void_p),
            ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
        ]

    class _PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE),
            ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD),
            ("dwThreadId", wintypes.DWORD),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    def _load_kernel32() -> Any:
        k32 = ctypes.WinDLL("kernel32.dll", use_last_error=True)

        k32.CreateJobObjectW.argtypes = [ctypes.POINTER(_SECURITY_ATTRIBUTES), wintypes.LPCWSTR]
        k32.CreateJobObjectW.restype = wintypes.HANDLE

        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.SetInformationJobObject.restype = wintypes.BOOL

        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL

        k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.TerminateJobObject.restype = wintypes.BOOL

        k32.CreateProcessW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPWSTR,
            ctypes.POINTER(_SECURITY_ATTRIBUTES),
            ctypes.POINTER(_SECURITY_ATTRIBUTES),
            wintypes.BOOL,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.LPCWSTR,
            ctypes.POINTER(_STARTUPINFOW),
            ctypes.POINTER(_PROCESS_INFORMATION),
        ]
        k32.CreateProcessW.restype = wintypes.BOOL

        k32.ResumeThread.argtypes = [wintypes.HANDLE]
        k32.ResumeThread.restype = wintypes.DWORD

        k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.TerminateProcess.restype = wintypes.BOOL

        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.WaitForSingleObject.restype = wintypes.DWORD

        k32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
        k32.SetHandleInformation.restype = wintypes.BOOL

        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        k32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        k32.CreateFileW.restype = wintypes.HANDLE

        k32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        k32.CreateEventW.restype = wintypes.HANDLE

        k32.ResetEvent.argtypes = [wintypes.HANDLE]
        k32.ResetEvent.restype = wintypes.BOOL

        k32.ReadFile.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(_OVERLAPPED),
        ]
        k32.ReadFile.restype = wintypes.BOOL

        k32.WriteFile.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(_OVERLAPPED),
        ]
        k32.WriteFile.restype = wintypes.BOOL

        k32.GetOverlappedResult.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_OVERLAPPED),
            ctypes.POINTER(wintypes.DWORD),
            wintypes.BOOL,
        ]
        k32.GetOverlappedResult.restype = wintypes.BOOL

        k32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(_OVERLAPPED)]
        k32.CancelIoEx.restype = wintypes.BOOL

        return k32

    class WindowsJobProcess:
        """Win32 subprocess atomically bound to an exclusive `KILL_ON_JOB_CLOSE` Job Object."""

        def __init__(self, argv: list[str]) -> None:
            self._k32 = _load_kernel32()
            self._h_job: int | None = None
            self._h_process: int | None = None
            self._pid: int = 0
            self._spawn(argv)

        @property
        def pid(self) -> int:
            return self._pid

        @property
        def is_running(self) -> bool:
            if self._h_process is None:
                return False
            return int(self._k32.WaitForSingleObject(self._h_process, 0)) != _WAIT_OBJECT_0

        def _spawn(self, argv: list[str]) -> None:
            k32 = self._k32
            job_sa = _SECURITY_ATTRIBUTES(
                nLength=ctypes.sizeof(_SECURITY_ATTRIBUTES),
                lpSecurityDescriptor=None,
                bInheritHandle=False,
            )
            h_job = k32.CreateJobObjectW(ctypes.byref(job_sa), None)
            if not h_job:
                raise OSError(f"CreateJobObjectW failed: WinError {ctypes.get_last_error()}")
            self._h_job = int(h_job)
            if not k32.SetHandleInformation(self._h_job, _HANDLE_FLAG_INHERIT, 0):
                err = ctypes.get_last_error()
                self.close()
                raise OSError(f"SetHandleInformation(h_job) failed: WinError {err}")

            ext_info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            ext_info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not k32.SetInformationJobObject(
                self._h_job,
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                ctypes.byref(ext_info),
                ctypes.sizeof(ext_info),
            ):
                err = ctypes.get_last_error()
                self.close()
                raise OSError(f"SetInformationJobObject(KILL_ON_JOB_CLOSE) failed: WinError {err}")

            si = _STARTUPINFOW()
            si.cb = ctypes.sizeof(_STARTUPINFOW)
            pi = _PROCESS_INFORMATION()
            cmdline_buf = ctypes.create_unicode_buffer(subprocess.list2cmdline(argv))
            created = k32.CreateProcessW(
                None,
                cmdline_buf,
                None,
                None,
                False,
                _CREATE_SUSPENDED | _CREATE_NO_WINDOW,
                None,
                None,
                ctypes.byref(si),
                ctypes.byref(pi),
            )
            if not created:
                err = ctypes.get_last_error()
                self.close()
                raise OSError(f"CreateProcessW(CREATE_SUSPENDED | CREATE_NO_WINDOW) failed: WinError {err}")

            self._h_process = int(pi.hProcess)
            self._pid = int(pi.dwProcessId)
            h_thread = int(pi.hThread)
            try:
                if not k32.AssignProcessToJobObject(self._h_job, self._h_process):
                    err = ctypes.get_last_error()
                    k32.TerminateProcess(self._h_process, 1)
                    raise OSError(f"AssignProcessToJobObject failed: WinError {err}")
                if int(k32.ResumeThread(h_thread)) == 0xFFFFFFFF:
                    err = ctypes.get_last_error()
                    k32.TerminateJobObject(self._h_job, 1)
                    raise OSError(f"ResumeThread failed: WinError {err}")
            except Exception:
                self.close()
                raise
            finally:
                k32.CloseHandle(h_thread)

        def terminate(self, timeout_sec: float = 2.0) -> None:
            if self._h_job is not None:
                self._k32.TerminateJobObject(self._h_job, 0)
            if self._h_process is not None:
                wait_ms = max(0, int(timeout_sec * 1000))
                self._k32.WaitForSingleObject(self._h_process, wait_ms)

        def close(self) -> None:
            if self._h_job is not None and self.is_running:
                with contextlib.suppress(OSError):
                    self.terminate(timeout_sec=1.5)
            for attr in ("_h_process", "_h_job"):
                handle = getattr(self, attr, None)
                if handle is not None:
                    self._k32.CloseHandle(handle)
                    setattr(self, attr, None)

        def __del__(self) -> None:
            with contextlib.suppress(Exception):
                self.close()

    class WindowsJobObjectLauncher:
        """Spawns Win32 subprocesses bound to `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`."""

        def spawn(self, argv: list[str]) -> ManagedProcess:
            return WindowsJobProcess(argv)


class PosixManagedProcess:
    """POSIX subprocess isolated in its own process group for clean teardown."""

    def __init__(self, argv: list[str]) -> None:
        self._proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    @property
    def pid(self) -> int:
        return int(self._proc.pid)

    @property
    def is_running(self) -> bool:
        return self._proc.poll() is None

    def terminate(self, timeout_sec: float = 2.0) -> None:
        if self._proc.poll() is not None:
            return
        self._proc.terminate()
        try:
            self._proc.wait(timeout=timeout_sec)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait(timeout=1.0)

    def close(self) -> None:
        self.terminate(timeout_sec=1.5)


class PosixSubprocessLauncher:
    """Spawns POSIX subprocesses in an isolated session/process group."""

    def spawn(self, argv: list[str]) -> ManagedProcess:
        return PosixManagedProcess(argv)


def default_process_launcher() -> ProcessLauncher:
    if sys.platform == "win32":
        return WindowsJobObjectLauncher()
    return PosixSubprocessLauncher()


# =============================================================================
# Bidirectional JSON IPC Transports
# =============================================================================


class MpvIpcTransport(Protocol):
    """Bidirectional newline-delimited JSON transport for mpv IPC."""

    @property
    def is_connected(self) -> bool: ...

    def connect(
        self,
        address: str,
        *,
        on_message: Callable[[dict[str, object]], None],
        on_disconnect: Callable[[], None] | None = None,
        timeout_sec: float = 5.0,
    ) -> None: ...

    def send_line(self, data: bytes) -> None: ...

    def close(self) -> None: ...


class InMemoryIpcTransport:
    """Deterministic in-memory IPC transport for pure-Python unit tests."""

    def __init__(self, *, fail_connect: bool = False) -> None:
        self.fail_connect = fail_connect
        self.address: str = ""
        self.sent_lines: list[bytes] = []
        self.sent_commands: list[dict[str, object]] = []
        self.closed = False
        self._connected = False
        self._framer = MpvIpcFramer()
        self._on_message: Callable[[dict[str, object]], None] | None = None
        self._on_disconnect: Callable[[], None] | None = None

    @property
    def is_connected(self) -> bool:
        return self._connected

    def connect(
        self,
        address: str,
        *,
        on_message: Callable[[dict[str, object]], None],
        on_disconnect: Callable[[], None] | None = None,
        timeout_sec: float = 5.0,
    ) -> None:
        del timeout_sec
        if self.fail_connect:
            raise MediaPlayerError(f"Simulated IPC connection failure for {address}")
        self.address = address
        self._on_message = on_message
        self._on_disconnect = on_disconnect
        self._connected = True
        self.closed = False

    def send_line(self, data: bytes) -> None:
        if not self._connected:
            raise MediaPlayerError("IPC transport is not connected")
        self.sent_lines.append(data)
        try:
            parsed = json.loads(data.decode("utf-8", errors="replace"))
            if isinstance(parsed, dict):
                self.sent_commands.append(parsed)
        except json.JSONDecodeError:
            pass

    def feed_raw_bytes(self, chunk: bytes) -> None:
        for msg in self._framer.feed(chunk):
            if self._on_message is not None:
                self._on_message(msg)

    def feed_message(self, message: Mapping[str, object]) -> None:
        raw = (json.dumps(dict(message), ensure_ascii=False) + "\n").encode("utf-8")
        self.feed_raw_bytes(raw)

    def simulate_disconnect(self) -> None:
        self._connected = False
        if self._on_disconnect is not None:
            self._on_disconnect()

    def close(self) -> None:
        self._connected = False
        self.closed = True
        self._framer.clear()


if sys.platform == "win32":

    class Win32OverlappedPipeTransport:
        """Headless Win32 Named Pipe client using `FILE_FLAG_OVERLAPPED` + `CancelIoEx`.

        Avoids Windows synchronous Named Pipe read/write deadlocks when reading streaming
        `property-change` events concurrently with sending control commands.
        """

        def __init__(self) -> None:
            self._k32 = _load_kernel32()
            self._h_pipe: int | None = None
            self._read_event: int | None = None
            self._write_event: int | None = None
            self._write_lock = threading.Lock()
            self._reader_thread: threading.Thread | None = None
            self._closed = False
            self._connected = False
            self._on_message: Callable[[dict[str, object]], None] | None = None
            self._on_disconnect: Callable[[], None] | None = None

        @property
        def is_connected(self) -> bool:
            return self._connected and not self._closed

        def connect(
            self,
            address: str,
            *,
            on_message: Callable[[dict[str, object]], None],
            on_disconnect: Callable[[], None] | None = None,
            timeout_sec: float = 5.0,
        ) -> None:
            self._closed = False
            self._on_message = on_message
            self._on_disconnect = on_disconnect
            deadline = time.monotonic() + max(0.1, timeout_sec)
            last_err = 0

            while time.monotonic() < deadline:
                handle = self._k32.CreateFileW(
                    address,
                    _GENERIC_READ | _GENERIC_WRITE,
                    0,
                    None,
                    _OPEN_EXISTING,
                    _FILE_FLAG_OVERLAPPED,
                    None,
                )
                if handle and handle != _INVALID_HANDLE_VALUE:
                    self._h_pipe = int(handle)
                    break
                last_err = ctypes.get_last_error()
                if last_err in {_ERROR_FILE_NOT_FOUND, _ERROR_PIPE_BUSY}:
                    time.sleep(0.02)
                    continue
                raise MediaPlayerError(f"Failed to open mpv Named Pipe {address!r}: WinError {last_err}")

            if self._h_pipe is None:
                raise TimeoutError(
                    f"Timed out after {timeout_sec:.1f}s connecting to mpv Named Pipe {address!r} (WinError {last_err})"
                )

            read_ev = self._k32.CreateEventW(None, True, False, None)
            write_ev = self._k32.CreateEventW(None, True, False, None)
            if not read_ev or not write_ev:
                if read_ev:
                    self._k32.CloseHandle(read_ev)
                if write_ev:
                    self._k32.CloseHandle(write_ev)
                self.close()
                raise OSError(f"CreateEventW failed: WinError {ctypes.get_last_error()}")

            self._read_event = int(read_ev)
            self._write_event = int(write_ev)
            self._connected = True
            self._reader_thread = threading.Thread(
                target=self._reader_loop,
                name="wield-mpv-ipc-reader",
                daemon=True,
            )
            self._reader_thread.start()

        def _reader_loop(self) -> None:
            framer = MpvIpcFramer()
            buf = ctypes.create_string_buffer(8192)
            transferred = wintypes.DWORD(0)

            while not self._closed and self._h_pipe is not None and self._read_event is not None:
                self._k32.ResetEvent(self._read_event)
                ov = _OVERLAPPED()
                ov.hEvent = self._read_event
                ok = self._k32.ReadFile(
                    self._h_pipe,
                    buf,
                    len(buf),
                    ctypes.byref(transferred),
                    ctypes.byref(ov),
                )
                if not ok:
                    err = ctypes.get_last_error()
                    if err == _ERROR_IO_PENDING:
                        ok_wait = self._k32.GetOverlappedResult(
                            self._h_pipe,
                            ctypes.byref(ov),
                            ctypes.byref(transferred),
                            True,
                        )
                        if not ok_wait:
                            wait_err = ctypes.get_last_error()
                            if wait_err in {_ERROR_OPERATION_ABORTED, _ERROR_BROKEN_PIPE, _ERROR_PIPE_NOT_CONNECTED}:
                                break
                            break
                    elif err in {_ERROR_OPERATION_ABORTED, _ERROR_BROKEN_PIPE, _ERROR_PIPE_NOT_CONNECTED}:
                        break
                    else:
                        break
                count = int(transferred.value)
                if count <= 0:
                    break
                for msg in framer.feed(buf.raw[:count]):
                    if self._on_message is not None and not self._closed:
                        self._on_message(msg)

            self._connected = False
            if not self._closed and self._on_disconnect is not None:
                self._on_disconnect()

        def send_line(self, data: bytes) -> None:
            with self._write_lock:
                if self._closed or self._h_pipe is None or self._write_event is None:
                    raise MediaPlayerError("mpv Named Pipe IPC is not connected")
                self._k32.ResetEvent(self._write_event)
                ov = _OVERLAPPED()
                ov.hEvent = self._write_event
                written = wintypes.DWORD(0)
                ok = self._k32.WriteFile(
                    self._h_pipe,
                    data,
                    len(data),
                    ctypes.byref(written),
                    ctypes.byref(ov),
                )
                if not ok:
                    err = ctypes.get_last_error()
                    if err == _ERROR_IO_PENDING:
                        if not self._k32.GetOverlappedResult(
                            self._h_pipe,
                            ctypes.byref(ov),
                            ctypes.byref(written),
                            True,
                        ):
                            win_err = ctypes.get_last_error()
                            raise MediaPlayerError(
                                f"mpv Named Pipe WriteFile overlapped completion failed: WinError {win_err}"
                            )
                    else:
                        raise MediaPlayerError(f"mpv Named Pipe WriteFile failed: WinError {err}")

        def close(self) -> None:
            self._closed = True
            self._connected = False
            if self._h_pipe is not None:
                self._k32.CancelIoEx(self._h_pipe, None)
            if self._reader_thread is not None and self._reader_thread is not threading.current_thread():
                self._reader_thread.join(timeout=1.5)
            self._reader_thread = None
            for attr in ("_h_pipe", "_read_event", "_write_event"):
                handle = getattr(self, attr, None)
                if handle is not None:
                    self._k32.CloseHandle(handle)
                    setattr(self, attr, None)


class UnixSocketIpcTransport:
    """POSIX Unix domain socket client for mpv IPC (Linux/macOS)."""

    def __init__(self) -> None:
        self._sock: socket.socket | None = None
        self._write_lock = threading.Lock()
        self._reader_thread: threading.Thread | None = None
        self._closed = False
        self._connected = False
        self._on_message: Callable[[dict[str, object]], None] | None = None
        self._on_disconnect: Callable[[], None] | None = None

    @property
    def is_connected(self) -> bool:
        return self._connected and not self._closed

    def connect(
        self,
        address: str,
        *,
        on_message: Callable[[dict[str, object]], None],
        on_disconnect: Callable[[], None] | None = None,
        timeout_sec: float = 5.0,
    ) -> None:
        af_unix = getattr(socket, "AF_UNIX", None)
        if af_unix is None:
            raise MediaPlayerError("AF_UNIX sockets are not supported on this platform")
        self._closed = False
        self._on_message = on_message
        self._on_disconnect = on_disconnect
        deadline = time.monotonic() + max(0.1, timeout_sec)
        last_exc: OSError | None = None

        while time.monotonic() < deadline:
            sock = socket.socket(af_unix, socket.SOCK_STREAM)
            try:
                sock.connect(address)
                self._sock = sock
                break
            except OSError as exc:
                sock.close()
                last_exc = exc
                time.sleep(0.02)

        if self._sock is None:
            raise TimeoutError(f"Timed out connecting to mpv Unix socket {address!r}: {last_exc}")

        self._connected = True
        self._reader_thread = threading.Thread(
            target=self._reader_loop,
            name="wield-mpv-unix-reader",
            daemon=True,
        )
        self._reader_thread.start()

    def _reader_loop(self) -> None:
        framer = MpvIpcFramer()
        while not self._closed and self._sock is not None:
            try:
                chunk = self._sock.recv(8192)
            except OSError:
                break
            if not chunk:
                break
            for msg in framer.feed(chunk):
                if self._on_message is not None and not self._closed:
                    self._on_message(msg)
        self._connected = False
        if not self._closed and self._on_disconnect is not None:
            self._on_disconnect()

    def send_line(self, data: bytes) -> None:
        with self._write_lock:
            if self._closed or self._sock is None:
                raise MediaPlayerError("mpv Unix IPC is not connected")
            try:
                self._sock.sendall(data)
            except OSError as exc:
                raise MediaPlayerError(f"Failed sending mpv Unix IPC command: {exc}") from exc

    def close(self) -> None:
        self._closed = True
        self._connected = False
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                self._sock.close()
            self._sock = None
        if self._reader_thread is not None and self._reader_thread is not threading.current_thread():
            self._reader_thread.join(timeout=1.5)
        self._reader_thread = None


class MpvQtIpcBridge:
    """Qt event-loop `QLocalSocket` bridge for mpv Named Pipe / local socket JSON IPC.

    Lazily imports `PySide6.QtCore` and `PySide6.QtNetwork` (`PySide6-Essentials`) only when
    instantiated so non-Qt callers stay free of GUI/Qt startup overhead.
    """

    def __init__(self, *, retry_interval_ms: int = 25) -> None:
        from PySide6.QtCore import QTimer
        from PySide6.QtNetwork import QLocalSocket

        self._retry_interval_ms = max(5, int(retry_interval_ms))
        self._socket = QLocalSocket()
        self._retry_timer = QTimer()
        self._retry_timer.setSingleShot(True)
        self._framer = MpvIpcFramer()
        self._address: str = ""
        self._deadline: float = 0.0
        self._pending_writes: list[bytes] = []
        self._on_message: Callable[[dict[str, object]], None] | None = None
        self._on_disconnect: Callable[[], None] | None = None
        self._closed = False

        self._socket.connected.connect(self._handle_connected)
        self._socket.readyRead.connect(self._handle_ready_read)
        self._socket.disconnected.connect(self._handle_disconnected)
        self._socket.errorOccurred.connect(self._handle_error)
        self._retry_timer.timeout.connect(self._attempt_connect)

    @property
    def is_connected(self) -> bool:
        from PySide6.QtNetwork import QLocalSocket

        return self._socket.state() == QLocalSocket.LocalSocketState.ConnectedState and not self._closed

    def connect(
        self,
        address: str,
        *,
        on_message: Callable[[dict[str, object]], None],
        on_disconnect: Callable[[], None] | None = None,
        timeout_sec: float = 5.0,
    ) -> None:
        self._closed = False
        self._address = address
        self._on_message = on_message
        self._on_disconnect = on_disconnect
        self._deadline = time.monotonic() + max(0.1, timeout_sec)
        self._framer.clear()
        self._attempt_connect()

    def _attempt_connect(self) -> None:
        if self._closed or not self._address:
            return
        self._socket.connectToServer(self._address)

    def _handle_connected(self) -> None:
        self._retry_timer.stop()
        if self._pending_writes:
            queued = list(self._pending_writes)
            self._pending_writes.clear()
            for line in queued:
                self._socket.write(line)
            self._socket.flush()

    def _handle_ready_read(self) -> None:
        raw = self._socket.readAll().data()
        if not raw:
            return
        for msg in self._framer.feed(bytes(raw)):
            if self._on_message is not None and not self._closed:
                self._on_message(msg)

    def _handle_disconnected(self) -> None:
        if not self._closed and self._on_disconnect is not None:
            self._on_disconnect()

    def _handle_error(self, _socket_error: object) -> None:
        if self._closed:
            return
        if time.monotonic() < self._deadline and not self.is_connected:
            self._retry_timer.start(self._retry_interval_ms)

    def send_line(self, data: bytes) -> None:
        if self._closed:
            raise MediaPlayerError("MpvQtIpcBridge is closed")
        if self.is_connected:
            self._socket.write(data)
            self._socket.flush()
        else:
            self._pending_writes.append(data)

    def close(self) -> None:
        self._closed = True
        self._retry_timer.stop()
        self._pending_writes.clear()
        self._framer.clear()
        self._socket.abort()


def default_ipc_transport(*, use_qt_ipc: bool = False) -> MpvIpcTransport:
    if use_qt_ipc:
        return MpvQtIpcBridge()
    if sys.platform == "win32":
        return Win32OverlappedPipeTransport()
    return UnixSocketIpcTransport()


# =============================================================================
# Arm's-Length `mpv.exe` Subprocess Player
# =============================================================================


class MpvSubprocessPlayer:
    """Arm's-length isolated `mpv.exe` implementation of `MediaPlayerBackend`."""

    def __init__(
        self,
        *,
        mpv_path: Path | str | None = None,
        ffprobe_path: Path | str | None = None,
        ipc_address: str | None = None,
        null_output: bool = False,
        use_qt_ipc: bool = False,
        connect_timeout_sec: float = 5.0,
        extra_args: Sequence[str] = (),
        process_launcher: ProcessLauncher | None = None,
        ipc_transport: MpvIpcTransport | None = None,
        window_validator: Callable[[int | None], bool] | None = None,
    ) -> None:
        self._mpv_path = Path(mpv_path) if mpv_path is not None else None
        self._ffprobe_path = Path(ffprobe_path) if ffprobe_path is not None else None
        self._explicit_ipc_address = ipc_address
        self._null_output = null_output
        self._use_qt_ipc = use_qt_ipc
        self._connect_timeout_sec = connect_timeout_sec
        self._extra_args = tuple(extra_args)
        self._process_launcher = process_launcher
        self._injected_transport = ipc_transport
        self._window_validator = window_validator

        self._lock = threading.RLock()
        self._state = MpvStateMachine()
        self._listeners: list[PlaybackSnapshotCallback] = []
        self._pointer_listeners: list[PointerActivityCallback] = []
        self._frame_geometry_listeners: list[FrameGeometryCallback] = []
        self._last_pointer_emit_mono: float = 0.0
        self._last_pointer_hover: bool | None = None
        self._last_mouse_xy: tuple[int, int] | None = None
        self._last_frame_geometry: VideoFrameGeometry | None = None
        self._osd_dims_request_ids: set[int] = set()
        self._last_overlay_payload: tuple[str, int, int] | None = None
        self._process: ManagedProcess | None = None
        self._transport: MpvIpcTransport | None = None
        self._active_ipc_address: str = ""
        self._last_argv: tuple[str, ...] = ()
        self._started_wid: int | None = None
        self._pending_seek: tuple[int, bool] | None = None
        self._request_counter = 0

    @property
    def snapshot(self) -> PlaybackSnapshot:
        with self._lock:
            return self._state.snapshot

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._process is not None and self._process.is_running

    @property
    def has_active_seek_guard(self) -> bool:
        with self._lock:
            return self._state.has_active_seek_guard

    @property
    def ipc_address(self) -> str:
        with self._lock:
            return self._active_ipc_address

    @property
    def launch_argv(self) -> tuple[str, ...]:
        with self._lock:
            return self._last_argv

    @property
    def frame_geometry(self) -> VideoFrameGeometry | None:
        with self._lock:
            return self._last_frame_geometry

    def add_listener(self, callback: PlaybackSnapshotCallback) -> Callable[[], None]:
        with self._lock:
            self._listeners.append(callback)

        def _unsubscribe() -> None:
            with self._lock:
                if callback in self._listeners:
                    self._listeners.remove(callback)

        return _unsubscribe

    def add_pointer_listener(self, callback: PointerActivityCallback) -> Callable[[], None]:
        """Subscribe to throttled pointer activity over the native `mpv` viewport (`mouse-pos`)."""
        with self._lock:
            self._pointer_listeners.append(callback)

        def _unsubscribe() -> None:
            with self._lock:
                if callback in self._pointer_listeners:
                    self._pointer_listeners.remove(callback)

        return _unsubscribe

    def _notify_pointer(self, hover: bool) -> None:
        with self._lock:
            listeners = list(self._pointer_listeners)
        for listener in listeners:
            listener(hover)

    def add_frame_geometry_listener(self, callback: FrameGeometryCallback) -> Callable[[], None]:
        """Subscribe to active video frame geometry updates from mpv `osd-dimensions`."""
        with self._lock:
            self._frame_geometry_listeners.append(callback)

        def _unsubscribe() -> None:
            with self._lock:
                if callback in self._frame_geometry_listeners:
                    self._frame_geometry_listeners.remove(callback)

        return _unsubscribe

    def _notify_frame_geometry(self, geometry: VideoFrameGeometry | None) -> None:
        with self._lock:
            listeners = list(self._frame_geometry_listeners)
        for listener in listeners:
            listener(geometry)

    def _notify(self, snap: PlaybackSnapshot) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for listener in listeners:
            listener(snap)

    def _resolve_mpv_executable(self) -> str:
        if self._mpv_path is not None:
            return str(self._mpv_path)
        found = shutil.which("mpv")
        if found:
            return found
        raise FileNotFoundError("mpv executable not found; install mpv in Model Hub or configure a manual mpv path.")

    def _next_request_id(self) -> int:
        with self._lock:
            self._request_counter += 1
            return self._request_counter

    def _send_command(self, command: Sequence[object] | Mapping[str, object]) -> int:
        req_id = self._next_request_id()
        frame = encode_ipc_command(command, request_id=req_id)
        with self._lock:
            transport = self._transport
        if transport is None:
            raise MediaPlayerError("MpvSubprocessPlayer has not been started")
        transport.send_line(frame)
        return req_id

    def _query_osd_dimensions(self) -> None:
        """Query `osd-dimensions` explicitly so same-aspect file switches recover active frame anchoring."""
        with self._lock:
            transport = self._transport
            if transport is None:
                return
            self._request_counter += 1
            req_id = self._request_counter
            if len(self._osd_dims_request_ids) >= 64:
                self._osd_dims_request_ids.clear()
            self._osd_dims_request_ids.add(req_id)
        frame = encode_ipc_command(["get_property", "osd-dimensions"], request_id=req_id)
        try:
            transport.send_line(frame)
        except MediaPlayerError:
            with self._lock:
                self._osd_dims_request_ids.discard(req_id)

    def _handle_ipc_message(self, message: dict[str, object]) -> None:
        pending_seek: tuple[int, bool] | None = None
        pointer_notify: bool | None = None
        frame_geom_changed = False
        frame_geom_value: VideoFrameGeometry | None = None
        query_osd_dims = False
        with self._lock:
            event = message.get("event")
            req_id_raw = message.get("request_id")
            req_id = req_id_raw if isinstance(req_id_raw, int) and not isinstance(req_id_raw, bool) else None
            prop_name = str(message.get("name", "")) if event == "property-change" else ""
            if "event" not in message and req_id is not None and req_id in self._osd_dims_request_ids:
                self._osd_dims_request_ids.discard(req_id)
                if str(message.get("error", "")) == "success":
                    parsed_geom = parse_osd_dimensions(message.get("data"))
                    if parsed_geom != self._last_frame_geometry:
                        self._last_frame_geometry = parsed_geom
                        frame_geom_changed = True
                        frame_geom_value = parsed_geom
                updated = None
            elif event == "property-change" and prop_name == "mouse-pos":
                raw_pos = message.get("data")
                if isinstance(raw_pos, Mapping):
                    hover = bool(raw_pos.get("hover", False))
                    raw_x = raw_pos.get("x", 0)
                    raw_y = raw_pos.get("y", 0)
                    xy = (
                        int(raw_x) if isinstance(raw_x, int | float) else 0,
                        int(raw_y) if isinstance(raw_y, int | float) else 0,
                    )
                    now_mono = time.monotonic()
                    hover_changed = hover != self._last_pointer_hover
                    moved = xy != self._last_mouse_xy
                    if hover_changed or (hover and moved and (now_mono - self._last_pointer_emit_mono) >= 0.08):
                        self._last_pointer_hover = hover
                        self._last_mouse_xy = xy
                        self._last_pointer_emit_mono = now_mono
                        pointer_notify = hover
                updated = None
            elif event == "property-change" and prop_name == "osd-dimensions":
                parsed_geom = parse_osd_dimensions(message.get("data"))
                if parsed_geom != self._last_frame_geometry:
                    self._last_frame_geometry = parsed_geom
                    frame_geom_changed = True
                    frame_geom_value = parsed_geom
                updated = None
            else:
                if event == "file-loaded":
                    query_osd_dims = self._transport is not None
                    if self._pending_seek is not None:
                        pending_seek = self._pending_seek
                        self._pending_seek = None
                        self._state.arm_seek_guard(pending_seek[0], deferred=False)
                elif event == "video-reconfig" and self._last_frame_geometry is None:
                    query_osd_dims = self._transport is not None
                elif event == "end-file" and str(message.get("reason", "")).lower() in {"stop", "error"}:
                    self._pending_seek = None
                updated = self._state.apply_message(message)
        if pointer_notify is not None:
            self._notify_pointer(pointer_notify)
        if frame_geom_changed:
            self._notify_frame_geometry(frame_geom_value)
        if query_osd_dims:
            self._query_osd_dimensions()
        if pending_seek is not None:
            target_ms, exact = pending_seek
            seconds = round(target_ms / 1000.0, 6)
            mode = "absolute+exact" if exact else "absolute+keyframes"
            try:
                self._send_command(["seek", seconds, mode])
            except MediaPlayerError:
                with self._lock:
                    self._state.clear_seek_guard()
        if updated is not None:
            self._notify(updated)

    def _handle_ipc_disconnect(self) -> None:
        with self._lock:
            snap = self._state.snapshot
            if snap.state not in {PlaybackState.IDLE, PlaybackState.ERROR}:
                updated = self._state.on_optimistic_stop()
            else:
                updated = None
        if updated is not None:
            self._notify(updated)

    def start(self, wid: int | None = None) -> None:
        with self._lock:
            if self._process is not None and self._process.is_running:
                if wid == self._started_wid:
                    return
                self.close()

            mpv_exe = self._resolve_mpv_executable()
            ipc_addr = self._explicit_ipc_address or build_mpv_ipc_address()
            argv = build_mpv_command(
                mpv_exe,
                ipc_addr,
                wid=wid,
                null_output=self._null_output,
                window_validator=self._window_validator,
                extra_args=self._extra_args,
            )

            launcher = self._process_launcher or default_process_launcher()
            proc = launcher.spawn(argv)
            transport = self._injected_transport or default_ipc_transport(use_qt_ipc=self._use_qt_ipc)

            try:
                transport.connect(
                    ipc_addr,
                    on_message=self._handle_ipc_message,
                    on_disconnect=self._handle_ipc_disconnect,
                    timeout_sec=self._connect_timeout_sec,
                )
            except Exception:
                with contextlib.suppress(Exception):
                    transport.close()
                with contextlib.suppress(Exception):
                    proc.terminate(timeout_sec=1.5)
                    proc.close()
                raise

            self._process = proc
            self._transport = transport
            self._active_ipc_address = ipc_addr
            self._last_argv = tuple(argv)
            self._started_wid = wid
            self._last_overlay_payload = None
            self._last_pointer_hover = None
            self._last_mouse_xy = None
            self._last_frame_geometry = None
            self._osd_dims_request_ids.clear()
            snap = self._state.reset()

            for prop_id, prop_name in OBSERVED_PROPERTIES:
                self._send_command(["observe_property", prop_id, prop_name])

        self._notify(snap)

    def _ensure_started(self) -> None:
        if not self.is_running:
            self.start(self._started_wid)

    def load_file(self, path: Path, *, autoplay: bool = True) -> None:
        self._ensure_started()
        media_str = str(path)
        with self._lock:
            had_overlay = self._last_overlay_payload is not None and bool(self._last_overlay_payload[0])
        if had_overlay:
            self.set_subtitle_overlay("")
        with self._lock:
            self._pending_seek = None
            self._last_overlay_payload = None
            had_frame_geom = self._last_frame_geometry is not None
            self._last_frame_geometry = None
            snap = self._state.on_load_requested(media_str, autoplay=autoplay)
        if had_frame_geom:
            self._notify_frame_geometry(None)
        self._send_command(["set_property", "pause", not autoplay])
        self._send_command(["loadfile", media_str, "replace"])
        self._notify(snap)

    def play(self) -> None:
        self._ensure_started()
        with self._lock:
            was_ended = self._state.snapshot.state == PlaybackState.ENDED
        if was_ended:
            self._send_command(["seek", 0.0, "absolute+exact"])
        self._send_command(["set_property", "pause", False])
        with self._lock:
            if was_ended:
                self._state.on_optimistic_seek(0)
            snap = self._state.on_optimistic_pause(False)
        self._notify(snap)

    def pause(self) -> None:
        self._ensure_started()
        self._send_command(["set_property", "pause", True])
        with self._lock:
            snap = self._state.on_optimistic_pause(True)
        self._notify(snap)

    def toggle_pause(self) -> None:
        with self._lock:
            is_paused = self._state.paused or self._state.snapshot.state in {
                PlaybackState.PAUSED,
                PlaybackState.ENDED,
            }
        if is_paused:
            self.play()
        else:
            self.pause()

    def seek_ms(self, position_ms: int, *, exact: bool = True) -> None:
        self._ensure_started()
        target_ms = max(0, int(position_ms))
        seconds = round(target_ms / 1000.0, 6)
        mode = "absolute+exact" if exact else "absolute+keyframes"
        with self._lock:
            is_loading = self._state.snapshot.state == PlaybackState.LOADING
            if is_loading:
                self._pending_seek = (target_ms, exact)
            else:
                self._pending_seek = None
            snap = self._state.on_optimistic_seek(target_ms, deferred=is_loading)
        if not is_loading:
            try:
                self._send_command(["seek", seconds, mode])
            except Exception:
                with self._lock:
                    self._state.clear_seek_guard()
                raise
        self._notify(snap)

    def step_ms(self, delta_ms: int) -> None:
        with self._lock:
            current_ms = self._state.snapshot.position_ms
            duration_ms = self._state.snapshot.duration_ms
        target_ms = max(0, current_ms + int(delta_ms))
        if duration_ms > 0:
            target_ms = min(target_ms, duration_ms)
        self.seek_ms(target_ms, exact=True)

    def set_speed(self, speed: float) -> None:
        validated = _validate_speed(speed)
        self._ensure_started()
        self._send_command(["set_property", "speed", validated])
        with self._lock:
            snap = self._state.on_optimistic_speed(validated)
        self._notify(snap)

    def set_volume(self, volume: int) -> None:
        clamped = _clamp_volume(volume)
        self._ensure_started()
        self._send_command(["set_property", "volume", clamped])
        with self._lock:
            snap = self._state.on_optimistic_volume(clamped)
        self._notify(snap)

    def set_muted(self, muted: bool) -> None:
        flag = bool(muted)
        self._ensure_started()
        self._send_command(["set_property", "mute", flag])
        with self._lock:
            snap = self._state.on_optimistic_muted(flag)
        self._notify(snap)

    def load_subtitle(self, path: Path) -> None:
        self._ensure_started()
        self._send_command(["sub-add", str(path), "select"])

    def set_subtitle_overlay(self, ass_data: str, *, res_x: int = 1920, res_y: int = 1080) -> None:
        """Render or clear a native live ASS subtitle overlay via `mpv` `osd-overlay` (zero temp files)."""
        normalized = ass_data.strip()
        safe_x = max(320, int(res_x))
        safe_y = max(180, int(res_y))
        key = (normalized, safe_x, safe_y)
        with self._lock:
            if not (self._process is not None and self._process.is_running and self._transport is not None):
                self._last_overlay_payload = None
                return
            if self._last_overlay_payload == key:
                return
        if normalized:
            cmd: dict[str, object] = {
                "name": "osd-overlay",
                "id": 1,
                "format": "ass-events",
                "data": normalized,
                "res_x": safe_x,
                "res_y": safe_y,
            }
        else:
            cmd = {
                "name": "osd-overlay",
                "id": 1,
                "format": "none",
                "data": "",
            }
        try:
            self._send_command(cmd)
        except MediaPlayerError:
            return
        with self._lock:
            self._last_overlay_payload = key

    def stop(self) -> None:
        if not self.is_running:
            return
        self.set_subtitle_overlay("")
        self._send_command(["stop"])
        with self._lock:
            self._pending_seek = None
            self._last_overlay_payload = None
            had_frame_geom = self._last_frame_geometry is not None
            self._last_frame_geometry = None
            snap = self._state.on_optimistic_stop()
        if had_frame_geom:
            self._notify_frame_geometry(None)
        self._notify(snap)

    def close(self) -> None:
        with self._lock:
            transport = self._transport
            process = self._process
            self._transport = None
            self._process = None
            self._started_wid = None
            self._pending_seek = None
            self._last_overlay_payload = None
            self._last_pointer_hover = None
            self._last_mouse_xy = None
            had_frame_geom = self._last_frame_geometry is not None
            self._last_frame_geometry = None
            self._osd_dims_request_ids.clear()

        if had_frame_geom:
            self._notify_frame_geometry(None)

        if transport is not None:
            if transport.is_connected:
                with contextlib.suppress(Exception):
                    transport.send_line(encode_ipc_command(["quit"]))
            with contextlib.suppress(Exception):
                transport.close()

        if process is not None:
            with contextlib.suppress(Exception):
                process.terminate(timeout_sec=1.5)
            with contextlib.suppress(Exception):
                process.close()

        with self._lock:
            snap = self._state.reset()
        self._notify(snap)

    def probe_media(self, path: Path) -> MediaProbeInfo:
        return _probe_media_subprocess(path, ffprobe_path=self._ffprobe_path)

    def __enter__(self) -> MpvSubprocessPlayer:
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        self.close()


MpvSubprocessBackend = MpvSubprocessPlayer


__all__ = [
    "HR_SEEK_DEMUXER_OFFSET_SECONDS",
    "InMemoryIpcTransport",
    "ManagedProcess",
    "MpvIpcFramer",
    "MpvIpcTransport",
    "MpvQtIpcBridge",
    "MpvStateMachine",
    "MpvSubprocessBackend",
    "MpvSubprocessPlayer",
    "OBSERVED_PROPERTIES",
    "PosixManagedProcess",
    "PosixSubprocessLauncher",
    "ProcessLauncher",
    "SEEK_GUARD_TOLERANCE_MS",
    "SEEK_GUARD_WINDOW_SEC",
    "UnixSocketIpcTransport",
    "build_mpv_command",
    "build_mpv_ipc_address",
    "default_ipc_transport",
    "default_process_launcher",
    "encode_ipc_command",
    "is_valid_native_window",
    "parse_osd_dimensions",
]
if sys.platform == "win32":
    __all__.extend(
        [
            "Win32OverlappedPipeTransport",
            "WindowsJobObjectLauncher",
            "WindowsJobProcess",
        ]
    )
