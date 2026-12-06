# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = ["PySide6-Essentials>=6.8.3"]
# ///
"""POC-5 standalone probe: SQLite WAL split-DB concurrency, QLocalServer IPC, and 150ms batching.

Verifies three integration risks for Wield Issue #8 in a quiet, isolated, automated run:
  A. Multi-process SQLite WAL split-DB (`gateway.db` + `workspace.db`) concurrency stress test
     (>=1,000 mixed read/write transactions with `BEGIN IMMEDIATE`, target: 0 `SQLITE_BUSY`).
  B. `QLocalServer` + `UserAccessOption` + UTF-8 NDJSON control plane (zero `pickle`) +
     Win32 `AllowSetForegroundWindow(primary_pid)` API binding check.
     Note: Cross-UAC integrity-level testing (elevated L0 + standard secondary instance) cannot
     be auto-elevated inside a standard non-admin session; it is honestly reported as `not-run`
     with reproducible manual dual-privilege commands (`--role manual-server` / `manual-client`).
  C. 50 concurrent secondary-instance processes delivering 50 unique file paths to `QLocalServer`
     and coalescing inside a 150ms debounce window into exactly 1 batch task (0 lost, 0 dupes).

Usage:
    uv run --no-project probes/poc_5_sqlite_wal_ipc.py --json
"""

from __future__ import annotations

import argparse
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
import ctypes
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any

MAX_NDJSON_FRAME_BYTES = 65_536
DEFAULT_WAL_BUSY_TIMEOUT_MS = 5_000
DEFAULT_BATCH_WINDOW_MS = 150.0
DEFAULT_BATCH_MAX_WAIT_MS = 2_000.0
SUBPROCESS_CREATIONFLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


# ---------------------------------------------------------------------------
# Pure-Python core: SQLite WAL split-DB helpers (importable without PySide6)
# ---------------------------------------------------------------------------


def is_sqlite_busy_error(exc: sqlite3.Error) -> bool:
    """Return True if `exc` represents SQLITE_BUSY or SQLITE_LOCKED (including extended codes)."""
    raw_code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(raw_code, int) and (raw_code & 0xFF) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
        return True
    msg = str(exc).lower()
    return "database is locked" in msg or "database table is locked" in msg or "busy" in msg


def open_wal_connection(
    db_path: Path,
    *,
    busy_timeout_ms: int = DEFAULT_WAL_BUSY_TIMEOUT_MS,
) -> sqlite3.Connection:
    """Open a SQLite connection configured with Wield's WAL concurrency contract.

    `PRAGMA busy_timeout` is set FIRST before any other PRAGMA so concurrent startup
    never triggers an unhandled `SQLITE_BUSY`. `isolation_level=None` disables Python's
    implicit `BEGIN DEFERRED` so every write transaction explicitly uses `BEGIN IMMEDIATE`.
    """
    conn = sqlite3.connect(
        str(db_path),
        timeout=max(1.0, busy_timeout_ms / 1000.0),
        isolation_level=None,
    )
    conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA temp_store=MEMORY")
    return conn


def inspect_wal_pragmas(conn: sqlite3.Connection) -> dict[str, Any]:
    """Read back active PRAGMA values to assert WAL configuration."""
    journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    synchronous = int(conn.execute("PRAGMA synchronous").fetchone()[0])
    busy_timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
    foreign_keys = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
    temp_store = int(conn.execute("PRAGMA temp_store").fetchone()[0])
    return {
        "journal_mode": journal_mode,
        "synchronous": synchronous,
        "busy_timeout": busy_timeout,
        "foreign_keys": foreign_keys,
        "temp_store": temp_store,
    }


@contextmanager
def immediate_write_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Cursor]:
    """Execute a write transaction with explicit `BEGIN IMMEDIATE` to honor `busy_timeout`."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.cursor()
        yield cur
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def init_gateway_db(db_path: Path, *, busy_timeout_ms: int = DEFAULT_WAL_BUSY_TIMEOUT_MS) -> dict[str, Any]:
    """Initialize synthetic `gateway.db` schema (L1 primary writer) and seed slots."""
    conn = open_wal_connection(db_path, busy_timeout_ms=busy_timeout_ms)
    try:
        with immediate_write_transaction(conn) as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS slots (
                    slot_id TEXT PRIMARY KEY,
                    model_name TEXT NOT NULL,
                    state TEXT NOT NULL,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    updated_ns INTEGER NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS usage_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    slot_id TEXT NOT NULL REFERENCES slots(slot_id),
                    actor TEXT NOT NULL,
                    tokens INTEGER NOT NULL,
                    created_ns INTEGER NOT NULL
                )
                """
            )
            now_ns = time.monotonic_ns()
            cur.execute(
                """
                INSERT OR IGNORE INTO slots (slot_id, model_name, state, total_tokens, updated_ns)
                VALUES (?, ?, ?, ?, ?)
                """,
                ("slot:chat-default", "synthetic-llm-8b", "IDLE", 0, now_ns),
            )
            cur.execute(
                """
                INSERT OR IGNORE INTO slots (slot_id, model_name, state, total_tokens, updated_ns)
                VALUES (?, ?, ?, ?, ?)
                """,
                ("slot:ocr-local", "synthetic-ocr-v5", "PINNED", 0, now_ns),
            )
        return inspect_wal_pragmas(conn)
    finally:
        conn.close()


