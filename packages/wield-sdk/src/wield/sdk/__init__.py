"""Core contracts, immutable ToolManifest registry, and DTOs for Wield.

`wield-sdk` has strictly zero third-party runtime dependencies so it can be imported
safely by both the headless L1 gateway (`wield-gateway`) and L0/L2 desktop shell
(`wield-app`).
"""

from __future__ import annotations

from wield.sdk.events import (
    GatewayEvent,
    PrivacyLockChangedEvent,
    SlotState,
    SlotStateChangedEvent,
    VramTelemetryEvent,
)
from wield.sdk.gateway_types import (
    DEFAULT_GATEWAY_HOST,
    DEFAULT_GATEWAY_PORT,
    GATEWAY_EVENTS_PATH,
    GATEWAY_HEALTH_PATH,
    CapabilitySlot,
    GatewayDiscovery,
    GatewayHealth,
    HealthStatus,
    LaunchOrigin,
    RoutingPolicy,
    SlotResidency,
)
from wield.sdk.manifest import (
    STANDALONE_TOOL_IDS,
    TOOL_MANIFESTS,
    DeliveryStage,
    GatewayDependency,
    ProcessLayer,
    StandaloneMode,
    ToolCategory,
    ToolManifest,
    get_tool_manifest,
    is_standalone_tool,
    list_standalone_tools,
    list_tool_manifests,
)
from wield.sdk.tool import ToolContext, WieldTool

__all__ = [
    "CapabilitySlot",
    "DEFAULT_GATEWAY_HOST",
    "DEFAULT_GATEWAY_PORT",
    "DeliveryStage",
    "GATEWAY_EVENTS_PATH",
    "GATEWAY_HEALTH_PATH",
    "GatewayDependency",
    "GatewayDiscovery",
    "GatewayEvent",
    "GatewayHealth",
    "HealthStatus",
    "LaunchOrigin",
    "PrivacyLockChangedEvent",
    "ProcessLayer",
    "RoutingPolicy",
    "STANDALONE_TOOL_IDS",
    "SlotResidency",
    "SlotState",
    "SlotStateChangedEvent",
    "StandaloneMode",
    "TOOL_MANIFESTS",
    "ToolCategory",
    "ToolContext",
    "ToolManifest",
    "VramTelemetryEvent",
    "WieldTool",
    "get_tool_manifest",
    "is_standalone_tool",
    "list_standalone_tools",
    "list_tool_manifests",
]
