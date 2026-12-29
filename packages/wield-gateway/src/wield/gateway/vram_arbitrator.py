"""Per-Slot Windows Job Object process manager and cross-modal VRAM arbitrator.

Productionizes POC-3's verified zero-orphan slot isolation:
- Windows: `CreateJobObjectW(non-inheritable)` -> `SetInformationJobObject(KILL_ON_JOB_CLOSE)` ->
  `CreateProcessW(CREATE_SUSPENDED | CREATE_NO_WINDOW)` -> `AssignProcessToJobObject` ->
  `ResumeThread`.
- POSIX fallback: isolated process group (`start_new_session=True`) terminated via `killpg`.
- Single-nucleus VRAM accounting with WDDM safety margin, three-tier residency
  (`PINNED` / `JIT_TTL` / `MANUAL`), four-tier priority eviction, and `<1.5s` `panic_free_vram()`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
import ctypes
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import threading
import time
from typing import Protocol

import psutil

from wield.gateway.telemetry import (
    DEFAULT_SYSMEM_OVERFLOW_THRESHOLD_MIB,
    DEFAULT_WDDM_MARGIN_RATIO,
    DEFAULT_WDDM_MIN_MARGIN_MIB,
    HardwareTelemetryProvider,
    HardwareTelemetrySnapshot,
    SysmemOverflowAlert,
    TelemetryBackend,
    VramBudgetSnapshot,
    detect_sysmem_overflow,
    evaluate_vram_budget,
    utc_now_iso,
)
from wield.sdk.events import (
    GatewayEventKind,
    SlotState as SdkSlotState,
    SlotStateChangedEvent,
    VramTelemetryEvent,
)
from wield.sdk.gateway_types import CapabilitySlot, SlotResidency


class SlotPriority(IntEnum):
    """Four-tier request priority (lower numeric value = higher priority)."""

    P0_INTERACTIVE = 0
    P1_EXTERNAL_API = 1
    P2_BATCH_MEDIA = 2
    P3_BACKGROUND = 3


class ArbitratorSlotState(StrEnum):
    """Internal lifecycle states for a managed Per-Slot worker."""

    STARTING = "STARTING"
    ACTIVE = "ACTIVE"
    IDLE = "IDLE"
    EVICTING = "EVICTING"
    TERMINATED = "TERMINATED"


_ALLOWED_SLOT_TRANSITIONS: Mapping[ArbitratorSlotState, frozenset[ArbitratorSlotState]] = {
    ArbitratorSlotState.STARTING: frozenset({ArbitratorSlotState.ACTIVE, ArbitratorSlotState.TERMINATED}),
    ArbitratorSlotState.ACTIVE: frozenset({ArbitratorSlotState.IDLE, ArbitratorSlotState.EVICTING}),
    ArbitratorSlotState.IDLE: frozenset({ArbitratorSlotState.ACTIVE, ArbitratorSlotState.EVICTING}),
    ArbitratorSlotState.EVICTING: frozenset({ArbitratorSlotState.TERMINATED}),
    ArbitratorSlotState.TERMINATED: frozenset(),
}

_RESIDENCY_EVICTION_RANK: Mapping[SlotResidency, int] = {
    SlotResidency.JIT_TTL: 0,
    SlotResidency.MANUAL: 1,
    SlotResidency.PINNED: 2,
}

_MAX_STDERR_BYTES = 64 * 1024


def _append_bounded_bytes(buf: bytearray, data: bytes, limit: int = _MAX_STDERR_BYTES) -> None:
    if not data:
        return
    if len(data) >= limit:
        buf[:] = data[-limit:]
        return
    buf.extend(data)
    overflow = len(buf) - limit
    if overflow > 0:
        del buf[:overflow]


def _to_sdk_slot_state(state: ArbitratorSlotState) -> SdkSlotState:
    if state == ArbitratorSlotState.STARTING:
        return "loading"
    if state == ArbitratorSlotState.ACTIVE:
        return "busy"
    if state == ArbitratorSlotState.IDLE:
        return "idle"
    if state == ArbitratorSlotState.EVICTING:
        return "evicting"
    return "unloaded"


class SlotTransitionError(RuntimeError):
    """Raised when an invalid slot lifecycle transition is attempted."""


class InsufficientVramError(RuntimeError):
    """Raised when VRAM headroom cannot satisfy a request even after eligible evictions."""


class ManagedSlotProcess(Protocol):
    """Uniform interface over a Windows Per-Slot Job Object process or POSIX process group."""

    @property
    def pid(self) -> int: ...

    def read_stdout_line(self, timeout_sec: float = 15.0) -> str | None: ...

    def write_stdin_line(self, line: str) -> None: ...

    def close_stdin(self) -> None: ...

    def drain_stderr(self) -> str: ...

    def terminate_job(self, exit_code: int = 1) -> None: ...

    def wait(self, timeout_sec: float | None = None) -> int: ...

    def is_exited(self) -> bool: ...

    def close(self) -> None: ...


# =============================================================================
# Windows Per-Slot Job Object Primitive (Pure ctypes, Zero Orphans)
# =============================================================================

if sys.platform == "win32":
    from ctypes import wintypes

    _CREATE_SUSPENDED = 0x00000004
    _CREATE_UNICODE_ENVIRONMENT = 0x00000400
    _CREATE_NO_WINDOW = 0x08000000
    _STARTF_USESTDHANDLES = 0x00000100
    _HANDLE_FLAG_INHERIT = 0x00000001
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _WAIT_OBJECT_0 = 0x00000000
    _INFINITE = 0xFFFFFFFF
    _STD_INPUT_HANDLE = -10
    _STD_OUTPUT_HANDLE = -11
    _STD_ERROR_HANDLE = -12
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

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

    def _load_kernel32() -> ctypes.WinDLL:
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

        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeProcess.restype = wintypes.BOOL

        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        k32.CreatePipe.argtypes = [
            ctypes.POINTER(wintypes.HANDLE),
            ctypes.POINTER(wintypes.HANDLE),
            ctypes.POINTER(_SECURITY_ATTRIBUTES),
            wintypes.DWORD,
        ]
        k32.CreatePipe.restype = wintypes.BOOL

        k32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
        k32.SetHandleInformation.restype = wintypes.BOOL

        k32.GetStdHandle.argtypes = [wintypes.DWORD]
        k32.GetStdHandle.restype = wintypes.HANDLE

        k32.PeekNamedPipe.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
        ]
        k32.PeekNamedPipe.restype = wintypes.BOOL

        k32.ReadFile.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        k32.ReadFile.restype = wintypes.BOOL

        k32.WriteFile.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        k32.WriteFile.restype = wintypes.BOOL

        return k32

    def _build_unicode_env_block(env: Mapping[str, str]) -> ctypes.Array[ctypes.c_wchar]:
        items = sorted(env.items(), key=lambda pair: pair[0].upper())
        joined = "\0".join(f"{key}={value}" for key, value in items) + "\0\0"
        return ctypes.create_unicode_buffer(joined)

    class PerSlotJobProcess:
        """Win32 child process bound atomically to an exclusive `KILL_ON_JOB_CLOSE` Job Object."""

        def __init__(
            self,
            argv: Sequence[str],
            *,
            env: Mapping[str, str] | None = None,
            cwd: Path | str | None = None,
            enable_stdin: bool = False,
        ) -> None:
            self._k32 = _load_kernel32()
            self._lock = threading.RLock()
            self._stdin_lock = threading.Lock()
            self.h_job: int | None = None
            self.h_process: int | None = None
            self.h_stdin_write: int | None = None
            self.h_stdout_read: int | None = None
            self.h_stderr_read: int | None = None
            self._pid: int = 0
            self._stdout_buf = bytearray()
            self._stderr_buf = bytearray()
            self._eof = False
            self._terminated = False
            self._spawn(list(argv), env=env, cwd=cwd, enable_stdin=enable_stdin)

        @property
        def pid(self) -> int:
            return self._pid

        def _spawn(
            self,
            argv: list[str],
            *,
            env: Mapping[str, str] | None,
            cwd: Path | str | None,
            enable_stdin: bool = False,
        ) -> None:
            k32 = self._k32

            # 1. Create non-inheritable Job Object so child NEVER holds a handle to its own Job.
            job_sa = _SECURITY_ATTRIBUTES(
                nLength=ctypes.sizeof(_SECURITY_ATTRIBUTES),
                lpSecurityDescriptor=None,
                bInheritHandle=False,
            )
            h_job = k32.CreateJobObjectW(ctypes.byref(job_sa), None)
            if not h_job:
                raise OSError(f"CreateJobObjectW failed: WinError {ctypes.get_last_error()}")
            self.h_job = int(h_job)
            if not k32.SetHandleInformation(self.h_job, _HANDLE_FLAG_INHERIT, 0):
                err = ctypes.get_last_error()
                self.close()
                raise OSError(f"SetHandleInformation(h_job) failed: WinError {err}")

            ext_info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            ext_info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = k32.SetInformationJobObject(
                self.h_job,
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                ctypes.byref(ext_info),
                ctypes.sizeof(ext_info),
            )
            if not ok:
                err = ctypes.get_last_error()
                self.close()
                raise OSError(f"SetInformationJobObject(KILL_ON_JOB_CLOSE) failed: WinError {err}")

            # 2. Prevent parent's own std handles from leaking when bInheritHandles=True.
            for std_id in (_STD_INPUT_HANDLE, _STD_OUTPUT_HANDLE, _STD_ERROR_HANDLE):
                std_h = k32.GetStdHandle(std_id)
                if std_h and std_h != _INVALID_HANDLE_VALUE:
                    k32.SetHandleInformation(std_h, _HANDLE_FLAG_INHERIT, 0)

            pipe_sa = _SECURITY_ATTRIBUTES(
                nLength=ctypes.sizeof(_SECURITY_ATTRIBUTES),
                lpSecurityDescriptor=None,
                bInheritHandle=True,
            )
            out_r, out_w = wintypes.HANDLE(), wintypes.HANDLE()
            err_r, err_w = wintypes.HANDLE(), wintypes.HANDLE()
            if not k32.CreatePipe(ctypes.byref(out_r), ctypes.byref(out_w), ctypes.byref(pipe_sa), 0):
                err = ctypes.get_last_error()
                self.close()
                raise OSError(f"CreatePipe(stdout) failed: WinError {err}")
            if not k32.CreatePipe(ctypes.byref(err_r), ctypes.byref(err_w), ctypes.byref(pipe_sa), 0):
                err = ctypes.get_last_error()
                k32.CloseHandle(out_r)
                k32.CloseHandle(out_w)
                self.close()
                raise OSError(f"CreatePipe(stderr) failed: WinError {err}")

            k32.SetHandleInformation(out_r, _HANDLE_FLAG_INHERIT, 0)
            k32.SetHandleInformation(err_r, _HANDLE_FLAG_INHERIT, 0)
            if out_r.value is None or err_r.value is None:
                k32.CloseHandle(out_w)
                k32.CloseHandle(err_w)
                self.close()
                raise OSError("CreatePipe returned null read handle")
            self.h_stdout_read = int(out_r.value)
            self.h_stderr_read = int(err_r.value)

            in_r: wintypes.HANDLE | None = None
            if enable_stdin:
                in_r_tmp, in_w_tmp = wintypes.HANDLE(), wintypes.HANDLE()
                if not k32.CreatePipe(ctypes.byref(in_r_tmp), ctypes.byref(in_w_tmp), ctypes.byref(pipe_sa), 0):
                    err = ctypes.get_last_error()
                    k32.CloseHandle(out_w)
                    k32.CloseHandle(err_w)
                    self.close()
                    raise OSError(f"CreatePipe(stdin) failed: WinError {err}")
                if not k32.SetHandleInformation(in_w_tmp, _HANDLE_FLAG_INHERIT, 0):
                    err = ctypes.get_last_error()
                    k32.CloseHandle(in_r_tmp)
                    k32.CloseHandle(in_w_tmp)
                    k32.CloseHandle(out_w)
                    k32.CloseHandle(err_w)
                    self.close()
                    raise OSError(f"SetHandleInformation(stdin) failed: WinError {err}")
                if in_r_tmp.value is None or in_w_tmp.value is None:
                    k32.CloseHandle(in_r_tmp)
                    k32.CloseHandle(in_w_tmp)
                    k32.CloseHandle(out_w)
                    k32.CloseHandle(err_w)
                    self.close()
                    raise OSError("CreatePipe(stdin) returned null handle")
                in_r = in_r_tmp
                self.h_stdin_write = int(in_w_tmp.value)

            si = _STARTUPINFOW()
            si.cb = ctypes.sizeof(_STARTUPINFOW)
            si.dwFlags = _STARTF_USESTDHANDLES
            si.hStdInput = in_r if in_r is not None else None
            si.hStdOutput = out_w
            si.hStdError = err_w
            pi = _PROCESS_INFORMATION()

            cmdline_buf = ctypes.create_unicode_buffer(subprocess.list2cmdline(argv))
            env_buf = _build_unicode_env_block(env) if env is not None else None
            flags = _CREATE_SUSPENDED | _CREATE_NO_WINDOW
            if env_buf is not None:
                flags |= _CREATE_UNICODE_ENVIRONMENT
            cwd_str = str(cwd) if cwd is not None else None

            created = k32.CreateProcessW(
                None,
                cmdline_buf,
                None,
                None,
                True,
                flags,
                ctypes.byref(env_buf) if env_buf is not None else None,
                cwd_str,
                ctypes.byref(si),
                ctypes.byref(pi),
            )
            # Parent closes child-side pipe ends immediately so EOF detection works cleanly.
            k32.CloseHandle(out_w)
            k32.CloseHandle(err_w)
            if in_r is not None:
                k32.CloseHandle(in_r)

            if not created:
                err = ctypes.get_last_error()
                self.close()
                raise OSError(f"CreateProcessW(CREATE_SUSPENDED) failed: WinError {err}")

            self.h_process = int(pi.hProcess)
            self._pid = int(pi.dwProcessId)
            h_thread = int(pi.hThread)

            try:
                if not k32.AssignProcessToJobObject(self.h_job, self.h_process):
                    err = ctypes.get_last_error()
                    k32.TerminateProcess(self.h_process, 1)
                    raise OSError(f"AssignProcessToJobObject failed: WinError {err}")
                prev_suspend = k32.ResumeThread(h_thread)
                if prev_suspend == 0xFFFFFFFF:
                    err = ctypes.get_last_error()
                    k32.TerminateJobObject(self.h_job, 1)
                    raise OSError(f"ResumeThread failed: WinError {err}")
            except Exception:
                self.close()
                raise
            finally:
                k32.CloseHandle(h_thread)

        def _drain_stderr_locked(self) -> int:
            """Non-blockingly drain available stderr bytes into the bounded tail buffer."""
            h_err = self.h_stderr_read
            if h_err is None:
                return 0
            avail = wintypes.DWORD(0)
            total_drained = 0
            while True:
                ok = self._k32.PeekNamedPipe(h_err, None, 0, None, ctypes.byref(avail), None)
                if not ok or avail.value == 0:
                    break
                to_read = min(4096, int(avail.value))
                buf = ctypes.create_string_buffer(to_read)
                got = wintypes.DWORD(0)
                if not self._k32.ReadFile(h_err, buf, to_read, ctypes.byref(got), None) or got.value == 0:
                    break
                _append_bounded_bytes(self._stderr_buf, buf.raw[: got.value])
                total_drained += int(got.value)
            return total_drained

        def read_stdout_line(self, timeout_sec: float = 15.0) -> str | None:
            """Read one UTF-8 line from child stdout while continuously draining stderr."""
            deadline = time.monotonic() + max(0.0, timeout_sec)
            avail = wintypes.DWORD(0)
            read_bytes = wintypes.DWORD(0)

            while True:
                with self._lock:
                    drained_err = self._drain_stderr_locked()

                nl_idx = self._stdout_buf.find(b"\n")
                if nl_idx != -1:
                    raw = bytes(self._stdout_buf[:nl_idx])
                    del self._stdout_buf[: nl_idx + 1]
                    return raw.decode("utf-8", errors="replace").rstrip("\r")

                if self._eof:
                    if self._stdout_buf:
                        raw = bytes(self._stdout_buf)
                        self._stdout_buf.clear()
                        return raw.decode("utf-8", errors="replace").rstrip("\r")
                    return None

                with self._lock:
                    drained_err += self._drain_stderr_locked()
                    h_out = self.h_stdout_read
                    h_proc = self.h_process
                    if h_out is None:
                        self._eof = True
                        continue
                    ok = self._k32.PeekNamedPipe(h_out, None, 0, None, ctypes.byref(avail), None)
                    if not ok:
                        self._eof = True
                        continue
                    if avail.value > 0:
                        to_read = min(4096, int(avail.value))
                        chunk = ctypes.create_string_buffer(to_read)
                        ok_read = self._k32.ReadFile(h_out, chunk, to_read, ctypes.byref(read_bytes), None)
                        if not ok_read or read_bytes.value == 0:
                            self._eof = True
                            continue
                        self._stdout_buf.extend(chunk.raw[: read_bytes.value])
                        continue
                    exited = h_proc is None or self._k32.WaitForSingleObject(h_proc, 0) == _WAIT_OBJECT_0
                    if exited:
                        # Re-peek once after exit to ensure no remaining buffered bytes.
                        self._drain_stderr_locked()
                        ok2 = self._k32.PeekNamedPipe(h_out, None, 0, None, ctypes.byref(avail), None)
                        if not ok2 or avail.value == 0:
                            self._eof = True
                            continue

                if drained_err > 0:
                    continue
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for stdout line from slot PID {self._pid}")
                time.sleep(0.005)

        def write_stdin_line(self, line: str) -> None:
            """Write a single UTF-8 newline-terminated line to the child's stdin pipe."""
            data = (line if line.endswith("\n") else f"{line}\n").encode("utf-8")
            written = wintypes.DWORD(0)
            offset = 0
            total = len(data)
            with self._stdin_lock:
                while offset < total:
                    h_in = self.h_stdin_write
                    if h_in is None:
                        raise BrokenPipeError(f"stdin pipe is not open for slot PID {self._pid}")
                    chunk = data[offset:]
                    buf = ctypes.create_string_buffer(chunk, len(chunk))
                    ok = self._k32.WriteFile(h_in, buf, len(chunk), ctypes.byref(written), None)
                    if not ok:
                        err = ctypes.get_last_error()
                        if err in (109, 232):  # ERROR_BROKEN_PIPE / ERROR_NO_DATA
                            raise BrokenPipeError(
                                f"WriteFile(stdin) broken pipe for slot PID {self._pid}: WinError {err}"
                            )
                        raise OSError(err, f"WriteFile(stdin) failed for slot PID {self._pid}: WinError {err}")
                    if written.value == 0:
                        raise BrokenPipeError(f"WriteFile(stdin) wrote 0 bytes for slot PID {self._pid}")
                    offset += int(written.value)

        def close_stdin(self) -> None:
            """Idempotently close the parent write end of the child's stdin pipe (signals EOF)."""
            with self._stdin_lock:
                h_in = self.h_stdin_write
                if h_in is not None:
                    self.h_stdin_write = None
                    self._k32.CloseHandle(h_in)

        def drain_stderr(self) -> str:
            with self._lock:
                self._drain_stderr_locked()
                return self._stderr_buf.decode("utf-8", errors="replace").strip()

        def terminate_job(self, exit_code: int = 1) -> None:
            with self._lock:
                self._terminated = True
                if self.h_job is not None:
                    self._k32.TerminateJobObject(self.h_job, exit_code)
                if self.h_process is not None:
                    self._k32.WaitForSingleObject(self.h_process, 1000)

        def wait(self, timeout_sec: float | None = None) -> int:
            with self._lock:
                h_proc = self.h_process
                if h_proc is None:
                    return 0
                timeout_ms = _INFINITE if timeout_sec is None else max(0, int(timeout_sec * 1000))
                status = self._k32.WaitForSingleObject(h_proc, timeout_ms)
                if status != _WAIT_OBJECT_0:
                    raise TimeoutError(f"Timed out waiting for slot PID {self._pid} to exit")
                code = wintypes.DWORD(0)
                if self._k32.GetExitCodeProcess(h_proc, ctypes.byref(code)):
                    return int(code.value)
                return 0

        def is_exited(self) -> bool:
            with self._lock:
                if self.h_process is None:
                    return True
                return self._k32.WaitForSingleObject(self.h_process, 0) == _WAIT_OBJECT_0

        def close(self) -> None:
            with self._lock:
                for attr in ("h_stdout_read", "h_stderr_read", "h_process", "h_job"):
                    handle = getattr(self, attr, None)
                    if handle is not None:
                        self._k32.CloseHandle(handle)
                        setattr(self, attr, None)
            self.close_stdin()


