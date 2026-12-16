"""Pure-Python unit tests for `workspace.db` `v1 -> v2` migration and `GlossaryStore`."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import sys

import pytest

from wield.core.db import (
    LATEST_SCHEMA_VERSION,
    SCHEMA_V1_STATEMENTS,
    SchemaMigration,
    SchemaMigrationError,
    close_workspace_connection,
    get_schema_version,
    migrate_workspace_db,
    open_workspace_connection,
    write_transaction,
)
from wield.core.glossary_store import GlossaryStore
from wield.core.media_store import MediaStore, compute_media_key
from wield.sdk.glossary_types import GlossaryCategory, GlossaryEntry
from wield.sdk.media_types import AsrEngineKind, TranscriptSegment, TranscriptStatus


def test_glossary_store_imports_without_pyside6() -> None:
    assert "PySide6" not in sys.modules


def test_workspace_db_v1_to_v2_migration_preserves_existing_media_and_subtitles(tmp_path: Path) -> None:
    db_path = tmp_path / "workspace.db"
    sample_mp4 = tmp_path / "radio_ep01.mp4"
    sample_mp4.write_bytes(b"synthetic-radio-video")

    # 1. Simulate a pre-existing v1 workspace.db created before Issue #54.
    v1_only = (
        SchemaMigration(
            version=1,
            description="v1 baseline",
            statements=SCHEMA_V1_STATEMENTS,
        ),
    )
    conn = open_workspace_connection(db_path)
    try:
        assert migrate_workspace_db(conn, migrations=v1_only) == 1
        assert get_schema_version(conn) == 1
        media_store = MediaStore(conn, owns_connection=False)
        entry = media_store.register_media_file(sample_mp4)
        media_store.begin_transcription(entry.media_key, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
        media_store.append_segments(
            entry.media_key,
            [TranscriptSegment(index=0, start_ms=0, end_ms=3000, text="保留既有普通话字幕索引内容。")],
        )
        media_store.finish_transcription(entry.media_key, TranscriptStatus.COMPLETED, duration_ms=3000)
        assert get_schema_version(conn) == 1
    finally:
        close_workspace_connection(conn, checkpoint=True)

    # 2. Opening GlossaryStore migrates v1 -> latest schema seamlessly with zero data loss.
    with GlossaryStore(db_path) as gstore:
        assert get_schema_version(gstore.connection) == LATEST_SCHEMA_VERSION == 4
        # Idempotent re-migration remains at LATEST_SCHEMA_VERSION.
        assert migrate_workspace_db(gstore.connection) == LATEST_SCHEMA_VERSION

        gset = gstore.create_glossary("MyGO 术语集", source_provider="bangumi", source_refs=("bgm:subject:428735",))
        gstore.add_entry(
            gset.glossary_id, source_term="高松燈", target_term="高松灯", category=GlossaryCategory.CHARACTER
        )

    # 3. Verify pre-existing media_files, transcript_segments, and FTS5 hits survived 100% intact!
    with MediaStore(db_path) as mstore:
        loaded = mstore.get_media_file(entry.media_key)
        assert loaded is not None
        assert loaded.transcript_status is TranscriptStatus.COMPLETED
        assert loaded.segment_count == 1
        assert len(mstore.search_subtitles("普通话字幕")) == 1


def test_glossary_store_crud_smart_dedup_merge_and_cascade_bindings(tmp_path: Path) -> None:
    db_path = tmp_path / "glossary_crud.db"
    with GlossaryStore(db_path) as store:
        g1 = store.create_glossary("番剧A", description="初始描述")
        assert g1.entry_count == 0
        assert g1.enabled_entry_count == 0

        # Rename & validation
        g1 = store.rename_glossary(g1.glossary_id, "迷子与母鸡卡联合术语集")
        assert g1.name == "迷子与母鸡卡联合术语集"
        with pytest.raises(ValueError):
            store.rename_glossary(g1.glossary_id, "   ")
        with pytest.raises(KeyError):
            store.rename_glossary("glos:missing", "nope")

        # Add manual entry and customize target_term + disable it
        e_manual = store.add_entry(
            g1.glossary_id,
            source_term="羊宮妃那",
            category=GlossaryCategory.SEIYUU,
            target_term="小羊（手动译名）",
            aliases=("羊ちゃん",),
            notes="配音角色：高松燈",
            enabled=False,
        )
        assert e_manual.enabled is False

        # Smart dedup bulk_merge_entries from subject 1 + subject 2:
        # - Same (source_term, category) preserves manual target_term & enabled=False, fills missing reading,
        #   unions aliases, and appends distinct notes!
        res = store.bulk_merge_entries(
            g1.glossary_id,
            [
                GlossaryEntry(
                    category=GlossaryCategory.SEIYUU,
                    source_term="羊宮妃那",
                    reading="ようみや ひな",
                    target_term="羊宫妃那",  # must NOT overwrite manual target_term!
                    aliases=("羊ちゃん", "ひなちゃん", "Youmiya Hina"),
                    notes="配音角色：山田杏奈",
                    enabled=True,  # must NOT overwrite manual enabled=False!
                    source_provider="bangumi",
                    source_ref="bgm:person:4001",
                ),
                GlossaryEntry(
                    category=GlossaryCategory.CHARACTER,
                    source_term="高松燈",
                    reading="たかまつ ともり",
                    target_term="高松灯",
                    aliases=("ともりん",),
                    notes="主角；CV: 羊宮妃那",
                    source_provider="bangumi",
                    source_ref="bgm:character:1001",
                ),
                GlossaryEntry(
                    category=GlossaryCategory.WORK,
                    source_term="BanG Dream! It's MyGO!!!!!",
                    target_term="迷途之子",
                    aliases=("マイゴ",),
                    source_provider="bangumi",
                    source_ref="bgm:subject:428735",
                ),
            ],
            source_refs=("bgm:subject:428735", "bgm:subject:444198"),
            source_provider="bangumi",
        )
        assert res.added == 2
        assert res.updated == 1
        assert res.skipped == 0
        assert res.total_entries == 3

        # Re-merging identical entries skips all 3 cleanly!
        res_dup = store.bulk_merge_entries(
            g1.glossary_id,
            [
                GlossaryEntry(
                    category=GlossaryCategory.CHARACTER,
                    source_term="高松燈",
                    reading="たかまつ ともり",
                    target_term="高松灯",
                    aliases=("ともりん",),
                    notes="主角；CV: 羊宮妃那",
                )
            ],
        )
        assert res_dup.added == 0
        assert res_dup.updated == 0
        assert res_dup.skipped == 1

        merged_seiyuu = store.get_entry(e_manual.entry_id)
        assert merged_seiyuu is not None
        assert merged_seiyuu.target_term == "小羊（手动译名）"
        assert merged_seiyuu.enabled is False
        assert merged_seiyuu.reading == "ようみや ひな"
        assert merged_seiyuu.aliases == ("羊ちゃん", "ひなちゃん", "Youmiya Hina")
        assert "高松燈" in merged_seiyuu.notes and "山田杏奈" in merged_seiyuu.notes

        refreshed_g1 = store.get_glossary(g1.glossary_id)
        assert refreshed_g1 is not None
        assert refreshed_g1.entry_count == 3
        assert refreshed_g1.enabled_entry_count == 2
        assert refreshed_g1.source_refs == ("bgm:subject:428735", "bgm:subject:444198")

        # Category, search, and batch enable/disable
        assert len(store.list_entries(g1.glossary_id, category=GlossaryCategory.CHARACTER)) == 1
        assert len(store.list_entries(g1.glossary_id, search_query="ひなちゃん")) == 1
        assert len(store.list_entries(g1.glossary_id, only_enabled=True)) == 2
        assert store.set_all_entries_enabled(g1.glossary_id, True) == 3
        assert len(store.list_entries(g1.glossary_id, only_enabled=True)) == 3

        # Bindings: media-scoped precedes root-scoped & deduplicates cleanly
        g2 = store.create_glossary("通用电台词表")
        store.add_entry(
            g2.glossary_id, source_term="ラジオリスナー", target_term="电台听众", category=GlossaryCategory.CUSTOM
        )

        b_root1 = store.bind_glossary("root", "root:anime", g2.glossary_id, priority=0)
        b_root2 = store.bind_glossary("root", "root:anime", g1.glossary_id, priority=1)
        b_media = store.bind_glossary("media", "sha256:ep01", g1.glossary_id, priority=0)
        # Idempotent upsert keeps same binding_id & updates priority
        b_media_again = store.bind_glossary("media", "sha256:ep01", g1.glossary_id, priority=0)
        assert b_media_again.binding_id == b_media.binding_id
        assert b_root1.scope_kind == "root" and b_root2.scope_kind == "root"

        effective = store.list_effective_glossaries_for_media("sha256:ep01", root_id="root:anime")
        assert [g.glossary_id for g in effective] == [g1.glossary_id, g2.glossary_id]
        eff_entries = store.get_effective_entries_for_media("sha256:ep01", root_id="root:anime")
        assert len(eff_entries) == 4

        # Deleting glossary cascades both glossary_entries and media_glossary_bindings!
        assert store.delete_glossary(g1.glossary_id) is True
        assert store.get_glossary(g1.glossary_id) is None
        assert store.list_entries(g1.glossary_id) == []
        assert store.list_bindings(glossary_id=g1.glossary_id) == []
        assert [
            g.glossary_id for g in store.list_effective_glossaries_for_media("sha256:ep01", root_id="root:anime")
        ] == [g2.glossary_id]

        # Foreign key integrity rejects orphan entry inserts
        with pytest.raises(sqlite3.IntegrityError):
            store.connection.execute(
                """
                INSERT INTO glossary_entries (entry_id, glossary_id, category, source_term, created_at, updated_at)
                VALUES ('ent:orphan', 'glos:missing', 'custom', 'x', '2026-12-08T00:00:00Z', '2026-12-08T00:00:00Z')
                """
            )


def test_media_and_root_delete_triggers_clean_orphan_bindings_and_reject_future_schema(tmp_path: Path) -> None:
    """Deleting media_files/library_roots cascades bindings via triggers; future user_version is rejected."""
    db_path = tmp_path / "triggers.db"
    lib_dir = tmp_path / "anime"
    lib_dir.mkdir()
    ep = lib_dir / "ep01.mp4"
    ep.write_bytes(b"mp4")

    with MediaStore(db_path) as mstore, GlossaryStore(db_path) as gstore:
        scan = mstore.scan_directory(lib_dir, label="Anime")
        media_key = compute_media_key(ep.resolve())
        assert mstore.get_media_file(media_key) is not None

        gset = gstore.create_glossary("触发器清理测试")
        gstore.bind_glossary("media", media_key, gset.glossary_id)
        gstore.bind_glossary("root", scan.root_id, gset.glossary_id)
        assert len(gstore.list_bindings(scope_kind="media", scope_key=media_key)) == 1
        assert len(gstore.list_bindings(scope_kind="root", scope_key=scan.root_id)) == 1

        # Deleting the media file removes its media-scoped binding automatically.
        assert mstore.delete_media_file(media_key) is True
        assert gstore.list_bindings(scope_kind="media", scope_key=media_key) == []
        # Root binding remains intact until the root is removed.
        assert len(gstore.list_bindings(scope_kind="root", scope_key=scan.root_id)) == 1

        # Removing the library root removes its root-scoped binding automatically.
        assert mstore.remove_library_root(scan.root_id) is True
        assert gstore.list_bindings(scope_kind="root", scope_key=scan.root_id) == []

    # Passing an existing connection with user_version > LATEST_SCHEMA_VERSION must raise SchemaMigrationError.
    future_conn = open_workspace_connection(":memory:")
    try:
        with write_transaction(future_conn) as cur:
            cur.execute(f"PRAGMA user_version = {LATEST_SCHEMA_VERSION + 5};")
        with pytest.raises(SchemaMigrationError, match="refusing to downgrade"):
            GlossaryStore(future_conn, owns_connection=False)
    finally:
        future_conn.close()
