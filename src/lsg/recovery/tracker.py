from __future__ import annotations

import platform
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from lsg.storage.db import Storage


def read_boot_id(proc_root: Path = Path("/proc")) -> str:
    try:
        return (proc_root / "sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return "unknown"


def check_and_update_boot_session(
    storage: Storage,
    current_boot_id: str | None = None,
    services_summary: dict[str, str] | None = None,
) -> dict[str, Any]:
    boot_id = current_boot_id or read_boot_id()
    prev = storage.get_state("session_tracker") or {}
    unclean = False
    report: dict[str, Any] | None = None

    prev_services = prev.get("services") or {}
    if not prev_services:
        prev_services = (storage.latest_readings().get("services.summary") or {}).get("value") or {}

    if prev and prev.get("boot_id") and prev.get("boot_id") != boot_id and not prev.get("clean_shutdown", True):
        unclean = True
        report = {
            "detected_at": datetime.now(timezone.utc).isoformat(),
            "previous_boot_id": prev.get("boot_id"),
            "current_boot_id": boot_id,
            "previous_last_seen": prev.get("last_seen"),
            "previous_services": prev_services,
            "current_services": services_summary or {},
        }
        storage.record_event(
            category="recovery",
            severity="WARN",
            message=f"Unclean shutdown detected (prev boot {str(prev.get('boot_id'))[:8]})",
            data=report,
        )
        storage.set_state("last_recovery_report", report)

    storage.record_boot_session(boot_id, kernel=platform.release())
    storage.set_state(
        "session_tracker",
        {
            "boot_id": boot_id,
            "clean_shutdown": False,
            "last_seen": datetime.now(timezone.utc).isoformat(),
            "services": services_summary or prev.get("services", {}),
        },
    )
    return {"unclean_shutdown": unclean, "boot_id": boot_id, "report": report}


def mark_clean_shutdown(storage: Storage, current_boot_id: str | None = None) -> None:
    cur = storage.get_state("session_tracker") or {}
    boot_id = current_boot_id or cur.get("boot_id") or read_boot_id()
    stopped_at = datetime.now(timezone.utc).isoformat()
    cur["boot_id"] = boot_id
    cur["clean_shutdown"] = True
    cur["stopped_at"] = stopped_at
    storage.set_state("session_tracker", cur)
    storage.end_boot_session(boot_id, ended_at=stopped_at, clean_shutdown=True)