class PosixSlotProcess:
    """POSIX process-group fallback for Linux/macOS CI with clean tree termination."""

    def __init__(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        cwd: Path | str | None = None,
        enable_stdin: bool = False,
    ) -> None:
        self._lock = threading.RLock()
        self._stdin_lock = threading.Lock()
        self._proc = subprocess.Popen(
            list(argv),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.PIPE if enable_stdin else subprocess.DEVNULL,
            env=dict(env) if env is not None else None,
            cwd=str(cwd) if cwd is not None else None,
            start_new_session=True,
        )
        self._stdout_buf = bytearray()
        self._stderr_buf = bytearray()
        self._eof = False
        self._stderr_eof = False

    @property
    def pid(self) -> int:
        return int(self._proc.pid)

    def _drain_stderr_nonblocking_locked(self) -> int:
        stderr = self._proc.stderr
        if stderr is None or self._stderr_eof or stderr.closed:
            return 0
        total = 0
        try:
            fd = stderr.fileno()
        except (ValueError, OSError):
            self._stderr_eof = True
            return 0
        while True:
            try:
                ready, _, _ = select.select([fd], [], [], 0.0)
            except (ValueError, OSError):
                self._stderr_eof = True
                break
            if not ready:
                break
            try:
                data = os.read(fd, 4096)
            except OSError:
                self._stderr_eof = True
                break
            if not data:
                self._stderr_eof = True
                break
            _append_bounded_bytes(self._stderr_buf, data)
            total += len(data)
        return total

    def read_stdout_line(self, timeout_sec: float = 15.0) -> str | None:
        deadline = time.monotonic() + max(0.0, timeout_sec)
        while True:
            with self._lock:
                self._drain_stderr_nonblocking_locked()

            nl_idx = self._stdout_buf.find(b"\n")
            if nl_idx != -1:
                raw = bytes(self._stdout_buf[:nl_idx])
                del self._stdout_buf[: nl_idx + 1]
                return raw.decode("utf-8", errors="replace").rstrip("\r")

            if self._eof:
                if self._stdout_buf:
                    raw = bytes(self._stdout_buf)
                    self._stdout_buf.clear()
                    return raw.decode("utf-8", errors="replace").rstrip("\r")
                return None

            with self._lock:
                stdout = self._proc.stdout
                stderr = self._proc.stderr
                if stdout is None or stdout.closed:
                    self._eof = True
                    continue
                try:
                    stdout_fd = stdout.fileno()
                except (ValueError, OSError):
                    self._eof = True
                    continue
                watch_fds = [stdout_fd]
                stderr_fd: int | None = None
                if stderr is not None and not self._stderr_eof and not stderr.closed:
                    try:
                        stderr_fd = stderr.fileno()
                        watch_fds.append(stderr_fd)
                    except (ValueError, OSError):
                        self._stderr_eof = True

            remaining = max(0.0, deadline - time.monotonic())
            try:
                ready, _, _ = select.select(watch_fds, [], [], min(0.05, remaining))
            except (ValueError, OSError):
                self._eof = True
                continue

            if ready:
                with self._lock:
                    if stderr_fd is not None and stderr_fd in ready and not self._stderr_eof:
                        stderr_stream = self._proc.stderr
                        if stderr_stream is not None and not stderr_stream.closed:
                            try:
                                err_data = os.read(stderr_fd, 4096)
                            except OSError:
                                self._stderr_eof = True
                            else:
                                if not err_data:
                                    self._stderr_eof = True
                                else:
                                    _append_bounded_bytes(self._stderr_buf, err_data)
                    if stdout_fd in ready:
                        stdout_stream = self._proc.stdout
                        if stdout_stream is None or stdout_stream.closed:
                            self._eof = True
                        else:
                            try:
                                data = os.read(stdout_fd, 4096)
                            except OSError:
                                self._eof = True
                            else:
                                if not data:
                                    self._eof = True
                                else:
                                    self._stdout_buf.extend(data)
                continue

            if self._proc.poll() is not None:
                with self._lock:
                    self._drain_stderr_nonblocking_locked()
                    stdout_stream = self._proc.stdout
                    if stdout_stream is not None and not stdout_stream.closed:
                        try:
                            fd_after = stdout_stream.fileno()
                            ready_after, _, _ = select.select([fd_after], [], [], 0.0)
                            if ready_after:
                                data = os.read(fd_after, 4096)
                                if data:
                                    self._stdout_buf.extend(data)
                                    continue
                        except (ValueError, OSError):
                            pass
                self._eof = True
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for stdout line from slot PID {self.pid}")

    def write_stdin_line(self, line: str) -> None:
        """Write a single UTF-8 newline-terminated line to the child's stdin pipe."""
        data = (line if line.endswith("\n") else f"{line}\n").encode("utf-8")
        with self._stdin_lock:
            stdin = self._proc.stdin
            if stdin is None or stdin.closed:
                raise BrokenPipeError(f"stdin pipe is not open for slot PID {self.pid}")
            try:
                stdin.write(data)
                stdin.flush()
            except ValueError as exc:
                raise BrokenPipeError(f"stdin pipe closed for slot PID {self.pid}") from exc

    def close_stdin(self) -> None:
        """Idempotently close the child's stdin pipe (signals EOF)."""
        with self._stdin_lock:
            stdin = self._proc.stdin
            if stdin is not None and not stdin.closed:
                try:
                    stdin.close()
                except OSError:
                    pass

    def drain_stderr(self) -> str:
        with self._lock:
            self._drain_stderr_nonblocking_locked()
            return self._stderr_buf.decode("utf-8", errors="replace").strip()

    def terminate_job(self, exit_code: int = 1) -> None:
        del exit_code
        with self._lock:
            if self._proc.poll() is None:
                try:
                    killpg = getattr(os, "killpg", None)
                    getpgid = getattr(os, "getpgid", None)
                    sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
                    if killpg is not None and getpgid is not None:
                        killpg(getpgid(self._proc.pid), sigkill)
                    else:
                        self._proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    self._proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                    self._proc.wait(timeout=1.0)

    def wait(self, timeout_sec: float | None = None) -> int:
        try:
            return int(self._proc.wait(timeout=timeout_sec))
        except subprocess.TimeoutExpired:
            raise TimeoutError(f"Timed out waiting for slot PID {self.pid} to exit") from None

    def is_exited(self) -> bool:
        return self._proc.poll() is not None

    def close(self) -> None:
        with self._lock:
            if self._proc.stdout is not None:
                self._proc.stdout.close()
            if self._proc.stderr is not None:
                self._proc.stderr.close()
        self.close_stdin()


