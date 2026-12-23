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
    # Keep this inside the 7-day 1m retention window so prune_all below never removes it
    t_base = (datetime.now(timezone.utc) - timedelta(hours=2)).replace(second=10, microsecond=0)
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


def test_storage_process_ledger_queries_and_timeline(tmp_path):
    st = Storage(db_path=tmp_path / "ledger.db")

    t0 = "2026-12-03T06:00:00+00:00"
    t1 = "2026-12-03T06:01:00+00:00"
    t2 = "2026-12-03T06:02:00+00:00"
    t3 = "2026-12-03T06:03:00+00:00"
    t4 = "2026-12-03T06:05:00+00:00"

    st.upsert_boot_session("boot-a", started_at=t0, kernel="7.0.0")
    st.upsert_boot_session("boot-b", started_at="2026-12-02T06:00:00+00:00", ended_at="2026-12-02T12:00:00+00:00", clean_shutdown=True, kernel="6.12.0")

    # Parent PID 100, Child PID 200 (fork -> exec -> exit), Grandchild PID 300, and Reused PID 200 (later start_ticks)
    assert st.upsert_process_instances([
        {
            "boot_id": "boot-a", "pid": 100, "start_ticks": 100, "ppid": 1, "uid": 1000,
            "comm": "systemd", "exe": "/lib/systemd/systemd", "cmdline": "/lib/systemd/systemd --user",
            "cgroup_unit": "init.scope", "started_at": t0, "peak_rss_kib": 8192, "thread_peak": 1,
        },
        {
            "boot_id": "boot-a", "pid": 200, "start_ticks": 200, "ppid": 100, "uid": 1000,
            "comm": "bash", "exe": "/bin/bash", "cmdline": "bash", "cgroup_unit": "app.scope",
            "started_at": t1, "peak_rss_kib": 4096, "thread_peak": 1,
        },
    ]) == 2

    # Exec + exit merge onto (boot-a, 200, 200)
    st.upsert_process_instances([
        {
            "boot_id": "boot-a", "pid": 200, "start_ticks": 200, "ppid": 100, "uid": 1000,
            "comm": "ollama", "exe": "/usr/local/bin/ollama", "cmdline": "/usr/local/bin/ollama serve",
            "cgroup_unit": "ollama.service", "started_at": t1, "peak_rss_kib": 16384, "thread_peak": 4,
        },
        {
            "boot_id": "boot-a", "pid": 300, "start_ticks": 300, "ppid": 200, "uid": 1000,
            "comm": "ollama_runner", "exe": "/usr/local/bin/ollama", "cmdline": "ollama runner --ctx 4096",
            "cgroup_unit": "ollama.service", "started_at": t2, "ended_at": t3, "exit_code": 0,
            "peak_rss_kib": 65536, "thread_peak": 8,
        },
    ])
    st.upsert_process_instances([
        {
            "boot_id": "boot-a", "pid": 200, "start_ticks": 200,
            "ended_at": t4, "exit_code": 0, "peak_rss_kib": 12000, "thread_peak": 2,
            "cpu_user_ms": 500, "cpu_sys_ms": 120, "io_read_bytes": 4096, "io_write_bytes": 512,
        },
        # Reused PID 200 later in same boot (distinct start_ticks=900)
        {
            "boot_id": "boot-a", "pid": 200, "start_ticks": 900, "ppid": 100, "uid": 1000,
            "comm": "curl", "exe": "/usr/bin/curl", "cmdline": "curl https://example.com",
            "cgroup_unit": "app.scope", "started_at": "2026-12-03T06:10:00+00:00",
        },
    ])

    st.record_process_samples([
        {"boot_id": "boot-a", "pid": 200, "start_ticks": 200, "ts": t2, "state": "R", "cpu_pct": 12.5, "rss_kib": 32768, "num_threads": 4},
        {"boot_id": "boot-a", "pid": 200, "start_ticks": 200, "ts": t3, "state": "S", "cpu_pct": 1.0, "rss_kib": 16384, "num_threads": 2},
    ])

    # Record one overlapping gpu_wake event and one outside event
    st.record_event("gpu_wake", "INFO", "dGPU woke", ts=t2, data={"culprits": [{"pid": 300}]})
    st.record_event("daemon", "INFO", "before proc", ts="2026-12-03T05:00:00+00:00")

    boots = st.list_boot_sessions(limit=10)
    assert [b["boot_id"] for b in boots] == ["boot-a", "boot-b"]
    assert boots[0]["process_count"] == 4
    assert boots[1]["clean_shutdown"] is True

    # Filters
    assert len(st.query_process_history(boot_id="boot-a", comm="olla")) == 2
    assert len(st.query_process_history(cmdline="runner")) == 1
    assert len(st.query_process_history(cgroup="ollama.service")) == 2
    assert len(st.query_process_history(pid=200)) == 2
    assert len(st.query_process_history(since=t2, until=t4)) >= 2

    # Timeline with explicit start_ticks=200
    tl = st.get_process_timeline("boot-a", 200, start_ticks=200)
    assert tl is not None
    assert tl["instance"]["comm"] == "ollama"
    assert tl["instance"]["peak_rss_kib"] == 16384  # MAX preserved over lower exit sample
    assert tl["instance"]["thread_peak"] == 4
    assert tl["parent"] is not None and tl["parent"]["pid"] == 100
    assert [c["pid"] for c in tl["children"]] == [300]
    assert len(tl["samples"]) == 2
    assert [e["category"] for e in tl["overlapping_events"]] == ["gpu_wake"]

    # Timeline without start_ticks picks latest incarnation (start_ticks=900, curl)
    tl_latest = st.get_process_timeline("boot-a", 200)
    assert tl_latest is not None
    assert tl_latest["instance"]["start_ticks"] == 900
    assert tl_latest["instance"]["comm"] == "curl"

    assert st.get_process_timeline("boot-a", 999999) is None
    st.close()


def test_history_without_a_session_reads_newest_first_from_an_index(tmp_path):
    """Sorting a million programs for the newest 150 took seconds. A database from before gets the index when it is opened."""
    path = tmp_path / "old.db"
    with Storage(db_path=path) as storage:
        storage._conn.execute("DROP INDEX idx_proc_inst_start")
        storage._conn.commit()
    with Storage(db_path=path) as storage:
        asked = []
        storage._conn.set_trace_callback(asked.append)
        storage.query_process_history(since="2026-01-01T00:00:00+00:00")
        storage._conn.set_trace_callback(None)
        plan = " ".join(row[3] for row in storage._conn.execute("EXPLAIN QUERY PLAN " + asked[-1]))
    assert "idx_proc_inst_start" in plan and "TEMP B-TREE" not in plan
