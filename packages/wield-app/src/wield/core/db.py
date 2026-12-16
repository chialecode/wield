"""Single-writer SQLite WAL engine, pure-SQL migrations, and CJK FTS5 helpers.

Enforces Wield's Windows SQLite WAL baseline (`architecture.md#storage-security`
and POC-5):
- `isolation_level=None` (manual transaction control)
- `PRAGMA busy_timeout=5000` applied BEFORE `PRAGMA journal_mode=WAL`
- `PRAGMA synchronous=NORMAL; PRAGMA foreign_keys=ON; PRAGMA temp_store=MEMORY;`
- All write transactions explicitly start with `BEGIN IMMEDIATE`
- Pure SQL `PRAGMA user_version` forward migrations (zero SQLAlchemy/Alembic)
- Graceful shutdown running `PRAGMA wal_checkpoint(TRUNCATE)`
- Zero-dependency CJK bigram + trailing-unigram tokenizer for accurate Mandarin
  substring search over SQLite FTS5 `unicode61`
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import sqlite3
from typing import Literal
import unicodedata
import uuid

from wield.core.paths import WieldPaths

DEFAULT_WORKSPACE_DB_FILENAME = "workspace.db"
DEFAULT_BUSY_TIMEOUT_MS = 5000
LATEST_SCHEMA_VERSION = 4

SQLITE_BUSY_CODE = 5
SQLITE_LOCKED_CODE = 6

WalCheckpointMode = Literal["PASSIVE", "FULL", "RESTART", "TRUNCATE"]


class SchemaMigrationError(RuntimeError):
    """Raised when `workspace.db` schema version is unsupported or migration fails."""


@dataclass(frozen=True, slots=True)
class SchemaMigration:
    """Single forward pure-SQL schema migration step indexed by `PRAGMA user_version`."""

    version: int
    description: str
    statements: tuple[str, ...]


SCHEMA_V1_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS library_roots (
        root_id TEXT PRIMARY KEY,
        root_path TEXT UNIQUE NOT NULL,
        label TEXT NOT NULL,
        added_at TEXT NOT NULL,
        last_scanned_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS media_files (
        media_key TEXT PRIMARY KEY,
        root_id TEXT,
        abs_path TEXT UNIQUE NOT NULL,
        rel_path TEXT NOT NULL,
        display_name TEXT NOT NULL,
        ext TEXT NOT NULL,
        size_bytes INTEGER NOT NULL,
        mtime_ns INTEGER NOT NULL,
        duration_ms INTEGER NOT NULL DEFAULT 0,
        transcript_status TEXT NOT NULL DEFAULT 'untranscribed',
        segment_count INTEGER NOT NULL DEFAULT 0,
        engine TEXT NOT NULL DEFAULT '',
        model_id TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_media_files_root_rel
        ON media_files (root_id, rel_path)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_media_files_status
        ON media_files (transcript_status)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_media_files_display_name
        ON media_files (display_name)
    """,
    """
    CREATE TABLE IF NOT EXISTS transcript_segments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        media_key TEXT NOT NULL REFERENCES media_files(media_key) ON DELETE CASCADE,
        segment_index INTEGER NOT NULL,
        start_ms INTEGER NOT NULL,
        end_ms INTEGER NOT NULL,
        text TEXT NOT NULL,
        confidence REAL,
        tokens_json TEXT NOT NULL DEFAULT '[]',
        UNIQUE (media_key, segment_index)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_transcript_segments_media_start
        ON transcript_segments (media_key, start_ms)
    """,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS transcript_segments_fts USING fts5(
        text,
        media_key UNINDEXED,
        segment_index UNINDEXED,
        tokenize='unicode61'
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_transcript_segments_after_delete
    AFTER DELETE ON transcript_segments
    BEGIN
        DELETE FROM transcript_segments_fts WHERE rowid = old.id;
    END
    """,
)

SCHEMA_V2_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS glossaries (
        glossary_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        source_language TEXT NOT NULL DEFAULT 'ja',
        target_language TEXT NOT NULL DEFAULT 'zh-CN',
        source_provider TEXT NOT NULL DEFAULT 'manual',
        source_refs_json TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_glossaries_updated_at
        ON glossaries (updated_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS glossary_entries (
        entry_id TEXT PRIMARY KEY,
        glossary_id TEXT NOT NULL REFERENCES glossaries(glossary_id) ON DELETE CASCADE,
        category TEXT NOT NULL DEFAULT 'custom',
        source_term TEXT NOT NULL,
        reading TEXT NOT NULL DEFAULT '',
        target_term TEXT NOT NULL DEFAULT '',
        aliases_json TEXT NOT NULL DEFAULT '[]',
        notes TEXT NOT NULL DEFAULT '',
        enabled INTEGER NOT NULL DEFAULT 1,
        source_provider TEXT NOT NULL DEFAULT 'manual',
        source_ref TEXT NOT NULL DEFAULT '',
        sort_order INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_glossary_entries_glossary_sort
        ON glossary_entries (glossary_id, sort_order, category, source_term)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_glossary_entries_glossary_enabled
        ON glossary_entries (glossary_id, enabled)
    """,
    """
    CREATE TABLE IF NOT EXISTS media_glossary_bindings (
        binding_id TEXT PRIMARY KEY,
        scope_kind TEXT NOT NULL CHECK (scope_kind IN ('media', 'root')),
        scope_key TEXT NOT NULL,
        glossary_id TEXT NOT NULL REFERENCES glossaries(glossary_id) ON DELETE CASCADE,
        priority INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        UNIQUE (scope_kind, scope_key, glossary_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_media_glossary_bindings_scope
        ON media_glossary_bindings (scope_kind, scope_key, priority)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_media_glossary_bindings_glossary
        ON media_glossary_bindings (glossary_id)
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_media_files_after_delete_glossary_bindings
    AFTER DELETE ON media_files
    BEGIN
        DELETE FROM media_glossary_bindings
        WHERE scope_kind = 'media' AND scope_key = old.media_key;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_library_roots_after_delete_glossary_bindings
    AFTER DELETE ON library_roots
    BEGIN
        DELETE FROM media_glossary_bindings
        WHERE scope_kind = 'root' AND scope_key = old.root_id;
    END
    """,
)