def spawn_slot_process(
    argv: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    cwd: Path | str | None = None,
    enable_stdin: bool = False,
) -> ManagedSlotProcess:
    """Spawn a child process inside a Per-Slot Windows Job Object (or POSIX process group)."""
    if sys.platform == "win32":
        return PerSlotJobProcess(argv, env=env, cwd=cwd, enable_stdin=enable_stdin)
    return PosixSlotProcess(argv, env=env, cwd=cwd, enable_stdin=enable_stdin)


# =============================================================================
# Slot Job Manager & Single-Nucleus VRAM Arbitrator
# =============================================================================


class SlotJobBackend(Protocol):
    """Injectable process/Job-Object backend for Per-Slot worker lifecycle."""

    def spawn_slot(self, slot_id: str, model_id: str, estimated_vram_mib: float) -> int: ...

    def terminate_slot(self, slot_id: str) -> None: ...


class PerSlotJobManager:
    """Manages real Per-Slot Job Object processes with concurrent `<1.5s` termination."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._processes: dict[str, ManagedSlotProcess] = {}
        self._pending_commands: dict[str, tuple[list[str], Mapping[str, str] | None, Path | str | None, bool]] = {}

    def register_command(
        self,
        slot_id: str,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        cwd: Path | str | None = None,
        enable_stdin: bool = False,
    ) -> None:
        with self._lock:
            self._pending_commands[slot_id] = (list(argv), env, cwd, enable_stdin)

    def spawn_process_in_slot(
        self,
        slot_id: str,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        cwd: Path | str | None = None,
        enable_stdin: bool = False,
    ) -> ManagedSlotProcess:
        proc = spawn_slot_process(argv, env=env, cwd=cwd, enable_stdin=enable_stdin)
        with self._lock:
            self._processes[slot_id] = proc
        return proc

    def attach_process(self, slot_id: str, proc: ManagedSlotProcess) -> None:
        with self._lock:
            self._processes[slot_id] = proc

    def get_process(self, slot_id: str) -> ManagedSlotProcess | None:
        with self._lock:
            return self._processes.get(slot_id)

    def spawn_slot(self, slot_id: str, model_id: str, estimated_vram_mib: float) -> int:
        del model_id, estimated_vram_mib
        with self._lock:
            spec = self._pending_commands.pop(slot_id, None)
        if spec is None:
            return 0
        argv, env, cwd, enable_stdin = spec
        proc = self.spawn_process_in_slot(slot_id, argv, env=env, cwd=cwd, enable_stdin=enable_stdin)
        return proc.pid

    def terminate_slot(self, slot_id: str) -> None:
        with self._lock:
            proc = self._processes.pop(slot_id, None)
            self._pending_commands.pop(slot_id, None)
        if proc is not None:
            try:
                proc.terminate_job(1)
            finally:
                proc.close()

    def terminate_all(self) -> tuple[str, ...]:
        with self._lock:
            items = list(self._processes.items())
            self._processes.clear()
            self._pending_commands.clear()
        if not items:
            return ()

        def _kill(item: tuple[str, ManagedSlotProcess]) -> str:
            slot_id, proc = item
            try:
                proc.terminate_job(1)
            finally:
                proc.close()
            return slot_id

        if len(items) == 1:
            return (_kill(items[0]),)
        with ThreadPoolExecutor(max_workers=min(8, len(items))) as pool:
            return tuple(pool.map(_kill, items))


@dataclass(slots=True)
class ManagedSlot:
    """In-memory ledger entry for a single Per-Slot worker bound to its own Job Object."""

    slot_id: str
    model_id: str
    pid: int
    estimated_vram_mib: float
    residency: SlotResidency
    priority: SlotPriority
    capability: str = CapabilitySlot.ASR_BATCH
    state: ArbitratorSlotState = ArbitratorSlotState.STARTING
    active_leases: int = 0
    last_used_at: float = 0.0
    history: list[ArbitratorSlotState] = field(default_factory=list)

    def transition(self, next_state: ArbitratorSlotState) -> None:
        if next_state not in _ALLOWED_SLOT_TRANSITIONS[self.state]:
            raise SlotTransitionError(f"Slot {self.slot_id}: invalid transition {self.state} -> {next_state}")
        self.history.append(next_state)
        self.state = next_state

    def to_dict(self) -> dict[str, object]:
        return {
            "slot_id": self.slot_id,
            "capability": self.capability,
            "model_id": self.model_id,
            "pid": self.pid,
            "estimated_vram_mib": self.estimated_vram_mib,
            "residency": self.residency.value,
            "priority": self.priority.name,
            "state": _to_sdk_slot_state(self.state),
            "active_leases": self.active_leases,
            "last_used_at": self.last_used_at,
        }


@dataclass(frozen=True, slots=True)
class AcquireResult:
    """Outcome of an arbitrator `acquire_slot` call."""

    slot: ManagedSlot
    reused: bool
    evicted_slot_ids: tuple[str, ...]
    budget_after: VramBudgetSnapshot
    overflow_alerts: tuple[SysmemOverflowAlert, ...] = ()


@dataclass(frozen=True, slots=True)
class PanicFreeResult:
    """Outcome of `panic_free_vram()` deterministic slot teardown."""

    evicted_slot_ids: tuple[str, ...]
    terminated_pids: tuple[int, ...]
    elapsed_ms: float
    orphans_remaining: int

    def to_dict(self) -> dict[str, object]:
        return {
            "evicted_slot_ids": list(self.evicted_slot_ids),
            "terminated_pids": list(self.terminated_pids),
            "elapsed_ms": self.elapsed_ms,
            "orphans_remaining": self.orphans_remaining,
        }


@dataclass(frozen=True, slots=True)
class VramStatusSnapshot:
    """Combined hardware telemetry + managed slot status returned by `GET /internal/vram/status`."""

    telemetry: HardwareTelemetrySnapshot
    budget: VramBudgetSnapshot
    slots: tuple[ManagedSlot, ...]
    active_slot_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "telemetry": self.telemetry.to_dict(),
            "budget": self.budget.to_dict(),
            "active_slots": list(self.active_slot_ids),
            "slots": [slot.to_dict() for slot in self.slots],
        }


SlotEventCallback = Callable[[GatewayEventKind, SlotStateChangedEvent | VramTelemetryEvent], None]


class VramArbitrator:
    """Single-nucleus L1 VRAM arbitrator enforcing WDDM headroom, Per-Slot isolation, and eviction order."""

    def __init__(
        self,
        job_backend: SlotJobBackend | None = None,
        telemetry: TelemetryBackend | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        wddm_min_margin_mib: float = DEFAULT_WDDM_MIN_MARGIN_MIB,
        wddm_margin_ratio: float = DEFAULT_WDDM_MARGIN_RATIO,
        sysmem_overflow_threshold_mib: float = DEFAULT_SYSMEM_OVERFLOW_THRESHOLD_MIB,
        on_event: SlotEventCallback | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._jobs: SlotJobBackend = job_backend if job_backend is not None else PerSlotJobManager()
        self._telemetry: TelemetryBackend = telemetry if telemetry is not None else HardwareTelemetryProvider()
        self._clock = clock
        self._min_margin_mib = wddm_min_margin_mib
        self._margin_ratio = wddm_margin_ratio
        self._sysmem_threshold_mib = sysmem_overflow_threshold_mib
        self._on_event = on_event
        self._slots: dict[str, ManagedSlot] = {}
        self._seq = 0

    @property
    def job_backend(self) -> SlotJobBackend:
        return self._jobs

    @property
    def telemetry(self) -> TelemetryBackend:
        return self._telemetry

    @property
    def slots(self) -> Mapping[str, ManagedSlot]:
        with self._lock:
            return dict(self._slots)

    def _emit_slot_state(self, slot: ManagedSlot) -> None:
        if self._on_event is None:
            return
        event = SlotStateChangedEvent(
            timestamp_utc=utc_now_iso(),
            slot_id=slot.slot_id,
            capability=slot.capability,
            state=_to_sdk_slot_state(slot.state),
            active_leases=slot.active_leases,
            event_type=GatewayEventKind.SLOT_STATE_CHANGED,
        )
        self._on_event(GatewayEventKind.SLOT_STATE_CHANGED, event)

    def _live_slots(self) -> list[ManagedSlot]:
        return [s for s in self._slots.values() if s.state != ArbitratorSlotState.TERMINATED]

    def _compute_budget_and_alerts(self) -> tuple[VramBudgetSnapshot, tuple[SysmemOverflowAlert, ...]]:
        global_mem = self._telemetry.read_global_vram_mib()
        live = self._live_slots()
        live_pids = [s.pid for s in live if s.pid > 0]
        proc_mem = self._telemetry.read_process_vram_mib(live_pids) if live_pids else {}

        managed_used_mib = 0.0
        for slot in live:
            pm = proc_mem.get(slot.pid)
            managed_used_mib += (
                pm.dedicated_mib if pm is not None and pm.dedicated_bytes > 0 else slot.estimated_vram_mib
            )

        external_used_mib = max(0.0, round(global_mem.used_mib - managed_used_mib, 2))
        budget = evaluate_vram_budget(
            total_vram_mib=global_mem.total_mib,
            external_used_mib=external_used_mib,
            managed_used_mib=managed_used_mib,
            min_margin_mib=self._min_margin_mib,
            ratio=self._margin_ratio,
        )
        alerts = tuple(
            detect_sysmem_overflow(
                proc_mem,
                managed_pids=live_pids,
                threshold_mib=self._sysmem_threshold_mib,
            )
        )
        return budget, alerts

    def _eviction_candidates(self) -> list[ManagedSlot]:
        """Return evictable IDLE non-PINNED slots sorted by (residency, lowest priority, oldest LRU)."""
        eligible = [
            slot
            for slot in self._slots.values()
            if (
                slot.state == ArbitratorSlotState.IDLE
                and slot.active_leases == 0
                and slot.residency != SlotResidency.PINNED
            )
        ]
        eligible.sort(
            key=lambda s: (
                _RESIDENCY_EVICTION_RANK.get(s.residency, 0),
                -int(s.priority),
                s.last_used_at,
                s.slot_id,
            )
        )
        return eligible

    def _evict_slot_locked(self, slot: ManagedSlot) -> None:
        if slot.state == ArbitratorSlotState.TERMINATED:
            return
        if slot.state == ArbitratorSlotState.STARTING:
            self._jobs.terminate_slot(slot.slot_id)
            slot.active_leases = 0
            slot.transition(ArbitratorSlotState.TERMINATED)
            self._emit_slot_state(slot)
            return
        slot.transition(ArbitratorSlotState.EVICTING)
        self._emit_slot_state(slot)
        self._jobs.terminate_slot(slot.slot_id)
        slot.active_leases = 0
        slot.transition(ArbitratorSlotState.TERMINATED)
        self._emit_slot_state(slot)

    def acquire_slot(
        self,
        model_id: str,
        estimated_vram_mib: float,
        *,
        capability: str = CapabilitySlot.ASR_BATCH,
        priority: SlotPriority = SlotPriority.P1_EXTERNAL_API,
        residency: SlotResidency = SlotResidency.JIT_TTL,
        allow_reuse: bool = True,
        spawn_fn: Callable[[str], int] | None = None,
    ) -> AcquireResult:
        """Acquire or reuse a managed slot, evicting lower-priority IDLE slots if needed."""
        if estimated_vram_mib < 0:
            raise ValueError("estimated_vram_mib must be non-negative")

        with self._lock:
            now = self._clock()

            # 1. Zero-reload reuse when the same model is already live (ACTIVE or IDLE).
            if allow_reuse:
                for existing in self._slots.values():
                    if existing.model_id == model_id and existing.state in {
                        ArbitratorSlotState.ACTIVE,
                        ArbitratorSlotState.IDLE,
                    }:
                        if existing.state == ArbitratorSlotState.IDLE:
                            existing.transition(ArbitratorSlotState.ACTIVE)
                        existing.active_leases += 1
                        existing.last_used_at = now
                        if priority < existing.priority:
                            existing.priority = priority
                        self._emit_slot_state(existing)
                        budget, alerts = self._compute_budget_and_alerts()
                        return AcquireResult(
                            slot=existing,
                            reused=True,
                            evicted_slot_ids=(),
                            budget_after=budget,
                            overflow_alerts=alerts,
                        )

            # 2. Check current headroom; deterministically evict eligible IDLE slots until it fits.
            evicted: list[str] = []
            budget, alerts = self._compute_budget_and_alerts()
            if estimated_vram_mib > 0 and budget.net_available_mib < estimated_vram_mib:
                for candidate in self._eviction_candidates():
                    self._evict_slot_locked(candidate)
                    evicted.append(candidate.slot_id)
                    budget, alerts = self._compute_budget_and_alerts()
                    if budget.net_available_mib >= estimated_vram_mib:
                        break

            if estimated_vram_mib > 0 and budget.net_available_mib < estimated_vram_mib:
                raise InsufficientVramError(
                    f"Cannot fit {model_id!r} ({estimated_vram_mib:.1f} MiB): "
                    f"net available {budget.net_available_mib:.1f} MiB "
                    f"(WDDM margin {budget.wddm_safety_margin_mib:.1f} MiB, "
                    f"external {budget.external_used_mib:.1f} MiB)"
                )

            # 3. Spawn new Per-Slot worker.
            self._seq += 1
            slot_id = f"slot-{self._seq:03d}"
            slot = ManagedSlot(
                slot_id=slot_id,
                capability=capability,
                model_id=model_id,
                pid=0,
                estimated_vram_mib=estimated_vram_mib,
                residency=residency,
                priority=priority,
                state=ArbitratorSlotState.STARTING,
                active_leases=0,
                last_used_at=now,
                history=[ArbitratorSlotState.STARTING],
            )
            self._slots[slot_id] = slot
            self._emit_slot_state(slot)
            try:
                pid = (
                    spawn_fn(slot_id)
                    if spawn_fn is not None
                    else self._jobs.spawn_slot(slot_id, model_id, estimated_vram_mib)
                )
            except Exception:
                slot.transition(ArbitratorSlotState.TERMINATED)
                self._emit_slot_state(slot)
                raise

            slot.pid = int(pid)
            slot.active_leases = 1
            slot.transition(ArbitratorSlotState.ACTIVE)
            self._emit_slot_state(slot)
            budget_after, alerts_after = self._compute_budget_and_alerts()
            return AcquireResult(
                slot=slot,
                reused=False,
                evicted_slot_ids=tuple(evicted),
                budget_after=budget_after,
                overflow_alerts=alerts_after,
            )

    def release_slot(self, slot_id: str, *, evict_immediately: bool = False) -> ManagedSlot:
        """Release one lease; transitions ACTIVE -> IDLE when `active_leases` hits 0."""
        with self._lock:
            slot = self._slots.get(slot_id)
            if slot is None:
                raise KeyError(f"Unknown slot_id: {slot_id!r}")
            if slot.state == ArbitratorSlotState.TERMINATED:
                return slot
            if slot.state != ArbitratorSlotState.ACTIVE or slot.active_leases <= 0:
                raise SlotTransitionError(f"Slot {slot_id} is not ACTIVE with an open lease (state={slot.state})")
            slot.active_leases -= 1
            slot.last_used_at = self._clock()
            if slot.active_leases == 0:
                slot.transition(ArbitratorSlotState.IDLE)
                self._emit_slot_state(slot)
                if evict_immediately:
                    self._evict_slot_locked(slot)
            return slot

    def evict_slot(self, slot_id: str) -> bool:
        """Deterministically evict a single managed slot by terminating its Job Object."""
        with self._lock:
            slot = self._slots.get(slot_id)
            if slot is None or slot.state == ArbitratorSlotState.TERMINATED:
                return False
            self._evict_slot_locked(slot)
            return True

    def panic_free_vram(self) -> PanicFreeResult:
        """Terminate EVERY live Per-Slot Job Object (including ACTIVE and PINNED slots) in `<1.5s`."""
        t0 = time.perf_counter()
        with self._lock:
            live = list(self._live_slots())
            evicted_ids: list[str] = []
            terminated_pids: list[int] = []
            for slot in live:
                if slot.pid > 0:
                    terminated_pids.append(slot.pid)
                self._evict_slot_locked(slot)
                evicted_ids.append(slot.slot_id)

        # Also clean up any unmanaged processes still tracked by PerSlotJobManager.
        if isinstance(self._jobs, PerSlotJobManager):
            extra = self._jobs.terminate_all()
            for slot_id in extra:
                if slot_id not in evicted_ids:
                    evicted_ids.append(slot_id)

        orphans = 0
        for pid in terminated_pids:
            if pid > 0 and pid != os.getpid() and psutil.pid_exists(pid):
                try:
                    proc = psutil.Process(pid)
                    if proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE:
                        orphans += 1
                except psutil.Error:
                    pass

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return PanicFreeResult(
            evicted_slot_ids=tuple(evicted_ids),
            terminated_pids=tuple(terminated_pids),
            elapsed_ms=elapsed_ms,
            orphans_remaining=orphans,
        )

    def status_snapshot(self) -> VramStatusSnapshot:
        """Collect current hardware VRAM telemetry combined with live managed slots."""
        with self._lock:
            live = tuple(self._live_slots())
            live_ids = tuple(s.slot_id for s in live)
            live_pids = tuple(s.pid for s in live if s.pid > 0)
            managed_ledger = round(sum(s.estimated_vram_mib for s in live), 2)
            budget, alerts = self._compute_budget_and_alerts()

        if isinstance(self._telemetry, HardwareTelemetryProvider):
            hw_snap = self._telemetry.sample(
                managed_pids=live_pids,
                managed_ledger_mib=managed_ledger,
            )
        else:
            global_reading = self._telemetry.read_global_vram_mib()
            proc_map = self._telemetry.read_process_vram_mib(live_pids) if live_pids else {}
            shared_mb = int(round(sum(pm.shared_mib for pm in proc_map.values())))
            hw_snap = HardwareTelemetrySnapshot(
                timestamp_utc=utc_now_iso(),
                available=global_reading.available,
                backend=global_reading.backend,
                gpu_name=global_reading.gpu_name,
                driver_version=global_reading.driver_version,
                dedicated_total_mb=int(round(global_reading.total_mib)),
                dedicated_used_mb=int(round(global_reading.used_mib)),
                dedicated_free_mb=int(round(global_reading.free_mib)),
                shared_used_mb=shared_mb,
                gpu_util_percent=global_reading.gpu_util_percent,
                wddm_safety_margin_mb=int(round(budget.wddm_safety_margin_mib)),
                net_available_mb=int(round(budget.net_available_mib)),
                process_memory=tuple(proc_map.values()),
                overflow_alerts=alerts,
            )

        return VramStatusSnapshot(
            telemetry=hw_snap,
            budget=budget,
            slots=live,
            active_slot_ids=live_ids,
        )
