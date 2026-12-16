"""Unit tests for `wield.core.chat_store.ChatStore` (SQLite WAL v4 + CJK/English FTS5)."""

from __future__ import annotations

from pathlib import Path
import sys
import threading

import pytest

from wield.core.chat_store import ChatStore
from wield.core.db import read_connection_pragmas
from wield.sdk.chat_types import ChatGenerationParams


def test_chat_store_is_pure_python_and_uses_wal_pragmas(tmp_path: Path) -> None:
    assert "PySide6" not in sys.modules
    db_path = tmp_path / "workspace.db"
    with ChatStore(db_path) as store:
        pragmas = read_connection_pragmas(store.connection)
        assert pragmas["journal_mode"] == "wal"
        assert pragmas["foreign_keys"] == 1
        assert pragmas["user_version"] == 4


def test_chat_store_session_crud_ordering_and_settings(tmp_path: Path) -> None:
    db_path = tmp_path / "workspace.db"
    with ChatStore(db_path) as store:
        s1 = store.create_session(
            "第一段对话",
            provider_id="local-ollama",
            model="qwen3:8b",
            system_prompt="你是代码助手",
            params=ChatGenerationParams(temperature=0.4, max_tokens=2048, context_turns=10),
        )
        s2 = store.create_session("第二段对话", provider_id="cloud", model="deepseek-chat")
        s3 = store.create_session("归档对话", archived=True)

        assert store.get_session(s1.session_id) == s1
        assert s1.system_prompt == "你是代码助手"
        assert s1.params.system_prompt == "你是代码助手"
        assert s1.params.temperature == pytest.approx(0.4)
        assert s1.params.max_tokens == 2048

        # Default excludes archived; newest updated_at first
        active_sessions = store.list_sessions()
        assert [s.session_id for s in active_sessions] == [s2.session_id, s1.session_id]

        # Including archived returns all 3
        all_sessions = store.list_sessions(include_archived=True)
        assert len(all_sessions) == 3
        assert any(s.session_id == s3.session_id for s in all_sessions)

        # Pinning moves s1 ahead of s2
        pinned_s1 = store.set_session_pinned(s1.session_id, True)
        assert pinned_s1.pinned is True
        assert [s.session_id for s in store.list_sessions()] == [s1.session_id, s2.session_id]

        # Rename & update settings
        renamed = store.rename_session(s2.session_id, "重构计划")
        assert renamed.title == "重构计划"

        updated = store.update_session_settings(
            s2.session_id,
            provider_id="local-llama",
            model="qwen3:4b",
            system_prompt="简洁回复",
            params=ChatGenerationParams(temperature=0.25, max_tokens=512, context_turns=5, stream=False),
        )
        assert updated.provider_id == "local-llama"
        assert updated.model == "qwen3:4b"
        assert updated.system_prompt == "简洁回复"
        assert updated.params.system_prompt == "简洁回复"
        assert updated.params.temperature == pytest.approx(0.25)
        assert updated.params.stream is False

        with pytest.raises(KeyError):
            store.rename_session("missing-session", "nope")


