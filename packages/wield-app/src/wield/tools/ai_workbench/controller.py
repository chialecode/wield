"""Headless pure-Python controller for Wield's Native LLM Chat Workbench (`ai_workbench`).

Design invariants:
- 100% pure Python (ZERO `PySide6`, ZERO `wield.gateway`, ZERO cross-tool imports) so every
  streaming, stop, regenerate, edit-resend, privacy-lock, and teardown path runs cleanly
  on headless Linux CI without Qt/EGL.
- Defines the `LlmStreamingClient` Protocol compatible with L1 `/internal/llm/{models,chat,chat/stream}`
  and includes a loopback-only `HttpLlmStreamingClient` (`trust_env=False`, `follow_redirects=False`).
- Enforces Global Offline Privacy Lock fail-closed BEFORE any client call (0 bytes out for
  non-loopback providers while allowing local loopback `127.0.0.1`/`localhost` services).
- Clean teardown (`close()`) sets cancellation flags and closes any owned HTTP client BEFORE
  joining worker threads so blocked streams abort immediately and teardown never stalls.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
import contextlib
from dataclasses import dataclass, replace
import json
import logging
import re
import threading
import time
from typing import Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx

from wield.core.chat_store import ChatStore
from wield.core.config import ConfigManager, LlmProviderEntry, WieldConfig
from wield.core.paths import WieldPaths
from wield.sdk.chat_types import (
    ChatGenerationParams,
    ChatMessage,
    ChatMessageStatus,
    ChatSearchHit,
    ChatSession,
)
from wield.sdk.gateway_types import (
    DEFAULT_GATEWAY_HOST,
    DEFAULT_GATEWAY_PORT,
    GATEWAY_LLM_CHAT_PATH,
    GATEWAY_LLM_CHAT_STREAM_PATH,
    GATEWAY_LLM_MODELS_PATH,
    GatewayDiscovery,
)
from wield.sdk.llm_types import (
    LlmChatMessage,
    LlmChatRequest,
    LlmChatResponse,
    LlmModelsRequest,
    LlmModelsResponse,
    LlmProviderKind,
    LlmStreamDelta,
    is_loopback_host,
    strip_url_sensitive_parts,
)
from wield.sdk.vault_types import redact_secrets_in_text
from wield.ui_kit.markdown.splitter import StreamingThinkTagExtractor

LOGGER = logging.getLogger("wield.tools.ai_workbench.controller")

MODULE_ID = "ai_workbench"
MODULE_TITLE = "大模型工作台"
MODULE_ICON = "ai_workbench"

OFFLINE_PRIVACY_ERROR_CODE = "offline_privacy_lock_active"

PRIVACY_LOCK_CHAT_BLOCKED_ZH = (
    "纯离线隐私锁已开启（offline_privacy_lock_active）：已 0 字节拦截发往外部服务的请求。"
    "请切换至本机回环（127.0.0.1）模型服务，或在底部状态栏关闭纯离线隐私锁。"
)
NO_PROVIDER_CONFIGURED_ZH = "尚未配置大模型服务，请先前往「设置 → 大模型服务」添加云端或本机兼容接口。"
NO_MODEL_SELECTED_ZH = "请先选择或输入一个模型名称后再发送消息。"

STARTER_PROMPTS: tuple[tuple[str, str], ...] = (
    ("Python 异步限流器", "请用 Python 3.12 标准库写一个基于令牌桶的异步限流器，并给出简短用法示例。"),
    ("注意力机制公式", "请用 LaTeX 公式写出 Scaled Dot-Product Attention，并直观解释缩放因子 $\\sqrt{d_k}$ 的作用。"),
    ("SQLite WAL 原理", "请用表格对比 SQLite WAL 模式与传统回滚日志在并发读写、崩溃恢复和锁竞争方面的差异。"),
    ("技术文档润色", "请帮我把下面这段更新说明润色得更简洁专业，保留关键技术指标：\n"),
)

_TITLE_PREFIX_RE = re.compile(r"^[#>*`\-\s]+")


@runtime_checkable
class LlmStreamingClient(Protocol):
    """Injectable LLM streaming client contract matching L1 `/internal/llm/{models,chat,chat/stream}`."""

    def list_models(self, request: LlmModelsRequest) -> LlmModelsResponse: ...

    def chat(self, request: LlmChatRequest) -> LlmChatResponse: ...

    def stream_chat(
        self,
        request: LlmChatRequest,
        *,
        cancel_event: threading.Event | None = None,
    ) -> Iterator[LlmStreamDelta]: ...

    def close(self) -> None: ...


class LlmClientError(RuntimeError):
    """Redacted error raised by `HttpLlmStreamingClient` on gateway or transport failures."""

    def __init__(self, detail: str, *, status_code: int = 0, error_code: str = "llm_client_error") -> None:
        self.status_code = int(status_code)
        self.error_code = str(error_code or "llm_client_error")
        self.detail = redact_secrets_in_text(str(detail or "").strip()) or self.error_code
        super().__init__(self.detail)

    @property
    def is_privacy_blocked(self) -> bool:
        return self.status_code == 403 and self.error_code == OFFLINE_PRIVACY_ERROR_CODE


def _discover_gateway_base_url(paths: WieldPaths | None) -> str:
    if paths is not None:
        disc_file = paths.run / "gateway.json"
        if disc_file.is_file():
            try:
                raw = json.loads(disc_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return GatewayDiscovery.from_dict(raw).base_url
            except (OSError, json.JSONDecodeError, ValueError):
                pass
    return f"http://{DEFAULT_GATEWAY_HOST}:{DEFAULT_GATEWAY_PORT}"


def _extract_http_error(resp: httpx.Response) -> tuple[str, str]:
    error_code = f"http_{resp.status_code}"
    detail = ""
    try:
        parsed = resp.json()
    except ValueError:
        parsed = None
    if isinstance(parsed, Mapping):
        raw_err = parsed.get("error")
        if isinstance(raw_err, Mapping):
            code = raw_err.get("code") or raw_err.get("type")
            if isinstance(code, str) and code.strip():
                error_code = code.strip()
            msg = raw_err.get("message")
            if isinstance(msg, str) and msg.strip():
                detail = msg.strip()
        elif isinstance(raw_err, str) and raw_err.strip():
            error_code = raw_err.strip()
        if not detail:
            raw_detail = parsed.get("detail") or parsed.get("message")
            if isinstance(raw_detail, str) and raw_detail.strip():
                detail = raw_detail.strip()
    if not detail:
        raw_text = resp.text.strip()
        detail = raw_text[:400] if raw_text else f"网关返回 HTTP {resp.status_code}"
    return error_code, redact_secrets_in_text(detail)


class HttpLlmStreamingClient:
    """Loopback-only `httpx` client (`trust_env=False`) calling L1 `/internal/llm/*` endpoints."""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        paths: WieldPaths | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout_sec: float = 120.0,
    ) -> None:
        self._lock = threading.RLock()
        self._base_url = (base_url or _discover_gateway_base_url(paths)).rstrip("/")
        self._transport = transport
        self._timeout_sec = max(1.0, float(timeout_sec))
        self._closed = False
        self._client = self._build_client()

    def _build_client(self) -> httpx.Client:
        return httpx.Client(
            base_url=self._base_url,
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
        cleaned = base_url.strip().rstrip("/")
        if not cleaned:
            return
        with self._lock:
            if cleaned == self._base_url:
                return
            old = self._client
            self._base_url = cleaned
            if not self._closed:
                self._client = self._build_client()
        with contextlib.suppress(Exception):
            old.close()

    def list_models(self, request: LlmModelsRequest) -> LlmModelsResponse:
        with self._lock:
            if self._closed:
                raise LlmClientError("LLM 客户端已关闭", error_code="client_closed")
            client = self._client
        try:
            resp = client.post(
                GATEWAY_LLM_MODELS_PATH,
                json=request.to_dict(),
                timeout=max(2.0, float(request.timeout_sec)),
            )
        except httpx.HTTPError as exc:
            raise LlmClientError(f"无法连接本地 AI 网关：{exc}", error_code="gateway_unreachable") from exc
        if resp.status_code >= 400:
            code, detail = _extract_http_error(resp)
            raise LlmClientError(detail, status_code=resp.status_code, error_code=code)
        try:
            data = resp.json()
        except ValueError as exc:
            raise LlmClientError("本地网关返回的模型列表 JSON 格式无效", error_code="invalid_json") from exc
        if not isinstance(data, Mapping):
            raise LlmClientError("本地网关返回的模型列表结构异常", error_code="invalid_response")
        return LlmModelsResponse.from_dict(data)

    def chat(self, request: LlmChatRequest) -> LlmChatResponse:
        with self._lock:
            if self._closed:
                raise LlmClientError("LLM 客户端已关闭", error_code="client_closed")
            client = self._client
        try:
            resp = client.post(
                GATEWAY_LLM_CHAT_PATH,
                json=request.to_dict(),
                timeout=max(5.0, float(request.timeout_sec)),
            )
        except httpx.HTTPError as exc:
            raise LlmClientError(f"无法连接本地 AI 网关：{exc}", error_code="gateway_unreachable") from exc
        if resp.status_code >= 400:
            code, detail = _extract_http_error(resp)
            raise LlmClientError(detail, status_code=resp.status_code, error_code=code)
        try:
            data = resp.json()
        except ValueError as exc:
            raise LlmClientError("本地网关返回的对话响应 JSON 格式无效", error_code="invalid_json") from exc
        if not isinstance(data, Mapping):
            raise LlmClientError("本地网关返回的对话响应结构异常", error_code="invalid_response")
        return LlmChatResponse.from_dict(data)

    def stream_chat(
        self,
        request: LlmChatRequest,
        *,
        cancel_event: threading.Event | None = None,
    ) -> Iterator[LlmStreamDelta]:
        with self._lock:
            if self._closed:
                raise LlmClientError("LLM 客户端已关闭", error_code="client_closed")
            client = self._client
        timeout = httpx.Timeout(
            connect=min(10.0, max(2.0, float(request.timeout_sec))),
            read=max(5.0, float(request.timeout_sec)),
            write=min(30.0, max(5.0, float(request.timeout_sec))),
            pool=5.0,
        )
        try:
            with client.stream(
                "POST",
                GATEWAY_LLM_CHAT_STREAM_PATH,
                json=request.to_dict(),
                headers={"Accept": "text/event-stream"},
                timeout=timeout,
            ) as resp:
                if resp.status_code >= 400:
                    resp.read()
                    code, detail = _extract_http_error(resp)
                    raise LlmClientError(detail, status_code=resp.status_code, error_code=code)

                for raw_line in resp.iter_lines():
                    if cancel_event is not None and cancel_event.is_set():
                        return
                    line = raw_line.strip()
                    if not line or line.startswith(":"):
                        continue
                    if not line.startswith("data:"):
                        continue
                    payload_text = line[5:].strip()
                    if not payload_text or payload_text == "[DONE]":
                        return
                    try:
                        parsed = json.loads(payload_text)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(parsed, Mapping):
                        continue
                    delta = LlmStreamDelta.from_dict(parsed)
                    yield delta
                    if delta.done or delta.error:
                        return
        except httpx.HTTPError as exc:
            if cancel_event is not None and cancel_event.is_set():
                return
            raise LlmClientError(f"流式请求中断：{exc}", error_code="stream_transport_error") from exc

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            client = self._client
        with contextlib.suppress(Exception):
            client.close()


def is_provider_loopback(base_url: str) -> bool:
    """Return True iff `base_url` points strictly to a local loopback host."""
    try:
        host = urlsplit(base_url).hostname
    except ValueError:
        return False
    return is_loopback_host(host)


def auto_title_from_prompt(text: str, *, max_chars: int = 32) -> str:
    """Derive a clean single-line session title from the first user prompt."""
    for raw_line in text.replace("\r\n", "\n").splitlines():
        cleaned = _TITLE_PREFIX_RE.sub("", raw_line).strip()
        cleaned = " ".join(cleaned.split())
        if not cleaned:
            continue
        if len(cleaned) <= max_chars:
            return cleaned
        return cleaned[: max(1, max_chars - 1)].rstrip() + "…"
    return "新对话"


@dataclass(frozen=True, slots=True)
class ProviderOption:
    """UI-facing summary of a configured LLM provider with loopback & privacy-lock status."""

    provider_id: str
    display_name: str
    kind: LlmProviderKind
    base_url: str
    sanitized_base_url: str
    default_model: str
    secret_id: str
    enabled: bool
    timeout_sec: float
    is_local_loopback: bool
    blocked_by_privacy_lock: bool


@dataclass(frozen=True, slots=True)
class StreamingTurnUpdate:
    """Thread-safe incremental snapshot emitted while an assistant turn is streaming."""

    session_id: str
    message_id: str
    seq: int
    content_delta: str = ""
    reasoning_delta: str = ""
    content: str = ""
    reasoning_content: str = ""
    reasoning_duration_ms: int = 0
    model: str = ""
    provider_id: str = ""
    status: ChatMessageStatus = "streaming"
    finish_reason: str = ""
    error_message: str = ""
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    latency_ms: int = 0
    done: bool = False


@dataclass(frozen=True, slots=True)
class AiWorkbenchListener:
    """Callback bundle registered on `AiWorkbenchController` (may be called from worker threads)."""

    on_sessions_changed: Callable[[], None] | None = None
    on_active_session_changed: Callable[[str | None], None] | None = None
    on_messages_changed: Callable[[str], None] | None = None
    on_stream_delta: Callable[[StreamingTurnUpdate], None] | None = None
    on_stream_finished: Callable[[ChatMessage], None] | None = None
    on_providers_changed: Callable[[], None] | None = None
    on_models_loaded: Callable[[str, tuple[str, ...], str], None] | None = None
    on_privacy_lock_changed: Callable[[bool], None] | None = None
    on_generating_changed: Callable[[bool], None] | None = None
    on_notice: Callable[[str], None] | None = None
    on_error: Callable[[str], None] | None = None


class AiWorkbenchController:
    """Pure-Python coordinator managing chat sessions, LLM providers, streaming turns, and params."""

    def __init__(
        self,
        paths: WieldPaths,
        config_manager: ConfigManager,
        chat_store: ChatStore,
        llm_client: LlmStreamingClient | None = None,
        *,
        config: WieldConfig | None = None,
        gateway_base_url: str = "",
    ) -> None:
        self._paths = paths
        self._config_manager = config_manager
        self._chat_store = chat_store
        self._lock = threading.RLock()
        self._listeners: list[AiWorkbenchListener] = []

        self._config: WieldConfig = config.model_copy(deep=True) if config is not None else config_manager.load()
        self._privacy_lock: bool = bool(self._config.privacy_lock)

        self._gateway_base_url: str = gateway_base_url.strip().rstrip("/") or _discover_gateway_base_url(paths)
        if llm_client is not None:
            self._llm_client: LlmStreamingClient = llm_client
            self._owns_client: bool = False
        else:
            self._llm_client = HttpLlmStreamingClient(self._gateway_base_url, paths=paths)
            self._owns_client = True

        self._models_cache: dict[str, tuple[str, ...]] = {}
        self._active_session_id: str | None = None
        self._selected_provider_id: str = ""
        self._selected_model: str = ""
        self._draft_params: ChatGenerationParams = self._default_params_from_config(self._config)
        self._last_error: str = ""

        self._generating: bool = False
        self._active_cancel_event: threading.Event | None = None
        self._gen_thread: threading.Thread | None = None
        self._model_threads: list[threading.Thread] = []
        self._model_cancel_event = threading.Event()
        self._closed: bool = False

        # Initialize default provider/model and restore most recent session if present.
        self._sync_default_provider_and_model()
        existing = self._chat_store.list_sessions(limit=1)
        if existing:
            self._activate_session_locked(existing[0])

    # ------------------------------------------------------------------
    # Listener Subscription & Safe Event Dispatch
    # ------------------------------------------------------------------

    def add_listener(self, listener: AiWorkbenchListener) -> Callable[[], None]:
        with self._lock:
            self._listeners.append(listener)

        def _unsubscribe() -> None:
            with self._lock:
                with contextlib.suppress(ValueError):
                    self._listeners.remove(listener)

        return _unsubscribe

    def _snapshot_listeners(self) -> tuple[AiWorkbenchListener, ...]:
        with self._lock:
            return tuple(self._listeners)

    def _emit_sessions_changed(self) -> None:
        for listener in self._snapshot_listeners():
            if listener.on_sessions_changed is not None:
                with contextlib.suppress(Exception):
                    listener.on_sessions_changed()

    def _emit_active_session_changed(self, session_id: str | None) -> None:
        for listener in self._snapshot_listeners():
            if listener.on_active_session_changed is not None:
                with contextlib.suppress(Exception):
                    listener.on_active_session_changed(session_id)

    def _emit_messages_changed(self, session_id: str) -> None:
        for listener in self._snapshot_listeners():
            if listener.on_messages_changed is not None:
                with contextlib.suppress(Exception):
                    listener.on_messages_changed(session_id)

    def _emit_stream_delta(self, update: StreamingTurnUpdate) -> None:
        for listener in self._snapshot_listeners():
            if listener.on_stream_delta is not None:
                with contextlib.suppress(Exception):
                    listener.on_stream_delta(update)

    def _emit_stream_finished(self, message: ChatMessage) -> None:
        for listener in self._snapshot_listeners():
            if listener.on_stream_finished is not None:
                with contextlib.suppress(Exception):
                    listener.on_stream_finished(message)

    def _emit_providers_changed(self) -> None:
        for listener in self._snapshot_listeners():
            if listener.on_providers_changed is not None:
                with contextlib.suppress(Exception):
                    listener.on_providers_changed()

    def _emit_models_loaded(self, provider_id: str, models: tuple[str, ...], error: str) -> None:
        for listener in self._snapshot_listeners():
            if listener.on_models_loaded is not None:
                with contextlib.suppress(Exception):
                    listener.on_models_loaded(provider_id, models, error)

    def _emit_privacy_lock_changed(self, enabled: bool) -> None:
        for listener in self._snapshot_listeners():
            if listener.on_privacy_lock_changed is not None:
                with contextlib.suppress(Exception):
                    listener.on_privacy_lock_changed(enabled)

    def _emit_generating_changed(self, generating: bool) -> None:
        for listener in self._snapshot_listeners():
            if listener.on_generating_changed is not None:
                with contextlib.suppress(Exception):
                    listener.on_generating_changed(generating)

    def _emit_notice(self, message: str) -> None:
        for listener in self._snapshot_listeners():
            if listener.on_notice is not None:
                with contextlib.suppress(Exception):
                    listener.on_notice(message)

    def _emit_error(self, message: str) -> None:
        cleaned = redact_secrets_in_text(message)
        with self._lock:
            self._last_error = cleaned
        for listener in self._snapshot_listeners():
            if listener.on_error is not None:
                with contextlib.suppress(Exception):
                    listener.on_error(cleaned)

    # ------------------------------------------------------------------
    # Properties & State Queries
    # ------------------------------------------------------------------

    @property
    def paths(self) -> WieldPaths:
        return self._paths

    @property
    def chat_store(self) -> ChatStore:
        return self._chat_store

    @property
    def config(self) -> WieldConfig:
        with self._lock:
            return self._config

    @property
    def privacy_lock(self) -> bool:
        with self._lock:
            return self._privacy_lock

    @property
    def is_generating(self) -> bool:
        with self._lock:
            return self._generating

    @property
    def is_closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def active_session_id(self) -> str | None:
        with self._lock:
            return self._active_session_id

    @property
    def last_error(self) -> str:
        with self._lock:
            return self._last_error

    @property
    def gateway_base_url(self) -> str:
        with self._lock:
            return self._gateway_base_url

    # ------------------------------------------------------------------
    # Configuration, Gateway Client & Provider/Model Selection
    # ------------------------------------------------------------------

    @staticmethod
    def _default_params_from_config(cfg: WieldConfig) -> ChatGenerationParams:
        return ChatGenerationParams(
            system_prompt=cfg.llm.chat_system_prompt,
            temperature=float(cfg.llm.chat_temperature),
            max_tokens=int(cfg.llm.chat_max_tokens),
            context_turns=int(cfg.llm.chat_context_turns),
            top_p=1.0,
            stream=True,
        )

    def _enabled_provider_entries_locked(self) -> list[LlmProviderEntry]:
        return [entry for entry in self._config.llm.providers if entry.enabled]

    def _find_provider_entry_locked(self, provider_id: str) -> LlmProviderEntry | None:
        pid = provider_id.strip()
        if not pid:
            return None
        for entry in self._config.llm.providers:
            if entry.provider_id == pid:
                return entry
        return None

    def _to_provider_option_locked(self, entry: LlmProviderEntry) -> ProviderOption:
        local = is_provider_loopback(entry.base_url)
        return ProviderOption(
            provider_id=entry.provider_id,
            display_name=entry.display_name,
            kind=entry.kind,
            base_url=entry.base_url,
            sanitized_base_url=strip_url_sensitive_parts(entry.base_url),
            default_model=entry.model,
            secret_id=entry.secret_id,
            enabled=bool(entry.enabled),
            timeout_sec=float(entry.timeout_sec),
            is_local_loopback=local,
            blocked_by_privacy_lock=self._privacy_lock and not local,
        )

    def _sync_default_provider_and_model(self) -> None:
        with self._lock:
            enabled = self._enabled_provider_entries_locked()
            if not enabled:
                self._selected_provider_id = ""
                self._selected_model = ""
                return

            enabled_map = {e.provider_id: e for e in enabled}
            chosen: LlmProviderEntry | None = None
            if self._selected_provider_id in enabled_map:
                chosen = enabled_map[self._selected_provider_id]
            elif self._config.llm.default_chat_provider_id in enabled_map:
                chosen = enabled_map[self._config.llm.default_chat_provider_id]
            else:
                if self._privacy_lock:
                    chosen = next((e for e in enabled if is_provider_loopback(e.base_url)), enabled[0])
                else:
                    chosen = enabled[0]

            self._selected_provider_id = chosen.provider_id
            if not self._selected_model:
                if (
                    chosen.provider_id == self._config.llm.default_chat_provider_id
                    and self._config.llm.default_chat_model.strip()
                ):
                    self._selected_model = self._config.llm.default_chat_model.strip()
                elif chosen.model.strip():
                    self._selected_model = chosen.model.strip()
                else:
                    cached = self._models_cache.get(chosen.provider_id, ())
                    self._selected_model = cached[0] if cached else ""

    def list_providers(self) -> list[ProviderOption]:
        """Return all enabled LLM providers with loopback and privacy-lock annotations."""
        with self._lock:
            return [self._to_provider_option_locked(entry) for entry in self._enabled_provider_entries_locked()]

    def active_provider(self) -> ProviderOption | None:
        """Return the currently selected `ProviderOption`, or `None` if no providers are configured."""
        with self._lock:
            entry = self._find_provider_entry_locked(self._selected_provider_id)
            if entry is None or not entry.enabled:
                return None
            return self._to_provider_option_locked(entry)

    def active_model(self) -> str:
        with self._lock:
            return self._selected_model

    def cached_models_for(self, provider_id: str) -> tuple[str, ...]:
        with self._lock:
            models = list(self._models_cache.get(provider_id.strip(), ()))
            entry = self._find_provider_entry_locked(provider_id)
            if entry is not None and entry.model and entry.model not in models:
                models.insert(0, entry.model)
            return tuple(models)

    def set_gateway_base_url(self, url: str) -> None:
        cleaned = url.strip().rstrip("/")
        if not cleaned:
            return
        with self._lock:
            self._gateway_base_url = cleaned
            if self._owns_client and isinstance(self._llm_client, HttpLlmStreamingClient):
                self._llm_client.set_base_url(cleaned)

    def set_llm_client(self, client: LlmStreamingClient | None) -> None:
        """Inject a shared streaming client (e.g. Track A's `core/llm_client.py`) or restore default."""
        old_owned: LlmStreamingClient | None = None
        with self._lock:
            if self._owns_client:
                old_owned = self._llm_client
            if client is not None:
                self._llm_client = client
                self._owns_client = False
            else:
                self._llm_client = HttpLlmStreamingClient(self._gateway_base_url, paths=self._paths)
                self._owns_client = True
        if old_owned is not None:
            with contextlib.suppress(Exception):
                old_owned.close()

    def set_privacy_lock(self, enabled: bool) -> None:
        changed = False
        with self._lock:
            flag = bool(enabled)
            if self._privacy_lock != flag:
                self._privacy_lock = flag
                changed = True
        if changed:
            self._emit_privacy_lock_changed(flag)
            self._emit_providers_changed()

    def refresh_providers(self, config: WieldConfig | None = None) -> None:
        """Reload `config.toml` (or apply `config`), updating providers, privacy lock, and defaults."""
        loaded = config.model_copy(deep=True) if config is not None else self._config_manager.load()
        privacy_changed = False
        with self._lock:
            self._config = loaded
            new_privacy = bool(loaded.privacy_lock)
            if new_privacy != self._privacy_lock:
                self._privacy_lock = new_privacy
                privacy_changed = True
            self._draft_params = self._default_params_from_config(loaded)
            self._sync_default_provider_and_model()
        if privacy_changed:
            self._emit_privacy_lock_changed(new_privacy)
        self._emit_providers_changed()

    def set_active_provider(self, provider_id: str, *, model: str | None = None) -> None:
        """Switch active provider (and optionally model) on the active session."""
        pid = provider_id.strip()
        session_id: str | None = None
        new_model = ""
        with self._lock:
            entry = self._find_provider_entry_locked(pid)
            if entry is None or not entry.enabled:
                return
            self._selected_provider_id = entry.provider_id
            if model is not None and model.strip():
                new_model = model.strip()
            else:
                cached = self._models_cache.get(entry.provider_id, ())
                if entry.model.strip():
                    new_model = entry.model.strip()
                elif cached:
                    new_model = cached[0]
                elif (
                    entry.provider_id == self._config.llm.default_chat_provider_id
                    and self._config.llm.default_chat_model.strip()
                ):
                    new_model = self._config.llm.default_chat_model.strip()
                else:
                    new_model = ""
            self._selected_model = new_model
            session_id = self._active_session_id

        if session_id:
            with contextlib.suppress(KeyError):
                self._chat_store.update_session_settings(session_id, provider_id=pid, model=new_model)
                self._emit_sessions_changed()
        self._emit_providers_changed()

    def set_active_model(self, model: str) -> None:
        """Switch active model name on the active session."""
        cleaned = model.strip()
        session_id: str | None = None
        with self._lock:
            if cleaned == self._selected_model:
                return
            self._selected_model = cleaned
            session_id = self._active_session_id
        if session_id:
            with contextlib.suppress(KeyError):
                self._chat_store.update_session_settings(session_id, model=cleaned)
                self._emit_sessions_changed()
        self._emit_providers_changed()

    def fetch_models_async(self, provider_id: str | None = None) -> bool:
        """Fetch available model IDs from `llm_client.list_models` in a background thread."""
        with self._lock:
            if self._closed:
                return False
            pid = (provider_id or self._selected_provider_id).strip()
            entry = self._find_provider_entry_locked(pid)
            if entry is None or not entry.enabled:
                return False
            is_local = is_provider_loopback(entry.base_url)
            privacy_blocked = self._privacy_lock and not is_local
            client = self._llm_client
            req = LlmModelsRequest(
                base_url=entry.base_url,
                kind=entry.kind,
                provider_id=entry.provider_id,
                secret_id=entry.secret_id,
                timeout_sec=min(20.0, float(entry.timeout_sec)),
            )

        if privacy_blocked:
            self._emit_models_loaded(pid, self.cached_models_for(pid), PRIVACY_LOCK_CHAT_BLOCKED_ZH)
            return False

        def _worker() -> None:
            try:
                resp = client.list_models(req)
                if self._closed or self._model_cancel_event.is_set():
                    return
                deduped: list[str] = []
                seen: set[str] = set()
                for m in resp.models:
                    name = m.strip()
                    if name and name not in seen:
                        seen.add(name)
                        deduped.append(name)
                if entry.model and entry.model not in seen:
                    deduped.insert(0, entry.model)
                models_tuple = tuple(deduped)
                with self._lock:
                    self._models_cache[pid] = models_tuple
                    if self._selected_provider_id == pid and not self._selected_model and models_tuple:
                        self._selected_model = models_tuple[0]
                self._emit_models_loaded(pid, models_tuple, "")
            except Exception as exc:  # noqa: BLE001
                if self._closed or self._model_cancel_event.is_set():
                    return
                err_msg = (
                    PRIVACY_LOCK_CHAT_BLOCKED_ZH if _is_privacy_exception(exc) else redact_secrets_in_text(str(exc))
                )
                self._emit_models_loaded(pid, self.cached_models_for(pid), err_msg)

        thread = threading.Thread(target=_worker, name=f"wield-llm-models-{pid}", daemon=True)
        with self._lock:
            self._model_threads = [t for t in self._model_threads if t.is_alive()]
            self._model_threads.append(thread)
        thread.start()
        return True

    # ------------------------------------------------------------------
    # Session Management
    # ------------------------------------------------------------------

    def _activate_session_locked(self, session: ChatSession) -> None:
        self._active_session_id = session.session_id
        enabled_ids = {e.provider_id for e in self._enabled_provider_entries_locked()}
        if session.provider_id and session.provider_id in enabled_ids:
            self._selected_provider_id = session.provider_id
        if session.model:
            self._selected_model = session.model
        else:
            self._selected_model = ""
            self._sync_default_provider_and_model()

    def list_sessions(
        self,
        query: str = "",
        *,
        include_archived: bool = False,
        limit: int = 200,
    ) -> list[ChatSession]:
        return self._chat_store.list_sessions(query=query, include_archived=include_archived, limit=limit)

    def search_messages(self, query: str, *, limit: int = 50) -> list[ChatSearchHit]:
        return self._chat_store.search_messages(query, limit=limit)

    def active_session(self) -> ChatSession | None:
        with self._lock:
            sid = self._active_session_id
        if not sid:
            return None
        return self._chat_store.get_session(sid)

    def list_messages(self, session_id: str | None = None) -> list[ChatMessage]:
        sid = session_id if session_id is not None else self.active_session_id
        if not sid:
            return []
        return self._chat_store.list_messages(sid)

    def create_session(
        self,
        title: str = "",
        *,
        provider_id: str | None = None,
        model: str | None = None,
        system_prompt: str | None = None,
        params: ChatGenerationParams | None = None,
    ) -> ChatSession:
        with self._lock:
            eff_provider = (provider_id if provider_id is not None else self._selected_provider_id).strip()
            eff_model = (model if model is not None else self._selected_model).strip()
            base_params = params if params is not None else self._default_params_from_config(self._config)
            eff_sys = system_prompt if system_prompt is not None else base_params.system_prompt
            if base_params.system_prompt != eff_sys:
                base_params = replace(base_params, system_prompt=eff_sys)

        session = self._chat_store.create_session(
            title=title.strip() or "新对话",
            provider_id=eff_provider,
            model=eff_model,
            system_prompt=eff_sys,
            params=base_params,
        )
        with self._lock:
            self._activate_session_locked(session)
        self._emit_sessions_changed()
        self._emit_active_session_changed(session.session_id)
        self._emit_providers_changed()
        return session

    def select_session(self, session_id: str | None) -> ChatSession | None:
        if session_id is None or not session_id.strip():
            with self._lock:
                self._active_session_id = None
            self._emit_active_session_changed(None)
            return None

        session = self._chat_store.get_session(session_id)
        if session is None:
            return None
        with self._lock:
            self._activate_session_locked(session)
        self._emit_active_session_changed(session.session_id)
        self._emit_providers_changed()
        return session

    def rename_session(self, session_id: str, title: str) -> ChatSession:
        updated = self._chat_store.rename_session(session_id, title)
        self._emit_sessions_changed()
        return updated

    def set_session_pinned(self, session_id: str, pinned: bool) -> ChatSession:
        updated = self._chat_store.set_session_pinned(session_id, pinned)
        self._emit_sessions_changed()
        return updated

    def delete_session(self, session_id: str) -> bool:
        sid = session_id.strip()
        if not sid:
            return False
        if self.active_session_id == sid and self.is_generating:
            self.stop_generation()
        deleted = self._chat_store.delete_session(sid)
        if not deleted:
            return False

        next_active: str | None = None
        if self.active_session_id == sid:
            remaining = self._chat_store.list_sessions(limit=1)
            with self._lock:
                if remaining:
                    self._activate_session_locked(remaining[0])
                    next_active = remaining[0].session_id
                else:
                    self._active_session_id = None
                    next_active = None
            self._emit_active_session_changed(next_active)
            self._emit_providers_changed()
        self._emit_sessions_changed()
        return True

    def delete_message(self, message_id: str) -> bool:
        if self.is_generating:
            return False
        msg = self._chat_store.get_message(message_id)
        if msg is None:
            return False
        deleted = self._chat_store.delete_message(message_id)
        if deleted:
            self._emit_messages_changed(msg.session_id)
            self._emit_sessions_changed()
        return deleted

    # ------------------------------------------------------------------
    # Generation Parameters
    # ------------------------------------------------------------------

    def get_session_params(self, session_id: str | None = None) -> ChatGenerationParams:
        sid = session_id if session_id is not None else self.active_session_id
        if sid:
            sess = self._chat_store.get_session(sid)
            if sess is not None:
                return sess.params
        with self._lock:
            return self._draft_params

    def update_session_params(
        self,
        params: ChatGenerationParams,
        *,
        session_id: str | None = None,
    ) -> ChatSession | None:
        with self._lock:
            self._draft_params = params
            sid = session_id if session_id is not None else self._active_session_id
        if not sid:
            return None
        updated = self._chat_store.update_session_settings(
            sid,
            system_prompt=params.system_prompt,
            params=params,
        )
        self._emit_sessions_changed()
        return updated

    def reset_session_params(self, *, session_id: str | None = None) -> ChatSession | None:
        with self._lock:
            defaults = self._default_params_from_config(self._config)
        return self.update_session_params(defaults, session_id=session_id)

    # ------------------------------------------------------------------
    # Streaming Turn Lifecycle (Send / Stop / Regenerate / Edit-Resend)
    # ------------------------------------------------------------------

    def _validate_ready_for_generation(self) -> tuple[LlmProviderEntry, str] | None:
        with self._lock:
            if self._closed:
                return None
            if self._generating:
                self._emit_error("当前正在生成回复，请等待完成或先点击停止。")
                return None
            entry = self._find_provider_entry_locked(self._selected_provider_id)
            if entry is None or not entry.enabled:
                self._sync_default_provider_and_model()
                entry = self._find_provider_entry_locked(self._selected_provider_id)
            if entry is None or not entry.enabled:
                self._emit_error(NO_PROVIDER_CONFIGURED_ZH)
                return None
            if self._privacy_lock and not is_provider_loopback(entry.base_url):
                self._emit_error(PRIVACY_LOCK_CHAT_BLOCKED_ZH)
                return None
            model = self._selected_model.strip() or entry.model.strip()
            if not model:
                self._emit_error(NO_MODEL_SELECTED_ZH)
                return None
            return entry, model

    def _build_wire_messages(
        self,
        session: ChatSession,
        history: list[ChatMessage],
    ) -> tuple[LlmChatMessage, ...]:
        params = session.params
        wire: list[LlmChatMessage] = []
        sys_prompt = (session.system_prompt or params.system_prompt).strip()
        if sys_prompt:
            wire.append(LlmChatMessage(role="system", content=sys_prompt))

        usable = [
            msg
            for msg in history
            if msg.role in ("user", "assistant")
            and msg.status != "error"
            and (msg.content.strip() or msg.role == "user")
        ]
        if params.context_turns > 0:
            max_msgs = params.context_turns * 2 + 1
            if len(usable) > max_msgs:
                usable = usable[-max_msgs:]

        for msg in usable:
            wire.append(msg.to_llm_message())
        return tuple(wire)

    def send_message(self, text: str, *, session_id: str | None = None) -> ChatMessage | None:
        """Append a user prompt and launch background streaming assistant generation."""
        cleaned = text.strip()
        if not cleaned:
            return None

        ready = self._validate_ready_for_generation()
        if ready is None:
            return None
        provider, model = ready

        sid = session_id if session_id is not None else self.active_session_id
        session = self._chat_store.get_session(sid) if sid else None
        if session is None:
            session = self.create_session(
                title=auto_title_from_prompt(cleaned),
                provider_id=provider.provider_id,
                model=model,
                params=self.get_session_params(None),
            )
        else:
            if not session.title.strip() or session.title.strip() == "新对话":
                session = self._chat_store.rename_session(session.session_id, auto_title_from_prompt(cleaned))
            if session.provider_id != provider.provider_id or session.model != model:
                session = self._chat_store.update_session_settings(
                    session.session_id,
                    provider_id=provider.provider_id,
                    model=model,
                )

        self._chat_store.append_message(
            session.session_id,
            "user",
            cleaned,
            model=model,
            provider_id=provider.provider_id,
            status="completed",
        )
        return self._start_assistant_turn(session, provider, model)

    def regenerate_last(self, session_id: str | None = None) -> ChatMessage | None:
        """Discard replies after the last user message and regenerate cleanly."""
        ready = self._validate_ready_for_generation()
        if ready is None:
            return None
        provider, model = ready

        sid = session_id if session_id is not None else self.active_session_id
        if not sid:
            return None
        session = self._chat_store.get_session(sid)
        if session is None:
            return None
        messages = self._chat_store.list_messages(sid)
        last_user = next((m for m in reversed(messages) if m.role == "user"), None)
        if last_user is None:
            return None

        self._chat_store.delete_messages_from_seq(sid, last_user.seq + 1)
        if session.provider_id != provider.provider_id or session.model != model:
            session = self._chat_store.update_session_settings(sid, provider_id=provider.provider_id, model=model)
        return self._start_assistant_turn(session, provider, model)

    def edit_and_resend(
        self,
        message_seq: int,
        new_text: str,
        *,
        session_id: str | None = None,
    ) -> ChatMessage | None:
        """Truncate messages from `message_seq` onward and resend `new_text` as a fresh turn."""
        cleaned = new_text.strip()
        if not cleaned:
            return None
        ready = self._validate_ready_for_generation()
        if ready is None:
            return None
        provider, model = ready

        sid = session_id if session_id is not None else self.active_session_id
        if not sid:
            return None
        session = self._chat_store.get_session(sid)
        if session is None:
            return None

        self._chat_store.delete_messages_from_seq(sid, int(message_seq))
        remaining = self._chat_store.list_messages(sid)
        if not remaining:
            session = self._chat_store.rename_session(sid, auto_title_from_prompt(cleaned))
        if session.provider_id != provider.provider_id or session.model != model:
            session = self._chat_store.update_session_settings(sid, provider_id=provider.provider_id, model=model)

        self._chat_store.append_message(
            sid,
            "user",
            cleaned,
            model=model,
            provider_id=provider.provider_id,
            status="completed",
        )
        return self._start_assistant_turn(session, provider, model)

    def _start_assistant_turn(
        self,
        session: ChatSession,
        provider: LlmProviderEntry,
        model: str,
    ) -> ChatMessage:
        history = self._chat_store.list_messages(session.session_id)
        wire_messages = self._build_wire_messages(session, history)
        params = session.params
        req = LlmChatRequest(
            base_url=provider.base_url,
            model=model,
            messages=wire_messages,
            provider_id=provider.provider_id,
            kind=provider.kind,
            secret_id=provider.secret_id,
            temperature=float(params.temperature),
            max_tokens=int(params.max_tokens) if params.max_tokens > 0 else None,
            timeout_sec=float(provider.timeout_sec),
        )

        placeholder = self._chat_store.append_message(
            session.session_id,
            "assistant",
            "",
            model=model,
            provider_id=provider.provider_id,
            status="streaming",
        )

        cancel_event = threading.Event()
        with self._lock:
            self._generating = True
            self._active_cancel_event = cancel_event
            client = self._llm_client
            use_stream = bool(params.stream)

        self._emit_messages_changed(session.session_id)
        self._emit_sessions_changed()
        self._emit_generating_changed(True)

        def _worker() -> None:
            t_start = time.perf_counter()
            think_extractor = StreamingThinkTagExtractor()
            content_buf: list[str] = []
            reasoning_buf: list[str] = []
            reasoning_started_s: float | None = None
            reasoning_ended_s: float | None = None

            final_model = model
            final_provider = provider.provider_id
            finish_reason = ""
            error_message = ""
            prompt_tokens: int | None = None
            completion_tokens: int | None = None
            total_tokens: int | None = None
            latency_ms = 0
            status: ChatMessageStatus = "completed"

            def _current_reasoning_ms() -> int:
                if reasoning_started_s is None:
                    return 0
                end_t = reasoning_ended_s if reasoning_ended_s is not None else time.perf_counter()
                return max(0, int((end_t - reasoning_started_s) * 1000.0))

            try:
                if use_stream:
                    for delta in client.stream_chat(req, cancel_event=cancel_event):
                        if cancel_event.is_set() or self._closed:
                            status = "stopped"
                            finish_reason = "stopped"
                            break

                        if delta.model:
                            final_model = delta.model
                        if delta.provider_id:
                            final_provider = delta.provider_id
                        if delta.finish_reason:
                            finish_reason = delta.finish_reason
                        if delta.prompt_tokens is not None:
                            prompt_tokens = delta.prompt_tokens
                        if delta.completion_tokens is not None:
                            completion_tokens = delta.completion_tokens
                        if delta.total_tokens is not None:
                            total_tokens = delta.total_tokens
                        if delta.latency_ms > 0:
                            latency_ms = delta.latency_ms

                        if delta.error:
                            status = "error"
                            if delta.error_code == OFFLINE_PRIVACY_ERROR_CODE:
                                error_message = PRIVACY_LOCK_CHAT_BLOCKED_ZH
                            else:
                                error_message = redact_secrets_in_text(delta.error)
                            break

                        ext_content, ext_think = think_extractor.feed(delta.content_delta)
                        r_delta = (delta.reasoning_delta or "") + ext_think
                        c_delta = ext_content

                        if r_delta:
                            if reasoning_started_s is None:
                                reasoning_started_s = time.perf_counter()
                            reasoning_buf.append(r_delta)
                        if c_delta:
                            if reasoning_started_s is not None and reasoning_ended_s is None and c_delta.strip():
                                reasoning_ended_s = time.perf_counter()
                            content_buf.append(c_delta)

                        if c_delta or r_delta:
                            self._emit_stream_delta(
                                StreamingTurnUpdate(
                                    session_id=session.session_id,
                                    message_id=placeholder.message_id,
                                    seq=placeholder.seq,
                                    content_delta=c_delta,
                                    reasoning_delta=r_delta,
                                    content="".join(content_buf),
                                    reasoning_content="".join(reasoning_buf),
                                    reasoning_duration_ms=_current_reasoning_ms(),
                                    model=final_model,
                                    provider_id=final_provider,
                                    status="streaming",
                                    done=False,
                                )
                            )

                        if delta.done:
                            break

                    rem_c, rem_r = think_extractor.finish()
                    if rem_r:
                        if reasoning_started_s is None:
                            reasoning_started_s = time.perf_counter()
                        reasoning_buf.append(rem_r)
                    if rem_c:
                        content_buf.append(rem_c)
                    if cancel_event.is_set() and status == "completed":
                        status = "stopped"
                        finish_reason = "stopped"
                else:
                    resp = client.chat(req)
                    if cancel_event.is_set() or self._closed:
                        status = "stopped"
                        finish_reason = "stopped"
                    else:
                        ext_c1, ext_r1 = think_extractor.feed(resp.content)
                        ext_c2, ext_r2 = think_extractor.finish()
                        combined_reasoning = (resp.reasoning_content or "") + ext_r1 + ext_r2
                        combined_content = ext_c1 + ext_c2
                        if combined_reasoning:
                            reasoning_buf.append(combined_reasoning)
                        if combined_content:
                            content_buf.append(combined_content)
                        if resp.model:
                            final_model = resp.model
                        if resp.provider_id:
                            final_provider = resp.provider_id
                        finish_reason = resp.finish_reason or "stop"
                        prompt_tokens = resp.prompt_tokens
                        completion_tokens = resp.completion_tokens
                        total_tokens = resp.total_tokens
                        latency_ms = resp.latency_ms
            except Exception as exc:  # noqa: BLE001
                if cancel_event.is_set() or self._closed:
                    status = "stopped"
                    finish_reason = "stopped"
                else:
                    status = "error"
                    if _is_privacy_exception(exc):
                        error_message = PRIVACY_LOCK_CHAT_BLOCKED_ZH
                    else:
                        error_message = redact_secrets_in_text(str(exc)) or f"{type(exc).__name__}"

            if reasoning_started_s is not None and reasoning_ended_s is None:
                reasoning_ended_s = time.perf_counter()
            if latency_ms <= 0:
                latency_ms = max(1, int((time.perf_counter() - t_start) * 1000.0))

            final_content = "".join(content_buf)
            final_reasoning = "".join(reasoning_buf).strip()
            final_reasoning_ms = _current_reasoning_ms()

            saved = placeholder
            if not self._chat_store.is_closed:
                with contextlib.suppress(KeyError, Exception):
                    saved = self._chat_store.update_message(
                        placeholder.message_id,
                        content=final_content,
                        reasoning_content=final_reasoning,
                        reasoning_duration_ms=final_reasoning_ms,
                        model=final_model,
                        provider_id=final_provider,
                        status=status,
                        finish_reason=finish_reason,
                        error_message=error_message,
                        prompt_tokens=prompt_tokens,
                        completion_tokens=completion_tokens,
                        total_tokens=total_tokens,
                        latency_ms=latency_ms,
                    )

            with self._lock:
                self._generating = False
                if self._active_cancel_event is cancel_event:
                    self._active_cancel_event = None

            self._emit_stream_delta(
                StreamingTurnUpdate(
                    session_id=session.session_id,
                    message_id=saved.message_id,
                    seq=saved.seq,
                    content=saved.content,
                    reasoning_content=saved.reasoning_content,
                    reasoning_duration_ms=saved.reasoning_duration_ms,
                    model=saved.model,
                    provider_id=saved.provider_id,
                    status=saved.status,
                    finish_reason=saved.finish_reason,
                    error_message=saved.error_message,
                    prompt_tokens=saved.prompt_tokens,
                    completion_tokens=saved.completion_tokens,
                    total_tokens=saved.total_tokens,
                    latency_ms=saved.latency_ms,
                    done=True,
                )
            )
            self._emit_stream_finished(saved)
            self._emit_messages_changed(session.session_id)
            self._emit_sessions_changed()
            self._emit_generating_changed(False)
            if error_message:
                self._emit_error(error_message)

        thread = threading.Thread(
            target=_worker,
            name=f"wield-chat-gen-{placeholder.message_id}",
            daemon=True,
        )
        with self._lock:
            self._gen_thread = thread
        thread.start()
        return placeholder

    def stop_generation(self) -> bool:
        """Signal the active streaming turn to stop immediately."""
        with self._lock:
            cancel_ev = self._active_cancel_event
            was_generating = self._generating
        if cancel_ev is not None:
            cancel_ev.set()
        return was_generating

    def wait_for_idle(self, timeout: float = 5.0) -> bool:
        """Wait for active generation and model-discovery worker threads to finish."""
        deadline = time.monotonic() + max(0.05, float(timeout))
        while True:
            with self._lock:
                threads = [t for t in (self._gen_thread, *self._model_threads) if t is not None and t.is_alive()]
            if not threads:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            threads[0].join(timeout=min(0.1, remaining))

    def close(self) -> None:
        """Cancel active streams, close owned client BEFORE joining worker threads (never stalls)."""
        owned_client: LlmStreamingClient | None = None
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._model_cancel_event.set()
            if self._active_cancel_event is not None:
                self._active_cancel_event.set()
            if self._owns_client:
                owned_client = self._llm_client

        # Crucial teardown order: close owned HTTP client BEFORE joining worker threads so
        # any blocking socket read unblocks immediately instead of stalling shutdown.
        if owned_client is not None:
            with contextlib.suppress(Exception):
                owned_client.close()

        self.wait_for_idle(timeout=3.0)


def _is_privacy_exception(exc: BaseException) -> bool:
    if isinstance(exc, LlmClientError) and exc.is_privacy_blocked:
        return True
    err_code = getattr(exc, "error_code", "")
    if err_code == OFFLINE_PRIVACY_ERROR_CODE:
        return True
    return OFFLINE_PRIVACY_ERROR_CODE in str(exc)


__all__ = [
    "AiWorkbenchController",
    "AiWorkbenchListener",
    "HttpLlmStreamingClient",
    "LlmClientError",
    "LlmStreamingClient",
    "MODULE_ICON",
    "MODULE_ID",
    "MODULE_TITLE",
    "NO_MODEL_SELECTED_ZH",
    "NO_PROVIDER_CONFIGURED_ZH",
    "OFFLINE_PRIVACY_ERROR_CODE",
    "PRIVACY_LOCK_CHAT_BLOCKED_ZH",
    "ProviderOption",
    "STARTER_PROMPTS",
    "StreamingTurnUpdate",
    "auto_title_from_prompt",
    "is_provider_loopback",
]
