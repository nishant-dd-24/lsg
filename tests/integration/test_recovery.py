"""Integration tests for unclean shutdown recovery flow."""
from __future__ import annotations

import asyncio
from unittest.mock import patch

from lsg.common.models import Reading, ReadingStatus
from lsg.daemon.service import LSGDaemon
from lsg.recovery.tracker import check_and_update_boot_session, mark_clean_shutdown
from lsg.storage.db import Storage


def test_first_boot_no_unclean(tmp_path):
    st = Storage(db_path=tmp_path / "rec.db")
    r = check_and_update_boot_session(st, current_boot_id="boot-aaa")
    assert r["unclean_shutdown"] is False
    assert r["boot_id"] == "boot-aaa"
    st.close()


def test_same_boot_restart_not_unclean(tmp_path):
    """Systemd Restart=on-failure within the same boot_id must NOT flag unclean shutdown."""
    st = Storage(db_path=tmp_path / "rec.db")
    check_and_update_boot_session(st, current_boot_id="boot-bbb")
    r2 = check_and_update_boot_session(st, current_boot_id="boot-bbb")
    assert r2["unclean_shutdown"] is False
    st.close()


def test_new_boot_without_clean_shutdown_is_unclean(tmp_path):
    st = Storage(db_path=tmp_path / "rec.db")
    # Seed a cached services.summary reading from the previous boot
    st.record_reading(Reading("services.summary", {"ollama": "active"}, ReadingStatus.OK, "systemctl"))
    check_and_update_boot_session(st, current_boot_id="boot-ccc")

    r2 = check_and_update_boot_session(st, current_boot_id="boot-ddd")
    assert r2["unclean_shutdown"] is True
    assert r2["report"]["previous_boot_id"] == "boot-ccc"
    assert r2["report"]["current_boot_id"] == "boot-ddd"
    assert r2["report"]["previous_services"] == {"ollama": "active"}

    events = st.recent_events(limit=10)
    recovery_events = [e for e in events if e["category"] == "recovery"]
    assert len(recovery_events) == 1
    assert "unclean" in recovery_events[0]["message"].lower()

    report = st.get_state("last_recovery_report")
    assert report is not None
    assert report["previous_boot_id"] == "boot-ccc"
    st.close()


def test_clean_shutdown_then_new_boot_is_clean(tmp_path):
    st = Storage(db_path=tmp_path / "rec.db")
    check_and_update_boot_session(st, current_boot_id="boot-eee")
    mark_clean_shutdown(st, current_boot_id="boot-eee")

    tracker = st.get_state("session_tracker")
    assert tracker["clean_shutdown"] is True
    assert "stopped_at" in tracker

    r = check_and_update_boot_session(st, current_boot_id="boot-fff")
    assert r["unclean_shutdown"] is False
    st.close()


def test_multiple_unclean_then_clean_cycle(tmp_path):
    st = Storage(db_path=tmp_path / "rec.db")
    check_and_update_boot_session(st, current_boot_id="b1")
    assert check_and_update_boot_session(st, current_boot_id="b2")["unclean_shutdown"] is True
    mark_clean_shutdown(st, current_boot_id="b2")
    assert check_and_update_boot_session(st, current_boot_id="b3")["unclean_shutdown"] is False
    r4 = check_and_update_boot_session(st, current_boot_id="b4")
    assert r4["unclean_shutdown"] is True
    assert r4["report"]["previous_boot_id"] == "b3"
    st.close()


def test_daemon_serve_detects_unclean_previous_boot(cfg, tmp_path):
    """End-to-end daemon startup recovery flow when previous boot ended uncleanly."""
    async def _run():
        db_path = tmp_path / "recovery-daemon.db"
        with Storage(db_path=db_path) as st_seed:
            st_seed.set_state(
                "session_tracker",
                {
                    "boot_id": "crashed-boot-1234",
                    "clean_shutdown": False,
                    "last_seen": "2026-11-24T10:00:00+00:00",
                    "services": {"docker": "active"},
                },
            )

        st = Storage(db_path=db_path)
        sock = tmp_path / "lsgd.sock"
        daemon = LSGDaemon(
            cfg,
            storage=st,
            socket_path=sock,
            collectors=[lambda: [Reading("test.ok", 1, ReadingStatus.OK, "test")]],
        )
        with patch("lsg.recovery.tracker.read_boot_id", return_value="recovered-boot-5678"):
            task = asyncio.create_task(daemon.serve())
            for _ in range(100):
                if sock.exists():
                    break
                await asyncio.sleep(0.02)
            daemon._stop_event.set()
            await task

        with Storage(db_path=db_path) as st_check:
            report = st_check.get_state("last_recovery_report")
            assert report is not None
            assert report["previous_boot_id"] == "crashed-boot-1234"
            assert report["current_boot_id"] == "recovered-boot-5678"
            assert report["previous_services"] == {"docker": "active"}

            events = st_check.recent_events(limit=20)
            assert any(e["category"] == "recovery" and e["severity"] == "WARN" for e in events)

    asyncio.run(_run())
