"""Three-state L1 gateway discovery, anti-PID-reuse health probing, and detached Single-Flight boot.

Implements `docs/design/architecture.md#topology` section 3.3 strictly without importing
`wield.gateway` (enforcing the unidirectional three-package DAG) and strictly without importing
`PySide6` (so CLI tools and headless tests stay lightweight).

Process isolation guarantees:
- Spawns L1 Gateway completely detached (`DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW`
  on Windows; `start_new_session=True` on POSIX), NEVER bound to any L0 Windows Job Object.
- Uses `-I -X utf8 -m wield.gateway` with `PYTHONUTF8=1`, `PYTHONNOUSERSITE=1`, and stripped
  `PYTHONPATH` / `PYTHONHOME` / `VIRTUAL_ENV`.
- All loopback HTTP probes enforce `httpx.Client(trust_env=False)`.
"""

from __future__ import annotations

from collections.abc import Mapping
import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid

from filelock import FileLock, Timeout as FileLockTimeout
import httpx
import psutil

from wield.core.paths import WieldPaths
from wield.sdk.gateway_types import (
    DEFAULT_GATEWAY_HOST,
    DEFAULT_GATEWAY_PORT,
    GATEWAY_HEALTH_PATH,
    GatewayDiscovery,
    GatewayHealth,
    LaunchOrigin,
)

GATEWAY_SHUTDOWN_PATH = "/internal/shutdown"
_DISCOVERY_FILENAME = "gateway.json"
_BOOT_LOCK_FILENAME = "gateway_boot.lock"
_CREATE_TIME_TOLERANCE_SEC = 2.0


class GatewayBootError(RuntimeError):
    """Raised when the detached headless L1 gateway fails to start or pass `/healthz`."""


def resolve_gateway_python(
    python_executable: Path | str | None = None,
    *,
    prefer_windowless: bool = True,
) -> Path:
    """Resolve the Python interpreter for L1 Gateway without dereferencing venv symlinks.

    Note: On Linux/macOS, `.venv/bin/python` is a symlink to the base interpreter; CPython
    PEP 405 venv discovery depends on preserving the symlink path (`os.path.abspath`, never
    `Path.resolve()`) so `../pyvenv.cfg` and `site-packages` remain active under `-I`.
    """
    if python_executable is not None:
        return Path(os.path.abspath(os.path.expanduser(str(python_executable))))
    current = Path(os.path.abspath(sys.executable))
    if prefer_windowless and sys.platform == "win32" and current.name.lower() == "python.exe":
        sibling_pythonw = current.with_name("pythonw.exe")
        if sibling_pythonw.is_file():
            return sibling_pythonw
    return current


