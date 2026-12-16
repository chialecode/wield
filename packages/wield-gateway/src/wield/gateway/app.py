"""Headless FastAPI factory for the L1 Wield local AI gateway control plane.

Architecture hard rules:
- Zero GUI imports (`PySide6`, `PyQt6`, `shiboken6`, `tkinter`, etc.).
- Zero CUDA / local AI runtime imports (`torch`, `onnxruntime`, `sherpa_onnx`, etc.).
- All loopback HTTP clients enforce `trust_env=False` and `OfflineGuardedTransport`.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from wield.gateway.asr_service import (
    AsrService,
    AsrWorkerRunner,
    SubprocessAsrWorkerRunner,
    normalize_asr_prompt,
)
from wield.gateway.config import (
    OFFLINE_PRIVACY_ERROR_CODE,
    GatewayConfig,
    OfflinePrivacyBlockedError,
    PrivacyLockController,
    RuntimeConfigOverrides,
    create_guarded_async_client,
    read_runtime_config_overrides,
)
from wield.gateway.env_manager import ComponentEnvManager
from wield.gateway.events_sse import GatewayEventBus, format_sse_comment, format_sse_event
from wield.gateway.llm_service import LlmGatewayService, LlmServiceError
from wield.gateway.openai_compat import create_openai_compat_router
from wield.gateway.telemetry import HardwareTelemetryProvider, TelemetryBackend, utc_now_iso
from wield.gateway.vault import VaultSecretReader
from wield.gateway.vram_arbitrator import PerSlotJobManager, VramArbitrator
from wield.sdk.events import (
    GatewayEventKind,
    PrivacyLockChangedEvent,
    SlotStateChangedEvent,
    VramTelemetryEvent,
)
from wield.sdk.gateway_types import (
    GATEWAY_ASR_JOBS_PATH,
    GATEWAY_EVENTS_PATH,
    GATEWAY_HEALTH_PATH,
    GATEWAY_LLM_CHAT_PATH,
    GATEWAY_LLM_CHAT_STREAM_PATH,
    GATEWAY_LLM_EMBEDDINGS_PATH,
    GATEWAY_LLM_MODELS_PATH,
    GATEWAY_LLM_TEST_PATH,
    GATEWAY_PRIVACY_LOCK_PATH,
    GATEWAY_VRAM_PANIC_FREE_PATH,
    GATEWAY_VRAM_STATUS_PATH,
    GatewayHealth,
    HealthStatus,
)
from wield.sdk.llm_types import (
    DEFAULT_LLM_PROVIDER_TIMEOUT_SEC,
    DEFAULT_LLM_TEST_TIMEOUT_SEC,
    LlmChatMessage,
    LlmChatRequest,
    LlmChatRole,
    LlmEmbeddingRequest,
    LlmModelsRequest,
    LlmProviderKind,
    LlmTestRequest,
    validate_llm_base_url,
)
from wield.sdk.media_types import AsrEngineKind, AsrJobRequest


class GatewayHealthResponse(BaseModel):
    """HTTP response schema for `GET /healthz`, aligned with `wield.sdk.GatewayHealth`."""

    model_config = ConfigDict(frozen=True)

    status: HealthStatus
    version: str
    channel: str
    privacy_lock: bool
    pid: int
    instance_id: str = ""


class PrivacyLockUpdateRequest(BaseModel):
    """HTTP request schema for `POST /internal/privacy-lock`."""

    model_config = ConfigDict(frozen=True)

    enabled: bool
    reason: str = ""


class ShutdownRequest(BaseModel):
    """HTTP request schema for `POST /internal/shutdown`."""

    model_config = ConfigDict(frozen=True)

    instance_id: str = ""
    reason: str = ""


class AsrJobCreateRequest(BaseModel):
    """HTTP request schema for `POST /internal/asr/jobs`."""

    model_config = ConfigDict(frozen=True)

    job_id: str = ""
    media_path: str = Field(min_length=1)
    language: str = "zh"
    engine: AsrEngineKind = AsrEngineKind.SENSEVOICE
    model_id: str = ""
    vad_enabled: bool = True
    use_forced_aligner: bool = True
    aligner_model_id: str = ""
    prompt: str = ""
    media_key: str = ""

    @field_validator("prompt", mode="before")
    @classmethod
    def _normalize_prompt(cls, value: object) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError("prompt must be a string")
        return normalize_asr_prompt(value)


class LlmChatMessageModel(BaseModel):
    """HTTP schema for a single LLM chat message."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role: LlmChatRole
    content: str


