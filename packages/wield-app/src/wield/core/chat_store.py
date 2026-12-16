"""Single-writer SQLite WAL persistence store (`ChatStore`) for AI Workbench chats.

Operates on `workspace.db` v4 (`chat_sessions`, `chat_messages`, `chat_messages_fts`)
using explicit `BEGIN IMMEDIATE` transactions (`wield.core.db.write_transaction`),
`ON DELETE CASCADE` triggers, and CJK bigram + Latin FTS5 full-text search.

Strictly pure Python (zero `PySide6`, zero `wield.gateway`, zero `wield.tools` imports)
so headless controllers and Linux CI suites can test chat persistence directly.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3
import threading
import unicodedata
import uuid

from wield.core.db import (
    DEFAULT_BUSY_TIMEOUT_MS,
    LATEST_SCHEMA_VERSION,
    build_fts5_match_query,
    close_workspace_connection,
    extract_contiguous_mixed_terms,
    get_schema_version,
    migrate_workspace_db,
    open_workspace_connection,
    tokenize_for_fts5,
    write_transaction,
)
from wield.sdk.chat_types import (
    VALID_CHAT_MESSAGE_STATUSES,
    ChatGenerationParams,
    ChatMessage,
    ChatMessageStatus,
    ChatSearchHit,
    ChatSession,
)
from wield.sdk.llm_types import VALID_LLM_CHAT_ROLES, LlmChatRole


class _UnsetType:
    """Sentinel distinguishing omitted optional update arguments from explicit values."""


_UNSET = _UnsetType()

_SNIPPET_RADIUS = 48
_SNIPPET_MAX_CHARS = 140


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _serialize_params(params: ChatGenerationParams) -> str:
    return json.dumps(params.to_dict(), ensure_ascii=False, separators=(",", ":"))


def _deserialize_params(raw_json: str, fallback_system_prompt: str = "") -> ChatGenerationParams:
    if not raw_json or raw_json == "{}":
        return ChatGenerationParams(system_prompt=fallback_system_prompt)
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError:
        return ChatGenerationParams(system_prompt=fallback_system_prompt)
    if not isinstance(parsed, Mapping):
        return ChatGenerationParams(system_prompt=fallback_system_prompt)
    params = ChatGenerationParams.from_dict(parsed)
    if not params.system_prompt and fallback_system_prompt:
        params = replace(params, system_prompt=fallback_system_prompt)
    return params


def _combine_message_search_text(content: str, reasoning_content: str = "") -> str:
    parts: list[str] = []
    for raw in (content, reasoning_content):
        cleaned = str(raw or "").strip()
        if cleaned and cleaned not in parts:
            parts.append(cleaned)
    return "\n".join(parts)


def _coerce_role(role: str) -> LlmChatRole:
    cleaned = role.strip()
    if cleaned not in VALID_LLM_CHAT_ROLES:
        raise ValueError(f"Unsupported chat message role: {role!r}")
    if cleaned == "system":
        return "system"
    if cleaned == "user":
        return "user"
    return "assistant"


def _coerce_status(status: str) -> ChatMessageStatus:
    cleaned = status.strip()
    if cleaned not in VALID_CHAT_MESSAGE_STATUSES:
        raise ValueError(f"Unsupported chat message status: {status!r}")
    if cleaned == "streaming":
        return "streaming"
    if cleaned == "stopped":
        return "stopped"
    if cleaned == "error":
        return "error"
    return "completed"


def _row_to_session(row: sqlite3.Row) -> ChatSession:
    system_prompt = str(row["system_prompt"] or "")
    params = _deserialize_params(str(row["params_json"] or "{}"), fallback_system_prompt=system_prompt)
    effective_sys = system_prompt or params.system_prompt
    if params.system_prompt != effective_sys:
        params = replace(params, system_prompt=effective_sys)
    return ChatSession(
        session_id=str(row["session_id"]),
        title=str(row["title"] or ""),
        provider_id=str(row["provider_id"] or ""),
        model=str(row["model"] or ""),
        system_prompt=effective_sys,
        params=params,
        pinned=bool(int(row["pinned"])),
        archived=bool(int(row["archived"])),
        message_count=max(0, int(row["message_count"])),
        created_at=str(row["created_at"] or ""),
        updated_at=str(row["updated_at"] or ""),
    )


def _row_to_message(row: sqlite3.Row) -> ChatMessage:
    raw_prompt = row["prompt_tokens"]
    raw_comp = row["completion_tokens"]
    raw_total = row["total_tokens"]
    return ChatMessage(
        message_id=str(row["message_id"]),
        session_id=str(row["session_id"]),
        seq=int(row["seq"]),
        role=_coerce_role(str(row["role"])),
        content=str(row["content"] or ""),
        reasoning_content=str(row["reasoning_content"] or ""),
        reasoning_duration_ms=max(0, int(row["reasoning_duration_ms"] or 0)),
        model=str(row["model"] or ""),
        provider_id=str(row["provider_id"] or ""),
        status=_coerce_status(str(row["status"] or "completed")),
        finish_reason=str(row["finish_reason"] or ""),
        error_message=str(row["error_message"] or ""),
        prompt_tokens=int(raw_prompt) if raw_prompt is not None else None,
        completion_tokens=int(raw_comp) if raw_comp is not None else None,
        total_tokens=int(raw_total) if raw_total is not None else None,
        latency_ms=max(0, int(row["latency_ms"] or 0)),
        created_at=str(row["created_at"] or ""),
        updated_at=str(row["updated_at"] or ""),
    )


def _build_match_snippet(content: str, reasoning_content: str, query: str) -> str:
    """Extract a concise single-line snippet centered around the first query match."""
    primary = " ".join(content.split())
    secondary = " ".join(reasoning_content.split())
    source = primary if primary else secondary
    if not source:
        return ""

    norm_query_tokens = [tok.lower() for tok in unicodedata.normalize("NFKC", query).split() if tok.strip()]
    target = primary
    pos = -1
    if target and norm_query_tokens:
        lower_target = unicodedata.normalize("NFKC", target).lower()
        for tok in norm_query_tokens:
            idx = lower_target.find(tok)
            if idx != -1:
                pos = idx
                break
    if pos == -1 and secondary and norm_query_tokens:
        lower_sec = unicodedata.normalize("NFKC", secondary).lower()
        for tok in norm_query_tokens:
            idx = lower_sec.find(tok)
            if idx != -1:
                target = secondary
                pos = idx
                break
    if not target:
        target = source

    if len(target) <= _SNIPPET_MAX_CHARS:
        return target
    if pos <= 0:
        return target[: _SNIPPET_MAX_CHARS - 1].rstrip() + "…"

    start = max(0, pos - _SNIPPET_RADIUS)
    end = min(len(target), start + _SNIPPET_MAX_CHARS)
    if end - start < _SNIPPET_MAX_CHARS and start > 0:
        start = max(0, end - _SNIPPET_MAX_CHARS)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(target) else ""
    return f"{prefix}{target[start:end].strip()}{suffix}"


class ChatStore:
    """Thread-safe single-writer SQLite WAL store for AI Workbench chat sessions & messages."""

    def __init__(
        self,
        db_path_or_conn: Path | str | sqlite3.Connection,
        *,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
        check_same_thread: bool = False,
        owns_connection: bool | None = None,
    ) -> None:
        self._lock = threading.RLock()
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

    @property
    def is_closed(self) -> bool:
        return self._closed

    def close(self, *, checkpoint: bool = True) -> tuple[int, int, int] | None:
        """Checkpoint WAL (`TRUNCATE`) and close the owned SQLite connection cleanly."""
        with self._lock:
            if self._closed:
                return None
            self._closed = True
            if self._owns_connection:
                return close_workspace_connection(self._conn, checkpoint=checkpoint)
            return None

    def __enter__(self) -> ChatStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Session CRUD
    # ------------------------------------------------------------------

    def create_session(
        self,
        title: str = "",
        *,
        provider_id: str = "",
        model: str = "",
        system_prompt: str = "",
        params: ChatGenerationParams | None = None,
        pinned: bool = False,
        archived: bool = False,
        session_id: str | None = None,
    ) -> ChatSession:
        """Create and persist a new chat session inside a `BEGIN IMMEDIATE` transaction."""
        sid = (session_id or "").strip() or f"chat_{uuid.uuid4().hex[:16]}"
        eff_params = params if params is not None else ChatGenerationParams(system_prompt=system_prompt)
        eff_sys = system_prompt if system_prompt else eff_params.system_prompt
        if eff_params.system_prompt != eff_sys:
            eff_params = replace(eff_params, system_prompt=eff_sys)
        now = _utc_now_iso()

        with self._lock, write_transaction(self._conn) as cur:
            cur.execute(
                """
                INSERT INTO chat_sessions (
                    session_id, title, provider_id, model, system_prompt,
                    params_json, pinned, archived, message_count, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    sid,
                    title.strip(),
                    provider_id.strip(),
                    model.strip(),
                    eff_sys,
                    _serialize_params(eff_params),
                    1 if pinned else 0,
                    1 if archived else 0,
                    now,
                    now,
                ),
            )
            row = cur.execute("SELECT * FROM chat_sessions WHERE session_id = ?", (sid,)).fetchone()
        assert row is not None
        return _row_to_session(row)

    def get_session(self, session_id: str) -> ChatSession | None:
        """Fetch a single `ChatSession` by ID, or `None` if absent."""
        sid = session_id.strip()
        if not sid:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM chat_sessions WHERE session_id = ?",
                (sid,),
            ).fetchone()
        return _row_to_session(row) if row is not None else None

    def list_sessions(
        self,
        query: str = "",
        *,
        include_archived: bool = False,
        limit: int = 200,
    ) -> list[ChatSession]:
        """List sessions ordered by `(pinned DESC, updated_at DESC)`, optionally filtered by title or FTS5."""
        if limit <= 0:
            return []
        cleaned_query = query.strip()

        with self._lock:
            if not cleaned_query:
                where_sql = "" if include_archived else "WHERE archived = 0"
                rows = self._conn.execute(
                    f"""
                    SELECT * FROM chat_sessions
                    {where_sql}
                    ORDER BY pinned DESC, updated_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    (int(limit),),
                ).fetchall()
                return [_row_to_session(row) for row in rows]

            matched_session_ids: set[str] = {
                hit.session_id
                for hit in self.search_messages(
                    cleaned_query,
                    include_archived=include_archived,
                    limit=max(200, int(limit) * 4),
                )
            }
            norm_q = unicodedata.normalize("NFKC", cleaned_query).lower()
            where_sql = "" if include_archived else "WHERE archived = 0"
            rows = self._conn.execute(
                f"""
                SELECT * FROM chat_sessions
                {where_sql}
                ORDER BY pinned DESC, updated_at DESC, rowid DESC
                """
            ).fetchall()

        results: list[ChatSession] = []
        for row in rows:
            sid = str(row["session_id"])
            title_norm = unicodedata.normalize("NFKC", str(row["title"] or "")).lower()
            model_norm = unicodedata.normalize("NFKC", str(row["model"] or "")).lower()
            if sid in matched_session_ids or norm_q in title_norm or norm_q in model_norm:
                results.append(_row_to_session(row))
                if len(results) >= limit:
                    break
        return results

    def rename_session(self, session_id: str, title: str) -> ChatSession:
        """Update the title of an existing session."""
        sid = session_id.strip()
        now = _utc_now_iso()
        with self._lock, write_transaction(self._conn) as cur:
            cur.execute(
                "UPDATE chat_sessions SET title = ?, updated_at = ? WHERE session_id = ?",
                (title.strip(), now, sid),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Unknown chat session: {session_id!r}")
            row = cur.execute("SELECT * FROM chat_sessions WHERE session_id = ?", (sid,)).fetchone()
        assert row is not None
        return _row_to_session(row)

    def set_session_pinned(self, session_id: str, pinned: bool) -> ChatSession:
        """Pin or unpin an existing chat session."""
        sid = session_id.strip()
        now = _utc_now_iso()
        with self._lock, write_transaction(self._conn) as cur:
            cur.execute(
                "UPDATE chat_sessions SET pinned = ?, updated_at = ? WHERE session_id = ?",
                (1 if pinned else 0, now, sid),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Unknown chat session: {session_id!r}")
            row = cur.execute("SELECT * FROM chat_sessions WHERE session_id = ?", (sid,)).fetchone()
        assert row is not None
        return _row_to_session(row)

    def set_session_archived(self, session_id: str, archived: bool) -> ChatSession:
        """Archive or unarchive an existing chat session."""
        sid = session_id.strip()
        now = _utc_now_iso()
        with self._lock, write_transaction(self._conn) as cur:
            cur.execute(
                "UPDATE chat_sessions SET archived = ?, updated_at = ? WHERE session_id = ?",
                (1 if archived else 0, now, sid),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Unknown chat session: {session_id!r}")
            row = cur.execute("SELECT * FROM chat_sessions WHERE session_id = ?", (sid,)).fetchone()
        assert row is not None
        return _row_to_session(row)

    def update_session_settings(
        self,
        session_id: str,
        *,
        provider_id: str | _UnsetType = _UNSET,
        model: str | _UnsetType = _UNSET,
        system_prompt: str | _UnsetType = _UNSET,
        params: ChatGenerationParams | _UnsetType = _UNSET,
    ) -> ChatSession:
        """Update provider, model, system prompt, and/or generation parameters on a session."""
        sid = session_id.strip()
        now = _utc_now_iso()
        with self._lock, write_transaction(self._conn) as cur:
            existing_row = cur.execute("SELECT * FROM chat_sessions WHERE session_id = ?", (sid,)).fetchone()
            if existing_row is None:
                raise KeyError(f"Unknown chat session: {session_id!r}")
            existing = _row_to_session(existing_row)

            new_provider = existing.provider_id if isinstance(provider_id, _UnsetType) else provider_id.strip()
            new_model = existing.model if isinstance(model, _UnsetType) else model.strip()
            new_params = existing.params if isinstance(params, _UnsetType) else params
            if isinstance(system_prompt, _UnsetType):
                new_sys = new_params.system_prompt if not isinstance(params, _UnsetType) else existing.system_prompt
            else:
                new_sys = system_prompt
            if new_params.system_prompt != new_sys:
                new_params = replace(new_params, system_prompt=new_sys)

            cur.execute(
                """
                UPDATE chat_sessions
                SET provider_id = ?, model = ?, system_prompt = ?, params_json = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (new_provider, new_model, new_sys, _serialize_params(new_params), now, sid),
            )
            updated_row = cur.execute("SELECT * FROM chat_sessions WHERE session_id = ?", (sid,)).fetchone()
        assert updated_row is not None
        return _row_to_session(updated_row)

    def delete_session(self, session_id: str) -> bool:
        """Delete a session (cascading `chat_messages` and cleaning `chat_messages_fts` via trigger)."""
        sid = session_id.strip()
        if not sid:
            return False
        with self._lock, write_transaction(self._conn) as cur:
            cur.execute("DELETE FROM chat_sessions WHERE session_id = ?", (sid,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Message CRUD & CJK/English FTS5 Search
    # ------------------------------------------------------------------

    def append_message(
        self,
        session_id: str,
        role: LlmChatRole | str,
        content: str,
        *,
        reasoning_content: str = "",
        reasoning_duration_ms: int = 0,
        model: str = "",
        provider_id: str = "",
        status: ChatMessageStatus | str = "completed",
        finish_reason: str = "",
        error_message: str = "",
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
        total_tokens: int | None = None,
        latency_ms: int = 0,
        message_id: str | None = None,
    ) -> ChatMessage:
        """Append a message with monotonically increasing `seq` and update FTS5 + session counters."""
        sid = session_id.strip()
        valid_role = _coerce_role(str(role))
        valid_status = _coerce_status(str(status))
        mid = (message_id or "").strip() or f"msg_{uuid.uuid4().hex[:16]}"
        now = _utc_now_iso()

        with self._lock, write_transaction(self._conn) as cur:
            sess = cur.execute("SELECT session_id FROM chat_sessions WHERE session_id = ?", (sid,)).fetchone()
            if sess is None:
                raise KeyError(f"Unknown chat session: {session_id!r}")

            seq_row = cur.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM chat_messages WHERE session_id = ?",
                (sid,),
            ).fetchone()
            next_seq = int(seq_row["next_seq"]) if seq_row is not None else 1

            cur.execute(
                """
                INSERT INTO chat_messages (
                    message_id, session_id, seq, role, content,
                    reasoning_content, reasoning_duration_ms, model, provider_id,
                    status, finish_reason, error_message,
                    prompt_tokens, completion_tokens, total_tokens,
                    latency_ms, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    mid,
                    sid,
                    next_seq,
                    valid_role,
                    content,
                    reasoning_content,
                    max(0, int(reasoning_duration_ms)),
                    model.strip(),
                    provider_id.strip(),
                    valid_status,
                    finish_reason.strip(),
                    error_message,
                    prompt_tokens,
                    completion_tokens,
                    total_tokens,
                    max(0, int(latency_ms)),
                    now,
                    now,
                ),
            )
            rowid = cur.lastrowid
            assert rowid is not None

            fts_tokens = tokenize_for_fts5(_combine_message_search_text(content, reasoning_content))
            if fts_tokens:
                cur.execute(
                    """
                    INSERT INTO chat_messages_fts (rowid, text, session_id, message_id, seq)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (int(rowid), fts_tokens, sid, mid, next_seq),
                )

            cur.execute(
                """
                UPDATE chat_sessions
                SET message_count = (SELECT COUNT(*) FROM chat_messages WHERE session_id = ?),
                    updated_at = ?
                WHERE session_id = ?
                """,
                (sid, now, sid),
            )
            row = cur.execute("SELECT * FROM chat_messages WHERE message_id = ?", (mid,)).fetchone()

        assert row is not None
        return _row_to_message(row)

    def update_message(
        self,
        message_id: str,
        *,
        content: str | _UnsetType = _UNSET,
        reasoning_content: str | _UnsetType = _UNSET,
        reasoning_duration_ms: int | _UnsetType = _UNSET,
        model: str | _UnsetType = _UNSET,
        provider_id: str | _UnsetType = _UNSET,
        status: ChatMessageStatus | str | _UnsetType = _UNSET,
        finish_reason: str | _UnsetType = _UNSET,
        error_message: str | _UnsetType = _UNSET,
        prompt_tokens: int | None | _UnsetType = _UNSET,
        completion_tokens: int | None | _UnsetType = _UNSET,
        total_tokens: int | None | _UnsetType = _UNSET,
        latency_ms: int | _UnsetType = _UNSET,
    ) -> ChatMessage:
        """Update fields of an existing message and refresh `chat_messages_fts` atomically."""
        mid = message_id.strip()
        now = _utc_now_iso()

        with self._lock, write_transaction(self._conn) as cur:
            existing_row = cur.execute("SELECT * FROM chat_messages WHERE message_id = ?", (mid,)).fetchone()
            if existing_row is None:
                raise KeyError(f"Unknown chat message: {message_id!r}")

            rowid = int(existing_row["id"])
            sid = str(existing_row["session_id"])
            seq = int(existing_row["seq"])

            new_content = str(existing_row["content"] or "") if isinstance(content, _UnsetType) else content
            new_reasoning = (
                str(existing_row["reasoning_content"] or "")
                if isinstance(reasoning_content, _UnsetType)
                else reasoning_content
            )
            new_reasoning_ms = (
                int(existing_row["reasoning_duration_ms"] or 0)
                if isinstance(reasoning_duration_ms, _UnsetType)
                else max(0, int(reasoning_duration_ms))
            )
            new_model = str(existing_row["model"] or "") if isinstance(model, _UnsetType) else model.strip()
            new_provider = (
                str(existing_row["provider_id"] or "") if isinstance(provider_id, _UnsetType) else provider_id.strip()
            )
            new_status = (
                _coerce_status(str(existing_row["status"] or "completed"))
                if isinstance(status, _UnsetType)
                else _coerce_status(str(status))
            )
            new_finish = (
                str(existing_row["finish_reason"] or "")
                if isinstance(finish_reason, _UnsetType)
                else finish_reason.strip()
            )
            new_error = (
                str(existing_row["error_message"] or "") if isinstance(error_message, _UnsetType) else error_message
            )
            new_prompt = existing_row["prompt_tokens"] if isinstance(prompt_tokens, _UnsetType) else prompt_tokens
            new_comp = (
                existing_row["completion_tokens"] if isinstance(completion_tokens, _UnsetType) else completion_tokens
            )
            new_total = existing_row["total_tokens"] if isinstance(total_tokens, _UnsetType) else total_tokens
            new_latency = (
                int(existing_row["latency_ms"] or 0) if isinstance(latency_ms, _UnsetType) else max(0, int(latency_ms))
            )

            cur.execute(
                """
                UPDATE chat_messages
                SET content = ?,
                    reasoning_content = ?,
                    reasoning_duration_ms = ?,
                    model = ?,
                    provider_id = ?,
                    status = ?,
                    finish_reason = ?,
                    error_message = ?,
                    prompt_tokens = ?,
                    completion_tokens = ?,
                    total_tokens = ?,
                    latency_ms = ?,
                    updated_at = ?
                WHERE message_id = ?
                """,
                (
                    new_content,
                    new_reasoning,
                    new_reasoning_ms,
                    new_model,
                    new_provider,
                    new_status,
                    new_finish,
                    new_error,
                    new_prompt,
                    new_comp,
                    new_total,
                    new_latency,
                    now,
                    mid,
                ),
            )

            if not isinstance(content, _UnsetType) or not isinstance(reasoning_content, _UnsetType):
                cur.execute("DELETE FROM chat_messages_fts WHERE rowid = ?", (rowid,))
                fts_tokens = tokenize_for_fts5(_combine_message_search_text(new_content, new_reasoning))
                if fts_tokens:
                    cur.execute(
                        """
                        INSERT INTO chat_messages_fts (rowid, text, session_id, message_id, seq)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (rowid, fts_tokens, sid, mid, seq),
                    )

            cur.execute("UPDATE chat_sessions SET updated_at = ? WHERE session_id = ?", (now, sid))
            updated_row = cur.execute("SELECT * FROM chat_messages WHERE message_id = ?", (mid,)).fetchone()

        assert updated_row is not None
        return _row_to_message(updated_row)

    def get_message(self, message_id: str) -> ChatMessage | None:
        """Fetch a single `ChatMessage` by `message_id`, or `None` if absent."""
        mid = message_id.strip()
        if not mid:
            return None
        with self._lock:
            row = self._conn.execute("SELECT * FROM chat_messages WHERE message_id = ?", (mid,)).fetchone()
        return _row_to_message(row) if row is not None else None

    def list_messages(self, session_id: str) -> list[ChatMessage]:
        """Return all persisted messages in `session_id` ordered strictly by `seq ASC`."""
        sid = session_id.strip()
        if not sid:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM chat_messages WHERE session_id = ? ORDER BY seq ASC",
                (sid,),
            ).fetchall()
        return [_row_to_message(row) for row in rows]

    def delete_message(self, message_id: str) -> bool:
        """Delete a single message and refresh its session's `message_count` and `updated_at`."""
        mid = message_id.strip()
        if not mid:
            return False
        now = _utc_now_iso()
        with self._lock, write_transaction(self._conn) as cur:
            existing = cur.execute("SELECT session_id FROM chat_messages WHERE message_id = ?", (mid,)).fetchone()
            if existing is None:
                return False
            sid = str(existing["session_id"])
            cur.execute("DELETE FROM chat_messages WHERE message_id = ?", (mid,))
            deleted = cur.rowcount > 0
            if deleted:
                cur.execute(
                    """
                    UPDATE chat_sessions
                    SET message_count = (SELECT COUNT(*) FROM chat_messages WHERE session_id = ?),
                        updated_at = ?
                    WHERE session_id = ?
                    """,
                    (sid, now, sid),
                )
            return deleted

    def delete_messages_from_seq(self, session_id: str, from_seq: int) -> int:
        """Delete all messages in `session_id` with `seq >= from_seq` (for clean regenerate/edit-resend)."""
        sid = session_id.strip()
        if not sid:
            return 0
        now = _utc_now_iso()
        with self._lock, write_transaction(self._conn) as cur:
            cur.execute(
                "DELETE FROM chat_messages WHERE session_id = ? AND seq >= ?",
                (sid, int(from_seq)),
            )
            deleted = int(cur.rowcount)
            if deleted > 0:
                cur.execute(
                    """
                    UPDATE chat_sessions
                    SET message_count = (SELECT COUNT(*) FROM chat_messages WHERE session_id = ?),
                        updated_at = ?
                    WHERE session_id = ?
                    """,
                    (sid, now, sid),
                )
            return deleted

    def search_messages(
        self,
        query: str,
        *,
        session_id: str | None = None,
        include_archived: bool = False,
        limit: int = 50,
    ) -> list[ChatSearchHit]:
        """Full-text search across saved chat messages using CJK bigram + Latin FTS5."""
        if limit <= 0:
            return []
        match_expr = build_fts5_match_query(query)
        if not match_expr:
            return []
        mixed_terms = extract_contiguous_mixed_terms(query)

        where_clauses = ["chat_messages_fts MATCH ?"]
        params: list[object] = [match_expr]
        if session_id is not None and session_id.strip():
            where_clauses.append("m.session_id = ?")
            params.append(session_id.strip())
        if not include_archived:
            where_clauses.append("s.archived = 0")

        sql = f"""
            SELECT
                m.session_id,
                s.title AS session_title,
                m.message_id,
                m.seq,
                m.role,
                m.content,
                m.reasoning_content,
                m.created_at
            FROM chat_messages_fts
            JOIN chat_messages AS m ON m.id = chat_messages_fts.rowid
            JOIN chat_sessions AS s ON s.session_id = m.session_id
            WHERE {" AND ".join(where_clauses)}
            ORDER BY bm25(chat_messages_fts), m.updated_at DESC, m.seq DESC
        """
        if not mixed_terms:
            sql += "\nLIMIT ?"
            params.append(int(limit))

        hits: list[ChatSearchHit] = []
        with self._lock:
            cur = self._conn.execute(sql, params)
            try:
                for row in cur:
                    content = str(row["content"] or "")
                    reasoning = str(row["reasoning_content"] or "")
                    if mixed_terms:
                        combined = _combine_message_search_text(content, reasoning)
                        norm_lower = unicodedata.normalize("NFKC", combined).lower()
                        if not all(term in norm_lower for term in mixed_terms):
                            continue
                    hits.append(
                        ChatSearchHit(
                            session_id=str(row["session_id"]),
                            session_title=str(row["session_title"] or ""),
                            message_id=str(row["message_id"]),
                            seq=int(row["seq"]),
                            role=_coerce_role(str(row["role"])),
                            snippet=_build_match_snippet(content, reasoning, query),
                            created_at=str(row["created_at"] or ""),
                        )
                    )
                    if len(hits) >= limit:
                        break
            finally:
                cur.close()

        return hits


__all__ = [
    "ChatStore",
]
