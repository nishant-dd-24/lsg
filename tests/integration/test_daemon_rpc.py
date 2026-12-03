"""Integration tests for daemon socket RPC, permissions, lifecycle, and client queries."""
from __future__ import annotations

import asyncio
import json
import os
import stat
from unittest.mock import patch

import pytest

from lsg.common.models import Reading, ReadingStatus
from lsg.daemon.service import LSGDaemon
from lsg.storage.db import Storage
from lsg.ui.client import query_daemon


def _noop_collectors():
    def collect():
        return [Reading("test.metric", 42, ReadingStatus.OK, "test", unit="%")]
    return [collect]


async def _start_daemon(cfg, tmp_path, collectors=None, procmon_socket_path=None):
    st = Storage(db_path=tmp_path / "daemon.db")
    sock = tmp_path / "run" / "lsgd.sock"
    daemon = LSGDaemon(
        cfg,
        storage=st,
        socket_path=sock,
        collectors=collectors or _noop_collectors(),
        procmon_socket_path=procmon_socket_path or (tmp_path / "absent-procmon.sock"),
    )
    task = asyncio.create_task(daemon.serve())
    await asyncio.sleep(0)
    for _ in range(100):
        if sock.exists() and stat.S_ISSOCK(sock.stat().st_mode):
            try:
                r, w = await asyncio.open_unix_connection(str(sock))
                w.close()
                await w.wait_closed()
                break
            except OSError:
                pass
        await asyncio.sleep(0.02)
    return daemon, task, sock, st


async def _query(sock_path, cmd=None, extra=None, raw_bytes: bytes | None = None, timeout=2.0):
    reader, writer = await asyncio.open_unix_connection(str(sock_path))
    if raw_bytes is not None:
        writer.write(raw_bytes)
    else:
        payload = {"cmd": cmd, **(extra or {})}
        writer.write((json.dumps(payload) + "\n").encode())
    await writer.drain()
    raw = await asyncio.wait_for(reader.readline(), timeout=timeout)
    writer.close()
    await writer.wait_closed()
    return json.loads(raw.decode())


def test_daemon_ping_and_socket_permissions(cfg, tmp_path):
    async def _run():
        daemon, task, sock, _ = await _start_daemon(cfg, tmp_path)
        try:
            dir_mode = stat.S_IMODE(os.stat(sock.parent).st_mode)
            sock_mode = stat.S_IMODE(os.stat(sock).st_mode)
            assert dir_mode == 0o700
            assert sock_mode == 0o600

            resp = await _query(sock, "ping")
            assert resp == {"ok": True, "pong": True}
        finally:
            daemon._stop_event.set()
            await task
        assert not sock.exists()

    asyncio.run(_run())


def test_daemon_status_and_ui_client(cfg, tmp_path):
    async def _run():
        daemon, task, sock, _ = await _start_daemon(cfg, tmp_path)
        try:
            await asyncio.sleep(0.15)
            resp = await _query(sock, "status")
            assert resp["ok"] is True
            assert resp["observe_only"] is True
            assert resp["paused"] is False
            assert resp["readings"]["test.metric"]["value"] == 42

            # Verify ui.client.query_daemon uses XDG_RUNTIME_DIR socket path cleanly
            with patch("lsg.ui.client.default_socket_path", return_value=sock):
                cli_resp = await asyncio.to_thread(query_daemon, "status")
                assert cli_resp is not None
                assert cli_resp["ok"] is True
                assert cli_resp["readings"]["test.metric"]["value"] == 42
        finally:
            daemon._stop_event.set()
            await task

    asyncio.run(_run())


