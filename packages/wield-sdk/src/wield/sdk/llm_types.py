"""Zero-dependency LLM routing DTOs, subtitle translation/display enums, and URL/loopback guards.

Strictly Python standard library only so both L0 (`wield-app`) and L1 (`wield-gateway`) share
identical URL validation, strict loopback detection, RFC1918/ULA LAN allowlist checks, and
proxy-bypass matching rules.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import contextlib
from dataclasses import dataclass
import ipaddress
import math
import socket
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

LlmProviderKind = Literal["openai_compat", "ollama", "lm_studio"]
LlmChatRole = Literal["system", "user", "assistant"]
LlmPromptStyle = Literal["anime_radio", "general"]
SubtitleTranslationMode = Literal["polish_only", "polish_and_translate", "translate_only"]
SubtitleDisplayMode = Literal["original", "translation_only", "bilingual_src_top", "bilingual_tgt_top"]
SubtitleExportVariant = Literal[
    "srt",
    "txt",
    "polished_srt",
    "translated_srt",
    "bilingual_srt",
    "bilingual_srt_tgt_top",
    "bilingual_srt_src_top",
    "bilingual_ass",
    "bilingual_ass_tgt_top",
    "bilingual_ass_src_top",
]

VALID_LLM_PROVIDER_KINDS: frozenset[str] = frozenset({"openai_compat", "ollama", "lm_studio"})
VALID_LLM_CHAT_ROLES: frozenset[str] = frozenset({"system", "user", "assistant"})
VALID_LLM_PROMPT_STYLES: frozenset[str] = frozenset({"anime_radio", "general"})
VALID_SUBTITLE_TRANSLATION_MODES: frozenset[str] = frozenset({"polish_only", "polish_and_translate", "translate_only"})
VALID_SUBTITLE_DISPLAY_MODES: frozenset[str] = frozenset(
    {"original", "translation_only", "bilingual_src_top", "bilingual_tgt_top"}
)
VALID_SUBTITLE_EXPORT_VARIANTS: frozenset[str] = frozenset(
    {
        "srt",
        "txt",
        "polished_srt",
        "translated_srt",
        "bilingual_srt",
        "bilingual_srt_tgt_top",
        "bilingual_srt_src_top",
        "bilingual_ass",
        "bilingual_ass_tgt_top",
        "bilingual_ass_src_top",
    }
)

DEFAULT_LLM_PROVIDER_TIMEOUT_SEC = 60.0
DEFAULT_LLM_TEST_TIMEOUT_SEC = 15.0
MAX_LLM_RESPONSE_BYTES = 8 * 1024 * 1024

AddrInfoResolver = Callable[[str, int | None], list[tuple[int, int, int, str, tuple[object, ...]]]]

_RFC1918_IPV4_NETWORKS: tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
)
_ULA_IPV6_NETWORK = ipaddress.IPv6Network("fc00::/7")


def _default_addrinfo_resolver(host: str, port: int | None) -> list[tuple[int, int, int, str, tuple[object, ...]]]:
    return list(socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP))


def _normalize_host_literal(host: str) -> str:
    cleaned = host.strip().lower().rstrip(".")
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if "%" in cleaned:
        cleaned = cleaned.split("%", 1)[0]
    return cleaned


def _parse_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _is_ip_loopback(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return bool(ip.ipv4_mapped.is_loopback)
    return bool(ip.is_loopback)


def is_private_lan_ip(host: str | None) -> bool:
    """Return True iff `host` is a literal private RFC1918 IPv4 or ULA IPv6 address (never loopback/public/0.0.0.0)."""
    if not host:
        return False
    cleaned = _normalize_host_literal(host)
    if not cleaned:
        return False
    parsed_ip = _parse_ip_literal(cleaned)
    if parsed_ip is None:
        return False
    if isinstance(parsed_ip, ipaddress.IPv6Address) and parsed_ip.ipv4_mapped is not None:
        mapped = parsed_ip.ipv4_mapped
        return any(mapped in net for net in _RFC1918_IPV4_NETWORKS)
    if isinstance(parsed_ip, ipaddress.IPv4Address):
        return any(parsed_ip in net for net in _RFC1918_IPV4_NETWORKS)
    return (
        parsed_ip in _ULA_IPV6_NETWORK
        and not parsed_ip.is_loopback
        and not parsed_ip.is_unspecified
        and not parsed_ip.is_link_local
        and not parsed_ip.is_multicast
    )


def is_loopback_host(host: str | None, *, resolver: AddrInfoResolver | None = None) -> bool:
    """Return True iff `host` is a loopback IP literal or `localhost` resolving strictly to loopback.

    Security invariants:
    - Literal loopback IPs (`127.0.0.0/8`, `::1`, `::ffff:127.0.0.0/8`) return True with 0 DNS calls.
    - Unspecified (`0.0.0.0`, `::`), non-loopback IPv4-mapped IPv6 (`::ffff:8.8.8.8`), and spoofed
      domains (`localhost.evil.com`, `127.0.0.1.evil.com`) return False with 0 DNS calls.
    - Literal `"localhost"` returns True ONLY when `getaddrinfo` returns >=1 records and 100% of
      resolved addresses are loopback (blocks `/etc/hosts` hijack).
    """
    if not host:
        return False
    raw_stripped = host.strip().lower().rstrip(".")
    if not raw_stripped:
        return False
    cleaned = _normalize_host_literal(raw_stripped)
    if not cleaned:
        return False

    parsed_ip = _parse_ip_literal(cleaned)
    if parsed_ip is not None:
        return _is_ip_loopback(parsed_ip)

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
            resolved_raw = str(sockaddr[0]).split("%", 1)[0]
            resolved_ip = _parse_ip_literal(resolved_raw)
            if resolved_ip is None or not _is_ip_loopback(resolved_ip):
                return False
        return True

    return False


def validate_llm_base_url(url: str) -> str:
    """Validate an OpenAI-compatible (cloud or local loopback) base URL (`http`/`https`, no creds/query/fragment)."""
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("LLM base URL must not be empty")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("LLM base URL must not contain whitespace or control characters")
    if "\\" in cleaned:
        raise ValueError("LLM base URL must not contain backslashes")

    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError(f"Unsupported LLM base URL scheme {parsed.scheme!r}; expected http or https")
    if not parsed.hostname:
        raise ValueError(f"LLM base URL is missing a valid hostname: {cleaned!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Credentials embedded in LLM base URL are not allowed")
    if parsed.query or parsed.fragment:
        raise ValueError("LLM base URL must not contain query parameters or fragments")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid port in LLM base URL: {cleaned!r}") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError(f"LLM base URL port out of range: {port}")

    normalized_path = parsed.path.rstrip("/")
    return urlunsplit((scheme, parsed.netloc, normalized_path, "", ""))


def strip_url_sensitive_parts(url: str) -> str:
    """Strip userinfo, query string, and fragment from a URL before placing it in errors or logs."""
    cleaned = url.strip()
    if not cleaned:
        return ""
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return cleaned.split("?", 1)[0].split("#", 1)[0].rsplit("@", 1)[-1]
    netloc = parsed.netloc.rsplit("@", 1)[-1] if "@" in parsed.netloc else parsed.netloc
    return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))


def _split_no_proxy_tokens(no_proxy: str) -> list[str]:
    tokens: list[str] = []
    for chunk in no_proxy.replace(";", ",").split(","):
        cleaned = chunk.strip()
        if cleaned:
            tokens.append(cleaned)
    return tokens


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


def should_bypass_proxy(
    host: str,
    no_proxy: str = "",
    *,
    resolver: AddrInfoResolver | None = None,
) -> bool:
    """Return True if `host` must bypass outbound proxies (always True for loopback targets)."""
    cleaned = _normalize_host_literal(host)
    if not cleaned:
        return True
    if is_loopback_host(cleaned, resolver=resolver):
        return True

    host_ip = _parse_ip_literal(cleaned)

    for raw_token in _split_no_proxy_tokens(no_proxy):
        token = raw_token.strip().lower()
        if not token:
            continue
        if token == "*":
            return True
        if token == "<local>":
            if "." not in cleaned and host_ip is None:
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
            suffix = pattern[1:]
            bare = pattern[2:]
            if cleaned == bare or cleaned.endswith(suffix):
                return True
        elif pattern.startswith("."):
            bare = pattern[1:]
            if cleaned == bare or cleaned.endswith(pattern):
                return True
        else:
            if cleaned == pattern or cleaned.endswith(f".{pattern}"):
                return True

    return False


def _coerce_provider_kind(value: object) -> LlmProviderKind:
    raw = str(value).strip()
    if raw == "openai_compat":
        return "openai_compat"
    if raw == "ollama":
        return "ollama"
    if raw == "lm_studio":
        return "lm_studio"
    raise ValueError(f"Unsupported LLM provider kind: {value!r}")


def _coerce_chat_role(value: object) -> LlmChatRole:
    raw = str(value).strip()
    if raw == "system":
        return "system"
    if raw == "user":
        return "user"
    if raw == "assistant":
        return "assistant"
    raise ValueError(f"Unsupported LLM chat role: {value!r}")


def _coerce_float(value: object, default: float) -> float:
    if isinstance(value, bool):
        raise ValueError("Boolean is not a valid float")
    if isinstance(value, int | float):
        parsed = float(value)
    elif isinstance(value, str):
        parsed = float(value)
    else:
        return default
    if not math.isfinite(parsed):
        raise ValueError("Non-finite float value")
    return parsed


def _coerce_optional_int(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        return int(value)
    return None


@dataclass(frozen=True, slots=True)
class LlmChatMessage:
    """Single role/content chat message sent to an OpenAI-compatible LLM endpoint."""

    role: LlmChatRole
    content: str

    def to_dict(self) -> dict[str, object]:
        return {
            "role": self.role,
            "content": self.content,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> LlmChatMessage:
        return cls(
            role=_coerce_chat_role(payload.get("role", "user")),
            content=str(payload.get("content", "")),
        )


@dataclass(frozen=True, slots=True)
class LlmChatRequest:
    """Internal L1 gateway request contract for `POST /internal/llm/chat` (never carries raw API key)."""

    base_url: str
    model: str
    messages: tuple[LlmChatMessage, ...]
    provider_id: str = ""
    kind: LlmProviderKind = "openai_compat"
    secret_id: str = ""
    temperature: float = 0.2
    max_tokens: int | None = None
    timeout_sec: float = DEFAULT_LLM_PROVIDER_TIMEOUT_SEC
    response_format_json: bool = False

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "provider_id": self.provider_id,
            "kind": self.kind,
            "base_url": self.base_url,
            "model": self.model,
            "messages": [msg.to_dict() for msg in self.messages],
            "secret_id": self.secret_id,
            "temperature": self.temperature,
            "timeout_sec": self.timeout_sec,
            "response_format_json": self.response_format_json,
        }
        if self.max_tokens is not None:
            payload["max_tokens"] = self.max_tokens
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> LlmChatRequest:
        raw_messages = payload.get("messages", ())
        parsed_messages: list[LlmChatMessage] = []
        if isinstance(raw_messages, Sequence) and not isinstance(raw_messages, str | bytes):
            for item in raw_messages:
                if isinstance(item, LlmChatMessage):
                    parsed_messages.append(item)
                elif isinstance(item, Mapping):
                    parsed_messages.append(LlmChatMessage.from_dict(item))
        return cls(
            base_url=validate_llm_base_url(str(payload.get("base_url", ""))),
            model=str(payload.get("model", "")).strip(),
            messages=tuple(parsed_messages),
            provider_id=str(payload.get("provider_id", "")).strip(),
            kind=_coerce_provider_kind(payload.get("kind", "openai_compat")),
            secret_id=str(payload.get("secret_id", "")).strip(),
            temperature=_coerce_float(payload.get("temperature", 0.2), 0.2),
            max_tokens=_coerce_optional_int(payload.get("max_tokens")),
            timeout_sec=_coerce_float(
                payload.get("timeout_sec", DEFAULT_LLM_PROVIDER_TIMEOUT_SEC),
                DEFAULT_LLM_PROVIDER_TIMEOUT_SEC,
            ),
            response_format_json=bool(payload.get("response_format_json", False)),
        )


@dataclass(frozen=True, slots=True)
class LlmChatResponse:
    """Internal L1 gateway response contract for `POST /internal/llm/chat`."""

    content: str
    model: str = ""
    provider_id: str = ""
    finish_reason: str = ""
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    latency_ms: int = 0
    reasoning_content: str = ""

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "content": self.content,
            "reasoning_content": self.reasoning_content,
            "model": self.model,
            "provider_id": self.provider_id,
            "finish_reason": self.finish_reason,
            "latency_ms": self.latency_ms,
        }
        if self.prompt_tokens is not None:
            payload["prompt_tokens"] = self.prompt_tokens
        if self.completion_tokens is not None:
            payload["completion_tokens"] = self.completion_tokens
        if self.total_tokens is not None:
            payload["total_tokens"] = self.total_tokens
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> LlmChatResponse:
        raw_latency = _coerce_optional_int(payload.get("latency_ms"))
        raw_reasoning = payload.get("reasoning_content")
        return cls(
            content=str(payload.get("content", "")),
            model=str(payload.get("model", "")),
            provider_id=str(payload.get("provider_id", "")),
            finish_reason=str(payload.get("finish_reason", "")),
            prompt_tokens=_coerce_optional_int(payload.get("prompt_tokens")),
            completion_tokens=_coerce_optional_int(payload.get("completion_tokens")),
            total_tokens=_coerce_optional_int(payload.get("total_tokens")),
            latency_ms=max(0, raw_latency) if raw_latency is not None else 0,
            reasoning_content="" if raw_reasoning is None else str(raw_reasoning),
        )


@dataclass(frozen=True, slots=True)
class LlmStreamDelta:
    """Single streaming SSE delta emitted by `POST /internal/llm/chat/stream`."""

    content_delta: str = ""
    reasoning_delta: str = ""
    model: str = ""
    provider_id: str = ""
    finish_reason: str = ""
    done: bool = False
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    latency_ms: int = 0
    error: str = ""
    error_code: str = ""

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "content_delta": self.content_delta,
            "reasoning_delta": self.reasoning_delta,
            "model": self.model,
            "provider_id": self.provider_id,
            "finish_reason": self.finish_reason,
            "done": self.done,
            "latency_ms": self.latency_ms,
            "error": self.error,
            "error_code": self.error_code,
        }
        if self.prompt_tokens is not None:
            payload["prompt_tokens"] = self.prompt_tokens
        if self.completion_tokens is not None:
            payload["completion_tokens"] = self.completion_tokens
        if self.total_tokens is not None:
            payload["total_tokens"] = self.total_tokens
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> LlmStreamDelta:
        raw_latency = _coerce_optional_int(payload.get("latency_ms"))
        raw_content = payload.get("content_delta")
        raw_reasoning = payload.get("reasoning_delta")
        raw_error = payload.get("error")
        raw_error_code = payload.get("error_code")
        return cls(
            content_delta="" if raw_content is None else str(raw_content),
            reasoning_delta="" if raw_reasoning is None else str(raw_reasoning),
            model=str(payload.get("model", "")),
            provider_id=str(payload.get("provider_id", "")),
            finish_reason=str(payload.get("finish_reason", "")),
            done=bool(payload.get("done", False)),
            prompt_tokens=_coerce_optional_int(payload.get("prompt_tokens")),
            completion_tokens=_coerce_optional_int(payload.get("completion_tokens")),
            total_tokens=_coerce_optional_int(payload.get("total_tokens")),
            latency_ms=max(0, raw_latency) if raw_latency is not None else 0,
            error="" if raw_error is None else str(raw_error),
            error_code="" if raw_error_code is None else str(raw_error_code),
        )


@dataclass(frozen=True, slots=True)
class LlmModelsRequest:
    """Internal L1 gateway model-discovery request (`POST /internal/llm/models`).

    `api_key_override` is strictly transient for unsaved Settings draft queries and is
    excluded from `__repr__`, logs, persistence, and response payloads.
    """

    base_url: str
    kind: LlmProviderKind = "openai_compat"
    provider_id: str = ""
    secret_id: str = ""
    api_key_override: str = ""
    timeout_sec: float = DEFAULT_LLM_TEST_TIMEOUT_SEC

    def __repr__(self) -> str:
        override_tag = "[REDACTED]" if self.api_key_override else ""
        return (
            f"LlmModelsRequest(base_url={self.base_url!r}, kind={self.kind!r}, "
            f"provider_id={self.provider_id!r}, secret_id={self.secret_id!r}, "
            f"api_key_override={override_tag!r}, timeout_sec={self.timeout_sec!r})"
        )

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "base_url": self.base_url,
            "kind": self.kind,
            "provider_id": self.provider_id,
            "secret_id": self.secret_id,
            "timeout_sec": self.timeout_sec,
        }
        if self.api_key_override:
            payload["api_key_override"] = self.api_key_override
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> LlmModelsRequest:
        raw_override = payload.get("api_key_override")
        return cls(
            base_url=validate_llm_base_url(str(payload.get("base_url", ""))),
            kind=_coerce_provider_kind(payload.get("kind", "openai_compat")),
            provider_id=str(payload.get("provider_id", "")).strip(),
            secret_id=str(payload.get("secret_id", "")).strip(),
            api_key_override="" if raw_override is None else str(raw_override),
            timeout_sec=_coerce_float(
                payload.get("timeout_sec", DEFAULT_LLM_TEST_TIMEOUT_SEC),
                DEFAULT_LLM_TEST_TIMEOUT_SEC,
            ),
        )


@dataclass(frozen=True, slots=True)
class LlmModelsResponse:
    """Internal L1 gateway model-discovery response (`POST /internal/llm/models`)."""

    models: tuple[str, ...] = ()
    provider_id: str = ""
    latency_ms: int = 0
    is_local_loopback: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "models": list(self.models),
            "provider_id": self.provider_id,
            "latency_ms": self.latency_ms,
            "is_local_loopback": self.is_local_loopback,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> LlmModelsResponse:
        raw_models = payload.get("models", ())
        models: list[str] = []
        if isinstance(raw_models, Sequence) and not isinstance(raw_models, str | bytes):
            for item in raw_models:
                text = str(item).strip()
                if text:
                    models.append(text)
        raw_latency = _coerce_optional_int(payload.get("latency_ms"))
        return cls(
            models=tuple(models),
            provider_id=str(payload.get("provider_id", "")),
            latency_ms=max(0, raw_latency) if raw_latency is not None else 0,
            is_local_loopback=bool(payload.get("is_local_loopback", False)),
        )


@dataclass(frozen=True, slots=True)
class LlmEmbeddingRequest:
    """Internal L1 gateway embedding request (`POST /internal/llm/embeddings`, never carries raw API key)."""

    base_url: str
    model: str
    inputs: tuple[str, ...]
    provider_id: str = ""
    kind: LlmProviderKind = "openai_compat"
    secret_id: str = ""
    dimensions: int | None = None
    timeout_sec: float = DEFAULT_LLM_PROVIDER_TIMEOUT_SEC

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "base_url": self.base_url,
            "model": self.model,
            "inputs": list(self.inputs),
            "provider_id": self.provider_id,
            "kind": self.kind,
            "secret_id": self.secret_id,
            "timeout_sec": self.timeout_sec,
        }
        if self.dimensions is not None:
            payload["dimensions"] = self.dimensions
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> LlmEmbeddingRequest:
        raw_inputs = payload.get("inputs", ())
        parsed_inputs: list[str] = []
        if isinstance(raw_inputs, str):
            parsed_inputs.append(raw_inputs)
        elif isinstance(raw_inputs, Sequence) and not isinstance(raw_inputs, bytes):
            for item in raw_inputs:
                parsed_inputs.append(str(item))
        dimensions = _coerce_optional_int(payload.get("dimensions"))
        if dimensions is not None and dimensions <= 0:
            raise ValueError(f"Embedding dimensions must be positive, got {dimensions}")
        return cls(
            base_url=validate_llm_base_url(str(payload.get("base_url", ""))),
            model=str(payload.get("model", "")).strip(),
            inputs=tuple(parsed_inputs),
            provider_id=str(payload.get("provider_id", "")).strip(),
            kind=_coerce_provider_kind(payload.get("kind", "openai_compat")),
            secret_id=str(payload.get("secret_id", "")).strip(),
            dimensions=dimensions,
            timeout_sec=_coerce_float(
                payload.get("timeout_sec", DEFAULT_LLM_PROVIDER_TIMEOUT_SEC),
                DEFAULT_LLM_PROVIDER_TIMEOUT_SEC,
            ),
        )


@dataclass(frozen=True, slots=True)
class LlmEmbeddingResponse:
    """Internal L1 gateway embedding response (`POST /internal/llm/embeddings`)."""

    embeddings: tuple[tuple[float, ...], ...] = ()
    model: str = ""
    provider_id: str = ""
    prompt_tokens: int | None = None
    total_tokens: int | None = None
    latency_ms: int = 0

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "embeddings": [list(vec) for vec in self.embeddings],
            "model": self.model,
            "provider_id": self.provider_id,
            "latency_ms": self.latency_ms,
        }
        if self.prompt_tokens is not None:
            payload["prompt_tokens"] = self.prompt_tokens
        if self.total_tokens is not None:
            payload["total_tokens"] = self.total_tokens
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> LlmEmbeddingResponse:
        raw_embeddings = payload.get("embeddings", ())
        parsed_vectors: list[tuple[float, ...]] = []
        if isinstance(raw_embeddings, Sequence) and not isinstance(raw_embeddings, str | bytes):
            for vec in raw_embeddings:
                if isinstance(vec, Sequence) and not isinstance(vec, str | bytes):
                    parsed_vectors.append(tuple(_coerce_float(val, 0.0) for val in vec))
        raw_latency = _coerce_optional_int(payload.get("latency_ms"))
        return cls(
            embeddings=tuple(parsed_vectors),
            model=str(payload.get("model", "")),
            provider_id=str(payload.get("provider_id", "")),
            prompt_tokens=_coerce_optional_int(payload.get("prompt_tokens")),
            total_tokens=_coerce_optional_int(payload.get("total_tokens")),
            latency_ms=max(0, raw_latency) if raw_latency is not None else 0,
        )


@dataclass(frozen=True, slots=True)
class LlmTestRequest:
    """Internal L1 gateway connectivity probe request (`POST /internal/llm/test`).

    `api_key_override` is strictly transient for unsaved Settings draft testing and is
    excluded from `__repr__`, logs, persistence, and response payloads.
    """

    base_url: str
    kind: LlmProviderKind = "openai_compat"
    provider_id: str = ""
    model: str = ""
    secret_id: str = ""
    api_key_override: str = ""
    timeout_sec: float = DEFAULT_LLM_TEST_TIMEOUT_SEC

    def __repr__(self) -> str:
        override_tag = "[REDACTED]" if self.api_key_override else ""
        return (
            f"LlmTestRequest(base_url={self.base_url!r}, kind={self.kind!r}, "
            f"provider_id={self.provider_id!r}, model={self.model!r}, "
            f"secret_id={self.secret_id!r}, api_key_override={override_tag!r}, "
            f"timeout_sec={self.timeout_sec!r})"
        )

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "base_url": self.base_url,
            "kind": self.kind,
            "provider_id": self.provider_id,
            "model": self.model,
            "secret_id": self.secret_id,
            "timeout_sec": self.timeout_sec,
        }
        if self.api_key_override:
            payload["api_key_override"] = self.api_key_override
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> LlmTestRequest:
        raw_override = payload.get("api_key_override")
        return cls(
            base_url=validate_llm_base_url(str(payload.get("base_url", ""))),
            kind=_coerce_provider_kind(payload.get("kind", "openai_compat")),
            provider_id=str(payload.get("provider_id", "")).strip(),
            model=str(payload.get("model", "")).strip(),
            secret_id=str(payload.get("secret_id", "")).strip(),
            api_key_override="" if raw_override is None else str(raw_override),
            timeout_sec=_coerce_float(
                payload.get("timeout_sec", DEFAULT_LLM_TEST_TIMEOUT_SEC),
                DEFAULT_LLM_TEST_TIMEOUT_SEC,
            ),
        )


@dataclass(frozen=True, slots=True)
class LlmTestResponse:
    """Internal L1 gateway connectivity probe result (`POST /internal/llm/test`)."""

    ok: bool
    message: str = ""
    available_models: tuple[str, ...] = ()
    latency_ms: int = 0
    status_code: int = 0
    is_local_loopback: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "message": self.message,
            "available_models": list(self.available_models),
            "latency_ms": self.latency_ms,
            "status_code": self.status_code,
            "is_local_loopback": self.is_local_loopback,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> LlmTestResponse:
        raw_models = payload.get("available_models", ())
        models: list[str] = []
        if isinstance(raw_models, Sequence) and not isinstance(raw_models, str | bytes):
            for item in raw_models:
                text = str(item).strip()
                if text:
                    models.append(text)
        raw_latency = _coerce_optional_int(payload.get("latency_ms"))
        raw_status = _coerce_optional_int(payload.get("status_code"))
        return cls(
            ok=bool(payload.get("ok", False)),
            message=str(payload.get("message", "")),
            available_models=tuple(models),
            latency_ms=max(0, raw_latency) if raw_latency is not None else 0,
            status_code=max(0, raw_status) if raw_status is not None else 0,
            is_local_loopback=bool(payload.get("is_local_loopback", False)),
        )


__all__ = [
    "AddrInfoResolver",
    "DEFAULT_LLM_PROVIDER_TIMEOUT_SEC",
    "DEFAULT_LLM_TEST_TIMEOUT_SEC",
    "LlmChatMessage",
    "LlmChatRequest",
    "LlmChatResponse",
    "LlmChatRole",
    "LlmEmbeddingRequest",
    "LlmEmbeddingResponse",
    "LlmModelsRequest",
    "LlmModelsResponse",
    "LlmPromptStyle",
    "LlmProviderKind",
    "LlmStreamDelta",
    "LlmTestRequest",
    "LlmTestResponse",
    "MAX_LLM_RESPONSE_BYTES",
    "SubtitleDisplayMode",
    "SubtitleExportVariant",
    "SubtitleTranslationMode",
    "VALID_LLM_CHAT_ROLES",
    "VALID_LLM_PROMPT_STYLES",
    "VALID_LLM_PROVIDER_KINDS",
    "VALID_SUBTITLE_DISPLAY_MODES",
    "VALID_SUBTITLE_EXPORT_VARIANTS",
    "VALID_SUBTITLE_TRANSLATION_MODES",
    "is_loopback_host",
    "is_private_lan_ip",
    "should_bypass_proxy",
    "strip_url_sensitive_parts",
    "validate_llm_base_url",
]
