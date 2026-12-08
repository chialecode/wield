"""Immutable configuration, offline privacy lock transport, and discovery helpers for the L1 gateway."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
import ipaddress
import json
import os
from pathlib import Path
import socket
import threading
import tomllib
from typing import Literal
import uuid

import httpx
import psutil
from pydantic import BaseModel, ConfigDict, Field

from wield.sdk.gateway_types import (
    DEFAULT_GATEWAY_HOST,
    DEFAULT_GATEWAY_PORT,
    GatewayDiscovery,
    LaunchOrigin,
)

GATEWAY_VERSION = "0.1.0.dev0"
GatewayChannel = Literal["wield", "wield-dev", "wield-dev-test"]
OFFLINE_PRIVACY_ERROR_CODE = "offline_privacy_lock_active"

AddrInfoResolver = Callable[[str, int | None], list[tuple[int, int, int, str, tuple[object, ...]]]]


class GatewayConfig(BaseModel):
    """Runtime settings for the headless L1 gateway control plane."""

    model_config = ConfigDict(frozen=True)

    host: str = DEFAULT_GATEWAY_HOST
    port: int = Field(default=DEFAULT_GATEWAY_PORT, ge=0, le=65535)
    channel: GatewayChannel = "wield-dev"
    privacy_lock: bool = False
    trust_env: bool = False
    version: str = GATEWAY_VERSION
    instance_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    data_dir: Path | None = None
    models_dir: Path | None = None
    envs_dir: Path | None = None
    bin_dir: Path | None = None
    run_dir: Path | None = None
    config_file: Path | None = None
    ffmpeg_path: Path | None = None
    runtime_python_dir: Path | None = None
    uv_path: Path | None = None
    allowed_lan_ips: tuple[str, ...] = ()
    asr_num_threads: int = Field(default=4, ge=1, le=64)
    asr_slot_vram_estimate_mib: float = Field(default=0.0, ge=0.0)


@dataclass(frozen=True, slots=True)
class RuntimeConfigOverrides:
    """Live overrides lazily parsed from `config.toml` at ASR job start (zero gateway restart)."""

    models_dir: Path | None = None
    ffmpeg_path: Path | None = None
    asr_num_threads: int | None = None
    use_forced_aligner: bool | None = None
    privacy_lock: bool | None = None
    custom_asr_targets: Mapping[str, str] = field(default_factory=dict)


def read_runtime_config_overrides(config_file: Path | None) -> RuntimeConfigOverrides:
    """Safely read dynamic path/ASR overrides from `config.toml` using stdlib `tomllib`."""
    if config_file is None:
        return RuntimeConfigOverrides()
    target = config_file.expanduser()
    if not target.is_file():
        return RuntimeConfigOverrides()
    try:
        raw_text = target.read_bytes().decode("utf-8-sig")
        parsed = tomllib.loads(raw_text)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return RuntimeConfigOverrides()
    if not isinstance(parsed, dict):
        return RuntimeConfigOverrides()

    models_dir: Path | None = None
    raw_models = parsed.get("models_dir")
    if isinstance(raw_models, str) and raw_models.strip():
        models_dir = Path(raw_models.strip()).expanduser().resolve()

    ffmpeg_path: Path | None = None
    raw_tools = parsed.get("tool_paths")
    if isinstance(raw_tools, dict):
        raw_ffmpeg = raw_tools.get("ffmpeg")
        if isinstance(raw_ffmpeg, str) and raw_ffmpeg.strip():
            ffmpeg_path = Path(raw_ffmpeg.strip()).expanduser().resolve()

    asr_num_threads: int | None = None
    use_forced_aligner: bool | None = None
    raw_asr = parsed.get("asr")
    if isinstance(raw_asr, dict):
        raw_threads = raw_asr.get("num_threads")
        if isinstance(raw_threads, int) and not isinstance(raw_threads, bool) and 1 <= raw_threads <= 64:
            asr_num_threads = raw_threads
        raw_aligner = raw_asr.get("use_forced_aligner")
        if isinstance(raw_aligner, bool):
            use_forced_aligner = raw_aligner

    privacy_lock: bool | None = None
    raw_privacy = parsed.get("privacy_lock")
    if isinstance(raw_privacy, bool):
        privacy_lock = raw_privacy

    custom_asr_targets: dict[str, str] = {}
    raw_custom_models = parsed.get("custom_asr_models")
    if isinstance(raw_custom_models, list):
        for entry in raw_custom_models:
            if not isinstance(entry, dict):
                continue
            rel_target = entry.get("relative_target")
            if not isinstance(rel_target, str) or not rel_target.strip():
                continue
            cleaned_target = rel_target.strip()
            asset_id = entry.get("asset_id")
            if isinstance(asset_id, str) and asset_id.strip():
                custom_asr_targets[asset_id.strip()] = cleaned_target
            hf_repo_id = entry.get("hf_repo_id")
            if isinstance(hf_repo_id, str) and hf_repo_id.strip():
                custom_asr_targets[hf_repo_id.strip()] = cleaned_target

    return RuntimeConfigOverrides(
        models_dir=models_dir,
        ffmpeg_path=ffmpeg_path,
        asr_num_threads=asr_num_threads,
        use_forced_aligner=use_forced_aligner,
        privacy_lock=privacy_lock,
        custom_asr_targets=custom_asr_targets,
    )


class OfflinePrivacyBlockedError(RuntimeError):
    """Raised when an outbound non-loopback network request is blocked by the offline privacy lock."""

    def __init__(self, *, host: str, url: str = "", message: str | None = None) -> None:
        self.code = OFFLINE_PRIVACY_ERROR_CODE
        self.host = host
        self.url = url
        detail = message or f"Outbound request to {host!r} blocked because global offline privacy lock is active."
        super().__init__(detail)


class PrivacyLockController:
    """Thread-safe runtime state holder for the global offline privacy lock."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        reason: str = "",
        allowed_lan_ips: Collection[str] = (),
    ) -> None:
        self._lock = threading.RLock()
        self._enabled = bool(enabled)
        self._reason = str(reason)
        self._allowed_lan_ips: frozenset[str] = frozenset(ip.strip() for ip in allowed_lan_ips if ip.strip())

    def is_enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def reason(self) -> str:
        with self._lock:
            return self._reason

    @property
    def allowed_lan_ips(self) -> frozenset[str]:
        with self._lock:
            return self._allowed_lan_ips

    def set_enabled(self, enabled: bool, *, reason: str = "") -> tuple[bool, bool]:
        """Update privacy lock state and return `(changed, current_enabled)`."""
        with self._lock:
            next_enabled = bool(enabled)
            changed = next_enabled != self._enabled or (reason != "" and reason != self._reason)
            self._enabled = next_enabled
            self._reason = str(reason)
            return changed, self._enabled

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            return {
                "enabled": self._enabled,
                "reason": self._reason,
                "allowed_lan_ips": sorted(self._allowed_lan_ips),
            }


