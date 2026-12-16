"""Headless loopback HTTP client for L1 gateway LLM streaming, chat, models, and embeddings.

Pure Python (strictly zero `PySide6` / GUI / `wield.gateway` imports) so both headless Linux tests
and L0 workbench controllers (`ai_workbench`, `subtitle_studio`) can stream SSE deltas cleanly
through `127.0.0.1` with `trust_env=False` and prompt cooperative cancellation.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
import contextlib
import json
import threading
from typing import Protocol, runtime_checkable

import httpx

from wield.sdk.gateway_types import (
    GATEWAY_LLM_CHAT_PATH,
    GATEWAY_LLM_CHAT_STREAM_PATH,
    GATEWAY_LLM_EMBEDDINGS_PATH,
    GATEWAY_LLM_MODELS_PATH,
)
from wield.sdk.llm_types import (
    LlmChatRequest,
    LlmChatResponse,
    LlmEmbeddingRequest,
    LlmEmbeddingResponse,
    LlmModelsRequest,
    LlmModelsResponse,
    LlmStreamDelta,
)
from wield.sdk.vault_types import redact_secrets_in_text

OFFLINE_PRIVACY_ERROR_CODE = "offline_privacy_lock_active"
_MAX_SSE_LINE_BYTES = 2 * 1024 * 1024
_MAX_SSE_EVENT_BYTES = 4 * 1024 * 1024


class LlmClientError(RuntimeError):
    """Structured error raised by `LlmStreamingClient` implementations."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "llm_client_error",
        status_code: int = 0,
        is_privacy_blocked: bool | None = None,
    ) -> None:
        self.error_code = str(error_code or "llm_client_error")
        self.status_code = int(status_code)
        self.detail = str(message)
        if is_privacy_blocked is None:
            self.is_privacy_blocked = self.status_code == 403 and self.error_code == OFFLINE_PRIVACY_ERROR_CODE
        else:
            self.is_privacy_blocked = bool(is_privacy_blocked)
        super().__init__(self.detail)


@runtime_checkable
class LlmStreamingClient(Protocol):
    """Pinned L0 client protocol for L1 `/internal/llm/{models,chat,chat/stream}`."""

    def list_models(self, request: LlmModelsRequest) -> LlmModelsResponse: ...

    def chat(self, request: LlmChatRequest) -> LlmChatResponse: ...

    def stream_chat(
        self,
        request: LlmChatRequest,
        *,
        cancel_event: threading.Event | None = None,
    ) -> Iterator[LlmStreamDelta]: ...

    def close(self) -> None: ...


def _extract_gateway_error(
    resp: httpx.Response,
    *,
    extra_secrets: Sequence[str] = (),
) -> tuple[str, str]:
    error_code = f"http_{resp.status_code}"
    detail = ""
    try:
        parsed = resp.json()
    except ValueError:
        parsed = None

    if isinstance(parsed, Mapping):
        raw_err = parsed.get("error")
        if isinstance(raw_err, Mapping):
            raw_code = raw_err.get("code") or raw_err.get("type")
            if isinstance(raw_code, str) and raw_code.strip():
                error_code = raw_code.strip()
            raw_msg = raw_err.get("message")
            if isinstance(raw_msg, str) and raw_msg.strip():
                detail = raw_msg.strip()
        elif isinstance(raw_err, str) and raw_err.strip():
            error_code = raw_err.strip()
        if not detail:
            raw_detail = parsed.get("detail") or parsed.get("message")
            if isinstance(raw_detail, str) and raw_detail.strip():
                detail = raw_detail.strip()

    if not detail:
        raw_text = resp.text.strip()
        detail = raw_text[:400] if raw_text else f"L1 gateway returned HTTP {resp.status_code}"
    return error_code, redact_secrets_in_text(detail, extra_secrets=extra_secrets)


