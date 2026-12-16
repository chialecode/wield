"""Pure-Python unit tests for Issue #56 Wave 2A (`bilingual-core`):

Covers:
1. Static architecture guardrails (zero `PySide6`, exactly 11 `.py` files in `subtitle_studio/`,
   zero `#RRGGBB` literals, zero `ctypes`).
2. `workspace.db` `v2 -> v3` migration with real pre-existing v2 data (zero data loss, all existing
   tables/indexes/triggers preserved, idempotency, downgrade rejection).
3. Bilingual `MediaStore` CRUD (`update_segment_bilingual_batch`, `update_single_segment_text`,
   `revert_segments_to_raw`, `set_media_translation_status`, `get_media_translation_meta`) and
   cross-lingual JA/ZH/EN + mixed-script FTS5 search & revert re-indexing.
4. Pure-Python bilingual exporters (`export_polished_srt`, `export_translated_srt`,
   `export_bilingual_srt`, `export_bilingual_ass` with GY/T `Primary`/`Secondary` styles and strict
   ASS escaping, plus all 10 `SubtitleExportVariant` values).
5. `gb_subtitle` display modes (`original`, `translation_only`, `bilingual_src_top`,
   `bilingual_tgt_top`) and language-aware primary/secondary font resolution.
6. `HttpLlmGatewayClient` (`trust_env=False`, `/internal/llm/{chat,test}`, `403 offline_privacy_lock_active`,
   secret redaction).
7. 2-stage `SubtitleTranslator` (sliding window + prev context, glossary injection preserving
   `角色↔声优` notes, `polish_only`/`polish_and_translate`/`translate_only`, `"anime_radio"` vs
   `"general"`, optional reflection pass + fallback, strict JSON cue-ID alignment + 1 automatic
   retry, streaming per-batch DB persistence, cancellation, resume, failed-batch retry, partial
   `target_indices` re-translation, offline privacy lock abort).
8. `SubtitleStudioController` orchestration (display-mode persistence, background translation,
   listeners, cancel, retry failed batches, partial retranslate, inline edit, revert to raw,
   bilingual SRT/ASS export, and mid-translation media deletion safety).
"""

from __future__ import annotations

import ast
from collections.abc import Callable
import json
from pathlib import Path
import re
import subprocess
import sys
import threading

import httpx
import pytest

from wield.core.config import ConfigManager, LlmConfig, LlmProviderEntry, WieldConfig
from wield.core.db import (
    LATEST_SCHEMA_VERSION,
    SCHEMA_V1_STATEMENTS,
    SCHEMA_V2_STATEMENTS,
    SchemaMigration,
    SchemaMigrationError,
    close_workspace_connection,
    get_schema_version,
    migrate_workspace_db,
    open_workspace_connection,
)
from wield.core.glossary_store import GlossaryStore
from wield.core.media_store import MediaStore
from wield.core.paths import resolve_paths
from wield.core.subtitle_export import (
    ASS_JA_FONT_FAMILY,
    ASS_ZH_FONT_FAMILY,
    escape_ass_dialogue_text,
    export_bilingual_ass,
    export_bilingual_srt,
    export_polished_srt,
    export_subtitles_variant,
    export_translated_srt,
    format_ass_timestamp,
)
from wield.core.subtitle_translator import (
    OFFLINE_PRIVACY_ERROR_CODE,
    HttpLlmGatewayClient,
    LlmGatewayError,
    OfflinePrivacyLockError,
    SubtitleTranslator,
    TranslationOptions,
    TranslationStateSnapshot,
    parse_aligned_cue_response,
)
from wield.media.player_protocol import MockMediaPlayerBackend
from wield.platform import TrashResult
from wield.sdk.gateway_types import GATEWAY_LLM_CHAT_PATH, GATEWAY_LLM_TEST_PATH
from wield.sdk.glossary_types import GlossaryCategory, GlossaryEntry
from wield.sdk.llm_types import (
    LlmChatMessage,
    LlmChatRequest,
    LlmChatResponse,
    LlmTestRequest,
    LlmTestResponse,
    SubtitleExportVariant,
)
from wield.sdk.media_types import AsrEngineKind, TranscriptSegment, TranscriptStatus
from wield.tools.subtitle_studio import (
    GB_PRIMARY_FONT_FAMILY,
    GB_SECONDARY_JA_FONT_FAMILY,
    SubtitleStudioController,
    build_mpv_gb_ass_overlay,
    compute_gb_layout_for_segment,
    resolve_segment_display_texts,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
STUDIO_PKG_DIR = REPO_ROOT / "packages" / "wield-app" / "src" / "wield" / "tools" / "subtitle_studio"
CORE_PKG_DIR = REPO_ROOT / "packages" / "wield-app" / "src" / "wield" / "core"
HEX_COLOR_RE = re.compile(r"#[0-9A-Fa-f]{6}\b")


class _FakeLlmGatewayClient:
    """Deterministic in-memory `LlmGatewayClient` double for offline translator & controller tests."""

    def __init__(
        self,
        handler: Callable[[LlmChatRequest, int], LlmChatResponse],
        *,
        test_handler: Callable[[LlmTestRequest], LlmTestResponse] | None = None,
    ) -> None:
        self._handler = handler
        self._test_handler = test_handler
        self.chat_requests: list[LlmChatRequest] = []
        self.test_requests: list[LlmTestRequest] = []
        self.closed = False
        self._lock = threading.Lock()

    def chat(self, request: LlmChatRequest) -> LlmChatResponse:
        with self._lock:
            call_idx = len(self.chat_requests)
            self.chat_requests.append(request)
        return self._handler(request, call_idx)

    def test_connection(self, request: LlmTestRequest) -> LlmTestResponse:
        with self._lock:
            self.test_requests.append(request)
        if self._test_handler is not None:
            return self._test_handler(request)
        return LlmTestResponse(ok=True, message="Connected", available_models=("mock-model",), status_code=200)

    def close(self) -> None:
        self.closed = True


def _extract_user_json_from_chat_request(req: LlmChatRequest) -> dict[str, object]:
    # Find the first user message payload JSON (works across both initial and retry prompts).
    for msg in req.messages:
        if msg.role == "user" and "{" in msg.content:
            raw = msg.content[msg.content.find("{") :]
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and "cues" in parsed:
                return parsed
    raise AssertionError("No user JSON cue payload found in LlmChatRequest")


def _make_demo_provider(provider_id: str = "ollama-local") -> LlmProviderEntry:
    return LlmProviderEntry(
        provider_id=provider_id,
        display_name="本机 Ollama",
        kind="ollama",
        base_url="http://127.0.0.1:11434/v1",
        model="qwen2.5:14b",
        secret_id="",
        enabled=True,
        timeout_sec=30.0,
        temperature=0.2,
    )


def _seed_sample_media(store: MediaStore, tmp_path: Path, count: int = 4) -> tuple[str, Path]:
    media_file = tmp_path / "seiyuu_radio_ep01.mp4"
    media_file.write_bytes(b"synthetic-anime-radio-media")
    entry = store.register_media_file(media_file)
    store.begin_transcription(entry.media_key, AsrEngineKind.QWEN3_ASR_TORCH, "qwen3-asr-1.7b-hf", source_language="ja")
    raw_texts = [
        "こんばんは、たかまつともり役のようみやひなです。",
        "今日はMyGOのライブとRTX4070配信環境の話をします。",
        "あのんちゃん役のたていしりんちゃんも来てくれました。",
        "みんなで最後まで楽しんでいきましょう！",
    ]
    segments = [
        TranscriptSegment(
            index=idx,
            start_ms=idx * 4000,
            end_ms=(idx + 1) * 4000 - 200,
            text=raw_texts[idx % len(raw_texts)] + (f" ({idx})" if idx >= len(raw_texts) else ""),
            language="ja",
        )
        for idx in range(count)
    ]
    store.append_segments(entry.media_key, segments)
    store.finish_transcription(entry.media_key, TranscriptStatus.COMPLETED, duration_ms=count * 4000)
    return entry.media_key, media_file


# =============================================================================
# 1. Static Guardrails (Zero PySide6, 11 Files, Zero Hex, Zero ctypes)
# =============================================================================


def test_bilingual_core_static_guardrails() -> None:
    # Verify pure-Python runtime import isolation in a fresh child process (independent of pytest order).
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    probe = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-c",
            (
                "import sys; "
                "import wield.core.db, wield.core.media_store, wield.core.subtitle_export, "
                "wield.core.subtitle_translator, wield.tools.subtitle_studio; "
                "assert 'PySide6' not in sys.modules, 'PySide6 unexpectedly imported'"
            ),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        creationflags=creationflags,
        check=False,
    )
    assert probe.returncode == 0, f"Pure-Python import check failed: {probe.stderr}"

    py_files = sorted(STUDIO_PKG_DIR.glob("*.py"))
    assert len(py_files) == 11, f"subtitle_studio/ must stay at 11 .py files, got {[p.name for p in py_files]}"

    pure_python_files = [
        CORE_PKG_DIR / "db.py",
        CORE_PKG_DIR / "media_store.py",
        CORE_PKG_DIR / "subtitle_export.py",
        CORE_PKG_DIR / "subtitle_translator.py",
        STUDIO_PKG_DIR / "__init__.py",
        STUDIO_PKG_DIR / "controller.py",
        STUDIO_PKG_DIR / "gb_subtitle.py",
    ]
    for py_file in pure_python_files:
        text = py_file.read_text(encoding="utf-8")
        if py_file.parent == STUDIO_PKG_DIR or py_file.name == "subtitle_export.py":
            assert HEX_COLOR_RE.findall(text) == [], f"Unexpected hex literal in {py_file.name}"
        tree = ast.parse(text, filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0].lower()
                    assert root != "pyside6", f"PySide6 imported in {py_file.name}"
                    if py_file.parent == STUDIO_PKG_DIR:
                        assert root != "ctypes", f"ctypes imported in {py_file.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                root = node.module.split(".")[0].lower()
                assert root != "pyside6", f"PySide6 imported in {py_file.name}"
                if py_file.parent == STUDIO_PKG_DIR:
                    assert root != "ctypes", f"ctypes imported in {py_file.name}"


