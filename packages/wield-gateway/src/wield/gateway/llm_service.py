"""Headless L1 gateway LLM proxy service (`/internal/llm/{chat,chat/stream,models,embeddings,test}`).

Security invariants:
- Resolves persisted credentials strictly from `VaultSecretReader` via `secret_id` (zero plaintext
  API keys sent over `/internal/llm/chat`, `/chat/stream`, or `/embeddings`); omits `Authorization`
  completely when `secret_id` is empty.
- Allows optional transient `api_key_override` ONLY on `/internal/llm/test` and `/internal/llm/models`
  for unsaved Settings draft probes; never logs, persists, or echoes it in responses or error messages.
- Routes every outbound HTTP call through `OfflineGuardedTransport` (`trust_env=False`,
  `follow_redirects=False`, 8 MiB response size cap, bounded SSE buffers, strict connect/read timeouts).
- Enforces `privacy_lock=True` BEFORE vault secret read, DNS lookup, or socket open (0 bytes out).
- Never imports GUI toolkits, CUDA runtimes, or `wield.core`.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Collection, Mapping, Sequence
import contextlib
import json
import logging
import math
import re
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
    LlmEmbeddingRequest,
    LlmEmbeddingResponse,
    LlmModelsRequest,
    LlmModelsResponse,
    LlmStreamDelta,
    LlmTestRequest,
    LlmTestResponse,
    is_loopback_host,
    strip_url_sensitive_parts,
    validate_llm_base_url,
)
from wield.sdk.vault_types import VaultError, redact_secrets_in_text

LOGGER = logging.getLogger("wield.gateway.llm")
_MAX_ERROR_SNIPPET_CHARS = 400
_MAX_ERROR_BODY_BYTES = 64 * 1024
DEFAULT_MAX_SSE_LINE_BYTES = 1024 * 1024
DEFAULT_MAX_SSE_EVENT_BYTES = 2 * 1024 * 1024
_THINK_OPEN = "<think>"
_THINK_CLOSE = "</think>"
_THINK_BLOCK_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL)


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


def extract_think_tags(text: str) -> tuple[str, str]:
    """Extract completed `<think>...</think>` blocks from `text`, returning `(clean_content, reasoning)`."""
    if not text or _THINK_OPEN not in text:
        return text, ""
    reasoning_parts: list[str] = []
    content_parts: list[str] = []
    pos = 0
    matched_any = False
    for match in _THINK_BLOCK_RE.finditer(text):
        matched_any = True
        before = text[pos : match.start()]
        if before:
            content_parts.append(before)
        thought = match.group(1).strip()
        if thought:
            reasoning_parts.append(thought)
        pos = match.end()

    if not matched_any:
        return text, ""

    tail = text[pos:]
    if not content_parts:
        tail = tail.lstrip("\r\n")
    if tail:
        content_parts.append(tail)
    return "".join(content_parts), "\n\n".join(reasoning_parts)


def _trailing_tag_prefix_len(buf: str, tag: str) -> int:
    """Return length of longest suffix of `buf` that is a proper prefix of `tag`."""
    max_len = min(len(buf), len(tag) - 1)
    for length in range(max_len, 0, -1):
        if buf.endswith(tag[:length]):
            return length
    return 0


class _ThinkTagStreamParser:
    """Incremental `<think>...</think>` splitter resilient to arbitrary token chunk boundaries."""

    def __init__(self) -> None:
        self._in_think = False
        self._buf = ""
        self._emitted_content = False
        self._strip_leading_newlines = False

    def feed(self, chunk: str) -> tuple[str, str]:
        """Consume a content delta and return `(content_delta, reasoning_delta)`."""
        if not chunk:
            return "", ""
        self._buf += chunk
        content_out: list[str] = []
        reasoning_out: list[str] = []

        while self._buf:
            if not self._in_think:
                if self._strip_leading_newlines:
                    stripped = self._buf.lstrip("\r\n")
                    if not stripped:
                        self._buf = ""
                        break
                    self._buf = stripped
                    self._strip_leading_newlines = False

                open_idx = self._buf.find(_THINK_OPEN)
                if open_idx >= 0:
                    if open_idx > 0:
                        part = self._buf[:open_idx]
                        content_out.append(part)
                        self._emitted_content = True
                    self._buf = self._buf[open_idx + len(_THINK_OPEN) :]
                    self._in_think = True
                    continue

                keep = _trailing_tag_prefix_len(self._buf, _THINK_OPEN)
                emit_len = len(self._buf) - keep
                if emit_len > 0:
                    part = self._buf[:emit_len]
                    content_out.append(part)
                    self._emitted_content = True
                    self._buf = self._buf[emit_len:]
                break

            close_idx = self._buf.find(_THINK_CLOSE)
            if close_idx >= 0:
                if close_idx > 0:
                    reasoning_out.append(self._buf[:close_idx])
                self._buf = self._buf[close_idx + len(_THINK_CLOSE) :]
                self._in_think = False
                if not self._emitted_content:
                    self._strip_leading_newlines = True
                continue

            keep = _trailing_tag_prefix_len(self._buf, _THINK_CLOSE)
            emit_len = len(self._buf) - keep
            if emit_len > 0:
                reasoning_out.append(self._buf[:emit_len])
                self._buf = self._buf[emit_len:]
            break

        return "".join(content_out), "".join(reasoning_out)

    def flush(self) -> tuple[str, str]:
        """Flush any buffered partial tag tail at end-of-stream."""
        if not self._buf:
            return "", ""
        tail = self._buf
        self._buf = ""
        if self._in_think:
            return "", tail
        if self._strip_leading_newlines:
            tail = tail.lstrip("\r\n")
            self._strip_leading_newlines = False
        return tail, ""


def _build_endpoint_url(base_url: str, *, suffix: str) -> str:
    """Append an OpenAI-compatible suffix (`/chat/completions`, `/models`, `/embeddings`)."""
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


def _extract_text_from_content_field(raw_content: object) -> str | None:
    if isinstance(raw_content, str):
        return raw_content
    if isinstance(raw_content, list):
        parts: list[str] = []
        for block in raw_content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, Mapping):
                text_part = block.get("text")
                if isinstance(text_part, str):
                    parts.append(text_part)
        return "".join(parts)
    return None


def _extract_reasoning_from_mapping(obj: Mapping[str, object]) -> str:
    for key in ("reasoning_content", "reasoning", "thinking"):
        val = obj.get(key)
        if isinstance(val, str) and val:
            return val
    return ""


def _extract_chat_content_and_reasoning(payload: Mapping[str, object]) -> tuple[str, str, str]:
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, Mapping):
            finish_reason = str(first.get("finish_reason") or "")
            message = first.get("message")
            if isinstance(message, Mapping):
                explicit_reasoning = _extract_reasoning_from_mapping(message)
                content = _extract_text_from_content_field(message.get("content"))
                if content is None and explicit_reasoning:
                    content = ""
                if content is not None:
                    if explicit_reasoning:
                        return content, explicit_reasoning, finish_reason
                    clean_content, tag_reasoning = extract_think_tags(content)
                    return clean_content, tag_reasoning, finish_reason
            raw_text = first.get("text")
            if isinstance(raw_text, str):
                clean_content, tag_reasoning = extract_think_tags(raw_text)
                return clean_content, tag_reasoning, finish_reason

    # Fallback for native Ollama /api/chat shape if an endpoint returns `message.content`.
    top_message = payload.get("message")
    if isinstance(top_message, Mapping):
        explicit_reasoning = _extract_reasoning_from_mapping(top_message)
        content = _extract_text_from_content_field(top_message.get("content"))
        if content is None and explicit_reasoning:
            content = ""
        if content is not None:
            finish = str(payload.get("done_reason") or "")
            if explicit_reasoning:
                return content, explicit_reasoning, finish
            clean_content, tag_reasoning = extract_think_tags(content)
            return clean_content, tag_reasoning, finish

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


def _extract_embeddings(payload: Mapping[str, object]) -> tuple[tuple[float, ...], ...]:
    raw_data = payload.get("data")
    if not isinstance(raw_data, list) or not raw_data:
        raise LlmServiceError(
            status_code=502,
            error_code="invalid_upstream_response",
            detail="Upstream LLM embeddings response did not include a non-empty 'data' array.",
        )

    indexed: list[tuple[int, tuple[float, ...]]] = []
    for pos, entry in enumerate(raw_data):
        if not isinstance(entry, Mapping):
            raise LlmServiceError(
                status_code=502,
                error_code="invalid_upstream_response",
                detail="Upstream LLM embeddings entry must be a JSON object.",
            )
        raw_vec = entry.get("embedding")
        if not isinstance(raw_vec, list) or not raw_vec:
            raise LlmServiceError(
                status_code=502,
                error_code="invalid_upstream_response",
                detail="Upstream LLM embeddings entry is missing a numeric 'embedding' vector.",
            )
        vec: list[float] = []
        for val in raw_vec:
            if isinstance(val, bool) or not isinstance(val, int | float):
                raise LlmServiceError(
                    status_code=502,
                    error_code="invalid_upstream_response",
                    detail="Upstream LLM embedding vector contains non-numeric element.",
                )
            num = float(val)
            if not math.isfinite(num):
                raise LlmServiceError(
                    status_code=502,
                    error_code="invalid_upstream_response",
                    detail="Upstream LLM embedding vector contains non-finite value.",
                )
            vec.append(num)
        raw_idx = entry.get("index")
        order_idx = raw_idx if isinstance(raw_idx, int) and not isinstance(raw_idx, bool) else pos
        indexed.append((order_idx, tuple(vec)))

    indexed.sort(key=lambda item: item[0])
    return tuple(vec for _idx, vec in indexed)


def _optional_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def _extract_usage_tokens(payload: Mapping[str, object]) -> tuple[int | None, int | None, int | None]:
    usage = payload.get("usage")
    if not isinstance(usage, Mapping):
        return None, None, None
    return (
        _optional_int(usage.get("prompt_tokens")),
        _optional_int(usage.get("completion_tokens")),
        _optional_int(usage.get("total_tokens")),
    )


class OpenedLlmChatStream:
    """Live opened upstream SSE stream whose lifecycle closes immediately on finish, error, or cancel."""

    def __init__(
        self,
        *,
        response: httpx.Response,
        endpoint_url: str,
        request_model: str,
        provider_id: str,
        started_monotonic: float,
        extra_secrets: tuple[str, ...],
        max_line_bytes: int = DEFAULT_MAX_SSE_LINE_BYTES,
        max_event_bytes: int = DEFAULT_MAX_SSE_EVENT_BYTES,
    ) -> None:
        self._response = response
        self._endpoint_url = endpoint_url
        self._request_model = request_model
        self._provider_id = provider_id
        self._started = started_monotonic
        self._extra_secrets = extra_secrets
        self._max_line_bytes = max(256, int(max_line_bytes))
        self._max_event_bytes = max(self._max_line_bytes, int(max_event_bytes))
        self._closed = False

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(Exception):
            await self._response.aclose()

    def _elapsed_ms(self) -> int:
        return max(0, int(round((time.monotonic() - self._started) * 1000.0)))

    async def iter_deltas(self) -> AsyncIterator[LlmStreamDelta]:
        """Yield parsed `LlmStreamDelta` chunks from upstream SSE and always close upstream in `finally`."""
        resolved_model = self._request_model
        finish_reason = ""
        prompt_tokens: int | None = None
        completion_tokens: int | None = None
        total_tokens: int | None = None
        saw_explicit_reasoning = False
        think_parser = _ThinkTagStreamParser()
        done_emitted = False

        line_buf = bytearray()
        event_data_lines: list[str] = []
        event_data_bytes = 0

        def _process_event_payload(raw_data: str) -> tuple[list[LlmStreamDelta], bool]:
            nonlocal resolved_model, finish_reason, prompt_tokens, completion_tokens, total_tokens
            nonlocal saw_explicit_reasoning

            cleaned = raw_data.strip()
            if not cleaned:
                return [], False
            if cleaned == "[DONE]":
                out: list[LlmStreamDelta] = []
                if not saw_explicit_reasoning:
                    tail_c, tail_r = think_parser.flush()
                    if tail_c or tail_r:
                        out.append(
                            LlmStreamDelta(
                                content_delta=tail_c,
                                reasoning_delta=tail_r,
                                model=resolved_model,
                                provider_id=self._provider_id,
                                latency_ms=self._elapsed_ms(),
                            )
                        )
                out.append(
                    LlmStreamDelta(
                        model=resolved_model,
                        provider_id=self._provider_id,
                        finish_reason=finish_reason or "stop",
                        done=True,
                        prompt_tokens=prompt_tokens,
                        completion_tokens=completion_tokens,
                        total_tokens=total_tokens,
                        latency_ms=self._elapsed_ms(),
                    )
                )
                return out, True

            try:
                parsed = json.loads(cleaned)
            except ValueError:
                return [], False
            if not isinstance(parsed, Mapping):
                return [], False

            # Upstream mid-stream error object.
            if "error" in parsed and parsed.get("error"):
                err_obj = parsed.get("error")
                raw_msg = str(err_obj.get("message") if isinstance(err_obj, Mapping) else err_obj)
                redacted = redact_secrets_in_text(raw_msg, extra_secrets=self._extra_secrets).strip()
                if len(redacted) > _MAX_ERROR_SNIPPET_CHARS:
                    redacted = redacted[:_MAX_ERROR_SNIPPET_CHARS].rstrip() + "..."
                return [
                    LlmStreamDelta(
                        model=resolved_model,
                        provider_id=self._provider_id,
                        done=True,
                        latency_ms=self._elapsed_ms(),
                        error=redacted or "Upstream LLM stream reported an error.",
                        error_code="upstream_stream_error",
                    )
                ], True

            raw_model = parsed.get("model")
            if isinstance(raw_model, str) and raw_model.strip():
                resolved_model = raw_model.strip()

            p_tok, c_tok, t_tok = _extract_usage_tokens(parsed)
            if p_tok is not None:
                prompt_tokens = p_tok
            if c_tok is not None:
                completion_tokens = c_tok
            if t_tok is not None:
                total_tokens = t_tok

            content_piece = ""
            reasoning_piece = ""
            choices = parsed.get("choices")
            if isinstance(choices, list) and choices:
                first = choices[0]
                if isinstance(first, Mapping):
                    raw_finish = first.get("finish_reason")
                    if isinstance(raw_finish, str) and raw_finish:
                        finish_reason = raw_finish
                    delta_obj = first.get("delta")
                    if isinstance(delta_obj, Mapping):
                        explicit_r = _extract_reasoning_from_mapping(delta_obj)
                        raw_c = _extract_text_from_content_field(delta_obj.get("content")) or ""
                        if explicit_r:
                            flushed_c = ""
                            flushed_r = ""
                            if not saw_explicit_reasoning:
                                flushed_c, flushed_r = think_parser.flush()
                                saw_explicit_reasoning = True
                            reasoning_piece = flushed_r + explicit_r
                            content_piece = flushed_c + raw_c
                        elif raw_c:
                            if saw_explicit_reasoning:
                                content_piece = raw_c
                            else:
                                content_piece, reasoning_piece = think_parser.feed(raw_c)
                    else:
                        raw_text = first.get("text")
                        if isinstance(raw_text, str) and raw_text:
                            if saw_explicit_reasoning:
                                content_piece = raw_text
                            else:
                                content_piece, reasoning_piece = think_parser.feed(raw_text)
            else:
                top_message = parsed.get("message")
                if isinstance(top_message, Mapping):
                    explicit_r = _extract_reasoning_from_mapping(top_message)
                    raw_c = _extract_text_from_content_field(top_message.get("content")) or ""
                    if explicit_r:
                        flushed_c = ""
                        flushed_r = ""
                        if not saw_explicit_reasoning:
                            flushed_c, flushed_r = think_parser.flush()
                            saw_explicit_reasoning = True
                        reasoning_piece = flushed_r + explicit_r
                        content_piece = flushed_c + raw_c
                    elif raw_c:
                        if saw_explicit_reasoning:
                            content_piece = raw_c
                        else:
                            content_piece, reasoning_piece = think_parser.feed(raw_c)
                    if parsed.get("done") is True:
                        raw_done_reason = parsed.get("done_reason")
                        if isinstance(raw_done_reason, str) and raw_done_reason:
                            finish_reason = raw_done_reason

            emitted: list[LlmStreamDelta] = []
            if content_piece or reasoning_piece:
                emitted.append(
                    LlmStreamDelta(
                        content_delta=content_piece,
                        reasoning_delta=reasoning_piece,
                        model=resolved_model,
                        provider_id=self._provider_id,
                        latency_ms=self._elapsed_ms(),
                    )
                )
            return emitted, False

        def _flush_event_lines() -> tuple[list[LlmStreamDelta], bool]:
            nonlocal event_data_bytes
            if not event_data_lines:
                return [], False
            joined = "\n".join(event_data_lines)
            event_data_lines.clear()
            event_data_bytes = 0
            return _process_event_payload(joined)

        def _handle_line(raw_line: bytes) -> tuple[list[LlmStreamDelta], bool]:
            nonlocal event_data_bytes
            if raw_line.endswith(b"\r"):
                raw_line = raw_line[:-1]
            if not raw_line:
                return _flush_event_lines()
            if raw_line.startswith(b":"):
                return [], False
            text_line = raw_line.decode("utf-8", errors="replace")
            if text_line.startswith("data:"):
                data_val = text_line[5:]
                if data_val.startswith(" "):
                    data_val = data_val[1:]
                if data_val.strip() == "[DONE]":
                    # Flush any prior pending event before handling [DONE].
                    prior_deltas, prior_stop = _flush_event_lines()
                    if prior_stop:
                        return prior_deltas, True
                    done_deltas, done_stop = _process_event_payload("[DONE]")
                    return [*prior_deltas, *done_deltas], done_stop
                # Handle quirky SSE servers omitting blank lines between single-line JSON `data:` frames.
                flushed_deltas: list[LlmStreamDelta] = []
                if event_data_lines:
                    candidate = "\n".join(event_data_lines).strip()
                    if candidate.startswith("{") and candidate.endswith("}"):
                        try:
                            json.loads(candidate)
                        except ValueError:
                            pass
                        else:
                            flushed_deltas, flushed_stop = _flush_event_lines()
                            if flushed_stop:
                                return flushed_deltas, True
                event_data_bytes += len(raw_line)
                if event_data_bytes > self._max_event_bytes:
                    raise LlmServiceError(
                        status_code=502,
                        error_code="stream_event_too_large",
                        detail=f"Upstream SSE event exceeds {self._max_event_bytes} byte safety cap.",
                    )
                event_data_lines.append(data_val)
                return flushed_deltas, False
            return [], False

        try:
            async for chunk in self._response.aiter_bytes():
                if not chunk:
                    continue
                line_buf.extend(chunk)
                while True:
                    nl_idx = line_buf.find(b"\n")
                    if nl_idx < 0:
                        if len(line_buf) > self._max_line_bytes:
                            raise LlmServiceError(
                                status_code=502,
                                error_code="stream_line_too_large",
                                detail=f"Upstream SSE line exceeds {self._max_line_bytes} byte safety cap.",
                            )
                        break
                    if nl_idx > self._max_line_bytes:
                        raise LlmServiceError(
                            status_code=502,
                            error_code="stream_line_too_large",
                            detail=f"Upstream SSE line exceeds {self._max_line_bytes} byte safety cap.",
                        )
                    raw_line = bytes(line_buf[:nl_idx])
                    del line_buf[: nl_idx + 1]
                    deltas, should_stop = _handle_line(raw_line)
                    for delta in deltas:
                        if delta.done:
                            done_emitted = True
                        yield delta
                    if should_stop:
                        return

            # Process any trailing line without terminating newline.
            if line_buf:
                if len(line_buf) > self._max_line_bytes:
                    raise LlmServiceError(
                        status_code=502,
                        error_code="stream_line_too_large",
                        detail=f"Upstream SSE line exceeds {self._max_line_bytes} byte safety cap.",
                    )
                deltas, should_stop = _handle_line(bytes(line_buf))
                line_buf.clear()
                for delta in deltas:
                    if delta.done:
                        done_emitted = True
                    yield delta
                if should_stop:
                    return

            # Dispatch any final buffered SSE data event on EOF.
            final_deltas, _ = _flush_event_lines()
            for delta in final_deltas:
                if delta.done:
                    done_emitted = True
                yield delta

            if not done_emitted:
                if not saw_explicit_reasoning:
                    tail_c, tail_r = think_parser.flush()
                    if tail_c or tail_r:
                        yield LlmStreamDelta(
                            content_delta=tail_c,
                            reasoning_delta=tail_r,
                            model=resolved_model,
                            provider_id=self._provider_id,
                            latency_ms=self._elapsed_ms(),
                        )
                done_emitted = True
                yield LlmStreamDelta(
                    model=resolved_model,
                    provider_id=self._provider_id,
                    finish_reason=finish_reason or "stop",
                    done=True,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=total_tokens,
                    latency_ms=self._elapsed_ms(),
                )
        except LlmServiceError as exc:
            if not done_emitted:
                done_emitted = True
                yield LlmStreamDelta(
                    model=resolved_model,
                    provider_id=self._provider_id,
                    done=True,
                    latency_ms=self._elapsed_ms(),
                    error=redact_secrets_in_text(exc.detail, extra_secrets=self._extra_secrets),
                    error_code=exc.error_code,
                )
        except httpx.TimeoutException as exc:
            safe_url = strip_url_sensitive_parts(self._endpoint_url)
            if not done_emitted:
                done_emitted = True
                yield LlmStreamDelta(
                    model=resolved_model,
                    provider_id=self._provider_id,
                    done=True,
                    latency_ms=self._elapsed_ms(),
                    error=redact_secrets_in_text(
                        f"Timed out streaming from LLM endpoint {safe_url}: {exc}",
                        extra_secrets=self._extra_secrets,
                    ),
                    error_code="upstream_timeout",
                )
        except httpx.HTTPError as exc:
            safe_url = strip_url_sensitive_parts(self._endpoint_url)
            if not done_emitted:
                done_emitted = True
                yield LlmStreamDelta(
                    model=resolved_model,
                    provider_id=self._provider_id,
                    done=True,
                    latency_ms=self._elapsed_ms(),
                    error=redact_secrets_in_text(
                        f"Upstream LLM stream interrupted for {safe_url}: {exc}",
                        extra_secrets=self._extra_secrets,
                    ),
                    error_code="upstream_network_error",
                )
        finally:
            await self.aclose()


class LlmGatewayService:
    """Headless L1 service routing chat, streaming, models, embeddings, and probes via `OfflineGuardedTransport`."""

    def __init__(
        self,
        *,
        client: httpx.AsyncClient,
        vault_reader: VaultSecretReader,
        privacy_lock_getter: Callable[[], bool] | None = None,
        allowed_lan_ips: Collection[str] = (),
        resolver: AddrInfoResolver | None = None,
        max_response_bytes: int = MAX_LLM_RESPONSE_BYTES,
        max_stream_line_bytes: int = DEFAULT_MAX_SSE_LINE_BYTES,
        max_stream_event_bytes: int = DEFAULT_MAX_SSE_EVENT_BYTES,
    ) -> None:
        self._client = client
        self._vault_reader = vault_reader
        self._privacy_lock_getter = privacy_lock_getter
        self._allowed_lan_ips = tuple(allowed_lan_ips)
        self._resolver = resolver
        self._max_response_bytes = max(1024, int(max_response_bytes))
        self._max_stream_line_bytes = max(256, int(max_stream_line_bytes))
        self._max_stream_event_bytes = max(self._max_stream_line_bytes, int(max_stream_event_bytes))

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

    def _build_chat_request_parts(
        self,
        request: LlmChatRequest,
        *,
        stream: bool,
    ) -> tuple[str, dict[str, str], dict[str, object], tuple[str, ...]]:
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
            "Accept": "text/event-stream" if stream else "application/json",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        body: dict[str, object] = {
            "model": request.model.strip(),
            "messages": [{"role": msg.role, "content": msg.content} for msg in request.messages],
            "temperature": request.temperature,
            "stream": stream,
        }
        if request.max_tokens is not None:
            body["max_tokens"] = request.max_tokens
        if request.response_format_json:
            body["response_format"] = {"type": "json_object"}
        return endpoint_url, headers, body, extra_secrets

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
        endpoint_url, headers, body, extra_secrets = self._build_chat_request_parts(request, stream=False)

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

        content, reasoning_content, finish_reason = _extract_chat_content_and_reasoning(parsed)
        prompt_tokens, completion_tokens, total_tokens = _extract_usage_tokens(parsed)

        resolved_model = str(parsed.get("model") or request.model.strip())
        LOGGER.info(
            "LLM chat completed (provider=%s, model=%s, latency_ms=%d)",
            request.provider_id or request.kind,
            resolved_model,
            latency_ms,
        )
        return LlmChatResponse(
            content=content,
            reasoning_content=reasoning_content,
            model=resolved_model,
            provider_id=request.provider_id,
            finish_reason=finish_reason,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            latency_ms=latency_ms,
        )

    async def open_chat_stream(self, request: LlmChatRequest) -> OpenedLlmChatStream:
        """Validate, enforce privacy lock, and open an upstream streaming SSE response before yielding."""
        endpoint_url, headers, body, extra_secrets = self._build_chat_request_parts(request, stream=True)
        effective_timeout = max(1.0, min(600.0, float(request.timeout_sec)))
        timeout = httpx.Timeout(
            connect=min(10.0, effective_timeout),
            read=effective_timeout,
            write=min(30.0, effective_timeout),
            pool=min(10.0, effective_timeout),
        )
        started = time.monotonic()
        http_req = self._client.build_request(
            "POST",
            endpoint_url,
            headers=headers,
            json=body,
            timeout=timeout,
        )
        try:
            resp = await self._client.send(http_req, stream=True, follow_redirects=False)
        except OfflinePrivacyBlockedError:
            raise
        except httpx.TimeoutException as exc:
            safe_url = strip_url_sensitive_parts(endpoint_url)
            raise LlmServiceError(
                status_code=504,
                error_code="upstream_timeout",
                detail=redact_secrets_in_text(
                    f"Timed out waiting for LLM endpoint {safe_url}: {exc}",
                    extra_secrets=extra_secrets,
                ),
            ) from exc
        except httpx.HTTPError as exc:
            safe_url = strip_url_sensitive_parts(endpoint_url)
            raise LlmServiceError(
                status_code=502,
                error_code="upstream_network_error",
                detail=redact_secrets_in_text(
                    f"Failed to reach LLM endpoint {safe_url}: {exc}",
                    extra_secrets=extra_secrets,
                ),
            ) from exc

        status_code = int(resp.status_code)
        if 300 <= status_code < 400:
            await resp.aclose()
            raise LlmServiceError(
                status_code=502,
                error_code="redirect_blocked",
                detail=f"Upstream LLM endpoint returned HTTP {status_code} redirect, which is blocked.",
                upstream_status=status_code,
            )

        if not (200 <= status_code < 300):
            err_buf = bytearray()
            err_cap = min(_MAX_ERROR_BODY_BYTES, self._max_response_bytes)
            try:
                async for chunk in resp.aiter_bytes():
                    remaining = err_cap - len(err_buf)
                    if remaining <= 0:
                        break
                    err_buf.extend(chunk[:remaining])
            except httpx.HTTPError:
                pass
            finally:
                await resp.aclose()
            raise LlmServiceError(
                status_code=502,
                error_code="upstream_http_error",
                detail=_extract_upstream_error_detail(status_code, bytes(err_buf), extra_secrets=extra_secrets),
                upstream_status=status_code,
            )

        return OpenedLlmChatStream(
            response=resp,
            endpoint_url=endpoint_url,
            request_model=request.model.strip(),
            provider_id=request.provider_id,
            started_monotonic=started,
            extra_secrets=extra_secrets,
            max_line_bytes=self._max_stream_line_bytes,
            max_event_bytes=self._max_stream_event_bytes,
        )

    async def stream_chat(self, request: LlmChatRequest) -> AsyncIterator[LlmStreamDelta]:
        """Stream OpenAI-compatible SSE chat deltas (`content_delta` + `reasoning_delta`)."""
        opened = await self.open_chat_stream(request)
        try:
            async for delta in opened.iter_deltas():
                yield delta
        finally:
            await opened.aclose()

    async def list_models(self, request: LlmModelsRequest) -> LlmModelsResponse:
        """Discover models from `/models` (with loopback `/api/tags` 404/405 fallback)."""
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
        if local_loopback or request.kind == "ollama":
            tags_url = _build_ollama_tags_url(validated_base)
            if tags_url != models_url:
                probe_urls.append(tags_url)

        started = time.monotonic()
        last_status = 0
        last_error = ""
        for idx, probe_url in enumerate(probe_urls):
            status_code, raw_bytes = await self._send_bounded_request(
                method="GET",
                url=probe_url,
                headers=headers,
                json_body=None,
                timeout_sec=request.timeout_sec,
                extra_secrets=extra_secrets,
            )
            last_status = status_code
            if 200 <= status_code < 300:
                latency_ms = int(round((time.monotonic() - started) * 1000.0))
                try:
                    parsed = json.loads(raw_bytes.decode("utf-8"))
                except (UnicodeDecodeError, ValueError) as exc:
                    raise LlmServiceError(
                        status_code=502,
                        error_code="invalid_upstream_response",
                        detail="Upstream LLM models endpoint returned non-JSON response payload.",
                        upstream_status=status_code,
                    ) from exc
                models = _extract_model_names(parsed)
                return LlmModelsResponse(
                    models=models,
                    provider_id=request.provider_id,
                    latency_ms=latency_ms,
                    is_local_loopback=local_loopback,
                )

            last_error = _extract_upstream_error_detail(status_code, raw_bytes, extra_secrets=extra_secrets)
            if idx + 1 < len(probe_urls) and status_code in {404, 405}:
                continue
            break

        raise LlmServiceError(
            status_code=502,
            error_code="upstream_http_error",
            detail=last_error or f"Upstream LLM models request failed with HTTP {last_status}",
            upstream_status=last_status or None,
        )

    async def embeddings(self, request: LlmEmbeddingRequest) -> LlmEmbeddingResponse:
        """Execute an OpenAI-compatible embeddings request (`POST <base>/embeddings`)."""
        if not request.model.strip():
            raise LlmServiceError(
                status_code=422,
                error_code="invalid_request",
                detail="LLM embedding model name must not be empty.",
            )
        if not request.inputs:
            raise LlmServiceError(
                status_code=422,
                error_code="invalid_request",
                detail="LLM embedding inputs list must not be empty.",
            )

        endpoint_url = _build_endpoint_url(request.base_url, suffix="embeddings")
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
            "input": list(request.inputs),
        }
        if request.dimensions is not None:
            body["dimensions"] = request.dimensions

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
                detail="Upstream LLM embeddings endpoint returned non-JSON response payload.",
                upstream_status=status_code,
            ) from exc

        if not isinstance(parsed, Mapping):
            raise LlmServiceError(
                status_code=502,
                error_code="invalid_upstream_response",
                detail="Upstream LLM embeddings JSON root must be an object.",
                upstream_status=status_code,
            )

        vectors = _extract_embeddings(parsed)
        prompt_tokens, _completion_tokens, total_tokens = _extract_usage_tokens(parsed)
        resolved_model = str(parsed.get("model") or request.model.strip())
        LOGGER.info(
            "LLM embeddings completed (provider=%s, model=%s, count=%d, latency_ms=%d)",
            request.provider_id or request.kind,
            resolved_model,
            len(vectors),
            latency_ms,
        )
        return LlmEmbeddingResponse(
            embeddings=vectors,
            model=resolved_model,
            provider_id=request.provider_id,
            prompt_tokens=prompt_tokens,
            total_tokens=total_tokens,
            latency_ms=latency_ms,
        )

    async def test_connection(self, request: LlmTestRequest) -> LlmTestResponse:
        """Probe `/models` (with silent `/api/tags` fallback on loopback 404/405) without logging any secret."""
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
        if local_loopback or request.kind == "ollama":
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
    "DEFAULT_MAX_SSE_EVENT_BYTES",
    "DEFAULT_MAX_SSE_LINE_BYTES",
    "LlmGatewayService",
    "LlmServiceError",
    "OpenedLlmChatStream",
    "extract_think_tags",
]
