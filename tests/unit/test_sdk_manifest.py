"""Unit tests for `wield.sdk` contracts, immutable ToolManifest registry, and DTOs."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import FrozenInstanceError
from typing import Any

import pytest

from wield.sdk import (
    DEFAULT_GATEWAY_HOST,
    DEFAULT_GATEWAY_PORT,
    GATEWAY_API_KEY_PREFIX,
    GATEWAY_API_KEY_SECRET_ID,
    GATEWAY_LLM_CHAT_STREAM_PATH,
    GATEWAY_LLM_EMBEDDINGS_PATH,
    GATEWAY_LLM_MODELS_PATH,
    GATEWAY_V1_CHAT_COMPLETIONS_PATH,
    GATEWAY_V1_EMBEDDINGS_PATH,
    GATEWAY_V1_MODELS_PATH,
    STANDALONE_TOOL_IDS,
    TOOL_MANIFESTS,
    AssetKind,
    BangumiExtractOptions,
    BangumiSubjectSummary,
    CapabilitySlot,
    ChatGenerationParams,
    ChatMessage,
    ChatSearchHit,
    ChatSession,
    ExternalModelMount,
    GatewayDiscovery,
    GatewayEvent,
    GatewayHealth,
    GgufQuantVariant,
    GlossaryBinding,
    GlossaryCategory,
    GlossaryEntry,
    GlossarySet,
    HfRepoFileEntry,
    LlmChatMessage,
    LlmChatResponse,
    LlmEmbeddingRequest,
    LlmEmbeddingResponse,
    LlmModelsRequest,
    LlmModelsResponse,
    LlmStreamDelta,
    LocalLlmModelRecord,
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
    mask_secret_hint,
    redact_secrets_in_text,
    validate_llm_base_url,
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
        channel="wield-sandbox",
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
        channel="wield-sandbox",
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
    ctx = ToolContext(channel="wield-sandbox", gateway_base_url=discovery.base_url, privacy_lock=True)
    assert tool.create_widget(ctx) == {"channel": "wield-sandbox"}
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


def test_wave0_llm_hub_sdk_contracts_redaction_and_url_guard() -> None:
    # 1. Gateway path & vault constants
    assert GATEWAY_V1_MODELS_PATH == "/v1/models"
    assert GATEWAY_V1_CHAT_COMPLETIONS_PATH == "/v1/chat/completions"
    assert GATEWAY_V1_EMBEDDINGS_PATH == "/v1/embeddings"
    assert GATEWAY_LLM_CHAT_STREAM_PATH == "/internal/llm/chat/stream"
    assert GATEWAY_LLM_MODELS_PATH == "/internal/llm/models"
    assert GATEWAY_LLM_EMBEDDINGS_PATH == "/internal/llm/embeddings"
    assert GATEWAY_API_KEY_SECRET_ID == "gateway:api_key"
    assert GATEWAY_API_KEY_PREFIX == "wld-gw-"

    # 2. wld-gw-* masking and redaction (synthetic token built dynamically for hygiene)
    synth_gw_key = GATEWAY_API_KEY_PREFIX + "demo0123456789abcdef"
    assert mask_secret_hint(synth_gw_key) == "wld-gw-…cdef"
    short_gw_key = GATEWAY_API_KEY_PREFIX + "12345"
    assert mask_secret_hint(short_gw_key) == "••••2345"
    raw_log = f"auth failed for key={synth_gw_key} header Authorization: Bearer {synth_gw_key}"
    scrubbed = redact_secrets_in_text(raw_log)
    assert synth_gw_key not in scrubbed
    assert "demo0123456789abcdef" not in scrubbed
    assert "[REDACTED]" in scrubbed

    # 3. Backslash rejection in validate_llm_base_url (anti parser-confusion guard)
    for bad_backslash_url in (
        "http://127.0.0.1\\@example.invalid/v1",
        "https://api.example.test/v1\\evil",
        "http://localhost:11434\\v1",
    ):
        with pytest.raises(ValueError, match="backslash"):
            validate_llm_base_url(bad_backslash_url)

    # 4. LlmChatResponse reasoning_content + new streaming/models/embedding DTOs
    chat_resp = LlmChatResponse(
        content="Final answer",
        reasoning_content="Step 1 -> Step 2",
        model="deepseek-r1",
        provider_id="deepseek",
        finish_reason="stop",
        prompt_tokens=12,
        completion_tokens=34,
        total_tokens=46,
        latency_ms=420,
    )
    assert LlmChatResponse.from_dict(chat_resp.to_dict()) == chat_resp
    assert LlmChatResponse.from_dict({"content": "hi"}).reasoning_content == ""

    delta = LlmStreamDelta(
        content_delta="Hello",
        reasoning_delta="Thinking...",
        model="qwen3:8b",
        provider_id="ollama-local",
        finish_reason="stop",
        done=True,
        prompt_tokens=10,
        completion_tokens=20,
        total_tokens=30,
        latency_ms=150,
    )
    assert LlmStreamDelta.from_dict(delta.to_dict()) == delta

    synth_override = "sk-" + "override0123456789abcd"
    models_req = LlmModelsRequest(
        base_url="http://127.0.0.1:11434/v1",
        kind="ollama",
        provider_id="ollama-local",
        secret_id="llm:ollama",
        api_key_override=synth_override,
        timeout_sec=10.0,
    )
    assert synth_override not in repr(models_req)
    assert "[REDACTED]" in repr(models_req)
    assert LlmModelsRequest.from_dict(models_req.to_dict()) == models_req

    models_resp = LlmModelsResponse(
        models=("qwen3:4b", "qwen3:8b"),
        provider_id="ollama-local",
        latency_ms=35,
        is_local_loopback=True,
    )
    assert LlmModelsResponse.from_dict(models_resp.to_dict()) == models_resp

    emb_req = LlmEmbeddingRequest(
        base_url="http://127.0.0.1:11434/v1",
        model="nomic-embed-text",
        inputs=("hello", "世界"),
        provider_id="ollama-local",
        kind="ollama",
        dimensions=768,
    )
    assert LlmEmbeddingRequest.from_dict(emb_req.to_dict()) == emb_req
    assert LlmEmbeddingRequest.from_dict(
        {"base_url": "http://127.0.0.1:11434/v1", "model": "m", "inputs": "one"}
    ).inputs == ("one",)
    with pytest.raises(ValueError):
        LlmEmbeddingRequest.from_dict(
            {"base_url": "http://127.0.0.1:11434/v1", "model": "m", "inputs": ["x"], "dimensions": 0}
        )

    emb_resp = LlmEmbeddingResponse(
        embeddings=((0.1, -0.2, 0.3), (0.4, 0.5, -0.6)),
        model="nomic-embed-text",
        provider_id="ollama-local",
        prompt_tokens=4,
        total_tokens=4,
        latency_ms=18,
    )
    assert LlmEmbeddingResponse.from_dict(emb_resp.to_dict()) == emb_resp
    with pytest.raises(ValueError):
        LlmEmbeddingResponse.from_dict({"embeddings": [[float("nan")]]})

    # 5. Model Hub LLM GGUF & readonly mount DTOs
    assert AssetKind.LLM_MODEL == "llm_model"
    shard1 = HfRepoFileEntry(
        path="qwen3-8b-q4_k_m-00001-of-00002.gguf", size_bytes=2_500_000_000, sha256="a" * 64, lfs=True
    )
    shard2 = HfRepoFileEntry(
        path="qwen3-8b-q4_k_m-00002-of-00002.gguf", size_bytes=2_400_000_000, sha256="b" * 64, lfs=True
    )
    variant = GgufQuantVariant(
        quant_label="Q4_K_M",
        files=(shard1, shard2),
        total_size_bytes=4_900_000_000,
        recommended=True,
        estimated_vram_mib=5600,
        notes="Recommended balanced 4-bit quant",
    )
    assert variant.shard_count == 2
    assert variant.is_split is True
    assert GgufQuantVariant.from_dict(variant.to_dict()) == variant
    auto_sum = GgufQuantVariant.from_dict({"quant_label": "Q4_K_M", "files": [shard1.to_dict(), shard2.to_dict()]})
    assert auto_sum.total_size_bytes == 4_900_000_000

    local_rec = LocalLlmModelRecord(
        model_id="mount:lmstudio:qwen3-4b-q4",
        display_name="Qwen3 4B Q4_K_M",
        primary_path="synthetic/mounts/lmstudio/qwen3-4b-q4_k_m.gguf",
        shard_paths=("synthetic/mounts/lmstudio/qwen3-4b-q4_k_m.gguf",),
        quant_label="Q4_K_M",
        size_bytes=2_600_000_000,
        source="readonly_mount",
        readonly=True,
        mount_id="lmstudio",
        hf_repo_id="Qwen/Qwen3-4B-GGUF",
        license_spdx="Apache-2.0",
        architecture="qwen3",
        context_length=32768,
        parameter_label="4B",
    )
    assert LocalLlmModelRecord.from_dict(local_rec.to_dict()) == local_rec

    mount = ExternalModelMount(
        mount_id="lmstudio",
        path="synthetic/mounts/lmstudio",
        label="LM Studio Cache",
        readonly=True,
        enabled=True,
        discovered_count=3,
        total_size_bytes=12_000_000_000,
    )
    assert ExternalModelMount.from_dict(mount.to_dict()) == mount
    with pytest.raises(ValueError, match="readonly=True"):
        ExternalModelMount(mount_id="bad", path="synthetic/dir", readonly=False)
    with pytest.raises(ValueError, match="readonly=True"):
        ExternalModelMount.from_dict({"mount_id": "bad", "path": "synthetic/dir", "readonly": False})

    # 6. Chat Workbench DTOs (ChatGenerationParams, ChatSession, ChatMessage, ChatSearchHit)
    params = ChatGenerationParams(
        system_prompt="You are a concise local assistant.",
        temperature=0.6,
        max_tokens=2048,
        context_turns=16,
        top_p=0.95,
        stream=True,
    )
    assert ChatGenerationParams.from_dict(params.to_dict()) == params

    session = ChatSession(
        session_id="sess:001",
        title="SQLite WAL 架构讨论",
        provider_id="ollama-local",
        model="qwen3:8b",
        system_prompt="You are a concise local assistant.",
        params=params,
        pinned=True,
        archived=False,
        message_count=2,
        created_at="2026-12-16T00:00:00Z",
        updated_at="2026-12-16T00:01:00Z",
    )
    assert ChatSession.from_dict(session.to_dict()) == session

    msg = ChatMessage(
        message_id="msg:002",
        session_id="sess:001",
        seq=1,
        role="assistant",
        content="使用 `BEGIN IMMEDIATE` 可避免写锁升级死锁。",
        reasoning_content="分析 SQLite WAL 写事务语义...",
        reasoning_duration_ms=850,
        model="qwen3:8b",
        provider_id="ollama-local",
        status="completed",
        finish_reason="stop",
        prompt_tokens=24,
        completion_tokens=48,
        total_tokens=72,
        latency_ms=1120,
        created_at="2026-12-16T00:01:00Z",
        updated_at="2026-12-16T00:01:01Z",
    )
    assert ChatMessage.from_dict(msg.to_dict()) == msg
    assert msg.to_llm_message() == LlmChatMessage(role="assistant", content=msg.content)
    with pytest.raises(ValueError, match="status"):
        ChatMessage.from_dict({"message_id": "m", "session_id": "s", "seq": 0, "role": "user", "status": "bogus"})

    hit = ChatSearchHit(
        session_id="sess:001",
        session_title=session.title,
        message_id="msg:002",
        seq=1,
        role="assistant",
        snippet="BEGIN IMMEDIATE",
        created_at="2026-12-16T00:01:00Z",
    )
    assert ChatSearchHit.from_dict(hit.to_dict()) == hit
