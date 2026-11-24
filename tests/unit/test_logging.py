import io
import json
from lsg.common.logging import configure_logging


def test_structured_json_lines_and_level():
    buf = io.StringIO()
    log = configure_logging(level="WARNING", stream=buf)
    log.info("should_not_appear")
    log.warning("thermal_alert", extra={"lsg_extra": {"temp_c": 82}})
    lines = buf.getvalue().strip().splitlines()
    assert len(lines) == 1
    obj = json.loads(lines[0])
    assert obj["level"] == "WARNING"
    assert obj["msg"] == "thermal_alert"
    assert obj["data"]["temp_c"] == 82