SCHEMA_V3_STATEMENTS: tuple[str, ...] = (
    "ALTER TABLE transcript_segments ADD COLUMN polished_text TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE transcript_segments ADD COLUMN translated_text TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE transcript_segments ADD COLUMN segment_language TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE transcript_segments ADD COLUMN translation_status TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE media_files ADD COLUMN source_language TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE media_files ADD COLUMN translation_status TEXT NOT NULL DEFAULT 'none'",
    "ALTER TABLE media_files ADD COLUMN translation_model TEXT NOT NULL DEFAULT ''",
)

SCHEMA_V4_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS chat_sessions (
        session_id TEXT PRIMARY KEY,
        title TEXT NOT NULL DEFAULT '',
        provider_id TEXT NOT NULL DEFAULT '',
        model TEXT NOT NULL DEFAULT '',
        system_prompt TEXT NOT NULL DEFAULT '',
        params_json TEXT NOT NULL DEFAULT '{}',
        pinned INTEGER NOT NULL DEFAULT 0,
        archived INTEGER NOT NULL DEFAULT 0,
        message_count INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_chat_sessions_pinned_updated
        ON chat_sessions (archived, pinned DESC, updated_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS chat_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        message_id TEXT UNIQUE NOT NULL,
        session_id TEXT NOT NULL REFERENCES chat_sessions(session_id) ON DELETE CASCADE,
        seq INTEGER NOT NULL,
        role TEXT NOT NULL CHECK (role IN ('system', 'user', 'assistant')),
        content TEXT NOT NULL DEFAULT '',
        reasoning_content TEXT NOT NULL DEFAULT '',
        reasoning_duration_ms INTEGER NOT NULL DEFAULT 0,
        model TEXT NOT NULL DEFAULT '',
        provider_id TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'completed' CHECK (status IN ('completed', 'streaming', 'stopped', 'error')),
        finish_reason TEXT NOT NULL DEFAULT '',
        error_message TEXT NOT NULL DEFAULT '',
        prompt_tokens INTEGER,
        completion_tokens INTEGER,
        total_tokens INTEGER,
        latency_ms INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (session_id, seq)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_chat_messages_session_seq
        ON chat_messages (session_id, seq)
    """,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS chat_messages_fts USING fts5(
        text,
        session_id UNINDEXED,
        message_id UNINDEXED,
        seq UNINDEXED,
        tokenize='unicode61'
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_chat_messages_after_delete
    AFTER DELETE ON chat_messages
    BEGIN
        DELETE FROM chat_messages_fts WHERE rowid = old.id;
    END
    """,
)

WORKSPACE_MIGRATIONS: tuple[SchemaMigration, ...] = (
    SchemaMigration(
        version=1,
        description="Initial workspace.db media library, transcript segments, and FTS5 index",
        statements=SCHEMA_V1_STATEMENTS,
    ),
    SchemaMigration(
        version=2,
        description="Add shared glossaries, glossary_entries, and media_glossary_bindings tables",
        statements=SCHEMA_V2_STATEMENTS,
    ),
    SchemaMigration(
        version=3,
        description="Add bilingual polish/translation metadata columns to transcript_segments and media_files",
        statements=SCHEMA_V3_STATEMENTS,
    ),
    SchemaMigration(
        version=4,
        description="Add chat_sessions, chat_messages, and chat_messages_fts tables for AI Workbench",
        statements=SCHEMA_V4_STATEMENTS,
    ),
)


def workspace_db_path_for(paths: WieldPaths) -> Path:
    """Return the canonical `workspace.db` path for a resolved Wield channel."""
    return paths.workspace / DEFAULT_WORKSPACE_DB_FILENAME


def is_sqlite_busy_error(exc: BaseException) -> bool:
    """Return True if an exception represents `SQLITE_BUSY` or `SQLITE_LOCKED`."""
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int) and (code & 0xFF) in (SQLITE_BUSY_CODE, SQLITE_LOCKED_CODE):
        return True
    msg = str(exc).lower()
    return "database is locked" in msg or "database table is locked" in msg or "sqlite_busy" in msg


