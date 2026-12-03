from datetime import datetime, timedelta, timezone
from lsg.common.models import Reading, ReadingStatus
from lsg.storage.db import Storage


def test_storage_wal_readings_events_and_prune(tmp_path):
    st = Storage(db_path=tmp_path / "test.db")
    assert st.journal_mode().lower() == "wal"

    old_ts = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat()
    st.record_reading(Reading(metric="gpu.temp_c", value=50, status=ReadingStatus.OK, source="test", unit="C", ts=old_ts))
    st.record_reading(Reading(metric="gpu.temp_c", value=62, status=ReadingStatus.OK, source="test", unit="C"))

    latest = st.latest_readings()
    assert latest["gpu.temp_c"]["value"] == 62

    st.record_event("threshold", "WARN", "temp high", metric="gpu.temp_c")
    assert len(st.recent_events(limit=5)) == 1

    st.set_state("daemon", {"paused": False})
    assert st.get_state("daemon")["paused"] is False

    pruned_raw, _ = st.prune(raw_retention_hours=24, event_retention_days=30)
    assert pruned_raw == 1
    st.close()


def test_storage_recent_series_chronological_and_batch(tmp_path):
    st = Storage(db_path=tmp_path / "series.db")
    for idx, val in enumerate((45.0, 50.0, 55.0, 60.0)):
        ts = (datetime.now(timezone.utc) - timedelta(seconds=20 - idx * 5)).isoformat()
        st.record_reading(Reading(metric="cpu.temp_c", value=val, status=ReadingStatus.OK, source="test", unit="°C", ts=ts))
    st.record_reading(Reading(metric="gpu.temp_c", value=None, status=ReadingStatus.SUSPENDED, source="sysfs"))

    s_cpu = st.recent_series("cpu.temp_c", limit=3)
    assert [p["value"] for p in s_cpu] == [50.0, 55.0, 60.0]
    assert all(p["status"] == "OK" for p in s_cpu)

    batch = st.recent_series_batch(["cpu.temp_c", "gpu.temp_c", "missing.metric"], limit=10)
    assert [p["value"] for p in batch["cpu.temp_c"]] == [45.0, 50.0, 55.0, 60.0]
    assert batch["gpu.temp_c"][0]["status"] == "SUSPENDED"
    assert batch["missing.metric"] == []
    st.close()


def test_storage_90day_schema_upgrade_rollups_and_prune(tmp_path):
    import sqlite3

    db_path = tmp_path / "upgrade.db"
    # Create legacy v1 schema with only the 3 original tables
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE metrics_raw (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            metric TEXT NOT NULL,
            value_json TEXT,
            status TEXT NOT NULL,
            unit TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX idx_metrics_metric_id ON metrics_raw(metric, id);
        CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            category TEXT NOT NULL,
            severity TEXT NOT NULL,
            metric TEXT NOT NULL DEFAULT '',
            message TEXT NOT NULL,
            data_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE kv_state (
            key TEXT PRIMARY KEY,
            value_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """
    )
    conn.close()

    st = Storage(db_path=db_path)
    with st._lock:
        tables = {
            r[0]
            for r in st._conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        indexes = {
            r[0]
            for r in st._conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
    assert {
        "metrics_raw",
        "events",
        "kv_state",
        "boot_sessions",
        "metrics_rollup",
        "process_instances",
        "process_samples",
    }.issubset(tables)
    assert {
        "idx_proc_inst_boot_start",
        "idx_proc_inst_comm_start",
        "idx_proc_inst_cgroup_start",
    }.issubset(indexes)

    # Record raw metrics within same 60s bucket and verify rollup_metrics computes min/avg/max
    t_base = datetime(2026, 12, 1, 12, 0, 10, tzinfo=timezone.utc)
    st.record_readings([
        Reading("cpu.temp_c", 50.0, ReadingStatus.OK, "test", ts=t_base.isoformat()),
        Reading("cpu.temp_c", 70.0, ReadingStatus.OK, "test", ts=(t_base + timedelta(seconds=20)).isoformat()),
        Reading("gpu.temp_c", None, ReadingStatus.SUSPENDED, "sysfs", ts=t_base.isoformat()),
    ])
    written = st.rollup_metrics(resolution_sec=60)
    assert written == 1
    r60 = st.recent_rollups("cpu.temp_c", resolution_sec=60)
    assert len(r60) == 1
    assert r60[0]["min_val"] == 50.0
    assert r60[0]["avg_val"] == 60.0
    assert r60[0]["max_val"] == 70.0
    assert r60[0]["samples"] == 2

    # Seed old vs fresh rows across 1m rollups (7d), 5m rollups (90d), process tables (90d), events (90d)
    now = datetime.now(timezone.utc)
    old_10d = (now - timedelta(days=10)).isoformat()
    old_60d = (now - timedelta(days=60)).isoformat()
    old_100d = (now - timedelta(days=100)).isoformat()
    fresh_1d = (now - timedelta(days=1)).isoformat()

    st.record_rollups([
        (60, "cpu.temp_c", old_10d, 40.0, 45.0, 50.0, 5),
        (60, "cpu.temp_c", fresh_1d, 41.0, 46.0, 51.0, 5),
        (300, "cpu.temp_c", old_60d, 40.0, 45.0, 50.0, 10),
        (300, "cpu.temp_c", old_100d, 40.0, 45.0, 50.0, 10),
    ])
    with st._lock:
        st._conn.execute(
            "INSERT INTO process_instances (boot_id, pid, start_ticks, comm, started_at, ended_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("b1", 10, 100, "oldproc", old_100d, old_100d),
        )
        st._conn.execute(
            "INSERT INTO process_instances (boot_id, pid, start_ticks, comm, started_at, ended_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("b1", 11, 200, "keptproc", old_60d, old_60d),
        )
        st._conn.execute(
            "INSERT INTO process_samples (boot_id, pid, start_ticks, ts, state, cpu_pct, rss_kib, num_threads) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("b1", 10, 100, old_100d, "S", 1.0, 100, 1),
        )
        st._conn.execute(
            "INSERT INTO process_samples (boot_id, pid, start_ticks, ts, state, cpu_pct, rss_kib, num_threads) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("b1", 11, 200, old_60d, "R", 5.0, 200, 2),
        )
        st._conn.commit()

    counts = st.prune_all(
        raw_retention_hours=24,
        event_retention_days=90,
        rollup_1m_retention_days=7,
        rollup_5m_retention_days=90,
        process_retention_days=90,
    )
    assert counts["rollup_1m"] == 1
    assert counts["rollup_5m"] == 1
    assert counts["process_instances"] == 1
    assert counts["process_samples"] == 1

    kept_1m = st.recent_rollups("cpu.temp_c", resolution_sec=60)
    assert len(kept_1m) == 2
    assert all(r["bucket_ts"] != old_10d for r in kept_1m)
    assert len(st.recent_rollups("cpu.temp_c", resolution_sec=300)) == 1
    st.close()
