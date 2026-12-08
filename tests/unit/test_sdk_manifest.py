"""Unit tests for `wield.sdk` contracts, immutable ToolManifest registry, and DTOs."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import FrozenInstanceError
from typing import Any

import pytest

from wield.sdk import (
    DEFAULT_GATEWAY_HOST,
    DEFAULT_GATEWAY_PORT,
    STANDALONE_TOOL_IDS,
    TOOL_MANIFESTS,
    CapabilitySlot,
    GatewayDiscovery,
    GatewayEvent,
    GatewayHealth,
    PrivacyLockChangedEvent,
    RoutingPolicy,
    SlotStateChangedEvent,
    ToolContext,
    ToolManifest,
    VramTelemetryEvent,
    WieldTool,
    get_tool_manifest,
    is_standalone_tool,
    list_standalone_tools,
    list_tool_manifests,
)
import wield.sdk.manifest as manifest_module

EXPECTED_STANDALONE_IDS = frozenset(
    {
        "snap_pin",
        "lingua_ocr",
        "voice_dictation",
        "media_forge",
        "subtitle_studio",
        "batch_ocr",
        "quick_chat",
        "ai_gateway",
    }
)

EXPECTED_DOCK_ONLY_IDS = frozenset(
    {
        "ai_workbench",
        "task_queue",
        "model_hub",
        "settings_center",
    }
)


def test_fixed_standalone_registry_maps_seven_capabilities_to_eight_tool_ids() -> None:
    standalone = list_standalone_tools()
    standalone_ids = {m.tool_id for m in standalone}
    assert standalone_ids == EXPECTED_STANDALONE_IDS
    assert STANDALONE_TOOL_IDS == EXPECTED_STANDALONE_IDS
    assert len(standalone) == 8

    capability_groups = {m.capability_group for m in standalone}
    assert None not in capability_groups
    assert len(capability_groups) == 7

    subtitle = get_tool_manifest("subtitle_studio")
    dictation = get_tool_manifest("voice_dictation")
    assert subtitle.capability_group == dictation.capability_group == "speech_and_subtitle"
    assert subtitle.standalone_mode == "detached_and_direct"
    assert subtitle.process_layer == "L2"
    assert dictation.standalone_mode == "micro_resident"
    assert dictation.process_layer == "L0"

    gateway = get_tool_manifest("ai_gateway")
    assert gateway.standalone_mode == "headless_daemon"
    assert gateway.process_layer == "L1"
    assert gateway.supports_detached_window is False
    assert gateway.supports_direct_launch is True
    assert gateway.supports_cli is True


def test_dock_only_management_modules_are_never_standalone() -> None:
    all_ids = {m.tool_id for m in list_tool_manifests()}
    assert EXPECTED_DOCK_ONLY_IDS.issubset(all_ids)
    assert all_ids == (EXPECTED_STANDALONE_IDS | EXPECTED_DOCK_ONLY_IDS)

    for tool_id in EXPECTED_DOCK_ONLY_IDS:
        manifest = get_tool_manifest(tool_id)
        assert manifest.standalone_mode == "dock_only"
        assert manifest.is_standalone is False
        assert is_standalone_tool(tool_id) is False
        assert manifest.supports_detached_window is False
        assert manifest.supports_direct_launch is False
        assert manifest.supports_cli is False
        assert manifest.capability_group is None

    assert is_standalone_tool("nonexistent_tool") is False
    with pytest.raises(KeyError):
        get_tool_manifest("nonexistent_tool")


def test_tool_manifest_registry_is_strictly_immutable() -> None:
    mutable_view: Any = TOOL_MANIFESTS
    with pytest.raises(TypeError):
        mutable_view["custom_tool"] = get_tool_manifest("snap_pin")

    snap: Any = get_tool_manifest("snap_pin")
    with pytest.raises(FrozenInstanceError):
        snap.standalone_mode = "dock_only"

    # Architecture hard rule: never expose runtime registration or custom standalone toggles.
    public_names = [name for name in dir(manifest_module) if not name.startswith("_")]
    forbidden_verbs = ("register", "unregister", "set_standalone", "enable_standalone", "mutate", "override")
    for name in public_names:
        lowered = name.lower()
        assert not any(verb in lowered for verb in forbidden_verbs), f"unexpected mutable API: {name}"


def test_gateway_types_events_and_wield_tool_protocol() -> None:
    assert DEFAULT_GATEWAY_HOST == "127.0.0.1"
    assert DEFAULT_GATEWAY_PORT == 11480
    assert CapabilitySlot.CHAT_PRIMARY == "slot:chat-primary"
    assert RoutingPolicy.LOCAL_FIRST == "local_first"

    health = GatewayHealth(
        status="ok",
        version="0.1.0.dev0",
        channel="wield-dev",
        privacy_lock=True,
        pid=4321,
        instance_id="abc123",
    )
    assert GatewayHealth.from_dict(health.to_dict()) == health

    discovery = GatewayDiscovery(
        host=DEFAULT_GATEWAY_HOST,
        port=DEFAULT_GATEWAY_PORT,
        pid=4321,
        create_time=12345.5,
        instance_id="abc123",
        channel="wield-dev",
        launched_by="standalone",
    )
    assert discovery.base_url == "http://127.0.0.1:11480"
    assert GatewayDiscovery.from_dict(discovery.to_dict()) == discovery

    vram_evt = VramTelemetryEvent(
        timestamp_utc="2026-12-06T00:00:00Z",
        dedicated_used_mb=1024,
        dedicated_total_mb=12288,
        shared_used_mb=64,
        active_slots=("slot:vision-ocr",),
    )
    privacy_evt = PrivacyLockChangedEvent(
        timestamp_utc="2026-12-06T00:00:01Z",
        enabled=True,
        reason="user_toggle",
    )
    slot_evt = SlotStateChangedEvent(
        timestamp_utc="2026-12-06T00:00:02Z",
        slot_id="ocr-0",
        capability=CapabilitySlot.VISION_OCR,
        state="ready",
        active_leases=1,
    )
    envelope = GatewayEvent(
        event_type=vram_evt.event_type,
        timestamp_utc=vram_evt.timestamp_utc,
        sequence=1,
        payload=vram_evt,
    )
    assert envelope.sequence == 1
    assert privacy_evt.enabled is True
    assert slot_evt.state == "ready"

    class _DummyTool:
        @property
        def manifest(self) -> ToolManifest:
            return get_tool_manifest("snap_pin")

        def create_widget(self, context: ToolContext) -> object:
            return {"channel": context.channel}

        def handle_payload(self, payload: Mapping[str, object]) -> bool:
            return bool(payload)

        def can_close(self) -> bool:
            return True

        def shutdown(self) -> None:
            return None

    tool = _DummyTool()
    assert isinstance(tool, WieldTool)
    ctx = ToolContext(channel="wield-dev", gateway_base_url=discovery.base_url, privacy_lock=True)
    assert tool.create_widget(ctx) == {"channel": "wield-dev"}
    assert tool.manifest.aumid() == "Wield.Tool.SnapPin"
