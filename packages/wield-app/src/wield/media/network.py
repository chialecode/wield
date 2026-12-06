"""Outbound proxy resolution, loopback bypass, and Offline Privacy Lock guarded HTTP transport.

Hard invariants:
1. Offline Privacy Lock (`privacy_lock=True`) ALWAYS wins over any proxy setting and blocks
   non-loopback outbound HTTP requests with zero bytes transmitted and zero external DNS lookups.
2. Every `httpx.HTTPTransport` instantiated here hardcodes `trust_env=False` so ambient OS/env
   proxies can NEVER silently intercept loopback traffic (`127.0.0.1`, `::1`, `localhost`) or
   bypass Offline Privacy Lock.
3. Proxy URLs support `http`, `https`, `socks5`, and `socks5h` (via MIT `socksio`) and reject
   embedded credentials; credentials present in OS/env proxy strings are always redacted before UI display.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
import contextlib
from dataclasses import dataclass
import ipaddress
import os
import socket
import threading
import time
from urllib.parse import urlsplit, urlunsplit
import urllib.request

import httpx

from wield.core.config import ALLOWED_PROXY_SCHEMES, NetworkConfig
from wield.media.asset_catalog import validate_http_url

CONNECTIVITY_USER_AGENT = "wield-connectivity-probe/1"
LOOPBACK_NO_PROXY_ENTRIES: tuple[str, ...] = ("127.0.0.1", "localhost", "::1")
_PROXY_ENV_VARS: tuple[str, ...] = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)
_NO_PROXY_ENV_VARS: tuple[str, ...] = ("NO_PROXY", "no_proxy")


class AssetDownloadError(RuntimeError):
    """Base error for managed asset download, verification, or installation failures."""


class OfflinePrivacyBlockedError(AssetDownloadError):
    """Raised when Offline Privacy Lock blocks a non-loopback network transfer."""


@dataclass(frozen=True, slots=True)
class SystemProxyInfo:
    """Detected OS / environment outbound proxy configuration."""

    enabled: bool
    http_proxy: str = ""
    https_proxy: str = ""
    all_proxy: str = ""
    no_proxy: str = ""
    summary: str = ""


def is_loopback_host(host: str) -> bool:
    """Return True iff `host` is a literal loopback IP or `localhost` resolving strictly to loopback.

    Never performs DNS resolution for arbitrary external hostnames (prevents DNS rebinding/exfiltration).
    """
    cleaned = host.strip()
    if not cleaned:
        return False
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if "%" in cleaned:
        cleaned = cleaned.split("%", 1)[0]

    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        pass

    if cleaned.lower() == "localhost":
        try:
            infos = socket.getaddrinfo("localhost", None)
        except OSError:
            return False
        if not infos:
            return False
        for info in infos:
            addr_raw = str(info[4][0])
            if "%" in addr_raw:
                addr_raw = addr_raw.split("%", 1)[0]
            try:
                if not ipaddress.ip_address(addr_raw).is_loopback:
                    return False
            except ValueError:
                return False
        return True

    return False


def assert_url_allowed_by_privacy_lock(
    url: str,
    *,
    privacy_lock: bool,
    allowed_lan_hosts: Collection[str] = (),
) -> None:
    """Block any non-loopback URL immediately when `privacy_lock` is enabled."""
    validated = validate_http_url(url)
    if not privacy_lock:
        return
    host = urlsplit(validated).hostname or ""
    allowed_lower = {item.strip().lower() for item in allowed_lan_hosts if item.strip()}
    if is_loopback_host(host) or host.lower() in allowed_lower:
        return
    raise OfflinePrivacyBlockedError(
        f"Offline Privacy Lock is active and blocked outbound request to {host!r}; "
        "disable Offline Privacy Lock or configure a local binary/model path."
    )


def validate_proxy_url(url: str) -> str:
    """Validate an outbound proxy URL (`http`, `https`, `socks5`, `socks5h`) without credentials."""
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("Proxy URL must not be empty")
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise ValueError("Proxy URL must not contain whitespace or control characters")
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ALLOWED_PROXY_SCHEMES:
        raise ValueError(f"Unsupported proxy URL scheme: {parsed.scheme!r}; expected http, https, socks5, or socks5h")
    if not parsed.hostname:
        raise ValueError(f"Proxy URL is missing hostname: {cleaned!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Credentials embedded in proxy URL are not allowed")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid proxy URL port in {cleaned!r}") from exc
    return cleaned


def redact_proxy_url(url: str) -> str:
    """Safely strip any embedded username/password from a proxy URL before UI display or logging."""
    cleaned = url.strip()
    if not cleaned:
        return ""
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return cleaned.rsplit("@", 1)[-1]

    if not parsed.scheme:
        # Handle bare host:port or user:pass@host:port without scheme.
        return cleaned.rsplit("@", 1)[-1]

    netloc = parsed.netloc
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[-1]
    return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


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
    if scheme not in ALLOWED_PROXY_SCHEMES or not parsed.hostname:
        return ""
    try:
        _ = parsed.port
    except ValueError:
        return ""
    return cleaned


def detect_system_proxy() -> SystemProxyInfo:
    """Read active OS / environment proxy settings safely across Windows and Linux."""
    try:
        raw_proxies = urllib.request.getproxies()
    except Exception:
        raw_proxies = {}

    normalized_map = {str(k).strip().lower(): str(v).strip() for k, v in raw_proxies.items() if str(v).strip()}
    http_proxy = _normalize_system_proxy_entry(normalized_map.get("http", ""), default_scheme="http")
    https_proxy = _normalize_system_proxy_entry(normalized_map.get("https", ""), default_scheme="http")
    all_raw = normalized_map.get("all", "") or normalized_map.get("socks", "")
    all_proxy = _normalize_system_proxy_entry(all_raw, default_scheme="http")

    no_proxy_parts: list[str] = []
    for candidate in (
        os.environ.get("NO_PROXY", ""),
        os.environ.get("no_proxy", ""),
        normalized_map.get("no", ""),
    ):
        if candidate and candidate.strip():
            no_proxy_parts.append(candidate.strip())
    no_proxy = _merge_no_proxy_strings(*no_proxy_parts, include_loopback=False)

    enabled = bool(http_proxy or https_proxy or all_proxy)
    if not enabled:
        summary = "Direct (no system proxy detected)"
    else:
        redacted_https = redact_proxy_url(https_proxy)
        redacted_http = redact_proxy_url(http_proxy)
        redacted_all = redact_proxy_url(all_proxy)
        if redacted_http and redacted_https and redacted_http == redacted_https:
            summary = redacted_http
        else:
            pieces: list[str] = []
            if redacted_https:
                pieces.append(f"HTTPS={redacted_https}")
            if redacted_http:
                pieces.append(f"HTTP={redacted_http}")
            if redacted_all and redacted_all not in {redacted_http, redacted_https}:
                pieces.append(f"ALL={redacted_all}")
            summary = ", ".join(pieces)

    return SystemProxyInfo(
        enabled=enabled,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        all_proxy=all_proxy,
        no_proxy=no_proxy,
        summary=summary,
    )


def _split_no_proxy_tokens(no_proxy: str) -> list[str]:
    tokens: list[str] = []
    for chunk in no_proxy.replace(";", ",").split(","):
        cleaned = chunk.strip()
        if cleaned:
            tokens.append(cleaned)
    return tokens


def _merge_no_proxy_strings(*values: str, include_loopback: bool = True) -> str:
    seen: set[str] = set()
    ordered: list[str] = []
    initial: list[str] = list(LOOPBACK_NO_PROXY_ENTRIES) if include_loopback else []
    for raw in (*initial, *values):
        for token in _split_no_proxy_tokens(raw):
            key = token.lower()
            if key not in seen:
                seen.add(key)
                ordered.append(token)
    return ",".join(ordered)


def _strip_optional_port(pattern: str) -> str:
    cleaned = pattern.strip()
    if cleaned.startswith("["):
        end_bracket = cleaned.find("]")
        if end_bracket != -1:
            return cleaned[1:end_bracket]
        return cleaned.strip("[]")
    if "/" in cleaned:
        return cleaned
    if cleaned.count(":") == 1:
        host_part, _, port_part = cleaned.partition(":")
        if port_part.isdigit():
            return host_part
    return cleaned


def should_bypass_proxy(host: str, no_proxy: str = "") -> bool:
    """Return True if `host` MUST bypass outbound proxies (always True for loopback hosts)."""
    cleaned_raw = host.strip()
    if not cleaned_raw:
        return True
    cleaned = cleaned_raw
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if "%" in cleaned:
        cleaned = cleaned.split("%", 1)[0]
    cleaned_lower = cleaned.lower().rstrip(".")
    if not cleaned_lower:
        return True

    if cleaned_lower in {"localhost", "127.0.0.1", "::1"} or cleaned_lower.endswith(".localhost"):
        return True
    if is_loopback_host(cleaned_lower):
        return True

    host_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    with contextlib.suppress(ValueError):
        host_ip = ipaddress.ip_address(cleaned_lower)

    for raw_token in _split_no_proxy_tokens(no_proxy):
        token = raw_token.strip().lower()
        if not token:
            continue
        if token == "*":
            return True
        if token == "<local>":
            if "." not in cleaned_lower and host_ip is None:
                return True
            continue

        pattern = _strip_optional_port(token).lower().rstrip(".")
        if not pattern:
            continue

        if host_ip is not None:
            if "/" in pattern:
                with contextlib.suppress(ValueError):
                    if host_ip in ipaddress.ip_network(pattern, strict=False):
                        return True
                continue
            with contextlib.suppress(ValueError):
                if host_ip == ipaddress.ip_address(pattern):
                    return True
            continue

        if pattern.startswith("*."):
            suffix = pattern[1:]  # ".example.com"
            bare = pattern[2:]  # "example.com"
            if cleaned_lower == bare or cleaned_lower.endswith(suffix):
                return True
        elif pattern.startswith("."):
            bare = pattern[1:]
            if cleaned_lower == bare or cleaned_lower.endswith(pattern):
                return True
        else:
            if cleaned_lower == pattern or cleaned_lower.endswith(f".{pattern}"):
                return True

    return False


def resolve_effective_proxy(
    network_cfg: NetworkConfig | None,
    target_url: str,
    *,
    privacy_lock: bool = False,
) -> str | None:
    """Resolve the active proxy URL for `target_url`, returning `None` for direct / loopback / locked."""
    if privacy_lock:
        return None
    if network_cfg is None or network_cfg.proxy_mode == "direct":
        return None

    parsed = urlsplit(target_url.strip())
    scheme = parsed.scheme.lower()
    host = parsed.hostname or ""
    if not host or is_loopback_host(host):
        return None

    if network_cfg.proxy_mode == "custom":
        if should_bypass_proxy(host, network_cfg.no_proxy):
            return None
        raw_custom = network_cfg.proxy_url.strip()
        if not raw_custom:
            return None
        return validate_proxy_url(raw_custom)

    # proxy_mode == "system"
    sys_info = detect_system_proxy()
    if not sys_info.enabled:
        return None
    combined_no_proxy = _merge_no_proxy_strings(sys_info.no_proxy, network_cfg.no_proxy, include_loopback=False)
    if should_bypass_proxy(host, combined_no_proxy):
        return None

    if scheme == "https":
        candidate = sys_info.https_proxy or sys_info.all_proxy
    elif scheme == "http":
        candidate = sys_info.http_proxy or sys_info.all_proxy
    else:
        candidate = sys_info.all_proxy or sys_info.https_proxy or sys_info.http_proxy
    return candidate or None


def build_subprocess_proxy_env(
    base_env: Mapping[str, str],
    network_cfg: NetworkConfig | None,
    *,
    privacy_lock: bool = False,
) -> dict[str, str]:
    """Build sanitized subprocess proxy environment variables (strictly blocked under Privacy Lock)."""
    if privacy_lock:
        raise OfflinePrivacyBlockedError(
            "Offline Privacy Lock is active; outbound subprocess network proxy environment is blocked."
        )

    env = dict(base_env)
    for var in (*_PROXY_ENV_VARS, *_NO_PROXY_ENV_VARS):
        env.pop(var, None)

    if network_cfg is None or network_cfg.proxy_mode == "direct":
        return env

    if network_cfg.proxy_mode == "custom":
        custom_url = network_cfg.proxy_url.strip()
        if custom_url:
            validated = validate_proxy_url(custom_url)
            for var in _PROXY_ENV_VARS:
                env[var] = validated
        no_proxy_val = _merge_no_proxy_strings(network_cfg.no_proxy, include_loopback=True)
        env["NO_PROXY"] = no_proxy_val
        env["no_proxy"] = no_proxy_val
        return env

    # proxy_mode == "system"
    sys_info = detect_system_proxy()
    http_val = sys_info.http_proxy or sys_info.all_proxy
    https_val = sys_info.https_proxy or sys_info.all_proxy
    all_val = sys_info.all_proxy
    if http_val:
        env["HTTP_PROXY"] = http_val
        env["http_proxy"] = http_val
    if https_val:
        env["HTTPS_PROXY"] = https_val
        env["https_proxy"] = https_val
    if all_val:
        env["ALL_PROXY"] = all_val
        env["all_proxy"] = all_val
    no_proxy_val = _merge_no_proxy_strings(sys_info.no_proxy, network_cfg.no_proxy, include_loopback=True)
    env["NO_PROXY"] = no_proxy_val
    env["no_proxy"] = no_proxy_val
    return env


class OfflineGuardedTransport(httpx.BaseTransport):
    """`httpx` transport enforcing Offline Privacy Lock, loopback isolation, and explicit proxy routing."""

    def __init__(
        self,
        *,
        privacy_lock_getter: Callable[[], bool],
        inner_transport: httpx.BaseTransport | None = None,
        network_config_getter: Callable[[], NetworkConfig] | None = None,
        allowed_lan_hosts: Collection[str] = (),
        trust_env: bool = False,
    ) -> None:
        del trust_env  # Hard invariant: every underlying httpx.HTTPTransport uses trust_env=False.
        self._privacy_lock_getter = privacy_lock_getter
        self._network_config_getter = network_config_getter
        self._allowed_lan_hosts = frozenset(item.strip().lower() for item in allowed_lan_hosts if item.strip())
        self._owns_inner = inner_transport is None
        self._inner_override = inner_transport
        self._direct_transport = httpx.HTTPTransport(trust_env=False) if inner_transport is None else None
        self._proxy_transports: dict[str, httpx.HTTPTransport] = {}
        self._lock = threading.Lock()

    def _get_or_create_proxy_transport(self, proxy_url: str) -> httpx.HTTPTransport:
        with self._lock:
            existing = self._proxy_transports.get(proxy_url)
            if existing is not None:
                return existing
            created = httpx.HTTPTransport(proxy=proxy_url, trust_env=False)
            self._proxy_transports[proxy_url] = created
            return created

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        # HARD INVARIANT: Check Offline Privacy Lock FIRST before any proxy lookup or socket call!
        host = request.url.host or ""
        if self._privacy_lock_getter():
            if not is_loopback_host(host) and host.lower() not in self._allowed_lan_hosts:
                raise OfflinePrivacyBlockedError(
                    f"Offline Privacy Lock blocked outbound HTTP request to {host!r}; zero bytes transmitted."
                )

        if self._inner_override is not None:
            return self._inner_override.handle_request(request)

        assert self._direct_transport is not None
        if is_loopback_host(host):
            return self._direct_transport.handle_request(request)

        net_cfg = self._network_config_getter() if self._network_config_getter is not None else None
        effective_proxy = resolve_effective_proxy(net_cfg, str(request.url), privacy_lock=False)
        if not effective_proxy:
            return self._direct_transport.handle_request(request)

        proxy_transport = self._get_or_create_proxy_transport(effective_proxy)
        return proxy_transport.handle_request(request)

    def close(self) -> None:
        if self._direct_transport is not None:
            self._direct_transport.close()
        with self._lock:
            transports = list(self._proxy_transports.values())
            self._proxy_transports.clear()
        for transport in transports:
            transport.close()


def test_endpoint_connectivity(
    url: str,
    *,
    network_cfg: NetworkConfig | None,
    privacy_lock: bool,
    timeout_sec: float = 5.0,
    transport: httpx.BaseTransport | None = None,
) -> tuple[bool, int, str]:
    """Run a bounded HTTP connectivity probe through `OfflineGuardedTransport` (`trust_env=False`).

    Raises `OfflinePrivacyBlockedError` immediately when `privacy_lock=True` for non-loopback URLs.
    Returns `(ok, status_code, detail_message)`.
    """
    validated = validate_http_url(url)
    assert_url_allowed_by_privacy_lock(validated, privacy_lock=privacy_lock)

    guarded = OfflineGuardedTransport(
        privacy_lock_getter=lambda: privacy_lock,
        inner_transport=transport,
        network_config_getter=(lambda: network_cfg) if network_cfg is not None else None,
    )
    timeout = httpx.Timeout(timeout_sec)
    started = time.monotonic()

    try:
        with httpx.Client(
            transport=guarded,
            trust_env=False,
            follow_redirects=True,
            timeout=timeout,
            headers={"User-Agent": CONNECTIVITY_USER_AGENT},
        ) as client:
            resp = client.head(validated)
            status = resp.status_code
            if status in {405, 501}:
                with client.stream("GET", validated) as get_resp:
                    status = get_resp.status_code
    except OfflinePrivacyBlockedError:
        raise
    except (httpx.HTTPError, OSError, ValueError) as exc:
        elapsed_ms = int(round((time.monotonic() - started) * 1000.0))
        return False, 0, f"{exc} ({elapsed_ms} ms)"

    elapsed_ms = int(round((time.monotonic() - started) * 1000.0))
    ok = 200 <= status < 400
    return ok, status, f"HTTP {status} ({elapsed_ms} ms)"


# Prevent pytest from collecting this helper when imported into test modules.
test_endpoint_connectivity.__dict__["__test__"] = False


__all__ = [
    "AssetDownloadError",
    "CONNECTIVITY_USER_AGENT",
    "LOOPBACK_NO_PROXY_ENTRIES",
    "OfflineGuardedTransport",
    "OfflinePrivacyBlockedError",
    "SystemProxyInfo",
    "assert_url_allowed_by_privacy_lock",
    "build_subprocess_proxy_env",
    "detect_system_proxy",
    "is_loopback_host",
    "redact_proxy_url",
    "resolve_effective_proxy",
    "should_bypass_proxy",
    "test_endpoint_connectivity",
    "validate_proxy_url",
]