def open_workspace_connection(
    db_path: Path | str,
    *,
    busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
    check_same_thread: bool = True,
) -> sqlite3.Connection:
    """Open a WAL-configured SQLite connection with explicit manual transactions."""
    if busy_timeout_ms < 0:
        raise ValueError(f"busy_timeout_ms must be non-negative, got {busy_timeout_ms}")

    raw_path = str(db_path)
    is_memory = raw_path == ":memory:" or raw_path.startswith("file:")
    if not is_memory:
        resolved = Path(db_path).expanduser()
        resolved.parent.mkdir(parents=True, exist_ok=True)
        raw_path = str(resolved)

    conn = sqlite3.connect(
        raw_path,
        timeout=max(0.1, busy_timeout_ms / 1000.0),
        isolation_level=None,
        check_same_thread=check_same_thread,
    )
    conn.row_factory = sqlite3.Row
    try:
        # POC-5 rule: set busy_timeout BEFORE switching journal_mode to WAL.
        conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)};")
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA temp_store=MEMORY;")
    except BaseException:
        conn.close()
        raise
    return conn


def read_connection_pragmas(conn: sqlite3.Connection) -> dict[str, str | int]:
    """Return active SQLite PRAGMA settings for diagnostics and verification."""
    journal_mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
    synchronous = int(conn.execute("PRAGMA synchronous;").fetchone()[0])
    busy_timeout = int(conn.execute("PRAGMA busy_timeout;").fetchone()[0])
    foreign_keys = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0])
    temp_store = int(conn.execute("PRAGMA temp_store;").fetchone()[0])
    user_version = int(conn.execute("PRAGMA user_version;").fetchone()[0])
    return {
        "journal_mode": journal_mode,
        "synchronous": synchronous,
        "busy_timeout": busy_timeout,
        "foreign_keys": foreign_keys,
        "temp_store": temp_store,
        "user_version": user_version,
    }


@contextmanager
def write_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Cursor]:
    """Execute a write transaction using explicit `BEGIN IMMEDIATE` (never `DEFERRED`).

    Supports safe nesting via `SAVEPOINT` when already inside an active
    `BEGIN IMMEDIATE` transaction, and rolls back cleanly on any exception.
    """
    if conn.isolation_level is not None:
        raise RuntimeError(
            "SQLite connection must use isolation_level=None so BEGIN IMMEDIATE transactions are explicit."
        )

    cur = conn.cursor()
    nested = conn.in_transaction
    savepoint_name = f"wield_sp_{uuid.uuid4().hex[:12]}" if nested else ""
    started = False
    try:
        if nested:
            cur.execute(f"SAVEPOINT {savepoint_name}")
        else:
            cur.execute("BEGIN IMMEDIATE")
        started = True
        yield cur
    except BaseException:
        if started:
            if nested:
                if conn.in_transaction:
                    conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint_name}")
                    conn.execute(f"RELEASE SAVEPOINT {savepoint_name}")
            elif conn.in_transaction:
                conn.execute("ROLLBACK")
        raise
    else:
        if started:
            if nested:
                if conn.in_transaction:
                    conn.execute(f"RELEASE SAVEPOINT {savepoint_name}")
            elif conn.in_transaction:
                conn.execute("COMMIT")
    finally:
        cur.close()