class LlmChatHttpRequest(BaseModel):
    """HTTP request schema for `POST /internal/llm/chat` (strictly forbids plaintext API keys)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider_id: str = ""
    kind: LlmProviderKind = "openai_compat"
    base_url: str = Field(min_length=1)
    model: str = Field(min_length=1)
    messages: list[LlmChatMessageModel] = Field(min_length=1)
    secret_id: str = ""
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=1)
    timeout_sec: float = Field(default=DEFAULT_LLM_PROVIDER_TIMEOUT_SEC, ge=1.0, le=600.0)
    response_format_json: bool = False

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, value: str) -> str:
        return validate_llm_base_url(value)


class LlmTestHttpRequest(BaseModel):
    """HTTP request schema for `POST /internal/llm/test`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider_id: str = ""
    kind: LlmProviderKind = "openai_compat"
    base_url: str = Field(min_length=1)
    model: str = ""
    secret_id: str = ""
    api_key_override: str = ""
    timeout_sec: float = Field(default=DEFAULT_LLM_TEST_TIMEOUT_SEC, ge=1.0, le=120.0)

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, value: str) -> str:
        return validate_llm_base_url(value)


class LlmModelsHttpRequest(BaseModel):
    """HTTP request schema for `POST /internal/llm/models`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider_id: str = ""
    kind: LlmProviderKind = "openai_compat"
    base_url: str = Field(min_length=1)
    secret_id: str = ""
    api_key_override: str = ""
    timeout_sec: float = Field(default=DEFAULT_LLM_TEST_TIMEOUT_SEC, ge=1.0, le=120.0)

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, value: str) -> str:
        return validate_llm_base_url(value)


class LlmEmbeddingHttpRequest(BaseModel):
    """HTTP request schema for `POST /internal/llm/embeddings` (strictly forbids plaintext API keys)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider_id: str = ""
    kind: LlmProviderKind = "openai_compat"
    base_url: str = Field(min_length=1)
    model: str = Field(min_length=1)
    inputs: list[str] = Field(min_length=1)
    secret_id: str = ""
    dimensions: int | None = Field(default=None, ge=1)
    timeout_sec: float = Field(default=DEFAULT_LLM_PROVIDER_TIMEOUT_SEC, ge=1.0, le=600.0)

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, value: str) -> str:
        return validate_llm_base_url(value)


def _parse_last_event_id(header_val: str | None, query_val: int | None) -> int | None:
    if query_val is not None:
        return query_val
    if header_val is None or not header_val.strip():
        return None
    try:
        return int(header_val.strip())
    except ValueError:
        return None


def _default_envs_dir(cfg: GatewayConfig) -> Path:
    if cfg.envs_dir is not None:
        return cfg.envs_dir
    if cfg.data_dir is not None:
        return cfg.data_dir / "envs"
    return Path(".local") / cfg.channel / "envs"


def _default_secrets_dir(cfg: GatewayConfig) -> Path:
    if cfg.secrets_dir is not None:
        return cfg.secrets_dir
    if cfg.data_dir is not None:
        return cfg.data_dir / "secrets"
    return Path(".local") / cfg.channel / "secrets"