def _default_addrinfo_resolver(host: str, port: int | None) -> list[tuple[int, int, int, str, tuple[object, ...]]]:
    return list(socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP))


def is_host_allowed_under_privacy_lock(
    host: str | None,
    *,
    allowed_lan_ips: Collection[str] = (),
    resolver: AddrInfoResolver | None = None,
) -> bool:
    """Return True iff `host` is permitted while the global offline privacy lock is active.

    Permitted targets:
    1. Literal loopback IPs (`127.0.0.0/8`, `::1`).
    2. Literal `"localhost"` ONLY when every resolved address is loopback (anti-hosts-hijack).
    3. Explicitly whitelisted LAN IP literals configured by the user.

    All other hostnames are rejected immediately WITHOUT performing DNS resolution (anti-DNS-rebinding).
    """
    if not host:
        return False

    cleaned = host.strip().lower().rstrip(".")
    if not cleaned:
        return False

    # Strip IPv6 brackets and optional zone identifier if present.
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    ip_candidate = cleaned.split("%", 1)[0]

    allowed_ips: set[str] = set()
    for raw_ip in allowed_lan_ips:
        try:
            allowed_ips.add(str(ipaddress.ip_address(raw_ip.strip())))
        except ValueError:
            continue

    try:
        parsed_ip = ipaddress.ip_address(ip_candidate)
    except ValueError:
        parsed_ip = None

    if parsed_ip is not None:
        return bool(parsed_ip.is_loopback or str(parsed_ip) in allowed_ips)

    if cleaned == "localhost":
        resolve_fn = resolver if resolver is not None else _default_addrinfo_resolver
        try:
            records = resolve_fn("localhost", None)
        except OSError:
            return False
        if not records:
            return False
        for record in records:
            sockaddr = record[4]
            if not sockaddr:
                return False
            resolved_host = str(sockaddr[0]).split("%", 1)[0]
            try:
                resolved_ip = ipaddress.ip_address(resolved_host)
            except ValueError:
                return False
            if not resolved_ip.is_loopback:
                return False
        return True

    # Reject any non-localhost domain name without performing DNS lookup.
    return False


