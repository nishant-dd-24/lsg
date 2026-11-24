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