def get_schema_version(conn: sqlite3.Connection) -> int:
    """Read `PRAGMA user_version` from a SQLite connection."""
    row = conn.execute("PRAGMA user_version;").fetchone()
    return int(row[0]) if row is not None else 0


def migrate_workspace_db(
    conn: sqlite3.Connection,
    *,
    migrations: Sequence[SchemaMigration] = WORKSPACE_MIGRATIONS,
) -> int:
    """Apply pending pure-SQL forward migrations atomically via `PRAGMA user_version`."""
    ordered = sorted(migrations, key=lambda m: m.version)
    prev_version = 0
    for migration in ordered:
        if migration.version <= prev_version:
            raise SchemaMigrationError(
                "Migrations must have strictly ascending positive versions, "
                f"got {migration.version} after {prev_version}"
            )
        prev_version = migration.version

    latest_version = ordered[-1].version if ordered else 0
    current_version = get_schema_version(conn)
    if current_version > latest_version:
        raise SchemaMigrationError(
            f"Database schema version {current_version} is newer than supported version {latest_version}; "
            "refusing to downgrade."
        )

    for migration in ordered:
        if migration.version <= current_version:
            continue
        with write_transaction(conn) as cur:
            for statement in migration.statements:
                cur.execute(statement)
            cur.execute(f"PRAGMA user_version = {int(migration.version)};")
        current_version = migration.version

    return current_version


