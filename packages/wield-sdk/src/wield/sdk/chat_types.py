"""Zero-dependency frozen contracts for LLM Chat Workbench sessions, messages, and search hits.

Strictly Python standard library only so `wield-sdk`, L0 (`wield-app`), and headless tests share
identical chat persistence and generation parameter schemas.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import math
from typing import Literal

from wield.sdk.llm_types import LlmChatMessage, LlmChatRole

ChatMessageStatus = Literal["completed", "streaming", "stopped", "error"]
VALID_CHAT_MESSAGE_STATUSES: frozenset[str] = frozenset({"completed", "streaming", "stopped", "error"})


def _coerce_chat_role(value: object) -> LlmChatRole:
    raw = str(value).strip()
    if raw == "system":
        return "system"
    if raw == "user":
        return "user"
    if raw == "assistant":
        return "assistant"
    raise ValueError(f"Unsupported chat message role: {value!r}")


def _coerce_message_status(value: object) -> ChatMessageStatus:
    raw = str(value).strip()
    if raw == "completed":
        return "completed"
    if raw == "streaming":
        return "streaming"
    if raw == "stopped":
        return "stopped"
    if raw == "error":
        return "error"
    raise ValueError(f"Unsupported chat message status: {value!r}")


def _coerce_int(value: object, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        return int(value)
    return default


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


def _coerce_float(value: object, default: float) -> float:
    if value is None:
        return default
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


@dataclass(frozen=True, slots=True)
class ChatGenerationParams:
    """Per-session LLM generation parameters (`max_tokens=0` omits cap; `context_turns=0` sends all)."""

    system_prompt: str = ""
    temperature: float = 0.7
    max_tokens: int = 0
    context_turns: int = 20
    top_p: float = 1.0
    stream: bool = True

    def to_dict(self) -> dict[str, object]:
        return {
            "system_prompt": self.system_prompt,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "context_turns": self.context_turns,
            "top_p": self.top_p,
            "stream": self.stream,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> ChatGenerationParams:
        raw_sys = payload.get("system_prompt")
        return cls(
            system_prompt="" if raw_sys is None else str(raw_sys),
            temperature=_coerce_float(payload.get("temperature"), 0.7),
            max_tokens=max(0, _coerce_int(payload.get("max_tokens"), 0)),
            context_turns=max(0, _coerce_int(payload.get("context_turns"), 20)),
            top_p=_coerce_float(payload.get("top_p"), 1.0),
            stream=bool(payload.get("stream", True)),
        )


@dataclass(frozen=True, slots=True)
class ChatSession:
    """Persisted LLM Chat Workbench conversation session stored in `workspace.db` v4 `chat_sessions`."""

    session_id: str
    title: str = ""
    provider_id: str = ""
    model: str = ""
    system_prompt: str = ""
    params: ChatGenerationParams = field(default_factory=ChatGenerationParams)
    pinned: bool = False
    archived: bool = False
    message_count: int = 0
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "title": self.title,
            "provider_id": self.provider_id,
            "model": self.model,
            "system_prompt": self.system_prompt,
            "params": self.params.to_dict(),
            "pinned": self.pinned,
            "archived": self.archived,
            "message_count": self.message_count,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> ChatSession:
        raw_params = payload.get("params")
        if isinstance(raw_params, ChatGenerationParams):
            params = raw_params
        elif isinstance(raw_params, Mapping):
            params = ChatGenerationParams.from_dict(raw_params)
        else:
            params = ChatGenerationParams()
        raw_sys = payload.get("system_prompt")
        return cls(
            session_id=str(payload.get("session_id", "")).strip(),
            title=str(payload.get("title", "")),
            provider_id=str(payload.get("provider_id", "")).strip(),
            model=str(payload.get("model", "")).strip(),
            system_prompt="" if raw_sys is None else str(raw_sys),
            params=params,
            pinned=bool(payload.get("pinned", False)),
            archived=bool(payload.get("archived", False)),
            message_count=max(0, _coerce_int(payload.get("message_count"), 0)),
            created_at=str(payload.get("created_at", "")),
            updated_at=str(payload.get("updated_at", "")),
        )


@dataclass(frozen=True, slots=True)
class ChatMessage:
    """Single persisted chat turn stored in `workspace.db` v4 `chat_messages` (`UNIQUE(session_id, seq)`)."""

    message_id: str
    session_id: str
    seq: int
    role: LlmChatRole
    content: str = ""
    reasoning_content: str = ""
    reasoning_duration_ms: int = 0
    model: str = ""
    provider_id: str = ""
    status: ChatMessageStatus = "completed"
    finish_reason: str = ""
    error_message: str = ""
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    latency_ms: int = 0
    created_at: str = ""
    updated_at: str = ""

    def to_llm_message(self) -> LlmChatMessage:
        """Project this persisted turn into a wire `LlmChatMessage`."""
        return LlmChatMessage(role=self.role, content=self.content)

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "message_id": self.message_id,
            "session_id": self.session_id,
            "seq": self.seq,
            "role": self.role,
            "content": self.content,
            "reasoning_content": self.reasoning_content,
            "reasoning_duration_ms": self.reasoning_duration_ms,
            "model": self.model,
            "provider_id": self.provider_id,
            "status": self.status,
            "finish_reason": self.finish_reason,
            "error_message": self.error_message,
            "latency_ms": self.latency_ms,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        if self.prompt_tokens is not None:
            payload["prompt_tokens"] = self.prompt_tokens
        if self.completion_tokens is not None:
            payload["completion_tokens"] = self.completion_tokens
        if self.total_tokens is not None:
            payload["total_tokens"] = self.total_tokens
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> ChatMessage:
        raw_content = payload.get("content")
        raw_reasoning = payload.get("reasoning_content")
        raw_error = payload.get("error_message")
        return cls(
            message_id=str(payload.get("message_id", "")).strip(),
            session_id=str(payload.get("session_id", "")).strip(),
            seq=max(0, _coerce_int(payload.get("seq"), 0)),
            role=_coerce_chat_role(payload.get("role", "user")),
            content="" if raw_content is None else str(raw_content),
            reasoning_content="" if raw_reasoning is None else str(raw_reasoning),
            reasoning_duration_ms=max(0, _coerce_int(payload.get("reasoning_duration_ms"), 0)),
            model=str(payload.get("model", "")).strip(),
            provider_id=str(payload.get("provider_id", "")).strip(),
            status=_coerce_message_status(payload.get("status", "completed")),
            finish_reason=str(payload.get("finish_reason", "")),
            error_message="" if raw_error is None else str(raw_error),
            prompt_tokens=_coerce_optional_int(payload.get("prompt_tokens")),
            completion_tokens=_coerce_optional_int(payload.get("completion_tokens")),
            total_tokens=_coerce_optional_int(payload.get("total_tokens")),
            latency_ms=max(0, _coerce_int(payload.get("latency_ms"), 0)),
            created_at=str(payload.get("created_at", "")),
            updated_at=str(payload.get("updated_at", "")),
        )


@dataclass(frozen=True, slots=True)
class ChatSearchHit:
    """Single full-text search hit returned by `chat_messages_fts` across saved sessions."""

    session_id: str
    session_title: str
    message_id: str
    seq: int
    role: LlmChatRole
    snippet: str
    created_at: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "session_title": self.session_title,
            "message_id": self.message_id,
            "seq": self.seq,
            "role": self.role,
            "snippet": self.snippet,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> ChatSearchHit:
        return cls(
            session_id=str(payload.get("session_id", "")).strip(),
            session_title=str(payload.get("session_title", "")),
            message_id=str(payload.get("message_id", "")).strip(),
            seq=max(0, _coerce_int(payload.get("seq"), 0)),
            role=_coerce_chat_role(payload.get("role", "user")),
            snippet=str(payload.get("snippet", "")),
            created_at=str(payload.get("created_at", "")),
        )


__all__ = [
    "ChatGenerationParams",
    "ChatMessage",
    "ChatMessageStatus",
    "ChatSearchHit",
    "ChatSession",
    "VALID_CHAT_MESSAGE_STATUSES",
]
