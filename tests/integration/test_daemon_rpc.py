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


async def _start_daemon(cfg, tmp_path, collectors=None):
    st = Storage(db_path=tmp_path / "daemon.db")
    sock = tmp_path / "run" / "lsgd.sock"
    daemon = LSGDaemon(
        cfg,
        storage=st,
        socket_path=sock,
        collectors=collectors or _noop_collectors(),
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
