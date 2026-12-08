"""Native Qt Widgets tray, single-instance mutex, control pipe IPC, and runtime state lifecycle.

Provides the minimal L0 desktop shell lifecycle required for installed `wield`,
`wield-dev`, and `wield-dev-test` channels:
- Single-instance Windows named mutex (`Local\\WieldSingleInstance-<channel>`)
- User-scoped UTF-8 NDJSON control pipe (`QLocalServer` + `UserAccessOption`,
  `\\\\.\\pipe\\wield-ctrl-<sha256(user:channel)[:12]>`, strictly zero `pickle`)
- `--background` (quiet start directly into `QSystemTrayIcon`, no main window)
- `--quit-for-update` (graceful shutdown handshake returning `0`, `3` busy, or `5` unreachable)
- Secondary-instance activation with `AllowSetForegroundWindow(primary_pid)`
- Atomic `run/runtime-window.json` and `run/running-instance.json` state files
- Quiet-test safety (`WIELD_QUIET=1` / `QT_QPA_PLATFORM=offscreen` never touches
  real channel mutexes, system tray, or OS state unless explicitly injected)
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import ctypes
from dataclasses import dataclass
from datetime import UTC, datetime
import getpass
import hashlib
import json
import logging
import os
from pathlib import Path
import sys
import time
from typing import Any

from wield.core.logging_setup import APP_LOG_FILENAME, close_app_logging, configure_app_logging
from wield.core.paths import Channel, WieldPaths, atomic_write_text, resolve_paths
from wield.version import __version__

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_BUSY = 3
EXIT_PIPE_UNREACHABLE = 5

_logger = logging.getLogger("wield.core.lifecycle")

MAX_CONTROL_FRAME_BYTES = 65_536
_ERROR_ALREADY_EXISTS = 183
_SYNCHRONIZE = 0x00100000

CHANNEL_DISPLAY_NAMES: Mapping[Channel, str] = {
    "wield": "WIELD",
    "wield-dev": "WIELD Dev",
    "wield-dev-test": "WIELD Dev Test",
}

CHANNEL_AUMIDS: Mapping[Channel, str] = {
    "wield": "io.github.chialecode.wield",
    "wield-dev": "io.github.chialecode.wield-dev",
    "wield-dev-test": "io.github.chialecode.wield-dev-test",
}


class ControlFrameError(ValueError):
    """Raised when a control-plane NDJSON frame is malformed or unsafe."""


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 Z format."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_quiet_test_mode(env: Mapping[str, str] | None = None) -> bool:
    """Return True when running under automated quiet/offscreen test constraints."""
    effective = env if env is not None else os.environ
    if effective.get("WIELD_QUIET", "").strip() == "1":
        return True
    return effective.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"


def channel_display_name(channel: Channel) -> str:
    """Return the user-facing window/tray title for `channel`."""
    return CHANNEL_DISPLAY_NAMES[channel]


def channel_aumid(channel: Channel) -> str:
    """Return the Windows AppUserModelID for `channel`."""
    return CHANNEL_AUMIDS[channel]


def mutex_name_for_channel(channel: Channel) -> str:
    """Return the per-session Windows single-instance named mutex for `channel`."""
    return f"Local\\WieldSingleInstance-{channel}"


def _resolve_username(username: str | None = None, env: Mapping[str, str] | None = None) -> str:
    if username is not None and username.strip():
        return username.strip().lower()
    effective = env if env is not None else os.environ
    for key in ("USERNAME", "USER"):
        raw = effective.get(key, "").strip()
        if raw:
            return raw.lower()
    try:
        detected = getpass.getuser().strip()
        if detected:
            return detected.lower()
    except OSError:
        pass
    return "user"


def control_pipe_name(
    channel: Channel,
    *,
    username: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Return the deterministic `QLocalServer` server name `wield-ctrl-<hash12>`."""
    user = _resolve_username(username=username, env=env)
    digest = hashlib.sha256(f"{user}:{channel}".encode()).hexdigest()[:12]
    return f"wield-ctrl-{digest}"