class HttpLlmStreamingClient:
    """Loopback-only `httpx.Client` (`trust_env=False`) calling L1 `/internal/llm/{models,chat,chat/stream}`."""

    def __init__(
        self,
        base_url: str,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout_sec: float = 120.0,
    ) -> None:
        cleaned = base_url.strip().rstrip("/")
        if not cleaned:
            raise ValueError("base_url must not be empty")
        self._base_url = cleaned
        self._transport = transport
        self._timeout_sec = max(1.0, float(timeout_sec))
        self._lock = threading.Lock()
        self._active_responses: set[httpx.Response] = set()
        self._closed = False
        self._client = self._build_client(self._base_url)

    def _build_client(self, base_url: str) -> httpx.Client:
        return httpx.Client(
            base_url=base_url,
            transport=self._transport,
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(
                connect=min(10.0, self._timeout_sec),
                read=self._timeout_sec,
                write=min(30.0, self._timeout_sec),
                pool=5.0,
            ),
        )

    @property
    def base_url(self) -> str:
        with self._lock:
            return self._base_url

    def set_base_url(self, base_url: str) -> None:
        """Hot-update the loopback L1 gateway base URL without recreating callers."""
        cleaned = base_url.strip().rstrip("/")
        if not cleaned:
            return
        old_client: httpx.Client | None = None
        with self._lock:
            if self._closed or cleaned == self._base_url:
                return
            old_client = self._client
            self._base_url = cleaned
            self._client = self._build_client(cleaned)
        if old_client is not None:
            with contextlib.suppress(Exception):
                old_client.close()

    def _snapshot_client(self) -> httpx.Client:
        with self._lock:
            if self._closed:
                raise LlmClientError("LLM 客户端已关闭", error_code="client_closed")
            return self._client

    def __enter__(self) -> HttpLlmStreamingClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _request_timeout(self, requested_timeout_sec: float) -> httpx.Timeout:
        effective_read = max(self._timeout_sec, float(requested_timeout_sec) + 10.0)
        return httpx.Timeout(
            connect=min(10.0, effective_read),
            read=effective_read,
            write=min(30.0, effective_read),
            pool=5.0,
        )

    def _raise_for_response(
        self,
        resp: httpx.Response,
        *,
        extra_secrets: Sequence[str] = (),
    ) -> None:
        if 200 <= resp.status_code < 300:
            return
        error_code, detail = _extract_gateway_error(resp, extra_secrets=extra_secrets)
        is_privacy = resp.status_code == 403 and error_code == OFFLINE_PRIVACY_ERROR_CODE
        raise LlmClientError(
            detail,
            error_code=error_code,
            status_code=int(resp.status_code),
            is_privacy_blocked=is_privacy,
        )

    def list_models(self, request: LlmModelsRequest) -> LlmModelsResponse:
        extra_secrets: tuple[str, ...] = (request.api_key_override,) if request.api_key_override else ()
        timeout = self._request_timeout(request.timeout_sec)
        client = self._snapshot_client()
        try:
            resp = client.post(
                GATEWAY_LLM_MODELS_PATH,
                json=request.to_dict(),
                timeout=timeout,
            )
        except httpx.TimeoutException as exc:
            raise LlmClientError(
                redact_secrets_in_text(f"请求本地 AI 网关拉取模型列表超时：{exc}", extra_secrets),
                error_code="gateway_timeout",
                status_code=504,
            ) from exc
        except httpx.HTTPError as exc:
            raise LlmClientError(
                redact_secrets_in_text(f"无法连接本地 AI 网关拉取模型列表：{exc}", extra_secrets),
                error_code="gateway_network_error",
                status_code=502,
            ) from exc

        self._raise_for_response(resp, extra_secrets=extra_secrets)
        try:
            data = resp.json()
        except ValueError as exc:
            raise LlmClientError(
                "本地 AI 网关返回了无效的模型列表 JSON 响应",
                error_code="invalid_gateway_response",
                status_code=502,
            ) from exc
        if not isinstance(data, Mapping):
            raise LlmClientError(
                "本地 AI 网关返回的模型列表响应根节点不是对象",
                error_code="invalid_gateway_response",
                status_code=502,
            )
        return LlmModelsResponse.from_dict(data)

    def chat(self, request: LlmChatRequest) -> LlmChatResponse:
        timeout = self._request_timeout(request.timeout_sec)
        client = self._snapshot_client()
        try:
            resp = client.post(
                GATEWAY_LLM_CHAT_PATH,
                json=request.to_dict(),
                timeout=timeout,
            )
        except httpx.TimeoutException as exc:
            raise LlmClientError(
                f"请求本地 AI 网关对话超时：{redact_secrets_in_text(str(exc))}",
                error_code="gateway_timeout",
                status_code=504,
            ) from exc
        except httpx.HTTPError as exc:
            raise LlmClientError(
                f"无法连接本地 AI 网关进行对话：{redact_secrets_in_text(str(exc))}",
                error_code="gateway_network_error",
                status_code=502,
            ) from exc

        self._raise_for_response(resp)
        try:
            data = resp.json()
        except ValueError as exc:
            raise LlmClientError(
                "本地 AI 网关返回了无效的对话 JSON 响应",
                error_code="invalid_gateway_response",
                status_code=502,
            ) from exc
        if not isinstance(data, Mapping):
            raise LlmClientError(
                "本地 AI 网关返回的对话响应根节点不是对象",
                error_code="invalid_gateway_response",
                status_code=502,
            )
        return LlmChatResponse.from_dict(data)

    def embeddings(self, request: LlmEmbeddingRequest) -> LlmEmbeddingResponse:
        timeout = self._request_timeout(request.timeout_sec)
        client = self._snapshot_client()
        try:
            resp = client.post(
                GATEWAY_LLM_EMBEDDINGS_PATH,
                json=request.to_dict(),
                timeout=timeout,
            )
        except httpx.TimeoutException as exc:
            raise LlmClientError(
                f"请求本地 AI 网关向量化超时：{redact_secrets_in_text(str(exc))}",
                error_code="gateway_timeout",
                status_code=504,
            ) from exc
        except httpx.HTTPError as exc:
            raise LlmClientError(
                f"无法连接本地 AI 网关进行向量化：{redact_secrets_in_text(str(exc))}",
                error_code="gateway_network_error",
                status_code=502,
            ) from exc

        self._raise_for_response(resp)
        try:
            data = resp.json()
        except ValueError as exc:
            raise LlmClientError(
                "本地 AI 网关返回了无效的向量化 JSON 响应",
                error_code="invalid_gateway_response",
                status_code=502,
            ) from exc
        if not isinstance(data, Mapping):
            raise LlmClientError(
                "本地 AI 网关返回的向量化响应根节点不是对象",
                error_code="invalid_gateway_response",
                status_code=502,
            )
        return LlmEmbeddingResponse.from_dict(data)

    def stream_chat(
        self,
        request: LlmChatRequest,
        *,
        cancel_event: threading.Event | None = None,
    ) -> Iterator[LlmStreamDelta]:
        """Stream SSE `LlmStreamDelta` objects from `/internal/llm/chat/stream`, closing promptly on cancel."""
        if cancel_event is not None and cancel_event.is_set():
            return
        with self._lock:
            if self._closed:
                return
            client = self._client

        timeout = self._request_timeout(request.timeout_sec)
        http_req = client.build_request(
            "POST",
            GATEWAY_LLM_CHAT_STREAM_PATH,
            json=request.to_dict(),
            headers={"Accept": "text/event-stream"},
            timeout=timeout,
        )
        try:
            resp = client.send(http_req, stream=True)
        except httpx.TimeoutException as exc:
            if (cancel_event is not None and cancel_event.is_set()) or self._closed:
                return
            raise LlmClientError(
                f"请求本地 AI 网关流式对话超时：{redact_secrets_in_text(str(exc))}",
                error_code="gateway_timeout",
                status_code=504,
            ) from exc
        except httpx.HTTPError as exc:
            if (cancel_event is not None and cancel_event.is_set()) or self._closed:
                return
            raise LlmClientError(
                f"无法连接本地 AI 网关流式对话：{redact_secrets_in_text(str(exc))}",
                error_code="gateway_network_error",
                status_code=502,
            ) from exc

        done_evt = threading.Event()
        watcher: threading.Thread | None = None

        with self._lock:
            if self._closed or (cancel_event is not None and cancel_event.is_set()):
                with contextlib.suppress(Exception):
                    resp.close()
                return
            self._active_responses.add(resp)

        def _is_cancelled() -> bool:
            return self._closed or (cancel_event is not None and cancel_event.is_set())

        if cancel_event is not None:

            def _watch_cancel() -> None:
                while not done_evt.is_set():
                    if cancel_event.wait(timeout=0.01):
                        with contextlib.suppress(Exception):
                            resp.close()
                        return

            watcher = threading.Thread(target=_watch_cancel, name="wield-llm-stream-cancel", daemon=True)
            watcher.start()

        try:
            if not (200 <= resp.status_code < 300):
                with contextlib.suppress(httpx.HTTPError):
                    resp.read()
                self._raise_for_response(resp)

            line_buf = bytearray()
            event_data_lines: list[str] = []
            event_data_bytes = 0

            def _parse_event(lines: list[str]) -> LlmStreamDelta | None:
                joined = "\n".join(lines).strip()
                if not joined or joined == "[DONE]":
                    return None
                try:
                    parsed = json.loads(joined)
                except ValueError:
                    return None
                if not isinstance(parsed, Mapping):
                    return None
                delta = LlmStreamDelta.from_dict(parsed)
                if delta.error:
                    err_code = delta.error_code or "stream_error"
                    is_privacy = err_code == OFFLINE_PRIVACY_ERROR_CODE
                    raise LlmClientError(
                        redact_secrets_in_text(delta.error),
                        error_code=err_code,
                        status_code=403 if is_privacy else 502,
                        is_privacy_blocked=is_privacy,
                    )
                return delta

            def _consume_line(raw_line: bytes) -> LlmStreamDelta | None:
                nonlocal event_data_bytes
                if raw_line.endswith(b"\r"):
                    raw_line = raw_line[:-1]
                if not raw_line:
                    if not event_data_lines:
                        return None
                    lines_copy = list(event_data_lines)
                    event_data_lines.clear()
                    event_data_bytes = 0
                    return _parse_event(lines_copy)
                if raw_line.startswith(b":"):
                    return None
                text_line = raw_line.decode("utf-8", errors="replace")
                if text_line.startswith("data:"):
                    val = text_line[5:]
                    if val.startswith(" "):
                        val = val[1:]
                    event_data_bytes += len(raw_line)
                    if event_data_bytes > _MAX_SSE_EVENT_BYTES:
                        raise LlmClientError(
                            "本地 AI 网关流式事件超过大小上限",
                            error_code="stream_event_too_large",
                            status_code=502,
                        )
                    event_data_lines.append(val)
                return None

            for chunk in resp.iter_bytes():
                if _is_cancelled():
                    return
                if not chunk:
                    continue
                line_buf.extend(chunk)
                while True:
                    nl_idx = line_buf.find(b"\n")
                    if nl_idx < 0:
                        if len(line_buf) > _MAX_SSE_LINE_BYTES:
                            raise LlmClientError(
                                "本地 AI 网关流式行超过大小上限",
                                error_code="stream_line_too_large",
                                status_code=502,
                            )
                        break
                    if nl_idx > _MAX_SSE_LINE_BYTES:
                        raise LlmClientError(
                            "本地 AI 网关流式行超过大小上限",
                            error_code="stream_line_too_large",
                            status_code=502,
                        )
                    raw_line = bytes(line_buf[:nl_idx])
                    del line_buf[: nl_idx + 1]
                    delta = _consume_line(raw_line)
                    if delta is not None:
                        if _is_cancelled():
                            return
                        yield delta
                        if delta.done or _is_cancelled():
                            return

            if not _is_cancelled() and line_buf:
                delta = _consume_line(bytes(line_buf))
                line_buf.clear()
                if delta is not None:
                    yield delta
                    if delta.done:
                        return

            if not _is_cancelled() and event_data_lines:
                delta = _parse_event(list(event_data_lines))
                event_data_lines.clear()
                if delta is not None:
                    yield delta
        except LlmClientError:
            raise
        except httpx.TimeoutException as exc:
            if _is_cancelled():
                return
            raise LlmClientError(
                f"流式读取本地 AI 网关响应超时：{redact_secrets_in_text(str(exc))}",
                error_code="gateway_timeout",
                status_code=504,
            ) from exc
        except (httpx.HTTPError, OSError, RuntimeError) as exc:
            if _is_cancelled():
                return
            raise LlmClientError(
                f"本地 AI 网关流式连接中断：{redact_secrets_in_text(str(exc))}",
                error_code="gateway_stream_error",
                status_code=502,
            ) from exc
        finally:
            done_evt.set()
            with self._lock:
                self._active_responses.discard(resp)
            with contextlib.suppress(Exception):
                resp.close()
            if watcher is not None:
                watcher.join(timeout=0.5)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            active = list(self._active_responses)
            self._active_responses.clear()
            client = self._client
        for resp in active:
            with contextlib.suppress(Exception):
                resp.close()
        with contextlib.suppress(Exception):
            client.close()


__all__ = [
    "HttpLlmStreamingClient",
    "LlmClientError",
    "LlmStreamingClient",
    "OFFLINE_PRIVACY_ERROR_CODE",
]
