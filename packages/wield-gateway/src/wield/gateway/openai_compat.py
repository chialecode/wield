"""Loopback-only OpenAI-compatible `/v1/*` router for the headless L1 Wield gateway.

Security & architecture invariants (DEC-013 / DEC-028):
- Strictly zero GUI, CUDA, or `wield.core` imports.
- Mounted strictly on the L1 `127.0.0.1` loopback FastAPI app with zero CORS middleware.
- Live-reads `[gateway]` and `[[llm.providers]]` from `config.toml` per request (zero restart).
- Fail-closed gate order on every `/v1/*` request:
  1. `expose_openai_api` check (`False` -> HTTP 503 OpenAI error JSON).
  2. Constant-time `hmac.compare_digest` Bearer API key check against `vault.enc` (`gateway:api_key`)
     whenever `require_api_key=True` (missing/unconfigured/wrong -> HTTP 401; never leaks key).
  3. Under `privacy_lock=True`, `GET /v1/models` advertises ONLY loopback-allowed providers, and
     `/v1/chat/completions` + `/v1/embeddings` block non-loopback targets BEFORE upstream vault
     secret read, DNS lookup, or socket open (HTTP 403 `offline_privacy_lock_active`, 0 bytes out).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import AsyncIterator, Callable, Collection, Mapping, Sequence
import hmac
import json
import math
import time
from urllib.parse import urlsplit
import uuid

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from wield.gateway.config import (
    OFFLINE_PRIVACY_ERROR_CODE,
    GatewayLlmProvider,
    OfflinePrivacyBlockedError,
    RuntimeConfigOverrides,
    is_host_allowed_under_privacy_lock,
)
from wield.gateway.llm_service import LlmGatewayService, LlmServiceError
from wield.gateway.vault import VaultSecretReader
from wield.sdk.gateway_types import (
    GATEWAY_V1_CHAT_COMPLETIONS_PATH,
    GATEWAY_V1_EMBEDDINGS_PATH,
    GATEWAY_V1_MODELS_PATH,
)
from wield.sdk.llm_types import (
    AddrInfoResolver,
    LlmChatMessage,
    LlmChatRequest,
    LlmChatRole,
    LlmEmbeddingRequest,
)
from wield.sdk.vault_types import GATEWAY_API_KEY_SECRET_ID, VaultError, redact_secrets_in_text

WIELD_DEFAULT_MODEL_ALIAS = "wield/default"


class _OpenAiChatMessageInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    role: str = Field(min_length=1)
    content: str | list[object] | None = ""


class _OpenAiChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    model: str = Field(min_length=1)
    messages: list[_OpenAiChatMessageInput] = Field(min_length=1)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=1)
    max_completion_tokens: int | None = Field(default=None, ge=1)
    stream: bool = False
    response_format: Mapping[str, object] | None = None

    @field_validator("temperature", mode="before")
    @classmethod
    def _validate_temperature(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError("temperature must be a finite number")
        if isinstance(value, int | float) and not math.isfinite(float(value)):
            raise ValueError("temperature must be finite")
        return value


class _OpenAiEmbeddingsRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    model: str = Field(min_length=1)
    input: str | list[str]
    dimensions: int | None = Field(default=None, ge=1)


def _openai_error_response(
    *,
    status_code: int,
    message: str,
    error_type: str,
    code: str | None = None,
    param: str | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "message": redact_secrets_in_text(message),
                "type": error_type,
                "param": param,
                "code": code,
            }
        },
        headers=headers,
    )


def _parse_bearer_token(authorization_header: str | None) -> str | None:
    if not authorization_header:
        return None
    stripped = authorization_header.strip()
    scheme, sep, token = stripped.partition(" ")
    if not sep or scheme.lower() != "bearer":
        return None
    cleaned_token = token.strip()
    if not cleaned_token or any(ch.isspace() for ch in cleaned_token):
        return None
    return cleaned_token


def _authorize_v1_request(
    request: Request,
    *,
    overrides: RuntimeConfigOverrides,
    vault_reader: VaultSecretReader,
) -> JSONResponse | None:
    """Enforce `expose_openai_api` and fail-closed Bearer API key check via `hmac.compare_digest`."""
    if not overrides.gateway_api.expose_openai_api:
        return _openai_error_response(
            status_code=503,
            message="Wield local OpenAI-compatible API (/v1/*) is disabled in settings.",
            error_type="service_unavailable_error",
            code="gateway_api_disabled",
        )

    if not overrides.gateway_api.require_api_key:
        return None

    try:
        expected_key = vault_reader.get_secret(GATEWAY_API_KEY_SECRET_ID)
    except VaultError as exc:
        return _openai_error_response(
            status_code=503,
            message=f"Local credential vault unavailable; cannot authenticate request: {exc}",
            error_type="server_error",
            code="vault_unavailable",
        )

    if not expected_key or not expected_key.strip():
        return _openai_error_response(
            status_code=401,
            message="Wield gateway API key is not configured. Generate one in Settings -> LLM Service.",
            error_type="authentication_error",
            code="api_key_not_configured",
            headers={"WWW-Authenticate": "Bearer"},
        )

    provided_token = _parse_bearer_token(request.headers.get("authorization"))
    if provided_token is None:
        return _openai_error_response(
            status_code=401,
            message="Missing or malformed Authorization: Bearer <api_key> header.",
            error_type="authentication_error",
            code="invalid_api_key",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not hmac.compare_digest(provided_token.encode("utf-8"), expected_key.strip().encode("utf-8")):
        return _openai_error_response(
            status_code=401,
            message="Invalid API key.",
            error_type="authentication_error",
            code="invalid_api_key",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return None


def _eligible_providers(overrides: RuntimeConfigOverrides) -> list[GatewayLlmProvider]:
    exposed_whitelist = frozenset(overrides.gateway_api.exposed_provider_ids)
    result: list[GatewayLlmProvider] = []
    for provider in overrides.llm_providers:
        if not provider.enabled or not provider.base_url:
            continue
        if exposed_whitelist and provider.provider_id not in exposed_whitelist:
            continue
        result.append(provider)
    return result


def _is_provider_allowed_under_privacy_lock(
    provider: GatewayLlmProvider,
    *,
    allowed_lan_ips: tuple[str, ...],
    resolver: AddrInfoResolver | None,
) -> bool:
    host = urlsplit(provider.base_url).hostname or ""
    return is_host_allowed_under_privacy_lock(
        host,
        allowed_lan_ips=allowed_lan_ips,
        resolver=resolver,
    )


def _pick_default_provider(
    overrides: RuntimeConfigOverrides,
    eligible: Sequence[GatewayLlmProvider],
    *,
    privacy_lock: bool,
    allowed_lan_ips: tuple[str, ...],
    resolver: AddrInfoResolver | None,
) -> GatewayLlmProvider | None:
    if not eligible:
        return None
    by_id = {p.provider_id: p for p in eligible}

    explicit_gw_pid = overrides.gateway_api.default_provider_id
    if explicit_gw_pid:
        return by_id.get(explicit_gw_pid)

    candidates: Sequence[GatewayLlmProvider] = eligible
    if privacy_lock:
        offline_ok = [
            p
            for p in eligible
            if _is_provider_allowed_under_privacy_lock(
                p,
                allowed_lan_ips=allowed_lan_ips,
                resolver=resolver,
            )
        ]
        if offline_ok:
            candidates = offline_ok

    cand_by_id = {p.provider_id: p for p in candidates}
    for pref_id in (overrides.llm_default_chat_provider_id, overrides.llm_default_translation_provider_id):
        if pref_id and pref_id in cand_by_id:
            return cand_by_id[pref_id]

    for provider in candidates:
        if provider.model:
            return provider
    return candidates[0]


def _resolve_provider_and_model(
    requested_model: str,
    *,
    overrides: RuntimeConfigOverrides,
    eligible: Sequence[GatewayLlmProvider],
    privacy_lock: bool,
    allowed_lan_ips: tuple[str, ...],
    resolver: AddrInfoResolver | None,
) -> tuple[GatewayLlmProvider, str] | JSONResponse:
    cleaned = requested_model.strip()
    if not cleaned:
        return _openai_error_response(
            status_code=400,
            message="The 'model' field must be a non-empty string.",
            error_type="invalid_request_error",
            param="model",
            code="invalid_model",
        )

    if cleaned == WIELD_DEFAULT_MODEL_ALIAS:
        provider = _pick_default_provider(
            overrides,
            eligible,
            privacy_lock=privacy_lock,
            allowed_lan_ips=allowed_lan_ips,
            resolver=resolver,
        )
        if provider is None:
            return _openai_error_response(
                status_code=404,
                message="No enabled LLM provider is configured for 'wield/default'.",
                error_type="invalid_request_error",
                param="model",
                code="model_not_found",
            )
        upstream_model = overrides.gateway_api.default_model or provider.model or overrides.llm_default_chat_model
        if not upstream_model:
            return _openai_error_response(
                status_code=400,
                message=f"Default provider {provider.provider_id!r} has no configured model name.",
                error_type="invalid_request_error",
                param="model",
                code="model_not_configured",
            )
        return provider, upstream_model

    # 1. Explicit `<provider_id>/<model>` prefix (prefer longest provider_id match).
    for provider in sorted(eligible, key=lambda p: len(p.provider_id), reverse=True):
        prefix = f"{provider.provider_id}/"
        if cleaned.startswith(prefix):
            upstream_model = cleaned[len(prefix) :].strip()
            if upstream_model:
                return provider, upstream_model

    # 2. Bare `<model>` matching configured `provider.model`.
    bare_matches = [p for p in eligible if p.model == cleaned]
    if privacy_lock and len(bare_matches) > 1:
        offline_matches = [
            p
            for p in bare_matches
            if _is_provider_allowed_under_privacy_lock(
                p,
                allowed_lan_ips=allowed_lan_ips,
                resolver=resolver,
            )
        ]
        if offline_matches:
            bare_matches = offline_matches
    if len(bare_matches) == 1:
        return bare_matches[0], cleaned
    if len(bare_matches) > 1:
        preferred_pid = overrides.gateway_api.default_provider_id
        for match in bare_matches:
            if match.provider_id == preferred_pid:
                return match, cleaned
        return _openai_error_response(
            status_code=400,
            message=(
                f"Model {cleaned!r} is configured on multiple providers; specify '<provider_id>/{cleaned}' instead."
            ),
            error_type="invalid_request_error",
            param="model",
            code="ambiguous_model",
        )

    return _openai_error_response(
        status_code=404,
        message=f"Model {cleaned!r} was not found among enabled exposed Wield LLM providers.",
        error_type="invalid_request_error",
        param="model",
        code="model_not_found",
    )


def _convert_openai_messages(raw_messages: Sequence[_OpenAiChatMessageInput]) -> tuple[LlmChatMessage, ...]:
    converted: list[LlmChatMessage] = []
    for item in raw_messages:
        role_raw = item.role.strip().lower()
        role: LlmChatRole
        if role_raw in {"system", "developer"}:
            role = "system"
        elif role_raw == "user":
            role = "user"
        elif role_raw == "assistant":
            role = "assistant"
        else:
            raise ValueError(f"Unsupported message role: {item.role!r}")

        if item.content is None:
            text = ""
        elif isinstance(item.content, str):
            text = item.content
        else:
            parts: list[str] = []
            for block in item.content:
                if isinstance(block, str):
                    parts.append(block)
                elif isinstance(block, Mapping):
                    text_part = block.get("text")
                    if isinstance(text_part, str):
                        parts.append(text_part)
            text = "".join(parts)
        converted.append(LlmChatMessage(role=role, content=text))
    return tuple(converted)


def _privacy_block_response(provider: GatewayLlmProvider) -> JSONResponse:
    host = urlsplit(provider.base_url).hostname or ""
    return _openai_error_response(
        status_code=403,
        message=f"Outbound request to {host!r} blocked because global offline privacy lock is active.",
        error_type="permission_error",
        code=OFFLINE_PRIVACY_ERROR_CODE,
    )


def _llm_service_error_to_openai_response(exc: LlmServiceError) -> JSONResponse:
    err_type = "server_error"
    if exc.status_code == 400 or exc.status_code == 422:
        err_type = "invalid_request_error"
    elif exc.status_code == 403:
        err_type = "permission_error"
    elif exc.status_code == 404:
        err_type = "invalid_request_error"
    return _openai_error_response(
        status_code=exc.status_code,
        message=exc.detail,
        error_type=err_type,
        code=exc.error_code,
    )


def create_openai_compat_router(
    *,
    llm_service: LlmGatewayService,
    vault_reader: VaultSecretReader,
    privacy_lock_getter: Callable[[], bool],
    overrides_getter: Callable[[], RuntimeConfigOverrides],
    allowed_lan_ips: Collection[str] = (),
    resolver: AddrInfoResolver | None = None,
) -> APIRouter:
    """Create the loopback-only OpenAI-compatible `/v1/{models,chat/completions,embeddings}` router."""
    router = APIRouter()
    lan_ips = tuple(allowed_lan_ips)

    @router.get(GATEWAY_V1_MODELS_PATH)
    async def list_v1_models(request: Request) -> Response:
        overrides = overrides_getter()
        auth_err = _authorize_v1_request(request, overrides=overrides, vault_reader=vault_reader)
        if auth_err is not None:
            return auth_err

        privacy_locked = bool(privacy_lock_getter())
        eligible = _eligible_providers(overrides)
        visible = (
            [
                p
                for p in eligible
                if _is_provider_allowed_under_privacy_lock(p, allowed_lan_ips=lan_ips, resolver=resolver)
            ]
            if privacy_locked
            else eligible
        )

        created_ts = int(time.time())
        model_entries: list[dict[str, object]] = []
        seen_ids: set[str] = set()

        def _append_model(model_id: str, *, owned_by: str) -> None:
            if model_id and model_id not in seen_ids:
                seen_ids.add(model_id)
                model_entries.append(
                    {
                        "id": model_id,
                        "object": "model",
                        "created": created_ts,
                        "owned_by": owned_by,
                    }
                )

        default_provider = _pick_default_provider(
            overrides,
            visible,
            privacy_lock=privacy_locked,
            allowed_lan_ips=lan_ips,
            resolver=resolver,
        )
        if default_provider is not None:
            default_model = (
                overrides.gateway_api.default_model or default_provider.model or overrides.llm_default_chat_model
            )
            if default_model:
                _append_model(WIELD_DEFAULT_MODEL_ALIAS, owned_by="wield")

        bare_counts = Counter(p.model for p in visible if p.model)
        for provider in visible:
            if not provider.model:
                continue
            _append_model(f"{provider.provider_id}/{provider.model}", owned_by=provider.provider_id)
            if bare_counts[provider.model] == 1:
                _append_model(provider.model, owned_by=provider.provider_id)

        return JSONResponse(
            status_code=200,
            content={
                "object": "list",
                "data": model_entries,
            },
        )

    @router.post(GATEWAY_V1_CHAT_COMPLETIONS_PATH)
    async def v1_chat_completions(request: Request) -> Response:
        overrides = overrides_getter()
        auth_err = _authorize_v1_request(request, overrides=overrides, vault_reader=vault_reader)
        if auth_err is not None:
            return auth_err

        try:
            raw_json = await request.json()
        except Exception:
            return _openai_error_response(
                status_code=400,
                message="Request body must be valid JSON.",
                error_type="invalid_request_error",
                code="invalid_json",
            )
        if not isinstance(raw_json, Mapping):
            return _openai_error_response(
                status_code=400,
                message="Request body root must be a JSON object.",
                error_type="invalid_request_error",
                code="invalid_json",
            )

        try:
            body = _OpenAiChatCompletionRequest.model_validate(raw_json)
            messages = _convert_openai_messages(body.messages)
        except (ValidationError, ValueError) as exc:
            return _openai_error_response(
                status_code=400,
                message=str(exc),
                error_type="invalid_request_error",
                code="invalid_request",
            )

        privacy_locked = bool(privacy_lock_getter())
        eligible = _eligible_providers(overrides)
        resolved = _resolve_provider_and_model(
            body.model,
            overrides=overrides,
            eligible=eligible,
            privacy_lock=privacy_locked,
            allowed_lan_ips=lan_ips,
            resolver=resolver,
        )
        if isinstance(resolved, JSONResponse):
            return resolved
        provider, upstream_model = resolved

        # HARD INVARIANT: block non-loopback upstream BEFORE upstream vault read, DNS, or socket (0 bytes out).
        if privacy_locked and not _is_provider_allowed_under_privacy_lock(
            provider,
            allowed_lan_ips=lan_ips,
            resolver=resolver,
        ):
            return _privacy_block_response(provider)

        response_format_json = (
            isinstance(body.response_format, Mapping) and body.response_format.get("type") == "json_object"
        )
        internal_req = LlmChatRequest(
            base_url=provider.base_url,
            model=upstream_model,
            messages=messages,
            provider_id=provider.provider_id,
            kind=provider.kind,
            secret_id=provider.secret_id,
            temperature=body.temperature if body.temperature is not None else provider.temperature,
            max_tokens=body.max_tokens if body.max_tokens is not None else body.max_completion_tokens,
            timeout_sec=provider.timeout_sec,
            response_format_json=response_format_json,
        )

        completion_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        created_ts = int(time.time())

        if not body.stream:
            try:
                chat_resp = await llm_service.chat(internal_req)
            except OfflinePrivacyBlockedError:
                return _privacy_block_response(provider)
            except LlmServiceError as exc:
                return _llm_service_error_to_openai_response(exc)

            message_obj: dict[str, object] = {
                "role": "assistant",
                "content": chat_resp.content,
            }
            if chat_resp.reasoning_content:
                message_obj["reasoning_content"] = chat_resp.reasoning_content

            payload: dict[str, object] = {
                "id": completion_id,
                "object": "chat.completion",
                "created": created_ts,
                "model": body.model.strip(),
                "choices": [
                    {
                        "index": 0,
                        "message": message_obj,
                        "finish_reason": chat_resp.finish_reason or "stop",
                    }
                ],
            }
            if (
                chat_resp.prompt_tokens is not None
                or chat_resp.completion_tokens is not None
                or chat_resp.total_tokens is not None
            ):
                p_tok = chat_resp.prompt_tokens or 0
                c_tok = chat_resp.completion_tokens or 0
                t_tok = chat_resp.total_tokens if chat_resp.total_tokens is not None else (p_tok + c_tok)
                payload["usage"] = {
                    "prompt_tokens": p_tok,
                    "completion_tokens": c_tok,
                    "total_tokens": t_tok,
                }
            return JSONResponse(status_code=200, content=payload)

        # Streaming SSE (`stream=True`): open upstream BEFORE returning StreamingResponse so errors keep HTTP codes.
        try:
            opened = await llm_service.open_chat_stream(internal_req)
        except OfflinePrivacyBlockedError:
            return _privacy_block_response(provider)
        except LlmServiceError as exc:
            return _llm_service_error_to_openai_response(exc)

        response_model = body.model.strip()

        async def _openai_sse_stream() -> AsyncIterator[str]:
            sent_role = False
            try:
                async for delta in opened.iter_deltas():
                    if await request.is_disconnected():
                        break
                    if delta.error:
                        err_chunk = {
                            "error": {
                                "message": redact_secrets_in_text(delta.error),
                                "type": "server_error",
                                "param": None,
                                "code": delta.error_code or "upstream_stream_error",
                            }
                        }
                        yield f"data: {json.dumps(err_chunk, ensure_ascii=False)}\n\n"
                        yield "data: [DONE]\n\n"
                        return

                    if delta.content_delta or delta.reasoning_delta:
                        delta_obj: dict[str, object] = {}
                        if not sent_role:
                            delta_obj["role"] = "assistant"
                            sent_role = True
                        if delta.reasoning_delta:
                            delta_obj["reasoning_content"] = delta.reasoning_delta
                        if delta.content_delta:
                            delta_obj["content"] = delta.content_delta
                        chunk = {
                            "id": completion_id,
                            "object": "chat.completion.chunk",
                            "created": created_ts,
                            "model": response_model,
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": delta_obj,
                                    "finish_reason": None,
                                }
                            ],
                        }
                        yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"

                    if delta.done:
                        final_chunk: dict[str, object] = {
                            "id": completion_id,
                            "object": "chat.completion.chunk",
                            "created": created_ts,
                            "model": response_model,
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {} if sent_role else {"role": "assistant"},
                                    "finish_reason": delta.finish_reason or "stop",
                                }
                            ],
                        }
                        if (
                            delta.prompt_tokens is not None
                            or delta.completion_tokens is not None
                            or delta.total_tokens is not None
                        ):
                            p_tok = delta.prompt_tokens or 0
                            c_tok = delta.completion_tokens or 0
                            t_tok = delta.total_tokens if delta.total_tokens is not None else (p_tok + c_tok)
                            final_chunk["usage"] = {
                                "prompt_tokens": p_tok,
                                "completion_tokens": c_tok,
                                "total_tokens": t_tok,
                            }
                        yield f"data: {json.dumps(final_chunk, ensure_ascii=False)}\n\n"
                        yield "data: [DONE]\n\n"
                        return
            finally:
                await opened.aclose()

        return StreamingResponse(
            _openai_sse_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @router.post(GATEWAY_V1_EMBEDDINGS_PATH)
    async def v1_embeddings(request: Request) -> Response:
        overrides = overrides_getter()
        auth_err = _authorize_v1_request(request, overrides=overrides, vault_reader=vault_reader)
        if auth_err is not None:
            return auth_err

        try:
            raw_json = await request.json()
        except Exception:
            return _openai_error_response(
                status_code=400,
                message="Request body must be valid JSON.",
                error_type="invalid_request_error",
                code="invalid_json",
            )
        if not isinstance(raw_json, Mapping):
            return _openai_error_response(
                status_code=400,
                message="Request body root must be a JSON object.",
                error_type="invalid_request_error",
                code="invalid_json",
            )

        try:
            body = _OpenAiEmbeddingsRequest.model_validate(raw_json)
        except (ValidationError, ValueError) as exc:
            return _openai_error_response(
                status_code=400,
                message=str(exc),
                error_type="invalid_request_error",
                code="invalid_request",
            )

        inputs_tuple = (body.input,) if isinstance(body.input, str) else tuple(body.input)
        if not inputs_tuple:
            return _openai_error_response(
                status_code=400,
                message="The 'input' field must not be empty.",
                error_type="invalid_request_error",
                param="input",
                code="invalid_request",
            )

        privacy_locked = bool(privacy_lock_getter())
        eligible = _eligible_providers(overrides)
        resolved = _resolve_provider_and_model(
            body.model,
            overrides=overrides,
            eligible=eligible,
            privacy_lock=privacy_locked,
            allowed_lan_ips=lan_ips,
            resolver=resolver,
        )
        if isinstance(resolved, JSONResponse):
            return resolved
        provider, upstream_model = resolved

        if privacy_locked and not _is_provider_allowed_under_privacy_lock(
            provider,
            allowed_lan_ips=lan_ips,
            resolver=resolver,
        ):
            return _privacy_block_response(provider)

        internal_req = LlmEmbeddingRequest(
            base_url=provider.base_url,
            model=upstream_model,
            inputs=inputs_tuple,
            provider_id=provider.provider_id,
            kind=provider.kind,
            secret_id=provider.secret_id,
            dimensions=body.dimensions,
            timeout_sec=provider.timeout_sec,
        )
        try:
            emb_resp = await llm_service.embeddings(internal_req)
        except OfflinePrivacyBlockedError:
            return _privacy_block_response(provider)
        except LlmServiceError as exc:
            return _llm_service_error_to_openai_response(exc)

        data_entries = [
            {
                "object": "embedding",
                "index": idx,
                "embedding": list(vec),
            }
            for idx, vec in enumerate(emb_resp.embeddings)
        ]
        p_tok = emb_resp.prompt_tokens or 0
        t_tok = emb_resp.total_tokens if emb_resp.total_tokens is not None else p_tok
        return JSONResponse(
            status_code=200,
            content={
                "object": "list",
                "data": data_entries,
                "model": body.model.strip(),
                "usage": {
                    "prompt_tokens": p_tok,
                    "total_tokens": t_tok,
                },
            },
        )

    return router


__all__ = [
    "WIELD_DEFAULT_MODEL_ALIAS",
    "create_openai_compat_router",
]
