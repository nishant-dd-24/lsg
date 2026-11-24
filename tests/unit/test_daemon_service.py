"""Tests for daemon service: tiered polling helpers and edge cases."""
from __future__ import annotations

from unittest.mock import patch

from lsg.common.models import Reading, ReadingStatus
from lsg.daemon.service import LSGDaemon, build_rules_from_config, default_socket_path
from lsg.storage.db import Storage


def _noop_collectors():
    def collect():
        return [Reading("test.m", 1, ReadingStatus.OK, "test")]
    return [collect]


def test_daemon_paused_returns_empty(cfg, tmp_path):
    st = Storage(db_path=tmp_path / "paused.db")
    daemon = LSGDaemon(cfg, storage=st, socket_path=tmp_path / "sock", collectors=_noop_collectors())
    daemon.paused = True
    result = daemon.run_cycle()
    assert result == []
    assert st.latest_readings() == {}
    st.close()


def test_daemon_collector_exception_handled(cfg, tmp_path):
    st = Storage(db_path=tmp_path / "exc.db")

    def bad_collect():
        raise RuntimeError("Sensor exploded")

    def good_collect():
        return [Reading("good.metric", 42, ReadingStatus.OK, "test")]

    daemon = LSGDaemon(cfg, storage=st, socket_path=tmp_path / "sock", collectors=[bad_collect, good_collect])
    result = daemon.run_cycle()
    assert len(result) == 1
    assert result[0].metric == "good.metric"
    st.close()


def test_build_rules_from_config(cfg):
    rules = build_rules_from_config(cfg)
    by_m = {r.metric: r for r in rules}
    assert set(by_m) == {"cpu.temp_c", "gpu.temp_c", "gpu.vram_pct", "memory.used_pct"}
    assert by_m["cpu.temp_c"].dwell_checks >= 3


def test_default_socket_path():
    with patch.dict("os.environ", {"XDG_RUNTIME_DIR": "/run/user/1000"}):
        p = default_socket_path()
    assert str(p) == "/run/user/1000/lsg/lsgd.sock"


def test_daemon_cycle_count_increments(cfg, tmp_path):
    st = Storage(db_path=tmp_path / "count.db")
    daemon = LSGDaemon(cfg, storage=st, socket_path=tmp_path / "sock", collectors=_noop_collectors())
    assert daemon._cycle_count == 0
    daemon.run_cycle()
    assert daemon._cycle_count == 1
    daemon.run_cycle()
    assert daemon._cycle_count == 2
    st.close()


def test_should_run_tier_logic(cfg, tmp_path):
    st = Storage(db_path=tmp_path / "tier.db")
    daemon = LSGDaemon(cfg, storage=st, socket_path=tmp_path / "sock", collectors=_noop_collectors())

    # filesystem_interval_sec is 60, system_interval_sec is 5 -> every 12th cycle starting at 1
    daemon._cycle_count = 1
    assert daemon._should_run_tier("filesystem_interval_sec") is True
    daemon._cycle_count = 2
    assert daemon._should_run_tier("filesystem_interval_sec") is False
    daemon._cycle_count = 13
    assert daemon._should_run_tier("filesystem_interval_sec") is True

    # service_interval_sec is 20 -> every 4th cycle starting at 1 (1, 5, 9, ...)
    daemon._cycle_count = 1
    assert daemon._should_run_tier("service_interval_sec") is True
    daemon._cycle_count = 4
    assert daemon._should_run_tier("service_interval_sec") is False
    daemon._cycle_count = 5
    assert daemon._should_run_tier("service_interval_sec") is True

    st.close()
