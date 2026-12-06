"""Pure-Python quiet unit tests for POC-5 SQLite WAL concurrency, NDJSON codec, and 150ms batching.

Zero Qt / zero network dependencies so these tests run deterministically on both `ubuntu-24.04` CI
and Windows `--quick` gates while directly exercising the pure-Python core inside
`probes/poc_5_sqlite_wal_ipc.py`.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import importlib.util
from pathlib import Path
import sqlite3
import sys
import threading
import time
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PROBE_PATH = REPO_ROOT / "probes" / "poc_5_sqlite_wal_ipc.py"


def _load_poc5_module() -> Any:
    module_name = "_wield_poc5_probe_under_test"
    if module_name in sys.modules:
        return sys.modules[module_name]
    spec = importlib.util.spec_from_file_location(module_name, PROBE_PATH)
    assert spec is not None and spec.loader is not None, f"Unable to load {PROBE_PATH}"
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


POC5 = _load_poc5_module()


def test_probe_module_imports_without_pyside6() -> None:
    """Importing the probe's pure-Python core must never require PySide6 at import time."""
    assert "PySide6" not in sys.modules
    assert PROBE_PATH.is_file()


def test_sqlite_wal_pragmas_and_foreign_keys_enforced(tmp_path: Path) -> None:
    gw_db = tmp_path / "gateway.db"
    ws_db = tmp_path / "workspace.db"

    gw_pragmas = POC5.init_gateway_db(gw_db)
    ws_pragmas = POC5.init_workspace_db(ws_db)

    for pragmas in (gw_pragmas, ws_pragmas):
        assert pragmas["journal_mode"] == "wal"
        assert pragmas["synchronous"] == 1  # NORMAL
        assert pragmas["busy_timeout"] == 5000
        assert pragmas["foreign_keys"] == 1
        assert pragmas["temp_store"] == 2  # MEMORY

    # Verify foreign_keys=ON rejects dangling slot_id references cleanly and rolls back.
    conn = POC5.open_wal_connection(gw_db)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            with POC5.immediate_write_transaction(conn) as cur:
                cur.execute(
                    "INSERT INTO usage_events (slot_id, actor, tokens, created_ns) VALUES (?, ?, ?, ?)",
                    ("slot:nonexistent", "L1-gateway", 42, time.monotonic_ns()),
                )
        assert not conn.in_transaction
        count = int(conn.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0])
        assert count == 0
    finally:
        conn.close()