def test_daemon_pause_resume(cfg, tmp_path):
    async def _run():
        daemon, task, sock, _ = await _start_daemon(cfg, tmp_path)
        try:
            resp = await _query(sock, "pause")
            assert resp == {"ok": True, "paused": True}

            status = await _query(sock, "status")
            assert status["paused"] is True

            resp = await _query(sock, "resume")
            assert resp == {"ok": True, "paused": False}

            status = await _query(sock, "status")
            assert status["paused"] is False
        finally:
            daemon._stop_event.set()
            await task

    asyncio.run(_run())


def test_daemon_events_and_limit_clamping(cfg, tmp_path):
    async def _run():
        daemon, task, sock, _ = await _start_daemon(cfg, tmp_path)
        try:
            await asyncio.sleep(0.15)
            await _query(sock, "pause")
            await _query(sock, "resume")
            resp = await _query(sock, "events", {"limit": 10})
            assert resp["ok"] is True
            assert any("started" in e.get("message", "").lower() for e in resp["events"])

            # Negative limit clamped to 1
            resp1 = await _query(sock, "events", {"limit": -5})
            assert resp1["ok"] is True
            assert len(resp1["events"]) == 1
        finally:
            daemon._stop_event.set()
            await task

    asyncio.run(_run())


def test_daemon_series_rpc_single_batch_and_invalid(cfg, tmp_path):
    async def _run():
        readings_seq = [
            [
                Reading("cpu.temp_c", 52.0, ReadingStatus.OK, "test", unit="°C"),
                Reading("memory.used_pct", 41.0, ReadingStatus.OK, "test", unit="%"),
            ]
        ]
        daemon, task, sock, _ = await _start_daemon(cfg, tmp_path, collectors=[lambda: readings_seq[0]])
        try:
            await asyncio.sleep(0.15)
            # Single metric
            r_single = await _query(sock, "series", {"metric": "cpu.temp_c", "limit": 60})
            assert r_single["ok"] is True
            assert r_single["metric"] == "cpu.temp_c"
            assert len(r_single["series"]) >= 1
            assert r_single["series"][-1]["value"] == 52.0

            # Batch metrics
            r_batch = await _query(sock, "series", {"metrics": ["cpu.temp_c", "memory.used_pct"], "limit": 60})
            assert r_batch["ok"] is True
            assert r_batch["series"]["cpu.temp_c"][-1]["value"] == 52.0
            assert r_batch["series"]["memory.used_pct"][-1]["value"] == 41.0

            # Invalid series call without metric/metrics
            r_bad = await _query(sock, "series", {})
            assert r_bad["ok"] is False
        finally:
            daemon._stop_event.set()
            await task

    asyncio.run(_run())


def test_daemon_ui_active_fast_poll_lease(cfg, tmp_path):
    """ui_active=True activates a 10s 1.5s fast-poll lease and reverts automatically on expiry."""
    async def _run():
        cfg["polling"]["system_interval_sec"] = 5
        daemon, task, sock, _ = await _start_daemon(cfg, tmp_path)
        try:
            # Default polling interval without ui_active
            r_bg = await _query(sock, "status")
            assert r_bg["ok"] is True
            assert r_bg["poll_interval_sec"] == 5.0
            assert daemon.has_active_ui_lease() is False

            # Dashboard query activates 10s fast-poll lease at 1.5s
            r_ui = await _query(sock, "status", {"ui_active": True})
            assert r_ui["ok"] is True
            assert r_ui["poll_interval_sec"] == 1.5
            assert daemon.has_active_ui_lease() is True

            # series with ui_active=True also refreshes lease
            r_ser = await _query(sock, "series", {"metric": "test.metric", "limit": 10, "ui_active": True})
            assert r_ser["ok"] is True
            assert daemon.has_active_ui_lease() is True

            # Deterministic expiry check (>10s later reverts to configured 5s interval)
            lease_until = daemon._ui_lease_until
            assert daemon.has_active_ui_lease(now=lease_until - 0.1) is True
            assert daemon.effective_interval_sec(now=lease_until - 0.1) == 1.5
            assert daemon.has_active_ui_lease(now=lease_until + 0.1) is False
            assert daemon.effective_interval_sec(now=lease_until + 0.1) == 5.0
        finally:
            daemon._stop_event.set()
            await task

    asyncio.run(_run())


