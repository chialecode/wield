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
    BangumiExtractOptions,
    BangumiSubjectSummary,
    CapabilitySlot,
    GatewayDiscovery,
    GatewayEvent,
    GatewayHealth,
    GlossaryBinding,
    GlossaryCategory,
    GlossaryEntry,
    GlossarySet,
    PrivacyLockChangedEvent,
    RoutingPolicy,
    SlotStateChangedEvent,
    ToolContext,
    ToolManifest,
    VramTelemetryEvent,
    WieldTool,
    build_asr_hotwords_prompt,
    format_glossary_csv,
    format_glossary_json,
    format_glossary_llm_compact,
    format_glossary_llm_markdown,
    format_glossary_llm_yaml,
    format_glossary_tsv,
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
        "glossary_hub",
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

    glossary = get_tool_manifest("glossary_hub")
    assert glossary.display_name == "术语库与专有名词"
    assert glossary.category == "dock_management"
    assert glossary.capability_group is None
    assert glossary.standalone_mode == "dock_only"
    assert glossary.process_layer == "L0"
    assert glossary.supports_detached_window is False
    assert glossary.supports_direct_launch is False
    assert glossary.supports_cli is False
    assert glossary.uri_host is None
    assert glossary.aumid_suffix == "App.MainDock"
    assert glossary.requires_gateway == "none"
    assert glossary.stage == "MVP-1"


def test_tool_manifest_stages_match_dec_023_and_roadmap() -> None:
    expected_stages = {
        "subtitle_studio": "MVP-1",
        "ai_gateway": "MVP-1",
        "glossary_hub": "MVP-1",
        "task_queue": "MVP-1",
        "model_hub": "MVP-1",
        "settings_center": "MVP-1",
        "snap_pin": "MVP-2",
        "lingua_ocr": "MVP-2",
        "media_forge": "MVP-2",
        "ai_workbench": "MVP-2",
        "voice_dictation": "V1",
        "batch_ocr": "V1",
        "quick_chat": "V1",
    }
    actual_stages = {m.tool_id: m.stage for m in list_tool_manifests()}
    assert actual_stages == expected_stages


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


