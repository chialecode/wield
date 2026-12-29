"""Immutable configuration, hardened offline privacy lock transport, proxy resolution, and discovery helpers."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from importlib.metadata import version as distribution_version
import ipaddress
import json
import math
import os
from pathlib import Path
import threading
import tomllib
from typing import Literal
from urllib.parse import urlsplit
import urllib.request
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
from wield.sdk.llm_types import (
    DEFAULT_LLM_PROVIDER_TIMEOUT_SEC,
    AddrInfoResolver,
    LlmProviderKind,
    is_loopback_host,
    is_private_lan_ip,
    should_bypass_proxy,
    strip_url_sensitive_parts,
    validate_llm_base_url,
)

GATEWAY_VERSION = distribution_version("wield-gateway")
GatewayChannel = Literal["wield", "wield-sandbox", "wield-test"]
GatewayProxyMode = Literal["system", "direct", "custom"]
OFFLINE_PRIVACY_ERROR_CODE = "offline_privacy_lock_active"
ALLOWED_GATEWAY_PROXY_SCHEMES: frozenset[str] = frozenset({"http", "https", "socks5", "socks5h"})


@dataclass(frozen=True, slots=True)
class GatewayNetworkSettings:
    """Outbound proxy preferences lazily read from `[network]` in `config.toml`."""

    proxy_mode: GatewayProxyMode = "system"
    proxy_url: str = ""
    no_proxy: str = ""


@dataclass(frozen=True, slots=True)
class GatewayApiSettings:
    """Exposed loopback OpenAI-compatible API settings lazily read from `[gateway]` in `config.toml`."""

    expose_openai_api: bool = True
    require_api_key: bool = True
    default_provider_id: str = ""
    default_model: str = ""
    exposed_provider_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class GatewayLlmProvider:
    """Configured cloud or loopback LLM provider profile lazily read from `[[llm.providers]]`."""

    provider_id: str
    display_name: str = ""
    kind: LlmProviderKind = "openai_compat"
    base_url: str = ""
    model: str = ""
    secret_id: str = ""
    enabled: bool = True
    timeout_sec: float = DEFAULT_LLM_PROVIDER_TIMEOUT_SEC
    temperature: float = 0.2


class GatewayConfig(BaseModel):
    """Runtime settings for the headless L1 gateway control plane."""

    model_config = ConfigDict(frozen=True)

    host: str = DEFAULT_GATEWAY_HOST
    port: int = Field(default=DEFAULT_GATEWAY_PORT, ge=0, le=65535)
    channel: GatewayChannel = "wield-sandbox"
    privacy_lock: bool = False
    trust_env: bool = False
    version: str = GATEWAY_VERSION
    instance_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    data_dir: Path | None = None
    secrets_dir: Path | None = None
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
    """Live overrides lazily parsed from `config.toml` at request/job start (zero gateway restart)."""

    models_dir: Path | None = None
    ffmpeg_path: Path | None = None
    asr_num_threads: int | None = None
    use_forced_aligner: bool | None = None
    privacy_lock: bool | None = None
    custom_asr_targets: Mapping[str, str] = field(default_factory=dict)
    network: GatewayNetworkSettings = field(default_factory=GatewayNetworkSettings)
    gateway_api: GatewayApiSettings = field(default_factory=GatewayApiSettings)
    llm_providers: tuple[GatewayLlmProvider, ...] = ()
    llm_default_chat_provider_id: str = ""
    llm_default_chat_model: str = ""
    llm_default_translation_provider_id: str = ""


def _validate_gateway_proxy_url(raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        return ""
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        return ""
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ALLOWED_GATEWAY_PROXY_SCHEMES:
        return ""
    if not parsed.hostname:
        return ""
    if parsed.username is not None or parsed.password is not None:
        return ""
    try:
        _ = parsed.port
    except ValueError:
        return ""
    return cleaned


def _normalize_system_proxy_entry(raw: str, *, default_scheme: str = "http") -> str:
    cleaned = raw.strip()
    if not cleaned:
        return ""
    if "://" not in cleaned:
        cleaned = f"{default_scheme}://{cleaned}"
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme == "socks":
        cleaned = "socks5://" + cleaned[len("socks://") :]
        parsed = urlsplit(cleaned)
        scheme = "socks5"
    if scheme not in ALLOWED_GATEWAY_PROXY_SCHEMES or not parsed.hostname:
        return ""
    try:
        _ = parsed.port
    except ValueError:
        return ""
    return cleaned


def _merge_no_proxy(*values: str) -> str:
    seen: set[str] = set()
    ordered: list[str] = []
    for raw in values:
        for chunk in raw.replace(";", ",").split(","):
            token = chunk.strip()
            if token and token.lower() not in seen:
                seen.add(token.lower())
                ordered.append(token)
    return ",".join(ordered)


def resolve_effective_gateway_proxy(
    network: GatewayNetworkSettings | None,
    target_url: str,
    *,
    privacy_lock: bool = False,
    resolver: AddrInfoResolver | None = None,
) -> str | None:
    """Resolve outbound proxy URL for `target_url` honoring Privacy Lock, loopback bypass, and `[network]`."""
    if privacy_lock:
        return None
    if network is None or network.proxy_mode == "direct":
        return None

    parsed = urlsplit(target_url.strip())
    scheme = parsed.scheme.lower()
    host = parsed.hostname or ""
    if not host or is_loopback_host(host, resolver=resolver):
        return None

    if network.proxy_mode == "custom":
        if should_bypass_proxy(host, network.no_proxy, resolver=resolver):
            return None
        validated = _validate_gateway_proxy_url(network.proxy_url)
        return validated or None

    # proxy_mode == "system"
    try:
        raw_proxies = urllib.request.getproxies()
    except Exception:
        raw_proxies = {}
    normalized_map = {str(k).strip().lower(): str(v).strip() for k, v in raw_proxies.items() if str(v).strip()}
    http_proxy = _normalize_system_proxy_entry(normalized_map.get("http", ""), default_scheme="http")
    https_proxy = _normalize_system_proxy_entry(normalized_map.get("https", ""), default_scheme="http")
    all_raw = normalized_map.get("all", "") or normalized_map.get("socks", "")
    all_proxy = _normalize_system_proxy_entry(all_raw, default_scheme="http")

    if not (http_proxy or https_proxy or all_proxy):
        return None

    combined_no_proxy = _merge_no_proxy(
        os.environ.get("NO_PROXY", ""),
        os.environ.get("no_proxy", ""),
        normalized_map.get("no", ""),
        network.no_proxy,
    )
    if should_bypass_proxy(host, combined_no_proxy, resolver=resolver):
        return None

    if scheme == "https":
        return https_proxy or all_proxy or None
    if scheme == "http":
        return http_proxy or all_proxy or None
    return all_proxy or https_proxy or http_proxy or None


def read_runtime_config_overrides(config_file: Path | None) -> RuntimeConfigOverrides:
    """Safely read dynamic path/ASR/network overrides from `config.toml` using stdlib `tomllib`."""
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

    proxy_mode: GatewayProxyMode = "system"
    proxy_url = ""
    no_proxy = ""
    raw_network = parsed.get("network")
    if isinstance(raw_network, dict):
        raw_mode = raw_network.get("proxy_mode")
        if raw_mode == "direct":
            proxy_mode = "direct"
        elif raw_mode == "custom":
            proxy_mode = "custom"
        elif raw_mode == "system":
            proxy_mode = "system"
        raw_proxy_url = raw_network.get("proxy_url")
        if isinstance(raw_proxy_url, str):
            proxy_url = _validate_gateway_proxy_url(raw_proxy_url)
        raw_no_proxy = raw_network.get("no_proxy")
        if isinstance(raw_no_proxy, str):
            no_proxy = raw_no_proxy.strip()

    expose_openai_api = True
    require_api_key = True
    gw_default_provider_id = ""
    gw_default_model = ""
    exposed_provider_ids: list[str] = []
    raw_gateway = parsed.get("gateway")
    if isinstance(raw_gateway, dict):
        raw_expose = raw_gateway.get("expose_openai_api")
        if isinstance(raw_expose, bool):
            expose_openai_api = raw_expose
        raw_require_key = raw_gateway.get("require_api_key")
        if isinstance(raw_require_key, bool):
            require_api_key = raw_require_key
        raw_gw_pid = raw_gateway.get("default_provider_id")
        if isinstance(raw_gw_pid, str):
            gw_default_provider_id = raw_gw_pid.strip()
        raw_gw_model = raw_gateway.get("default_model")
        if isinstance(raw_gw_model, str):
            gw_default_model = raw_gw_model.strip()
        raw_exposed = raw_gateway.get("exposed_provider_ids")
        if isinstance(raw_exposed, list):
            seen_exposed: set[str] = set()
            for item in raw_exposed:
                if isinstance(item, str):
                    cleaned_item = item.strip()
                    if cleaned_item and cleaned_item not in seen_exposed:
                        seen_exposed.add(cleaned_item)
                        exposed_provider_ids.append(cleaned_item)

    llm_providers: list[GatewayLlmProvider] = []
    llm_default_chat_provider_id = ""
    llm_default_chat_model = ""
    llm_default_translation_provider_id = ""
    raw_llm = parsed.get("llm")
    if isinstance(raw_llm, dict):
        raw_chat_pid = raw_llm.get("default_chat_provider_id")
        if isinstance(raw_chat_pid, str):
            llm_default_chat_provider_id = raw_chat_pid.strip()
        raw_chat_model = raw_llm.get("default_chat_model")
        if isinstance(raw_chat_model, str):
            llm_default_chat_model = raw_chat_model.strip()
        raw_trans_pid = raw_llm.get("default_translation_provider_id")
        if isinstance(raw_trans_pid, str):
            llm_default_translation_provider_id = raw_trans_pid.strip()
        raw_providers = raw_llm.get("providers")
        if isinstance(raw_providers, list):
            seen_provider_ids: set[str] = set()
            for entry in raw_providers:
                if not isinstance(entry, dict):
                    continue
                raw_pid = entry.get("provider_id")
                if not isinstance(raw_pid, str):
                    continue
                pid = raw_pid.strip()
                if (
                    not pid
                    or pid in seen_provider_ids
                    or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in pid)
                ):
                    continue
                raw_base = entry.get("base_url")
                if not isinstance(raw_base, str):
                    continue
                try:
                    valid_base = validate_llm_base_url(raw_base)
                except ValueError:
                    continue
                raw_display = entry.get("display_name")
                display_name = raw_display.strip() if isinstance(raw_display, str) and raw_display.strip() else pid
                raw_kind = entry.get("kind")
                kind: LlmProviderKind
                if raw_kind == "ollama":
                    kind = "ollama"
                elif raw_kind == "lm_studio":
                    kind = "lm_studio"
                else:
                    kind = "openai_compat"
                raw_model = entry.get("model")
                model_name = raw_model.strip() if isinstance(raw_model, str) else ""
                raw_secret_id = entry.get("secret_id")
                secret_id = raw_secret_id.strip() if isinstance(raw_secret_id, str) else ""
                raw_enabled = entry.get("enabled")
                enabled = raw_enabled if isinstance(raw_enabled, bool) else True

                timeout_sec = DEFAULT_LLM_PROVIDER_TIMEOUT_SEC
                raw_timeout = entry.get("timeout_sec")
                if isinstance(raw_timeout, int | float) and not isinstance(raw_timeout, bool):
                    val = float(raw_timeout)
                    if math.isfinite(val):
                        timeout_sec = max(1.0, min(600.0, val))

                temperature = 0.2
                raw_temp = entry.get("temperature")
                if isinstance(raw_temp, int | float) and not isinstance(raw_temp, bool):
                    val = float(raw_temp)
                    if math.isfinite(val):
                        temperature = max(0.0, min(2.0, val))

                seen_provider_ids.add(pid)
                llm_providers.append(
                    GatewayLlmProvider(
                        provider_id=pid,
                        display_name=display_name,
                        kind=kind,
                        base_url=valid_base,
                        model=model_name,
                        secret_id=secret_id,
                        enabled=enabled,
                        timeout_sec=timeout_sec,
                        temperature=temperature,
                    )
                )

    return RuntimeConfigOverrides(
        models_dir=models_dir,
        ffmpeg_path=ffmpeg_path,
        asr_num_threads=asr_num_threads,
        use_forced_aligner=use_forced_aligner,
        privacy_lock=privacy_lock,
        custom_asr_targets=custom_asr_targets,
        network=GatewayNetworkSettings(
            proxy_mode=proxy_mode,
            proxy_url=proxy_url,
            no_proxy=no_proxy,
        ),
        gateway_api=GatewayApiSettings(
            expose_openai_api=expose_openai_api,
            require_api_key=require_api_key,
            default_provider_id=gw_default_provider_id,
            default_model=gw_default_model,
            exposed_provider_ids=tuple(exposed_provider_ids),
        ),
        llm_providers=tuple(llm_providers),
        llm_default_chat_provider_id=llm_default_chat_provider_id,
        llm_default_chat_model=llm_default_chat_model,
        llm_default_translation_provider_id=llm_default_translation_provider_id,
    )


class OfflinePrivacyBlockedError(RuntimeError):
    """Raised when an outbound non-loopback network request is blocked by the offline privacy lock."""

    def __init__(self, *, host: str, url: str = "", message: str | None = None) -> None:
        self.code = OFFLINE_PRIVACY_ERROR_CODE
        self.host = host
        self.url = strip_url_sensitive_parts(url)
        detail = message or f"Outbound request to {host!r} blocked because global offline privacy lock is active."
        super().__init__(detail)


def _normalize_allowed_lan_ips(allowed_lan_ips: Collection[str]) -> frozenset[str]:
    """Keep strictly RFC1918 IPv4 / ULA IPv6 literals from `allowed_lan_ips`."""
    normalized: set[str] = set()
    for raw_ip in allowed_lan_ips:
        cleaned = raw_ip.strip()
        if not cleaned or not is_private_lan_ip(cleaned):
            continue
        bare = cleaned[1:-1] if cleaned.startswith("[") and cleaned.endswith("]") else cleaned
        bare = bare.split("%", 1)[0]
        try:
            parsed = ipaddress.ip_address(bare)
        except ValueError:
            continue
        if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
            normalized.add(str(parsed.ipv4_mapped))
        else:
            normalized.add(str(parsed))
    return frozenset(normalized)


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
        self._allowed_lan_ips: frozenset[str] = _normalize_allowed_lan_ips(allowed_lan_ips)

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


def is_host_allowed_under_privacy_lock(
    host: str | None,
    *,
    allowed_lan_ips: Collection[str] = (),
    resolver: AddrInfoResolver | None = None,
) -> bool:
    """Return True iff `host` is permitted while the global offline privacy lock is active.

    Permitted targets:
    1. Literal loopback IPs (`127.0.0.0/8`, `::1`, `::ffff:127.0.0.0/8`).
    2. Literal `"localhost"` ONLY when every resolved address is loopback (anti-hosts-hijack).
    3. Explicitly whitelisted RFC1918 / ULA private LAN IP literals only (public, unspecified
       `0.0.0.0`/`::`, link-local, or domain entries in `allowed_lan_ips` are ignored).

    All other hostnames (`localhost.evil.com`, `127.0.0.1.evil.com`, cloud APIs) are rejected
    immediately WITHOUT performing DNS resolution (anti-DNS-rebinding).
    """
    if not host:
        return False

    if is_loopback_host(host, resolver=resolver):
        return True

    if not allowed_lan_ips:
        return False

    cleaned = host.strip().lower().rstrip(".")
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    ip_candidate = cleaned.split("%", 1)[0]

    if not is_private_lan_ip(ip_candidate):
        return False

    try:
        parsed_ip = ipaddress.ip_address(ip_candidate)
    except ValueError:
        return False
    canonical = (
        str(parsed_ip.ipv4_mapped)
        if isinstance(parsed_ip, ipaddress.IPv6Address) and parsed_ip.ipv4_mapped is not None
        else str(parsed_ip)
    )
    allowed_set = _normalize_allowed_lan_ips(allowed_lan_ips)
    return canonical in allowed_set


class OfflineGuardedTransport(httpx.AsyncBaseTransport):
    """Hardened async transport enforcing Privacy Lock first, direct loopback, and live `[network]` proxy.

    Hard invariants:
    1. Privacy Lock is evaluated FIRST on actual `request.url.host` before any proxy lookup or DNS.
    2. Every underlying `httpx.AsyncHTTPTransport` hardcodes `trust_env=False`.
    3. Loopback targets ALWAYS bypass proxies directly.
    """

    def __init__(
        self,
        *,
        privacy_lock_getter: Callable[[], bool],
        inner: httpx.AsyncBaseTransport | None = None,
        allowed_lan_ips: Collection[str] = (),
        resolver: AddrInfoResolver | None = None,
        network_settings_getter: Callable[[], GatewayNetworkSettings | None] | None = None,
    ) -> None:
        self._privacy_lock_getter = privacy_lock_getter
        self._inner_override = inner
        self._direct = httpx.AsyncHTTPTransport(trust_env=False) if inner is None else None
        self._allowed_lan_ips = tuple(allowed_lan_ips)
        self._resolver = resolver
        self._network_settings_getter = network_settings_getter
        self._proxy_transports: dict[str, httpx.AsyncHTTPTransport] = {}
        self._proxy_lock = threading.Lock()

    def _get_or_create_proxy_transport(self, proxy_url: str) -> httpx.AsyncHTTPTransport:
        with self._proxy_lock:
            existing = self._proxy_transports.get(proxy_url)
            if existing is not None:
                return existing
            created = httpx.AsyncHTTPTransport(proxy=proxy_url, trust_env=False)
            self._proxy_transports[proxy_url] = created
            return created

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        # HARD INVARIANT: check Offline Privacy Lock FIRST before any proxy lookup or socket open.
        host = request.url.host or ""
        if self._privacy_lock_getter():
            if not is_host_allowed_under_privacy_lock(
                host,
                allowed_lan_ips=self._allowed_lan_ips,
                resolver=self._resolver,
            ):
                raise OfflinePrivacyBlockedError(
                    host=host,
                    url=strip_url_sensitive_parts(str(request.url)),
                )

        if self._inner_override is not None:
            return await self._inner_override.handle_async_request(request)

        assert self._direct is not None
        if is_loopback_host(host, resolver=self._resolver):
            return await self._direct.handle_async_request(request)

        if self._network_settings_getter is not None:
            net_settings = self._network_settings_getter()
            effective_proxy = resolve_effective_gateway_proxy(
                net_settings,
                str(request.url),
                privacy_lock=False,
                resolver=self._resolver,
            )
            if effective_proxy:
                proxy_transport = self._get_or_create_proxy_transport(effective_proxy)
                return await proxy_transport.handle_async_request(request)

        return await self._direct.handle_async_request(request)

    async def aclose(self) -> None:
        if self._inner_override is not None:
            await self._inner_override.aclose()
        if self._direct is not None:
            await self._direct.aclose()
        with self._proxy_lock:
            transports = list(self._proxy_transports.values())
            self._proxy_transports.clear()
        for transport in transports:
            await transport.aclose()


def create_guarded_async_client(
    *,
    privacy_lock_getter: Callable[[], bool],
    inner_transport: httpx.AsyncBaseTransport | None = None,
    allowed_lan_ips: Collection[str] = (),
    resolver: AddrInfoResolver | None = None,
    network_settings_getter: Callable[[], GatewayNetworkSettings | None] | None = None,
    timeout: float = 10.0,
) -> httpx.AsyncClient:
    """Create an `httpx.AsyncClient` with `trust_env=False`, `follow_redirects=False`, and `OfflineGuardedTransport`."""
    transport = OfflineGuardedTransport(
        privacy_lock_getter=privacy_lock_getter,
        inner=inner_transport,
        allowed_lan_ips=allowed_lan_ips,
        resolver=resolver,
        network_settings_getter=network_settings_getter,
    )
    return httpx.AsyncClient(
        transport=transport,
        trust_env=False,
        follow_redirects=False,
        timeout=timeout,
    )


def write_gateway_discovery(
    run_dir: Path,
    *,
    host: str,
    port: int,
    instance_id: str,
    channel: GatewayChannel = "wield-sandbox",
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
