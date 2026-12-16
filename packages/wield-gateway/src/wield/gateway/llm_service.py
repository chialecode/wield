"""Headless L1 gateway LLM proxy service (`/internal/llm/chat` and `/internal/llm/test`).

Security invariants:
- Resolves persisted credentials strictly from `VaultSecretReader` via `secret_id` (zero plaintext
  API keys sent over `/internal/llm/chat`); omits `Authorization` completely when `secret_id` is empty.
- Allows optional transient `api_key_override` ONLY on `/internal/llm/test` for unsaved Settings
  draft probes; never logs, persists, or echoes it in responses or error messages.
- Routes every outbound HTTP call through `OfflineGuardedTransport` (`trust_env=False`,
  `follow_redirects=False`, 8 MiB response size cap, strict connect/read timeouts).
- Never imports GUI toolkits, CUDA runtimes, or `wield.core`.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
import json
import logging
import time
from urllib.parse import urlsplit, urlunsplit

import httpx

from wield.gateway.config import OfflinePrivacyBlockedError, is_host_allowed_under_privacy_lock
from wield.gateway.vault import VaultSecretReader
from wield.sdk.llm_types import (
    MAX_LLM_RESPONSE_BYTES,
    AddrInfoResolver,
    LlmChatRequest,
    LlmChatResponse,
    LlmProviderKind,
    LlmTestRequest,
    LlmTestResponse,
    is_loopback_host,
    strip_url_sensitive_parts,
    validate_llm_base_url,
)
from wield.sdk.vault_types import VaultError, redact_secrets_in_text

LOGGER = logging.getLogger("wield.gateway.llm")
_MAX_ERROR_SNIPPET_CHARS = 400


class LlmServiceError(RuntimeError):
    """Structured redacted error raised by `LlmGatewayService` for HTTP translation."""

    def __init__(
        self,
        *,
        status_code: int,
        error_code: str,
        detail: str,
        upstream_status: int | None = None,
    ) -> None:
        self.status_code = int(status_code)
        self.error_code = str(error_code)
        self.detail = str(detail)
        self.upstream_status = upstream_status
        super().__init__(self.detail)

    def to_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "error": self.error_code,
            "detail": self.detail,
        }
        if self.upstream_status is not None:
            payload["upstream_status"] = self.upstream_status
        return payload


def _build_endpoint_url(base_url: str, *, suffix: str) -> str:
    """Append an OpenAI-compatible suffix (`/chat/completions`, `/models`), injecting `/v1` if path is empty."""
    validated = validate_llm_base_url(base_url)
    parsed = urlsplit(validated)
    path = parsed.path.rstrip("/")
    clean_suffix = suffix.lstrip("/")
    if path.endswith(f"/{clean_suffix}"):
        target_path = path
    elif not path:
        target_path = f"/v1/{clean_suffix}"
    else:
        target_path = f"{path}/{clean_suffix}"
    return urlunsplit((parsed.scheme, parsed.netloc, target_path, "", ""))


def _build_ollama_tags_url(base_url: str) -> str:
    validated = validate_llm_base_url(base_url)
    parsed = urlsplit(validated)
    return urlunsplit((parsed.scheme, parsed.netloc, "/api/tags", "", ""))


def _extract_upstream_error_detail(
    status_code: int,
    raw_body: bytes,
    *,
    extra_secrets: Sequence[str],
) -> str:
    raw_text = raw_body.decode("utf-8", errors="replace").strip()
    message = ""
    if raw_text:
        try:
            parsed = json.loads(raw_text)
        except ValueError:
            message = raw_text
        else:
            if isinstance(parsed, dict):
                err_obj = parsed.get("error")
                if isinstance(err_obj, dict) and err_obj.get("message"):
                    message = str(err_obj["message"])
                elif isinstance(err_obj, str) and err_obj.strip():
                    message = err_obj.strip()
                elif parsed.get("message"):
                    message = str(parsed["message"])
                else:
                    message = raw_text
            else:
                message = raw_text
    cleaned = redact_secrets_in_text(message, extra_secrets=extra_secrets).strip()
    if len(cleaned) > _MAX_ERROR_SNIPPET_CHARS:
        cleaned = cleaned[:_MAX_ERROR_SNIPPET_CHARS].rstrip() + "..."
    if cleaned:
        return f"Upstream LLM HTTP {status_code}: {cleaned}"
    return f"Upstream LLM returned HTTP {status_code}"


def _extract_chat_content(payload: Mapping[str, object]) -> tuple[str, str]:
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, Mapping):
            finish_reason = str(first.get("finish_reason") or "")
            message = first.get("message")
            if isinstance(message, Mapping):
                raw_content = message.get("content")
                if isinstance(raw_content, str):
                    return raw_content, finish_reason
                if isinstance(raw_content, list):
                    parts: list[str] = []
                    for block in raw_content:
                        if isinstance(block, str):
                            parts.append(block)
                        elif isinstance(block, Mapping):
                            text_part = block.get("text")
                            if isinstance(text_part, str):
                                parts.append(text_part)
                    return "".join(parts), finish_reason
            raw_text = first.get("text")
            if isinstance(raw_text, str):
                return raw_text, finish_reason

    # Fallback for native Ollama /api/chat shape if an endpoint returns `message.content`.
    top_message = payload.get("message")
    if isinstance(top_message, Mapping) and isinstance(top_message.get("content"), str):
        return str(top_message["content"]), str(payload.get("done_reason") or "")

    raise LlmServiceError(
        status_code=502,
        error_code="invalid_upstream_response",
        detail="Upstream LLM response did not include a valid choices[0].message.content field.",
    )


def _extract_model_names(payload: object) -> tuple[str, ...]:
    names: list[str] = []
    seen: set[str] = set()

    def _add(raw: object) -> None:
        if isinstance(raw, str):
            cleaned = raw.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                names.append(cleaned)

    if isinstance(payload, Mapping):
        data_list = payload.get("data")
        if isinstance(data_list, list):
            for entry in data_list:
                if isinstance(entry, Mapping):
                    _add(entry.get("id") or entry.get("name"))
                elif isinstance(entry, str):
                    _add(entry)
        models_list = payload.get("models")
        if isinstance(models_list, list):
            for entry in models_list:
                if isinstance(entry, Mapping):
                    _add(entry.get("name") or entry.get("model") or entry.get("id"))
                elif isinstance(entry, str):
                    _add(entry)
    elif isinstance(payload, list):
        for entry in payload:
            if isinstance(entry, Mapping):
                _add(entry.get("id") or entry.get("name"))
            elif isinstance(entry, str):
                _add(entry)
    return tuple(names)


def _optional_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


class LlmGatewayService:
    """Headless L1 service routing chat completion & connectivity tests via `OfflineGuardedTransport`."""

    def __init__(
        self,
        *,
        client: httpx.AsyncClient,
        vault_reader: VaultSecretReader,
        privacy_lock_getter: Callable[[], bool] | None = None,
        allowed_lan_ips: Collection[str] = (),
        resolver: AddrInfoResolver | None = None,
        max_response_bytes: int = MAX_LLM_RESPONSE_BYTES,
    ) -> None:
        self._client = client
        self._vault_reader = vault_reader
        self._privacy_lock_getter = privacy_lock_getter
        self._allowed_lan_ips = tuple(allowed_lan_ips)
        self._resolver = resolver
        self._max_response_bytes = max(1024, int(max_response_bytes))

    def _assert_target_allowed_before_secret_read(self, url: str) -> None:
        """Fail closed before decrypting vault secrets if global privacy lock forbids the target host."""
        if self._privacy_lock_getter is None or not self._privacy_lock_getter():
            return
        host = urlsplit(url).hostname or ""
        if not is_host_allowed_under_privacy_lock(
            host,
            allowed_lan_ips=self._allowed_lan_ips,
            resolver=self._resolver,
        ):
            raise OfflinePrivacyBlockedError(host=host, url=strip_url_sensitive_parts(url))

    def _resolve_api_key(
        self,
        *,
        secret_id: str,
        api_key_override: str = "",
        allow_override: bool = False,
    ) -> str | None:
        if allow_override and api_key_override.strip():
            return api_key_override.strip()
        cleaned_id = secret_id.strip()
        if not cleaned_id:
            return None
        try:
            secret = self._vault_reader.get_secret(cleaned_id)
        except VaultError as exc:
            raise LlmServiceError(
                status_code=503,
                error_code="vault_error",
                detail=redact_secrets_in_text(f"Local credential vault unavailable: {exc}"),
            ) from exc
        if not secret:
            raise LlmServiceError(
                status_code=400,
                error_code="secret_not_configured",
                detail=f"Credential {cleaned_id!r} is not configured in local vault.enc.",
            )
        return secret

    async def _send_bounded_request(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        json_body: Mapping[str, object] | None,
        timeout_sec: float,
        extra_secrets: Sequence[str],
    ) -> tuple[int, bytes]:
        effective_timeout = max(1.0, min(600.0, float(timeout_sec)))
        timeout = httpx.Timeout(
            connect=min(10.0, effective_timeout),
            read=effective_timeout,
            write=min(30.0, effective_timeout),
            pool=min(10.0, effective_timeout),
        )
        try:
            async with self._client.stream(
                method,
                url,
                headers=headers,
                json=json_body,
                timeout=timeout,
                follow_redirects=False,
            ) as resp:
                status_code = int(resp.status_code)
                if 300 <= status_code < 400:
                    raise LlmServiceError(
                        status_code=502,
                        error_code="redirect_blocked",
                        detail=f"Upstream LLM endpoint returned HTTP {status_code} redirect, which is blocked.",
                        upstream_status=status_code,
                    )
                raw_cl = resp.headers.get("content-length")
                if raw_cl is not None:
                    try:
                        if int(raw_cl) > self._max_response_bytes:
                            raise LlmServiceError(
                                status_code=502,
                                error_code="response_too_large",
                                detail=f"Upstream LLM response exceeds {self._max_response_bytes} byte safety cap.",
                                upstream_status=status_code,
                            )
                    except ValueError:
                        pass

                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) > self._max_response_bytes:
                        raise LlmServiceError(
                            status_code=502,
                            error_code="response_too_large",
                            detail=f"Upstream LLM response exceeds {self._max_response_bytes} byte safety cap.",
                            upstream_status=status_code,
                        )
                return status_code, bytes(buf)
        except OfflinePrivacyBlockedError:
            raise
        except LlmServiceError:
            raise
        except httpx.TimeoutException as exc:
            safe_url = strip_url_sensitive_parts(url)
            raise LlmServiceError(
                status_code=504,
                error_code="upstream_timeout",
                detail=redact_secrets_in_text(
                    f"Timed out waiting for LLM endpoint {safe_url}: {exc}",
                    extra_secrets=extra_secrets,
                ),
            ) from exc
        except httpx.HTTPError as exc:
            safe_url = strip_url_sensitive_parts(url)
            raise LlmServiceError(
                status_code=502,
                error_code="upstream_network_error",
                detail=redact_secrets_in_text(
                    f"Failed to reach LLM endpoint {safe_url}: {exc}",
                    extra_secrets=extra_secrets,
                ),
            ) from exc

    async def chat(self, request: LlmChatRequest) -> LlmChatResponse:
        """Execute a non-streaming OpenAI-compatible chat completion through `OfflineGuardedTransport`."""
        if not request.model.strip():
            raise LlmServiceError(
                status_code=422,
                error_code="invalid_request",
                detail="LLM model name must not be empty.",
            )
        if not request.messages:
            raise LlmServiceError(
                status_code=422,
                error_code="invalid_request",
                detail="LLM messages list must not be empty.",
            )

        endpoint_url = _build_endpoint_url(request.base_url, suffix="chat/completions")
        self._assert_target_allowed_before_secret_read(endpoint_url)
        api_key = self._resolve_api_key(secret_id=request.secret_id, allow_override=False)
        extra_secrets: tuple[str, ...] = (api_key,) if api_key else ()

        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        body: dict[str, object] = {
            "model": request.model.strip(),
            "messages": [{"role": msg.role, "content": msg.content} for msg in request.messages],
            "temperature": request.temperature,
            "stream": False,
        }
        if request.max_tokens is not None:
            body["max_tokens"] = request.max_tokens
        if request.response_format_json:
            body["response_format"] = {"type": "json_object"}

        started = time.monotonic()
        status_code, raw_bytes = await self._send_bounded_request(
            method="POST",
            url=endpoint_url,
            headers=headers,
            json_body=body,
            timeout_sec=request.timeout_sec,
            extra_secrets=extra_secrets,
        )
        latency_ms = int(round((time.monotonic() - started) * 1000.0))

        if not (200 <= status_code < 300):
            raise LlmServiceError(
                status_code=502,
                error_code="upstream_http_error",
                detail=_extract_upstream_error_detail(status_code, raw_bytes, extra_secrets=extra_secrets),
                upstream_status=status_code,
            )

        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise LlmServiceError(
                status_code=502,
                error_code="invalid_upstream_response",
                detail="Upstream LLM returned non-JSON response payload.",
                upstream_status=status_code,
            ) from exc

        if not isinstance(parsed, Mapping):
            raise LlmServiceError(
                status_code=502,
                error_code="invalid_upstream_response",
                detail="Upstream LLM JSON root must be an object.",
                upstream_status=status_code,
            )

        content, finish_reason = _extract_chat_content(parsed)
        usage = parsed.get("usage")
        prompt_tokens: int | None = None
        completion_tokens: int | None = None
        total_tokens: int | None = None
        if isinstance(usage, Mapping):
            prompt_tokens = _optional_int(usage.get("prompt_tokens"))
            completion_tokens = _optional_int(usage.get("completion_tokens"))
            total_tokens = _optional_int(usage.get("total_tokens"))

        resolved_model = str(parsed.get("model") or request.model.strip())
        LOGGER.info(
            "LLM chat completed (provider=%s, model=%s, latency_ms=%d)",
            request.provider_id or request.kind,
            resolved_model,
            latency_ms,
        )
        return LlmChatResponse(
            content=content,
            model=resolved_model,
            provider_id=request.provider_id,
            finish_reason=finish_reason,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            latency_ms=latency_ms,
        )

    async def test_connection(self, request: LlmTestRequest) -> LlmTestResponse:
        """Probe `/models` (and Ollama `/api/tags` fallback) without logging or echoing any secret."""
        validated_base = validate_llm_base_url(request.base_url)
        self._assert_target_allowed_before_secret_read(validated_base)
        host = urlsplit(validated_base).hostname or ""
        local_loopback = is_loopback_host(host, resolver=self._resolver)

        api_key = self._resolve_api_key(
            secret_id=request.secret_id,
            api_key_override=request.api_key_override,
            allow_override=True,
        )
        extra_secrets: tuple[str, ...] = (api_key,) if api_key else ()

        headers: dict[str, str] = {"Accept": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        models_url = _build_endpoint_url(validated_base, suffix="models")
        probe_urls: list[str] = [models_url]
        kind: LlmProviderKind = request.kind
        if kind == "ollama":
            tags_url = _build_ollama_tags_url(validated_base)
            if tags_url != models_url:
                probe_urls.append(tags_url)

        started = time.monotonic()
        last_status = 0
        last_error = ""
        for idx, probe_url in enumerate(probe_urls):
            try:
                status_code, raw_bytes = await self._send_bounded_request(
                    method="GET",
                    url=probe_url,
                    headers=headers,
                    json_body=None,
                    timeout_sec=request.timeout_sec,
                    extra_secrets=extra_secrets,
                )
            except OfflinePrivacyBlockedError:
                raise
            except LlmServiceError as exc:
                latency_ms = int(round((time.monotonic() - started) * 1000.0))
                return LlmTestResponse(
                    ok=False,
                    message=redact_secrets_in_text(exc.detail, extra_secrets=extra_secrets),
                    available_models=(),
                    latency_ms=latency_ms,
                    status_code=exc.upstream_status or 0,
                    is_local_loopback=local_loopback,
                )

            last_status = status_code
            if 200 <= status_code < 300:
                latency_ms = int(round((time.monotonic() - started) * 1000.0))
                models: tuple[str, ...] = ()
                try:
                    parsed = json.loads(raw_bytes.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    parsed = None
                if parsed is not None:
                    models = _extract_model_names(parsed)
                summary = (
                    f"Connected ({len(models)} model(s) available)" if models else "Connected (endpoint reachable)"
                )
                return LlmTestResponse(
                    ok=True,
                    message=summary,
                    available_models=models,
                    latency_ms=latency_ms,
                    status_code=status_code,
                    is_local_loopback=local_loopback,
                )

            last_error = _extract_upstream_error_detail(status_code, raw_bytes, extra_secrets=extra_secrets)
            if idx + 1 < len(probe_urls) and status_code in {404, 405}:
                continue
            break

        latency_ms = int(round((time.monotonic() - started) * 1000.0))
        return LlmTestResponse(
            ok=False,
            message=last_error or f"Upstream LLM probe failed with HTTP {last_status}",
            available_models=(),
            latency_ms=latency_ms,
            status_code=last_status,
            is_local_loopback=local_loopback,
        )


__all__ = [
    "LlmGatewayService",
    "LlmServiceError",
]