class OfflineGuardedTransport(httpx.AsyncBaseTransport):
    """Transport-layer hard block preventing any non-loopback traffic when privacy lock is enabled."""

    def __init__(
        self,
        *,
        privacy_lock_getter: Callable[[], bool],
        inner: httpx.AsyncBaseTransport | None = None,
        allowed_lan_ips: Collection[str] = (),
        resolver: AddrInfoResolver | None = None,
    ) -> None:
        self._privacy_lock_getter = privacy_lock_getter
        self._inner = inner if inner is not None else httpx.AsyncHTTPTransport(trust_env=False)
        self._allowed_lan_ips = tuple(allowed_lan_ips)
        self._resolver = resolver

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self._privacy_lock_getter():
            host = request.url.host or ""
            if not is_host_allowed_under_privacy_lock(
                host,
                allowed_lan_ips=self._allowed_lan_ips,
                resolver=self._resolver,
            ):
                raise OfflinePrivacyBlockedError(host=host, url=str(request.url))
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def create_guarded_async_client(
    *,
    privacy_lock_getter: Callable[[], bool],
    inner_transport: httpx.AsyncBaseTransport | None = None,
    allowed_lan_ips: Collection[str] = (),
    resolver: AddrInfoResolver | None = None,
    timeout: float = 10.0,
) -> httpx.AsyncClient:
    """Create an `httpx.AsyncClient` with `trust_env=False` and `OfflineGuardedTransport`."""
    transport = OfflineGuardedTransport(
        privacy_lock_getter=privacy_lock_getter,
        inner=inner_transport,
        allowed_lan_ips=allowed_lan_ips,
        resolver=resolver,
    )
    return httpx.AsyncClient(transport=transport, trust_env=False, timeout=timeout)


def write_gateway_discovery(
    run_dir: Path,
    *,
    host: str,
    port: int,
    instance_id: str,
    channel: GatewayChannel = "wield-dev",
    launched_by: LaunchOrigin = "core",
    pid: int | None = None,
    create_time: float | None = None,
) -> Path:
    """Atomically write `run/gateway.json` via same-directory temp file + fsync + os.replace."""
    resolved_pid = pid if pid is not None else os.getpid()
    resolved_ctime = create_time
    if resolved_ctime is None:
        try:
            resolved_ctime = float(psutil.Process(resolved_pid).create_time())
        except psutil.Error:
            resolved_ctime = 0.0

    dto = GatewayDiscovery(
        host=host,
        port=port,
        pid=resolved_pid,
        create_time=resolved_ctime,
        instance_id=instance_id,
        channel=channel,
        launched_by=launched_by,
    )
    run_dir.mkdir(parents=True, exist_ok=True)
    target = run_dir / "gateway.json"
    tmp_path = run_dir / f".gateway.json.{uuid.uuid4().hex}.wield-tmp"
    payload = json.dumps(dto.to_dict(), ensure_ascii=False, indent=2) + "\n"
    try:
        with tmp_path.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return target


def remove_gateway_discovery(run_dir: Path, *, instance_id: str | None = None) -> bool:
    """Remove `run/gateway.json` if present (and matching `instance_id` when supplied)."""
    target = run_dir / "gateway.json"
    if not target.is_file():
        return False
    if instance_id is not None:
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("instance_id") not in {None, "", instance_id}:
                return False
        except (OSError, ValueError):
            pass
    target.unlink(missing_ok=True)
    return True
