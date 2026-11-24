from lsg.common.models import Reading, ReadingStatus


def test_all_reading_statuses_serialize():
    for status in ReadingStatus:
        r = Reading(metric="gpu.temp", value=42 if status == ReadingStatus.OK else None, status=status, source="test")
        d = r.to_dict()
        assert d["status"] == status.value
        assert d["metric"] == "gpu.temp"
        assert d["source"] == "test"
        assert "ts" in d
