"""Integration tests for tiered polling and periodic retention pruning."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from lsg.collectors.filesystems import FilesystemCollector
from lsg.collectors.gpu import GpuCollector
from lsg.collectors.services import ServiceCollector
from lsg.common.models import Reading, ReadingStatus
from lsg.daemon.service import LSGDaemon
from lsg.storage.db import Storage


class _CountingCollector:
    def __init__(self, name: str = "fast"):
        self.call_count = 0
        self.name = name

    def collect(self):
        self.call_count += 1
        return [Reading(f"test.{self.name}", self.call_count, ReadingStatus.OK, "test")]


class _FakeGpuCollector(GpuCollector):
    def __init__(self, tmp_path):
        super().__init__(sys_root=tmp_path)
        self.call_count = 0

    def collect(self):
        self.call_count += 1
        return [Reading("gpu.temp_c", 45, ReadingStatus.OK, "test", unit="°C")]


class _FakeFilesystemCollector(FilesystemCollector):
    def __init__(self):
        super().__init__(watch_mounts=[])
        self.call_count = 0

    def collect(self):
        self.call_count += 1
        return [Reading("fs.test.state", self.call_count, ReadingStatus.OK, "test")]


class _FakeServiceCollector(ServiceCollector):
    def __init__(self):
        super().__init__(units=[])
        self.call_count = 0

    def collect(self):
        self.call_count += 1
        return [Reading("services.summary", {"ollama": "active"}, ReadingStatus.OK, "test")]


def test_tiered_polling_respects_all_intervals(cfg, tmp_path):
    """Fast, GPU, Service, and Filesystem tiers run according to interval ratios."""
    cfg["polling"]["system_interval_sec"] = 5
    cfg["polling"]["gpu_interval_sec"] = 15       # every 3 cycles -> cycles 1,4,7,10,13,16,19,22 = 8
    cfg["polling"]["service_interval_sec"] = 20   # every 4 cycles -> cycles 1,5,9,13,17,21 = 6
    cfg["polling"]["filesystem_interval_sec"] = 60  # every 12 cycles -> cycles 1,13 = 2

    st = Storage(db_path=tmp_path / "tiered.db")
    fast_col = _CountingCollector("fast")
    gpu_col = _FakeGpuCollector(tmp_path)
    svc_col = _FakeServiceCollector()
    fs_col = _FakeFilesystemCollector()

    daemon = LSGDaemon(
        cfg,
        storage=st,
        socket_path=tmp_path / "sock",
        collectors=[fast_col.collect, gpu_col.collect, fs_col.collect, svc_col.collect],
    )

    for _ in range(24):
        daemon.run_cycle()

    assert fast_col.call_count == 24
    assert gpu_col.call_count == 8
    assert svc_col.call_count == 6
    assert fs_col.call_count == 2
    st.close()


def test_prune_runs_periodically_in_run_cycle(cfg, tmp_path):
    """Periodic retention pruning deletes expired raw metrics and events."""
    st = Storage(db_path=tmp_path / "prune.db")
    daemon = LSGDaemon(
        cfg,
        storage=st,
        socket_path=tmp_path / "sock",
        collectors=[_CountingCollector().collect],
    )

    fast = cfg["polling"]["system_interval_sec"]
    prune_interval = max(1, 3600 // fast)

    old_raw_ts = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat()
    old_evt_ts = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
    st.record_reading(Reading("old.metric", 1, ReadingStatus.OK, "test", ts=old_raw_ts))
    st.record_event("test", "INFO", "expired event", ts=old_evt_ts)
    st.record_event("test", "INFO", "fresh event")

    daemon._cycle_count = prune_interval - 1
    daemon.run_cycle()

    with st._lock:
        raw_old = st._conn.execute(
            "SELECT COUNT(*) FROM metrics_raw WHERE ts < ?",
            ((datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(),),
        ).fetchone()[0]
    assert raw_old == 0

    events = st.recent_events(limit=10)
    assert len(events) == 1
    assert events[0]["message"] == "fresh event"
    st.close()