def test_sqlite_wal_begin_immediate_multithread_multiconnection_zero_busy(tmp_path: Path) -> None:
    """Multiple connections concurrently writing with BEGIN IMMEDIATE + reading must hit 0 SQLITE_BUSY."""
    gw_db = tmp_path / "gateway.db"
    ws_db = tmp_path / "workspace.db"
    POC5.init_gateway_db(gw_db)
    POC5.init_workspace_db(ws_db)

    barrier = threading.Barrier(6)
    busy_count = 0
    busy_lock = threading.Lock()
    unexpected_errors: list[str] = []

    def _writer(db_path: Path, table: str, actor: str, count: int) -> int:
        nonlocal busy_count
        conn = POC5.open_wal_connection(db_path, busy_timeout_ms=5000)
        done = 0
        try:
            barrier.wait(timeout=10.0)
            for seq in range(count):
                try:
                    with POC5.immediate_write_transaction(conn) as cur:
                        now_ns = time.monotonic_ns()
                        if table == "usage_events":
                            cur.execute(
                                "INSERT INTO usage_events (slot_id, actor, tokens, created_ns) VALUES (?, ?, ?, ?)",
                                ("slot:chat-default", actor, 5, now_ns),
                            )
                            cur.execute(
                                "UPDATE slots SET total_tokens = total_tokens + 5, updated_ns = ? WHERE slot_id = ?",
                                (now_ns, "slot:chat-default"),
                            )
                        else:
                            cur.execute(
                                """
                                INSERT INTO messages (session_id, actor, seq, payload, created_ns)
                                VALUES (?, ?, ?, ?, ?)
                                """,
                                ("session-main", actor, seq, f"{actor}-{seq}", now_ns),
                            )
                            cur.execute(
                                "UPDATE sessions SET msg_count = msg_count + 1, updated_ns = ? WHERE session_id = ?",
                                (now_ns, "session-main"),
                            )
                    done += 1
                except sqlite3.Error as exc:
                    if POC5.is_sqlite_busy_error(exc):
                        with busy_lock:
                            busy_count += 1
                    else:
                        unexpected_errors.append(f"{actor}: {exc}")
        finally:
            conn.close()
        return done

    def _reader(db_path: Path, query: str, count: int) -> int:
        nonlocal busy_count
        conn = POC5.open_wal_connection(db_path, busy_timeout_ms=5000)
        done = 0
        try:
            barrier.wait(timeout=10.0)
            for _ in range(count):
                try:
                    row = conn.execute(query).fetchone()
                    assert row is not None and int(row[0]) >= 0
                    done += 1
                except sqlite3.Error as exc:
                    if POC5.is_sqlite_busy_error(exc):
                        with busy_lock:
                            busy_count += 1
                    else:
                        unexpected_errors.append(f"reader: {exc}")
        finally:
            conn.close()
        return done

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [
            pool.submit(_writer, gw_db, "usage_events", "L1-gateway", 120),
            pool.submit(_writer, ws_db, "messages", "L0-core", 120),
            pool.submit(_writer, ws_db, "messages", "L2-media", 100),
            pool.submit(_writer, ws_db, "messages", "L2-subtitle", 100),
            pool.submit(_reader, gw_db, "SELECT COUNT(*) FROM usage_events", 120),
            pool.submit(_reader, ws_db, "SELECT COUNT(*) FROM messages", 120),
        ]
        completed = [f.result(timeout=30.0) for f in futures]

    assert completed == [120, 120, 100, 100, 120, 120]
    assert busy_count == 0
    assert unexpected_errors == []

    gw_check = POC5.open_wal_connection(gw_db)
    ws_check = POC5.open_wal_connection(ws_db)
    try:
        assert gw_check.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert ws_check.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert int(gw_check.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0]) == 120
        assert (
            int(gw_check.execute("SELECT total_tokens FROM slots WHERE slot_id = 'slot:chat-default'").fetchone()[0])
            == 600
        )
        assert int(ws_check.execute("SELECT COUNT(*) FROM messages").fetchone()[0]) == 320
        assert (
            int(ws_check.execute("SELECT msg_count FROM sessions WHERE session_id = 'session-main'").fetchone()[0])
            == 320
        )
        assert gw_check.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        assert ws_check.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    finally:
        gw_check.close()
        ws_check.close()


def test_ndjson_frame_codec_and_malformed_frame_defense() -> None:
    req = {
        "type": "open_files",
        "request_id": "req-01",
        "sender_pid": 4242,
        "tool_id": "media_forge",
        "paths": ["synthetic/中文目录/sample 01.mp4"],
    }
    encoded = POC5.encode_ndjson_frame(req)
    assert encoded.endswith(b"\n")
    assert b"\r" not in encoded
    decoded = POC5.decode_ndjson_frame(encoded)
    assert decoded == req

    reply = {"ok": True, "primary_pid": 9999, "socket_options": "UserAccessOption"}
    assert POC5.decode_ndjson_frame(POC5.encode_ndjson_frame(reply)) == reply

    # Streaming buffer handles split UTF-8 chunks + coalesced frames + CRLF normalization.
    line_buf = POC5.NdjsonLineBuffer()
    combined = encoded + POC5.encode_ndjson_frame(reply).replace(b"\n", b"\r\n")
    first_half, second_half = combined[:15], combined[15:]
    assert line_buf.feed(first_half) == []
    lines = line_buf.feed(second_half)
    assert len(lines) == 2
    assert POC5.decode_ndjson_frame(lines[0]) == req
    assert POC5.decode_ndjson_frame(lines[1]) == reply
    assert line_buf.buffered_bytes == 0

    # Defense against pickle binary payloads, NUL bytes, non-object JSON, missing required fields, and oversize frames.
    bad_inputs: list[bytes] = [
        b"\x80\x04\x95\x08\x00\x00\x00\x00\x00\x00\x00\x8c\x04evil\x94.",  # pickle protocol 4 binary
        b"",
        b"   ",
        b"[1, 2, 3]",
        b'"just a string"',
        b'{"hello": "world"}',  # missing both 'type' and 'ok'
        b'{"type": ""}',
        b'{"ok": "yes"}',
        b'{"type": "ping"}\x00',
        b"{not valid json",
    ]
    for raw in bad_inputs:
        with pytest.raises(POC5.NdjsonFrameError):
            POC5.decode_ndjson_frame(raw)

    # Oversize frame defense on encode, decode, and streaming buffer.
    with pytest.raises(POC5.NdjsonFrameError):
        POC5.encode_ndjson_frame({"type": "open_files", "payload": "x" * 2048}, max_bytes=256)
    with pytest.raises(POC5.NdjsonFrameError):
        POC5.decode_ndjson_frame(b'{"type":"ping","p":"' + b"a" * 300 + b'"}', max_bytes=128)
    capped_buf = POC5.NdjsonLineBuffer(max_line_bytes=64)
    with pytest.raises(POC5.NdjsonFrameError):
        capped_buf.feed(b"a" * 65)
    assert capped_buf.buffered_bytes == 0


