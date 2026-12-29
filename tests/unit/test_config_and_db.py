"""Quiet pure-Python unit tests for `wield.core.config`, `wield.core.db`, and `wield.core.media_store`.

Covers:
- Atomic comment-preserving TOML configuration round-trip & corruption backup recovery
- Optional `watchfiles` external-edit hot reload without self-write feedback loops
- Windows SQLite WAL pragmas, `PRAGMA user_version` migrations, `BEGIN IMMEDIATE` concurrency,
  cascade cleanup, and graceful `PRAGMA wal_checkpoint(TRUNCATE)` close
- Incremental directory scanning preserving transcripts across rescans
- Streaming ASR segment persistence, `find_segment_at_ms`, and SRT/TXT export
- Single-file & cross-file Mandarin Chinese substring FTS5 search (with adversarial traps)
- 10,000-row synthetic recording index & paginated query performance benchmark (<1s)
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import sys
import threading
import time

import pytest

from wield.core.config import (
    AsrConfig,
    ConfigManager,
    CustomLlmModelEntry,
    GatewayApiConfig,
    LlmConfig,
    ReadonlyModelMountEntry,
    SubtitleStudioConfig,
    WieldConfig,
    config_path_for,
    load_config,
    load_config_with_status,
    render_config_toml,
    save_config,
    update_config,
)
from wield.core.db import (
    LATEST_SCHEMA_VERSION,
    SCHEMA_V1_STATEMENTS,
    SCHEMA_V2_STATEMENTS,
    SCHEMA_V3_STATEMENTS,
    SchemaMigration,
    SchemaMigrationError,
    build_fts5_match_query,
    close_workspace_connection,
    get_schema_version,
    init_workspace_db,
    is_sqlite_busy_error,
    migrate_workspace_db,
    open_workspace_connection,
    read_connection_pragmas,
    tokenize_for_fts5,
    workspace_db_path_for,
    write_transaction,
)
from wield.core.media_store import (
    MediaStore,
    ScannedMediaRecord,
    compute_media_key,
    export_srt,
    export_txt,
    find_segment_in_list,
    format_srt_timestamp,
)
from wield.core.paths import atomic_write_text, resolve_paths
from wield.sdk.media_types import (
    AsrEngineKind,
    TranscriptSegment,
    TranscriptStatus,
    TranscriptToken,
)


def test_storage_modules_import_without_pyside6() -> None:
    """Core config, DB, and media store must remain 100% headless with zero Qt or heavy UI/markdown deps."""
    import ast

    assert "PySide6" not in sys.modules
    assert "markdown_it" not in sys.modules
    assert "ziamath" not in sys.modules
    assert "latex2mathml" not in sys.modules

    forbidden_roots = {"PySide6", "markdown_it", "ziamath", "ziafont", "latex2mathml", "pygments"}
    core_dir = Path(__file__).resolve().parents[2] / "packages" / "wield-app" / "src" / "wield" / "core"
    for filename in ("config.py", "db.py"):
        tree = ast.parse((core_dir / filename).read_text(encoding="utf-8"), filename=filename)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden_roots
                    assert alias.name != "wield.core.vault"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert mod.split(".")[0] not in forbidden_roots
                assert mod != "wield.core.vault"


def test_config_defaults_and_channel_paths(tmp_path: Path) -> None:
    paths = resolve_paths(channel="wield-sandbox", env={"WIELD_HOME": str(tmp_path / "home")})
    cfg_path = config_path_for(paths)
    db_path = workspace_db_path_for(paths)
    assert cfg_path == paths.config / "config.toml"
    assert db_path == paths.workspace / "workspace.db"

    result = load_config_with_status(cfg_path)
    assert not result.existed
    assert not result.recovered
    assert result.backup_path is None
    assert not cfg_path.exists()

    cfg = result.config
    assert cfg.theme == "system"
    assert cfg.privacy_lock is False
    assert cfg.models_dir == ""
    assert cfg.custom_hf_endpoint == ""
    assert cfg.custom_download_urls == {}
    assert cfg.tool_paths == {}
    assert cfg.asr == AsrConfig(
        default_engine="sensevoice",
        default_model_id="sensevoice-small-int8",
        language="zh",
        vad_enabled=True,
        num_threads=4,
    )
    assert cfg.subtitle_studio == SubtitleStudioConfig(
        library_roots=[],
        last_opened_root="",
        library_view_mode="tree",
        default_speed=1.0,
        auto_follow_subtitle=True,
        left_sidebar_visible=True,
        right_sidebar_visible=True,
        bottom_bar_visible=True,
    )
    assert cfg.subtitle_studio.library_view_mode == "tree"


def test_config_roundtrip_preserves_comments_and_atomic_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_path = tmp_path / "config" / "config.toml"
    initial_toml = (
        "# Top-level user header comment\n"
        'theme = "dark" # keep dark inline comment\n'
        "privacy_lock = false # keep privacy comment\n"
        'models_dir = ""\n'
        'custom_hf_endpoint = ""\n'
        "\n"
        "# Tool path overrides\n"
        "[tool_paths]\n"
        'ffmpeg = "synthetic/bin/ffmpeg" # pinned local ffmpeg\n'
        'obsolete_tool = "synthetic/bin/old"\n'
        "\n"
        "# ASR configuration block\n"
        "[asr]\n"
        'default_engine = "sensevoice" # Mandarin default\n'
        'default_model_id = "sensevoice-small-int8"\n'
        'language = "zh"\n'
        "vad_enabled = true\n"
        "num_threads = 4 # tuned thread count\n"
        "\n"
        "# Subtitle Studio layout\n"
        "[subtitle_studio]\n"
        'library_roots = ["synthetic/recordings"] # primary archive\n'
        'last_opened_root = "synthetic/recordings"\n'
        'library_view_mode = "tree" # keep view mode comment\n'
        "default_speed = 1.0\n"
        "auto_follow_subtitle = true\n"
        "left_sidebar_visible = true\n"
        "right_sidebar_visible = true\n"
        "bottom_bar_visible = true\n"
    )
    atomic_write_text(cfg_path, initial_toml)

    loaded = load_config(cfg_path)
    assert loaded.theme == "dark"
    assert loaded.tool_paths["ffmpeg"] == "synthetic/bin/ffmpeg"
    assert loaded.subtitle_studio.library_roots == ["synthetic/recordings"]
    assert loaded.subtitle_studio.library_view_mode == "tree"

    def _mutate(cfg: WieldConfig) -> WieldConfig:
        cfg.theme = "light"
        cfg.privacy_lock = True
        cfg.custom_download_urls = {"silero-vad-v5": "https://example.invalid/silero.onnx"}
        cfg.tool_paths = {"ffmpeg": "synthetic/bin/ffmpeg-v2", "mpv": "synthetic/bin/mpv"}
        cfg.asr.num_threads = 8
        cfg.asr.default_engine = "paraformer"
        cfg.subtitle_studio.library_roots = ["synthetic/recordings", "synthetic/clips"]
        cfg.subtitle_studio.library_view_mode = "flat"
        cfg.subtitle_studio.default_speed = 1.5
        cfg.subtitle_studio.right_sidebar_visible = False
        return cfg

    updated = update_config(cfg_path, _mutate)
    assert updated.theme == "light"
    assert updated.privacy_lock is True

    raw_bytes = cfg_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in raw_bytes

    saved_text = raw_bytes.decode("utf-8")
    for expected_comment in (
        "# Top-level user header comment",
        "# keep dark inline comment",
        "# keep privacy comment",
        "# Tool path overrides",
        "# pinned local ffmpeg",
        "# ASR configuration block",
        "# Mandarin default",
        "# tuned thread count",
        "# Subtitle Studio layout",
        "# primary archive",
        "# keep view mode comment",
    ):
        assert expected_comment in saved_text, f"Missing preserved comment: {expected_comment}"

    assert "obsolete_tool" not in saved_text

    reloaded = load_config(cfg_path)
    assert reloaded == updated
    assert reloaded.tool_paths == {"ffmpeg": "synthetic/bin/ffmpeg-v2", "mpv": "synthetic/bin/mpv"}
    assert reloaded.custom_download_urls == {"silero-vad-v5": "https://example.invalid/silero.onnx"}
    assert reloaded.asr.num_threads == 8
    assert reloaded.asr.default_engine == "paraformer"
    assert reloaded.subtitle_studio.library_roots == ["synthetic/recordings", "synthetic/clips"]
    assert reloaded.subtitle_studio.library_view_mode == "flat"
    assert reloaded.subtitle_studio.default_speed == pytest.approx(1.5)
    assert reloaded.subtitle_studio.right_sidebar_visible is False

    # Atomic save failure must leave the existing config untouched with zero leftover temp files.
    def _boom(_src: object, _dst: object) -> None:
        raise OSError("simulated atomic replace failure")

    monkeypatch.setattr("os.replace", _boom)
    with pytest.raises(OSError, match="simulated atomic replace failure"):
        save_config(WieldConfig(theme="dark"), cfg_path)
    assert cfg_path.read_bytes() == raw_bytes
    assert [p.name for p in cfg_path.parent.iterdir()] == ["config.toml"]


@pytest.mark.parametrize(
    ("label", "corrupt_bytes"),
    [
        ("invalid_toml_syntax", b"theme = [unclosed\nprivacy_lock = ???\n"),
        ("invalid_theme_enum", b'theme = "neon-ultraviolet"\n'),
        ("invalid_bool_type", b'privacy_lock = "yes"\n'),
        ("invalid_asr_threads", b"[asr]\nnum_threads = -4\n"),
        ("invalid_speed_range", b"[subtitle_studio]\ndefault_speed = 99.0\n"),
        ("invalid_library_view_mode", b'[subtitle_studio]\nlibrary_view_mode = "grid"\n'),
        ("invalid_utf8_bytes", b"\xff\xfe\x00\x80not-utf8"),
    ],
)
def test_config_corrupt_backup_recovery_returns_clean_defaults(
    tmp_path: Path,
    label: str,
    corrupt_bytes: bytes,
) -> None:
    cfg_path = tmp_path / label / "config.toml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_bytes(corrupt_bytes)

    result = load_config_with_status(cfg_path)
    assert result.existed is True
    assert result.recovered is True
    assert result.config == WieldConfig()
    assert result.backup_path is not None
    assert result.backup_path.is_file()
    assert result.backup_path.name.startswith("config.toml.bak.")
    assert result.backup_path.read_bytes() == corrupt_bytes
    assert result.error != ""

    # Subsequent load reads the clean default file without spawning additional backups.
    second = load_config_with_status(cfg_path)
    assert second.existed is True
    assert second.recovered is False
    assert second.backup_path is None
    assert second.config == WieldConfig()
    backups = sorted(p.name for p in cfg_path.parent.glob("config.toml.bak.*"))
    assert len(backups) == 1


def test_config_manager_watchfiles_hot_reload_detects_external_edits(tmp_path: Path) -> None:
    cfg_path = tmp_path / "watch" / "config.toml"
    reloaded_events: list[WieldConfig] = []
    reload_signal = threading.Event()

    def _on_reload(cfg: WieldConfig) -> None:
        reloaded_events.append(cfg)
        reload_signal.set()

    with ConfigManager(cfg_path) as manager:
        manager.save(WieldConfig(theme="dark"))
        manager.start_watching(_on_reload, debounce_ms=50)
        # Allow watchfiles observer to arm cleanly before triggering an external write.
        time.sleep(0.15)

        # Self-saves through ConfigManager should not fire redundant external reload callbacks.
        manager.save(WieldConfig(theme="dark", privacy_lock=True))
        assert not reload_signal.wait(timeout=0.2)
        assert reloaded_events == []

        # External edit (hand-edited or another process) triggers hot reload.
        atomic_write_text(cfg_path, 'theme = "light"\nprivacy_lock = false\n')
        assert reload_signal.wait(timeout=3.0), "Expected watchfiles hot-reload callback on external edit"

    assert len(reloaded_events) >= 1
    assert reloaded_events[-1].theme == "light"
    assert reloaded_events[-1].privacy_lock is False


def test_sqlite_wal_pragmas_migrations_cascade_and_graceful_checkpoint(tmp_path: Path) -> None:
    db_path = tmp_path / "workspace" / "workspace.db"
    conn = init_workspace_db(db_path)
    try:
        assert conn.isolation_level is None
        pragmas = read_connection_pragmas(conn)
        assert pragmas["journal_mode"] == "wal"
        assert pragmas["synchronous"] == 1  # NORMAL
        assert pragmas["busy_timeout"] == 5000
        assert pragmas["foreign_keys"] == 1
        assert pragmas["temp_store"] == 2  # MEMORY
        assert pragmas["user_version"] == LATEST_SCHEMA_VERSION

        # Idempotent re-migration stays at LATEST_SCHEMA_VERSION.
        assert migrate_workspace_db(conn) == LATEST_SCHEMA_VERSION

        # Verify expected tables, indexes, and FTS5 virtual table exist.
        objects = {
            (str(r["type"]), str(r["name"])) for r in conn.execute("SELECT type, name FROM sqlite_master").fetchall()
        }
        assert ("table", "library_roots") in objects
        assert ("table", "media_files") in objects
        assert ("table", "transcript_segments") in objects
        assert ("table", "transcript_segments_fts") in objects
        assert ("table", "glossaries") in objects
        assert ("table", "glossary_entries") in objects
        assert ("table", "media_glossary_bindings") in objects
        assert ("table", "chat_sessions") in objects
        assert ("table", "chat_messages") in objects
        assert ("table", "chat_messages_fts") in objects
        assert ("index", "idx_media_files_root_rel") in objects
        assert ("index", "idx_media_files_status") in objects
        assert ("index", "idx_media_files_display_name") in objects
        assert ("index", "idx_transcript_segments_media_start") in objects
        assert ("index", "idx_glossary_entries_glossary_sort") in objects
        assert ("index", "idx_media_glossary_bindings_scope") in objects
        assert ("index", "idx_chat_sessions_pinned_updated") in objects
        assert ("index", "idx_chat_messages_session_seq") in objects
        assert ("trigger", "trg_chat_messages_after_delete") in objects

        # Foreign keys must reject orphan transcript_segments and roll back cleanly.
        with pytest.raises(sqlite3.IntegrityError):
            with write_transaction(conn) as cur:
                cur.execute(
                    """
                    INSERT INTO transcript_segments (media_key, segment_index, start_ms, end_ms, text)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    ("sha256:nonexistent", 0, 0, 1000, "orphan"),
                )
        assert not conn.in_transaction

        # Failed forward migration must roll back DDL and PRAGMA user_version atomically.
        next_ver = LATEST_SCHEMA_VERSION + 1
        broken_migrations = (
            SchemaMigration(version=1, description="v1", statements=()),
            SchemaMigration(version=2, description="v2", statements=()),
            SchemaMigration(version=3, description="v3", statements=()),
            SchemaMigration(version=4, description="v4", statements=()),
            SchemaMigration(
                version=next_ver,
                description="failing next version",
                statements=(
                    "CREATE TABLE temp_next_probe (id INTEGER PRIMARY KEY)",
                    "THIS IS INVALID SQL SYNTAX",
                ),
            ),
        )
        with pytest.raises(sqlite3.OperationalError):
            migrate_workspace_db(conn, migrations=broken_migrations)
        assert get_schema_version(conn) == LATEST_SCHEMA_VERSION
        assert (
            conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='temp_next_probe'").fetchone() is None
        )

        # Nested write_transaction savepoint rollback preserves outer transaction work.
        with write_transaction(conn) as outer_cur:
            outer_cur.execute(
                """
                INSERT INTO library_roots (root_id, root_path, label, added_at, last_scanned_at)
                VALUES (?, ?, ?, ?, NULL)
                """,
                ("root:outer", "synthetic/outer", "Outer", "2026-12-06T00:00:00Z"),
            )
            with pytest.raises(RuntimeError, match="inner abort"):
                with write_transaction(conn) as inner_cur:
                    inner_cur.execute(
                        """
                        INSERT INTO library_roots (root_id, root_path, label, added_at, last_scanned_at)
                        VALUES (?, ?, ?, ?, NULL)
                        """,
                        ("root:inner", "synthetic/inner", "Inner", "2026-12-06T00:00:00Z"),
                    )
                    raise RuntimeError("inner abort")
        assert conn.execute("SELECT COUNT(*) FROM library_roots WHERE root_id = 'root:outer'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM library_roots WHERE root_id = 'root:inner'").fetchone()[0] == 0

        # Newer database schema version must refuse downgrade.
        with write_transaction(conn) as cur:
            cur.execute("PRAGMA user_version = 99;")
        with pytest.raises(SchemaMigrationError, match="refusing to downgrade"):
            migrate_workspace_db(conn)
        with write_transaction(conn) as cur:
            cur.execute(f"PRAGMA user_version = {LATEST_SCHEMA_VERSION};")
    finally:
        checkpoint = close_workspace_connection(conn, checkpoint=True)
        assert checkpoint is not None
        assert checkpoint[0] == 0  # busy == 0