def control_pipe_full_path(
    channel: Channel,
    *,
    username: str | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> str:
    """Return the platform pipe path (`\\\\.\\pipe\\wield-ctrl-<hash12>` on Windows)."""
    name = control_pipe_name(channel, username=username, env=env)
    plat = platform if platform is not None else sys.platform
    if plat == "win32":
        return f"\\\\.\\pipe\\{name}"
    return name


def resolve_launcher_exe(env: Mapping[str, str] | None = None) -> Path | None:
    """Return the launcher executable path exported via `WIELD_LAUNCHER_EXE`, if any."""
    effective = env if env is not None else os.environ
    raw = effective.get("WIELD_LAUNCHER_EXE", "").strip()
    if not raw:
        return None
    return Path(raw).expanduser()


def resolve_runtime_version(
    *,
    launcher_exe: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve the active app version (env override -> installed VERSION.txt -> package version)."""
    effective = env if env is not None else os.environ
    override = effective.get("WIELD_APP_VERSION", "").strip()
    if override:
        return override
    effective_launcher = launcher_exe if launcher_exe is not None else resolve_launcher_exe(effective)
    if effective_launcher is not None:
        ver_file = effective_launcher.parent / "VERSION.txt"
        if ver_file.is_file():
            try:
                first_line = ver_file.read_text(encoding="utf-8").splitlines()[0].strip()
                if first_line:
                    return first_line
            except (OSError, IndexError):
                pass
    return __version__


def resolve_channel_icon_path(
    channel: Channel,
    *,
    launcher_exe: Path | None = None,
    repo_root: Path | None = None,
) -> Path | None:
    """Locate the channel `.ico` or `.png` asset in an installed tree or source checkout."""
    stem = "icon" if channel == "wield" else "icon-dev"
    candidates: list[Path] = []
    if launcher_exe is not None:
        base = launcher_exe.parent
        candidates.extend(
            [
                base / "assets" / f"{stem}.ico",
                base / "assets" / f"{stem}.png",
                base / f"{stem}.ico",
                base / f"{stem}.png",
            ]
        )

    effective_repo = repo_root
    if effective_repo is None:
        here = Path(__file__).resolve()
        for parent in here.parents:
            if (parent / "packaging" / "assets").is_dir():
                effective_repo = parent
                break
    if effective_repo is not None:
        candidates.extend(
            [
                effective_repo / "packaging" / "assets" / f"{stem}.ico",
                effective_repo / "packaging" / "assets" / f"{stem}.png",
            ]
        )

    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


# ---------------------------------------------------------------------------
# UTF-8 NDJSON control-plane codec (strictly zero pickle)
# ---------------------------------------------------------------------------


def encode_control_frame(
    payload: Mapping[str, Any],
    *,
    max_bytes: int = MAX_CONTROL_FRAME_BYTES,
) -> bytes:
    """Serialize a JSON mapping into a single LF-terminated UTF-8 NDJSON frame."""
    if not isinstance(payload, Mapping):
        raise ControlFrameError("control frame payload must be a JSON object mapping")
    try:
        serialized = json.dumps(dict(payload), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ControlFrameError(f"failed to serialize control frame: {exc}") from exc
    if "\n" in serialized or "\r" in serialized:
        raise ControlFrameError("serialized control frame must not contain raw line breaks")
    raw = (serialized + "\n").encode("utf-8")
    if len(raw) > max_bytes:
        raise ControlFrameError(f"control frame exceeds max size ({len(raw)} > {max_bytes} bytes)")
    return raw


def decode_control_frame(
    raw_line: bytes | str,
    *,
    max_bytes: int = MAX_CONTROL_FRAME_BYTES,
) -> dict[str, Any]:
    """Decode and validate a single UTF-8 NDJSON control frame (rejects binary/pickle)."""
    if isinstance(raw_line, bytes):
        if len(raw_line) > max_bytes:
            raise ControlFrameError(f"control frame exceeds max size ({len(raw_line)} > {max_bytes} bytes)")
        if b"\x00" in raw_line:
            raise ControlFrameError("control frame contains NUL byte")
        try:
            text = raw_line.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ControlFrameError(f"control frame is not valid UTF-8: {exc}") from exc
    else:
        if len(raw_line.encode("utf-8")) > max_bytes:
            raise ControlFrameError("control frame exceeds max size")
        if "\x00" in raw_line:
            raise ControlFrameError("control frame contains NUL character")
        text = raw_line

    stripped = text.strip()
    if not stripped:
        raise ControlFrameError("empty control frame")
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise ControlFrameError(f"invalid JSON control frame: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ControlFrameError("control frame root must be a JSON object")
    if "type" in parsed:
        if not isinstance(parsed["type"], str) or not parsed["type"].strip():
            raise ControlFrameError("control request 'type' must be a non-empty string")
    elif "ok" in parsed:
        if not isinstance(parsed["ok"], bool):
            raise ControlFrameError("control response 'ok' must be a boolean")
    else:
        raise ControlFrameError("control frame must include 'type' or 'ok'")
    return parsed


# ---------------------------------------------------------------------------
# Runtime discovery & window-state atomic JSON files
# ---------------------------------------------------------------------------


def build_runtime_window_payload(
    *,
    pid: int,
    launcher_pid: int,
    channel: Channel,
    window_open: bool,
    updated_at: str | None = None,
) -> dict[str, Any]:
    """Build the camelCase schema for `run/runtime-window.json`."""
    return {
        "pid": int(pid),
        "launcherPid": int(launcher_pid),
        "channel": channel,
        "windowOpen": bool(window_open),
        "updatedAt": updated_at if updated_at is not None else utc_now_iso(),
    }


def build_running_instance_payload(
    *,
    pid: int,
    launcher_pid: int,
    channel: Channel,
    version: str,
    exec_path: str,
) -> dict[str, Any]:
    """Build the camelCase schema for `run/running-instance.json`."""
    return {
        "pid": int(pid),
        "launcherPid": int(launcher_pid),
        "channel": channel,
        "version": str(version),
        "execPath": str(exec_path),
    }


def write_runtime_window_state(
    paths: WieldPaths,
    *,
    pid: int,
    launcher_pid: int,
    window_open: bool,
    updated_at: str | None = None,
) -> Path:
    """Atomically write `run/runtime-window.json`."""
    payload = build_runtime_window_payload(
        pid=pid,
        launcher_pid=launcher_pid,
        channel=paths.channel,
        window_open=window_open,
        updated_at=updated_at,
    )
    target = paths.run / "runtime-window.json"
    atomic_write_text(target, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return target


def write_running_instance_state(
    paths: WieldPaths,
    *,
    pid: int,
    launcher_pid: int,
    version: str,
    exec_path: str,
) -> Path:
    """Atomically write `run/running-instance.json`."""
    payload = build_running_instance_payload(
        pid=pid,
        launcher_pid=launcher_pid,
        channel=paths.channel,
        version=version,
        exec_path=exec_path,
    )
    target = paths.run / "running-instance.json"
    atomic_write_text(target, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return target


def clear_runtime_state_on_exit(
    paths: WieldPaths,
    *,
    pid: int,
    launcher_pid: int,
) -> None:
    """Mark `windowOpen=false` and remove `run/running-instance.json` if owned by `pid`."""
    try:
        write_runtime_window_state(paths, pid=pid, launcher_pid=launcher_pid, window_open=False)
    except OSError:
        pass
    instance_file = paths.run / "running-instance.json"
    if not instance_file.is_file():
        return
    try:
        current = json.loads(instance_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if isinstance(current, dict) and current.get("pid") == pid:
        try:
            instance_file.unlink(missing_ok=True)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Win32 primitives (ctypes only; safe no-op on non-Windows)
# ---------------------------------------------------------------------------


def win32_mutex_exists(mutex_name: str) -> bool:
    """Return True if a Windows named mutex with `mutex_name` currently exists."""
    if sys.platform != "win32":
        return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    open_mutex = kernel32.OpenMutexW
    open_mutex.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
    open_mutex.restype = ctypes.c_void_p
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [ctypes.c_void_p]
    close_handle.restype = ctypes.c_int
    handle = open_mutex(_SYNCHRONIZE, False, mutex_name)
    if handle:
        close_handle(handle)
        return True
    return False


class SingleInstanceMutex:
    """Cross-platform wrapper around a Windows named single-instance mutex."""

    def __init__(self, name: str, *, enabled: bool = True) -> None:
        self.name = name
        self._enabled = enabled and sys.platform == "win32"
        self._handle: int | None = None

    def acquire(self) -> bool:
        """Attempt to claim ownership of the named mutex; return False if already held."""
        if not self._enabled or sys.platform != "win32":
            return True
        if self._handle is not None:
            return True
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create_mutex = kernel32.CreateMutexW
        create_mutex.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        create_mutex.restype = ctypes.c_void_p
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [ctypes.c_void_p]
        close_handle.restype = ctypes.c_int

        ctypes.set_last_error(0)
        handle = create_mutex(None, False, self.name)
        last_err = int(ctypes.get_last_error())
        if not handle:
            return False
        if last_err == _ERROR_ALREADY_EXISTS:
            close_handle(handle)
            return False
        self._handle = int(handle)
        return True

    def release(self) -> None:
        """Release and close the owned mutex handle."""
        if self._handle is None or sys.platform != "win32":
            return
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            close_handle = kernel32.CloseHandle
            close_handle.argtypes = [ctypes.c_void_p]
            close_handle.restype = ctypes.c_int
            close_handle(ctypes.c_void_p(self._handle))
        finally:
            self._handle = None


def allow_set_foreground_window(primary_pid: int) -> bool:
    """Grant foreground activation right to `primary_pid` on Windows."""
    if sys.platform != "win32" or primary_pid <= 0 or is_quiet_test_mode():
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        func = user32.AllowSetForegroundWindow
        func.argtypes = [ctypes.c_uint32]
        func.restype = ctypes.c_int
        return bool(func(int(primary_pid)))
    except OSError:
        return False


def set_process_aumid(aumid: str) -> bool:
    """Set the Windows process AppUserModelID for independent taskbar grouping."""
    if sys.platform != "win32" or is_quiet_test_mode():
        return False
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        func = shell32.SetCurrentProcessExplicitAppUserModelID
        func.argtypes = [ctypes.c_wchar_p]
        func.restype = ctypes.c_long
        return int(func(aumid)) == 0
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Control-plane client (`QLocalSocket`) and server (`QLocalServer`)
# ---------------------------------------------------------------------------


def _ensure_qt_core_app() -> Any:
    from PySide6.QtCore import QCoreApplication

    app = QCoreApplication.instance()
    if app is None:
        app = QCoreApplication([])
    return app


def send_control_frames(
    pipe_name: str,
    frames: list[Mapping[str, Any]],
    *,
    connect_timeout_ms: int = 800,
    io_timeout_ms: int = 2500,
    max_connect_attempts: int = 6,
) -> list[dict[str, Any]] | None:
    """Send one or more NDJSON requests over `QLocalSocket`; return replies or None if unreachable."""
    _ensure_qt_core_app()
    from PySide6.QtNetwork import QLocalSocket

    encoded = [encode_control_frame(frame) for frame in frames]
    sock = QLocalSocket()
    connected = False
    for attempt in range(max_connect_attempts):
        sock.abort()
        sock.connectToServer(pipe_name)
        if sock.waitForConnected(connect_timeout_ms):
            connected = True
            break
        if attempt + 1 < max_connect_attempts:
            time.sleep(0.05)

    if not connected:
        return None

    replies: list[dict[str, Any]] = []
    buf = bytearray()
    try:
        for raw_frame in encoded:
            written = sock.write(raw_frame)
            if written == -1 or not sock.waitForBytesWritten(io_timeout_ms):
                return None
            deadline = time.monotonic() + (io_timeout_ms / 1000.0)
            got_reply = False
            while time.monotonic() < deadline:
                if sock.bytesAvailable() > 0 or sock.waitForReadyRead(100):
                    buf.extend(bytes(sock.readAll().data()))
                    nl = buf.find(b"\n")
                    if nl != -1:
                        line = bytes(buf[:nl])
                        del buf[: nl + 1]
                        replies.append(decode_control_frame(line))
                        got_reply = True
                        break
                elif sock.state() != QLocalSocket.LocalSocketState.ConnectedState:
                    break
            if not got_reply:
                return None
    except ControlFrameError:
        return None
    finally:
        sock.disconnectFromServer()
        if sock.state() != QLocalSocket.LocalSocketState.UnconnectedState:
            sock.waitForDisconnected(200)
        sock.close()

    return replies


def request_quit_for_update(
    channel: Channel,
    *,
    paths: WieldPaths | None = None,
    pipe_name: str | None = None,
    mutex_exists_fn: Callable[[str], bool] | None = None,
    send_fn: Callable[[str, list[Mapping[str, Any]]], list[dict[str, Any]] | None] | None = None,
    max_connect_attempts: int = 8,
) -> int:
    """Ask the running primary instance on `channel` to save and quit gracefully.

    When no L0 instance is active (pipe absent and mutex unheld), also gracefully stops any
    lingering channel L1 Gateway daemon so installers can write-unlock `pythonw.exe` cleanly.

    Returns:
        `0` if the instance acknowledged graceful quit or no instance is running;
        `3` if the instance reported busy;
        `5` if the single-instance mutex exists but the control pipe is unreachable.
    """
    target_pipe = pipe_name if pipe_name is not None else control_pipe_name(channel)
    target_mutex = mutex_name_for_channel(channel)
    check_mutex = mutex_exists_fn if mutex_exists_fn is not None else win32_mutex_exists
    is_mocked = mutex_exists_fn is not None or send_fn is not None
    sender = (
        send_fn
        if send_fn is not None
        else (lambda name, reqs: send_control_frames(name, reqs, max_connect_attempts=max_connect_attempts))
    )

    payload: dict[str, Any] = {
        "type": "quit_for_update",
        "channel": channel,
        "sender_pid": os.getpid(),
    }
    replies = sender(target_pipe, [payload])
    if replies is None:
        if check_mutex(target_mutex):
            return EXIT_PIPE_UNREACHABLE
        effective_paths = paths
        if effective_paths is None and not is_mocked and not is_quiet_test_mode():
            launcher = resolve_launcher_exe()
            app_root = launcher.parent if launcher is not None else None
            try:
                effective_paths = resolve_paths(channel=channel, app_root=app_root)
            except ValueError:
                effective_paths = None
        if effective_paths is not None:
            from wield.core.gateway_boot import GatewayCoordinator

            try:
                GatewayCoordinator(effective_paths, launcher_exe=resolve_launcher_exe()).shutdown_discovered(
                    timeout_s=3.0
                )
            except Exception:
                pass
        return EXIT_OK

    reply = replies[0] if replies else {}
    if reply.get("ok") is True and reply.get("status") == "quitting":
        return EXIT_OK
    if reply.get("status") == "busy":
        return EXIT_BUSY
    return EXIT_PIPE_UNREACHABLE


def forward_activate_to_primary(
    channel: Channel,
    *,
    show_window: bool = True,
    pipe_name: str | None = None,
    allow_fg_fn: Callable[[int], bool] | None = None,
    send_fn: Callable[[str, list[Mapping[str, Any]]], list[dict[str, Any]] | None] | None = None,
) -> bool:
    """Forward an activation command to the running primary instance with foreground handoff."""
    target_pipe = pipe_name if pipe_name is not None else control_pipe_name(channel)
    allow_fg = allow_fg_fn if allow_fg_fn is not None else allow_set_foreground_window
    sender = send_fn if send_fn is not None else (lambda name, reqs: send_control_frames(name, reqs))

    hello_replies = sender(target_pipe, [{"type": "hello", "channel": channel, "sender_pid": os.getpid()}])
    if not hello_replies:
        return False
    primary_pid = hello_replies[0].get("primary_pid")
    if show_window and isinstance(primary_pid, int) and primary_pid > 0:
        allow_fg(primary_pid)

    act_replies = sender(
        target_pipe,
        [
            {
                "type": "activate",
                "channel": channel,
                "sender_pid": os.getpid(),
                "show_window": bool(show_window),
            }
        ],
    )
    return bool(act_replies and act_replies[0].get("ok") is True)


@dataclass(slots=True)
class ControlServerCallbacks:
    """Callbacks invoked by `ControlPipeServer` on incoming IPC commands."""

    on_activate: Callable[[bool], None]
    on_quit_for_update: Callable[[], None]
    is_busy: Callable[[], tuple[bool, str]]
    is_window_open: Callable[[], bool]


class ControlPipeServer:
    """User-scoped `QLocalServer` handling NDJSON lifecycle commands on the primary instance."""

    def __init__(
        self,
        pipe_name: str,
        *,
        channel: Channel,
        version: str,
        callbacks: ControlServerCallbacks,
    ) -> None:
        from PySide6.QtNetwork import QLocalServer

        self.pipe_name = pipe_name
        self.channel = channel
        self.version = version
        self._callbacks = callbacks
        self._server = QLocalServer()
        self._server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self._buffers: dict[int, bytearray] = {}
        self._sockets: set[Any] = set()
        self._server.newConnection.connect(self._on_new_connection)

    def start(self) -> bool:
        """Start listening on the user-scoped control pipe (removing stale pipe if needed)."""
        from PySide6.QtNetwork import QLocalServer

        QLocalServer.removeServer(self.pipe_name)
        return bool(self._server.listen(self.pipe_name))

    @property
    def full_server_name(self) -> str:
        return str(self._server.fullServerName())

    def stop(self) -> None:
        """Close the control server and clean up pipe state."""
        from PySide6.QtNetwork import QLocalServer

        for sock in list(self._sockets):
            try:
                sock.close()
            except RuntimeError:
                pass
        self._sockets.clear()
        self._buffers.clear()
        self._server.close()
        QLocalServer.removeServer(self.pipe_name)

    def _on_new_connection(self) -> None:
        while self._server.hasPendingConnections():
            sock = self._server.nextPendingConnection()
            if sock is None:
                break
            sid = id(sock)
            self._buffers[sid] = bytearray()
            self._sockets.add(sock)

            def _on_ready_read(current_sock: Any = sock, sock_id: int = sid) -> None:
                buf = self._buffers.get(sock_id)
                if buf is None:
                    return
                buf.extend(bytes(current_sock.readAll().data()))
                while True:
                    nl = buf.find(b"\n")
                    if nl == -1:
                        if len(buf) > MAX_CONTROL_FRAME_BYTES:
                            buf.clear()
                            reply = encode_control_frame({"ok": False, "error": "frame_too_large"})
                            current_sock.write(reply)
                            current_sock.flush()
                        break
                    raw_line = bytes(buf[:nl])
                    del buf[: nl + 1]
                    if raw_line.endswith(b"\r"):
                        raw_line = raw_line[:-1]
                    self._handle_line(current_sock, raw_line)

            def _on_disconnected(current_sock: Any = sock, sock_id: int = sid) -> None:
                self._buffers.pop(sock_id, None)
                self._sockets.discard(current_sock)
                current_sock.deleteLater()

            sock.readyRead.connect(_on_ready_read)
            sock.disconnected.connect(_on_disconnected)

    def _handle_line(self, sock: Any, raw_line: bytes) -> None:
        from PySide6.QtCore import QTimer

        try:
            frame = decode_control_frame(raw_line)
        except ControlFrameError as exc:
            sock.write(encode_control_frame({"ok": False, "error": "invalid_frame", "detail": str(exc)}))
            sock.flush()
            return

        cmd_type = frame.get("type")
        if cmd_type == "hello":
            reply = encode_control_frame(
                {
                    "ok": True,
                    "primary_pid": os.getpid(),
                    "channel": self.channel,
                    "version": self.version,
                    "window_open": bool(self._callbacks.is_window_open()),
                }
            )
            sock.write(reply)
            sock.flush()
            return

        if cmd_type == "activate":
            show_window = bool(frame.get("show_window", True))
            reply = encode_control_frame({"ok": True, "primary_pid": os.getpid(), "status": "activated"})
            sock.write(reply)
            sock.flush()
            QTimer.singleShot(0, lambda: self._callbacks.on_activate(show_window))
            return

        if cmd_type == "quit_for_update":
            busy, reason = self._callbacks.is_busy()
            if busy:
                reply = encode_control_frame(
                    {
                        "ok": False,
                        "status": "busy",
                        "primary_pid": os.getpid(),
                        "reason": reason or "busy",
                    }
                )
                sock.write(reply)
                sock.flush()
                return
            reply = encode_control_frame(
                {
                    "ok": True,
                    "status": "quitting",
                    "primary_pid": os.getpid(),
                }
            )
            sock.write(reply)
            sock.flush()
            QTimer.singleShot(25, self._callbacks.on_quit_for_update)
            return

        sock.write(encode_control_frame({"ok": False, "error": "unknown_command"}))
        sock.flush()


# ---------------------------------------------------------------------------
# Minimal native Qt Widgets placeholder window & system tray host
# ---------------------------------------------------------------------------


def _build_channel_qicon(channel: Channel, *, launcher_exe: Path | None = None) -> Any:
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap

    icon_path = resolve_channel_icon_path(channel, launcher_exe=launcher_exe)
    if icon_path is not None:
        icon = QIcon(str(icon_path))
        if not icon.isNull():
            return icon

    # Programmatic fallback icon matching the flat #3C4043 + white W design
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    bg_path = QPainterPath()
    bg_path.addRoundedRect(3.0, 3.0, 58.0, 58.0, 12.0, 12.0)
    painter.fillPath(bg_path, QColor("#3C4043"))
    pen = QPen(QColor("#FFFFFF"))
    pen.setWidthF(6.5)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.drawLine(14, 18, 22, 46)
    painter.drawLine(22, 46, 32, 26)
    painter.drawLine(32, 26, 42, 46)
    painter.drawLine(42, 46, 50, 18)
    if channel != "wield":
        badge = QPainterPath()
        badge.addRoundedRect(34.0, 48.0, 26.0, 11.0, 4.0, 4.0)
        painter.fillPath(badge, QColor("#F3A115"))
    painter.end()
    return QIcon(pixmap)


def create_placeholder_window(
    *,
    paths: WieldPaths,
    version: str,
    icon: Any,
    on_window_state_change: Callable[[bool], None],
    on_request_quit: Callable[[], None],
) -> Any:
    """Create the clean native placeholder Main Window (zero WebView, hides to tray on close)."""
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QCloseEvent, QHideEvent, QShowEvent
    from PySide6.QtWidgets import (
        QFrame,
        QHBoxLayout,
        QLabel,
        QMainWindow,
        QPushButton,
        QVBoxLayout,
        QWidget,
    )

    title = channel_display_name(paths.channel)

    class WieldPlaceholderWindow(QMainWindow):
        def __init__(self) -> None:
            super().__init__()
            self._allow_close = False
            self.setWindowTitle(title)
            self.setWindowIcon(icon)
            self.setMinimumSize(560, 340)
            self.resize(640, 380)

            root = QWidget(self)
            layout = QVBoxLayout(root)
            layout.setContentsMargins(24, 24, 24, 20)
            layout.setSpacing(14)

            heading = QLabel(title, root)
            heading.setStyleSheet("font-size: 20px; font-weight: 600;")
            layout.addWidget(heading)

            subtitle = QLabel("WIELD Integrated Extensible Local Dock — Native Qt Widgets Shell", root)
            subtitle.setStyleSheet("color: #666666; font-size: 13px;")
            layout.addWidget(subtitle)

            card = QFrame(root)
            card.setFrameShape(QFrame.Shape.StyledPanel)
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(16, 14, 16, 14)
            card_layout.setSpacing(6)
            for label_text in (
                f"Version: {version}",
                f"Channel: {paths.channel}",
                f"Storage Mode: {paths.mode}",
                f"Data Root: {paths.root}",
                f"Documents Root: {paths.documents}",
            ):
                row_lbl = QLabel(label_text, card)
                row_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                card_layout.addWidget(row_lbl)
            layout.addWidget(card)
            layout.addStretch(1)

            btn_row = QHBoxLayout()
            btn_row.addStretch(1)

            hide_btn = QPushButton("隐藏到托盘", root)
            hide_btn.setAccessibleName("隐藏到托盘")
            hide_btn.clicked.connect(self.hide)
            btn_row.addWidget(hide_btn)

            quit_btn = QPushButton("退出", root)
            quit_btn.setAccessibleName(f"退出 {title}")
            quit_btn.clicked.connect(on_request_quit)
            btn_row.addWidget(quit_btn)

            layout.addLayout(btn_row)
            self.setCentralWidget(root)

        def allow_real_close(self) -> None:
            self._allow_close = True

        def present(self) -> None:
            if self.isMinimized():
                self.showNormal()
            else:
                self.show()
            self.raise_()
            self.activateWindow()
            on_window_state_change(True)

        def showEvent(self, event: QShowEvent) -> None:
            super().showEvent(event)
            on_window_state_change(True)

        def hideEvent(self, event: QHideEvent) -> None:
            super().hideEvent(event)
            # Minimized windows are still considered open; only hidden-to-tray reports False.
            if not self.isMinimized():
                on_window_state_change(False)

        def changeEvent(self, event: QEvent) -> None:
            super().changeEvent(event)
            if event.type() == QEvent.Type.WindowStateChange:
                on_window_state_change(self.isVisible())

        def closeEvent(self, event: QCloseEvent) -> None:
            if self._allow_close:
                on_window_state_change(False)
                event.accept()
                return
            event.ignore()
            self.hide()
            on_window_state_change(False)

    return WieldPlaceholderWindow()


def configure_qt_application_attributes() -> None:
    """Configure global Qt application attributes required BEFORE instantiating `QApplication`.

    Enforces:
    - `AA_DontCreateNativeWidgetSiblings`: prevents embedded native video surfaces (`WA_NativeWindow`)
      from promoting sibling/ancestor chrome widgets (titlebar, sidebars, status bar) into native
      Win32 child `HWND`s that swallow `WM_NCHITTEST` drag, 8-way resize, and Win11 Snap Layouts.
    - `PassThrough` HiDPI rounding policy for crisp fractional scaling (125% / 150% / 175%).
    """
    from PySide6.QtCore import QCoreApplication, Qt
    from PySide6.QtGui import QGuiApplication

    QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_DontCreateNativeWidgetSiblings, True)
    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)


def format_startup_error(
    exc: BaseException,
    *,
    display_name: str,
    log_path: Path,
) -> tuple[str, str]:
    """Build a user-facing `(title, message)` for shell initialization failures."""
    title = f"{display_name} 启动失败"
    if type(exc).__name__ == "SchemaMigrationError":
        guidance = (
            "工作区数据库版本高于当前程序支持的版本，已为保护现有数据拒绝自动降级。\n"
            "请升级至包含新数据库结构的版本后再启动（不会丢失已有字幕与术语库）。"
        )
    else:
        guidance = "打开主工作台时发生异常，详情已写入应用日志。"
    message = f"{guidance}\n\n错误类型：{type(exc).__name__}\n错误详情：{exc}\n日志文件：{log_path}"
    return title, message


def report_startup_error(
    exc: BaseException,
    *,
    paths: WieldPaths,
    display_name: str | None = None,
    show_dialog: Callable[[str, str], None] | None = None,
) -> tuple[str, str]:
    """Write full traceback to `app.log`, flush handlers, and show a native error dialog interactively."""
    resolved_name = display_name if display_name is not None else channel_display_name(paths.channel)
    _logger.error(
        "Failed to initialize or present WieldDesktopShell (channel=%s)",
        paths.channel,
        exc_info=(type(exc), exc, exc.__traceback__),
    )
    for handler in list(logging.getLogger("wield").handlers):
        try:
            handler.flush()
        except Exception:
            pass
    title, message = format_startup_error(
        exc,
        display_name=resolved_name,
        log_path=paths.logs / APP_LOG_FILENAME,
    )
    if show_dialog is not None:
        show_dialog(title, message)
    elif not is_quiet_test_mode():
        try:
            from PySide6.QtWidgets import QApplication, QMessageBox

            if QApplication.instance() is not None:
                QMessageBox.critical(None, title, message)
        except Exception:
            _logger.exception("Failed to display startup error dialog")
    return title, message


class _ShellPresentationGuard:
    """Re-entrancy and shutdown state machine guarding lazy `WieldDesktopShell` presentation."""

    def __init__(self) -> None:
        self.quitting: bool = False
        self.error_dialog_open: bool = False

    def mark_quitting(self) -> bool:
        """Transition into quitting state; returns `True` only on the first call."""
        if self.quitting:
            return False
        self.quitting = True
        return True

    def present_safely(
        self,
        *,
        ensure_and_present: Callable[[], None],
        record_window_closed: Callable[[], None],
        on_error: Callable[[BaseException], object],
    ) -> bool:
        """Run `ensure_and_present` once while guarding against re-entry and shutdown races."""
        if self.quitting or self.error_dialog_open:
            return False
        try:
            ensure_and_present()
            return True
        except Exception as exc:
            record_window_closed()
            self.error_dialog_open = True
            try:
                on_error(exc)
            finally:
                self.error_dialog_open = False
            return False

    def event_loop_decision(
        self,
        *,
        background: bool,
        presented: bool,
        has_tray: bool,
    ) -> tuple[bool, int]:
        """Return `(should_run_event_loop, exit_code_if_not_running)` after initial launch."""
        if self.quitting:
            return False, EXIT_OK
        if not background and not presented and not has_tray:
            return False, EXIT_ERROR
        return True, EXIT_OK


def run_gui_app(
    *,
    paths: WieldPaths,
    background: bool = False,
    version: str | None = None,
    launcher_exe: Path | None = None,
    pipe_name: str | None = None,
    is_busy_fn: Callable[[], tuple[bool, str]] | None = None,
) -> int:
    """Run the native Qt Widgets single-instance tray + placeholder window lifecycle."""
    effective_launcher = launcher_exe if launcher_exe is not None else resolve_launcher_exe()
    effective_version = version if version is not None else resolve_runtime_version(launcher_exe=effective_launcher)
    effective_pipe = pipe_name if pipe_name is not None else control_pipe_name(paths.channel)

    if is_quiet_test_mode():
        # Safety guard: automated test suites must never create real system tray icons or block.
        return EXIT_OK

    mutex = SingleInstanceMutex(mutex_name_for_channel(paths.channel), enabled=True)
    if not mutex.acquire():
        forward_activate_to_primary(
            paths.channel,
            show_window=not background,
            pipe_name=effective_pipe,
        )
        return EXIT_OK

    pid = os.getpid()
    launcher_pid = os.getppid()
    exec_path = str(effective_launcher) if effective_launcher is not None else sys.executable

    guard = _ShellPresentationGuard()
    state_written = False
    shell_holder: dict[str, Any] = {}
    tray_holder: dict[str, Any] = {}
    server_holder: dict[str, ControlPipeServer] = {}

    try:
        set_process_aumid(channel_aumid(paths.channel))
        paths.ensure_dirs()
        configure_app_logging(paths.logs)

        configure_qt_application_attributes()
        from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

        app = QApplication.instance()
        if not isinstance(app, QApplication):
            app = QApplication([channel_display_name(paths.channel)])
        app.setApplicationName(channel_display_name(paths.channel))
        app.setApplicationVersion(effective_version)
        app.setQuitOnLastWindowClosed(False)

        icon = _build_channel_qicon(paths.channel, launcher_exe=effective_launcher)
        app.setWindowIcon(icon)

        def _record_window_open(is_open: bool) -> None:
            try:
                write_runtime_window_state(
                    paths,
                    pid=pid,
                    launcher_pid=launcher_pid,
                    window_open=is_open,
                )
            except OSError:
                pass

        def _ensure_shell(*, auto_start_gateway: bool = False) -> Any:
            existing = shell_holder.get("shell")
            if existing is not None:
                return existing
            from wield.workbench.app_shell import WieldDesktopShell

            shell = WieldDesktopShell(
                paths=paths,
                version=effective_version,
                launcher_exe=effective_launcher,
                icon=icon,
                hide_on_close=True,
                on_window_state_change=_record_window_open,
                auto_start_gateway=auto_start_gateway,
            )
            shell_holder["shell"] = shell
            return shell

        def _ensure_and_present() -> None:
            shell = _ensure_shell(auto_start_gateway=False)
            shell.present()
            shell.start_gateway_bootstrap()

        def _present_window() -> bool:
            return guard.present_safely(
                ensure_and_present=_ensure_and_present,
                record_window_closed=lambda: _record_window_open(False),
                on_error=lambda exc: report_startup_error(
                    exc,
                    paths=paths,
                    display_name=channel_display_name(paths.channel),
                ),
            )

        def _graceful_quit(*, for_update: bool = False) -> None:
            if not guard.mark_quitting():
                return
            tray_obj = tray_holder.get("tray")
            if tray_obj is not None:
                tray_obj.hide()
            shell_obj = shell_holder.get("shell")
            if shell_obj is not None:
                shell_obj.close_all(
                    shutdown_gateway=for_update,
                    shutdown_owned_gateway=not for_update,
                )
            elif for_update:
                from wield.core.gateway_boot import GatewayCoordinator

                try:
                    GatewayCoordinator(paths, launcher_exe=effective_launcher).shutdown_discovered(timeout_s=3.0)
                except Exception:
                    pass
            srv_obj = server_holder.get("server")
            if srv_obj is not None:
                srv_obj.stop()
            if state_written:
                clear_runtime_state_on_exit(paths, pid=pid, launcher_pid=launcher_pid)
            app.quit()

        def _on_activate(show_window: bool) -> None:
            if show_window:
                _present_window()

        def _combined_is_busy() -> tuple[bool, str]:
            if is_busy_fn is not None:
                busy, reason = is_busy_fn()
                if busy:
                    return True, reason
            shell_obj = shell_holder.get("shell")
            if shell_obj is not None:
                return shell_obj.is_busy()
            return False, ""

        def _is_window_open() -> bool:
            shell_obj = shell_holder.get("shell")
            return bool(shell_obj is not None and shell_obj.is_window_open())

        server = ControlPipeServer(
            effective_pipe,
            channel=paths.channel,
            version=effective_version,
            callbacks=ControlServerCallbacks(
                on_activate=_on_activate,
                on_quit_for_update=lambda: _graceful_quit(for_update=True),
                is_busy=_combined_is_busy,
                is_window_open=_is_window_open,
            ),
        )
        server_holder["server"] = server
        server.start()

        if QSystemTrayIcon.isSystemTrayAvailable():
            display_name = channel_display_name(paths.channel)
            tray = QSystemTrayIcon(icon, app)
            tray.setToolTip(f"{display_name} {effective_version}")
            menu = QMenu()
            open_action = menu.addAction(f"打开 {display_name}")
            open_action.triggered.connect(_present_window)
            menu.addSeparator()
            quit_action = menu.addAction(f"退出 {display_name}")
            quit_action.triggered.connect(lambda: _graceful_quit(for_update=False))
            tray.setContextMenu(menu)

            def _on_tray_activated(reason: QSystemTrayIcon.ActivationReason) -> None:
                if reason in (
                    QSystemTrayIcon.ActivationReason.Trigger,
                    QSystemTrayIcon.ActivationReason.DoubleClick,
                ):
                    _present_window()

            tray.activated.connect(_on_tray_activated)
            tray.show()
            tray_holder["tray"] = tray
            tray_holder["menu"] = menu

        write_running_instance_state(
            paths,
            pid=pid,
            launcher_pid=launcher_pid,
            version=effective_version,
            exec_path=exec_path,
        )
        state_written = True
        _record_window_open(False)

        presented = False
        if not background:
            presented = _present_window()
        else:
            # Gently pre-import `app_shell` and pre-build the hidden shell (without starting L1 Gateway)
            # after tray icon appears so first tray click pops open in ~1 frame (~45ms).
            from PySide6.QtCore import QTimer

            def _prewarm_shell_hidden() -> None:
                if guard.quitting or "shell" in shell_holder:
                    return
                try:
                    _ensure_shell(auto_start_gateway=False)
                except Exception:
                    _logger.warning(
                        "Background hidden shell prewarm failed; will retry on user open",
                        exc_info=True,
                    )

            def _prewarm_shell_imports() -> None:
                if guard.quitting or "shell" in shell_holder:
                    return
                try:
                    import wield.workbench.app_shell  # noqa: F401
                except Exception:
                    _logger.warning("Background app_shell import prewarm failed", exc_info=True)
                    return
                if not guard.quitting and "shell" not in shell_holder:
                    QTimer.singleShot(600, _prewarm_shell_hidden)

            QTimer.singleShot(600, _prewarm_shell_imports)

        should_run, exit_code = guard.event_loop_decision(
            background=background,
            presented=presented,
            has_tray="tray" in tray_holder,
        )
        if not should_run:
            return exit_code

        return int(app.exec())
    finally:
        if not guard.quitting:
            tray_obj = tray_holder.get("tray")
            if tray_obj is not None:
                tray_obj.hide()
            shell_obj = shell_holder.get("shell")
            if shell_obj is not None:
                shell_obj.close_all(shutdown_gateway=False)
            srv_obj = server_holder.get("server")
            if srv_obj is not None:
                srv_obj.stop()
            if state_written:
                clear_runtime_state_on_exit(paths, pid=pid, launcher_pid=launcher_pid)
        close_app_logging()
        mutex.release()
