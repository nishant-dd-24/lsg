"""Tests for daemon service: tiered polling helpers and edge cases."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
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


def test_default_socket_path(monkeypatch):
    monkeypatch.delenv("LSG_SOCKET", raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
    assert str(default_socket_path()) == "/run/user/1000/lsg/lsgd.sock"

    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    with patch("lsg.daemon.service.os.getuid", return_value=1234):
        assert str(default_socket_path()) == "/run/user/1234/lsg/lsgd.sock"

    monkeypatch.setenv("LSG_SOCKET", "~/forwarded/remote.sock")
    assert default_socket_path() == (Path("~/forwarded/remote.sock").expanduser())


def test_common_client_query_daemon_explicit_socket_path(tmp_path):
    import asyncio
    import json
    from lsg.common.client import query_daemon

    sock = tmp_path / "explicit.sock"

    async def _run():
        async def _handler(reader, writer):
            raw = await reader.readline()
            req = json.loads(raw.decode())
            writer.write((json.dumps({"ok": True, "echo": req}) + "\n").encode())
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        srv = await asyncio.start_unix_server(_handler, path=str(sock))
        try:
            resp = await asyncio.to_thread(query_daemon, "ping", {"k": 1}, socket_path=sock)
            assert resp == {"ok": True, "echo": {"cmd": "ping", "k": 1}}
        finally:
            srv.close()
            await srv.wait_closed()

    asyncio.run(_run())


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


def test_scoped_leases_ring_buffer_and_throttled_flush(cfg, tmp_path):
    st = Storage(db_path=tmp_path / "leases.db")
    val_box = {"temp": 50.0}

    def collect():
        return [Reading("cpu.temp_c", val_box["temp"], ReadingStatus.OK, "test", unit="°C")]

    daemon = LSGDaemon(cfg, storage=st, socket_path=tmp_path / "sock", collectors=[collect])

    # Default Tier 0
    assert daemon.effective_tier(now=100.0) == 0
    assert daemon.effective_scopes(now=100.0) == frozenset()
    assert daemon.effective_interval_sec(now=100.0) == 5.0

    # Client A subscribes to Tier 1 -> wakes daemon, 1.5s interval
    res_a = daemon.subscribe("ui-overview", tier=1, now=100.0)
    assert res_a["tier"] == 1
    assert res_a["scopes"] == []
    assert res_a["poll_interval_sec"] == 1.5
    assert daemon._wake_event.is_set()
    daemon._wake_event.clear()

    # Client B subscribes to Tier 2 hardware, Client C to Tier 2 tasks -> union of scopes, 1.0s
    res_b = daemon.subscribe("ui-hw", tier=2, scopes=["hardware"], now=101.0)
    assert res_b["tier"] == 2
    assert res_b["scopes"] == ["hardware"]
    assert res_b["poll_interval_sec"] == 1.0
    assert daemon._wake_event.is_set()
    daemon._wake_event.clear()

    res_c = daemon.subscribe("ui-proc", tier=2, scopes=["tasks"], now=102.0)
    assert res_c["scopes"] == ["hardware", "tasks"]
    assert daemon._wake_event.is_set()

    # Client B and C downgrade to tier 0; Client A still active -> drops back to Tier 1
    daemon.subscribe("ui-hw", tier=0, now=103.0)
    daemon.subscribe("ui-proc", tier=0, now=103.0)
    assert daemon.effective_tier(now=103.0) == 1
    assert daemon.effective_scopes(now=103.0) == frozenset()
    assert daemon.effective_interval_sec(now=103.0) == 1.5

    # Client A expires after 10s -> Tier 0
    assert daemon.effective_tier(now=110.1) == 0
    assert daemon.effective_interval_sec(now=110.1) == 5.0

    # Cycle 1 bootstraps DB flush
    with patch.object(st, "record_readings", wraps=st.record_readings) as rec_spy:
        daemon.run_cycle(now=1000.0)
        assert rec_spy.call_count == 1

        # Cycles 2 & 3 within 30s do NOT write to SQLite, but update RAM ring
        val_box["temp"] = 51.0
        daemon.run_cycle(now=1005.0)
        val_box["temp"] = 52.0
        daemon.run_cycle(now=1010.0)
        assert rec_spy.call_count == 1
        assert len(daemon._pending_db_readings) == 2

        # Series served from RAM ring without touching SQLite when limit <= len(ring)
        with patch.object(st, "recent_series", side_effect=AssertionError("should use RAM ring")):
            ram_series = daemon._get_series("cpu.temp_c", limit=3)
            assert [p["value"] for p in ram_series] == [50.0, 51.0, 52.0]

        # Threshold transition (cpu.temp_c >= crit) forces immediate flush once dwell satisfied
        cfg_warn = cfg["thresholds"]["cpu"]["warn_temp_c"]
        val_box["temp"] = float(cfg_warn + 1)
        daemon.run_cycle(now=1015.0)  # dwell 1
        daemon.run_cycle(now=1020.0)  # dwell 2
        daemon.run_cycle(now=1025.0)  # dwell 3 -> transitions NORMAL -> WARN -> forces flush
        assert rec_spy.call_count == 2
        assert daemon._pending_db_readings == []

        # Reading inside hysteresis band (keeps WARN, no state change) does NOT flush early
        val_box["temp"] = float(cfg_warn - 1)
        daemon.run_cycle(now=1030.0)
        assert rec_spy.call_count == 2
        # After db_flush_interval_sec (30s from 1025.0), buffered readings flush
        daemon.run_cycle(now=1056.0)
        assert rec_spy.call_count == 3

    # When limit > len(ring), merges older SQLite rows with live RAM samples
    st.record_reading(
        Reading("cpu.temp_c", 44.0, ReadingStatus.OK, "test", unit="°C", ts="2020-01-01T00:00:00+00:00")
    )
    merged = daemon._get_series("cpu.temp_c", limit=60)
    assert merged[0]["value"] == 44.0
    assert merged[1]["value"] == 50.0

    # Metric absent from RAM ring falls back cleanly to SQLite
    st.record_reading(Reading("disk.only.db", 99, ReadingStatus.OK, "test"))
    assert [p["value"] for p in daemon._get_series("disk.only.db", limit=10)] == [99]

    st.close()


def test_gpu_wake_and_sleep_attribution_zero_wake(cfg, tmp_path):
    import os
    from lsg.collectors.gpu import GpuCollector
    from lsg.common.runner import CommandResult

    proc = tmp_path / "proc"
    sysf = tmp_path / "sys"
    pwr = sysf / "bus/pci/drivers/nvidia/0000:01:00.0/power"
    pwr.mkdir(parents=True)
    (pwr / "runtime_status").write_text("suspended\n")
    (pwr / "control").write_text("auto\n")
    (pwr / "runtime_enabled").write_text("enabled\n")
    (pwr / "runtime_usage").write_text("0\n")

    # Seed two processes in mock /proc: one holding /dev/nvidia0, one unrelated
    p_gpu = proc / "777"
    (p_gpu / "fd").mkdir(parents=True)
    (p_gpu / "comm").write_text("ollama_runner\n")
    (p_gpu / "cmdline").write_bytes(b"/usr/local/bin/ollama\x00serve\x00")
    os.symlink("/dev/nvidia0", p_gpu / "fd/3")

    p_other = proc / "888"
    (p_other / "fd").mkdir(parents=True)
    (p_other / "comm").write_text("bash\n")
    os.symlink("/dev/pts/0", p_other / "fd/0")

    st = Storage(db_path=tmp_path / "gpu_wake.db")
    gpu_col = GpuCollector(sys_root=sysf)
    cfg["polling"]["gpu_interval_sec"] = 5
    cfg["polling"]["system_interval_sec"] = 5
    daemon = LSGDaemon(cfg, storage=st, socket_path=tmp_path / "sock", collectors=[gpu_col.collect], proc_root=proc)

    # Cycle 1: suspended -> NO proc fd scan, NO nvidia-smi, NO gpu_wake event
    with patch("lsg.daemon.service._find_gpu_fd_culprits") as mock_fd_scan, \
         patch("lsg.collectors.gpu.run_command") as mock_nvsmi:
        daemon.run_cycle(now=100.0)
        mock_fd_scan.assert_not_called()
        mock_nvsmi.assert_not_called()

    # Transition suspended -> active!
    (pwr / "runtime_status").write_text("active\n")
    (pwr / "runtime_usage").write_text("1\n")
    wake_xml = """<?xml version="1.0" ?>
    <nvidia_smi_log><gpu id="00000000:01:00.0">
        <temperature><gpu_temp>49 C</gpu_temp></temperature>
        <utilization><gpu_util>25 %</gpu_util></utilization>
        <fb_memory_usage><used>1024 MiB</used><total>6144 MiB</total></fb_memory_usage>
        <processes><process_info><pid>777</pid><process_name>/usr/local/bin/ollama</process_name><type>C</type><used_memory>1024 MiB</used_memory></process_info></processes>
    </gpu></nvidia_smi_log>"""
    res = CommandResult(("nvidia-smi", "-q", "-x"), 0, wake_xml, "", False, 50)
    with patch("lsg.collectors.gpu.run_command", return_value=res):
        daemon.run_cycle(now=105.0)

    events = st.recent_events(limit=10)
    wake_evts = [e for e in events if e["category"] == "gpu_wake"]
    assert len(wake_evts) == 1
    culprits = wake_evts[0]["data"]["culprits"]
    assert len(culprits) == 1
    assert culprits[0]["pid"] == 777
    assert "/dev/nvidia0" in culprits[0]["devices"]
    assert set(culprits[0]["sources"]) == {"proc_fd", "nvidia_smi"}
    assert culprits[0]["vram_mib"] == 1024

    # Transition back active -> suspended after 12.5s
    (pwr / "runtime_status").write_text("suspended\n")
    (pwr / "runtime_usage").write_text("0\n")
    with patch("lsg.daemon.service._find_gpu_fd_culprits") as mock_fd_scan2, \
         patch("lsg.collectors.gpu.run_command") as mock_nvsmi2:
        daemon.run_cycle(now=117.5)
        mock_fd_scan2.assert_not_called()
        mock_nvsmi2.assert_not_called()

    events2 = st.recent_events(limit=10)
    sleep_evts = [e for e in events2 if e["category"] == "gpu_sleep"]
    assert len(sleep_evts) == 1
    assert sleep_evts[0]["data"]["active_duration_sec"] == 12.5

    st.close()


def test_daemon_periodic_5m_rollup_and_procmon_buffer_flush(cfg, tmp_path):
    st = Storage(db_path=tmp_path / "rollup.db")

    def collect():
        return [Reading("cpu.temp_c", 58.0, ReadingStatus.OK, "test", unit="°C")]

    daemon = LSGDaemon(cfg, storage=st, socket_path=tmp_path / "sock", collectors=[collect])
    daemon._last_rollup_ts = 0.0
    daemon.run_cycle(now=500.0)

    assert len(st.recent_rollups("cpu.temp_c", resolution_sec=60)) == 1
    assert len(st.recent_rollups("cpu.temp_c", resolution_sec=300)) == 1

    # Procmon line buffering + batch flush
    assert daemon._ingest_procmon_line(b'{"type":"boot_init","boot_id":"b-roll","started_at":"2026-12-03T08:00:00+00:00","kernel":"7.0"}') is False
    assert daemon._ingest_procmon_line(b'{"type":"proc_start","data":{"boot_id":"b-roll","pid":12,"start_ticks":5,"comm":"sh","started_at":"2026-12-03T08:00:01+00:00"}}') is False
    assert daemon._ingest_procmon_line(b'not-json') is False
    inst_n, samp_n = daemon.flush_procmon_buffer()
    assert (inst_n, samp_n) == (1, 0)
    assert st.list_boot_sessions()[0]["boot_id"] == "b-roll"
    assert st.query_process_history(boot_id="b-roll")[0]["comm"] == "sh"
    st.close()


def test_start_times_follow_a_clock_that_is_set_right_after_boot(cfg, tmp_path):
    """The hardware clock ran 5.5 hours ahead, so the recorder counts from a boot time that is no longer true."""
    now = datetime.now(timezone.utc)
    booted, ahead = now.replace(microsecond=0) - timedelta(minutes=10), timedelta(hours=5.5)
    stat = tmp_path / "proc" / "stat"
    stat.parent.mkdir()
    tick = os.sysconf("SC_CLK_TCK")
    st = Storage(db_path=tmp_path / "db.sqlite")
    daemon = LSGDaemon(cfg, storage=st, socket_path=tmp_path / "sock", proc_root=stat.parent, collectors=[])

    def record(pid, start, end=None, end_ahead=timedelta(0)):
        """What the recorder sends: starts are always ahead, ends only until the clock was set."""
        daemon._ingest_procmon_line(json.dumps({"type": "proc_start", "data": {
            "boot_id": daemon.boot_id, "pid": pid, "start_ticks": start * tick, "comm": "sh",
            "started_at": (booted + ahead + timedelta(seconds=start)).isoformat(),
            "ended_at": (booted + end_ahead + timedelta(seconds=end)).isoformat() if end else None,
        }}).encode())

    def times():
        daemon.flush_procmon_buffer()
        seconds = lambda ts: ts and round((datetime.fromisoformat(ts) - booted).total_seconds())  # noqa: E731
        return {r["pid"]: (seconds(r["started_at"]), seconds(r["ended_at"])) for r in st.query_process_history(boot_id=daemon.boot_id)}

    st.upsert_boot_session(daemon.boot_id, started_at=(booted + ahead).isoformat())
    stat.write_text(f"btime {int((booted + ahead).timestamp())}\n")
    record(1, 5)
    record(2, 6, 8, ahead)
    hours = int(ahead.total_seconds())
    assert times() == {1: (hours + 5, None), 2: (hours + 6, hours + 8)}

    stat.write_text(f"btime {int(booted.timestamp())}\n")  # now the clock is right
    record(3, 9, 11, ahead)  # on its way when that happened
    record(4, 60, 90)
    expected = {1: (5, None), 2: (6, 8), 3: (9, 11), 4: (60, 90)}
    assert times() == expected == times()
    assert st.list_boot_sessions()[0]["started_at"] == booted.isoformat()
    st.close()
