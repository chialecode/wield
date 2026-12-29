"""High-scale media library index, streaming subtitle store, FTS5 search, and SRT/TXT export.

Built on `wield.core.db` (single-writer SQLite WAL + explicit `BEGIN IMMEDIATE`
transactions + CJK bigram FTS5) and `wield.sdk.media_types` frozen contracts.
Designed to index, paginate, and search 10,000+ local livestream recordings
smoothly without blocking UI threads or losing existing transcripts on rescan.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Literal
import unicodedata

from wield.core.db import (
    DEFAULT_BUSY_TIMEOUT_MS,
    build_fts5_match_query,
    checkpoint_wal,
    close_workspace_connection,
    extract_contiguous_mixed_terms,
    get_schema_version,
    init_workspace_db,
    migrate_workspace_db,
    tokenize_for_fts5,
    write_transaction,
)
from wield.sdk.media_types import (
    AsrEngineKind,
    MediaFileEntry,
    SubtitleSearchHit,
    TranscriptDocument,
    TranscriptSegment,
    TranscriptStatus,
    TranscriptToken,
)

DEFAULT_MEDIA_EXTENSIONS: tuple[str, ...] = (
    ".mp4",
    ".ts",
    ".flv",
    ".mkv",
    ".mov",
    ".mp3",
    ".wav",
    ".m4a",
    ".flac",
)

MediaSortField = Literal["rel_path", "display_name", "mtime_ns", "size_bytes", "updated_at"]

_SORT_COLUMN_MAP: dict[MediaSortField, str] = {
    "rel_path": "rel_path",
    "display_name": "display_name",
    "mtime_ns": "mtime_ns",
    "size_bytes": "size_bytes",
    "updated_at": "updated_at",
}


@dataclass(frozen=True, slots=True)
class LibraryRoot:
    """Registered local media directory tracked in `library_roots`."""

    root_id: str
    root_path: str
    label: str
    added_at: str
    last_scanned_at: str | None = None


@dataclass(frozen=True, slots=True)
class ScannedMediaRecord:
    """Normalized metadata for a single discovered local media file."""

    abs_path: str
    rel_path: str
    display_name: str
    ext: str
    size_bytes: int
    mtime_ns: int
    duration_ms: int = 0


@dataclass(frozen=True, slots=True)
class ScanResult:
    """Summary counters produced by an incremental directory scan or batch sync."""

    root_id: str
    root_path: str
    total_found: int
    added: int
    updated: int
    unchanged: int
    removed: int
    elapsed_ms: float


@dataclass(frozen=True, slots=True)
class DirectoryFileCount:
    """Direct file count for a single `(root_id, dir_rel)` directory bucket."""

    root_id: str | None
    dir_rel: str
    direct_file_count: int


@dataclass(frozen=True, slots=True)
class CachedTranscriptEntry:
    """Indexed media record with cached transcript metadata and live source-file presence check."""

    media_key: str
    display_name: str
    abs_path: str
    rel_path: str
    root_id: str | None
    transcript_status: TranscriptStatus
    segment_count: int
    text_bytes: int
    engine: str
    model_id: str
    updated_at: str
    source_exists: bool


@dataclass(frozen=True, slots=True)
class SubtitleCacheSummary:
    """Storage telemetry for `workspace.db`, optional temp `cache/`, and orphaned missing-source entries."""

    db_path: Path | None
    db_bytes: int
    cache_dir: Path | None
    cache_dir_bytes: int
    total_media_count: int
    cached_transcript_count: int
    total_segment_count: int
    missing_source_count: int
    missing_source_transcript_count: int
    missing_source_text_bytes: int


def _safe_dir_bytes(root: Path, *, max_entries: int = 20_000) -> int:
    if not root.exists():
        return 0
    if root.is_file():
        try:
            return max(0, int(root.stat().st_size))
        except OSError:
            return 0
    total = 0
    seen = 0
    stack: list[Path] = [root]
    while stack and seen < max_entries:
        cur = stack.pop()
        try:
            with os.scandir(cur) as entries:
                for entry in entries:
                    seen += 1
                    if seen > max_entries:
                        break
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += max(0, int(entry.stat(follow_symlinks=False).st_size))
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _sqlite_storage_bytes(db_path: Path | None) -> int:
    if db_path is None:
        return 0
    total = 0
    for suffix in ("", "-wal", "-shm"):
        cand = Path(f"{db_path}{suffix}")
        try:
            if cand.is_file():
                total += max(0, int(cand.stat().st_size))
        except OSError:
            continue
    return total


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _canonical_path_str(path: Path | str) -> str:
    return str(Path(path).expanduser().resolve())


def _canonical_path_hash_key(path: Path | str) -> str:
    normalized = os.path.normcase(os.path.abspath(str(Path(path).expanduser())))
    return normalized.replace("\\", "/")


def compute_root_id(root_path: Path | str) -> str:
    """Compute a deterministic stable identifier for a media library root path."""
    digest = hashlib.sha256(_canonical_path_hash_key(root_path).encode("utf-8")).hexdigest()[:24]
    return f"root:{digest}"


def compute_media_key(abs_path: Path | str) -> str:
    """Compute a deterministic stable `media_key` for an absolute media file path."""
    digest = hashlib.sha256(_canonical_path_hash_key(abs_path).encode("utf-8")).hexdigest()[:32]
    return f"sha256:{digest}"


def _normalize_extensions(extensions: Sequence[str]) -> frozenset[str]:
    normalized: set[str] = set()
    for raw in extensions:
        cleaned = raw.strip().lower()
        if not cleaned:
            continue
        if not cleaned.startswith("."):
            cleaned = f".{cleaned}"
        normalized.add(cleaned)
    return frozenset(normalized)


def _escape_like_pattern(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _normalize_dir_rel(dir_rel: str) -> str:
    """Normalize a relative directory path to POSIX `/` separators with no leading/trailing slashes."""
    return dir_rel.replace("\\", "/").strip("/")


def _row_to_library_root(row: sqlite3.Row) -> LibraryRoot:
    return LibraryRoot(
        root_id=str(row["root_id"]),
        root_path=str(row["root_path"]),
        label=str(row["label"]),
        added_at=str(row["added_at"]),
        last_scanned_at=str(row["last_scanned_at"]) if row["last_scanned_at"] is not None else None,
    )


def _row_to_media_entry(row: sqlite3.Row) -> MediaFileEntry:
    raw_duration = int(row["duration_ms"])
    return MediaFileEntry(
        media_key=str(row["media_key"]),
        display_name=str(row["display_name"]),
        rel_path=str(row["rel_path"]),
        ext=str(row["ext"]),
        size_bytes=int(row["size_bytes"]),
        mtime_ns=int(row["mtime_ns"]),
        duration_ms=raw_duration if raw_duration > 0 else None,
        transcript_status=TranscriptStatus(str(row["transcript_status"])),
        segment_count=int(row["segment_count"]),
    )


def _deserialize_tokens(tokens_json: str) -> tuple[TranscriptToken, ...]:
    if not tokens_json or tokens_json == "[]":
        return ()
    try:
        raw = json.loads(tokens_json)
    except json.JSONDecodeError:
        return ()
    if not isinstance(raw, list):
        return ()
    tokens: list[TranscriptToken] = []
    for item in raw:
        if isinstance(item, dict):
            tokens.append(TranscriptToken.from_dict(item))
    return tuple(tokens)


def _serialize_tokens(tokens: Sequence[TranscriptToken]) -> str:
    if not tokens:
        return "[]"
    return json.dumps([token.to_dict() for token in tokens], ensure_ascii=False, separators=(",", ":"))


def _combine_bilingual_search_text(text: str, polished_text: str = "", translated_text: str = "") -> str:
    """Join distinct non-empty source/polished/translated layers with LF for cross-lingual FTS5."""
    parts: list[str] = []
    for raw in (text, polished_text, translated_text):
        cleaned = str(raw or "").strip()
        if cleaned and cleaned not in parts:
            parts.append(cleaned)
    return "\n".join(parts)


def _compute_segment_translation_status(polished_text: str, translated_text: str) -> str:
    if translated_text.strip():
        return "translated"
    if polished_text.strip():
        return "polished"
    return ""


def _row_to_segment(row: sqlite3.Row) -> TranscriptSegment:
    raw_conf = row["confidence"]
    keys = set(row.keys())
    raw_polished = row["polished_text"] if "polished_text" in keys else ""
    raw_translated = row["translated_text"] if "translated_text" in keys else ""
    raw_language = row["segment_language"] if "segment_language" in keys else ""
    return TranscriptSegment(
        index=int(row["segment_index"]),
        start_ms=int(row["start_ms"]),
        end_ms=int(row["end_ms"]),
        text=str(row["text"]),
        confidence=float(raw_conf) if raw_conf is not None else None,
        tokens=_deserialize_tokens(str(row["tokens_json"])),
        translated_text="" if raw_translated is None else str(raw_translated),
        language="" if raw_language is None else str(raw_language),
        polished_text="" if raw_polished is None else str(raw_polished),
    )


def find_segment_in_list(
    segments: Sequence[TranscriptSegment],
    position_ms: int,
) -> TranscriptSegment | None:
    """Binary-search a `start_ms`-sorted sequence of segments for the active cue at `position_ms`.

    When two adjacent segments share an exact boundary (`seg[i].end_ms == seg[i+1].start_ms`),
    returns the later segment starting at `position_ms`. Returns `None` during gaps before the
    first segment or between cues.
    """
    if not segments:
        return None
    pos = int(position_ms)
    idx = bisect_right(segments, pos, key=lambda seg: seg.start_ms) - 1
    if idx < 0:
        return None
    candidate = segments[idx]
    if candidate.start_ms <= pos <= candidate.end_ms:
        return candidate
    return None


def format_srt_timestamp(ms: int) -> str:
    """Format milliseconds into standard SubRip `HH:MM:SS,mmm` timestamp notation."""
    clamped = max(0, int(ms))
    hours, rem = divmod(clamped, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1_000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def export_srt(segments: Sequence[TranscriptSegment]) -> str:
    """Export ordered transcript segments to standard UTF-8 SubRip (`.srt`) text."""
    blocks: list[str] = []
    cue_no = 1
    for seg in segments:
        text = seg.text.replace("\r\n", "\n").replace("\r", "\n").strip()
        if not text:
            continue
        start = max(0, int(seg.start_ms))
        end = max(start, int(seg.end_ms))
        blocks.append(f"{cue_no}\n{format_srt_timestamp(start)} --> {format_srt_timestamp(end)}\n{text}")
        cue_no += 1
    if not blocks:
        return ""
    return "\n\n".join(blocks) + "\n"


def export_txt(
    segments: Sequence[TranscriptSegment],
    *,
    include_timestamps: bool = False,
) -> str:
    """Export ordered transcript segments to clean plain UTF-8 text (optional timestamps)."""
    lines: list[str] = []
    for seg in segments:
        text = seg.text.replace("\r\n", "\n").replace("\r", "\n").strip()
        if not text:
            continue
        if include_timestamps:
            start = max(0, int(seg.start_ms))
            end = max(start, int(seg.end_ms))
            lines.append(f"[{format_srt_timestamp(start)} --> {format_srt_timestamp(end)}] {text}")
        else:
            lines.append(text)
    if not lines:
        return ""
    return "\n".join(lines) + "\n"


def _scan_filesystem_entries(
    root_dir: Path,
    allowed_exts: frozenset[str],
    *,
    on_progress: Callable[[int], None] | None = None,
) -> list[ScannedMediaRecord]:
    """Iteratively enumerate media files via `os.scandir` with zero extra stat syscalls on Windows."""
    root_str = str(root_dir)
    records: list[ScannedMediaRecord] = []
    stack: list[tuple[str, str]] = [(root_str, "")]

    while stack:
        current_dir, rel_prefix = stack.pop()
        try:
            with os.scandir(current_dir) as entries:
                subdirs: list[tuple[str, str]] = []
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            child_rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
                            subdirs.append((entry.path, child_rel))
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        continue

                    name = entry.name
                    dot_idx = name.rfind(".")
                    if dot_idx <= 0:
                        continue
                    ext = name[dot_idx:].lower()
                    if ext not in allowed_exts:
                        continue

                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue

                    rel_path = f"{rel_prefix}/{name}" if rel_prefix else name
                    records.append(
                        ScannedMediaRecord(
                            abs_path=entry.path,
                            rel_path=rel_path,
                            display_name=name,
                            ext=ext,
                            size_bytes=int(st.st_size),
                            mtime_ns=int(st.st_mtime_ns),
                        )
                    )
                    if on_progress is not None and (len(records) % 500 == 0):
                        on_progress(len(records))

                if subdirs:
                    # Push in reverse sorted order for deterministic top-down traversal.
                    subdirs.sort(key=lambda item: item[1], reverse=True)
                    stack.extend(subdirs)
        except OSError:
            continue

    if on_progress is not None:
        on_progress(len(records))
    return records


class MediaStore:
    """High-scale SQLite WAL store for media directories, streaming transcripts, and FTS5 search."""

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
            if get_schema_version(self._conn) == 0:
                migrate_workspace_db(self._conn)
        else:
            self._conn = init_workspace_db(
                db_path_or_conn,
                busy_timeout_ms=busy_timeout_ms,
                check_same_thread=check_same_thread,
            )
            self._owns_connection = True if owns_connection is None else owns_connection
        self._closed = False
        self._schema_v3_ready: bool = False

    def _has_v3_schema(self) -> bool:
        if self._schema_v3_ready:
            return True
        if get_schema_version(self._conn) >= 3:
            self._schema_v3_ready = True
            return True
        return False

    def _require_v3_schema(self) -> None:
        if not self._has_v3_schema():
            raise RuntimeError("workspace.db schema v3 is required for bilingual subtitle operations")

    @staticmethod
    def _reindex_segment_fts(
        cur: sqlite3.Cursor,
        *,
        row_id: int,
        media_key: str,
        segment_index: int,
        text: str,
        polished_text: str = "",
        translated_text: str = "",
    ) -> None:
        tokenized = tokenize_for_fts5(_combine_bilingual_search_text(text, polished_text, translated_text))
        cur.execute("DELETE FROM transcript_segments_fts WHERE rowid = ?", (row_id,))
        cur.execute(
            """
            INSERT INTO transcript_segments_fts (rowid, text, media_key, segment_index)
            VALUES (?, ?, ?, ?)
            """,
            (row_id, tokenized, media_key, segment_index),
        )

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

    def __enter__(self) -> MediaStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Library roots
    # ------------------------------------------------------------------

    def register_library_root(
        self,
        root_path: Path | str,
        *,
        label: str | None = None,
    ) -> LibraryRoot:
        """Register or update a local media library root in `library_roots`."""
        resolved_str = _canonical_path_str(root_path)
        root_id = compute_root_id(resolved_str)
        effective_label = (label or Path(resolved_str).name or resolved_str).strip()
        now_utc = _utc_now_iso()

        with write_transaction(self._conn) as cur:
            cur.execute(
                """
                INSERT INTO library_roots (root_id, root_path, label, added_at, last_scanned_at)
                VALUES (?, ?, ?, ?, NULL)
                ON CONFLICT(root_path) DO UPDATE SET
                    label = excluded.label
                """,
                (root_id, resolved_str, effective_label, now_utc),
            )
            row = cur.execute(
                "SELECT root_id, root_path, label, added_at, last_scanned_at FROM library_roots WHERE root_path = ?",
                (resolved_str,),
            ).fetchone()
            assert row is not None
            return _row_to_library_root(row)

    def list_library_roots(self) -> list[LibraryRoot]:
        rows = self._conn.execute(
            "SELECT root_id, root_path, label, added_at, last_scanned_at FROM library_roots ORDER BY added_at ASC"
        ).fetchall()
        return [_row_to_library_root(row) for row in rows]

    def get_library_root(self, root_id: str) -> LibraryRoot | None:
        row = self._conn.execute(
            "SELECT root_id, root_path, label, added_at, last_scanned_at FROM library_roots WHERE root_id = ?",
            (root_id,),
        ).fetchone()
        return _row_to_library_root(row) if row is not None else None

    def remove_library_root(self, root_id: str, *, delete_media: bool = False) -> bool:
        with write_transaction(self._conn) as cur:
            if delete_media:
                cur.execute("DELETE FROM media_files WHERE root_id = ?", (root_id,))
            cur.execute("DELETE FROM library_roots WHERE root_id = ?", (root_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Fast incremental directory scanner & batch upsert
    # ------------------------------------------------------------------

    def scan_directory(
        self,
        root_path: Path | str,
        extensions: Sequence[str] = DEFAULT_MEDIA_EXTENSIONS,
        *,
        label: str | None = None,
        prune_missing: bool = True,
        batch_size: int = 2000,
        on_progress: Callable[[int], None] | None = None,
    ) -> ScanResult:
        """Incrementally scan a directory tree and batch-upsert into `workspace.db`.

        Files whose `(size_bytes, mtime_ns)` are unchanged are untouched so existing
        transcripts, durations, and FTS5 index entries are 100% preserved.
        """
        t0 = time.perf_counter()
        resolved_root = Path(root_path).expanduser().resolve()
        if not resolved_root.exists():
            raise FileNotFoundError(f"Media library root does not exist: {resolved_root}")
        if not resolved_root.is_dir():
            raise NotADirectoryError(f"Media library root is not a directory: {resolved_root}")

        allowed_exts = _normalize_extensions(extensions)
        records = _scan_filesystem_entries(resolved_root, allowed_exts, on_progress=on_progress)
        result = self.sync_scanned_records(
            resolved_root,
            records,
            label=label,
            prune_missing=prune_missing,
            batch_size=batch_size,
        )
        return ScanResult(
            root_id=result.root_id,
            root_path=result.root_path,
            total_found=result.total_found,
            added=result.added,
            updated=result.updated,
            unchanged=result.unchanged,
            removed=result.removed,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )

    def sync_scanned_records(
        self,
        root_path: Path | str,
        records: Sequence[ScannedMediaRecord],
        *,
        label: str | None = None,
        prune_missing: bool = True,
        batch_size: int = 2000,
    ) -> ScanResult:
        """Batch-sync pre-enumerated media records under `root_path` using `BEGIN IMMEDIATE`."""
        t0 = time.perf_counter()
        if batch_size < 1:
            raise ValueError(f"batch_size must be >= 1, got {batch_size}")

        root = self.register_library_root(root_path, label=label)
        root_id = root.root_id
        now_utc = _utc_now_iso()

        existing_rows = self._conn.execute(
            """
            SELECT media_key, abs_path, rel_path, display_name, ext, size_bytes, mtime_ns
            FROM media_files
            WHERE root_id = ?
            """,
            (root_id,),
        ).fetchall()

        existing_by_key: dict[str, tuple[str, str, str, str, int, int]] = {
            str(row["media_key"]): (
                str(row["abs_path"]),
                str(row["rel_path"]),
                str(row["display_name"]),
                str(row["ext"]),
                int(row["size_bytes"]),
                int(row["mtime_ns"]),
            )
            for row in existing_rows
        }

        seen_keys: set[str] = set()
        to_insert: list[tuple[object, ...]] = []
        to_update: list[tuple[object, ...]] = []
        unchanged = 0

        for rec in records:
            media_key = compute_media_key(rec.abs_path)
            if media_key in seen_keys:
                continue
            seen_keys.add(media_key)
            ext_norm = rec.ext.lower()
            if ext_norm and not ext_norm.startswith("."):
                ext_norm = f".{ext_norm}"
            rel_norm = rec.rel_path.replace("\\", "/")

            existing = existing_by_key.get(media_key)
            if existing is not None:
                prev_abs, prev_rel, prev_name, prev_ext, prev_size, prev_mtime = existing
                if (
                    prev_abs == rec.abs_path
                    and prev_rel == rel_norm
                    and prev_name == rec.display_name
                    and prev_ext == ext_norm
                    and prev_size == rec.size_bytes
                    and prev_mtime == rec.mtime_ns
                ):
                    unchanged += 1
                    continue
                to_update.append(
                    (
                        root_id,
                        rec.abs_path,
                        rel_norm,
                        rec.display_name,
                        ext_norm,
                        int(rec.size_bytes),
                        int(rec.mtime_ns),
                        now_utc,
                        media_key,
                    )
                )
            else:
                to_insert.append(
                    (
                        media_key,
                        root_id,
                        rec.abs_path,
                        rel_norm,
                        rec.display_name,
                        ext_norm,
                        int(rec.size_bytes),
                        int(rec.mtime_ns),
                        max(0, int(rec.duration_ms)),
                        now_utc,
                    )
                )

        to_remove: list[tuple[str]] = (
            [(key,) for key in existing_by_key if key not in seen_keys] if prune_missing else []
        )

        # Write in bounded BEGIN IMMEDIATE transactions to avoid starving concurrent readers/writers.
        for start in range(0, len(to_insert), batch_size):
            batch = to_insert[start : start + batch_size]
            with write_transaction(self._conn) as cur:
                cur.executemany(
                    """
                    INSERT INTO media_files (
                        media_key, root_id, abs_path, rel_path, display_name, ext,
                        size_bytes, mtime_ns, duration_ms, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(media_key) DO UPDATE SET
                        root_id = excluded.root_id,
                        abs_path = excluded.abs_path,
                        rel_path = excluded.rel_path,
                        display_name = excluded.display_name,
                        ext = excluded.ext,
                        size_bytes = excluded.size_bytes,
                        mtime_ns = excluded.mtime_ns,
                        updated_at = excluded.updated_at
                    """,
                    batch,
                )

        for start in range(0, len(to_update), batch_size):
            batch = to_update[start : start + batch_size]
            with write_transaction(self._conn) as cur:
                cur.executemany(
                    """
                    UPDATE media_files
                    SET root_id = ?, abs_path = ?, rel_path = ?, display_name = ?,
                        ext = ?, size_bytes = ?, mtime_ns = ?, updated_at = ?
                    WHERE media_key = ?
                    """,
                    batch,
                )

        for start in range(0, len(to_remove), batch_size):
            batch = to_remove[start : start + batch_size]
            with write_transaction(self._conn) as cur:
                cur.executemany("DELETE FROM media_files WHERE media_key = ?", batch)

        with write_transaction(self._conn) as cur:
            cur.execute(
                "UPDATE library_roots SET last_scanned_at = ? WHERE root_id = ?",
                (now_utc, root_id),
            )

        return ScanResult(
            root_id=root_id,
            root_path=root.root_path,
            total_found=len(seen_keys),
            added=len(to_insert),
            updated=len(to_update),
            unchanged=unchanged,
            removed=len(to_remove),
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )

    def register_media_file(
        self,
        file_path: Path | str,
        *,
        root_id: str | None = None,
        rel_path: str | None = None,
        size_bytes: int | None = None,
        mtime_ns: int | None = None,
        duration_ms: int = 0,
    ) -> MediaFileEntry:
        """Register or refresh a single local media file in `media_files`."""
        resolved = Path(file_path).expanduser().resolve()
        abs_str = str(resolved)
        media_key = compute_media_key(abs_str)
        display_name = resolved.name
        ext = resolved.suffix.lower()
        effective_rel = (rel_path if rel_path is not None else display_name).replace("\\", "/")

        if size_bytes is None or mtime_ns is None:
            st = resolved.stat()
            if size_bytes is None:
                size_bytes = int(st.st_size)
            if mtime_ns is None:
                mtime_ns = int(st.st_mtime_ns)

        now_utc = _utc_now_iso()
        with write_transaction(self._conn) as cur:
            cur.execute(
                """
                INSERT INTO media_files (
                    media_key, root_id, abs_path, rel_path, display_name, ext,
                    size_bytes, mtime_ns, duration_ms, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(media_key) DO UPDATE SET
                    root_id = COALESCE(excluded.root_id, media_files.root_id),
                    abs_path = excluded.abs_path,
                    rel_path = excluded.rel_path,
                    display_name = excluded.display_name,
                    ext = excluded.ext,
                    size_bytes = excluded.size_bytes,
                    mtime_ns = excluded.mtime_ns,
                    duration_ms = CASE
                        WHEN excluded.duration_ms > 0 THEN excluded.duration_ms
                        ELSE media_files.duration_ms
                    END,
                    updated_at = excluded.updated_at
                """,
                (
                    media_key,
                    root_id,
                    abs_str,
                    effective_rel,
                    display_name,
                    ext,
                    int(size_bytes),
                    int(mtime_ns),
                    max(0, int(duration_ms)),
                    now_utc,
                ),
            )
            row = cur.execute(
                """
                SELECT media_key, display_name, rel_path, ext, size_bytes, mtime_ns,
                       duration_ms, transcript_status, segment_count
                FROM media_files
                WHERE media_key = ?
                """,
                (media_key,),
            ).fetchone()
            assert row is not None
            return _row_to_media_entry(row)

    # ------------------------------------------------------------------
    # Paginated & filtered media queries for virtualized Qt models
    # ------------------------------------------------------------------

    def _build_media_where(
        self,
        *,
        root_id: str | None = None,
        root_id_is_null: bool = False,
        query: str = "",
        status: TranscriptStatus | str | None = None,
        ext: str | None = None,
    ) -> tuple[str, list[object]]:
        clauses: list[str] = []
        params: list[object] = []

        if root_id_is_null:
            clauses.append("root_id IS NULL")
        elif root_id is not None:
            clauses.append("root_id = ?")
            params.append(root_id)

        if status is not None:
            normalized_status = status.value if isinstance(status, TranscriptStatus) else TranscriptStatus(status).value
            clauses.append("transcript_status = ?")
            params.append(normalized_status)

        if ext is not None and ext.strip():
            ext_norm = ext.strip().lower()
            if not ext_norm.startswith("."):
                ext_norm = f".{ext_norm}"
            clauses.append("ext = ?")
            params.append(ext_norm)

        cleaned_query = query.strip()
        if cleaned_query:
            pattern = f"%{_escape_like_pattern(cleaned_query.lower())}%"
            clauses.append("(LOWER(display_name) LIKE ? ESCAPE '\\' OR LOWER(rel_path) LIKE ? ESCAPE '\\')")
            params.extend((pattern, pattern))

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return where_sql, params

    def query_media_files(
        self,
        *,
        root_id: str | None = None,
        query: str = "",
        status: TranscriptStatus | str | None = None,
        ext: str | None = None,
        sort_by: MediaSortField = "rel_path",
        descending: bool = False,
        limit: int = 200,
        offset: int = 0,
    ) -> list[MediaFileEntry]:
        """Return a paginated, filtered slice of `MediaFileEntry` DTOs."""
        if limit <= 0:
            return []
        safe_offset = max(0, int(offset))
        sort_col = _SORT_COLUMN_MAP.get(sort_by)
        if sort_col is None:
            raise ValueError(f"Unsupported sort_by field: {sort_by!r}")
        direction = "DESC" if descending else "ASC"

        where_sql, params = self._build_media_where(
            root_id=root_id,
            query=query,
            status=status,
            ext=ext,
        )
        params.extend((int(limit), safe_offset))
        rows = self._conn.execute(
            f"""
            SELECT media_key, display_name, rel_path, ext, size_bytes, mtime_ns,
                   duration_ms, transcript_status, segment_count
            FROM media_files
            {where_sql}
            ORDER BY {sort_col} {direction}, media_key ASC
            LIMIT ? OFFSET ?
            """,
            params,
        ).fetchall()
        return [_row_to_media_entry(row) for row in rows]

    def count_media_files(
        self,
        *,
        root_id: str | None = None,
        query: str = "",
        status: TranscriptStatus | str | None = None,
        ext: str | None = None,
    ) -> int:
        """Count indexed media files matching the given filter criteria."""
        where_sql, params = self._build_media_where(
            root_id=root_id,
            query=query,
            status=status,
            ext=ext,
        )
        row = self._conn.execute(f"SELECT COUNT(*) FROM media_files {where_sql}", params).fetchone()
        return int(row[0]) if row is not None else 0

    def list_directory_counts(
        self,
        *,
        root_id: str | None = None,
        query: str = "",
        status: TranscriptStatus | str | None = None,
        ext: str | None = None,
    ) -> list[DirectoryFileCount]:
        """Aggregate direct file counts per `(root_id, dir_rel)` bucket in one read-only SQL scan."""
        where_sql, params = self._build_media_where(
            root_id=root_id,
            query=query,
            status=status,
            ext=ext,
        )
        counts: dict[tuple[str | None, str], int] = {}
        cur = self._conn.execute(f"SELECT root_id, rel_path FROM media_files {where_sql}", params)
        try:
            for row in cur:
                raw_root = row[0]
                norm_root: str | None = str(raw_root) if raw_root is not None else None
                rel = str(row[1]).replace("\\", "/").strip("/")
                dir_rel, _sep, _name = rel.rpartition("/")
                key = (norm_root, dir_rel)
                counts[key] = counts.get(key, 0) + 1
        finally:
            cur.close()

        items = [
            DirectoryFileCount(root_id=r_id, dir_rel=d_rel, direct_file_count=cnt)
            for (r_id, d_rel), cnt in counts.items()
        ]
        items.sort(key=lambda item: (item.root_id is None, item.root_id or "", item.dir_rel))
        return items

    def query_directory_files(
        self,
        *,
        root_id: str | None,
        dir_rel: str,
        root_id_is_null: bool = False,
        query: str = "",
        status: TranscriptStatus | str | None = None,
        ext: str | None = None,
        sort_by: MediaSortField = "display_name",
        descending: bool = False,
        limit: int = 200,
        offset: int = 0,
    ) -> list[MediaFileEntry]:
        """Return a paginated slice of direct child media files inside `(root_id, dir_rel)`."""
        if limit <= 0:
            return []
        safe_offset = max(0, int(offset))
        sort_col = _SORT_COLUMN_MAP.get(sort_by)
        if sort_col is None:
            raise ValueError(f"Unsupported sort_by field: {sort_by!r}")
        direction = "DESC" if descending else "ASC"

        where_sql, params = self._build_media_where(
            root_id=root_id,
            root_id_is_null=root_id_is_null,
            query=query,
            status=status,
            ext=ext,
        )
        clauses: list[str] = [where_sql[6:]] if where_sql else []

        norm_dir = _normalize_dir_rel(dir_rel)
        if not norm_dir:
            clauses.append("instr(rel_path, '/') = 0")
        else:
            # ASCII '/' (47) + 1 == '0' (48): exact prefix range scan on idx_media_files_root_rel.
            clauses.append("rel_path > ?")
            clauses.append("rel_path < ?")
            clauses.append("instr(substr(rel_path, ?), '/') = 0")
            params.extend((f"{norm_dir}/", f"{norm_dir}0", len(norm_dir) + 2))

        full_where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.extend((int(limit), safe_offset))
        rows = self._conn.execute(
            f"""
            SELECT media_key, display_name, rel_path, ext, size_bytes, mtime_ns,
                   duration_ms, transcript_status, segment_count
            FROM media_files
            {full_where}
            ORDER BY {sort_col} {direction}, media_key ASC
            LIMIT ? OFFSET ?
            """,
            params,
        ).fetchall()
        return [_row_to_media_entry(row) for row in rows]

    def collect_subtree_media_keys(
        self,
        *,
        root_id: str | None,
        dir_rel: str,
        root_id_is_null: bool = False,
        query: str = "",
        status: TranscriptStatus | str | None = None,
        ext: str | None = None,
        sort_by: MediaSortField = "rel_path",
        descending: bool = False,
        limit: int = 500,
    ) -> list[str]:
        """Collect up to `limit` media keys inside `(root_id, dir_rel)` and all nested subdirectories."""
        if limit <= 0:
            return []
        sort_col = _SORT_COLUMN_MAP.get(sort_by)
        if sort_col is None:
            raise ValueError(f"Unsupported sort_by field: {sort_by!r}")
        direction = "DESC" if descending else "ASC"

        where_sql, params = self._build_media_where(
            root_id=root_id,
            root_id_is_null=root_id_is_null,
            query=query,
            status=status,
            ext=ext,
        )
        clauses: list[str] = [where_sql[6:]] if where_sql else []

        norm_dir = _normalize_dir_rel(dir_rel)
        if norm_dir:
            clauses.append("rel_path > ?")
            clauses.append("rel_path < ?")
            params.extend((f"{norm_dir}/", f"{norm_dir}0"))

        full_where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        rows = self._conn.execute(
            f"""
            SELECT media_key
            FROM media_files
            {full_where}
            ORDER BY {sort_col} {direction}, media_key ASC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [str(row[0]) for row in rows]

    def get_media_file(self, media_key: str) -> MediaFileEntry | None:
        row = self._conn.execute(
            """
            SELECT media_key, display_name, rel_path, ext, size_bytes, mtime_ns,
                   duration_ms, transcript_status, segment_count
            FROM media_files
            WHERE media_key = ?
            """,
            (media_key,),
        ).fetchone()
        return _row_to_media_entry(row) if row is not None else None

    def get_media_path(self, media_key: str) -> Path | None:
        row = self._conn.execute(
            "SELECT abs_path FROM media_files WHERE media_key = ?",
            (media_key,),
        ).fetchone()
        return Path(str(row["abs_path"])) if row is not None else None

    def get_media_root_id(self, media_key: str) -> str | None:
        row = self._conn.execute(
            "SELECT root_id FROM media_files WHERE media_key = ?",
            (media_key,),
        ).fetchone()
        if row is None or row["root_id"] is None:
            return None
        val = str(row["root_id"]).strip()
        return val or None

    def delete_media_file(self, media_key: str) -> bool:
        with write_transaction(self._conn) as cur:
            cur.execute("DELETE FROM media_files WHERE media_key = ?", (media_key,))
            return cur.rowcount > 0

    def update_media_duration(self, media_key: str, duration_ms: int) -> None:
        with write_transaction(self._conn) as cur:
            cur.execute(
                "UPDATE media_files SET duration_ms = ?, updated_at = ? WHERE media_key = ?",
                (max(0, int(duration_ms)), _utc_now_iso(), media_key),
            )

    # ------------------------------------------------------------------
    # Streaming transcript segment persistence
    # ------------------------------------------------------------------

    def _require_media_exists(self, cur: sqlite3.Cursor, media_key: str) -> None:
        row = cur.execute("SELECT 1 FROM media_files WHERE media_key = ?", (media_key,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown media_key: {media_key!r}")

    def begin_transcription(
        self,
        media_key: str,
        engine: AsrEngineKind | str,
        model_id: str,
        *,
        source_language: str | None = None,
    ) -> None:
        """Start a fresh streaming transcription session, replacing prior segments atomically."""
        engine_str = engine.value if isinstance(engine, AsrEngineKind) else str(engine).strip()
        now_utc = _utc_now_iso()
        has_v3 = self._has_v3_schema()

        with write_transaction(self._conn) as cur:
            self._require_media_exists(cur, media_key)
            # Trigger automatically removes matching rows from transcript_segments_fts.
            cur.execute("DELETE FROM transcript_segments WHERE media_key = ?", (media_key,))
            if has_v3:
                if source_language is not None:
                    cur.execute(
                        """
                        UPDATE media_files
                        SET transcript_status = ?, segment_count = 0, engine = ?, model_id = ?,
                            source_language = ?, translation_status = 'none', translation_model = '',
                            updated_at = ?
                        WHERE media_key = ?
                        """,
                        (
                            TranscriptStatus.RUNNING.value,
                            engine_str,
                            model_id,
                            source_language.strip(),
                            now_utc,
                            media_key,
                        ),
                    )
                else:
                    cur.execute(
                        """
                        UPDATE media_files
                        SET transcript_status = ?, segment_count = 0, engine = ?, model_id = ?,
                            translation_status = 'none', translation_model = '', updated_at = ?
                        WHERE media_key = ?
                        """,
                        (TranscriptStatus.RUNNING.value, engine_str, model_id, now_utc, media_key),
                    )
            else:
                cur.execute(
                    """
                    UPDATE media_files
                    SET transcript_status = ?, segment_count = 0, engine = ?, model_id = ?, updated_at = ?
                    WHERE media_key = ?
                    """,
                    (TranscriptStatus.RUNNING.value, engine_str, model_id, now_utc, media_key),
                )

    def append_segments(
        self,
        media_key: str,
        segments: Sequence[TranscriptSegment],
    ) -> int:
        """Incrementally persist streaming ASR segments to `transcript_segments` and bilingual FTS5."""
        now_utc = _utc_now_iso()
        has_v3 = self._has_v3_schema()
        with write_transaction(self._conn) as cur:
            self._require_media_exists(cur, media_key)
            inserted_count = 0
            for seg in segments:
                tokens_json = _serialize_tokens(seg.tokens)
                seg_idx = int(seg.index)
                seg_polished = str(seg.polished_text or "")
                seg_translated = str(seg.translated_text or "")
                seg_language = str(seg.language or "")
                seg_trans_status = _compute_segment_translation_status(seg_polished, seg_translated)
                existing = cur.execute(
                    "SELECT id FROM transcript_segments WHERE media_key = ? AND segment_index = ?",
                    (media_key, seg_idx),
                ).fetchone()
                if existing is not None:
                    row_id = int(existing["id"])
                    if has_v3:
                        cur.execute(
                            """
                            UPDATE transcript_segments
                            SET start_ms = ?, end_ms = ?, text = ?, confidence = ?, tokens_json = ?,
                                polished_text = ?, translated_text = ?, segment_language = ?, translation_status = ?
                            WHERE id = ?
                            """,
                            (
                                int(seg.start_ms),
                                int(seg.end_ms),
                                seg.text,
                                seg.confidence,
                                tokens_json,
                                seg_polished,
                                seg_translated,
                                seg_language,
                                seg_trans_status,
                                row_id,
                            ),
                        )
                    else:
                        cur.execute(
                            """
                            UPDATE transcript_segments
                            SET start_ms = ?, end_ms = ?, text = ?, confidence = ?, tokens_json = ?
                            WHERE id = ?
                            """,
                            (
                                int(seg.start_ms),
                                int(seg.end_ms),
                                seg.text,
                                seg.confidence,
                                tokens_json,
                                row_id,
                            ),
                        )
                    self._reindex_segment_fts(
                        cur,
                        row_id=row_id,
                        media_key=media_key,
                        segment_index=seg_idx,
                        text=seg.text,
                        polished_text=seg_polished if has_v3 else "",
                        translated_text=seg_translated if has_v3 else "",
                    )
                else:
                    if has_v3:
                        cur.execute(
                            """
                            INSERT INTO transcript_segments (
                                media_key, segment_index, start_ms, end_ms, text, confidence, tokens_json,
                                polished_text, translated_text, segment_language, translation_status
                            )
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                media_key,
                                seg_idx,
                                int(seg.start_ms),
                                int(seg.end_ms),
                                seg.text,
                                seg.confidence,
                                tokens_json,
                                seg_polished,
                                seg_translated,
                                seg_language,
                                seg_trans_status,
                            ),
                        )
                    else:
                        cur.execute(
                            """
                            INSERT INTO transcript_segments (
                                media_key, segment_index, start_ms, end_ms, text, confidence, tokens_json
                            )
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                media_key,
                                seg_idx,
                                int(seg.start_ms),
                                int(seg.end_ms),
                                seg.text,
                                seg.confidence,
                                tokens_json,
                            ),
                        )
                    row_id = cur.lastrowid
                    assert row_id is not None
                    self._reindex_segment_fts(
                        cur,
                        row_id=int(row_id),
                        media_key=media_key,
                        segment_index=seg_idx,
                        text=seg.text,
                        polished_text=seg_polished if has_v3 else "",
                        translated_text=seg_translated if has_v3 else "",
                    )
                    inserted_count += 1

            cur.execute(
                "UPDATE media_files SET segment_count = segment_count + ?, updated_at = ? WHERE media_key = ?",
                (inserted_count, now_utc, media_key),
            )
            count_row = cur.execute(
                "SELECT segment_count FROM media_files WHERE media_key = ?",
                (media_key,),
            ).fetchone()
            return int(count_row[0]) if count_row is not None else 0

    def finish_transcription(
        self,
        media_key: str,
        status: TranscriptStatus | str = TranscriptStatus.COMPLETED,
        duration_ms: int | None = None,
    ) -> None:
        """Finalize a streaming transcription session with final status and optional duration."""
        normalized_status = status if isinstance(status, TranscriptStatus) else TranscriptStatus(status)
        now_utc = _utc_now_iso()

        with write_transaction(self._conn) as cur:
            self._require_media_exists(cur, media_key)
            count_row = cur.execute(
                "SELECT COUNT(*) FROM transcript_segments WHERE media_key = ?",
                (media_key,),
            ).fetchone()
            total_segments = int(count_row[0]) if count_row is not None else 0
            if duration_ms is not None:
                cur.execute(
                    """
                    UPDATE media_files
                    SET transcript_status = ?, segment_count = ?, duration_ms = ?, updated_at = ?
                    WHERE media_key = ?
                    """,
                    (normalized_status.value, total_segments, max(0, int(duration_ms)), now_utc, media_key),
                )
            else:
                cur.execute(
                    """
                    UPDATE media_files
                    SET transcript_status = ?, segment_count = ?, updated_at = ?
                    WHERE media_key = ?
                    """,
                    (normalized_status.value, total_segments, now_utc, media_key),
                )

    # ------------------------------------------------------------------
    # Bilingual Polish & Translation Persistence (Schema v3)
    # ------------------------------------------------------------------

    def update_segment_bilingual_batch(
        self,
        media_key: str,
        updates: Sequence[tuple[int, str | None, str | None]],
        *,
        translation_status: str | None = None,
        translation_model: str | None = None,
    ) -> int:
        """Atomically persist polished/translated layers for a batch of segments and re-index FTS5."""
        self._require_v3_schema()
        now_utc = _utc_now_iso()
        updated_count = 0

        with write_transaction(self._conn) as cur:
            self._require_media_exists(cur, media_key)
            for segment_index, new_polished, new_translated in updates:
                seg_idx = int(segment_index)
                row = cur.execute(
                    """
                    SELECT id, text, polished_text, translated_text
                    FROM transcript_segments
                    WHERE media_key = ? AND segment_index = ?
                    """,
                    (media_key, seg_idx),
                ).fetchone()
                if row is None:
                    continue
                row_id = int(row["id"])
                raw_text = str(row["text"])
                eff_polished = str(row["polished_text"]) if new_polished is None else str(new_polished)
                eff_translated = str(row["translated_text"]) if new_translated is None else str(new_translated)
                seg_status = _compute_segment_translation_status(eff_polished, eff_translated)
                cur.execute(
                    """
                    UPDATE transcript_segments
                    SET polished_text = ?, translated_text = ?, translation_status = ?
                    WHERE id = ?
                    """,
                    (eff_polished, eff_translated, seg_status, row_id),
                )
                self._reindex_segment_fts(
                    cur,
                    row_id=row_id,
                    media_key=media_key,
                    segment_index=seg_idx,
                    text=raw_text,
                    polished_text=eff_polished,
                    translated_text=eff_translated,
                )
                updated_count += 1

            set_clauses: list[str] = []
            params: list[object] = []
            if translation_status is not None:
                set_clauses.append("translation_status = ?")
                params.append(str(translation_status).strip() or "none")
            if translation_model is not None:
                set_clauses.append("translation_model = ?")
                params.append(str(translation_model).strip())
            if set_clauses or updated_count > 0:
                set_clauses.append("updated_at = ?")
                params.append(now_utc)
                params.append(media_key)
                cur.execute(
                    f"UPDATE media_files SET {', '.join(set_clauses)} WHERE media_key = ?",
                    params,
                )
        return updated_count

    def update_single_segment_text(
        self,
        media_key: str,
        segment_index: int,
        *,
        text: str | None = None,
        polished_text: str | None = None,
        translated_text: str | None = None,
    ) -> TranscriptSegment | None:
        """Edit one segment's raw/polished/translated text, refresh FTS5, and return the updated segment."""
        self._require_v3_schema()
        seg_idx = int(segment_index)
        now_utc = _utc_now_iso()

        with write_transaction(self._conn) as cur:
            row = cur.execute(
                """
                SELECT id, segment_index, start_ms, end_ms, text, confidence, tokens_json,
                       polished_text, translated_text, segment_language, translation_status
                FROM transcript_segments
                WHERE media_key = ? AND segment_index = ?
                """,
                (media_key, seg_idx),
            ).fetchone()
            if row is None:
                return None

            row_id = int(row["id"])
            eff_text = str(row["text"]) if text is None else str(text)
            eff_polished = str(row["polished_text"]) if polished_text is None else str(polished_text)
            eff_translated = str(row["translated_text"]) if translated_text is None else str(translated_text)
            seg_status = _compute_segment_translation_status(eff_polished, eff_translated)

            cur.execute(
                """
                UPDATE transcript_segments
                SET text = ?, polished_text = ?, translated_text = ?, translation_status = ?
                WHERE id = ?
                """,
                (eff_text, eff_polished, eff_translated, seg_status, row_id),
            )
            self._reindex_segment_fts(
                cur,
                row_id=row_id,
                media_key=media_key,
                segment_index=seg_idx,
                text=eff_text,
                polished_text=eff_polished,
                translated_text=eff_translated,
            )
            cur.execute(
                "UPDATE media_files SET updated_at = ? WHERE media_key = ?",
                (now_utc, media_key),
            )
            updated_row = cur.execute(
                """
                SELECT segment_index, start_ms, end_ms, text, confidence, tokens_json,
                       polished_text, translated_text, segment_language, translation_status
                FROM transcript_segments
                WHERE id = ?
                """,
                (row_id,),
            ).fetchone()
            assert updated_row is not None
            return _row_to_segment(updated_row)

    def revert_segments_to_raw(
        self,
        media_key: str,
        segment_indices: Sequence[int] | None = None,
    ) -> int:
        """Clear polished/translated layers for selected (or all) segments and re-index raw text in FTS5."""
        self._require_v3_schema()
        now_utc = _utc_now_iso()
        reverted = 0

        with write_transaction(self._conn) as cur:
            rows: list[sqlite3.Row] = []
            if segment_indices is None:
                rows = cur.execute(
                    """
                    SELECT id, segment_index, text
                    FROM transcript_segments
                    WHERE media_key = ?
                    ORDER BY segment_index ASC
                    """,
                    (media_key,),
                ).fetchall()
            else:
                unique_indices = list(dict.fromkeys(int(i) for i in segment_indices))
                if not unique_indices:
                    return 0
                for start in range(0, len(unique_indices), 500):
                    chunk = unique_indices[start : start + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    rows.extend(
                        cur.execute(
                            f"""
                            SELECT id, segment_index, text
                            FROM transcript_segments
                            WHERE media_key = ? AND segment_index IN ({placeholders})
                            ORDER BY segment_index ASC
                            """,
                            [media_key, *chunk],
                        ).fetchall()
                    )

            for row in rows:
                row_id = int(row["id"])
                seg_idx = int(row["segment_index"])
                raw_text = str(row["text"])
                cur.execute(
                    """
                    UPDATE transcript_segments
                    SET polished_text = '', translated_text = '', translation_status = ''
                    WHERE id = ?
                    """,
                    (row_id,),
                )
                self._reindex_segment_fts(
                    cur,
                    row_id=row_id,
                    media_key=media_key,
                    segment_index=seg_idx,
                    text=raw_text,
                    polished_text="",
                    translated_text="",
                )
                reverted += 1

            if reverted > 0:
                rem_row = cur.execute(
                    """
                    SELECT COUNT(*)
                    FROM transcript_segments
                    WHERE media_key = ?
                      AND (TRIM(polished_text) != '' OR TRIM(translated_text) != '')
                    """,
                    (media_key,),
                ).fetchone()
                remaining = int(rem_row[0]) if rem_row is not None else 0
                if remaining == 0:
                    cur.execute(
                        """
                        UPDATE media_files
                        SET translation_status = 'none', translation_model = '', updated_at = ?
                        WHERE media_key = ?
                        """,
                        (now_utc, media_key),
                    )
                else:
                    cur.execute(
                        "UPDATE media_files SET updated_at = ? WHERE media_key = ?",
                        (now_utc, media_key),
                    )
        return reverted

    def set_media_translation_status(
        self,
        media_key: str,
        status: str,
        *,
        model: str | None = None,
        source_language: str | None = None,
    ) -> None:
        """Persist media-level translation lifecycle status, optional model ID, and optional source language."""
        self._require_v3_schema()
        now_utc = _utc_now_iso()
        set_clauses = ["translation_status = ?"]
        params: list[object] = [str(status).strip() or "none"]
        if model is not None:
            set_clauses.append("translation_model = ?")
            params.append(str(model).strip())
        if source_language is not None:
            set_clauses.append("source_language = ?")
            params.append(str(source_language).strip())
        set_clauses.append("updated_at = ?")
        params.append(now_utc)
        params.append(media_key)

        with write_transaction(self._conn) as cur:
            cur.execute(
                f"UPDATE media_files SET {', '.join(set_clauses)} WHERE media_key = ?",
                params,
            )

    def get_media_translation_meta(self, media_key: str) -> tuple[str, str, str]:
        """Return `(source_language, translation_status, translation_model)` for `media_key`."""
        if not self._has_v3_schema():
            return ("", "none", "")
        row = self._conn.execute(
            """
            SELECT source_language, translation_status, translation_model
            FROM media_files
            WHERE media_key = ?
            """,
            (media_key,),
        ).fetchone()
        if row is None:
            return ("", "none", "")
        return (
            str(row["source_language"] or ""),
            str(row["translation_status"] or "none"),
            str(row["translation_model"] or ""),
        )

    # ------------------------------------------------------------------
    # Single-file lookup & cross-file Bilingual FTS5 search
    # ------------------------------------------------------------------

    def get_segments(self, media_key: str) -> list[TranscriptSegment]:
        """Return all persisted subtitle segments for `media_key` in timeline order."""
        if self._has_v3_schema():
            rows = self._conn.execute(
                """
                SELECT segment_index, start_ms, end_ms, text, confidence, tokens_json,
                       polished_text, translated_text, segment_language, translation_status
                FROM transcript_segments
                WHERE media_key = ?
                ORDER BY segment_index ASC
                """,
                (media_key,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT segment_index, start_ms, end_ms, text, confidence, tokens_json
                FROM transcript_segments
                WHERE media_key = ?
                ORDER BY segment_index ASC
                """,
                (media_key,),
            ).fetchall()
        return [_row_to_segment(row) for row in rows]

    def get_transcript_document(
        self,
        media_key: str,
        *,
        language: str | None = None,
    ) -> TranscriptDocument | None:
        """Reconstruct a `TranscriptDocument` snapshot for `media_key`, if indexed."""
        if self._has_v3_schema():
            row = self._conn.execute(
                """
                SELECT engine, model_id, duration_ms, source_language, updated_at
                FROM media_files
                WHERE media_key = ?
                """,
                (media_key,),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT engine, model_id, duration_ms, updated_at FROM media_files WHERE media_key = ?",
                (media_key,),
            ).fetchone()
        if row is None:
            return None
        raw_engine = str(row["engine"]).strip()
        try:
            engine = AsrEngineKind(raw_engine) if raw_engine else AsrEngineKind.SENSEVOICE
        except ValueError:
            engine = AsrEngineKind.SENSEVOICE
        segments = tuple(self.get_segments(media_key))
        db_source_lang = str(row["source_language"]).strip() if "source_language" in row.keys() else ""
        resolved_lang = language if language is not None else (db_source_lang or "zh")
        return TranscriptDocument(
            media_key=media_key,
            language=resolved_lang,
            engine=engine,
            model_id=str(row["model_id"]),
            duration_ms=int(row["duration_ms"]),
            segments=segments,
            created_at=str(row["updated_at"]),
        )

    def find_segment_at_ms(self, media_key: str, position_ms: int) -> TranscriptSegment | None:
        """Locate the active subtitle segment covering `position_ms` via `(media_key, start_ms)` index."""
        pos = int(position_ms)
        if self._has_v3_schema():
            row = self._conn.execute(
                """
                SELECT segment_index, start_ms, end_ms, text, confidence, tokens_json,
                       polished_text, translated_text, segment_language, translation_status
                FROM transcript_segments
                WHERE media_key = ? AND start_ms <= ?
                ORDER BY start_ms DESC, segment_index DESC
                LIMIT 1
                """,
                (media_key, pos),
            ).fetchone()
        else:
            row = self._conn.execute(
                """
                SELECT segment_index, start_ms, end_ms, text, confidence, tokens_json
                FROM transcript_segments
                WHERE media_key = ? AND start_ms <= ?
                ORDER BY start_ms DESC, segment_index DESC
                LIMIT 1
                """,
                (media_key, pos),
            ).fetchone()
        if row is None:
            return None
        start_ms = int(row["start_ms"])
        end_ms = int(row["end_ms"])
        if start_ms <= pos <= end_ms:
            return _row_to_segment(row)
        return None

    def search_subtitles(
        self,
        query: str,
        *,
        media_key: str | None = None,
        root_id: str | None = None,
        limit: int = 200,
    ) -> list[SubtitleSearchHit]:
        """Search raw, polished, and translated subtitles across one file, one root, or all recordings."""
        if limit <= 0:
            return []
        match_expr = build_fts5_match_query(query)
        if not match_expr:
            return []
        mixed_terms = extract_contiguous_mixed_terms(query)
        has_v3 = self._has_v3_schema()

        where_clauses = ["transcript_segments_fts MATCH ?"]
        params: list[object] = [match_expr]
        if media_key is not None:
            where_clauses.append("s.media_key = ?")
            params.append(media_key)
        if root_id is not None:
            where_clauses.append("m.root_id = ?")
            params.append(root_id)

        extra_cols = ", s.polished_text, s.translated_text" if has_v3 else ""
        sql = f"""
            SELECT
                s.media_key,
                m.display_name,
                s.segment_index,
                s.start_ms,
                s.end_ms,
                s.text{extra_cols}
            FROM transcript_segments_fts
            JOIN transcript_segments AS s ON s.id = transcript_segments_fts.rowid
            JOIN media_files AS m ON m.media_key = s.media_key
            WHERE {" AND ".join(where_clauses)}
            ORDER BY bm25(transcript_segments_fts), s.media_key ASC, s.start_ms ASC, s.segment_index ASC
        """
        if not mixed_terms:
            sql += "\nLIMIT ?"
            params.append(int(limit))

        hits: list[SubtitleSearchHit] = []
        cur = self._conn.execute(sql, params)
        try:
            for row in cur:
                raw_text = str(row["text"])
                polished = str(row["polished_text"] or "") if has_v3 else ""
                translated = str(row["translated_text"] or "") if has_v3 else ""
                if mixed_terms:
                    combined = _combine_bilingual_search_text(raw_text, polished, translated)
                    normalized_lower = unicodedata.normalize("NFKC", combined).lower()
                    if not all(term in normalized_lower for term in mixed_terms):
                        continue
                hits.append(
                    SubtitleSearchHit(
                        media_key=str(row["media_key"]),
                        display_name=str(row["display_name"]),
                        segment_index=int(row["segment_index"]),
                        start_ms=int(row["start_ms"]),
                        end_ms=int(row["end_ms"]),
                        text=raw_text,
                        polished_text=polished,
                        translated_text=translated,
                    )
                )
                if len(hits) >= limit:
                    break
        finally:
            cur.close()

        return hits

    # ------------------------------------------------------------------
    # Batched Lookups, Transcript Cache Management & Orphan Cleanup
    # ------------------------------------------------------------------

    def db_file_path(self) -> Path | None:
        """Return the backing `workspace.db` file path, or `None` for in-memory connections."""
        try:
            rows = self._conn.execute("PRAGMA database_list").fetchall()
        except sqlite3.Error:
            return None
        for row in rows:
            if str(row[1]) == "main":
                raw = str(row[2] or "").strip()
                if raw:
                    return Path(raw)
        return None

    def get_media_files_by_keys(self, media_keys: Sequence[str]) -> dict[str, MediaFileEntry]:
        """Batch-fetch `MediaFileEntry` records for `media_keys` in bounded SQL `IN` chunks."""
        unique_keys = [k for k in dict.fromkeys(media_keys) if k]
        if not unique_keys:
            return {}
        out: dict[str, MediaFileEntry] = {}
        chunk_size = 500
        for start in range(0, len(unique_keys), chunk_size):
            chunk = unique_keys[start : start + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                f"""
                SELECT media_key, display_name, rel_path, ext, size_bytes, mtime_ns,
                       duration_ms, transcript_status, segment_count
                FROM media_files
                WHERE media_key IN ({placeholders})
                """,
                chunk,
            ).fetchall()
            for row in rows:
                entry = _row_to_media_entry(row)
                out[entry.media_key] = entry
        return out

    def inspect_subtitle_cache(
        self,
        *,
        cache_dir: Path | None = None,
    ) -> tuple[SubtitleCacheSummary, list[CachedTranscriptEntry]]:
        """Single-pass cache telemetry + entry inventory (one SQL join and one `stat()` per media row)."""
        db_path = self.db_file_path()
        db_bytes = _sqlite_storage_bytes(db_path)
        cache_bytes = _safe_dir_bytes(cache_dir) if cache_dir is not None else 0

        text_bytes_expr = (
            "SUM(LENGTH(CAST(text AS BLOB)) + LENGTH(CAST(tokens_json AS BLOB)) "
            "+ LENGTH(CAST(polished_text AS BLOB)) + LENGTH(CAST(translated_text AS BLOB)))"
            if self._has_v3_schema()
            else "SUM(LENGTH(CAST(text AS BLOB)) + LENGTH(CAST(tokens_json AS BLOB)))"
        )
        rows = self._conn.execute(
            f"""
            SELECT
                m.media_key,
                m.display_name,
                m.abs_path,
                m.rel_path,
                m.root_id,
                m.transcript_status,
                m.segment_count,
                m.engine,
                m.model_id,
                m.updated_at,
                COALESCE(seg.seg_count, 0) AS actual_seg_count,
                COALESCE(seg.text_bytes, 0) AS text_bytes
            FROM media_files AS m
            LEFT JOIN (
                SELECT
                    media_key,
                    COUNT(*) AS seg_count,
                    {text_bytes_expr} AS text_bytes
                FROM transcript_segments
                GROUP BY media_key
            ) AS seg ON seg.media_key = m.media_key
            ORDER BY m.updated_at DESC, m.display_name ASC
            """
        ).fetchall()

        total_media = len(rows)
        cached_count = 0
        total_segments = 0
        missing_count = 0
        missing_cached_count = 0
        missing_bytes = 0
        entries: list[CachedTranscriptEntry] = []

        for row in rows:
            abs_path = str(row["abs_path"])
            try:
                source_exists = Path(abs_path).is_file()
            except OSError:
                source_exists = False
            seg_count = max(int(row["segment_count"]), int(row["actual_seg_count"]))
            text_bytes = int(row["text_bytes"])
            status = TranscriptStatus(str(row["transcript_status"]))
            has_cache = seg_count > 0 or status != TranscriptStatus.UNTRANSCRIBED
            if has_cache:
                cached_count += 1
            total_segments += seg_count
            if not source_exists:
                missing_count += 1
                if has_cache:
                    missing_cached_count += 1
                    missing_bytes += text_bytes
            if has_cache or not source_exists:
                entries.append(
                    CachedTranscriptEntry(
                        media_key=str(row["media_key"]),
                        display_name=str(row["display_name"]),
                        abs_path=abs_path,
                        rel_path=str(row["rel_path"]),
                        root_id=str(row["root_id"]) if row["root_id"] is not None else None,
                        transcript_status=status,
                        segment_count=seg_count,
                        text_bytes=text_bytes,
                        engine=str(row["engine"]),
                        model_id=str(row["model_id"]),
                        updated_at=str(row["updated_at"]),
                        source_exists=source_exists,
                    )
                )

        summary = SubtitleCacheSummary(
            db_path=db_path,
            db_bytes=db_bytes,
            cache_dir=cache_dir,
            cache_dir_bytes=cache_bytes,
            total_media_count=total_media,
            cached_transcript_count=cached_count,
            total_segment_count=total_segments,
            missing_source_count=missing_count,
            missing_source_transcript_count=missing_cached_count,
            missing_source_text_bytes=missing_bytes,
        )
        return summary, entries

    def list_cached_transcripts(
        self,
        *,
        only_missing_source: bool = False,
        include_empty_missing: bool = False,
    ) -> list[CachedTranscriptEntry]:
        """List indexed recordings that have cached subtitles or missing source files on disk."""
        _, entries = self.inspect_subtitle_cache()
        results: list[CachedTranscriptEntry] = []
        for entry in entries:
            has_cache = entry.segment_count > 0 or entry.transcript_status != TranscriptStatus.UNTRANSCRIBED
            if only_missing_source:
                if entry.source_exists:
                    continue
                if not include_empty_missing and not has_cache:
                    continue
            elif not has_cache and (entry.source_exists or not include_empty_missing):
                continue
            results.append(entry)
        return results

    def summarize_subtitle_cache(self, *, cache_dir: Path | None = None) -> SubtitleCacheSummary:
        """Compute storage size and missing-source orphan statistics for `workspace.db` and `cache/`."""
        summary, _ = self.inspect_subtitle_cache(cache_dir=cache_dir)
        return summary

    def clear_transcript(self, media_key: str) -> int:
        """Delete cached transcript segments & FTS5 entries for `media_key`, keeping its `media_files` row."""
        now_utc = _utc_now_iso()
        has_v3 = self._has_v3_schema()
        with write_transaction(self._conn) as cur:
            cur.execute("DELETE FROM transcript_segments WHERE media_key = ?", (media_key,))
            deleted_segments = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
            if has_v3:
                cur.execute(
                    """
                    UPDATE media_files
                    SET transcript_status = ?, segment_count = 0, engine = '', model_id = '',
                        translation_status = 'none', translation_model = '', updated_at = ?
                    WHERE media_key = ?
                    """,
                    (TranscriptStatus.UNTRANSCRIBED.value, now_utc, media_key),
                )
            else:
                cur.execute(
                    """
                    UPDATE media_files
                    SET transcript_status = ?, segment_count = 0, engine = '', model_id = '', updated_at = ?
                    WHERE media_key = ?
                    """,
                    (TranscriptStatus.UNTRANSCRIBED.value, now_utc, media_key),
                )
            return deleted_segments

    def delete_media_entries(self, media_keys: Sequence[str]) -> int:
        """Delete `media_files` rows (cascading `transcript_segments` and FTS5 index entries)."""
        unique_keys = [k for k in dict.fromkeys(media_keys) if k]
        if not unique_keys:
            return 0
        deleted = 0
        chunk_size = 500
        for start in range(0, len(unique_keys), chunk_size):
            chunk = unique_keys[start : start + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            with write_transaction(self._conn) as cur:
                cur.execute(f"DELETE FROM media_files WHERE media_key IN ({placeholders})", chunk)
                if cur.rowcount is not None and cur.rowcount > 0:
                    deleted += cur.rowcount
        return deleted

    def purge_missing_source_media(
        self,
        *,
        media_keys: Sequence[str] | None = None,
        vacuum: bool = False,
    ) -> int:
        """Remove indexed records whose source video/audio file no longer exists on disk."""
        missing = self.list_cached_transcripts(only_missing_source=True, include_empty_missing=True)
        missing_key_set = {item.media_key for item in missing}
        if media_keys is not None:
            targets = [k for k in dict.fromkeys(media_keys) if k in missing_key_set]
        else:
            targets = list(missing_key_set)
        deleted = self.delete_media_entries(targets)
        if vacuum and deleted > 0:
            self.compact_database()
        return deleted

    def compact_database(self) -> tuple[int, int]:
        """Run `PRAGMA wal_checkpoint(TRUNCATE)` and `VACUUM` to physically reclaim SQLite disk space."""
        db_path = self.db_file_path()
        before_bytes = _sqlite_storage_bytes(db_path)
        if self._conn.in_transaction:
            return before_bytes, before_bytes
        if db_path is not None and db_path.exists():
            checkpoint_wal(self._conn, mode="TRUNCATE")
            self._conn.execute("VACUUM;")
            checkpoint_wal(self._conn, mode="TRUNCATE")
        after_bytes = _sqlite_storage_bytes(db_path)
        return before_bytes, after_bytes


__all__ = [
    "CachedTranscriptEntry",
    "DEFAULT_MEDIA_EXTENSIONS",
    "DirectoryFileCount",
    "LibraryRoot",
    "MediaSortField",
    "MediaStore",
    "ScanResult",
    "ScannedMediaRecord",
    "SubtitleCacheSummary",
    "compute_media_key",
    "compute_root_id",
    "export_srt",
    "export_txt",
    "find_segment_in_list",
    "format_srt_timestamp",
]
