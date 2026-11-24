"""Tests for Storage thread-safety and edge cases."""
from __future__ import annotations

import threading

import pytest

from lsg.common.models import Reading, ReadingStatus
from lsg.storage.db import Storage


def test_storage_concurrent_writes(tmp_path):
    """Storage must handle concurrent writes from multiple threads without errors."""
    st = Storage(db_path=tmp_path / "concurrent.db")
    errors = []

    def writer(thread_id: int):
        try:
            for i in range(50):
                st.record_reading(
                    Reading(f"t{thread_id}.metric", i, ReadingStatus.OK, f"thread-{thread_id}")
                )
                st.record_event("test", "INFO", f"thread {thread_id} event {i}")
        except Exception as exc:
            errors.append((thread_id, exc))

    threads = [threading.Thread(target=writer, args=(t,)) for t in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, f"Thread errors: {errors}"

    # All writes should be recorded
    latest = st.latest_readings()
    for t in range(4):
        assert f"t{t}.metric" in latest

    events = st.recent_events(limit=500)
    assert len(events) == 200  # 4 threads × 50 events

    st.close()


def test_storage_concurrent_reads_and_writes(tmp_path):
    """Readers must not block writers and vice versa."""
    st = Storage(db_path=tmp_path / "rw.db")
    errors = []

    def writer():
        try:
            for i in range(100):
                st.record_reading(
                    Reading("rw.metric", i, ReadingStatus.OK, "writer")
                )
        except Exception as exc:
            errors.append(("writer", exc))

    def reader():
        try:
            for _ in range(100):
                st.latest_readings()
                st.recent_events(limit=10)
                st.get_state("daemon")
        except Exception as exc:
            errors.append(("reader", exc))

    t_w = threading.Thread(target=writer)
    t_r = threading.Thread(target=reader)
    t_w.start()
    t_r.start()
    t_w.join()
    t_r.join()

    assert not errors, f"Thread errors: {errors}"
    st.close()


def test_storage_set_state_idempotent(tmp_path):
    """set_state with same key should update, not duplicate."""
    st = Storage(db_path=tmp_path / "kv.db")
    st.set_state("key1", {"v": 1})
    st.set_state("key1", {"v": 2})
    assert st.get_state("key1") == {"v": 2}

    # Verify no duplicate rows
    count = st._conn.execute("SELECT COUNT(*) FROM kv_state WHERE key = 'key1'").fetchone()[0]
    assert count == 1
    st.close()


def test_storage_get_state_missing_returns_default(tmp_path):
    """get_state for missing key returns the default."""
    st = Storage(db_path=tmp_path / "default.db")
    assert st.get_state("nonexistent") is None
    assert st.get_state("nonexistent", {"fallback": True}) == {"fallback": True}
    st.close()


def test_storage_prune_event_retention(tmp_path):
    """Event pruning respects event_retention_days."""
    from datetime import datetime, timedelta, timezone
    st = Storage(db_path=tmp_path / "prune_evt.db")

    # Insert old event
    old_ts = (datetime.now(timezone.utc) - timedelta(days=60)).isoformat()
    st.record_event("test", "INFO", "old event", ts=old_ts)
    # Insert recent event
    st.record_event("test", "INFO", "recent event")

    raw_pruned, evt_pruned = st.prune(raw_retention_hours=24, event_retention_days=30)
    assert evt_pruned == 1

    events = st.recent_events(limit=10)
    assert len(events) == 1
    assert events[0]["message"] == "recent event"
    st.close()
