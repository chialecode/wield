"""SQLite WAL persistence store (`GlossaryStore`) for shared glossaries and media bindings.

Built on `wield.core.db` (`workspace.db` schema v2, `BEGIN IMMEDIATE` transactions, `ON DELETE CASCADE`)
and `wield.sdk.glossary_types` frozen contracts. Kept 100% headless with zero Qt dependencies so both
`glossary_hub` and `subtitle_studio` share persisted glossaries cleanly without cross-tool imports.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3
from typing import Literal
import unicodedata
import uuid

from wield.core.db import (
    DEFAULT_BUSY_TIMEOUT_MS,
    LATEST_SCHEMA_VERSION,
    close_workspace_connection,
    get_schema_version,
    migrate_workspace_db,
    open_workspace_connection,
    write_transaction,
)
from wield.sdk.glossary_types import (
    GlossaryBinding,
    GlossaryCategory,
    GlossaryEntry,
    GlossaryScopeKind,
    GlossarySet,
    normalize_glossary_term_key,
)


@dataclass(frozen=True, slots=True)
class MergeEntriesResult:
    """Summary counters produced by `GlossaryStore.bulk_merge_entries`."""

    glossary_id: str
    added: int
    updated: int
    skipped: int
    total_entries: int


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clean_text(value: str) -> str:
    return value.replace("\r\n", "\n").replace("\r", "\n").strip()


def _normalize_aliases(
    aliases: Sequence[str],
    *,
    exclude_terms: Sequence[str] = (),
) -> tuple[str, ...]:
    excluded = {normalize_glossary_term_key(t) for t in exclude_terms if t.strip()}
    seen: set[str] = set()
    ordered: list[str] = []
    for raw in aliases:
        cleaned = " ".join(str(raw).split())
        key = normalize_glossary_term_key(cleaned)
        if not cleaned or not key or key in excluded or key in seen:
            continue
        seen.add(key)
        ordered.append(cleaned)
    return tuple(ordered)


def _normalize_refs(refs: Sequence[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for raw in refs:
        cleaned = str(raw).strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            ordered.append(cleaned)
    return tuple(ordered)


def _merge_notes(existing: str, incoming: str) -> str:
    base = _clean_text(existing)
    add = _clean_text(incoming)
    if not add:
        return base
    if not base:
        return add
    if normalize_glossary_term_key(add) in normalize_glossary_term_key(base):
        return base

    def _split_parts(text: str) -> list[str]:
        normalized = text.replace("；", ";").replace(" | ", ";")
        return [part.strip() for part in normalized.split(";") if part.strip()]

    existing_parts = _split_parts(base)
    existing_keys = {normalize_glossary_term_key(p) for p in existing_parts}
    merged = list(existing_parts)
    for part in _split_parts(add):
        key = normalize_glossary_term_key(part)
        if key and key not in existing_keys:
            existing_keys.add(key)
            merged.append(part)
    return "；".join(merged)


def _deserialize_str_list(raw_json: str) -> tuple[str, ...]:
    if not raw_json or raw_json == "[]":
        return ()
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError:
        return ()
    if not isinstance(parsed, list):
        return ()
    return tuple(str(item).strip() for item in parsed if str(item).strip())


def _serialize_str_list(items: Sequence[str]) -> str:
    if not items:
        return "[]"
    return json.dumps(list(items), ensure_ascii=False, separators=(",", ":"))


def _validate_scope_kind(scope_kind: str) -> GlossaryScopeKind:
    cleaned = scope_kind.strip().lower()
    if cleaned == "media":
        return "media"
    if cleaned == "root":
        return "root"
    raise ValueError(f"Unsupported binding scope_kind: {scope_kind!r}; expected 'media' or 'root'")


def _coerce_category(category: GlossaryCategory | str) -> GlossaryCategory:
    if isinstance(category, GlossaryCategory):
        return category
    return GlossaryCategory(str(category).strip().lower())


def _row_to_glossary_set(row: sqlite3.Row) -> GlossarySet:
    return GlossarySet(
        glossary_id=str(row["glossary_id"]),
        name=str(row["name"]),
        description=str(row["description"]),
        source_language=str(row["source_language"]),
        target_language=str(row["target_language"]),
        source_provider=str(row["source_provider"]),
        source_refs=_deserialize_str_list(str(row["source_refs_json"])),
        entry_count=int(row["entry_count"]),
        enabled_entry_count=int(row["enabled_entry_count"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _row_to_glossary_entry(row: sqlite3.Row) -> GlossaryEntry:
    raw_cat = str(row["category"]).strip().lower()
    try:
        category = GlossaryCategory(raw_cat)
    except ValueError:
        category = GlossaryCategory.CUSTOM
    return GlossaryEntry(
        entry_id=str(row["entry_id"]),
        glossary_id=str(row["glossary_id"]),
        category=category,
        source_term=str(row["source_term"]),
        reading=str(row["reading"]),
        target_term=str(row["target_term"]),
        aliases=_deserialize_str_list(str(row["aliases_json"])),
        notes=str(row["notes"]),
        enabled=bool(int(row["enabled"])),
        source_provider=str(row["source_provider"]),
        source_ref=str(row["source_ref"]),
        sort_order=int(row["sort_order"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _row_to_binding(row: sqlite3.Row) -> GlossaryBinding:
    return GlossaryBinding(
        binding_id=str(row["binding_id"]),
        scope_kind=_validate_scope_kind(str(row["scope_kind"])),
        scope_key=str(row["scope_key"]),
        glossary_id=str(row["glossary_id"]),
        priority=int(row["priority"]),
        created_at=str(row["created_at"]),
    )


def resolve_glossary_store_db_path(store: GlossaryStore) -> Path | None:
    """Inspect the underlying SQLite file path of `store`, or return `None` for `:memory:` DBs."""
    try:
        rows = store.connection.execute("PRAGMA database_list;").fetchall()
    except sqlite3.Error:
        return None
    for row in rows:
        name = str(row[1]) if len(row) > 1 else ""
        raw_file = str(row[2]) if len(row) > 2 else ""
        if name == "main" and raw_file and raw_file != ":memory:":
            return Path(raw_file)
    return None


class GlossaryStore:
    """SQLite WAL store for shared glossaries, proper-noun entries, and media/root bindings."""

    def __init__(
        self,
        db_path_or_conn: Path | str | sqlite3.Connection,
        *,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
        check_same_thread: bool = True,
        owns_connection: bool | None = None,
    ) -> None:
        if isinstance(db_path_or_conn, sqlite3.Connection):
            self._conn = db_path_or_conn
            self._owns_connection = False if owns_connection is None else owns_connection
            if get_schema_version(self._conn) != LATEST_SCHEMA_VERSION:
                migrate_workspace_db(self._conn)
        else:
            self._conn = open_workspace_connection(
                db_path_or_conn,
                busy_timeout_ms=busy_timeout_ms,
                check_same_thread=check_same_thread,
            )
            try:
                migrate_workspace_db(self._conn)
            except BaseException:
                self._conn.close()
                raise
            self._owns_connection = True if owns_connection is None else owns_connection
        self._closed = False

    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    def close(self, *, checkpoint: bool = True) -> tuple[int, int, int] | None:
        """Close the owned SQLite connection cleanly (running `wal_checkpoint(TRUNCATE)`)."""
        if self._closed:
            return None
        self._closed = True
        if self._owns_connection:
            return close_workspace_connection(self._conn, checkpoint=checkpoint)
        return None

    def __enter__(self) -> GlossaryStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Glossary Sets CRUD
    # ------------------------------------------------------------------

    _SELECT_GLOSSARY_SQL = """
        SELECT
            g.glossary_id,
            g.name,
            g.description,
            g.source_language,
            g.target_language,
            g.source_provider,
            g.source_refs_json,
            g.created_at,
            g.updated_at,
            COALESCE(c.entry_count, 0) AS entry_count,
            COALESCE(c.enabled_entry_count, 0) AS enabled_entry_count
        FROM glossaries g
        LEFT JOIN (
            SELECT
                glossary_id,
                COUNT(*) AS entry_count,
                SUM(CASE WHEN enabled != 0 THEN 1 ELSE 0 END) AS enabled_entry_count
            FROM glossary_entries
            GROUP BY glossary_id
        ) c ON c.glossary_id = g.glossary_id
    """

    def create_glossary(
        self,
        name: str,
        *,
        description: str = "",
        source_language: str = "ja",
        target_language: str = "zh-CN",
        source_provider: str = "manual",
        source_refs: Sequence[str] = (),
        glossary_id: str | None = None,
    ) -> GlossarySet:
        """Create and persist a new named glossary set."""
        cleaned_name = _clean_text(name)
        if not cleaned_name:
            raise ValueError("Glossary name must not be empty")
        gid = (glossary_id or "").strip() or f"glos:{uuid.uuid4().hex[:16]}"
        now = _utc_now_iso()
        refs = _normalize_refs(source_refs)
        with write_transaction(self._conn) as cur:
            cur.execute(
                """
                INSERT INTO glossaries (
                    glossary_id, name, description, source_language, target_language,
                    source_provider, source_refs_json, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    gid,
                    cleaned_name,
                    _clean_text(description),
                    source_language.strip() or "ja",
                    target_language.strip() or "zh-CN",
                    source_provider.strip() or "manual",
                    _serialize_str_list(refs),
                    now,
                    now,
                ),
            )
        created = self.get_glossary(gid)
        assert created is not None
        return created

    def get_glossary(self, glossary_id: str) -> GlossarySet | None:
        """Return a single `GlossarySet` with entry counts, or `None` if absent."""
        row = self._conn.execute(
            f"{self._SELECT_GLOSSARY_SQL} WHERE g.glossary_id = ?",
            (glossary_id,),
        ).fetchone()
        return _row_to_glossary_set(row) if row is not None else None

    def list_glossaries(self) -> list[GlossarySet]:
        """List all persisted glossaries ordered by most recently updated first."""
        rows = self._conn.execute(
            f"{self._SELECT_GLOSSARY_SQL} ORDER BY g.updated_at DESC, g.name COLLATE NOCASE ASC"
        ).fetchall()
        return [_row_to_glossary_set(row) for row in rows]

    def rename_glossary(self, glossary_id: str, new_name: str) -> GlossarySet:
        """Rename an existing glossary set."""
        return self.update_glossary(glossary_id, name=new_name)

    def update_glossary(
        self,
        glossary_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        source_language: str | None = None,
        target_language: str | None = None,
        source_provider: str | None = None,
        source_refs: Sequence[str] | None = None,
    ) -> GlossarySet:
        """Update selected metadata fields on an existing glossary set."""
        existing = self.get_glossary(glossary_id)
        if existing is None:
            raise KeyError(f"Unknown glossary_id: {glossary_id!r}")

        next_name = existing.name if name is None else _clean_text(name)
        if not next_name:
            raise ValueError("Glossary name must not be empty")
        next_desc = existing.description if description is None else _clean_text(description)
        next_src_lang = existing.source_language if source_language is None else (source_language.strip() or "ja")
        next_tgt_lang = existing.target_language if target_language is None else (target_language.strip() or "zh-CN")
        next_provider = existing.source_provider if source_provider is None else (source_provider.strip() or "manual")
        next_refs = existing.source_refs if source_refs is None else _normalize_refs(source_refs)
        now = _utc_now_iso()

        with write_transaction(self._conn) as cur:
            cur.execute(
                """
                UPDATE glossaries
                SET name = ?, description = ?, source_language = ?, target_language = ?,
                    source_provider = ?, source_refs_json = ?, updated_at = ?
                WHERE glossary_id = ?
                """,
                (
                    next_name,
                    next_desc,
                    next_src_lang,
                    next_tgt_lang,
                    next_provider,
                    _serialize_str_list(next_refs),
                    now,
                    glossary_id,
                ),
            )
        updated = self.get_glossary(glossary_id)
        assert updated is not None
        return updated

    def delete_glossary(self, glossary_id: str) -> bool:
        """Delete a glossary set along with cascaded entries and media/root bindings."""
        with write_transaction(self._conn) as cur:
            cur.execute("DELETE FROM glossaries WHERE glossary_id = ?", (glossary_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Glossary Entries CRUD & Smart Dedup Merge
    # ------------------------------------------------------------------

    def add_entry(
        self,
        glossary_id: str,
        *,
        source_term: str,
        category: GlossaryCategory | str = GlossaryCategory.CUSTOM,
        reading: str = "",
        target_term: str = "",
        aliases: Sequence[str] = (),
        notes: str = "",
        enabled: bool = True,
        source_provider: str = "manual",
        source_ref: str = "",
        sort_order: int | None = None,
        entry_id: str | None = None,
    ) -> GlossaryEntry:
        """Add a single proper-noun entry to `glossary_id`."""
        cleaned_source = " ".join(source_term.split())
        if not cleaned_source:
            raise ValueError("Glossary entry source_term must not be empty")
        cat = _coerce_category(category)
        cleaned_reading = " ".join(reading.split())
        cleaned_target = " ".join(target_term.split())
        cleaned_aliases = _normalize_aliases(aliases, exclude_terms=(cleaned_source, cleaned_target))
        cleaned_notes = _clean_text(notes)
        eid = (entry_id or "").strip() or f"ent:{uuid.uuid4().hex[:16]}"
        now = _utc_now_iso()

        with write_transaction(self._conn) as cur:
            exists = cur.execute("SELECT 1 FROM glossaries WHERE glossary_id = ?", (glossary_id,)).fetchone()
            if exists is None:
                raise KeyError(f"Unknown glossary_id: {glossary_id!r}")
            if sort_order is None:
                row = cur.execute(
                    "SELECT COALESCE(MAX(sort_order), -1) + 1 FROM glossary_entries WHERE glossary_id = ?",
                    (glossary_id,),
                ).fetchone()
                eff_order = int(row[0]) if row is not None else 0
            else:
                eff_order = int(sort_order)

            cur.execute(
                """
                INSERT INTO glossary_entries (
                    entry_id, glossary_id, category, source_term, reading, target_term,
                    aliases_json, notes, enabled, source_provider, source_ref, sort_order,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    eid,
                    glossary_id,
                    cat.value,
                    cleaned_source,
                    cleaned_reading,
                    cleaned_target,
                    _serialize_str_list(cleaned_aliases),
                    cleaned_notes,
                    1 if enabled else 0,
                    source_provider.strip() or "manual",
                    source_ref.strip(),
                    eff_order,
                    now,
                    now,
                ),
            )
            cur.execute("UPDATE glossaries SET updated_at = ? WHERE glossary_id = ?", (now, glossary_id))

        created = self.get_entry(eid)
        assert created is not None
        return created

    def get_entry(self, entry_id: str) -> GlossaryEntry | None:
        """Fetch a single glossary entry by `entry_id`, or `None` if absent."""
        row = self._conn.execute(
            "SELECT * FROM glossary_entries WHERE entry_id = ?",
            (entry_id,),
        ).fetchone()
        return _row_to_glossary_entry(row) if row is not None else None

    def list_entries(
        self,
        glossary_id: str,
        *,
        category: GlossaryCategory | str | None = None,
        only_enabled: bool = False,
        search_query: str = "",
    ) -> list[GlossaryEntry]:
        """List entries in `glossary_id` with optional category, enabled, and text filters."""
        clauses = ["glossary_id = ?"]
        params: list[object] = [glossary_id]
        if category is not None:
            clauses.append("category = ?")
            params.append(_coerce_category(category).value)
        if only_enabled:
            clauses.append("enabled != 0")

        sql = (
            "SELECT * FROM glossary_entries WHERE "
            + " AND ".join(clauses)
            + " ORDER BY sort_order ASC, created_at ASC, entry_id ASC"
        )
        rows = self._conn.execute(sql, params).fetchall()
        entries = [_row_to_glossary_entry(row) for row in rows]

        cleaned_query = search_query.strip()
        if not cleaned_query:
            return entries
        q_norm = unicodedata.normalize("NFKC", cleaned_query).casefold()
        matched: list[GlossaryEntry] = []
        for entry in entries:
            haystack = " ".join((entry.source_term, entry.reading, entry.target_term, *entry.aliases, entry.notes))
            if q_norm in unicodedata.normalize("NFKC", haystack).casefold():
                matched.append(entry)
        return matched

    def update_entry(
        self,
        entry_id: str,
        *,
        category: GlossaryCategory | str | None = None,
        source_term: str | None = None,
        reading: str | None = None,
        target_term: str | None = None,
        aliases: Sequence[str] | None = None,
        notes: str | None = None,
        enabled: bool | None = None,
        sort_order: int | None = None,
    ) -> GlossaryEntry:
        """Update fields on an existing glossary entry."""
        existing = self.get_entry(entry_id)
        if existing is None:
            raise KeyError(f"Unknown entry_id: {entry_id!r}")

        next_source = existing.source_term if source_term is None else " ".join(source_term.split())
        if not next_source:
            raise ValueError("Glossary entry source_term must not be empty")
        next_cat = existing.category if category is None else _coerce_category(category)
        next_reading = existing.reading if reading is None else " ".join(reading.split())
        next_target = existing.target_term if target_term is None else " ".join(target_term.split())
        next_aliases = (
            _normalize_aliases(existing.aliases, exclude_terms=(next_source, next_target))
            if aliases is None
            else _normalize_aliases(aliases, exclude_terms=(next_source, next_target))
        )
        next_notes = existing.notes if notes is None else _clean_text(notes)
        next_enabled = existing.enabled if enabled is None else bool(enabled)
        next_order = existing.sort_order if sort_order is None else int(sort_order)
        now = _utc_now_iso()

        with write_transaction(self._conn) as cur:
            cur.execute(
                """
                UPDATE glossary_entries
                SET category = ?, source_term = ?, reading = ?, target_term = ?,
                    aliases_json = ?, notes = ?, enabled = ?, sort_order = ?, updated_at = ?
                WHERE entry_id = ?
                """,
                (
                    next_cat.value,
                    next_source,
                    next_reading,
                    next_target,
                    _serialize_str_list(next_aliases),
                    next_notes,
                    1 if next_enabled else 0,
                    next_order,
                    now,
                    entry_id,
                ),
            )
            cur.execute("UPDATE glossaries SET updated_at = ? WHERE glossary_id = ?", (now, existing.glossary_id))

        updated = self.get_entry(entry_id)
        assert updated is not None
        return updated

    def set_entry_enabled(self, entry_id: str, enabled: bool) -> GlossaryEntry:
        """Toggle the `enabled` flag on a single glossary entry."""
        return self.update_entry(entry_id, enabled=bool(enabled))

    def set_all_entries_enabled(
        self,
        glossary_id: str,
        enabled: bool,
        *,
        category: GlossaryCategory | str | None = None,
    ) -> int:
        """Batch-enable or disable entries in `glossary_id` (optionally scoped to one category)."""
        now = _utc_now_iso()
        with write_transaction(self._conn) as cur:
            exists = cur.execute("SELECT 1 FROM glossaries WHERE glossary_id = ?", (glossary_id,)).fetchone()
            if exists is None:
                raise KeyError(f"Unknown glossary_id: {glossary_id!r}")
            if category is not None:
                cur.execute(
                    """
                    UPDATE glossary_entries
                    SET enabled = ?, updated_at = ?
                    WHERE glossary_id = ? AND category = ?
                    """,
                    (1 if enabled else 0, now, glossary_id, _coerce_category(category).value),
                )
            else:
                cur.execute(
                    """
                    UPDATE glossary_entries
                    SET enabled = ?, updated_at = ?
                    WHERE glossary_id = ?
                    """,
                    (1 if enabled else 0, now, glossary_id),
                )
            affected = int(cur.rowcount)
            cur.execute("UPDATE glossaries SET updated_at = ? WHERE glossary_id = ?", (now, glossary_id))
            return affected

    def delete_entry(self, entry_id: str) -> bool:
        """Delete a single glossary entry and update parent glossary timestamp."""
        existing = self.get_entry(entry_id)
        if existing is None:
            return False
        now = _utc_now_iso()
        with write_transaction(self._conn) as cur:
            cur.execute("DELETE FROM glossary_entries WHERE entry_id = ?", (entry_id,))
            deleted = cur.rowcount > 0
            if deleted:
                cur.execute(
                    "UPDATE glossaries SET updated_at = ? WHERE glossary_id = ?",
                    (now, existing.glossary_id),
                )
            return deleted

    def bulk_merge_entries(
        self,
        glossary_id: str,
        entries: Sequence[GlossaryEntry],
        *,
        source_refs: Sequence[str] = (),
        source_provider: str | None = None,
    ) -> MergeEntriesResult:
        """Smartly deduplicate and merge `entries` into `glossary_id` while preserving manual edits.

        Deduplication key: normalized `(source_term, category)` (NFKC + collapsed spaces + casefold).
        For matching existing entries:
        - Preserves existing `source_term`, `enabled` state, and any non-empty `target_term`/`reading`
          (filling blanks only when incoming data supplies a missing value).
        - Merges `aliases` as a deduplicated union and appends distinct `notes` clauses.
        """
        now = _utc_now_iso()
        added = 0
        updated = 0
        skipped = 0

        with write_transaction(self._conn) as cur:
            g_row = cur.execute(
                "SELECT source_provider, source_refs_json FROM glossaries WHERE glossary_id = ?",
                (glossary_id,),
            ).fetchone()
            if g_row is None:
                raise KeyError(f"Unknown glossary_id: {glossary_id!r}")

            existing_rows = cur.execute(
                "SELECT * FROM glossary_entries WHERE glossary_id = ? ORDER BY sort_order ASC, entry_id ASC",
                (glossary_id,),
            ).fetchall()
            existing_by_key: dict[tuple[str, GlossaryCategory], GlossaryEntry] = {}
            next_sort = 0
            for row in existing_rows:
                parsed = _row_to_glossary_entry(row)
                key = (normalize_glossary_term_key(parsed.source_term), parsed.category)
                existing_by_key.setdefault(key, parsed)
                if parsed.sort_order >= next_sort:
                    next_sort = parsed.sort_order + 1

            for incoming in entries:
                cleaned_source = " ".join(incoming.source_term.split())
                term_key = normalize_glossary_term_key(cleaned_source)
                if not cleaned_source or not term_key:
                    skipped += 1
                    continue

                cat = _coerce_category(incoming.category)
                dedup_key = (term_key, cat)
                inc_reading = " ".join(incoming.reading.split())
                inc_target = " ".join(incoming.target_term.split())
                inc_notes = _clean_text(incoming.notes)

                existing = existing_by_key.get(dedup_key)
                if existing is None:
                    eid = (incoming.entry_id or "").strip()
                    if not eid or cur.execute("SELECT 1 FROM glossary_entries WHERE entry_id = ?", (eid,)).fetchone():
                        eid = f"ent:{uuid.uuid4().hex[:16]}"
                    cleaned_aliases = _normalize_aliases(
                        incoming.aliases,
                        exclude_terms=(cleaned_source, inc_target),
                    )
                    cur.execute(
                        """
                        INSERT INTO glossary_entries (
                            entry_id, glossary_id, category, source_term, reading, target_term,
                            aliases_json, notes, enabled, source_provider, source_ref, sort_order,
                            created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            eid,
                            glossary_id,
                            cat.value,
                            cleaned_source,
                            inc_reading,
                            inc_target,
                            _serialize_str_list(cleaned_aliases),
                            inc_notes,
                            1 if incoming.enabled else 0,
                            (incoming.source_provider or source_provider or "manual").strip() or "manual",
                            incoming.source_ref.strip(),
                            next_sort,
                            now,
                            now,
                        ),
                    )
                    inserted = GlossaryEntry(
                        entry_id=eid,
                        glossary_id=glossary_id,
                        category=cat,
                        source_term=cleaned_source,
                        reading=inc_reading,
                        target_term=inc_target,
                        aliases=cleaned_aliases,
                        notes=inc_notes,
                        enabled=incoming.enabled,
                        source_provider=(incoming.source_provider or source_provider or "manual").strip() or "manual",
                        source_ref=incoming.source_ref.strip(),
                        sort_order=next_sort,
                        created_at=now,
                        updated_at=now,
                    )
                    existing_by_key[dedup_key] = inserted
                    next_sort += 1
                    added += 1
                else:
                    # Preserve manual edits: only fill missing reading/target_term, union aliases & merge notes.
                    merged_reading = existing.reading or inc_reading
                    merged_target = existing.target_term or inc_target
                    merged_aliases = _normalize_aliases(
                        (*existing.aliases, *incoming.aliases),
                        exclude_terms=(existing.source_term, merged_target),
                    )
                    merged_notes = _merge_notes(existing.notes, inc_notes)
                    merged_ref = existing.source_ref or incoming.source_ref.strip()

                    changed = (
                        merged_reading != existing.reading
                        or merged_target != existing.target_term
                        or merged_aliases != existing.aliases
                        or merged_notes != existing.notes
                        or merged_ref != existing.source_ref
                    )
                    if changed:
                        cur.execute(
                            """
                            UPDATE glossary_entries
                            SET reading = ?, target_term = ?, aliases_json = ?, notes = ?,
                                source_ref = ?, updated_at = ?
                            WHERE entry_id = ?
                            """,
                            (
                                merged_reading,
                                merged_target,
                                _serialize_str_list(merged_aliases),
                                merged_notes,
                                merged_ref,
                                now,
                                existing.entry_id,
                            ),
                        )
                        existing_by_key[dedup_key] = GlossaryEntry(
                            entry_id=existing.entry_id,
                            glossary_id=existing.glossary_id,
                            category=existing.category,
                            source_term=existing.source_term,
                            reading=merged_reading,
                            target_term=merged_target,
                            aliases=merged_aliases,
                            notes=merged_notes,
                            enabled=existing.enabled,
                            source_provider=existing.source_provider,
                            source_ref=merged_ref,
                            sort_order=existing.sort_order,
                            created_at=existing.created_at,
                            updated_at=now,
                        )
                        updated += 1
                    else:
                        skipped += 1

            # Merge provenance refs onto parent glossary.
            existing_refs = _deserialize_str_list(str(g_row["source_refs_json"]))
            merged_refs = _normalize_refs((*existing_refs, *source_refs))
            existing_provider = str(g_row["source_provider"])
            next_provider = existing_provider
            if source_provider and source_provider.strip():
                sp = source_provider.strip()
                if existing_provider == "manual" and sp != "manual":
                    next_provider = sp
                elif existing_provider != sp and existing_provider != "mixed":
                    next_provider = "mixed"

            cur.execute(
                """
                UPDATE glossaries
                SET source_provider = ?, source_refs_json = ?, updated_at = ?
                WHERE glossary_id = ?
                """,
                (next_provider, _serialize_str_list(merged_refs), now, glossary_id),
            )
            total_row = cur.execute(
                "SELECT COUNT(*) FROM glossary_entries WHERE glossary_id = ?",
                (glossary_id,),
            ).fetchone()
            total_entries = int(total_row[0]) if total_row is not None else 0

        return MergeEntriesResult(
            glossary_id=glossary_id,
            added=added,
            updated=updated,
            skipped=skipped,
            total_entries=total_entries,
        )

    # ------------------------------------------------------------------
    # Media & Library Root Bindings
    # ------------------------------------------------------------------

    def bind_glossary(
        self,
        scope_kind: Literal["media", "root"],
        scope_key: str,
        glossary_id: str,
        *,
        priority: int = 0,
    ) -> GlossaryBinding:
        """Bind `glossary_id` to a media file (`media`) or library root (`root`) idempotently."""
        kind = _validate_scope_kind(scope_kind)
        key = scope_key.strip()
        if not key:
            raise ValueError("Binding scope_key must not be empty")
        now = _utc_now_iso()

        with write_transaction(self._conn) as cur:
            exists = cur.execute("SELECT 1 FROM glossaries WHERE glossary_id = ?", (glossary_id,)).fetchone()
            if exists is None:
                raise KeyError(f"Unknown glossary_id: {glossary_id!r}")

            existing = cur.execute(
                """
                SELECT * FROM media_glossary_bindings
                WHERE scope_kind = ? AND scope_key = ? AND glossary_id = ?
                """,
                (kind, key, glossary_id),
            ).fetchone()
            if existing is not None:
                cur.execute(
                    "UPDATE media_glossary_bindings SET priority = ? WHERE binding_id = ?",
                    (int(priority), str(existing["binding_id"])),
                )
                row = cur.execute(
                    "SELECT * FROM media_glossary_bindings WHERE binding_id = ?",
                    (str(existing["binding_id"]),),
                ).fetchone()
                assert row is not None
                return _row_to_binding(row)

            bid = f"bind:{uuid.uuid4().hex[:16]}"
            cur.execute(
                """
                INSERT INTO media_glossary_bindings (
                    binding_id, scope_kind, scope_key, glossary_id, priority, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (bid, kind, key, glossary_id, int(priority), now),
            )
            row = cur.execute(
                "SELECT * FROM media_glossary_bindings WHERE binding_id = ?",
                (bid,),
            ).fetchone()
            assert row is not None
            return _row_to_binding(row)

    def unbind_glossary(
        self,
        scope_kind: Literal["media", "root"],
        scope_key: str,
        glossary_id: str,
    ) -> bool:
        """Remove a specific glossary binding for `(scope_kind, scope_key, glossary_id)`."""
        kind = _validate_scope_kind(scope_kind)
        with write_transaction(self._conn) as cur:
            cur.execute(
                """
                DELETE FROM media_glossary_bindings
                WHERE scope_kind = ? AND scope_key = ? AND glossary_id = ?
                """,
                (kind, scope_key.strip(), glossary_id),
            )
            return cur.rowcount > 0

    def clear_bindings(self, scope_kind: Literal["media", "root"], scope_key: str) -> int:
        """Remove all glossary bindings attached to `(scope_kind, scope_key)`."""
        kind = _validate_scope_kind(scope_kind)
        with write_transaction(self._conn) as cur:
            cur.execute(
                "DELETE FROM media_glossary_bindings WHERE scope_kind = ? AND scope_key = ?",
                (kind, scope_key.strip()),
            )
            return int(cur.rowcount)

    def list_bindings(
        self,
        *,
        scope_kind: Literal["media", "root"] | None = None,
        scope_key: str | None = None,
        glossary_id: str | None = None,
    ) -> list[GlossaryBinding]:
        """List glossary bindings filtered by optional `scope_kind`, `scope_key`, or `glossary_id`."""
        clauses: list[str] = []
        params: list[object] = []
        if scope_kind is not None:
            clauses.append("scope_kind = ?")
            params.append(_validate_scope_kind(scope_kind))
        if scope_key is not None:
            clauses.append("scope_key = ?")
            params.append(scope_key.strip())
        if glossary_id is not None:
            clauses.append("glossary_id = ?")
            params.append(glossary_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._conn.execute(
            f"""
            SELECT * FROM media_glossary_bindings
            {where}
            ORDER BY priority ASC, created_at ASC, binding_id ASC
            """,
            params,
        ).fetchall()
        return [_row_to_binding(row) for row in rows]

    def list_effective_glossaries_for_media(
        self,
        media_key: str,
        root_id: str | None = None,
    ) -> list[GlossarySet]:
        """Return deduplicated effective glossaries for `media_key` (media bindings precede root bindings)."""
        ordered_ids: list[str] = []
        seen: set[str] = set()

        cleaned_media = media_key.strip()
        if cleaned_media:
            for binding in self.list_bindings(scope_kind="media", scope_key=cleaned_media):
                if binding.glossary_id not in seen:
                    seen.add(binding.glossary_id)
                    ordered_ids.append(binding.glossary_id)

        cleaned_root = (root_id or "").strip()
        if cleaned_root:
            for binding in self.list_bindings(scope_kind="root", scope_key=cleaned_root):
                if binding.glossary_id not in seen:
                    seen.add(binding.glossary_id)
                    ordered_ids.append(binding.glossary_id)

        result: list[GlossarySet] = []
        for gid in ordered_ids:
            gset = self.get_glossary(gid)
            if gset is not None:
                result.append(gset)
        return result

    def get_effective_entries_for_media(
        self,
        media_key: str,
        root_id: str | None = None,
        *,
        only_enabled: bool = True,
    ) -> list[GlossaryEntry]:
        """Collect all entries from effective glossaries bound to `media_key` (and optional `root_id`)."""
        glossaries = self.list_effective_glossaries_for_media(media_key, root_id=root_id)
        entries: list[GlossaryEntry] = []
        for gset in glossaries:
            entries.extend(self.list_entries(gset.glossary_id, only_enabled=only_enabled))
        return entries


__all__ = [
    "GlossaryStore",
    "MergeEntriesResult",
    "resolve_glossary_store_db_path",
]