# =============================================================================
# 2. workspace.db v2 -> v3 Migration (Zero Data Loss, Idempotent, Preserves All Indexes)
# =============================================================================


def test_workspace_db_v2_to_v3_migration_zero_data_loss(tmp_path: Path) -> None:
    db_path = tmp_path / "workspace.db"
    media_file = tmp_path / "legacy_v2_radio.mp4"
    media_file.write_bytes(b"synthetic-v2-video")

    v1_v2_only = (
        SchemaMigration(version=1, description="v1", statements=SCHEMA_V1_STATEMENTS),
        SchemaMigration(version=2, description="v2", statements=SCHEMA_V2_STATEMENTS),
    )

    # 1. Build a genuine pre-existing v2 database containing media, transcripts, FTS5, glossaries, and bindings.
    conn = open_workspace_connection(db_path)
    try:
        assert migrate_workspace_db(conn, migrations=v1_v2_only) == 2
        assert get_schema_version(conn) == 2

        root_dir = tmp_path / "v2_root"
        root_dir.mkdir()
        v2_media_store = MediaStore(conn, owns_connection=False)
        root = v2_media_store.register_library_root(root_dir, label="旧版v2录播库")
        entry = v2_media_store.register_media_file(media_file, root_id=root.root_id)
        v2_media_store.begin_transcription(entry.media_key, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
        v2_media_store.append_segments(
            entry.media_key,
            [
                TranscriptSegment(index=0, start_ms=0, end_ms=3000, text="v2既有字幕第一句：欢迎收听声优电台。"),
                TranscriptSegment(index=1, start_ms=3000, end_ms=6000, text="v2既有字幕第二句：测试无损迁移。"),
            ],
        )
        v2_media_store.finish_transcription(entry.media_key, TranscriptStatus.COMPLETED, duration_ms=6000)

        # Insert v2 glossary + entry + binding directly so schema stays strictly at v2.
        conn.execute(
            """
            INSERT INTO glossaries (glossary_id, name, created_at, updated_at)
            VALUES ('glos:v2legacy', '旧版术语集', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO glossary_entries (
                entry_id, glossary_id, category, source_term, target_term, created_at, updated_at
            )
            VALUES (
                'ent:v2legacy', 'glos:v2legacy', 'character', '高松燈', '高松灯',
                '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z'
            )
            """
        )
        conn.execute(
            """
            INSERT INTO media_glossary_bindings (
                binding_id, scope_kind, scope_key, glossary_id, priority, created_at
            )
            VALUES ('bind:v2legacy', 'media', ?, 'glos:v2legacy', 0, '2026-12-01T00:00:00Z')
            """,
            (entry.media_key,),
        )
        assert get_schema_version(conn) == 2
    finally:
        close_workspace_connection(conn, checkpoint=True)

    # 2. Re-open with MediaStore (triggers automatic v2 -> latest migration).
    with MediaStore(db_path) as mstore:
        assert get_schema_version(mstore.connection) == LATEST_SCHEMA_VERSION == 4
        # Idempotent re-migration remains at LATEST_SCHEMA_VERSION with zero errors.
        assert migrate_workspace_db(mstore.connection) == LATEST_SCHEMA_VERSION

        # Verify all v3 columns exist on both tables.
        seg_cols = {str(r["name"]) for r in mstore.connection.execute("PRAGMA table_info(transcript_segments)")}
        assert {"polished_text", "translated_text", "segment_language", "translation_status"} <= seg_cols

        media_cols = {str(r["name"]) for r in mstore.connection.execute("PRAGMA table_info(media_files)")}
        assert {"source_language", "translation_status", "translation_model"} <= media_cols

        # Verify existing indexes & triggers stayed intact.
        objects = {
            (str(r["type"]), str(r["name"]))
            for r in mstore.connection.execute("SELECT type, name FROM sqlite_master").fetchall()
        }
        assert ("index", "idx_media_files_root_rel") in objects
        assert ("index", "idx_transcript_segments_media_start") in objects
        assert ("trigger", "trg_transcript_segments_after_delete") in objects
        assert ("trigger", "trg_media_files_after_delete_glossary_bindings") in objects

        # Verify zero data loss across media, segments, FTS5, and v3 default values.
        loaded_media = mstore.get_media_file(entry.media_key)
        assert loaded_media is not None
        assert loaded_media.segment_count == 2
        assert loaded_media.transcript_status is TranscriptStatus.COMPLETED
        assert mstore.get_media_translation_meta(entry.media_key) == ("", "none", "")

        loaded_segs = mstore.get_segments(entry.media_key)
        assert len(loaded_segs) == 2
        assert loaded_segs[0].text == "v2既有字幕第一句：欢迎收听声优电台。"
        assert loaded_segs[0].polished_text == ""
        assert loaded_segs[0].translated_text == ""
        assert len(mstore.search_subtitles("声优电台")) == 1

    # Verify v2 glossary data & bindings survived migration 100% intact.
    with GlossaryStore(db_path) as gstore:
        gset = gstore.get_glossary("glos:v2legacy")
        assert gset is not None and gset.name == "旧版术语集"
        entries = gstore.get_effective_entries_for_media(entry.media_key)
        assert len(entries) == 1 and entries[0].source_term == "高松燈"

    # Future version must still be rejected cleanly.
    future_conn = open_workspace_connection(db_path)
    try:
        future_conn.execute("PRAGMA user_version = 99;")
        with pytest.raises(SchemaMigrationError, match="refusing to downgrade"):
            migrate_workspace_db(future_conn)
    finally:
        future_conn.execute(f"PRAGMA user_version = {LATEST_SCHEMA_VERSION};")
        close_workspace_connection(future_conn, checkpoint=True)


# =============================================================================
# 3. Bilingual MediaStore & Cross-Lingual FTS5 Search + Revert Re-Indexing
# =============================================================================


def test_bilingual_media_store_fts5_search_edit_and_revert(tmp_path: Path) -> None:
    db_path = tmp_path / "bilingual_fts.db"
    with MediaStore(db_path) as store:
        media_key, _ = _seed_sample_media(store, tmp_path, count=2)

        # Batch update polished + translated text and media translation metadata.
        updated_cnt = store.update_segment_bilingual_batch(
            media_key,
            [
                (
                    0,
                    "こんばんは、高松燈役の羊宮妃那です。",
                    "晚上好，我是饰演高松灯的羊宫妃那。",
                ),
                (
                    1,
                    "今日はMyGO!!!!!のライブとRTX4070配信環境の話をします。",
                    "今天来聊聊迷子乐队演唱会和4070显卡直播配置。",
                ),
            ],
            translation_status="completed",
            translation_model="qwen2.5:14b",
        )
        assert updated_cnt == 2
        assert store.get_media_translation_meta(media_key) == ("ja", "completed", "qwen2.5:14b")

        segs = store.get_segments(media_key)
        assert segs[0].polished_text == "こんばんは、高松燈役の羊宮妃那です。"
        assert segs[0].translated_text == "晚上好，我是饰演高松灯的羊宫妃那。"
        assert segs[0].effective_source_text == "こんばんは、高松燈役の羊宮妃那です。"
        assert segs[0].language == "ja"

        # FTS5 hits across Japanese raw, Japanese polished, Chinese translation, English, and mixed-script terms!
        ja_raw_hits = store.search_subtitles("ようみやひな")
        assert len(ja_raw_hits) == 1
        assert ja_raw_hits[0].polished_text == "こんばんは、高松燈役の羊宮妃那です。"
        assert ja_raw_hits[0].translated_text == "晚上好，我是饰演高松灯的羊宫妃那。"

        ja_polished_hits = store.search_subtitles("羊宮妃那")
        assert len(ja_polished_hits) == 1 and ja_polished_hits[0].segment_index == 0

        zh_hits = store.search_subtitles("迷子乐队")
        assert len(zh_hits) == 1 and zh_hits[0].segment_index == 1

        en_hits = store.search_subtitles("MyGO")
        assert len(en_hits) == 1 and en_hits[0].segment_index == 1

        # Mixed-script contiguous terms across BOTH polished (RTX4070) and translated (4070显卡)!
        mixed_en_digit = store.search_subtitles("RTX4070")
        assert len(mixed_en_digit) == 1 and mixed_en_digit[0].segment_index == 1

        mixed_digit_zh = store.search_subtitles("4070显卡")
        assert len(mixed_digit_zh) == 1 and mixed_digit_zh[0].segment_index == 1

        # Non-contiguous false-positive mixed term must NOT match.
        assert store.search_subtitles("4070迷子") == []

        # Single segment inline edit refreshes FTS5 immediately.
        edited = store.update_single_segment_text(
            media_key,
            0,
            translated_text="大家晚上好！我是高松灯的声优小羊。",
        )
        assert edited is not None
        assert edited.translated_text == "大家晚上好！我是高松灯的声优小羊。"
        assert len(store.search_subtitles("声优小羊")) == 1
        assert store.search_subtitles("羊宫妃那") == []

        # Revert segment 0 to raw -> removes polished & translated terms from FTS5, keeps raw term!
        reverted_cnt = store.revert_segments_to_raw(media_key, [0])
        assert reverted_cnt == 1
        seg0_after = store.get_segments(media_key)[0]
        assert seg0_after.polished_text == ""
        assert seg0_after.translated_text == ""
        assert seg0_after.effective_source_text == seg0_after.text
        assert store.search_subtitles("声优小羊") == []
        assert store.search_subtitles("羊宮妃那") == []
        assert len(store.search_subtitles("ようみやひな")) == 1
        # Segment 1 still has translation -> media status stays non-'none'.
        assert store.get_media_translation_meta(media_key)[1] == "completed"

        # Revert all remaining segments -> resets media translation_status back to 'none'.
        assert store.revert_segments_to_raw(media_key) == 2
        assert store.get_media_translation_meta(media_key) == ("ja", "none", "")
        assert store.search_subtitles("4070显卡") == []
        assert len(store.search_subtitles("RTX4070")) == 1  # still in raw text

        # Explicit set_media_translation_status works cleanly.
        store.set_media_translation_status(media_key, "partial", model="gpt-4o-mini")
        assert store.get_media_translation_meta(media_key) == ("ja", "partial", "gpt-4o-mini")


# =============================================================================
# 4. Bilingual Exporters (SRT / ASS + Strict ASS Escaping + Fallbacks)
# =============================================================================


def test_bilingual_exporters_srt_ass_escaping_and_fallbacks() -> None:
    segments = [
        TranscriptSegment(
            index=0,
            start_ms=1000,
            end_ms=4500,
            text="raw line 1",
            polished_text="こんばんは、高松燈です。",
            translated_text="晚上好，我是高松灯。",
            language="ja",
        ),
        TranscriptSegment(
            index=1,
            start_ms=5000,
            end_ms=8996,
            text="fallback raw only",
            polished_text="",
            translated_text="",
            language="ja",
        ),
        TranscriptSegment(
            index=2,
            start_ms=9000,
            end_ms=12000,
            text="inject {\\b0}\\N\\h\x07test",
            polished_text="危険{\\an8}\\Nタグ\x00混入\n二行目",
            translated_text="防注入{\\fs99}\\n测试\n第二行",
            language="ja",
        ),
    ]

    # Timestamp centisecond rounding must never emit `.100`.
    assert format_ass_timestamp(8996) == "0:00:09.00"
    assert format_ass_timestamp(1505) == "0:00:01.51"

    # Polished SRT uses polished_text and falls back to raw text on cue 1.
    polished_srt = export_polished_srt(segments)
    assert "こんばんは、高松燈です。" in polished_srt
    assert "fallback raw only" in polished_srt
    assert "raw line 1" not in polished_srt

    # Translated SRT uses translated_text and falls back cleanly on cue 1.
    translated_srt = export_translated_srt(segments)
    assert "晚上好，我是高松灯。" in translated_srt
    assert "fallback raw only" in translated_srt
    translated_strict = export_translated_srt(segments, fallback_to_source=False)
    assert "fallback raw only" not in translated_strict

    # Bilingual SRT: translation_on_top=True vs False, single-line clean fallback for untranslated cue.
    bi_tgt_top = export_bilingual_srt(segments, translation_on_top=True)
    assert "晚上好，我是高松灯。\nこんばんは、高松燈です。" in bi_tgt_top
    assert "2\n00:00:05,000 --> 00:00:08,996\nfallback raw only\n\n" in bi_tgt_top

    bi_src_top = export_bilingual_srt(segments, translation_on_top=False)
    assert "こんばんは、高松燈です。\n晚上好，我是高松灯。" in bi_src_top

    # Bilingual ASS: distinct Primary/Secondary styles, strict escaping, no raw override injection.
    ass_tgt_top = export_bilingual_ass(
        segments,
        translation_on_top=True,
        title="MyGO Radio\r\nEp01\x07",
        play_res_x=1280,
        play_res_y=720,
    )
    assert "[Script Info]" in ass_tgt_top
    assert "Title: MyGO Radio Ep01" in ass_tgt_top
    assert "PlayResX: 1280" in ass_tgt_top
    assert "PlayResY: 720" in ass_tgt_top
    assert f"Style: Primary,{ASS_ZH_FONT_FAMILY},32," in ass_tgt_top
    assert f"Style: Secondary,{ASS_JA_FONT_FAMILY},24," in ass_tgt_top
    # Bilingual cue emits Secondary before Primary for clean Collisions: Normal stacking.
    idx_sec = ass_tgt_top.index("Dialogue: 0,0:00:01.00,0:00:04.50,Secondary,,0,0,0,,こんばんは、高松燈です。")
    idx_pri = ass_tgt_top.index("Dialogue: 0,0:00:01.00,0:00:04.50,Primary,,0,0,0,,晚上好，我是高松灯。")
    assert idx_sec < idx_pri
    # Untranslated cue falls back to single Primary dialogue.
    assert "Dialogue: 0,0:00:05.00,0:00:09.00,Primary,,0,0,0,,fallback raw only" in ass_tgt_top
    # Strict escaping: braces escaped, literal \N / \n neutralized with U+2060, real newline -> \N, controls stripped.
    escaped = escape_ass_dialogue_text("防注入{\\fs99}\\n测试\x00\n第二行")
    assert r"\{" in escaped and r"\}" in escaped
    assert "\\\u2060fs99" in escaped
    assert "\\\u2060n" in escaped
    assert "\x00" not in escaped
    assert escaped.endswith(r"\N第二行")
    assert "\x00" not in ass_tgt_top and "\x07" not in ass_tgt_top

    # Source-on-top ASS swaps style fonts cleanly.
    ass_src_top = export_bilingual_ass(segments, translation_on_top=False)
    assert f"Style: Primary,{ASS_JA_FONT_FAMILY},48," in ass_src_top
    assert f"Style: Secondary,{ASS_ZH_FONT_FAMILY},36," in ass_src_top

    # Verify all 10 SubtitleExportVariant values render cleanly.
    all_variants: tuple[SubtitleExportVariant, ...] = (
        "srt",
        "txt",
        "polished_srt",
        "translated_srt",
        "bilingual_srt",
        "bilingual_srt_tgt_top",
        "bilingual_srt_src_top",
        "bilingual_ass",
        "bilingual_ass_tgt_top",
        "bilingual_ass_src_top",
    )
    for variant in all_variants:
        content, suffix = export_subtitles_variant(segments, variant, title="test")
        assert content.strip()
        assert suffix.startswith(".")


# =============================================================================
# 5. gb_subtitle Display Modes & Language-Aware Font Selection
# =============================================================================


def test_gb_subtitle_display_modes_and_font_hints() -> None:
    bilingual_seg = TranscriptSegment(
        index=0,
        start_ms=0,
        end_ms=3000,
        text="raw ja",
        polished_text="今日はいい天気ですね。",
        translated_text="今天天气真不错呢。",
        language="ja",
    )
    untranslated_seg = TranscriptSegment(
        index=1,
        start_ms=3000,
        end_ms=6000,
        text="まだ翻訳されていません。",
        language="",
    )

    # bilingual_tgt_top -> Chinese TOP (YaHei), Japanese BOTTOM (Yu Gothic UI)
    tgt_top = compute_gb_layout_for_segment(bilingual_seg, mode="bilingual_tgt_top")
    assert tgt_top.is_bilingual is True
    assert tgt_top.lines == ("今天天气真不错呢。",)
    assert tgt_top.secondary_lines == ("今日はいい天気ですね。",)
    assert tgt_top.primary_font_family == GB_PRIMARY_FONT_FAMILY
    assert tgt_top.secondary_font_family == GB_SECONDARY_JA_FONT_FAMILY

    # bilingual_src_top -> Japanese TOP (Yu Gothic UI), Chinese BOTTOM (YaHei)
    src_top = compute_gb_layout_for_segment(bilingual_seg, mode="bilingual_src_top")
    assert src_top.is_bilingual is True
    assert src_top.lines == ("今日はいい天気ですね。",)
    assert src_top.secondary_lines == ("今天天气真不错呢。",)
    assert src_top.primary_font_family == GB_SECONDARY_JA_FONT_FAMILY
    assert src_top.secondary_font_family == GB_PRIMARY_FONT_FAMILY
    ass_src_top = build_mpv_gb_ass_overlay(src_top)
    top_ev, bot_ev = ass_src_top.split("\n")
    assert rf"\fn{GB_SECONDARY_JA_FONT_FAMILY}\b1" in top_ev
    assert rf"\fn{GB_PRIMARY_FONT_FAMILY}\b0" in bot_ev

    # original -> polished Japanese only
    orig = compute_gb_layout_for_segment(bilingual_seg, mode="original")
    assert orig.is_bilingual is False
    assert orig.lines == ("今日はいい天気ですね。",)
    assert orig.primary_font_family == GB_SECONDARY_JA_FONT_FAMILY

    # translation_only -> Chinese only; falls back to source when untranslated!
    trans_only = compute_gb_layout_for_segment(bilingual_seg, mode="translation_only")
    assert trans_only.is_bilingual is False
    assert trans_only.lines == ("今天天气真不错呢。",)
    assert trans_only.primary_font_family == GB_PRIMARY_FONT_FAMILY

    fallback_trans = compute_gb_layout_for_segment(untranslated_seg, mode="translation_only")
    assert fallback_trans.lines == ("まだ翻訳されていません。",)
    assert fallback_trans.primary_font_family == GB_SECONDARY_JA_FONT_FAMILY  # Kana auto-detected!

    assert resolve_segment_display_texts(None, mode="bilingual_tgt_top") == ("", "", "", "")


# =============================================================================
# 6. HttpLlmGatewayClient (MockTransport, Privacy Lock 403, Redaction)
# =============================================================================


def test_http_llm_gateway_client_chat_test_privacy_lock_and_redaction() -> None:
    seen_paths: list[str] = []
    synthetic_secret = "sk-" + "live" + "SecretToken9876543210abcdef"

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path == GATEWAY_LLM_CHAT_PATH:
            if body.get("model") == "blocked-cloud":
                return httpx.Response(
                    403,
                    json={
                        "error": OFFLINE_PRIVACY_ERROR_CODE,
                        "detail": "Offline privacy lock blocked api.example.com",
                        "host": "api.example.com",
                    },
                )
            if body.get("model") == "leaky-error":
                return httpx.Response(
                    502,
                    json={
                        "error": "upstream_http_error",
                        "detail": f"Upstream rejected Bearer {synthetic_secret}",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "content": '{"items": [{"id": 0, "translated": "ok"}]}',
                    "model": body.get("model", ""),
                    "provider_id": body.get("provider_id", ""),
                    "finish_reason": "stop",
                    "latency_ms": 12,
                },
            )
        if request.url.path == GATEWAY_LLM_TEST_PATH:
            if body.get("base_url") == "https://blocked.example.com/v1":
                return httpx.Response(
                    403,
                    json={
                        "error": OFFLINE_PRIVACY_ERROR_CODE,
                        "detail": "Offline privacy lock blocked blocked.example.com",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "message": "Connected (2 model(s) available)",
                    "available_models": ["qwen2.5:14b", "llama3.1:8b"],
                    "latency_ms": 8,
                    "status_code": 200,
                    "is_local_loopback": True,
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(_mock_handler)
    client = HttpLlmGatewayClient("http://127.0.0.1:11480", transport=transport)
    try:
        # 1. Normal chat call
        resp = client.chat(
            LlmChatRequest(
                base_url="http://127.0.0.1:11434/v1",
                model="qwen2.5:14b",
                messages=(LlmChatMessage(role="user", content="hi"),),
            )
        )
        assert resp.model == "qwen2.5:14b"
        assert "translated" in resp.content

        # 2. Normal test_connection call
        test_res = client.test_connection(LlmTestRequest(base_url="http://127.0.0.1:11434/v1", kind="ollama"))
        assert test_res.ok is True
        assert test_res.available_models == ("qwen2.5:14b", "llama3.1:8b")

        # 3. 403 offline_privacy_lock_active surfaces OfflinePrivacyLockError cleanly
        with pytest.raises(OfflinePrivacyLockError) as exc_info:
            client.chat(
                LlmChatRequest(
                    base_url="https://api.example.com/v1",
                    model="blocked-cloud",
                    messages=(LlmChatMessage(role="user", content="hi"),),
                )
            )
        assert exc_info.value.status_code == 403
        assert exc_info.value.is_privacy_blocked is True
        assert OFFLINE_PRIVACY_ERROR_CODE in str(exc_info.value)

        with pytest.raises(OfflinePrivacyLockError):
            client.test_connection(LlmTestRequest(base_url="https://blocked.example.com/v1"))

        # 4. Upstream error secrets are redacted
        with pytest.raises(LlmGatewayError) as err_info:
            client.chat(
                LlmChatRequest(
                    base_url="https://api.example.com/v1",
                    model="leaky-error",
                    messages=(LlmChatMessage(role="user", content="hi"),),
                )
            )
        assert synthetic_secret not in str(err_info.value)
        assert "REDACTED" in str(err_info.value)
    finally:
        client.close()

    assert GATEWAY_LLM_CHAT_PATH in seen_paths
    assert GATEWAY_LLM_TEST_PATH in seen_paths


# =============================================================================
# 7. 2-Stage SubtitleTranslator (Sliding Window, Glossary, Retry, Cancel, Resume, Reflection)
# =============================================================================


def test_parse_aligned_cue_response_strict_validation() -> None:
    # Valid JSON wrapped in markdown fence
    fenced = '```json\n{"items": [{"id": "0", "polished": "A"}, {"id": 1, "polished": "B"}]}\n```'
    parsed = parse_aligned_cue_response(fenced, expected_ids=[0, 1], field_name="polished")
    assert parsed == {0: "A", 1: "B"}

    # Missing ID rejected
    with pytest.raises(ValueError, match="missing ids"):
        parse_aligned_cue_response(
            '{"items": [{"id": 0, "polished": "A"}]}',
            expected_ids=[0, 1],
            field_name="polished",
        )

    # Unexpected context ID rejected
    with pytest.raises(ValueError, match="unexpected ids"):
        parse_aligned_cue_response(
            '{"items": [{"id": 0, "polished": "A"}, {"id": 1, "polished": "B"}, {"id": 99, "polished": "CTX"}]}',
            expected_ids=[0, 1],
            field_name="polished",
        )


def test_translator_two_stage_sliding_window_glossary_reflection_and_retry(tmp_path: Path) -> None:
    db_path = tmp_path / "translator_full.db"
    glossary_entries = [
        GlossaryEntry(
            entry_id="e1",
            glossary_id="g1",
            category=GlossaryCategory.CHARACTER,
            source_term="高松燈",
            reading="たかまつともり",
            target_term="高松灯",
            aliases=("燈ちゃん",),
            notes="角色↔声优：羊宮妃那（羊宫妃那）",
        ),
        GlossaryEntry(
            entry_id="e2",
            glossary_id="g1",
            category=GlossaryCategory.SEIYUU,
            source_term="羊宮妃那",
            reading="ようみやひな",
            target_term="羊宫妃那",
            aliases=("羊ちゃん",),
            notes="配音角色：高松燈",
        ),
    ]

    retry_triggered = {"done": False}
    observed_prev_contexts: list[list[dict[str, object]]] = []
    observed_system_prompts: list[str] = []

    def _fake_chat(req: LlmChatRequest, _call_idx: int) -> LlmChatResponse:
        sys_msg = req.messages[0].content
        observed_system_prompts.append(sys_msg)
        payload = _extract_user_json_from_chat_request(req)
        cues = payload["cues"]
        prev_ctx = payload.get("previous_context", [])
        assert isinstance(cues, list)
        assert isinstance(prev_ctx, list)
        observed_prev_contexts.append(prev_ctx)

        if "阶段一" in sys_msg:
            # Trigger 1 malformed/missing-ID response on the very first polish attempt to verify automatic retry!
            if not retry_triggered["done"] and len(req.messages) == 2:
                retry_triggered["done"] = True
                return LlmChatResponse(content='{"items": [{"id": 0, "polished": "only-one"}]}')
            items = [{"id": c["id"], "polished": f"潤色#{c['id']}:{c['raw']}"} for c in cues]
            return LlmChatResponse(content=json.dumps({"items": items}, ensure_ascii=False))

        if "反思精校" in sys_msg:
            items = [{"id": c["id"], "translated": f"精校#{c['id']}:{c['draft']}"} for c in cues]
            return LlmChatResponse(content=json.dumps({"items": items}, ensure_ascii=False))

        items = [{"id": c["id"], "translated": f"中译#{c['id']}:{c['source']}"} for c in cues]
        return LlmChatResponse(content=json.dumps({"items": items}, ensure_ascii=False))

    client = _FakeLlmGatewayClient(_fake_chat)
    translator = SubtitleTranslator()
    provider = _make_demo_provider()
    snapshots: list[TranslationStateSnapshot] = []
    updated_batches: list[int] = []

    with MediaStore(db_path) as store:
        media_key, _ = _seed_sample_media(store, tmp_path, count=5)

        def _store_ctx():
            return _NullContext(store)

        final = translator.translate_media(
            media_key=media_key,
            provider=provider,
            options=TranslationOptions(
                provider_id=provider.provider_id,
                model=provider.model,
                mode="polish_and_translate",
                prompt_style="anime_radio",
                batch_size=2,
                context_window=2,
                enable_reflection=True,
            ),
            client=client,
            store_context=_store_ctx,
            glossary_entries=glossary_entries,
            on_state_change=snapshots.append,
            on_segments_updated=lambda _mk, segs: updated_batches.append(len(segs)),
        )

        assert final.active is False
        assert final.cancelled is False
        assert final.failed_batch_indices == ()
        assert final.completed_batches == 3
        assert final.total_batches == 3
        assert final.completed_segments == 5
        assert final.total_segments == 5
        assert retry_triggered["done"] is True
        assert store.get_media_translation_meta(media_key) == ("ja", "completed", "qwen2.5:14b")

        # Verify glossary compact formatting with 角色↔声优 notes and aliases was injected!
        assert any("高松燈" in s and "角色↔声优：羊宮妃那" in s and "羊ちゃん" in s for s in observed_system_prompts)

        # Verify sliding-window previous_context on Batch 2 carries freshly polished & translated cues from Batch 1!
        non_empty_contexts = [ctx for ctx in observed_prev_contexts if ctx]
        assert non_empty_contexts
        assert any(any(str(item.get("source", "")).startswith("潤色#") for item in ctx) for ctx in non_empty_contexts)
        assert any(
            any(str(item.get("translated", "")).startswith("精校#") for item in ctx) for ctx in non_empty_contexts
        )

        # Verify all 5 segments persisted both Stage-1 polish and Stage-2+reflection translation.
        persisted = store.get_segments(media_key)
        assert len(persisted) == 5
        for seg in persisted:
            assert seg.polished_text.startswith(f"潤色#{seg.index}:")
            assert seg.translated_text.startswith(f"精校#{seg.index}:中译#{seg.index}:潤色#{seg.index}:")
        assert len(updated_batches) >= 6  # streaming writeback after each batch's polish & translate


def test_translator_cancel_resume_failed_batch_retry_partial_and_privacy_lock(tmp_path: Path) -> None:
    db_path = tmp_path / "translator_edge_cases.db"
    provider = _make_demo_provider()
    translator = SubtitleTranslator()

    with MediaStore(db_path) as store:
        media_key, _ = _seed_sample_media(store, tmp_path, count=6)

        def _store_ctx():
            return _NullContext(store)

        # 1. Cancel after batch 0 commits -> batch 0 survives in DB, batches 1 & 2 remain untouched.
        cancel_ev = threading.Event()

        def _cancel_after_batch0(req: LlmChatRequest, _idx: int) -> LlmChatResponse:
            payload = _extract_user_json_from_chat_request(req)
            cues = payload["cues"]
            assert isinstance(cues, list)
            if any(c["id"] == 1 for c in cues):
                # Trigger cancel right after batch 0 finishes returning!
                cancel_ev.set()
            items = [{"id": c["id"], "translated": f"T1#{c['id']}"} for c in cues]
            return LlmChatResponse(content=json.dumps({"items": items}, ensure_ascii=False))

        # Use polish_only first on batch 0 then cancel via translate_only to test clean cancellation boundary.
        # Even simpler: cancel inside on_segments_updated right after batch 0 commits!
        cancel_ev.clear()

        def _simple_translate(req: LlmChatRequest, _idx: int) -> LlmChatResponse:
            payload = _extract_user_json_from_chat_request(req)
            cues = payload["cues"]
            assert isinstance(cues, list)
            items = [{"id": c["id"], "translated": f"TR#{c['id']}"} for c in cues]
            return LlmChatResponse(content=json.dumps({"items": items}, ensure_ascii=False))

        cancel_client = _FakeLlmGatewayClient(_simple_translate)
        snap_cancelled = translator.translate_media(
            media_key=media_key,
            provider=provider,
            options=TranslationOptions(mode="translate_only", batch_size=2, context_window=1),
            client=cancel_client,
            store_context=_store_ctx,
            cancel_event=cancel_ev,
            on_segments_updated=lambda _mk, _segs: cancel_ev.set(),
        )
        assert snap_cancelled.cancelled is True
        assert snap_cancelled.completed_batches == 1
        assert snap_cancelled.completed_segments == 2
        assert store.get_media_translation_meta(media_key)[1] == "cancelled"
        segs_after_cancel = store.get_segments(media_key)
        assert segs_after_cancel[0].translated_text == "TR#0"
        assert segs_after_cancel[1].translated_text == "TR#1"
        assert segs_after_cancel[2].translated_text == ""

        # 2. Resume unfinished with batch 1 failing (both attempts invalid JSON) while batch 2 succeeds!
        def _fail_batch1(req: LlmChatRequest, _idx: int) -> LlmChatResponse:
            payload = _extract_user_json_from_chat_request(req)
            cues = payload["cues"]
            assert isinstance(cues, list)
            ids = [c["id"] for c in cues]
            if 2 in ids:
                return LlmChatResponse(content="NOT VALID JSON AT ALL")
            items = [{"id": c["id"], "translated": f"RESUMED#{c['id']}"} for c in cues]
            return LlmChatResponse(content=json.dumps({"items": items}, ensure_ascii=False))

        resume_client = _FakeLlmGatewayClient(_fail_batch1)
        snap_partial = translator.translate_media(
            media_key=media_key,
            provider=provider,
            options=TranslationOptions(mode="translate_only", batch_size=2, context_window=1, resume_unfinished=True),
            client=resume_client,
            store_context=_store_ctx,
        )
        assert snap_partial.cancelled is False
        assert snap_partial.failed_batch_indices == (1,)
        assert snap_partial.completed_batches == 2  # batch 0 skipped (already done) + batch 2 succeeded
        assert store.get_media_translation_meta(media_key)[1] == "partial"
        # Batch 0 was NOT re-sent to LLM!
        sent_cue_ids = [
            c["id"]
            for req in resume_client.chat_requests
            for c in _extract_user_json_from_chat_request(req)["cues"]  # type: ignore[index]
        ]
        assert 0 not in sent_cue_ids and 1 not in sent_cue_ids
        assert 4 in sent_cue_ids and 5 in sent_cue_ids

        # 3. Retry ONLY failed batch 1 -> completes seamlessly!
        retry_client = _FakeLlmGatewayClient(_simple_translate)
        snap_retried = translator.translate_media(
            media_key=media_key,
            provider=provider,
            options=TranslationOptions(mode="translate_only", batch_size=2, context_window=2, resume_unfinished=False),
            client=retry_client,
            store_context=_store_ctx,
            only_batch_indices=snap_partial.failed_batch_indices,
        )
        assert snap_retried.failed_batch_indices == ()
        assert snap_retried.completed_batches == 1
        assert len(retry_client.chat_requests) == 1
        assert store.get_media_translation_meta(media_key)[1] == "completed"
        assert store.get_segments(media_key)[2].translated_text == "TR#2"
        assert store.get_segments(media_key)[3].translated_text == "TR#3"

        # 4. Partial target_indices re-translation updates ONLY targeted segment [3] with context [1, 2]!
        partial_client = _FakeLlmGatewayClient(
            lambda req, _idx: LlmChatResponse(
                content=json.dumps(
                    {
                        "items": [
                            {"id": c["id"], "translated": f"RETRANS#{c['id']}"}
                            for c in _extract_user_json_from_chat_request(req)["cues"]  # type: ignore[index]
                        ]
                    },
                    ensure_ascii=False,
                )
            )
        )
        snap_target = translator.translate_media(
            media_key=media_key,
            provider=provider,
            options=TranslationOptions(
                mode="translate_only",
                prompt_style="general",
                batch_size=2,
                context_window=2,
                target_indices=(3,),
                resume_unfinished=False,
            ),
            client=partial_client,
            store_context=_store_ctx,
        )
        assert snap_target.failed_batch_indices == ()
        assert len(partial_client.chat_requests) == 1
        sent_payload = _extract_user_json_from_chat_request(partial_client.chat_requests[0])
        assert [c["id"] for c in sent_payload["cues"]] == [3]  # type: ignore[index]
        assert [c["id"] for c in sent_payload["previous_context"]] == [1, 2]  # type: ignore[index]
        segs_after_partial = store.get_segments(media_key)
        assert segs_after_partial[3].translated_text == "RETRANS#3"
        assert segs_after_partial[2].translated_text == "TR#2"

        # 5. Offline privacy lock 403 aborts immediately on batch 0 without retrying or hitting batch 1!
        def _privacy_blocked(_req: LlmChatRequest, _idx: int) -> LlmChatResponse:
            raise OfflinePrivacyLockError("blocked api.openai.com")

        blocked_client = _FakeLlmGatewayClient(_privacy_blocked)
        snap_blocked = translator.translate_media(
            media_key=media_key,
            provider=provider,
            options=TranslationOptions(mode="polish_only", batch_size=2, resume_unfinished=False),
            client=blocked_client,
            store_context=_store_ctx,
        )
        assert snap_blocked.active is False
        assert snap_blocked.failed_batch_indices == (0,)
        assert OFFLINE_PRIVACY_ERROR_CODE in snap_blocked.error_message
        assert len(blocked_client.chat_requests) == 1  # zero wasted calls to batch 1/2!


# =============================================================================
# 8. SubtitleStudioController End-to-End Orchestration & Deletion Safety
# =============================================================================


def test_controller_bilingual_orchestration_edit_revert_export_and_delete_guard(tmp_path: Path) -> None:
    paths = resolve_paths(channel="wield-dev-test", env={"WIELD_HOME": str(tmp_path / "wield-home")})
    cfg_mgr = ConfigManager(paths.config / "config.toml")
    provider = _make_demo_provider()
    cfg = WieldConfig(
        llm=LlmConfig(
            default_translation_provider_id=provider.provider_id,
            batch_size=2,
            context_window=1,
            translation_mode="polish_and_translate",
            prompt_style="anime_radio",
            providers=[provider],
        )
    )
    cfg_mgr.save(cfg)

    db_path = paths.workspace / "workspace.db"
    mstore = MediaStore(db_path)
    gstore = GlossaryStore(db_path)
    ctrl: SubtitleStudioController | None = None
    try:
        media_key, media_file = _seed_sample_media(mstore, tmp_path, count=4)
        gset = gstore.create_glossary("声优电台术语表")
        gstore.add_entry(
            gset.glossary_id,
            source_term="高松燈",
            target_term="高松灯",
            category=GlossaryCategory.CHARACTER,
            notes="角色↔声优：羊宮妃那",
        )
        gstore.bind_glossary("media", media_key, gset.glossary_id)

        fail_batch_once = {"failed": False}

        def _ctrl_chat(req: LlmChatRequest, _idx: int) -> LlmChatResponse:
            sys_msg = req.messages[0].content
            payload = _extract_user_json_from_chat_request(req)
            cues = payload["cues"]
            assert isinstance(cues, list)
            ids = [c["id"] for c in cues]
            if "阶段一" in sys_msg:
                if 2 in ids and not fail_batch_once["failed"]:
                    fail_batch_once["failed"] = True
                    raise LlmGatewayError("transient upstream timeout", status_code=504, error_code="upstream_timeout")
                items = [{"id": c["id"], "polished": f"P#{c['id']}:{c['raw']}"} for c in cues]
                return LlmChatResponse(content=json.dumps({"items": items}, ensure_ascii=False))
            items = [{"id": c["id"], "translated": f"Z#{c['id']}:{c['source']}"} for c in cues]
            return LlmChatResponse(content=json.dumps({"items": items}, ensure_ascii=False))

        fake_client = _FakeLlmGatewayClient(_ctrl_chat)
        ctrl = SubtitleStudioController(
            media_store=mstore,
            glossary_store=gstore,
            config_manager=cfg_mgr,
            paths=paths,
            player=MockMediaPlayerBackend(default_duration_ms=20_000),
            llm_client=fake_client,
        )
        assert ctrl.llm_client is fake_client

        # Display mode persistence round-trip
        assert ctrl.subtitle_display_mode == "bilingual_tgt_top"
        assert ctrl.set_subtitle_display_mode("bilingual_src_top", persist_config=True) == "bilingual_src_top"
        assert cfg_mgr.load().subtitle_studio.subtitle_display_mode == "bilingual_src_top"
        with pytest.raises(ValueError):
            ctrl.set_subtitle_display_mode("invalid_mode")  # type: ignore[arg-type]

        # Open media & subscribe to listeners
        assert ctrl.open_media(media_key) is not None
        state_events: list[TranslationStateSnapshot] = []
        seg_updates: list[tuple[str, list[TranscriptSegment]]] = []
        ctrl.add_translation_state_listener(state_events.append)
        ctrl.add_segments_updated_listener(lambda mk, segs: seg_updates.append((mk, segs)))

        # Start translation: batch 0 succeeds, batch 1 fails transiently -> partial with failed_batch_indices=(1,)
        assert ctrl.start_translation() is True
        assert ctrl.wait_for_translation(timeout_sec=5.0) is True
        assert ctrl.translation_state.active is False
        assert ctrl.translation_state.failed_batch_indices == (1,)
        assert len(state_events) >= 2
        assert len(seg_updates) >= 1
        assert any("高松燈" in r.messages[0].content for r in fake_client.chat_requests)

        # Retry failed batches -> batch 1 completes!
        assert ctrl.retry_failed_translation_batches() is True
        assert ctrl.wait_for_translation(timeout_sec=5.0) is True
        assert ctrl.translation_state.failed_batch_indices == ()
        assert all(seg.has_polish and seg.has_translation for seg in ctrl.current_segments)

        # Partial retranslate segment [1]
        assert ctrl.retranslate_segments([1], options=TranslationOptions(mode="translate_only")) is True
        assert ctrl.wait_for_translation(timeout_sec=5.0) is True
        assert ctrl.translation_state.failed_batch_indices == ()

        # Inline edit segment [0] -> updates DB, FTS5, in-memory segments, and fires listener
        before_updates = len(seg_updates)
        edited = ctrl.edit_segment_text(0, polished_text="手動修正日文。", translated_text="手动精修中文。")
        assert edited is not None
        assert ctrl.current_segments[0].polished_text == "手動修正日文。"
        assert ctrl.current_segments[0].translated_text == "手动精修中文。"
        assert len(seg_updates) == before_updates + 1
        assert len(ctrl.search_all_subtitles("手动精修中文")) == 1

        # Export all bilingual SRT/ASS variants
        bi_srt_path = ctrl.export_current_subtitles(fmt="bilingual_srt_tgt_top")
        bi_ass_path = ctrl.export_current_subtitles(fmt="bilingual_ass_src_top")
        assert bi_srt_path.is_file()
        assert "手动精修中文。\n手動修正日文。" in bi_srt_path.read_text(encoding="utf-8")
        assert bi_ass_path.is_file()
        assert "[V4+ Styles]" in bi_ass_path.read_text(encoding="utf-8")

        # Revert segment [0] to raw -> clears polished & translated and refreshes FTS5
        reverted = ctrl.revert_segment_to_raw(0)
        assert reverted is not None
        assert reverted.polished_text == "" and reverted.translated_text == ""
        assert ctrl.current_segments[0].translated_text == ""
        assert ctrl.search_all_subtitles("手动精修中文") == []

        # Mid-translation deletion guard: deleting a media file while translation is in-flight must stop cleanly!
        in_flight = threading.Event()
        release_flight = threading.Event()

        def _blocking_chat(req: LlmChatRequest, _idx: int) -> LlmChatResponse:
            in_flight.set()
            release_flight.wait(timeout=3.0)
            payload = _extract_user_json_from_chat_request(req)
            cues = payload["cues"]
            assert isinstance(cues, list)
            items = [{"id": c["id"], "translated": f"LATE#{c['id']}"} for c in cues]
            return LlmChatResponse(content=json.dumps({"items": items}, ensure_ascii=False))

        ctrl.set_llm_client(_FakeLlmGatewayClient(_blocking_chat))
        started_del = ctrl.start_translation(
            media_key,
            options=TranslationOptions(mode="translate_only", resume_unfinished=False),
        )
        assert started_del is True
        assert in_flight.wait(timeout=2.0) is True

        # Unblock worker slightly after delete_source_files requests cancel so we exercise live cancellation + delete.
        timer = threading.Timer(0.05, release_flight.set)
        timer.start()
        try:
            summary = ctrl.delete_source_files(
                [media_key],
                trash_handler=lambda p: TrashResult(ok=True, trashed_path=str(p)),
            )
        finally:
            timer.cancel()
            release_flight.set()

        assert summary.deleted_count == 1
        assert summary.failed_count == 0
        assert ctrl.wait_for_translation(timeout_sec=3.0) is True
        assert ctrl.translation_state.active is False
        assert ctrl.current_media_key is None
        assert mstore.get_media_file(media_key) is None
        assert media_file.exists()  # synthetic trash handler didn't touch disk
    finally:
        if ctrl is not None:
            ctrl.close()
        gstore.close()
        mstore.close()


def test_controller_close_aborts_owned_client_and_scopes_failed_retries_per_media(tmp_path: Path) -> None:
    import time

    paths = resolve_paths(channel="wield-dev-test", env={"WIELD_HOME": str(tmp_path / "wield-home")})
    cfg_mgr = ConfigManager(paths.config / "config.toml")
    provider = _make_demo_provider()
    cfg_mgr.save(
        WieldConfig(
            llm=LlmConfig(
                default_translation_provider_id=provider.provider_id,
                batch_size=2,
                context_window=1,
                translation_mode="translate_only",
                prompt_style="anime_radio",
                providers=[provider],
            )
        )
    )

    db_path = paths.workspace / "workspace.db"
    mstore = MediaStore(db_path)
    gstore = GlossaryStore(db_path)
    ctrl: SubtitleStudioController | None = None
    try:
        dir_a = tmp_path / "a"
        dir_b = tmp_path / "b"
        dir_a.mkdir(parents=True, exist_ok=True)
        dir_b.mkdir(parents=True, exist_ok=True)
        media_a, _ = _seed_sample_media(mstore, dir_a, count=4)
        media_b, _ = _seed_sample_media(mstore, dir_b, count=2)

        def _fail_batch1(req: LlmChatRequest, _idx: int) -> LlmChatResponse:
            payload = _extract_user_json_from_chat_request(req)
            cues = payload["cues"]
            assert isinstance(cues, list)
            ids = [c["id"] for c in cues]
            if 2 in ids:
                raise LlmGatewayError("forced batch 1 failure", status_code=502, error_code="upstream_error")
            items = [{"id": c["id"], "translated": f"T#{c['id']}"} for c in cues]
            return LlmChatResponse(content=json.dumps({"items": items}, ensure_ascii=False))

        ctrl = SubtitleStudioController(
            media_store=mstore,
            glossary_store=gstore,
            config_manager=cfg_mgr,
            paths=paths,
            player=MockMediaPlayerBackend(default_duration_ms=20_000),
            llm_client=_FakeLlmGatewayClient(_fail_batch1),
        )
        assert ctrl.open_media(media_a) is not None
        assert ctrl.start_translation(media_a) is True
        assert ctrl.wait_for_translation(timeout_sec=5.0) is True
        assert ctrl.translation_state_for_media(media_a).failed_batch_indices == (1,)

        # Switching to Media B must NOT inherit Media A's failed batches or trigger Media A retry!
        assert ctrl.open_media(media_b) is not None
        assert ctrl.translation_state_for_media(media_b).failed_batch_indices == ()
        assert ctrl.retry_failed_translation_batches(None) is False

        # Switching back to Media A restores its per-media failed batch state; deleting transcript clears it!
        assert ctrl.open_media(media_a) is not None
        assert ctrl.translation_state_for_media(media_a).failed_batch_indices == (1,)
        assert ctrl.clear_media_transcript(media_a) > 0
        assert ctrl.translation_state_for_media(media_a).failed_batch_indices == ()

        # Verify controller.close() closes owned LLM client BEFORE waiting & suppresses post-close callbacks.
        entered_chat = threading.Event()
        unblock_chat = threading.Event()
        close_order: list[str] = []

        class _OwnedBlockingClient:
            def __init__(self) -> None:
                self.closed = False

            def chat(self, request: LlmChatRequest) -> LlmChatResponse:
                del request
                entered_chat.set()
                unblock_chat.wait(timeout=4.0)
                close_order.append("chat_exited")
                raise LlmGatewayError("client closed during teardown", status_code=502)

            def test_connection(self, request: LlmTestRequest) -> LlmTestResponse:
                del request
                return LlmTestResponse(ok=True)

            def close(self) -> None:
                self.closed = True
                close_order.append("client_closed")
                unblock_chat.set()

        owned_client = _OwnedBlockingClient()
        ctrl.set_llm_client(owned_client, owned=True)
        assert ctrl.open_media(media_b) is not None

        post_close_events: list[str] = []
        closing_started = False
        ctrl.add_translation_state_listener(lambda _s: post_close_events.append("state") if closing_started else None)
        ctrl.add_segments_updated_listener(lambda _m, _s: post_close_events.append("segs") if closing_started else None)
        ctrl.add_library_listener(lambda: post_close_events.append("lib") if closing_started else None)
        ctrl.add_error_listener(lambda _e: post_close_events.append("err") if closing_started else None)

        assert ctrl.start_translation(
            media_b, options=TranslationOptions(mode="translate_only", resume_unfinished=False)
        )
        assert entered_chat.wait(timeout=2.0) is True

        closing_started = True
        t0 = time.monotonic()
        ctrl.close()
        elapsed = time.monotonic() - t0
        ctrl = None

        assert owned_client.closed is True
        assert close_order and close_order[0] == "client_closed"
        assert elapsed < 1.0, f"controller.close() should abort owned LLM client immediately, took {elapsed:.2f}s"
        assert post_close_events == []
    finally:
        if ctrl is not None:
            ctrl.close()
        gstore.close()
        mstore.close()


class _NullContext:
    def __init__(self, value: MediaStore) -> None:
        self._value = value

    def __enter__(self) -> MediaStore:
        return self._value

    def __exit__(self, *_exc: object) -> None:
        return None