def test_write_transaction_begin_immediate_multiconnection_concurrency_zero_busy(tmp_path: Path) -> None:
    db_path = tmp_path / "concurrent" / "workspace.db"
    init_conn = init_workspace_db(db_path)
    close_workspace_connection(init_conn)

    # Seed one parent media file per writer thread.
    seed_store = MediaStore(db_path)
    media_keys: list[str] = []
    for idx in range(4):
        media_file = tmp_path / "media" / f"stream_{idx}.ts"
        media_file.parent.mkdir(parents=True, exist_ok=True)
        media_file.write_bytes(b"synthetic-ts-data")
        entry = seed_store.register_media_file(media_file)
        media_keys.append(entry.media_key)
    seed_store.close()

    barrier = threading.Barrier(6)
    busy_count = 0
    busy_lock = threading.Lock()
    unexpected_errors: list[str] = []

    def _writer(worker_idx: int, media_key: str, count: int) -> int:
        nonlocal busy_count
        conn = open_workspace_connection(db_path, busy_timeout_ms=5000)
        written = 0
        try:
            barrier.wait(timeout=10.0)
            for seg_idx in range(count):
                try:
                    with write_transaction(conn) as cur:
                        text = f"并发写入线程{worker_idx}第{seg_idx}段字幕"
                        cur.execute(
                            """
                            INSERT INTO transcript_segments (
                                media_key, segment_index, start_ms, end_ms, text
                            )
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (media_key, seg_idx, seg_idx * 1000, (seg_idx + 1) * 1000, text),
                        )
                        row_id = cur.lastrowid
                        assert row_id is not None
                        cur.execute(
                            """
                            INSERT INTO transcript_segments_fts (rowid, text, media_key, segment_index)
                            VALUES (?, ?, ?, ?)
                            """,
                            (int(row_id), tokenize_for_fts5(text), media_key, seg_idx),
                        )
                    written += 1
                except sqlite3.Error as exc:
                    if is_sqlite_busy_error(exc):
                        with busy_lock:
                            busy_count += 1
                    else:
                        unexpected_errors.append(f"writer-{worker_idx}: {exc}")
        finally:
            conn.close()
        return written

    def _reader(count: int) -> int:
        nonlocal busy_count
        conn = open_workspace_connection(db_path, busy_timeout_ms=5000)
        reads = 0
        try:
            barrier.wait(timeout=10.0)
            for _ in range(count):
                try:
                    row = conn.execute("SELECT COUNT(*) FROM transcript_segments").fetchone()
                    assert row is not None and int(row[0]) >= 0
                    reads += 1
                except sqlite3.Error as exc:
                    if is_sqlite_busy_error(exc):
                        with busy_lock:
                            busy_count += 1
                    else:
                        unexpected_errors.append(f"reader: {exc}")
        finally:
            conn.close()
        return reads

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [
            pool.submit(_writer, 0, media_keys[0], 80),
            pool.submit(_writer, 1, media_keys[1], 80),
            pool.submit(_writer, 2, media_keys[2], 80),
            pool.submit(_writer, 3, media_keys[3], 80),
            pool.submit(_reader, 100),
            pool.submit(_reader, 100),
        ]
        completed = [f.result(timeout=30.0) for f in futures]

    assert completed == [80, 80, 80, 80, 100, 100]
    assert busy_count == 0
    assert unexpected_errors == []

    verify_conn = open_workspace_connection(db_path)
    try:
        assert verify_conn.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
        assert int(verify_conn.execute("SELECT COUNT(*) FROM transcript_segments").fetchone()[0]) == 320
        assert int(verify_conn.execute("SELECT COUNT(*) FROM transcript_segments_fts").fetchone()[0]) == 320
    finally:
        chk = close_workspace_connection(verify_conn, checkpoint=True)
        assert chk is not None and chk[0] == 0


def test_incremental_directory_rescan_preserves_transcripts_and_cascades_deletes(tmp_path: Path) -> None:
    db_path = tmp_path / "workspace.db"
    lib_root = tmp_path / "recordings"
    (lib_root / "2026-12").mkdir(parents=True)
    (lib_root / "audio").mkdir(parents=True)

    keep_ts = lib_root / "2026-12" / "live_01.ts"
    modify_mp4 = lib_root / "2026-12" / "live_02.mp4"
    delete_mkv = lib_root / "2026-12" / "live_03.mkv"
    audio_wav = lib_root / "audio" / "clip.wav"
    ignored_txt = lib_root / "2026-12" / "notes.txt"

    keep_ts.write_bytes(b"ts-unchanged-bytes")
    modify_mp4.write_bytes(b"mp4-v1")
    delete_mkv.write_bytes(b"mkv-to-delete")
    audio_wav.write_bytes(b"wav-bytes")
    ignored_txt.write_text("not a media file", encoding="utf-8")

    with MediaStore(db_path) as store:
        scan1 = store.scan_directory(lib_root, label="Test Archive")
        assert scan1.total_found == 4
        assert scan1.added == 4
        assert scan1.updated == 0
        assert scan1.unchanged == 0
        assert scan1.removed == 0

        roots = store.list_library_roots()
        assert len(roots) == 1
        assert roots[0].label == "Test Archive"
        assert roots[0].last_scanned_at is not None

        keep_key = compute_media_key(keep_ts.resolve())
        delete_key = compute_media_key(delete_mkv.resolve())
        assert store.get_media_path(keep_key) == keep_ts.resolve()

        # Persist transcripts on both keep_ts and delete_mkv.
        store.begin_transcription(keep_key, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
        store.append_segments(
            keep_key,
            [
                TranscriptSegment(index=0, start_ms=500, end_ms=2500, text="保持不变的录播字幕内容"),
                TranscriptSegment(index=1, start_ms=3000, end_ms=5500, text="时间戳跳转测试通过"),
            ],
        )
        store.finish_transcription(keep_key, TranscriptStatus.COMPLETED, duration_ms=12_000)

        store.begin_transcription(delete_key, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
        store.append_segments(
            delete_key,
            [TranscriptSegment(index=0, start_ms=0, end_ms=1500, text="将被删除文件的专属关键词")],
        )
        store.finish_transcription(delete_key, TranscriptStatus.COMPLETED, duration_ms=2_000)

        # Modify one file, delete one file, add one new .flv file; keep keep_ts untouched.
        modify_mp4.write_bytes(b"mp4-version-2-longer-content")
        delete_mkv.unlink()
        added_flv = lib_root / "2026-12" / "live_04.flv"
        added_flv.write_bytes(b"new-flv-recording")

        scan2 = store.scan_directory(lib_root)
        assert scan2.total_found == 4
        assert scan2.added == 1
        assert scan2.updated == 1
        assert scan2.unchanged == 2
        assert scan2.removed == 1

        # Unchanged file must retain its COMPLETED transcript, segments, duration, and FTS5 hits.
        keep_entry = store.get_media_file(keep_key)
        assert keep_entry is not None
        assert keep_entry.transcript_status is TranscriptStatus.COMPLETED
        assert keep_entry.segment_count == 2
        assert keep_entry.duration_ms == 12_000
        assert len(store.get_segments(keep_key)) == 2
        assert len(store.search_subtitles("时间戳跳转")) == 1

        # Deleted file and its FTS5 entries must be cascaded cleanly.
        assert store.get_media_file(delete_key) is None
        assert store.get_segments(delete_key) == []
        assert store.search_subtitles("专属关键词") == []


def test_streaming_segments_and_find_segment_at_ms(tmp_path: Path) -> None:
    db_path = tmp_path / "streaming.db"
    sample_file = tmp_path / "demo.mp4"
    sample_file.write_bytes(b"demo-mp4")

    with MediaStore(db_path) as store:
        entry = store.register_media_file(sample_file)
        assert entry.transcript_status is TranscriptStatus.UNTRANSCRIBED
        assert entry.duration_ms is None

        store.begin_transcription(entry.media_key, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
        running = store.get_media_file(entry.media_key)
        assert running is not None
        assert running.transcript_status is TranscriptStatus.RUNNING
        assert running.segment_count == 0

        # Stream segment batch 1 with word/char tokens.
        seg0 = TranscriptSegment(
            index=0,
            start_ms=1_000,
            end_ms=3_000,
            text="大家好，欢迎来到直播间。",
            confidence=0.97,
            tokens=(
                TranscriptToken(text="大家", start_ms=1_000, end_ms=1_400),
                TranscriptToken(text="好", start_ms=1_400, end_ms=1_700),
            ),
        )
        assert store.append_segments(entry.media_key, [seg0]) == 1

        # Stream segment batch 2 (adjacent boundary at 3_000 and silence gap before 6_000).
        seg1 = TranscriptSegment(index=1, start_ms=3_000, end_ms=4_500, text="今天聊本地模型部署。")
        seg2 = TranscriptSegment(index=2, start_ms=6_000, end_ms=8_500, text="支持毫秒级精准跳转。")
        assert store.append_segments(entry.media_key, [seg1, seg2]) == 3

        # Idempotent overwrite of segment index 1 updates both table and FTS5 cleanly.
        seg1_revised = TranscriptSegment(index=1, start_ms=3_000, end_ms=4_500, text="今天聊显存仲裁机制。")
        assert store.append_segments(entry.media_key, [seg1_revised]) == 3
        assert store.search_subtitles("本地模型部署") == []
        assert len(store.search_subtitles("显存仲裁")) == 1

        store.finish_transcription(entry.media_key, TranscriptStatus.COMPLETED, duration_ms=10_000)

        done = store.get_media_file(entry.media_key)
        assert done is not None
        assert done.transcript_status is TranscriptStatus.COMPLETED
        assert done.segment_count == 3
        assert done.duration_ms == 10_000

        loaded_segments = store.get_segments(entry.media_key)
        assert loaded_segments == [seg0, seg1_revised, seg2]

        doc = store.get_transcript_document(entry.media_key, language="zh")
        assert doc is not None
        assert doc.engine is AsrEngineKind.SENSEVOICE
        assert doc.model_id == "sensevoice-small-int8"
        assert doc.duration_ms == 10_000
        assert doc.segments == (seg0, seg1_revised, seg2)

        # Boundary checks for both SQL index lookup and in-memory binary search.
        checks: list[tuple[int, int | None]] = [
            (0, None),
            (999, None),
            (1_000, 0),
            (2_999, 0),
            (3_000, 1),  # shared boundary prefers newly starting segment
            (4_500, 1),
            (4_501, None),  # silence gap
            (5_999, None),
            (6_000, 2),
            (8_500, 2),
            (8_501, None),
        ]
        for pos_ms, expected_idx in checks:
            sql_hit = store.find_segment_at_ms(entry.media_key, pos_ms)
            mem_hit = find_segment_in_list(loaded_segments, pos_ms)
            if expected_idx is None:
                assert sql_hit is None, f"pos_ms={pos_ms} expected None, got {sql_hit}"
                assert mem_hit is None, f"pos_ms={pos_ms} expected None, got {mem_hit}"
            else:
                assert sql_hit is not None and sql_hit.index == expected_idx
                assert mem_hit is not None and mem_hit.index == expected_idx


def test_mandarin_chinese_fts5_substring_search_single_and_cross_file(tmp_path: Path) -> None:
    db_path = tmp_path / "mandarin_fts.db"
    root_a = tmp_path / "archive_a"
    root_b = tmp_path / "archive_b"
    root_a.mkdir()
    root_b.mkdir()

    file_a1 = root_a / "stream_a1.ts"
    file_a2 = root_a / "stream_a2.flv"
    file_b1 = root_b / "stream_b1.mp4"
    for f in (file_a1, file_a2, file_b1):
        f.write_bytes(b"synthetic-video")

    with MediaStore(db_path) as store:
        scan_a = store.scan_directory(root_a)
        scan_b = store.scan_directory(root_b)
        key_a1 = compute_media_key(file_a1.resolve())
        key_a2 = compute_media_key(file_a2.resolve())
        key_b1 = compute_media_key(file_b1.resolve())

        store.begin_transcription(key_a1, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
        store.append_segments(
            key_a1,
            [
                TranscriptSegment(0, 0, 4000, "我们正在测试普通话字幕时间戳跳转功能。"),
                TranscriptSegment(1, 4500, 9000, "这块RTX4070显卡在本地离线推理中非常流畅。"),
            ],
        )
        store.finish_transcription(key_a1, TranscriptStatus.COMPLETED, duration_ms=9000)

        store.begin_transcription(key_a2, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
        store.append_segments(
            key_a2,
            [
                # Adversarial traps: separated chars must NOT false-match contiguous substrings.
                TranscriptSegment(0, 1000, 3500, "这是一张明显的卡片演示，不包含目标双字词。"),
                TranscriptSegment(1, 4000, 7000, "注意这里的 时间 间戳 中间存在空格。"),
                TranscriptSegment(2, 7500, 10000, "4070今天我们顺便聊聊显卡行情走势。"),
            ],
        )
        store.finish_transcription(key_a2, TranscriptStatus.COMPLETED, duration_ms=10000)

        store.begin_transcription(key_b1, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
        store.append_segments(
            key_b1,
            [
                TranscriptSegment(0, 12000, 16500, "跨录播检索也能秒找普通话字幕时间戳。"),
                TranscriptSegment(1, 17000, 21000, "全角测试：ＲＴＸ４０７０显卡性能拉满！"),
            ],
        )
        store.finish_transcription(key_b1, TranscriptStatus.COMPLETED, duration_ms=21000)

        # 1. Exact 3-char Mandarin substring across multiple files (ignoring cross-space trap).
        ts_hits = store.search_subtitles("时间戳")
        assert {(h.media_key, h.segment_index, h.start_ms) for h in ts_hits} == {
            (key_a1, 0, 0),
            (key_b1, 0, 12000),
        }
        assert all(h.display_name in {"stream_a1.ts", "stream_b1.mp4"} for h in ts_hits)

        # 2. Exact 2-char Mandarin substring must NOT match "明显的卡片".
        gpu_hits = store.search_subtitles("显卡")
        assert {(h.media_key, h.segment_index) for h in gpu_hits} == {
            (key_a1, 1),
            (key_a2, 2),
            (key_b1, 1),
        }

        # 3. Single-character Mandarin search (including end-of-run char).
        single_char_hits = store.search_subtitles("戳")
        assert {(h.media_key, h.segment_index) for h in single_char_hits} == {
            (key_a1, 0),
            (key_a2, 1),
            (key_b1, 0),
        }

        # 4. Multi-term space-separated Mandarin query (AND semantics).
        multi_hits = store.search_subtitles("普通话 跳转")
        assert [(h.media_key, h.segment_index) for h in multi_hits] == [(key_a1, 0)]

        # 5. Contiguous mixed ASCII + Mandarin term must NOT match separated "4070 ... 显卡".
        contiguous_mixed = store.search_subtitles("4070显卡")
        assert {(h.media_key, h.segment_index) for h in contiguous_mixed} == {
            (key_a1, 1),
            (key_b1, 1),
        }
        # Space-separated mixed query matches all three.
        spaced_mixed = store.search_subtitles("rtx4070 显卡")
        assert {(h.media_key, h.segment_index) for h in spaced_mixed} == {
            (key_a1, 1),
            (key_b1, 1),
        }
        # Fullwidth NFKC normalization matches seamlessly.
        fullwidth_hits = store.search_subtitles("ＲＴＸ４０７０")
        assert {(h.media_key, h.segment_index) for h in fullwidth_hits} == {
            (key_a1, 1),
            (key_b1, 1),
        }

        # 6. Single-file and single-root scoped search.
        only_a1 = store.search_subtitles("时间戳", media_key=key_a1)
        assert [(h.media_key, h.segment_index) for h in only_a1] == [(key_a1, 0)]

        only_root_b = store.search_subtitles("时间戳", root_id=scan_b.root_id)
        assert [(h.media_key, h.segment_index) for h in only_root_b] == [(key_b1, 0)]
        assert len(store.search_subtitles("显卡", root_id=scan_a.root_id)) == 2

        # 7. Punctuation / empty / FTS5 operator injection safety.
        for edge_query in ("", "   ", "!!!", '"""', "OR NOT NEAR(a, b)", "C++ / [test]"):
            assert isinstance(store.search_subtitles(edge_query), list)
        assert build_fts5_match_query("   ...   ") == ""
        assert store.search_subtitles("RTX4070") == store.search_subtitles("ＲＴＸ４０７０")

        # 8. Re-transcribing replaces previous FTS5 index entries cleanly.
        store.begin_transcription(key_b1, AsrEngineKind.PARAFORMER, "paraformer-zh-int8")
        store.append_segments(key_b1, [TranscriptSegment(0, 0, 2000, "全新替换后的内容")])
        store.finish_transcription(key_b1, TranscriptStatus.COMPLETED, duration_ms=2000)
        assert store.search_subtitles("时间戳", media_key=key_b1) == []
        assert len(store.search_subtitles("全新替换", media_key=key_b1)) == 1


def test_srt_and_txt_export_formatting() -> None:
    assert format_srt_timestamp(-50) == "00:00:00,000"
    assert format_srt_timestamp(0) == "00:00:00,000"
    assert format_srt_timestamp(1_250) == "00:00:01,250"
    assert format_srt_timestamp(3_661_789) == "01:01:01,789"

    assert export_srt([]) == ""
    assert export_txt([]) == ""

    segments = [
        TranscriptSegment(index=0, start_ms=1_250, end_ms=4_800, text="第一句普通话字幕。"),
        TranscriptSegment(index=1, start_ms=4_900, end_ms=5_000, text="   "),  # blank skipped
        TranscriptSegment(index=2, start_ms=5_100, end_ms=8_005, text="第二句第一行\r\n第二句第二行"),
    ]

    expected_srt = (
        "1\n"
        "00:00:01,250 --> 00:00:04,800\n"
        "第一句普通话字幕。\n"
        "\n"
        "2\n"
        "00:00:05,100 --> 00:00:08,005\n"
        "第二句第一行\n"
        "第二句第二行\n"
    )
    assert export_srt(segments) == expected_srt

    assert export_txt(segments) == "第一句普通话字幕。\n第二句第一行\n第二句第二行\n"
    assert export_txt(segments, include_timestamps=True) == (
        "[00:00:01,250 --> 00:00:04,800] 第一句普通话字幕。\n"
        "[00:00:05,100 --> 00:00:08,005] 第二句第一行\n第二句第二行\n"
    )


def test_synthetic_10000_recordings_index_and_query_speed_under_1s(tmp_path: Path) -> None:
    db_path = tmp_path / "large_library" / "workspace.db"
    synthetic_root = tmp_path / "synthetic_recordings"
    synthetic_root.mkdir()
    root_prefix = str(synthetic_root.resolve())

    exts = (".ts", ".mp4", ".flv")
    records = [
        ScannedMediaRecord(
            abs_path=f"{root_prefix}/2026-{(idx % 12) + 1:02d}/livestream_{idx:05d}{exts[idx % 3]}",
            rel_path=f"2026-{(idx % 12) + 1:02d}/livestream_{idx:05d}{exts[idx % 3]}",
            display_name=f"livestream_{idx:05d}{exts[idx % 3]}",
            ext=exts[idx % 3],
            size_bytes=50_000_000 + idx * 1024,
            mtime_ns=1_765_000_000_000_000_000 + idx,
        )
        for idx in range(10_000)
    ]

    with MediaStore(db_path) as store:
        t_insert = time.perf_counter()
        first_sync = store.sync_scanned_records(synthetic_root, records, label="10k Synthetic")
        insert_elapsed = time.perf_counter() - t_insert

        assert first_sync.total_found == 10_000
        assert first_sync.added == 10_000
        assert first_sync.updated == 0
        assert first_sync.unchanged == 0
        assert insert_elapsed < 1.0, f"10,000-row initial batch upsert took {insert_elapsed:.3f}s (>= 1.0s)"

        # Incremental rescan with zero changes must skip all writes cleanly and stay fast.
        t_rescan = time.perf_counter()
        second_sync = store.sync_scanned_records(synthetic_root, records)
        rescan_elapsed = time.perf_counter() - t_rescan
        assert second_sync.unchanged == 10_000
        assert second_sync.added == 0
        assert second_sync.updated == 0
        assert second_sync.removed == 0
        assert rescan_elapsed < 1.0, f"10,000-row incremental rescan took {rescan_elapsed:.3f}s (>= 1.0s)"

        # Paginated & filtered queries for virtualized Qt models must stay crisp.
        t_query = time.perf_counter()
        total = store.count_media_files(root_id=first_sync.root_id)
        page = store.query_media_files(root_id=first_sync.root_id, limit=100, offset=5_000)
        filtered = store.query_media_files(root_id=first_sync.root_id, query="livestream_042", limit=50)
        filtered_count = store.count_media_files(root_id=first_sync.root_id, query="livestream_042")
        wildcard_count = store.count_media_files(root_id=first_sync.root_id, query="%")
        ts_count = store.count_media_files(root_id=first_sync.root_id, ext=".ts")
        query_elapsed = time.perf_counter() - t_query

        assert total == 10_000
        assert len(page) == 100
        assert filtered_count == 100  # livestream_04200 .. livestream_04299
        assert wildcard_count == 0  # SQL LIKE metacharacters must be escaped literally
        assert len(filtered) == 50
        assert ts_count == 3_334
        assert query_elapsed < 0.5, f"10,000-row query suite took {query_elapsed:.3f}s (>= 0.5s)"


def test_wave0_config_gateway_llm_chat_custom_models_and_readonly_mounts(tmp_path: Path) -> None:
    from pydantic import ValidationError

    # 1. Defaults contain zero None values and render cleanly to TOML.
    defaults = WieldConfig()
    assert defaults.gateway == GatewayApiConfig(
        expose_openai_api=True,
        require_api_key=True,
        default_provider_id="",
        default_model="",
        exposed_provider_ids=[],
    )
    assert defaults.llm.default_chat_provider_id == ""
    assert defaults.llm.default_chat_model == ""
    assert defaults.llm.default_llm_model_id == ""
    assert defaults.llm.chat_system_prompt == ""
    assert defaults.llm.chat_temperature == pytest.approx(0.7)
    assert defaults.llm.chat_max_tokens == 0
    assert defaults.llm.chat_context_turns == 20
    assert defaults.custom_llm_models == []
    assert defaults.readonly_model_mounts == []

    rendered_defaults = render_config_toml(defaults)
    assert "[gateway]" in rendered_defaults
    assert "expose_openai_api = true" in rendered_defaults
    assert "require_api_key = true" in rendered_defaults
    assert "chat_temperature = 0.7" in rendered_defaults

    # 2. Comment-preserving round-trip for [gateway], extended [llm], [[custom_llm_models]], [[readonly_model_mounts]].
    cfg_path = tmp_path / "llm_hub_config" / "config.toml"
    initial_toml = (
        "# LLM Hub comment header\n"
        'theme = "dark"\n'
        "\n"
        "# Gateway API settings\n"
        "[gateway]\n"
        "expose_openai_api = true # loopback only\n"
        "require_api_key = true # fail-closed\n"
        'default_provider_id = ""\n'
        'default_model = ""\n'
        "exposed_provider_ids = []\n"
        "\n"
        "[llm]\n"
        'default_chat_provider_id = "ollama-local" # default chat backend\n'
        "chat_temperature = 0.7\n"
    )
    atomic_write_text(cfg_path, initial_toml)

    def _mutate(cfg: WieldConfig) -> WieldConfig:
        cfg.gateway.default_provider_id = "ollama-local"
        cfg.gateway.default_model = "qwen3:8b"
        cfg.gateway.exposed_provider_ids = ["ollama-local", "deepseek", "ollama-local"]
        cfg.llm.default_chat_provider_id = "deepseek"
        cfg.llm.default_chat_model = "deepseek-reasoner"
        cfg.llm.default_llm_model_id = "qwen3-4b-q4_k_m"
        cfg.llm.chat_system_prompt = "Line 1\nLine 2"
        cfg.llm.chat_temperature = 0.35
        cfg.llm.chat_max_tokens = 4096
        cfg.llm.chat_context_turns = 12
        cfg.custom_llm_models = [
            CustomLlmModelEntry(
                asset_id="hf-qwen3-4b-q4",
                display_name="Qwen3 4B Q4_K_M",
                hf_repo_id="Qwen/Qwen3-4B-GGUF",
                quant_label="Q4_K_M",
                filenames=["Qwen3-4B-Q4_K_M.gguf"],
                license_spdx="Apache-2.0",
                relative_target="models/llm/hf/qwen3-4b-q4",
                size_bytes=2_600_000_000,
            )
        ]
        cfg.readonly_model_mounts = [
            ReadonlyModelMountEntry(
                mount_id="lmstudio",
                path="synthetic/external/lmstudio-models",
                label="LM Studio Local Models",
                readonly=True,
            )
        ]
        return cfg

    updated = update_config(cfg_path, _mutate)
    saved_text = cfg_path.read_text(encoding="utf-8")
    for comment in ("# LLM Hub comment header", "# Gateway API settings", "# loopback only", "# default chat backend"):
        assert comment in saved_text
    assert "[[custom_llm_models]]" in saved_text
    assert "[[readonly_model_mounts]]" in saved_text

    reloaded = load_config(cfg_path)
    assert reloaded == updated
    assert reloaded.gateway.exposed_provider_ids == ["ollama-local", "deepseek"]
    assert reloaded.llm.chat_system_prompt == "Line 1\nLine 2"
    assert reloaded.llm.chat_max_tokens == 4096
    assert reloaded.llm.chat_context_turns == 12
    assert len(reloaded.custom_llm_models) == 1
    assert reloaded.custom_llm_models[0].filenames == ["Qwen3-4B-Q4_K_M.gguf"]
    assert len(reloaded.readonly_model_mounts) == 1
    assert reloaded.readonly_model_mounts[0].readonly is True

    # 3. Hard validators: readonly=False rejected, path traversal rejected, duplicate IDs & bool/non-finite rejected.
    with pytest.raises(ValidationError):
        ReadonlyModelMountEntry(mount_id="bad", path="synthetic/dir", readonly=False)

    bad_mount_toml = '[[readonly_model_mounts]]\nmount_id = "bad"\npath = "synthetic/dir"\nreadonly = false\n'
    bad_cfg_path = tmp_path / "bad_mount" / "config.toml"
    atomic_write_text(bad_cfg_path, bad_mount_toml)
    recovered = load_config_with_status(bad_cfg_path)
    assert recovered.recovered is True
    assert recovered.config == WieldConfig()

    with pytest.raises(ValidationError):
        CustomLlmModelEntry(
            asset_id="bad-traversal",
            display_name="Bad",
            hf_repo_id="org/repo",
            filenames=["../escape.gguf"],
        )

    with pytest.raises(ValidationError):
        WieldConfig(
            readonly_model_mounts=[
                ReadonlyModelMountEntry(mount_id="dup", path="a"),
                ReadonlyModelMountEntry(mount_id="dup", path="b"),
            ]
        )

    with pytest.raises(ValidationError):
        LlmConfig(chat_temperature=True)

    with pytest.raises(ValidationError):
        LlmConfig(chat_temperature=float("nan"))


def test_workspace_db_v3_to_v4_migration_preserves_data_and_cascades_chat_fts(tmp_path: Path) -> None:
    db_path = tmp_path / "v3_to_v4" / "workspace.db"
    sample_mp4 = tmp_path / "radio_v3.mp4"
    sample_mp4.write_bytes(b"synthetic-v3-video")

    # 1. Build a genuine v3 workspace.db seeded with media, bilingual transcripts, and glossary data.
    v3_migrations = (
        SchemaMigration(version=1, description="v1", statements=SCHEMA_V1_STATEMENTS),
        SchemaMigration(version=2, description="v2", statements=SCHEMA_V2_STATEMENTS),
        SchemaMigration(version=3, description="v3", statements=SCHEMA_V3_STATEMENTS),
    )
    conn = open_workspace_connection(db_path)
    try:
        assert migrate_workspace_db(conn, migrations=v3_migrations) == 3
        assert get_schema_version(conn) == 3

        media_store = MediaStore(conn, owns_connection=False)
        entry = media_store.register_media_file(sample_mp4)
        media_store.begin_transcription(entry.media_key, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
        media_store.append_segments(
            entry.media_key,
            [
                TranscriptSegment(
                    index=0,
                    start_ms=0,
                    end_ms=3000,
                    text="v3原有字幕内容",
                    polished_text="v3润色字幕",
                    translated_text="v3 bilingual translation",
                )
            ],
        )
        media_store.finish_transcription(entry.media_key, TranscriptStatus.COMPLETED, duration_ms=3000)
        with write_transaction(conn) as cur:
            cur.execute(
                """
                INSERT INTO glossaries (glossary_id, name, created_at, updated_at)
                VALUES ('glos:v3keep', '保留术语集', '2026-12-10T00:00:00Z', '2026-12-10T00:00:00Z')
                """
            )
        assert get_schema_version(conn) == 3
    finally:
        close_workspace_connection(conn, checkpoint=True)

    # 2. Migrate v3 -> v4 via init_workspace_db and verify zero data loss + idempotency.
    v4_conn = init_workspace_db(db_path)
    try:
        assert get_schema_version(v4_conn) == LATEST_SCHEMA_VERSION == 4
        assert migrate_workspace_db(v4_conn) == 4

        # Existing v1/v2/v3 data survived 100% intact.
        media_check = MediaStore(v4_conn, owns_connection=False)
        loaded_entry = media_check.get_media_file(entry.media_key)
        assert loaded_entry is not None
        assert loaded_entry.segment_count == 1
        segs = media_check.get_segments(entry.media_key)
        assert len(segs) == 1 and segs[0].translated_text == "v3 bilingual translation"
        assert (
            v4_conn.execute("SELECT name FROM glossaries WHERE glossary_id = 'glos:v3keep'").fetchone()[0]
            == "保留术语集"
        )

        # 3. Exercise chat_sessions, chat_messages (UNIQUE(session_id, seq)), and chat_messages_fts + CASCADE.
        with write_transaction(v4_conn) as cur:
            cur.execute(
                """
                INSERT INTO chat_sessions (
                    session_id, title, provider_id, model, system_prompt, params_json,
                    pinned, archived, message_count, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 1, 0, 2, ?, ?)
                """,
                (
                    "sess:v4",
                    "本地大模型对话",
                    "ollama-local",
                    "qwen3:8b",
                    "Be concise.",
                    '{"temperature": 0.7}',
                    "2026-12-16T00:00:00Z",
                    "2026-12-16T00:01:00Z",
                ),
            )
            cur.execute(
                """
                INSERT INTO chat_messages (
                    message_id, session_id, seq, role, content, reasoning_content,
                    reasoning_duration_ms, model, provider_id, status, finish_reason,
                    prompt_tokens, completion_tokens, total_tokens, latency_ms,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "msg:0",
                    "sess:v4",
                    0,
                    "user",
                    "如何检查显存仲裁状态？",
                    "",
                    0,
                    "qwen3:8b",
                    "ollama-local",
                    "completed",
                    "",
                    10,
                    0,
                    10,
                    0,
                    "2026-12-16T00:00:00Z",
                    "2026-12-16T00:00:00Z",
                ),
            )
            msg0_rowid = int(cur.lastrowid or 0)
            cur.execute(
                "INSERT INTO chat_messages_fts (rowid, text, session_id, message_id, seq) VALUES (?, ?, ?, ?, ?)",
                (msg0_rowid, tokenize_for_fts5("如何检查显存仲裁状态？"), "sess:v4", "msg:0", 0),
            )

        # Duplicate (session_id, seq) must violate UNIQUE constraint cleanly.
        with pytest.raises(sqlite3.IntegrityError):
            with write_transaction(v4_conn) as cur:
                cur.execute(
                    """
                    INSERT INTO chat_messages (
                        message_id, session_id, seq, role, content, created_at, updated_at
                    )
                    VALUES ('msg:dup', 'sess:v4', 0, 'assistant', 'dup', '2026-12-16T00:00:01Z', '2026-12-16T00:00:01Z')
                    """
                )

        # CJK FTS5 search hits chat_messages_fts cleanly.
        match_expr = build_fts5_match_query("显存仲裁")
        fts_hits = v4_conn.execute(
            "SELECT session_id, message_id FROM chat_messages_fts WHERE chat_messages_fts MATCH ?",
            (match_expr,),
        ).fetchall()
        assert [(str(r["session_id"]), str(r["message_id"])) for r in fts_hits] == [("sess:v4", "msg:0")]

        # Deleting parent chat_sessions cascades BOTH chat_messages AND chat_messages_fts via trigger!
        with write_transaction(v4_conn) as cur:
            cur.execute("DELETE FROM chat_sessions WHERE session_id = 'sess:v4'")

        assert (
            int(v4_conn.execute("SELECT COUNT(*) FROM chat_messages WHERE session_id = 'sess:v4'").fetchone()[0]) == 0
        )
        assert (
            int(v4_conn.execute("SELECT COUNT(*) FROM chat_messages_fts WHERE session_id = 'sess:v4'").fetchone()[0])
            == 0
        )
    finally:
        chk = close_workspace_connection(v4_conn, checkpoint=True)
        assert chk is not None and chk[0] == 0