def test_debounced_batch_aggregator_coalesces_50_inputs_into_single_batch() -> None:
    agg = POC5.DebouncedBatchAggregator(window_ms=150.0, max_wait_ms=2000.0)
    expected_paths = [f"synthetic/right_click/file_{i:02d}.mp4" for i in range(50)]

    # 50 items arrive 2ms apart (total span = 98ms, every inter-arrival gap < 150ms).
    for idx, path in enumerate(expected_paths):
        emitted = agg.add([path], tool_id="media_forge", now_ms=idx * 2.0)
        assert emitted == []

    assert agg.pending_count == 1
    # At 149ms after last arrival (98 + 149 = 247ms), batch must NOT flush yet.
    assert agg.poll_flush(247.0) == []
    assert agg.next_delay_ms(247.0) == pytest.approx(1.0)

    # At exactly 150ms after last arrival (98 + 150 = 248ms), emits exactly 1 batch of all 50 paths.
    batches = agg.poll_flush(248.0)
    assert len(batches) == 1
    batch = batches[0]
    assert batch.batch_id == 1
    assert batch.tool_id == "media_forge"
    assert batch.paths == tuple(expected_paths)
    assert batch.arrival_count == 50
    assert batch.duplicate_count == 0
    assert batch.first_arrival_ms == 0.0
    assert batch.last_arrival_ms == 98.0
    assert batch.flushed_at_ms == 248.0
    assert agg.pending_count == 0
    assert agg.next_delay_ms(248.0) is None


def test_debounced_batch_aggregator_splits_on_timeout_dedups_and_respects_max_wait() -> None:
    agg = POC5.DebouncedBatchAggregator(window_ms=150.0, max_wait_ms=500.0, case_insensitive_dedup=True)

    # First burst with duplicates and whitespace; preserves first-seen order.
    assert agg.add([" synthetic/A.mp4 ", "synthetic/b.mp4"], tool_id="media_forge", now_ms=10.0) == []
    assert agg.add(["synthetic/a.mp4", "synthetic/c.mp4", ""], tool_id="media_forge", now_ms=60.0) == []
    # Separate tool_id does not mix into media_forge batch.
    assert agg.add(["synthetic/doc_1.pdf"], tool_id="batch_ocr", now_ms=80.0) == []

    # At 215ms (60 + 150 = 210ms elapsed for media_forge; 80 + 150 = 230ms not yet elapsed for batch_ocr).
    flushed_on_new_arrival = agg.add(["synthetic/d.mp4"], tool_id="media_forge", now_ms=215.0)
    assert len(flushed_on_new_arrival) == 1
    b1 = flushed_on_new_arrival[0]
    assert b1.tool_id == "media_forge"
    assert b1.paths == ("synthetic/A.mp4", "synthetic/b.mp4", "synthetic/c.mp4")
    assert b1.arrival_count == 4
    assert b1.duplicate_count == 1

    # At 230ms, batch_ocr flushes while media_forge's second batch (last arrival 215ms) stays pending.
    b2_list = agg.poll_flush(230.0)
    assert len(b2_list) == 1
    assert b2_list[0].tool_id == "batch_ocr"
    assert b2_list[0].paths == ("synthetic/doc_1.pdf",)

    # Sustained arrivals every 100ms keep pushing the debounce window,
    # but max_wait_ms=500ms forces flush at 215 + 500 = 715ms.
    for step in range(1, 5):
        t = 215.0 + step * 100.0  # 315, 415, 515, 615
        assert agg.add([f"synthetic/stream_{step}.mp4"], tool_id="media_forge", now_ms=t) == []

    assert agg.poll_flush(714.0) == []
    forced = agg.poll_flush(715.0)
    assert len(forced) == 1
    assert forced[0].paths == (
        "synthetic/d.mp4",
        "synthetic/stream_1.mp4",
        "synthetic/stream_2.mp4",
        "synthetic/stream_3.mp4",
        "synthetic/stream_4.mp4",
    )
    assert agg.pending_count == 0