def init_workspace_db(db_path: Path, *, busy_timeout_ms: int = DEFAULT_WAL_BUSY_TIMEOUT_MS) -> dict[str, Any]:
    """Initialize synthetic `workspace.db` schema (L0 primary writer) and seed sessions."""
    conn = open_wal_connection(db_path, busy_timeout_ms=busy_timeout_ms)
    try:
        with immediate_write_transaction(conn) as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    msg_count INTEGER NOT NULL DEFAULT 0,
                    updated_ns INTEGER NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL REFERENCES sessions(session_id),
                    actor TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    created_ns INTEGER NOT NULL
                )
                """
            )
            now_ns = time.monotonic_ns()
            for sid, title in (
                ("session-main", "Main Dock Session"),
                ("session-media", "Media Forge Jobs"),
                ("session-subtitle", "Subtitle Studio Jobs"),
            ):
                cur.execute(
                    """
                    INSERT OR IGNORE INTO sessions (session_id, title, msg_count, updated_ns)
                    VALUES (?, ?, ?, ?)
                    """,
                    (sid, title, 0, now_ns),
                )
        return inspect_wal_pragmas(conn)
    finally:
        conn.close()


def percentile_ms(samples_ms: Sequence[float], pct: float) -> float:
    """Return nearest-rank percentile in milliseconds (rounded to 3 decimals)."""
    if not samples_ms:
        return 0.0
    ordered = sorted(samples_ms)
    rank = max(1, math.ceil((pct / 100.0) * len(ordered)))
    idx = min(len(ordered) - 1, rank - 1)
    return round(ordered[idx], 3)


def summarize_latencies(samples_ms: Sequence[float]) -> dict[str, float]:
    """Return compact latency summary (count-independent percentiles in ms)."""
    if not samples_ms:
        return {"mean_ms": 0.0, "p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "max_ms": 0.0}
    return {
        "mean_ms": round(sum(samples_ms) / len(samples_ms), 3),
        "p50_ms": percentile_ms(samples_ms, 50.0),
        "p95_ms": percentile_ms(samples_ms, 95.0),
        "p99_ms": percentile_ms(samples_ms, 99.0),
        "max_ms": round(max(samples_ms), 3),
    }


# ---------------------------------------------------------------------------
# Pure-Python core: UTF-8 NDJSON control-plane codec (strictly zero pickle)
# ---------------------------------------------------------------------------


class NdjsonFrameError(ValueError):
    """Raised when an incoming or outgoing control-plane NDJSON frame is malformed."""


def encode_ndjson_frame(
    payload: Mapping[str, Any],
    *,
    max_bytes: int = MAX_NDJSON_FRAME_BYTES,
) -> bytes:
    """Encode a JSON mapping into a single UTF-8 LF-terminated NDJSON frame."""
    if not isinstance(payload, Mapping):
        raise NdjsonFrameError("NDJSON frame payload must be a JSON object mapping")
    try:
        serialized = json.dumps(dict(payload), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise NdjsonFrameError(f"failed to serialize NDJSON frame: {exc}") from exc
    if "\n" in serialized or "\r" in serialized:
        raise NdjsonFrameError("serialized NDJSON frame must not contain raw line breaks")
    raw = (serialized + "\n").encode("utf-8")
    if len(raw) > max_bytes:
        raise NdjsonFrameError(f"NDJSON frame exceeds max size ({len(raw)} > {max_bytes} bytes)")
    return raw


def decode_ndjson_frame(
    raw_line: bytes | str,
    *,
    max_bytes: int = MAX_NDJSON_FRAME_BYTES,
) -> dict[str, Any]:
    """Decode and validate a single UTF-8 NDJSON control frame (rejecting binary/pickle)."""
    if isinstance(raw_line, bytes):
        if len(raw_line) > max_bytes:
            raise NdjsonFrameError(f"NDJSON frame exceeds max size ({len(raw_line)} > {max_bytes} bytes)")
        if b"\x00" in raw_line:
            raise NdjsonFrameError("NDJSON frame contains NUL byte")
        try:
            text = raw_line.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise NdjsonFrameError(f"NDJSON frame is not valid UTF-8 (binary/pickle rejected): {exc}") from exc
    else:
        encoded_len = len(raw_line.encode("utf-8"))
        if encoded_len > max_bytes:
            raise NdjsonFrameError(f"NDJSON frame exceeds max size ({encoded_len} > {max_bytes} bytes)")
        if "\x00" in raw_line:
            raise NdjsonFrameError("NDJSON frame contains NUL character")
        text = raw_line

    stripped = text.strip()
    if not stripped:
        raise NdjsonFrameError("empty NDJSON frame")
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise NdjsonFrameError(f"invalid JSON frame: {exc}") from exc

    if not isinstance(parsed, dict):
        raise NdjsonFrameError("NDJSON frame root must be a JSON object")
    if "type" in parsed:
        if not isinstance(parsed["type"], str) or not parsed["type"].strip():
            raise NdjsonFrameError("NDJSON request 'type' must be a non-empty string")
    elif "ok" in parsed:
        if not isinstance(parsed["ok"], bool):
            raise NdjsonFrameError("NDJSON response 'ok' must be a boolean")
    else:
        raise NdjsonFrameError("NDJSON frame must contain either 'type' (request) or 'ok' (response)")
    return parsed


class NdjsonLineBuffer:
    """Incremental line splitter for streaming transports (`QLocalSocket`, pipes, etc.)."""

    def __init__(self, *, max_line_bytes: int = MAX_NDJSON_FRAME_BYTES) -> None:
        self._max_line_bytes = max_line_bytes
        self._buf = bytearray()

    @property
    def buffered_bytes(self) -> int:
        return len(self._buf)

    def feed(self, chunk: bytes) -> list[bytes]:
        """Append bytes and return all complete LF-delimited raw lines (without trailing LF)."""
        if not chunk:
            return []
        self._buf.extend(chunk)
        lines: list[bytes] = []
        while True:
            nl_idx = self._buf.find(b"\n")
            if nl_idx == -1:
                if len(self._buf) > self._max_line_bytes:
                    self._buf.clear()
                    raise NdjsonFrameError(f"unterminated NDJSON line exceeded {self._max_line_bytes} bytes")
                break
            line = bytes(self._buf[:nl_idx])
            del self._buf[: nl_idx + 1]
            if line.endswith(b"\r"):
                line = line[:-1]
            if len(line) > self._max_line_bytes:
                raise NdjsonFrameError(f"NDJSON line exceeded {self._max_line_bytes} bytes")
            lines.append(line)
        return lines


# ---------------------------------------------------------------------------
# Pure-Python core: 150ms debounced right-click batch aggregator state machine
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BatchTask:
    """Single coalesced batch emitted after the debounce quiet window expires."""

    batch_id: int
    tool_id: str
    paths: tuple[str, ...]
    arrival_count: int
    duplicate_count: int
    first_arrival_ms: float
    last_arrival_ms: float
    flushed_at_ms: float


@dataclass(slots=True)
class _PendingBatch:
    tool_id: str
    first_arrival_ms: float
    last_arrival_ms: float
    paths: list[str] = field(default_factory=list)
    seen_keys: set[str] = field(default_factory=set)
    arrival_count: int = 0
    duplicate_count: int = 0


class DebouncedBatchAggregator:
    """150ms sliding-window debouncer with bounded max wait, order preservation, and dedup.

    Designed with explicit `now_ms` arguments so both deterministic pure-Python unit tests
    and live `QTimer`-driven `QLocalServer` run the exact same state machine.
    """

    def __init__(
        self,
        *,
        window_ms: float = DEFAULT_BATCH_WINDOW_MS,
        max_wait_ms: float = DEFAULT_BATCH_MAX_WAIT_MS,
        case_insensitive_dedup: bool = False,
    ) -> None:
        if window_ms <= 0:
            raise ValueError("window_ms must be > 0")
        if max_wait_ms < window_ms:
            raise ValueError("max_wait_ms must be >= window_ms")
        self._window_ms = float(window_ms)
        self._max_wait_ms = float(max_wait_ms)
        self._case_insensitive = case_insensitive_dedup
        self._pending: dict[str, _PendingBatch] = {}
        self._next_batch_id = 1

    @property
    def window_ms(self) -> float:
        return self._window_ms

    @property
    def max_wait_ms(self) -> float:
        return self._max_wait_ms

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    def _dedup_key(self, raw_path: str) -> str:
        cleaned = raw_path.strip()
        return cleaned.casefold() if self._case_insensitive else cleaned

    def _deadline_ms(self, batch: _PendingBatch) -> float:
        return min(batch.last_arrival_ms + self._window_ms, batch.first_arrival_ms + self._max_wait_ms)

    def _emit_batch(self, tool_id: str, flushed_at_ms: float) -> BatchTask:
        pending = self._pending.pop(tool_id)
        task = BatchTask(
            batch_id=self._next_batch_id,
            tool_id=pending.tool_id,
            paths=tuple(pending.paths),
            arrival_count=pending.arrival_count,
            duplicate_count=pending.duplicate_count,
            first_arrival_ms=pending.first_arrival_ms,
            last_arrival_ms=pending.last_arrival_ms,
            flushed_at_ms=flushed_at_ms,
        )
        self._next_batch_id += 1
        return task

    def poll_flush(self, now_ms: float) -> list[BatchTask]:
        """Flush all pending batches whose debounce or max-wait deadline has elapsed."""
        ready_tools = [tool_id for tool_id, batch in self._pending.items() if now_ms >= self._deadline_ms(batch) - 1e-9]
        ready_tools.sort(key=lambda tid: (self._deadline_ms(self._pending[tid]), tid))
        return [self._emit_batch(tid, now_ms) for tid in ready_tools]

    def add(
        self,
        paths: Sequence[str],
        *,
        tool_id: str = "media_forge",
        now_ms: float,
    ) -> list[BatchTask]:
        """Ingest one or more paths at `now_ms`, returning any batches flushed prior to ingest."""
        flushed = self.poll_flush(now_ms)
        cleaned_paths = [p.strip() for p in paths if isinstance(p, str) and p.strip()]
        if not cleaned_paths:
            return flushed

        pending = self._pending.get(tool_id)
        if pending is None:
            pending = _PendingBatch(
                tool_id=tool_id,
                first_arrival_ms=now_ms,
                last_arrival_ms=now_ms,
            )
            self._pending[tool_id] = pending
        else:
            pending.last_arrival_ms = now_ms

        for path_str in cleaned_paths:
            pending.arrival_count += 1
            key = self._dedup_key(path_str)
            if key in pending.seen_keys:
                pending.duplicate_count += 1
                continue
            pending.seen_keys.add(key)
            pending.paths.append(path_str)

        return flushed

    def flush_all(self, now_ms: float) -> list[BatchTask]:
        """Force-flush all remaining pending batches (e.g. on orderly shutdown)."""
        ordered_tools = sorted(self._pending.keys(), key=lambda tid: (self._pending[tid].first_arrival_ms, tid))
        return [self._emit_batch(tid, now_ms) for tid in ordered_tools]

    def next_delay_ms(self, now_ms: float) -> float | None:
        """Return milliseconds until the earliest pending batch expires, or None if idle."""
        if not self._pending:
            return None
        earliest = min(self._deadline_ms(batch) for batch in self._pending.values())
        return max(0.0, earliest - now_ms)


# ---------------------------------------------------------------------------
# Win32 helpers (ctypes only; safe no-op on non-Windows)
# ---------------------------------------------------------------------------


def is_process_elevated() -> bool:
    """Return True if the current process runs with Administrator privileges on Windows."""
    if sys.platform != "win32":
        return False
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        is_admin = shell32.IsUserAnAdmin
        is_admin.argtypes = []
        is_admin.restype = ctypes.c_int
        return bool(is_admin())
    except OSError:
        return False


def call_allow_set_foreground_window(primary_pid: int) -> dict[str, Any]:
    """Invoke Win32 `user32.AllowSetForegroundWindow(primary_pid)` and report exact result."""
    if sys.platform != "win32":
        return {
            "platform": sys.platform,
            "api_available": False,
            "ok": False,
            "last_error": None,
            "detail": "Win32 AllowSetForegroundWindow is Windows-only",
        }
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    func = user32.AllowSetForegroundWindow
    func.argtypes = [ctypes.c_uint32]
    func.restype = ctypes.c_int
    ctypes.set_last_error(0)
    ret = int(func(int(primary_pid)))
    last_error = int(ctypes.get_last_error())
    return {
        "platform": sys.platform,
        "api_available": True,
        "ok": bool(ret != 0),
        "return_value": ret,
        "last_error": last_error,
    }


def _atomic_touch(path: Path, text: str = "ok\n") -> None:
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def _wait_for_file(path: Path, *, timeout_sec: float) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if path.is_file():
            return True
        time.sleep(0.005)
    return path.is_file()


def _quiet_child_env() -> dict[str, str]:
    env = dict(os.environ)
    env["WIELD_QUIET"] = "1"
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


# ---------------------------------------------------------------------------
# Verification A: Multi-process SQLite WAL split-DB concurrency stress test
# ---------------------------------------------------------------------------


def _run_wal_worker_cli(args: argparse.Namespace) -> int:
    actor: str = args.actor
    gateway_db = Path(args.gateway_db)
    workspace_db = Path(args.workspace_db)
    ready_file = Path(args.ready_file)
    go_file = Path(args.go_file)
    result_file = Path(args.result_file)
    gw_writes: int = args.gw_writes
    gw_reads: int = args.gw_reads
    ws_writes: int = args.ws_writes
    ws_reads: int = args.ws_reads
    session_id: str = args.session_id

    gw_conn = open_wal_connection(gateway_db)
    ws_conn = open_wal_connection(workspace_db)

    busy_errors = 0
    other_errors: list[str] = []
    write_latencies_ms: list[float] = []
    read_latencies_ms: list[float] = []
    gw_writes_done = 0
    ws_writes_done = 0
    gw_reads_done = 0
    ws_reads_done = 0

    try:
        # Build interleaved operation plan so writes and reads heavily overlap across processes.
        ops: list[tuple[str, int]] = []
        max_rounds = max(gw_writes, ws_writes, gw_reads, ws_reads)
        for i in range(max_rounds):
            if i < gw_writes:
                ops.append(("gw_write", i))
            if i < ws_writes:
                ops.append(("ws_write", i))
            if i < gw_reads:
                ops.append(("gw_read", i))
            if i < ws_reads:
                ops.append(("ws_read", i))

        _atomic_touch(ready_file, f"{actor}:{os.getpid()}\n")
        if not _wait_for_file(go_file, timeout_sec=30.0):
            other_errors.append("timed out waiting for WAL start barrier")
        else:
            t_start = time.perf_counter()
            for op_kind, seq in ops:
                t0 = time.perf_counter()
                try:
                    if op_kind == "gw_write":
                        tokens = 10 + (seq % 50)
                        with immediate_write_transaction(gw_conn) as cur:
                            now_ns = time.monotonic_ns()
                            cur.execute(
                                """
                                INSERT INTO usage_events (slot_id, actor, tokens, created_ns)
                                VALUES (?, ?, ?, ?)
                                """,
                                ("slot:chat-default", actor, tokens, now_ns),
                            )
                            cur.execute(
                                """
                                UPDATE slots
                                SET total_tokens = total_tokens + ?, updated_ns = ?
                                WHERE slot_id = ?
                                """,
                                (tokens, now_ns, "slot:chat-default"),
                            )
                        gw_writes_done += 1
                        write_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                    elif op_kind == "ws_write":
                        with immediate_write_transaction(ws_conn) as cur:
                            now_ns = time.monotonic_ns()
                            cur.execute(
                                """
                                INSERT INTO messages (session_id, actor, seq, payload, created_ns)
                                VALUES (?, ?, ?, ?, ?)
                                """,
                                (session_id, actor, seq, f"{actor}-payload-{seq:04d}", now_ns),
                            )
                            cur.execute(
                                """
                                UPDATE sessions
                                SET msg_count = msg_count + 1, updated_ns = ?
                                WHERE session_id = ?
                                """,
                                (now_ns, session_id),
                            )
                        ws_writes_done += 1
                        write_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                    elif op_kind == "gw_read":
                        row = gw_conn.execute("SELECT COUNT(*), COALESCE(SUM(tokens), 0) FROM usage_events").fetchone()
                        if row is None or int(row[0]) < 0:
                            other_errors.append("invalid gateway read result")
                        gw_reads_done += 1
                        read_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                    elif op_kind == "ws_read":
                        row = ws_conn.execute("SELECT COUNT(*), COALESCE(MAX(id), 0) FROM messages").fetchone()
                        if row is None or int(row[0]) < 0:
                            other_errors.append("invalid workspace read result")
                        ws_reads_done += 1
                        read_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                except sqlite3.Error as exc:
                    if is_sqlite_busy_error(exc):
                        busy_errors += 1
                    else:
                        other_errors.append(f"{op_kind}#{seq}: {type(exc).__name__}: {exc}")
            elapsed_ms = (time.perf_counter() - t_start) * 1000.0
    finally:
        gw_conn.close()
        ws_conn.close()

    payload = {
        "actor": actor,
        "pid": os.getpid(),
        "elapsed_ms": round(elapsed_ms if "elapsed_ms" in locals() else 0.0, 3),
        "gw_writes_done": gw_writes_done,
        "ws_writes_done": ws_writes_done,
        "gw_reads_done": gw_reads_done,
        "ws_reads_done": ws_reads_done,
        "sqlite_busy_count": busy_errors,
        "other_errors": other_errors,
        "write_latencies_ms": [round(x, 3) for x in write_latencies_ms],
        "read_latencies_ms": [round(x, 3) for x in read_latencies_ms],
    }
    _atomic_touch(result_file, json.dumps(payload, ensure_ascii=False) + "\n")
    return 0 if (busy_errors == 0 and not other_errors) else 1


def run_verification_a_wal() -> dict[str, Any]:
    """Run Verification A: multi-process WAL split-DB concurrency stress test (>=1000 tx)."""
    script_path = Path(__file__).resolve()
    worker_specs = (
        {
            "actor": "L1-gateway",
            "session_id": "session-main",
            "gw_writes": 300,
            "ws_writes": 0,
            "gw_reads": 0,
            "ws_reads": 100,
        },
        {
            "actor": "L0-core",
            "session_id": "session-main",
            "gw_writes": 0,
            "ws_writes": 300,
            "gw_reads": 100,
            "ws_reads": 0,
        },
        {
            "actor": "L2-media",
            "session_id": "session-media",
            "gw_writes": 0,
            "ws_writes": 100,
            "gw_reads": 100,
            "ws_reads": 100,
        },
        {
            "actor": "L2-subtitle",
            "session_id": "session-subtitle",
            "gw_writes": 0,
            "ws_writes": 100,
            "gw_reads": 100,
            "ws_reads": 100,
        },
    )
    expected_gw_writes = sum(int(spec["gw_writes"]) for spec in worker_specs)
    expected_ws_writes = sum(int(spec["ws_writes"]) for spec in worker_specs)
    expected_gw_reads = sum(int(spec["gw_reads"]) for spec in worker_specs)
    expected_ws_reads = sum(int(spec["ws_reads"]) for spec in worker_specs)
    expected_total_tx = expected_gw_writes + expected_ws_writes + expected_gw_reads + expected_ws_reads
    expected_gw_token_sum = sum(10 + (seq % 50) for seq in range(expected_gw_writes))

    with tempfile.TemporaryDirectory(prefix="wield-poc5-wal-") as tmp_str:
        tmp_dir = Path(tmp_str)
        gateway_db = tmp_dir / "gateway.db"
        workspace_db = tmp_dir / "workspace.db"
        ready_dir = tmp_dir / "ready"
        result_dir = tmp_dir / "results"
        ready_dir.mkdir()
        result_dir.mkdir()
        go_file = tmp_dir / "go.flag"

        gw_pragmas = init_gateway_db(gateway_db)
        ws_pragmas = init_workspace_db(workspace_db)

        procs: list[tuple[str, subprocess.Popen[str], Path]] = []
        env = _quiet_child_env()
        for spec in worker_specs:
            actor = str(spec["actor"])
            ready_file = ready_dir / f"{actor}.ready"
            result_file = result_dir / f"{actor}.json"
            cmd = [
                sys.executable,
                "-B",
                str(script_path),
                "--role",
                "wal-worker",
                "--actor",
                actor,
                "--session-id",
                str(spec["session_id"]),
                "--gateway-db",
                str(gateway_db),
                "--workspace-db",
                str(workspace_db),
                "--ready-file",
                str(ready_file),
                "--go-file",
                str(go_file),
                "--result-file",
                str(result_file),
                "--gw-writes",
                str(spec["gw_writes"]),
                "--ws-writes",
                str(spec["ws_writes"]),
                "--gw-reads",
                str(spec["gw_reads"]),
                "--ws-reads",
                str(spec["ws_reads"]),
            ]
            proc = subprocess.Popen(
                cmd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=SUBPROCESS_CREATIONFLAGS,
            )
            procs.append((actor, proc, result_file))

        # Wait until all 4 worker processes have opened WAL connections and reached the barrier.
        ready_deadline = time.monotonic() + 25.0
        while time.monotonic() < ready_deadline:
            if len(list(ready_dir.glob("*.ready"))) == len(procs):
                break
            if any(p.poll() is not None for _, p, _ in procs):
                break
            time.sleep(0.01)

        t_wall_start = time.perf_counter()
        _atomic_touch(go_file, "go\n")

        worker_reports: list[dict[str, Any]] = []
        proc_errors: list[str] = []
        for actor, proc, result_file in procs:
            try:
                _stdout, stderr = proc.communicate(timeout=60.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                proc_errors.append(f"{actor}: timed out")
                continue
            if proc.returncode != 0:
                proc_errors.append(f"{actor}: exit={proc.returncode} stderr={stderr.strip()[:200]}")
            if result_file.is_file():
                worker_reports.append(json.loads(result_file.read_text(encoding="utf-8")))
            else:
                proc_errors.append(f"{actor}: missing result report")
        total_wall_ms = (time.perf_counter() - t_wall_start) * 1000.0

        # Post-run integrity check and clean WAL TRUNCATE checkpoint.
        gw_check_conn = open_wal_connection(gateway_db)
        ws_check_conn = open_wal_connection(workspace_db)
        try:
            gw_integrity = str(gw_check_conn.execute("PRAGMA integrity_check").fetchone()[0])
            ws_integrity = str(ws_check_conn.execute("PRAGMA integrity_check").fetchone()[0])
            gw_event_count = int(gw_check_conn.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0])
            gw_event_sum = int(gw_check_conn.execute("SELECT COALESCE(SUM(tokens), 0) FROM usage_events").fetchone()[0])
            gw_slot_total = int(
                gw_check_conn.execute(
                    "SELECT total_tokens FROM slots WHERE slot_id = ?", ("slot:chat-default",)
                ).fetchone()[0]
            )
            ws_msg_count = int(ws_check_conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
            ws_actor_counts = {
                str(row[0]): int(row[1])
                for row in ws_check_conn.execute("SELECT actor, COUNT(*) FROM messages GROUP BY actor").fetchall()
            }
            ws_session_total = int(
                ws_check_conn.execute("SELECT COALESCE(SUM(msg_count), 0) FROM sessions").fetchone()[0]
            )
            gw_ckpt = tuple(int(x) for x in gw_check_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone())
            ws_ckpt = tuple(int(x) for x in ws_check_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone())
        finally:
            gw_check_conn.close()
            ws_check_conn.close()

    all_writes_ms = [lat for rep in worker_reports for lat in rep["write_latencies_ms"]]
    all_reads_ms = [lat for rep in worker_reports for lat in rep["read_latencies_ms"]]
    all_tx_ms = all_writes_ms + all_reads_ms
    sqlite_busy_total = sum(int(rep["sqlite_busy_count"]) for rep in worker_reports)
    worker_other_errors = [err for rep in worker_reports for err in rep["other_errors"]]
    actual_total_tx = sum(
        int(rep["gw_writes_done"]) + int(rep["ws_writes_done"]) + int(rep["gw_reads_done"]) + int(rep["ws_reads_done"])
        for rep in worker_reports
    )

    integrity_ok = (
        gw_pragmas["journal_mode"] == "wal"
        and ws_pragmas["journal_mode"] == "wal"
        and gw_pragmas["foreign_keys"] == 1
        and ws_pragmas["foreign_keys"] == 1
        and gw_pragmas["busy_timeout"] == DEFAULT_WAL_BUSY_TIMEOUT_MS
        and ws_pragmas["busy_timeout"] == DEFAULT_WAL_BUSY_TIMEOUT_MS
        and gw_integrity == "ok"
        and ws_integrity == "ok"
        and gw_event_count == expected_gw_writes
        and gw_event_sum == expected_gw_token_sum
        and gw_slot_total == expected_gw_token_sum
        and ws_msg_count == expected_ws_writes
        and ws_session_total == expected_ws_writes
        and ws_actor_counts == {"L0-core": 300, "L2-media": 100, "L2-subtitle": 100}
        and gw_ckpt[0] == 0
        and ws_ckpt[0] == 0
    )

    passed = (
        actual_total_tx == expected_total_tx
        and actual_total_tx >= 1000
        and sqlite_busy_total == 0
        and not worker_other_errors
        and not proc_errors
        and integrity_ok
    )

    return {
        "name": "verification_a_sqlite_wal_multiprocess",
        "status": "passed" if passed else "failed",
        "process_count": len(worker_specs),
        "total_transactions": actual_total_tx,
        "expected_transactions": expected_total_tx,
        "write_transactions": len(all_writes_ms),
        "read_transactions": len(all_reads_ms),
        "sqlite_busy_count": sqlite_busy_total,
        "other_error_count": len(worker_other_errors) + len(proc_errors),
        "other_errors": [*worker_other_errors, *proc_errors],
        "wall_elapsed_ms": round(total_wall_ms, 3),
        "throughput_tx_per_sec": round(actual_total_tx / max(total_wall_ms / 1000.0, 1e-6), 1),
        "latency_all": summarize_latencies(all_tx_ms),
        "latency_writes": summarize_latencies(all_writes_ms),
        "latency_reads": summarize_latencies(all_reads_ms),
        "pragmas": {"gateway_db": gw_pragmas, "workspace_db": ws_pragmas},
        "integrity": {
            "ok": integrity_ok,
            "gateway_integrity_check": gw_integrity,
            "workspace_integrity_check": ws_integrity,
            "gateway_events": gw_event_count,
            "gateway_token_sum": gw_event_sum,
            "gateway_slot_total_tokens": gw_slot_total,
            "workspace_messages": ws_msg_count,
            "workspace_session_msg_count_sum": ws_session_total,
            "workspace_actor_counts": ws_actor_counts,
            "gateway_wal_checkpoint_truncate": list(gw_ckpt),
            "workspace_wal_checkpoint_truncate": list(ws_ckpt),
        },
        "actors": [
            {
                "actor": rep["actor"],
                "elapsed_ms": rep["elapsed_ms"],
                "gw_writes": rep["gw_writes_done"],
                "ws_writes": rep["ws_writes_done"],
                "gw_reads": rep["gw_reads_done"],
                "ws_reads": rep["ws_reads_done"],
                "sqlite_busy_count": rep["sqlite_busy_count"],
            }
            for rep in sorted(worker_reports, key=lambda r: str(r["actor"]))
        ],
    }


# ---------------------------------------------------------------------------
# Qt IPC client & server helpers (PySide6-Essentials imported lazily!)
# ---------------------------------------------------------------------------


def _ensure_qt_core_app() -> Any:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QCoreApplication

    app = QCoreApplication.instance()
    if app is None:
        app = QCoreApplication([])
    return app


def _send_ndjson_via_qlocalsocket(
    pipe_name: str,
    raw_frames: Sequence[bytes],
    *,
    connect_timeout_ms: int = 1000,
    io_timeout_ms: int = 3000,
    max_connect_attempts: int = 12,
) -> dict[str, Any]:
    """Connect to `QLocalServer` via `QLocalSocket` with bounded retry on burst pipe contention."""
    _ensure_qt_core_app()
    from PySide6.QtNetwork import QLocalSocket

    socket = QLocalSocket()
    connected = False
    retries = 0
    last_error_text = ""

    t_connect_start = time.perf_counter()
    for attempt in range(max_connect_attempts):
        socket.abort()
        socket.connectToServer(pipe_name)
        if socket.waitForConnected(connect_timeout_ms):
            connected = True
            break
        last_error_text = socket.errorString()
        retries += 1
        # Short bounded jittered backoff handles transient ERROR_PIPE_BUSY under 50-way burst.
        if attempt + 1 < max_connect_attempts:
            time.sleep(0.004 + (attempt % 4) * 0.003)
    connect_ms = (time.perf_counter() - t_connect_start) * 1000.0

    if not connected:
        return {
            "connected": False,
            "retries": retries,
            "connect_ms": round(connect_ms, 3),
            "error": last_error_text or "failed to connect to QLocalServer",
            "responses": [],
        }

    responses: list[dict[str, Any]] = []
    line_buf = NdjsonLineBuffer()
    try:
        for raw_frame in raw_frames:
            written = socket.write(raw_frame)
            if written == -1 or not socket.waitForBytesWritten(io_timeout_ms):
                return {
                    "connected": True,
                    "retries": retries,
                    "connect_ms": round(connect_ms, 3),
                    "error": f"write failed: {socket.errorString()}",
                    "responses": responses,
                }
            deadline = time.monotonic() + (io_timeout_ms / 1000.0)
            got_reply = False
            while time.monotonic() < deadline:
                if socket.bytesAvailable() > 0 or socket.waitForReadyRead(100):
                    chunk = bytes(socket.readAll().data())
                    for line in line_buf.feed(chunk):
                        responses.append(decode_ndjson_frame(line))
                        got_reply = True
                        break
                    if got_reply:
                        break
                elif socket.state() != QLocalSocket.LocalSocketState.ConnectedState:
                    break
            if not got_reply:
                return {
                    "connected": True,
                    "retries": retries,
                    "connect_ms": round(connect_ms, 3),
                    "error": f"timed out waiting for server NDJSON reply ({socket.errorString()})",
                    "responses": responses,
                }
    finally:
        socket.disconnectFromServer()
        if socket.state() != QLocalSocket.LocalSocketState.UnconnectedState:
            socket.waitForDisconnected(200)
        socket.close()

    return {
        "connected": True,
        "retries": retries,
        "connect_ms": round(connect_ms, 3),
        "error": "",
        "responses": responses,
    }


def _run_ipc_client_cli(args: argparse.Namespace) -> int:
    _ensure_qt_core_app()
    pipe_name: str = args.pipe
    mode: str = args.mode
    result_file = Path(args.result_file) if args.result_file else None
    ready_file = Path(args.ready_file) if args.ready_file else None
    go_file = Path(args.go_file) if args.go_file else None

    if ready_file is not None:
        _atomic_touch(ready_file, f"{os.getpid()}\n")
    if go_file is not None:
        if not _wait_for_file(go_file, timeout_sec=30.0):
            report = {"ok": False, "error": "timed out waiting for IPC start barrier", "pid": os.getpid()}
            if result_file is not None:
                _atomic_touch(result_file, json.dumps(report, ensure_ascii=False) + "\n")
            return 1

    t0 = time.perf_counter()
    if mode == "malformed":
        frames = [
            b"\x80\x04\x95\x0b\x00\x00\x00\x00\x00\x00\x00\x8c\x07pickle!\x94.\n",
            b"[1,2,3]\n",
        ]
    elif mode == "open-files":
        frames = [
            encode_ndjson_frame(
                {
                    "type": "open_files",
                    "request_id": args.request_id,
                    "sender_pid": os.getpid(),
                    "tool_id": args.tool_id,
                    "source": "context_menu",
                    "paths": [args.file_path],
                }
            )
        ]
    else:
        frames = [
            encode_ndjson_frame(
                {
                    "type": "activate",
                    "request_id": args.request_id,
                    "sender_pid": os.getpid(),
                    "tool_id": args.tool_id,
                }
            )
        ]

    io_result = _send_ndjson_via_qlocalsocket(pipe_name, frames)
    allow_fg_result: dict[str, Any] | None = None

    if io_result["connected"] and not io_result["error"] and mode != "malformed" and io_result["responses"]:
        primary_pid = io_result["responses"][0].get("primary_pid")
        if isinstance(primary_pid, int) and primary_pid > 0 and args.call_allow_foreground:
            allow_fg_result = call_allow_set_foreground_window(primary_pid)

    total_ms = (time.perf_counter() - t0) * 1000.0
    report = {
        "ok": bool(io_result["connected"] and not io_result["error"]),
        "mode": mode,
        "request_id": args.request_id,
        "pid": os.getpid(),
        "retries": io_result["retries"],
        "connect_ms": io_result["connect_ms"],
        "total_ms": round(total_ms, 3),
        "error": io_result["error"],
        "responses": io_result["responses"],
        "allow_set_foreground_window": allow_fg_result,
    }
    if result_file is not None:
        _atomic_touch(result_file, json.dumps(report, ensure_ascii=False) + "\n")
    return 0 if report["ok"] else 1


# ---------------------------------------------------------------------------
# Verification B: QLocalServer + UserAccessOption + NDJSON + AllowSetForegroundWindow
# ---------------------------------------------------------------------------


def run_verification_b_ipc() -> dict[str, Any]:
    """Run Verification B: QLocalServer UserAccessOption, NDJSON control plane, and Win32 API check."""
    app = _ensure_qt_core_app()
    from PySide6.QtCore import QTimer
    from PySide6.QtNetwork import QLocalServer, QLocalSocket

    script_path = Path(__file__).resolve()
    pipe_name = f"wield-poc5-ipc-{os.getpid()}-{secrets.token_hex(6)}"
    QLocalServer.removeServer(pipe_name)

    server = QLocalServer()
    server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
    server.setMaxPendingConnections(128)
    listen_ok = server.listen(pipe_name)
    active_options = server.socketOptions()
    user_access_effective = bool(active_options == QLocalServer.SocketOption.UserAccessOption)
    full_server_name = server.fullServerName()

    valid_client_count = 6
    received_valid_requests: list[dict[str, Any]] = []
    rejected_malformed_frames: list[str] = []
    socket_buffers: dict[int, NdjsonLineBuffer] = {}
    live_sockets: set[QLocalSocket] = set()

    def _handle_new_connection() -> None:
        while server.hasPendingConnections():
            sock = server.nextPendingConnection()
            if sock is None:
                break
            sock_id = id(sock)
            socket_buffers[sock_id] = NdjsonLineBuffer()
            live_sockets.add(sock)

            def _on_ready_read(current_sock: QLocalSocket = sock, sid: int = sock_id) -> None:
                buf = socket_buffers.get(sid)
                if buf is None:
                    return
                chunk = bytes(current_sock.readAll().data())
                try:
                    lines = buf.feed(chunk)
                except NdjsonFrameError as exc:
                    rejected_malformed_frames.append(str(exc))
                    reply = encode_ndjson_frame({"ok": False, "error": "invalid_frame", "detail": str(exc)})
                    current_sock.write(reply)
                    current_sock.flush()
                    return

                for line in lines:
                    try:
                        frame = decode_ndjson_frame(line)
                    except NdjsonFrameError as exc:
                        rejected_malformed_frames.append(str(exc))
                        reply = encode_ndjson_frame({"ok": False, "error": "invalid_frame", "detail": str(exc)})
                    else:
                        received_valid_requests.append(frame)
                        reply = encode_ndjson_frame(
                            {
                                "ok": True,
                                "request_id": frame.get("request_id", ""),
                                "primary_pid": os.getpid(),
                                "socket_options": "UserAccessOption" if user_access_effective else str(active_options),
                                "accepted_type": frame["type"],
                            }
                        )
                    current_sock.write(reply)
                    current_sock.flush()

            def _on_disconnected(current_sock: QLocalSocket = sock, sid: int = sock_id) -> None:
                socket_buffers.pop(sid, None)
                live_sockets.discard(current_sock)
                current_sock.deleteLater()

            sock.readyRead.connect(_on_ready_read)
            sock.disconnected.connect(_on_disconnected)

    server.newConnection.connect(_handle_new_connection)

    client_reports: list[dict[str, Any]] = []
    malformed_report: dict[str, Any] = {}
    proc_errors: list[str] = []

    with tempfile.TemporaryDirectory(prefix="wield-poc5-ipc-") as tmp_str:
        tmp_dir = Path(tmp_str)
        env = _quiet_child_env()
        procs: list[tuple[str, subprocess.Popen[str], Path]] = []

        if listen_ok:
            for idx in range(valid_client_count):
                req_id = f"ipc-b-{idx:02d}"
                res_file = tmp_dir / f"{req_id}.json"
                cmd = [
                    sys.executable,
                    "-B",
                    str(script_path),
                    "--role",
                    "ipc-client",
                    "--pipe",
                    pipe_name,
                    "--mode",
                    "activate",
                    "--request-id",
                    req_id,
                    "--tool-id",
                    "main_dock",
                    "--call-allow-foreground",
                    "--result-file",
                    str(res_file),
                ]
                proc = subprocess.Popen(
                    cmd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=SUBPROCESS_CREATIONFLAGS,
                )
                procs.append((req_id, proc, res_file))

            # Spawn one negative probe sending pickle-prefixed binary + non-object JSON.
            bad_res_file = tmp_dir / "malformed.json"
            bad_proc = subprocess.Popen(
                [
                    sys.executable,
                    "-B",
                    str(script_path),
                    "--role",
                    "ipc-client",
                    "--pipe",
                    pipe_name,
                    "--mode",
                    "malformed",
                    "--request-id",
                    "ipc-b-malformed",
                    "--result-file",
                    str(bad_res_file),
                ],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=SUBPROCESS_CREATIONFLAGS,
            )
            procs.append(("malformed", bad_proc, bad_res_file))

            deadline = time.monotonic() + 30.0
            timed_out = False

            def _poll_children() -> None:
                nonlocal timed_out
                if all(p.poll() is not None for _, p, _ in procs):
                    app.quit()
                elif time.monotonic() >= deadline:
                    timed_out = True
                    app.quit()

            poll_timer = QTimer()
            poll_timer.setInterval(15)
            poll_timer.timeout.connect(_poll_children)
            poll_timer.start()
            app.exec()
            poll_timer.stop()

            for label, proc, res_file in procs:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()
                    proc_errors.append(f"{label}: timed out")
                    continue
                _out, err = proc.communicate()
                if proc.returncode != 0:
                    proc_errors.append(f"{label}: exit={proc.returncode} stderr={err.strip()[:200]}")
                if res_file.is_file():
                    loaded = json.loads(res_file.read_text(encoding="utf-8"))
                    if label == "malformed":
                        malformed_report = loaded
                    else:
                        client_reports.append(loaded)
                else:
                    proc_errors.append(f"{label}: missing result file")
            if timed_out:
                proc_errors.append("verification_b event loop hit 30s safety timeout")

    server.close()
    QLocalServer.removeServer(pipe_name)

    primary_pid = os.getpid()
    pid_match_count = sum(
        1
        for rep in client_reports
        if rep.get("ok")
        and rep.get("responses")
        and rep["responses"][0].get("ok") is True
        and rep["responses"][0].get("primary_pid") == primary_pid
    )
    allow_fg_records = [
        rep["allow_set_foreground_window"]
        for rep in client_reports
        if isinstance(rep.get("allow_set_foreground_window"), dict)
    ]
    allow_fg_ok_count = sum(1 for rec in allow_fg_records if rec.get("ok") is True)
    allow_fg_last_errors = sorted(
        {int(rec["last_error"]) for rec in allow_fg_records if rec.get("last_error") is not None}
    )
    allow_fg_api_available = bool(allow_fg_records) and all(rec.get("api_available") for rec in allow_fg_records)

    malformed_replies = malformed_report.get("responses", [])
    malformed_ok = (
        len(malformed_replies) == 2
        and all(r.get("ok") is False and r.get("error") == "invalid_frame" for r in malformed_replies)
        and len(rejected_malformed_frames) == 2
    )

    same_privilege_passed = (
        listen_ok
        and user_access_effective
        and len(client_reports) == valid_client_count
        and pid_match_count == valid_client_count
        and len(received_valid_requests) == valid_client_count
        and malformed_ok
        and not proc_errors
        and (sys.platform != "win32" or allow_fg_api_available)
    )

    elevated = is_process_elevated()
    return {
        "name": "verification_b_qlocalserver_user_access_and_focus_api",
        "status": "passed" if same_privilege_passed else "failed",
        "listen_ok": listen_ok,
        "server_full_name": full_server_name,
        "user_access_option_effective": user_access_effective,
        "pickle_disabled": True,
        "valid_clients_expected": valid_client_count,
        "valid_clients_succeeded": pid_match_count,
        "server_received_valid_requests": len(received_valid_requests),
        "malformed_frames_rejected": len(rejected_malformed_frames),
        "malformed_rejection_passed": malformed_ok,
        "connect_latencies_ms": summarize_latencies([float(r["connect_ms"]) for r in client_reports]),
        "roundtrip_latencies_ms": summarize_latencies([float(r["total_ms"]) for r in client_reports]),
        "total_connect_retries": sum(int(r.get("retries", 0)) for r in client_reports),
        "allow_set_foreground_window": {
            "platform": sys.platform,
            "api_available": allow_fg_api_available,
            "invocations": len(allow_fg_records),
            "succeeded_count": allow_fg_ok_count,
            "observed_last_errors": allow_fg_last_errors,
            "note": (
                "Quiet CREATE_NO_WINDOW offscreen child processes may receive ERROR_ACCESS_DENIED (5) "
                "when the calling process does not hold interactive desktop foreground rights; real "
                "interactive focus transfer requires a desktop foreground session."
            ),
        },
        "current_session_elevated": elevated,
        "cross_uac_elevation_and_real_focus": {
            "status": "not-run",
            "reason": (
                "Automated probe executes inside a quiet non-elevated offscreen session and cannot "
                "auto-elevate via UAC or assert desktop taskbar focus behavior."
            ),
            "manual_repro_commands": {
                "step_1_elevated_admin_terminal": (
                    "uv run --no-project probes/poc_5_sqlite_wal_ipc.py "
                    "--role manual-server --pipe wield-poc5-uac-manual --gui"
                ),
                "step_2_standard_user_terminal": (
                    "uv run --no-project probes/poc_5_sqlite_wal_ipc.py "
                    "--role manual-client --pipe wield-poc5-uac-manual "
                    "--file synthetic/uac_probe_sample.mp4"
                ),
            },
        },
        "errors": proc_errors,
    }


# ---------------------------------------------------------------------------
# Verification C: 50 concurrent right-click triggers -> 150ms coalesced batch
# ---------------------------------------------------------------------------


def run_verification_c_batching(
    *, client_count: int = 50, window_ms: float = DEFAULT_BATCH_WINDOW_MS
) -> dict[str, Any]:
    """Run Verification C: 50 concurrent secondary processes coalesced into 1 batch within 150ms."""
    app = _ensure_qt_core_app()
    from PySide6.QtCore import QTimer
    from PySide6.QtNetwork import QLocalServer, QLocalSocket

    script_path = Path(__file__).resolve()
    pipe_name = f"wield-poc5-batch-{os.getpid()}-{secrets.token_hex(6)}"
    QLocalServer.removeServer(pipe_name)

    server = QLocalServer()
    server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
    server.setMaxPendingConnections(max(128, client_count * 2))
    listen_ok = server.listen(pipe_name)

    aggregator = DebouncedBatchAggregator(window_ms=window_ms, max_wait_ms=DEFAULT_BATCH_MAX_WAIT_MS)
    completed_batches: list[BatchTask] = []
    arrival_times_ms: list[float] = []
    server_errors: list[str] = []
    socket_buffers: dict[int, NdjsonLineBuffer] = {}
    live_sockets: set[QLocalSocket] = set()

    t_origin = time.perf_counter()

    def _now_ms() -> float:
        return (time.perf_counter() - t_origin) * 1000.0

    debounce_timer = QTimer()
    debounce_timer.setSingleShot(True)

    def _reschedule_debounce() -> None:
        delay = aggregator.next_delay_ms(_now_ms())
        if delay is None:
            debounce_timer.stop()
        else:
            debounce_timer.start(max(1, math.ceil(delay)))

    def _on_debounce_timeout() -> None:
        flushed = aggregator.poll_flush(_now_ms())
        if flushed:
            completed_batches.extend(flushed)
        _reschedule_debounce()

    debounce_timer.timeout.connect(_on_debounce_timeout)

    def _handle_new_connection() -> None:
        while server.hasPendingConnections():
            sock = server.nextPendingConnection()
            if sock is None:
                break
            sock_id = id(sock)
            socket_buffers[sock_id] = NdjsonLineBuffer()
            live_sockets.add(sock)

            def _on_ready_read(current_sock: QLocalSocket = sock, sid: int = sock_id) -> None:
                buf = socket_buffers.get(sid)
                if buf is None:
                    return
                chunk = bytes(current_sock.readAll().data())
                try:
                    lines = buf.feed(chunk)
                except NdjsonFrameError as exc:
                    server_errors.append(str(exc))
                    current_sock.write(encode_ndjson_frame({"ok": False, "error": "invalid_frame"}))
                    current_sock.flush()
                    return

                for line in lines:
                    try:
                        frame = decode_ndjson_frame(line)
                        paths = frame.get("paths")
                        if frame.get("type") != "open_files" or not isinstance(paths, list):
                            raise NdjsonFrameError("expected open_files frame with paths list")
                        tool_id = str(frame.get("tool_id") or "media_forge")
                        now_ms = _now_ms()
                        arrival_times_ms.append(now_ms)
                        early_flushed = aggregator.add(paths, tool_id=tool_id, now_ms=now_ms)
                        if early_flushed:
                            completed_batches.extend(early_flushed)
                        _reschedule_debounce()
                        reply = encode_ndjson_frame(
                            {
                                "ok": True,
                                "request_id": frame.get("request_id", ""),
                                "primary_pid": os.getpid(),
                                "accepted_count": len(paths),
                            }
                        )
                    except NdjsonFrameError as exc:
                        server_errors.append(str(exc))
                        reply = encode_ndjson_frame({"ok": False, "error": "invalid_frame", "detail": str(exc)})
                    current_sock.write(reply)
                    current_sock.flush()

            def _on_disconnected(current_sock: QLocalSocket = sock, sid: int = sock_id) -> None:
                socket_buffers.pop(sid, None)
                live_sockets.discard(current_sock)
                current_sock.deleteLater()

            sock.readyRead.connect(_on_ready_read)
            sock.disconnected.connect(_on_disconnected)

    server.newConnection.connect(_handle_new_connection)

    expected_paths = [f"synthetic/right_click_batch/clip_{idx:03d}_示例.mp4" for idx in range(client_count)]
    client_reports: list[dict[str, Any]] = []
    proc_errors: list[str] = []
    go_issued_ms: float | None = None

    with tempfile.TemporaryDirectory(prefix="wield-poc5-batch-") as tmp_str:
        tmp_dir = Path(tmp_str)
        ready_dir = tmp_dir / "ready"
        result_dir = tmp_dir / "results"
        ready_dir.mkdir()
        result_dir.mkdir()
        go_file = tmp_dir / "go.flag"
        env = _quiet_child_env()

        procs: list[tuple[str, subprocess.Popen[str], Path]] = []
        if listen_ok:
            for idx, sample_path in enumerate(expected_paths):
                req_id = f"rc-{idx:03d}"
                ready_file = ready_dir / f"{req_id}.ready"
                res_file = result_dir / f"{req_id}.json"
                cmd = [
                    sys.executable,
                    "-B",
                    str(script_path),
                    "--role",
                    "ipc-client",
                    "--pipe",
                    pipe_name,
                    "--mode",
                    "open-files",
                    "--request-id",
                    req_id,
                    "--tool-id",
                    "media_forge",
                    "--file-path",
                    sample_path,
                    "--ready-file",
                    str(ready_file),
                    "--go-file",
                    str(go_file),
                    "--result-file",
                    str(res_file),
                ]
                proc = subprocess.Popen(
                    cmd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=SUBPROCESS_CREATIONFLAGS,
                )
                procs.append((req_id, proc, res_file))

            warmup_deadline = time.monotonic() + 30.0
            hard_deadline = time.monotonic() + 60.0
            timed_out = False

            def _coordinator_tick() -> None:
                nonlocal go_issued_ms, timed_out
                if go_issued_ms is None:
                    ready_count = len(list(ready_dir.glob("*.ready")))
                    if ready_count == client_count or time.monotonic() >= warmup_deadline:
                        go_issued_ms = _now_ms()
                        _atomic_touch(go_file, "go\n")
                    return

                all_exited = all(p.poll() is not None for _, p, _ in procs)
                if all_exited and aggregator.pending_count == 0:
                    app.quit()
                elif time.monotonic() >= hard_deadline:
                    timed_out = True
                    app.quit()

            tick_timer = QTimer()
            tick_timer.setInterval(10)
            tick_timer.timeout.connect(_coordinator_tick)
            tick_timer.start()
            app.exec()
            tick_timer.stop()
            debounce_timer.stop()

            for req_id, proc, res_file in procs:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()
                    proc_errors.append(f"{req_id}: timed out")
                    continue
                _out, err = proc.communicate()
                if proc.returncode != 0:
                    proc_errors.append(f"{req_id}: exit={proc.returncode} stderr={err.strip()[:200]}")
                if res_file.is_file():
                    client_reports.append(json.loads(res_file.read_text(encoding="utf-8")))
                else:
                    proc_errors.append(f"{req_id}: missing result file")
            if timed_out:
                proc_errors.append("verification_c event loop hit 60s safety timeout")

    server.close()
    QLocalServer.removeServer(pipe_name)

    sorted_arrivals = sorted(arrival_times_ms)
    inter_gaps = [sorted_arrivals[i] - sorted_arrivals[i - 1] for i in range(1, len(sorted_arrivals))]
    arrival_span_ms = (sorted_arrivals[-1] - sorted_arrivals[0]) if len(sorted_arrivals) >= 2 else 0.0
    max_inter_gap_ms = max(inter_gaps) if inter_gaps else 0.0

    received_paths = [p for batch in completed_batches for p in batch.paths]
    expected_set = set(expected_paths)
    received_set = set(received_paths)
    missing_count = len(expected_set - received_set)
    duplicate_count = len(received_paths) - len(received_set) + sum(b.duplicate_count for b in completed_batches)
    client_success_count = sum(1 for rep in client_reports if rep.get("ok") is True)
    client_error_count = client_count - client_success_count
    total_retries = sum(int(rep.get("retries", 0)) for rep in client_reports)

    flush_delay_after_last_ms = (
        round(completed_batches[0].flushed_at_ms - completed_batches[0].last_arrival_ms, 3)
        if len(completed_batches) == 1
        else 0.0
    )

    passed = (
        listen_ok
        and len(completed_batches) == 1
        and len(completed_batches[0].paths) == client_count
        and missing_count == 0
        and duplicate_count == 0
        and client_success_count == client_count
        and client_error_count == 0
        and not server_errors
        and not proc_errors
    )

    return {
        "name": "verification_c_50_right_click_150ms_batching",
        "status": "passed" if passed else "failed",
        "client_process_count": client_count,
        "client_success_count": client_success_count,
        "client_error_count": client_error_count,
        "total_connect_retries": total_retries,
        "debounce_window_ms": window_ms,
        "batch_count": len(completed_batches),
        "unique_paths_in_batches": len(received_set),
        "missing_count": missing_count,
        "duplicate_count": duplicate_count,
        "arrival_span_ms": round(arrival_span_ms, 3),
        "max_inter_arrival_gap_ms": round(max_inter_gap_ms, 3),
        "flush_delay_after_last_ms": flush_delay_after_last_ms,
        "connect_latencies_ms": summarize_latencies([float(r["connect_ms"]) for r in client_reports]),
        "roundtrip_latencies_ms": summarize_latencies([float(r["total_ms"]) for r in client_reports]),
        "batches": [
            {
                "batch_id": b.batch_id,
                "tool_id": b.tool_id,
                "path_count": len(b.paths),
                "arrival_count": b.arrival_count,
                "duplicate_count": b.duplicate_count,
                "window_span_ms": round(b.last_arrival_ms - b.first_arrival_ms, 3),
                "flush_delay_after_last_ms": round(b.flushed_at_ms - b.last_arrival_ms, 3),
            }
            for b in completed_batches
        ],
        "errors": [*server_errors, *proc_errors],
    }


# ---------------------------------------------------------------------------
# Manual dual-privilege cross-UAC verification helpers (human-invoked only)
# ---------------------------------------------------------------------------


def _run_manual_server_cli(args: argparse.Namespace) -> int:
    """Interactive server for manual cross-UAC (Elevated L0 + Standard client) verification."""
    pipe_name: str = args.pipe
    use_gui: bool = bool(args.gui)

    if use_gui:
        os.environ.pop("QT_QPA_PLATFORM", None)
        from PySide6.QtCore import QTimer
        from PySide6.QtNetwork import QLocalServer, QLocalSocket
        from PySide6.QtWidgets import QApplication, QLabel, QWidget

        app: Any = QApplication([])
        window = QWidget()
        window.setWindowTitle(f"Wield POC-5 Manual Server (PID={os.getpid()}, Admin={is_process_elevated()})")
        window.resize(520, 140)
        label = QLabel(
            f"Listening on {pipe_name} (UserAccessOption)\n"
            f"Elevated={is_process_elevated()} | Waiting for standard-user secondary instance...",
            window,
        )
        label.move(16, 20)
        window.showMinimized()
    else:
        app = _ensure_qt_core_app()
        from PySide6.QtCore import QTimer
        from PySide6.QtNetwork import QLocalServer, QLocalSocket

        window = None
        label = None

    QLocalServer.removeServer(pipe_name)
    server = QLocalServer()
    server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
    if not server.listen(pipe_name):
        print(f"ERROR: failed to listen on {pipe_name}: {server.errorString()}", file=sys.stderr)
        return 1

    print(
        json.dumps(
            {
                "role": "manual-server",
                "pid": os.getpid(),
                "elevated": is_process_elevated(),
                "pipe_name": pipe_name,
                "full_server_name": server.fullServerName(),
                "user_access_option": bool(server.socketOptions() == QLocalServer.SocketOption.UserAccessOption),
                "gui": use_gui,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )

    buffers: dict[int, NdjsonLineBuffer] = {}

    def _on_new_conn() -> None:
        while server.hasPendingConnections():
            sock = server.nextPendingConnection()
            if sock is None:
                break
            sid = id(sock)
            buffers[sid] = NdjsonLineBuffer()

            def _on_read(current_sock: QLocalSocket = sock, key: int = sid) -> None:
                buf = buffers.get(key)
                if buf is None:
                    return
                for line in buf.feed(bytes(current_sock.readAll().data())):
                    frame = decode_ndjson_frame(line)
                    msg_type = frame.get("type")
                    if msg_type == "handoff_pid":
                        reply = encode_ndjson_frame({"ok": True, "primary_pid": os.getpid(), "stage": "pid_issued"})
                    else:
                        if window is not None:
                            window.showNormal()
                            window.raise_()
                            window.activateWindow()
                            if label is not None:
                                label.setText(
                                    f"Activated by sender_pid={frame.get('sender_pid')} paths={frame.get('paths')}"
                                )
                        active_flag = bool(window.isActiveWindow()) if window is not None else None
                        print(
                            json.dumps(
                                {
                                    "event": "received_activation",
                                    "sender_pid": frame.get("sender_pid"),
                                    "paths": frame.get("paths", []),
                                    "window_is_active": active_flag,
                                },
                                ensure_ascii=False,
                            ),
                            flush=True,
                        )
                        reply = encode_ndjson_frame(
                            {"ok": True, "primary_pid": os.getpid(), "window_is_active": active_flag}
                        )
                    current_sock.write(reply)
                    current_sock.flush()

            def _on_disc(current_sock: QLocalSocket = sock, key: int = sid) -> None:
                buffers.pop(key, None)
                current_sock.deleteLater()

            sock.readyRead.connect(_on_read)
            sock.disconnected.connect(_on_disc)

    server.newConnection.connect(_on_new_conn)

    if args.timeout_sec > 0:
        QTimer.singleShot(int(args.timeout_sec * 1000), app.quit)

    try:
        app.exec()
    finally:
        server.close()
        QLocalServer.removeServer(pipe_name)
    return 0


def _run_manual_client_cli(args: argparse.Namespace) -> int:
    """Standard-user secondary client for manual cross-UAC verification."""
    pipe_name: str = args.pipe
    step1 = _send_ndjson_via_qlocalsocket(
        pipe_name,
        [encode_ndjson_frame({"type": "handoff_pid", "sender_pid": os.getpid()})],
    )
    if not step1["connected"] or step1["error"] or not step1["responses"]:
        print(json.dumps({"ok": False, "stage": "handoff_pid", "detail": step1}, ensure_ascii=False))
        return 1

    primary_pid = int(step1["responses"][0]["primary_pid"])
    allow_res = call_allow_set_foreground_window(primary_pid)
    step2 = _send_ndjson_via_qlocalsocket(
        pipe_name,
        [
            encode_ndjson_frame(
                {
                    "type": "open_files",
                    "request_id": f"manual-{os.getpid()}",
                    "sender_pid": os.getpid(),
                    "tool_id": "main_dock",
                    "paths": [args.file],
                }
            )
        ],
    )
    output = {
        "ok": bool(step2["connected"] and not step2["error"]),
        "client_elevated": is_process_elevated(),
        "primary_pid": primary_pid,
        "allow_set_foreground_window": allow_res,
        "activation_response": step2["responses"][0] if step2["responses"] else None,
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0 if output["ok"] else 1


# ---------------------------------------------------------------------------
# Main probe orchestration & CLI
# ---------------------------------------------------------------------------


def run_all_verifications() -> dict[str, Any]:
    """Execute automated quiet POC-5 verifications A, B, and C and return JSON summary."""
    os.environ.setdefault("WIELD_QUIET", "1")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    import PySide6
    from PySide6.QtCore import qVersion

    t0 = time.perf_counter()
    ver_a = run_verification_a_wal()
    ver_b = run_verification_b_ipc()
    ver_c = run_verification_c_batching()
    total_ms = (time.perf_counter() - t0) * 1000.0

    all_passed = all(v["status"] == "passed" for v in (ver_a, ver_b, ver_c))
    return {
        "probe": "poc-5-sqlite-wal-qlocalserver",
        "issue": 8,
        "overall_status": "passed" if all_passed else "failed",
        "total_elapsed_ms": round(total_ms, 3),
        "environment": {
            "platform": sys.platform,
            "python_version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            "sqlite_version": sqlite3.sqlite_version,
            "pyside6_version": getattr(PySide6, "__version__", "unknown"),
            "qt_version": str(qVersion()),
            "qt_qpa_platform": os.environ.get("QT_QPA_PLATFORM", ""),
            "current_session_elevated": is_process_elevated(),
        },
        "verifications": {
            "a_sqlite_wal_concurrency": ver_a,
            "b_qlocalserver_user_access_and_focus": ver_b,
            "c_50_right_click_150ms_batching": ver_c,
        },
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Wield POC-5 SQLite WAL + QLocalServer IPC probe.")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON summary to stdout.")
    parser.add_argument(
        "--role",
        choices=("all", "wal-worker", "ipc-client", "manual-server", "manual-client"),
        default="all",
        help="Execution role (default: all automated verifications).",
    )
    # WAL worker arguments
    parser.add_argument("--actor", default="")
    parser.add_argument("--session-id", default="session-main")
    parser.add_argument("--gateway-db", default="")
    parser.add_argument("--workspace-db", default="")
    parser.add_argument("--gw-writes", type=int, default=0)
    parser.add_argument("--ws-writes", type=int, default=0)
    parser.add_argument("--gw-reads", type=int, default=0)
    parser.add_argument("--ws-reads", type=int, default=0)
    # IPC / manual arguments
    parser.add_argument("--pipe", default="wield-poc5-uac-manual")
    parser.add_argument("--mode", choices=("activate", "open-files", "malformed"), default="activate")
    parser.add_argument("--request-id", default="req-0")
    parser.add_argument("--tool-id", default="media_forge")
    parser.add_argument("--file-path", default="synthetic/sample.mp4")
    parser.add_argument("--file", default="synthetic/uac_probe_sample.mp4")
    parser.add_argument("--call-allow-foreground", action="store_true")
    parser.add_argument("--gui", action="store_true", help="Show real window for manual cross-UAC focus test.")
    parser.add_argument("--timeout-sec", type=float, default=120.0, help="Manual server auto-exit timeout.")
    # Coordination files
    parser.add_argument("--ready-file", default="")
    parser.add_argument("--go-file", default="")
    parser.add_argument("--result-file", default="")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.role == "wal-worker":
        return _run_wal_worker_cli(args)
    if args.role == "ipc-client":
        return _run_ipc_client_cli(args)
    if args.role == "manual-server":
        return _run_manual_server_cli(args)
    if args.role == "manual-client":
        return _run_manual_client_cli(args)

    report = run_all_verifications()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"Wield POC-5 overall_status={report['overall_status']} ({report['total_elapsed_ms']:.1f} ms)")
        for key, section in report["verifications"].items():
            print(f"  [{section['status'].upper():7s}] {key}")
    return 0 if report["overall_status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
