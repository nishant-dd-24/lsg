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