def test_daemon_malformed_and_empty_requests(cfg, tmp_path):
    async def _run():
        daemon, task, sock, _ = await _start_daemon(cfg, tmp_path)
        try:
            # Malformed JSON returns structured ok=False error
            resp = await _query(sock, raw_bytes=b"NOT JSON AT ALL\n")
            assert resp["ok"] is False
            assert "error" in resp

            # Non-object JSON returns structured ok=False error
            resp_arr = await _query(sock, raw_bytes=b"[1, 2, 3]\n")
            assert resp_arr["ok"] is False

            # Empty newline defaults safely to status
            resp_empty = await _query(sock, raw_bytes=b"\n")
            assert resp_empty["ok"] is True
            assert "readings" in resp_empty
        finally:
            daemon._stop_event.set()
            await task

    asyncio.run(_run())


def test_daemon_stale_socket_cleanup_and_duplicate_guard(cfg, tmp_path):
    async def _run():
        sock_dir = tmp_path / "run"
        sock_dir.mkdir(parents=True, exist_ok=True)
        sock = sock_dir / "lsgd.sock"
        # Create a stale regular/dead file at socket path
        sock.write_text("stale")

        daemon, task, live_sock, _ = await _start_daemon(cfg, tmp_path)
        try:
            resp = await _query(live_sock, "ping")
            assert resp["pong"] is True

            # Attempting to start a second daemon on live socket must fail fast
            st2 = Storage(db_path=tmp_path / "daemon2.db")
            daemon2 = LSGDaemon(cfg, storage=st2, socket_path=live_sock, collectors=_noop_collectors())
            with pytest.raises(RuntimeError, match="already running"):
                await daemon2.serve()
            st2.close()
        finally:
            daemon._stop_event.set()
            await task

    asyncio.run(_run())


def test_daemon_clean_shutdown_marks_session(cfg, tmp_path):
    async def _run():
        with patch("lsg.recovery.tracker.read_boot_id", return_value="clean-boot-1"):
            daemon, task, _, st = await _start_daemon(cfg, tmp_path)
            daemon._stop_event.set()
            await task

        with Storage(db_path=tmp_path / "daemon.db") as st_reader:
            tracker = st_reader.get_state("session_tracker")
            assert tracker is not None
            assert tracker["clean_shutdown"] is True
            assert tracker["boot_id"] == "clean-boot-1"
            assert "stopped_at" in tracker

    asyncio.run(_run())


def test_query_daemon_handles_missing_and_corrupt_socket(tmp_path):
    missing = tmp_path / "nonexistent.sock"
    assert query_daemon("status") is None or True  # sanity
    with patch("lsg.ui.client.default_socket_path", return_value=missing):
        assert query_daemon("status") is None

    stale = tmp_path / "stale.sock"
    stale.write_text("not a socket")
    with patch("lsg.ui.client.default_socket_path", return_value=stale):
        assert query_daemon("status") is None