def init_workspace_db(
    db_path: Path | str,
    *,
    busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
    check_same_thread: bool = True,
) -> sqlite3.Connection:
    """Open `workspace.db` with WAL pragmas and apply all pending schema migrations."""
    conn = open_workspace_connection(
        db_path,
        busy_timeout_ms=busy_timeout_ms,
        check_same_thread=check_same_thread,
    )
    try:
        migrate_workspace_db(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def checkpoint_wal(
    conn: sqlite3.Connection,
    *,
    mode: WalCheckpointMode = "TRUNCATE",
) -> tuple[int, int, int]:
    """Run `PRAGMA wal_checkpoint(<mode>)` and return `(busy, log_frames, checkpointed_frames)`."""
    if mode not in ("PASSIVE", "FULL", "RESTART", "TRUNCATE"):
        raise ValueError(f"Unsupported WAL checkpoint mode: {mode!r}")
    row = conn.execute(f"PRAGMA wal_checkpoint({mode});").fetchone()
    if row is None:
        return (0, 0, 0)
    return (int(row[0]), int(row[1]), int(row[2]))


def close_workspace_connection(
    conn: sqlite3.Connection,
    *,
    checkpoint: bool = True,
) -> tuple[int, int, int] | None:
    """Gracefully checkpoint (`TRUNCATE`) and close a SQLite WAL connection."""
    result: tuple[int, int, int] | None = None
    try:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        if checkpoint:
            result = checkpoint_wal(conn, mode="TRUNCATE")
    finally:
        conn.close()
    return result


def is_cjk_char(ch: str) -> bool:
    """Return True if `ch` is a CJK ideograph, Kana, or Hangul syllable."""
    if len(ch) != 1:
        return False
    code = ord(ch)
    return (
        0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF
        or 0x3040 <= code <= 0x309F
        or 0x30A0 <= code <= 0x30FF
        or 0xAC00 <= code <= 0xD7AF
        or 0x20000 <= code <= 0x2EBEF
    )


RunKind = Literal["cjk", "alpha", "digit"]


def _char_run_kind(ch: str) -> RunKind | None:
    if is_cjk_char(ch):
        return "cjk"
    if ch.isdigit():
        return "digit"
    if ch.isalpha():
        return "alpha"
    return None


def _split_script_runs(normalized_text: str) -> list[tuple[RunKind, str]]:
    """Split NFKC-normalized text into `(kind, run_text)` runs across CJK/alpha/digit boundaries."""
    runs: list[tuple[RunKind, str]] = []
    current_chars: list[str] = []
    current_kind: RunKind | None = None

    def _flush() -> None:
        nonlocal current_kind
        if current_chars and current_kind is not None:
            runs.append((current_kind, "".join(current_chars)))
        current_chars.clear()
        current_kind = None

    for ch in normalized_text:
        kind = _char_run_kind(ch)
        if kind is None:
            _flush()
            continue
        if kind != current_kind:
            _flush()
            current_kind = kind
        current_chars.append(ch if kind == "cjk" else ch.lower())

    _flush()
    return runs


def tokenize_for_fts5(text: str) -> str:
    """Tokenize text into CJK bigrams + trailing unigrams and Latin/numeric word tokens.

    For a CJK run `c0 c1 ... c(n-1)` with `n >= 2`, emits overlapping bigrams
    `c0c1 c1c2 ... c(n-2)c(n-1)` followed by the trailing unigram `c(n-1)`.
    Non-CJK alphanumeric spans split across alpha/digit boundaries (e.g. `RTX4070`
    -> `rtx 4070`) so queries like `4070显卡` or `RTX4070` both hit FTS5 cleanly.
    """
    if not text:
        return ""
    normalized = unicodedata.normalize("NFKC", text)
    tokens: list[str] = []
    for kind, run in _split_script_runs(normalized):
        if kind == "cjk":
            if len(run) == 1:
                tokens.append(run)
            else:
                for idx in range(len(run) - 1):
                    tokens.append(run[idx : idx + 2])
                tokens.append(run[-1])
        else:
            tokens.append(run)
    return " ".join(tokens)


def build_fts5_match_query(query: str) -> str:
    """Convert a user search string into a safe FTS5 `MATCH` query for CJK + Latin text.

    Returns an empty string when `query` contains no searchable characters.
    """
    if not query or not query.strip():
        return ""

    normalized = unicodedata.normalize("NFKC", query)
    clauses: list[str] = []
    for raw_term in normalized.split():
        for kind, run in _split_script_runs(raw_term):
            escaped = run.replace('"', '""')
            if kind == "cjk":
                if len(run) == 1:
                    clauses.append(f'"{escaped}"*')
                else:
                    bigrams = [run[idx : idx + 2].replace('"', '""') for idx in range(len(run) - 1)]
                    clauses.append('"' + " ".join(bigrams) + '"')
            else:
                clauses.append(f'"{escaped}"*')

    return " AND ".join(clauses)


def extract_contiguous_mixed_terms(query: str) -> tuple[str, ...]:
    """Return lowercased NFKC multi-script contiguous spans requiring exact post-verification.

    For example, `"4070显卡"` (digit+CJK) or `"RTX4070"` (alpha+digit) split across
    script boundaries in FTS5; verifying `term in nfkc_text.lower()` guarantees zero
    false positives when the sub-tokens appear separately in the same segment.
    """
    if not query or not query.strip():
        return ()

    normalized = unicodedata.normalize("NFKC", query)
    mixed_spans: list[str] = []
    buf: list[str] = []
    kinds_seen: set[RunKind] = set()

    def _flush() -> None:
        if buf and len(kinds_seen) >= 2:
            mixed_spans.append("".join(buf).lower())
        buf.clear()
        kinds_seen.clear()

    for ch in normalized:
        kind = _char_run_kind(ch)
        if kind is None:
            _flush()
            continue
        buf.append(ch)
        kinds_seen.add(kind)

    _flush()
    return tuple(mixed_spans)


__all__ = [
    "DEFAULT_BUSY_TIMEOUT_MS",
    "DEFAULT_WORKSPACE_DB_FILENAME",
    "LATEST_SCHEMA_VERSION",
    "SQLITE_BUSY_CODE",
    "SQLITE_LOCKED_CODE",
    "SCHEMA_V1_STATEMENTS",
    "SCHEMA_V2_STATEMENTS",
    "SCHEMA_V3_STATEMENTS",
    "SCHEMA_V4_STATEMENTS",
    "SchemaMigration",
    "SchemaMigrationError",
    "WORKSPACE_MIGRATIONS",
    "WalCheckpointMode",
    "build_fts5_match_query",
    "checkpoint_wal",
    "close_workspace_connection",
    "extract_contiguous_mixed_terms",
    "get_schema_version",
    "init_workspace_db",
    "is_cjk_char",
    "is_sqlite_busy_error",
    "migrate_workspace_db",
    "open_workspace_connection",
    "read_connection_pragmas",
    "tokenize_for_fts5",
    "workspace_db_path_for",
    "write_transaction",
]