def test_chat_store_messages_update_truncate_and_cascade_fts5(tmp_path: Path) -> None:
    db_path = tmp_path / "workspace.db"
    with ChatStore(db_path) as store:
        sess = store.create_session("技术问答", provider_id="local", model="qwen3:8b")

        m1 = store.append_message(sess.session_id, "user", "请介绍 SQLite WAL 模式和 RTX4070 显存调度")
        m2 = store.append_message(
            sess.session_id,
            "assistant",
            "",
            model="qwen3:8b",
            provider_id="local",
            status="streaming",
        )
        assert m1.seq == 1
        assert m2.seq == 2

        # Stream finishes -> update_message populates content, reasoning, metrics, and FTS5 index!
        m2_done = store.update_message(
            m2.message_id,
            content="WAL 模式通过预写日志实现读写并发，4070显卡建议启用单核仲裁。",
            reasoning_content="先整理 WAL 与显存仲裁要点",
            reasoning_duration_ms=1450,
            status="completed",
            finish_reason="stop",
            prompt_tokens=42,
            completion_tokens=64,
            total_tokens=106,
            latency_ms=1820,
        )
        assert m2_done.status == "completed"
        assert m2_done.total_tokens == 106
        assert m2_done.reasoning_duration_ms == 1450

        m3 = store.append_message(sess.session_id, "user", "再补充 Python asyncio 限流器示例")
        m4 = store.append_message(sess.session_id, "assistant", "可以使用 asyncio.Semaphore 配合令牌桶实现。")
        assert [m.seq for m in store.list_messages(sess.session_id)] == [1, 2, 3, 4]
        refreshed = store.get_session(sess.session_id)
        assert refreshed is not None and refreshed.message_count == 4

        # CJK, English, and mixed-script FTS5 search
        cjk_hits = store.search_messages("预写日志")
        assert len(cjk_hits) == 1
        assert cjk_hits[0].message_id == m2.message_id
        assert "预写日志" in cjk_hits[0].snippet

        en_hits = store.search_messages("asyncio Semaphore")
        assert len(en_hits) == 1
        assert en_hits[0].message_id == m4.message_id

        mixed_hits = store.search_messages("4070显卡")
        assert len(mixed_hits) == 1
        assert mixed_hits[0].message_id == m2.message_id

        # Mixed-term negative check: "4070" and "显存" appear separately in m1, NOT contiguously as "4070显存"
        assert store.search_messages("4070显存") == []

        # Session search combines title + FTS5 history
        found_sessions = store.list_sessions(query="令牌桶")
        assert [s.session_id for s in found_sessions] == [sess.session_id]

        # delete_messages_from_seq removes tail cleanly for regenerate/edit-resend + cleans FTS5
        deleted = store.delete_messages_from_seq(sess.session_id, 3)
        assert deleted == 2
        assert [m.seq for m in store.list_messages(sess.session_id)] == [1, 2]
        assert store.search_messages("令牌桶") == []
        after_trunc = store.get_session(sess.session_id)
        assert after_trunc is not None and after_trunc.message_count == 2
        assert m3.seq == 3

        # Deleting the session cascades chat_messages AND cleans chat_messages_fts via trigger!
        assert store.delete_session(sess.session_id) is True
        assert store.get_session(sess.session_id) is None
        assert store.list_messages(sess.session_id) == []
        assert store.search_messages("预写日志") == []

        msg_count = int(store.connection.execute("SELECT COUNT(*) FROM chat_messages").fetchone()[0])
        fts_count = int(store.connection.execute("SELECT COUNT(*) FROM chat_messages_fts").fetchone()[0])
        assert msg_count == 0
        assert fts_count == 0


def test_chat_store_wal_concurrent_writes_and_reads(tmp_path: Path) -> None:
    """Verify multi-connection WAL + `BEGIN IMMEDIATE` concurrency has zero lock errors."""
    db_path = tmp_path / "workspace.db"
    store_a = ChatStore(db_path)
    store_b = ChatStore(db_path)
    errors: list[BaseException] = []

    try:
        sess = store_a.create_session("并发压测")

        def _writer(store: ChatStore, tag: str) -> None:
            try:
                for i in range(15):
                    store.append_message(sess.session_id, "user", f"{tag}-消息-{i}")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        def _reader(store: ChatStore) -> None:
            try:
                for _ in range(25):
                    _ = store.list_messages(sess.session_id)
                    _ = store.search_messages("消息")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [
            threading.Thread(target=_writer, args=(store_a, "A")),
            threading.Thread(target=_writer, args=(store_b, "B")),
            threading.Thread(target=_reader, args=(store_a,)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)

        assert errors == []
        msgs = store_a.list_messages(sess.session_id)
        assert len(msgs) == 30
        assert [m.seq for m in msgs] == list(range(1, 31))
    finally:
        store_a.close(checkpoint=True)
        store_b.close(checkpoint=True)