def test_daemon_subscribe_deep_snapshot_and_inspect_pid_rpc(cfg, tmp_path):
    from lsg.collectors.system import SystemCollector

    proc = tmp_path / "proc"
    sysf = tmp_path / "sys"
    proc.mkdir()
    (proc / "stat").write_text("cpu  100 0 50 850 0 0 0 0\ncpu0 100 0 50 850 0 0 0 0\nctxt 500\nprocs_running 1\n")
    (proc / "meminfo").write_text("MemTotal: 16000000 kB\nMemAvailable: 8000000 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n")
    (proc / "loadavg").write_text("0.25 0.25 0.25 1/100 10\n")
    (proc / "uptime").write_text("500.0 400.0\n")
    hw = sysf / "class/hwmon/hwmon0"
    hw.mkdir(parents=True)
    (hw / "name").write_text("coretemp\n")
    (hw / "temp1_input").write_text("60000\n")
    (hw / "temp1_label").write_text("Package id 0\n")
    (hw / "temp2_input").write_text("58000\n")
    (hw / "temp2_label").write_text("Core 0\n")
    cpu0 = sysf / "devices/system/cpu/cpu0"
    (cpu0 / "topology").mkdir(parents=True)
    (cpu0 / "topology/core_id").write_text("0\n")
    (cpu0 / "topology/core_cpus_list").write_text("0-1\n")
    (cpu0 / "cpufreq").mkdir(parents=True)
    (cpu0 / "cpufreq/scaling_cur_freq").write_text("2500000\n")

    # Also seed a synthetic process inside tmp proc for inspect_pid RPC
    pdir = proc / "31337"
    (pdir / "task/31337").mkdir(parents=True)
    (pdir / "fd").mkdir(parents=True)
    fields = ["0"] * 40
    fields[0] = "S"
    fields[1] = "1"
    fields[17] = "1"
    fields[19] = "999"
    fields[20] = "2048000"
    fields[21] = "100"
    fields[36] = "0"
    stat_line = "31337 (demo-proc) " + " ".join(fields) + "\n"
    (pdir / "stat").write_text(stat_line)
    (pdir / "task/31337/stat").write_text(stat_line)
    (pdir / "status").write_text("Uid:\t1000\t1000\t1000\t1000\nVmRSS:\t400 kB\n")
    (pdir / "cmdline").write_bytes(b"demo-proc\x00--serve\x00")

    async def _run():
        sys_col = SystemCollector(proc_root=proc, sys_root=sysf)
        st = Storage(db_path=tmp_path / "deep.db")
        sock = tmp_path / "run" / "lsgd.sock"
        daemon = LSGDaemon(
            cfg,
            storage=st,
            socket_path=sock,
            collectors=[sys_col.collect],
            proc_root=proc,
        )
        task = asyncio.create_task(daemon.serve())
        await asyncio.sleep(0)
        for _ in range(100):
            if sock.exists() and stat.S_ISSOCK(sock.stat().st_mode):
                try:
                    _, w = await asyncio.open_unix_connection(str(sock))
                    w.close()
                    await w.wait_closed()
                    break
                except OSError:
                    pass
            await asyncio.sleep(0.02)

        try:
            await asyncio.sleep(0.15)
            # Tier 0 status has deep=None
            st0 = await _query(sock, "status")
            assert st0["tier"] == 0
            assert st0["deep"] is None

            # Subscribe to Tier 2 hardware -> wakes daemon immediately & populates deep snapshot
            sub = await _query(sock, "subscribe", {"client_id": "hw-tab", "tier": 2, "scopes": ["hardware"]})
            assert sub["ok"] is True
            assert sub["tier"] == 2
            assert sub["scopes"] == ["hardware"]
            assert sub["poll_interval_sec"] == 1.0

            await asyncio.sleep(0.15)
            st2 = await _query(sock, "status")
            assert st2["tier"] == 2
            assert st2["deep"] is not None
            assert st2["deep"]["cores"][0]["kind"] == "P"
            assert st2["deep"]["cpus"][0]["freq_mhz"] == 2500.0
            assert st2["deep"]["scheduler"]["procs_running"] == 1

            # inspect_pid RPC works for valid and missing pids
            insp = await _query(sock, "inspect_pid", {"pid": 31337})
            assert insp["ok"] is True
            assert insp["identity"]["comm"] == "demo-proc"
            assert insp["memory"]["rss_kib"] == 400

            insp_miss = await _query(sock, "inspect_pid", {"pid": 999999})
            assert insp_miss["ok"] is False

            insp_bad = await _query(sock, "inspect_pid", {"pid": "notanint"})
            assert insp_bad["ok"] is False

            # End-to-end CLI commands against live socket + automatic tier 0 teardown
            from lsg import cli
            import io
            from contextlib import redirect_stdout

            await _query(sock, "subscribe", {"client_id": "hw-tab", "tier": 0})
            assert daemon.effective_tier() == 0

            buf_status = io.StringIO()
            with redirect_stdout(buf_status):
                rc_s = await asyncio.to_thread(cli.main, ["status", "--socket", str(sock), "--deep"])
            assert rc_s == 0
            st_cli = json.loads(buf_status.getvalue())
            assert st_cli["daemon_running"] is True
            assert st_cli["deep"]["cores"][0]["kind"] == "P"
            assert daemon.effective_tier() == 0

            buf_insp = io.StringIO()
            with redirect_stdout(buf_insp):
                rc_i = await asyncio.to_thread(cli.main, ["inspect", "--socket", str(sock), "31337"])
            assert rc_i == 0
            assert json.loads(buf_insp.getvalue())["identity"]["comm"] == "demo-proc"

            buf_watch = io.StringIO()
            with redirect_stdout(buf_watch):
                rc_w = await asyncio.to_thread(
                    cli.main,
                    ["watch", "--socket", str(sock), "--tier", "2", "--scopes", "hardware", "--count", "1", "--jsonl"],
                )
            assert rc_w == 0
            watch_tick = json.loads(buf_watch.getvalue().strip())
            assert watch_tick["deep"]["cpus"][0]["freq_mhz"] == 2500.0
            assert daemon.effective_tier() == 0
        finally:
            daemon._stop_event.set()
            await task

    asyncio.run(_run())