def build_detached_gateway_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build a clean UTF-8 isolated environment for the detached L1 gateway process."""
    env = dict(base_env if base_env is not None else os.environ)
    for dirty_var in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "VIRTUAL_ENV"):
        env.pop(dirty_var, None)
    env["PYTHONUTF8"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def read_gateway_discovery(run_dir: Path) -> GatewayDiscovery | None:
    """Parse `<run_dir>/gateway.json` into a `GatewayDiscovery`, or return `None` if absent/invalid."""
    target = run_dir / _DISCOVERY_FILENAME
    if not target.is_file():
        return None
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    try:
        dto = GatewayDiscovery.from_dict(raw)
    except (TypeError, ValueError):
        return None
    if dto.pid <= 0 or dto.port <= 0 or not dto.host.strip():
        return None
    return dto


def _remove_stale_discovery(run_dir: Path, *, expected_instance_id: str | None = None) -> None:
    target = run_dir / _DISCOVERY_FILENAME
    if not target.is_file():
        return
    if expected_instance_id is not None:
        current = read_gateway_discovery(run_dir)
        if current is not None and current.instance_id and current.instance_id != expected_instance_id:
            return
    with contextlib.suppress(OSError):
        target.unlink(missing_ok=True)


def verify_discovery_process(discovery: GatewayDiscovery) -> bool:
    """Verify `discovery.pid` is alive and matches `discovery.create_time` (anti-PID-reuse)."""
    if discovery.pid <= 0:
        return False
    try:
        proc = psutil.Process(discovery.pid)
        if not proc.is_running():
            return False
        if proc.status() == psutil.STATUS_ZOMBIE:
            return False
        if discovery.create_time > 0.0:
            actual_ctime = float(proc.create_time())
            if abs(actual_ctime - float(discovery.create_time)) > _CREATE_TIME_TOLERANCE_SEC:
                return False
        with contextlib.suppress(psutil.AccessDenied, psutil.Error):
            proc_name = proc.name().lower()
            if proc_name and not any(token in proc_name for token in ("python", "pypy", "wield")):
                return False
        return True
    except (psutil.NoSuchProcess, psutil.ZombieProcess, ValueError, OSError):
        return False
    except psutil.AccessDenied:
        # Process exists under same PID; rely on loopback /healthz instance_id verification next.
        return True


def probe_gateway_health(
    discovery: GatewayDiscovery,
    *,
    expected_channel: str | None = None,
    timeout_s: float = 0.3,
) -> GatewayHealth | None:
    """Probe `GET /healthz` (`trust_env=False`) and validate `status`, `pid`, `channel`, and `instance_id`."""
    url = f"{discovery.base_url}{GATEWAY_HEALTH_PATH}"
    try:
        with httpx.Client(trust_env=False, timeout=timeout_s) as client:
            resp = client.get(url)
    except httpx.HTTPError:
        return None
    if resp.status_code != 200:
        return None
    try:
        body = resp.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None

    health = GatewayHealth.from_dict(body)
    if health.status != "ok":
        return None
    if discovery.pid > 0 and health.pid > 0 and health.pid != discovery.pid:
        return None
    if expected_channel and health.channel and health.channel != expected_channel:
        return None
    if discovery.instance_id and health.instance_id != discovery.instance_id:
        return None
    return health


def _infer_runtime_dirs(
    *,
    launcher_exe: Path | None,
    python_exe: Path,
) -> tuple[Path | None, Path | None]:
    """Infer installed `$INSTDIR/runtime/{python,uv.exe}` paths when available."""
    roots: list[Path] = []
    if launcher_exe is not None:
        roots.append(launcher_exe.expanduser().resolve().parent)
    parents = Path(os.path.abspath(str(python_exe))).parents
    if len(parents) >= 4:
        roots.append(parents[3])

    py_name = "python.exe" if sys.platform == "win32" else "bin/python3"
    uv_name = "uv.exe" if sys.platform == "win32" else "uv"
    for root in roots:
        runtime_py = root / "runtime" / "python"
        if (runtime_py / py_name).is_file():
            uv_candidate = root / "runtime" / uv_name
            return runtime_py, (uv_candidate if uv_candidate.is_file() else None)
    return None, None


def _read_gateway_log_tail(logs_dir: Path, *, max_lines: int = 12) -> str:
    log_file = logs_dir / "gateway.log"
    if not log_file.is_file():
        return ""
    try:
        lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
        return " | ".join(line.strip() for line in lines[-max_lines:] if line.strip())
    except OSError:
        return ""


class GatewayCoordinator:
    """Three-state L1 gateway coordinator: live discovery -> Single-Flight detached boot -> clean shutdown."""

    def __init__(
        self,
        paths: WieldPaths,
        *,
        config_path: Path | None = None,
        python_executable: Path | str | None = None,
        preferred_port: int = DEFAULT_GATEWAY_PORT,
        host: str = DEFAULT_GATEWAY_HOST,
        launched_by: LaunchOrigin = "core",
        version: str | None = None,
        launcher_exe: Path | None = None,
        prefer_windowless: bool = True,
    ) -> None:
        self._paths = paths
        self._config_path = config_path.expanduser().resolve() if config_path is not None else None
        self._python_executable = resolve_gateway_python(python_executable, prefer_windowless=prefer_windowless)
        self._preferred_port = int(preferred_port)
        self._host = host.strip() or DEFAULT_GATEWAY_HOST
        self._launched_by: LaunchOrigin = launched_by
        self._version = version
        self._launcher_exe = launcher_exe
        self._lock = threading.RLock()
        self._owned_discovery: GatewayDiscovery | None = None
        self._owned_pid: int | None = None
        self._owned_launcher_pid: int | None = None

    @property
    def paths(self) -> WieldPaths:
        return self._paths

    @property
    def discovery_path(self) -> Path:
        return self._paths.run / _DISCOVERY_FILENAME

    @property
    def lock_path(self) -> Path:
        return self._paths.run / _BOOT_LOCK_FILENAME

    @property
    def python_executable(self) -> Path:
        return self._python_executable

    @property
    def preferred_port(self) -> int:
        return self._preferred_port

    @property
    def owned_discovery(self) -> GatewayDiscovery | None:
        with self._lock:
            return self._owned_discovery

    def discover_live(self, *, probe_timeout_s: float = 0.3) -> GatewayDiscovery | None:
        """Return the live verified `GatewayDiscovery` for this channel, or `None` if offline/stale."""
        discovery = read_gateway_discovery(self._paths.run)
        if discovery is None:
            return None
        if discovery.channel != self._paths.channel:
            return None
        if not verify_discovery_process(discovery):
            return None
        health = probe_gateway_health(
            discovery,
            expected_channel=self._paths.channel,
            timeout_s=probe_timeout_s,
        )
        if health is None:
            return None
        return discovery

    def build_spawn_command(
        self,
        *,
        privacy_lock: bool = False,
        models_dir: Path | None = None,
        port: int | None = None,
        instance_id: str | None = None,
    ) -> tuple[list[str], dict[str, str]]:
        """Build `pythonw -I -X utf8 -m wield.gateway ...` argv and sanitized UTF-8 env."""
        effective_models = models_dir.expanduser().resolve() if models_dir is not None else self._paths.models
        effective_port = self._preferred_port if port is None else int(port)
        argv: list[str] = [
            str(self._python_executable),
            "-I",
            "-X",
            "utf8",
            "-m",
            "wield.gateway",
            "--channel",
            self._paths.channel,
            "--host",
            self._host,
            "--port",
            str(effective_port),
            "--run-dir",
            str(self._paths.run),
            "--models-dir",
            str(effective_models),
            "--bin-dir",
            str(self._paths.bin),
            "--envs-dir",
            str(self._paths.envs),
            "--data-dir",
            str(self._paths.root),
            "--secrets-dir",
            str(self._paths.secrets),
            "--logs-dir",
            str(self._paths.logs),
            "--launched-by",
            self._launched_by,
        ]
        if instance_id:
            argv.extend(["--instance-id", instance_id])
        if self._config_path is not None:
            argv.extend(["--config-file", str(self._config_path)])
        if self._version:
            argv.extend(["--version", self._version])

        runtime_py_dir, uv_path = _infer_runtime_dirs(
            launcher_exe=self._launcher_exe,
            python_exe=self._python_executable,
        )
        if runtime_py_dir is not None:
            argv.extend(["--runtime-python-dir", str(runtime_py_dir)])
        if uv_path is not None:
            argv.extend(["--uv-path", str(uv_path)])
        if privacy_lock:
            argv.append("--privacy-lock")

        env = build_detached_gateway_env()
        return argv, env

    def _spawn_detached_process(self, argv: list[str], env: dict[str, str]) -> subprocess.Popen[bytes]:
        if sys.platform == "win32":
            flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
            return subprocess.Popen(
                argv,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                creationflags=flags,
            )
        return subprocess.Popen(
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
        )

    def ensure_running(
        self,
        *,
        privacy_lock: bool = False,
        timeout_s: float = 8.0,
        models_dir: Path | None = None,
        port: int | None = None,
    ) -> GatewayDiscovery:
        """Discover an active channel L1 gateway or Single-Flight spawn one detached until `/healthz` passes."""
        live = self.discover_live()
        if live is not None:
            return live

        self._paths.run.mkdir(parents=True, exist_ok=True)
        self._paths.logs.mkdir(parents=True, exist_ok=True)

        lock = FileLock(str(self.lock_path))
        try:
            with lock.acquire(timeout=max(2.0, float(timeout_s))):
                # Double-check after acquiring cross-process Single-Flight boot lock.
                live = self.discover_live()
                if live is not None:
                    return live

                _remove_stale_discovery(self._paths.run)

                expected_instance_id = uuid.uuid4().hex
                argv, env = self.build_spawn_command(
                    privacy_lock=privacy_lock,
                    models_dir=models_dir,
                    port=port,
                    instance_id=expected_instance_id,
                )
                proc = self._spawn_detached_process(argv, env)
                spawned_pid = int(proc.pid)
                with self._lock:
                    self._owned_launcher_pid = spawned_pid
                    self._owned_pid = spawned_pid

                deadline = time.monotonic() + max(1.0, float(timeout_s))
                delay = 0.05
                while time.monotonic() < deadline:
                    rc = proc.poll()
                    if rc is not None:
                        tail = _read_gateway_log_tail(self._paths.logs)
                        suffix = f" (log: {tail})" if tail else ""
                        raise GatewayBootError(f"Detached L1 gateway exited prematurely with code {rc}{suffix}")

                    ready = self.discover_live(probe_timeout_s=0.35)
                    # Match by `instance_id` rather than `proc.pid` because Windows venv
                    # `pythonw.exe` is a trampoline stub whose child process runs the server.
                    if ready is not None and ready.instance_id == expected_instance_id:
                        with self._lock:
                            self._owned_discovery = ready
                            self._owned_pid = ready.pid
                        return ready

                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(min(delay, remaining))
                    delay = min(0.20, delay * 1.5)

                # Timed out waiting for /healthz: terminate any spawned tree so zero orphans remain.
                self._terminate_process_tree(spawned_pid, timeout_s=1.5)
                _remove_stale_discovery(self._paths.run, expected_instance_id=expected_instance_id)
                with self._lock:
                    self._owned_pid = None
                    self._owned_launcher_pid = None
                    self._owned_discovery = None
                tail = _read_gateway_log_tail(self._paths.logs)
                suffix = f" (log: {tail})" if tail else ""
                raise GatewayBootError(
                    f"Timed out waiting {timeout_s:.1f}s for L1 gateway /healthz "
                    f"on channel {self._paths.channel!r}{suffix}"
                )
        except FileLockTimeout as exc:
            raise GatewayBootError(f"Timed out acquiring gateway boot lock at {self.lock_path}") from exc

    def _terminate_pid(self, pid: int, *, timeout_s: float = 2.0) -> bool:
        try:
            proc = psutil.Process(pid)
        except psutil.NoSuchProcess:
            return True
        except psutil.Error:
            return False

        with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
            proc.terminate()
        try:
            proc.wait(timeout=max(0.2, timeout_s))
            return True
        except psutil.TimeoutExpired:
            with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
                proc.kill()
                proc.wait(timeout=1.0)
            return not proc.is_running()
        except psutil.NoSuchProcess:
            return True

    def _terminate_process_tree(self, root_pid: int, *, timeout_s: float = 2.0) -> bool:
        try:
            root = psutil.Process(root_pid)
            children = root.children(recursive=True)
        except psutil.NoSuchProcess:
            return True
        except psutil.Error:
            children = []
        for child in reversed(children):
            self._terminate_pid(child.pid, timeout_s=min(1.0, timeout_s))
        return self._terminate_pid(root_pid, timeout_s=timeout_s)

    def _graceful_shutdown_target(
        self,
        discovery: GatewayDiscovery | None,
        *,
        fallback_pid: int | None = None,
        launcher_pid: int | None = None,
        timeout_s: float = 3.0,
    ) -> bool:
        target_pid = discovery.pid if discovery is not None else fallback_pid
        if target_pid is None or target_pid <= 0:
            return False

        if discovery is not None:
            url = f"{discovery.base_url}{GATEWAY_SHUTDOWN_PATH}"
            with contextlib.suppress(httpx.HTTPError, OSError):
                with httpx.Client(trust_env=False, timeout=min(1.5, max(0.3, timeout_s))) as client:
                    client.post(
                        url,
                        json={"instance_id": discovery.instance_id, "reason": "coordinator_shutdown"},
                    )

        exited = False
        if discovery is None:
            exited = self._terminate_process_tree(target_pid, timeout_s=min(1.5, max(0.3, float(timeout_s))))
        else:
            try:
                proc = psutil.Process(target_pid)
                if discovery.create_time > 0.0:
                    if abs(float(proc.create_time()) - float(discovery.create_time)) > _CREATE_TIME_TOLERANCE_SEC:
                        return False
                try:
                    proc.wait(timeout=max(0.5, float(timeout_s)))
                    exited = True
                except psutil.TimeoutExpired:
                    exited = self._terminate_process_tree(target_pid, timeout_s=1.5)
            except psutil.NoSuchProcess:
                exited = True
            except psutil.Error:
                exited = False

        # Wait for the venv trampoline stub (if distinct from target_pid) to exit cleanly too
        # so `$INSTDIR/app/.venv/Scripts/pythonw.exe` is immediately write-unlocked for updates.
        if launcher_pid is not None and launcher_pid > 0 and launcher_pid != target_pid:
            try:
                stub = psutil.Process(launcher_pid)
                stub.wait(timeout=min(1.5, max(0.3, float(timeout_s))))
            except psutil.TimeoutExpired:
                self._terminate_pid(launcher_pid, timeout_s=0.5)
            except psutil.Error:
                pass

        if discovery is not None:
            _remove_stale_discovery(self._paths.run, expected_instance_id=discovery.instance_id)
        return exited

    def shutdown_owned(self, *, timeout_s: float = 3.0) -> bool:
        """Gracefully stop the L1 gateway instance started by this coordinator (tests / explicit stop)."""
        with self._lock:
            discovery = self._owned_discovery
            pid = self._owned_pid
            launcher_pid = self._owned_launcher_pid
            self._owned_discovery = None
            self._owned_pid = None
            self._owned_launcher_pid = None

        if discovery is None and pid is None:
            return False
        return self._graceful_shutdown_target(
            discovery,
            fallback_pid=pid,
            launcher_pid=launcher_pid,
            timeout_s=timeout_s,
        )

    def shutdown_discovered(self, *, timeout_s: float = 3.0) -> bool:
        """Gracefully stop any live L1 gateway running on this channel (used by `--quit-for-update`)."""
        live = self.discover_live(probe_timeout_s=0.35)
        with self._lock:
            owned_disc = self._owned_discovery
            owned_pid = self._owned_pid
            launcher_pid = self._owned_launcher_pid
            self._owned_discovery = None
            self._owned_pid = None
            self._owned_launcher_pid = None

        target = live if live is not None else owned_disc
        if target is None and owned_pid is None:
            return False
        return self._graceful_shutdown_target(
            target,
            fallback_pid=owned_pid,
            launcher_pid=launcher_pid,
            timeout_s=timeout_s,
        )


__all__ = [
    "GATEWAY_SHUTDOWN_PATH",
    "GatewayBootError",
    "GatewayCoordinator",
    "build_detached_gateway_env",
    "probe_gateway_health",
    "read_gateway_discovery",
    "resolve_gateway_python",
    "verify_discovery_process",
]