def create_gateway_app(
    config: GatewayConfig | None = None,
    *,
    telemetry_provider: TelemetryBackend | None = None,
    vram_arbitrator: VramArbitrator | None = None,
    env_manager: ComponentEnvManager | None = None,
    asr_worker_runner: AsrWorkerRunner | None = None,
    event_bus: GatewayEventBus | None = None,
    vault_reader: VaultSecretReader | None = None,
    llm_service: LlmGatewayService | None = None,
    guarded_transport: httpx.AsyncBaseTransport | None = None,
    runtime_overrides_getter: Callable[[], RuntimeConfigOverrides] | None = None,
    on_shutdown_requested: Callable[[], None] | None = None,
) -> FastAPI:
    """Create the headless L1 gateway FastAPI application without binding a socket."""
    effective_config = config if config is not None else GatewayConfig()
    privacy_lock = PrivacyLockController(
        enabled=effective_config.privacy_lock,
        allowed_lan_ips=effective_config.allowed_lan_ips,
    )
    bus = event_bus if event_bus is not None else GatewayEventBus(channel=effective_config.channel)
    telemetry = telemetry_provider if telemetry_provider is not None else HardwareTelemetryProvider()

    def _on_arbitrator_event(
        event_kind: GatewayEventKind,
        payload: SlotStateChangedEvent | VramTelemetryEvent,
    ) -> None:
        bus.publish(event_kind, payload)

    arbitrator = (
        vram_arbitrator
        if vram_arbitrator is not None
        else VramArbitrator(
            job_backend=PerSlotJobManager(),
            telemetry=telemetry,
            on_event=_on_arbitrator_event,
        )
    )
    comp_env_manager = (
        env_manager
        if env_manager is not None
        else ComponentEnvManager(
            envs_dir=_default_envs_dir(effective_config),
            runtime_python_dir=effective_config.runtime_python_dir,
            uv_executable=effective_config.uv_path,
        )
    )
    runner = (
        asr_worker_runner
        if asr_worker_runner is not None
        else SubprocessAsrWorkerRunner(
            config=effective_config,
            vram_arbitrator=arbitrator,
            env_manager=comp_env_manager,
        )
    )
    asr_service = AsrService(event_bus=bus, worker_runner=runner)
    resolved_overrides_getter: Callable[[], RuntimeConfigOverrides] = (
        runtime_overrides_getter
        if runtime_overrides_getter is not None
        else (lambda: read_runtime_config_overrides(effective_config.config_file))
    )
    network_getter = (
        (lambda: resolved_overrides_getter().network)
        if (runtime_overrides_getter is not None or effective_config.config_file is not None)
        else None
    )
    guarded_client = create_guarded_async_client(
        privacy_lock_getter=privacy_lock.is_enabled,
        inner_transport=guarded_transport,
        allowed_lan_ips=effective_config.allowed_lan_ips,
        network_settings_getter=network_getter,
    )
    resolved_vault_reader = (
        vault_reader
        if vault_reader is not None
        else VaultSecretReader(
            _default_secrets_dir(effective_config),
            channel=effective_config.channel,
        )
    )
    resolved_llm_service = (
        llm_service
        if llm_service is not None
        else LlmGatewayService(
            client=guarded_client,
            vault_reader=resolved_vault_reader,
            privacy_lock_getter=privacy_lock.is_enabled,
            allowed_lan_ips=effective_config.allowed_lan_ips,
        )
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await asr_service.shutdown()
            arbitrator.panic_free_vram()
            bus.close()
            await guarded_client.aclose()
            if isinstance(telemetry, HardwareTelemetryProvider):
                telemetry.close()

    app = FastAPI(
        title="Wield Local AI Gateway",
        version=effective_config.version,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.config = effective_config
    app.state.privacy_lock = privacy_lock
    app.state.event_bus = bus
    app.state.telemetry = telemetry
    app.state.vram_arbitrator = arbitrator
    app.state.env_manager = comp_env_manager
    app.state.asr_service = asr_service
    app.state.guarded_client = guarded_client
    app.state.vault_reader = resolved_vault_reader
    app.state.llm_service = resolved_llm_service
    app.state.on_shutdown_requested = on_shutdown_requested

    @app.exception_handler(OfflinePrivacyBlockedError)
    async def _offline_privacy_handler(
        _request: Request,
        exc: OfflinePrivacyBlockedError,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=403,
            content={
                "error": OFFLINE_PRIVACY_ERROR_CODE,
                "detail": str(exc),
                "host": exc.host,
            },
        )

    @app.exception_handler(LlmServiceError)
    async def _llm_service_error_handler(
        _request: Request,
        exc: LlmServiceError,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=exc.to_payload(),
        )

    @app.get(GATEWAY_HEALTH_PATH, response_model=GatewayHealthResponse)
    async def healthz() -> GatewayHealthResponse:
        cfg: GatewayConfig = app.state.config
        contract = GatewayHealth(
            status="ok",
            version=cfg.version,
            channel=cfg.channel,
            privacy_lock=privacy_lock.is_enabled(),
            pid=os.getpid(),
            instance_id=cfg.instance_id,
        )
        return GatewayHealthResponse(
            status=contract.status,
            version=contract.version,
            channel=contract.channel,
            privacy_lock=contract.privacy_lock,
            pid=contract.pid,
            instance_id=contract.instance_id,
        )

    @app.get(GATEWAY_EVENTS_PATH)
    async def stream_events(
        request: Request,
        last_event_id_header: str | None = Header(default=None, alias="Last-Event-ID"),
        last_event_id: int | None = Query(default=None),
        max_events: int | None = Query(default=None, ge=1),
        heartbeat_seconds: float = Query(default=15.0, gt=0.0, le=120.0),
    ) -> StreamingResponse:
        effective_last_id = _parse_last_event_id(last_event_id_header, last_event_id)
        subscription = bus.open_subscription(last_event_id=effective_last_id)

        async def _event_stream() -> AsyncIterator[str]:
            sent = 0
            try:
                while True:
                    timed_out, event = await subscription.next_event(timeout=heartbeat_seconds)
                    if timed_out:
                        if await request.is_disconnected():
                            break
                        yield format_sse_comment("keepalive")
                        continue
                    if event is None:
                        break
                    yield format_sse_event(event)
                    sent += 1
                    if max_events is not None and sent >= max_events:
                        break
            finally:
                subscription.close()

        return StreamingResponse(
            _event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post(GATEWAY_ASR_JOBS_PATH, status_code=202)
    async def create_asr_job(body: AsrJobCreateRequest) -> dict[str, object]:
        req = AsrJobRequest(
            job_id=body.job_id,
            media_path=body.media_path,
            language=body.language,
            engine=body.engine,
            model_id=body.model_id,
            vad_enabled=body.vad_enabled,
            use_forced_aligner=body.use_forced_aligner,
            aligner_model_id=body.aligner_model_id,
            prompt=body.prompt,
        )
        try:
            progress = asr_service.submit_job(req, media_key=body.media_key)
        except FileExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return progress.to_dict()

    @app.get(GATEWAY_ASR_JOBS_PATH)
    async def list_asr_jobs() -> dict[str, object]:
        return {"jobs": [prog.to_dict() for prog in asr_service.list_jobs()]}

    @app.get(f"{GATEWAY_ASR_JOBS_PATH}/{{job_id}}")
    async def get_asr_job(job_id: str) -> dict[str, object]:
        progress = asr_service.get_job(job_id)
        if progress is None:
            raise HTTPException(status_code=404, detail=f"ASR job {job_id!r} not found")
        segments = asr_service.get_job_segments(job_id) or ()
        payload = progress.to_dict()
        payload["segments"] = [seg.to_dict() for seg in segments]
        return payload

    @app.delete(f"{GATEWAY_ASR_JOBS_PATH}/{{job_id}}")
    async def cancel_asr_job(job_id: str) -> dict[str, object]:
        progress = asr_service.cancel_job(job_id)
        if progress is None:
            raise HTTPException(status_code=404, detail=f"ASR job {job_id!r} not found")
        return progress.to_dict()

    @app.get(GATEWAY_VRAM_STATUS_PATH)
    async def get_vram_status() -> dict[str, object]:
        return arbitrator.status_snapshot().to_dict()

    @app.post(GATEWAY_VRAM_PANIC_FREE_PATH)
    async def panic_free_vram() -> dict[str, object]:
        cancelled_jobs = asr_service.cancel_all_active(reason="Panic Free VRAM triggered")
        panic_result = arbitrator.panic_free_vram()
        post_status = arbitrator.status_snapshot()
        bus.publish(
            GatewayEventKind.VRAM_UPDATED,
            post_status.telemetry.to_vram_event(active_slots=post_status.active_slot_ids),
        )
        payload = panic_result.to_dict()
        payload["cancelled_job_ids"] = cancelled_jobs
        payload["status"] = post_status.to_dict()
        return payload

    @app.get(GATEWAY_PRIVACY_LOCK_PATH)
    async def get_privacy_lock() -> dict[str, object]:
        return privacy_lock.snapshot()

    @app.post(GATEWAY_PRIVACY_LOCK_PATH)
    async def update_privacy_lock(body: PrivacyLockUpdateRequest) -> dict[str, object]:
        changed, current_enabled = privacy_lock.set_enabled(body.enabled, reason=body.reason)
        bus.publish(
            GatewayEventKind.PRIVACY_LOCK_CHANGED,
            PrivacyLockChangedEvent(
                timestamp_utc=utc_now_iso(),
                enabled=current_enabled,
                reason=body.reason,
                event_type=GatewayEventKind.PRIVACY_LOCK_CHANGED,
            ),
        )
        return {
            "enabled": current_enabled,
            "reason": body.reason,
            "changed": changed,
        }

    @app.post(GATEWAY_LLM_CHAT_PATH)
    async def llm_chat(body: LlmChatHttpRequest) -> dict[str, object]:
        req = LlmChatRequest(
            base_url=body.base_url,
            model=body.model,
            messages=tuple(LlmChatMessage(role=m.role, content=m.content) for m in body.messages),
            provider_id=body.provider_id,
            kind=body.kind,
            secret_id=body.secret_id,
            temperature=body.temperature,
            max_tokens=body.max_tokens,
            timeout_sec=body.timeout_sec,
            response_format_json=body.response_format_json,
        )
        response = await resolved_llm_service.chat(req)
        return response.to_dict()

    @app.post(GATEWAY_LLM_CHAT_STREAM_PATH)
    async def llm_chat_stream(request: Request, body: LlmChatHttpRequest) -> StreamingResponse:
        req = LlmChatRequest(
            base_url=body.base_url,
            model=body.model,
            messages=tuple(LlmChatMessage(role=m.role, content=m.content) for m in body.messages),
            provider_id=body.provider_id,
            kind=body.kind,
            secret_id=body.secret_id,
            temperature=body.temperature,
            max_tokens=body.max_tokens,
            timeout_sec=body.timeout_sec,
            response_format_json=body.response_format_json,
        )
        opened = await resolved_llm_service.open_chat_stream(req)

        async def _delta_stream() -> AsyncIterator[str]:
            try:
                async for delta in opened.iter_deltas():
                    if await request.is_disconnected():
                        break
                    yield f"data: {json.dumps(delta.to_dict(), ensure_ascii=False)}\n\n"
            finally:
                await opened.aclose()

        return StreamingResponse(
            _delta_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post(GATEWAY_LLM_MODELS_PATH)
    async def llm_models(body: LlmModelsHttpRequest) -> dict[str, object]:
        req = LlmModelsRequest(
            base_url=body.base_url,
            kind=body.kind,
            provider_id=body.provider_id,
            secret_id=body.secret_id,
            api_key_override=body.api_key_override,
            timeout_sec=body.timeout_sec,
        )
        response = await resolved_llm_service.list_models(req)
        return response.to_dict()

    @app.post(GATEWAY_LLM_EMBEDDINGS_PATH)
    async def llm_embeddings(body: LlmEmbeddingHttpRequest) -> dict[str, object]:
        req = LlmEmbeddingRequest(
            base_url=body.base_url,
            model=body.model,
            inputs=tuple(body.inputs),
            provider_id=body.provider_id,
            kind=body.kind,
            secret_id=body.secret_id,
            dimensions=body.dimensions,
            timeout_sec=body.timeout_sec,
        )
        response = await resolved_llm_service.embeddings(req)
        return response.to_dict()

    @app.post(GATEWAY_LLM_TEST_PATH)
    async def llm_test(body: LlmTestHttpRequest) -> dict[str, object]:
        req = LlmTestRequest(
            base_url=body.base_url,
            kind=body.kind,
            provider_id=body.provider_id,
            model=body.model,
            secret_id=body.secret_id,
            api_key_override=body.api_key_override,
            timeout_sec=body.timeout_sec,
        )
        response = await resolved_llm_service.test_connection(req)
        return response.to_dict()

    app.include_router(
        create_openai_compat_router(
            llm_service=resolved_llm_service,
            vault_reader=resolved_vault_reader,
            privacy_lock_getter=privacy_lock.is_enabled,
            overrides_getter=resolved_overrides_getter,
            allowed_lan_ips=effective_config.allowed_lan_ips,
        )
    )

    @app.post("/internal/shutdown")
    async def request_shutdown(body: ShutdownRequest | None = None) -> dict[str, object]:
        cfg: GatewayConfig = app.state.config
        req_instance = body.instance_id.strip() if body is not None else ""
        if cfg.instance_id and req_instance != cfg.instance_id:
            raise HTTPException(
                status_code=409,
                detail=f"instance_id mismatch ({req_instance!r} != {cfg.instance_id!r})",
            )
        cb: Callable[[], None] | None = app.state.on_shutdown_requested
        if cb is not None:
            asyncio.get_running_loop().call_soon(cb)
        return {
            "ok": True,
            "status": "shutting_down",
            "instance_id": cfg.instance_id,
            "pid": os.getpid(),
        }

    return app