def test_glossary_sdk_contracts_exporters_and_asr_hotwords() -> None:
    import csv
    import io
    import json

    entry_work = GlossaryEntry(
        entry_id="ent:1",
        glossary_id="glos:1",
        category=GlossaryCategory.WORK,
        source_term="BanG Dream! It's MyGO!!!!!",
        target_term="迷途之子",
        aliases=("マイゴ", "MyGO"),
        notes="Bangumi 条目 #428735",
        enabled=True,
        source_provider="bangumi",
        source_ref="bgm:subject:428735",
        sort_order=0,
    )
    entry_char = GlossaryEntry(
        entry_id="ent:2",
        glossary_id="glos:1",
        category=GlossaryCategory.CHARACTER,
        source_term="-高松燈",  # leading hyphen must never leak into ASR prompt start
        reading="たかまつ ともり",
        target_term="高松灯",
        aliases=("ともりん", "Takamatsu Tomori", "灯宝"),
        notes="主角；CV: 羊宮妃那",
        enabled=True,
        source_provider="bangumi",
        source_ref="bgm:character:1001",
        sort_order=1,
    )
    entry_seiyuu = GlossaryEntry(
        entry_id="ent:3",
        glossary_id="glos:1",
        category=GlossaryCategory.SEIYUU,
        source_term="羊宮妃那",
        reading="ようみや ひな",
        target_term="羊宫妃那",
        aliases=("羊ちゃん", "Youmiya Hina", "ともりん"),  # duplicate alias deduped
        notes="配音角色：高松燈",
        enabled=True,
        source_provider="bangumi",
        source_ref="bgm:person:2001",
        sort_order=2,
    )
    entry_custom = GlossaryEntry(
        entry_id="ent:4",
        glossary_id="glos:1",
        category=GlossaryCategory.CUSTOM,
        source_term="迷子集会",
        target_term="迷子电台",
        aliases=("まいごしゅうかい",),
        notes="声优电台节目名",
        enabled=True,
        sort_order=3,
    )
    entry_staff = GlossaryEntry(
        entry_id="ent:5",
        glossary_id="glos:1",
        category=GlossaryCategory.STAFF,
        source_term="柿本広大",
        target_term="柿本广大",
        notes="导演",
        enabled=True,
        sort_order=4,
    )
    entry_disabled = GlossaryEntry(
        entry_id="ent:6",
        glossary_id="glos:1",
        category=GlossaryCategory.CHARACTER,
        source_term="禁用角色",
        enabled=False,
        sort_order=5,
    )

    assert GlossaryEntry.from_dict(entry_char.to_dict()) == entry_char
    gset = GlossarySet(
        glossary_id="glos:1",
        name="MyGO 声优电台",
        source_provider="bangumi",
        source_refs=("bgm:subject:428735",),
        entry_count=6,
        enabled_entry_count=5,
    )
    assert GlossarySet.from_dict(gset.to_dict()) == gset
    binding = GlossaryBinding(
        binding_id="bind:1",
        scope_kind="media",
        scope_key="sha256:abc",
        glossary_id="glos:1",
    )
    assert GlossaryBinding.from_dict(binding.to_dict()) == binding
    subj = BangumiSubjectSummary(
        subject_id=428735, name="MyGO", name_cn="迷途之子", url="https://bgm.tv/subject/428735"
    )
    assert BangumiSubjectSummary.from_dict(subj.to_dict()) == subj
    opts = BangumiExtractOptions(include_staff=True, max_workers=3, request_delay_ms=0)
    assert BangumiExtractOptions.from_dict(opts.to_dict()) == opts
    assert BangumiExtractOptions.from_dict({"max_workers": 99}).max_workers == 3

    all_entries = (entry_staff, entry_custom, entry_seiyuu, entry_char, entry_work, entry_disabled)

    md = format_glossary_llm_markdown(all_entries, glossary_name=gset.name)
    assert "# 术语表：MyGO 声优电台" in md
    assert "| 角色 | -高松燈 |" in md
    assert "禁用角色" not in md

    yml = format_glossary_llm_yaml(all_entries, glossary_name=gset.name)
    assert 'glossary: "MyGO 声优电台"' in yml
    assert "count: 5" in yml
    assert "禁用角色" not in yml

    compact = format_glossary_llm_compact(all_entries)
    assert "[声优] 羊宮妃那" in compact
    assert "=> 羊宫妃那" in compact
    assert "禁用角色" not in compact

    parsed_json = json.loads(format_glossary_json(all_entries, glossary=gset))
    assert parsed_json["glossary"]["glossary_id"] == "glos:1"
    assert len(parsed_json["entries"]) == 5

    csv_rows = list(csv.reader(io.StringIO(format_glossary_csv(all_entries))))
    assert csv_rows[0][0] == "category"
    assert len(csv_rows) == 6  # header + 5 enabled

    tsv_rows = list(csv.reader(io.StringIO(format_glossary_tsv(all_entries)), delimiter="\t"))
    assert len(tsv_rows) == 6

    # ASR hotwords priority: work -> character -> seiyuu -> custom -> staff;
    # dedup; skips Romaji aliases; never starts with '-'.
    hotwords = build_asr_hotwords_prompt(all_entries, max_chars=1200)
    assert not hotwords.startswith("-")
    tokens = hotwords.split("、")
    assert tokens[0] == "BanG Dream! It's MyGO!!!!!"
    assert "高松燈" in tokens
    assert "ともりん" in tokens
    assert "羊ちゃん" in tokens
    assert "Takamatsu Tomori" not in tokens
    assert "Youmiya Hina" not in tokens
    assert "禁用角色" not in tokens
    assert tokens.count("ともりん") == 1
    assert tokens.index("BanG Dream! It's MyGO!!!!!") < tokens.index("高松燈")
    assert tokens.index("高松燈") < tokens.index("羊宮妃那")
    assert tokens.index("羊宮妃那") < tokens.index("迷子集会")
    assert tokens.index("迷子集会") < tokens.index("柿本広大")

    # Leading hyphen on the only entry must also be stripped
    hyphen_only = build_asr_hotwords_prompt([entry_char], max_chars=50)
    assert hyphen_only.startswith("高松燈")
    assert not hyphen_only.startswith("-")

    # Tight max_chars budget respected strictly
    short_hotwords = build_asr_hotwords_prompt(all_entries, max_chars=30)
    assert len(short_hotwords) <= 30
    assert not short_hotwords.startswith("-")