def test_daemon_procmon_graceful_degradation_and_end_to_end_rpcs(cfg, tmp_path):
    async def _run():
        # 1. Graceful degradation when procmon.sock is absent
        daemon_off, task_off, sock_off, _ = await _start_daemon(cfg, tmp_path / "off")
        try:
            await asyncio.sleep(0.1)
            st_off = await _query(sock_off, "status")
            assert st_off["ok"] is True
            assert st_off["procmon_connected"] is False
            assert isinstance(st_off["boot_id"], str) and st_off["boot_id"]
        finally:
            daemon_off._stop_event.set()
            await task_off

        # 2. Mock procmon Unix socket streaming lifecycle events -> LSGDaemon -> SQLite -> RPCs
        procmon_sock = tmp_path / "run_pm" / "procmon.sock"
        procmon_sock.parent.mkdir(parents=True, exist_ok=True)
        boot_id = "boot-e2e-90d"
        t0 = "2026-12-03T08:00:00+00:00"
        t1 = "2026-12-03T08:01:00+00:00"
        t2 = "2026-12-03T08:02:00+00:00"
        t3 = "2026-12-03T08:03:00+00:00"

        stream_events = [
            {"type": "boot_init", "boot_id": boot_id, "started_at": t0, "kernel": "7.0.0-test"},
            {
                "type": "proc_start",
                "data": {
                    "boot_id": boot_id, "pid": 100, "start_ticks": 10, "ppid": 1, "uid": 1000,
                    "comm": "bash", "exe": "/bin/bash", "cmdline": "bash", "cgroup_unit": "app.scope",
                    "started_at": t0, "peak_rss_kib": 4096, "thread_peak": 1,
                },
            },
            {
                "type": "proc_start",
                "data": {
                    "boot_id": boot_id, "pid": 500, "start_ticks": 50, "ppid": 100, "uid": 1000,
                    "comm": "sh", "exe": "/bin/sh", "cmdline": "sh", "cgroup_unit": "app.scope",
                    "started_at": t1, "peak_rss_kib": 2048, "thread_peak": 1,
                },
            },
            {
                "type": "proc_exec",
                "data": {
                    "boot_id": boot_id, "pid": 500, "start_ticks": 50, "ppid": 100, "uid": 1000,
                    "comm": "ollama", "exe": "/usr/local/bin/ollama", "cmdline": "ollama serve",
                    "cgroup_unit": "ollama.service", "started_at": t1, "peak_rss_kib": 32768, "thread_peak": 4,
                },
            },
            {
                "type": "proc_sample",
                "data": {
                    "boot_id": boot_id, "pid": 500, "start_ticks": 50, "ts": t2,
                    "state": "R", "cpu_pct": 18.5, "rss_kib": 65536, "num_threads": 6,
                },
            },
            {
                "type": "proc_exit",
                "data": {
                    "boot_id": boot_id, "pid": 500, "start_ticks": 50, "ppid": 100, "uid": 1000,
                    "comm": "ollama", "exe": "/usr/local/bin/ollama", "cmdline": "ollama serve",
                    "cgroup_unit": "ollama.service", "started_at": t1, "ended_at": t3, "exit_code": 0,
                    "peak_rss_kib": 65536, "thread_peak": 6,
                },
            },
        ]

        async def _mock_procmon(reader, writer):
            for ev in stream_events:
                writer.write((json.dumps(ev) + "\n").encode())
            await writer.drain()
            try:
                while not reader.at_eof():
                    data = await reader.read(1024)
                    if not data:
                        break
            except OSError:
                pass
            finally:
                writer.close()

        pm_srv = await asyncio.start_unix_server(_mock_procmon, path=str(procmon_sock))
        daemon, task, sock, st = await _start_daemon(cfg, tmp_path / "on", procmon_socket_path=procmon_sock)
        try:
            for _ in range(50):
                if daemon.procmon_connected:
                    break
                await asyncio.sleep(0.02)
            assert daemon.procmon_connected is True

            # Record an overlapping gpu_wake event during PID 500 lifetime
            st.record_event("gpu_wake", "INFO", "dGPU woke during ollama", ts=t2, data={"culprits": [{"pid": 500}]})

            st_live = await _query(sock, "status")
            assert st_live["procmon_connected"] is True

            await asyncio.sleep(0.1)

            boots_resp = await _query(sock, "boot_sessions", {"limit": 10})
            assert boots_resp["ok"] is True
            by_boot = {b["boot_id"]: b for b in boots_resp["boot_sessions"]}
            assert boot_id in by_boot
            assert by_boot[boot_id]["process_count"] == 2

            hist_resp = await _query(sock, "process_history", {"boot_id": boot_id, "comm": "ollama"})
            assert hist_resp["ok"] is True
            assert hist_resp["count"] == 1
            assert hist_resp["processes"][0]["peak_rss_kib"] == 65536
            assert hist_resp["processes"][0]["exit_code"] == 0

            # Parent timeline shows child PID 500
            parent_tl = await _query(sock, "process_timeline", {"boot_id": boot_id, "pid": 100})
            assert parent_tl["ok"] is True
            assert [c["pid"] for c in parent_tl["children"]] == [500]

            # Child timeline shows parent PID 100, sample, and overlapping gpu_wake event
            tl_resp = await _query(sock, "process_timeline", {"boot_id": boot_id, "pid": 500, "start_ticks": 50})
            assert tl_resp["ok"] is True
            assert tl_resp["instance"]["comm"] == "ollama"
            assert tl_resp["parent"]["pid"] == 100
            assert len(tl_resp["samples"]) == 1
            assert tl_resp["samples"][0]["cpu_pct"] == 18.5
            assert [e["category"] for e in tl_resp["overlapping_events"]] == ["gpu_wake"]

            # Missing timeline returns ok=False cleanly
            tl_miss = await _query(sock, "process_timeline", {"boot_id": boot_id, "pid": 999999})
            assert tl_miss["ok"] is False
        finally:
            daemon._stop_event.set()
            await task
            pm_srv.close()
            await pm_srv.wait_closed()

    asyncio.run(_run())
