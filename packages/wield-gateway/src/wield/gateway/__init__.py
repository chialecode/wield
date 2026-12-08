"""Headless L1 local AI gateway control plane for Wield.

Architecture hard rules:
- Strictly zero GUI imports (`PySide6`, `PyQt6`, `shiboken6`, `tkinter`, etc.).
- Strictly zero CUDA/AI runtime imports (`torch`, `onnxruntime`, `sherpa_onnx`, `ctranslate2`, etc.)
  in the control plane; all local compute runs in isolated per-slot worker subprocesses.
"""

from __future__ import annotations

from wield.gateway.app import (
    AsrJobCreateRequest,
    GatewayHealthResponse,
    PrivacyLockUpdateRequest,
    create_gateway_app,
)
from wield.gateway.asr_service import (
    AsrJobCancelledError,
    AsrService,
    AsrWorkerLaunchPlan,
    AsrWorkerRunner,
    AsrWorkerRunResult,
    SubprocessAsrWorkerRunner,
)
from wield.gateway.config import (
    GATEWAY_VERSION,
    OFFLINE_PRIVACY_ERROR_CODE,
    GatewayChannel,
    GatewayConfig,
    OfflineGuardedTransport,
    OfflinePrivacyBlockedError,
    PrivacyLockController,
    create_guarded_async_client,
    is_host_allowed_under_privacy_lock,
    remove_gateway_discovery,
    write_gateway_discovery,
)
from wield.gateway.env_manager import (
    BUILTIN_COMPONENT_ENVS,
    FORBIDDEN_ASR_ENV_PACKAGES,
    FORBIDDEN_ENV_PACKAGES,
    ComponentEnvManager,
    ComponentEnvSpec,
    HealResult,
    build_asr_torch_cuda_env_spec,
    build_install_command,
    build_isolated_worker_env,
    heal_pyvenv_cfg,
    validate_env_packages,
)
from wield.gateway.events_sse import (
    EventSubscription,
    GatewayEventBus,
    format_sse_comment,
    format_sse_event,
)
from wield.gateway.telemetry import (
    GlobalVramReading,
    HardwareTelemetryProvider,
    HardwareTelemetrySnapshot,
    PdhFallbackEstimate,
    ProcessGpuMemory,
    SysmemOverflowAlert,
    TelemetryBackend,
    VramBudgetSnapshot,
)
from wield.gateway.vram_arbitrator import (
    AcquireResult,
    ArbitratorSlotState,
    InsufficientVramError,
    ManagedSlot,
    PanicFreeResult,
    PerSlotJobManager,
    SlotJobBackend,
    SlotPriority,
    SlotTransitionError,
    VramArbitrator,
    VramStatusSnapshot,
    spawn_slot_process,
)

__all__ = [
    "AcquireResult",
    "ArbitratorSlotState",
    "AsrJobCancelledError",
    "AsrJobCreateRequest",
    "AsrService",
    "AsrWorkerLaunchPlan",
    "AsrWorkerRunResult",
    "AsrWorkerRunner",
    "BUILTIN_COMPONENT_ENVS",
    "ComponentEnvManager",
    "ComponentEnvSpec",
    "EventSubscription",
    "FORBIDDEN_ASR_ENV_PACKAGES",
    "FORBIDDEN_ENV_PACKAGES",
    "GATEWAY_VERSION",
    "GatewayChannel",
    "GatewayConfig",
    "GatewayEventBus",
    "GatewayHealthResponse",
    "GlobalVramReading",
    "HardwareTelemetryProvider",
    "HardwareTelemetrySnapshot",
    "HealResult",
    "InsufficientVramError",
    "ManagedSlot",
    "OFFLINE_PRIVACY_ERROR_CODE",
    "OfflineGuardedTransport",
    "OfflinePrivacyBlockedError",
    "PanicFreeResult",
    "PdhFallbackEstimate",
    "PerSlotJobManager",
    "PrivacyLockController",
    "PrivacyLockUpdateRequest",
    "ProcessGpuMemory",
    "SlotJobBackend",
    "SlotPriority",
    "SlotTransitionError",
    "SubprocessAsrWorkerRunner",
    "SysmemOverflowAlert",
    "TelemetryBackend",
    "VramArbitrator",
    "VramBudgetSnapshot",
    "VramStatusSnapshot",
    "build_asr_torch_cuda_env_spec",
    "build_install_command",
    "build_isolated_worker_env",
    "create_gateway_app",
    "create_guarded_async_client",
    "format_sse_comment",
    "format_sse_event",
    "heal_pyvenv_cfg",
    "is_host_allowed_under_privacy_lock",
    "remove_gateway_discovery",
    "spawn_slot_process",
    "validate_env_packages",
    "write_gateway_discovery",
]
