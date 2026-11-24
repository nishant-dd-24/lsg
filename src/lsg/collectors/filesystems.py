from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from lsg.common.models import Reading, ReadingStatus


def parse_mountinfo(mountinfo_path: Path = Path("/proc/self/mountinfo")) -> dict[str, dict[str, Any]]:
    mounts: dict[str, dict[str, Any]] = {}
    try:
        for line in mountinfo_path.read_text().splitlines():
            left, sep, right = line.partition(" - ")
            if not sep:
                continue
            lparts = left.split()
            rparts = right.split()
            if len(lparts) < 6 or len(rparts) < 2:
                continue
            mp = (
                lparts[4]
                .replace("\\040", " ")
                .replace("\\011", "\t")
                .replace("\\012", "\n")
                .replace("\\134", "\\")
            )
            opts = lparts[5].split(",")
            fstype = rparts[0]
            source = rparts[1]
            mode = "ro" if "ro" in opts else ("rw" if "rw" in opts else "unknown")
            mounts[mp] = {"mountpoint": mp, "fstype": fstype, "source": source, "mode": mode}
    except OSError:
        pass
    return mounts


class FilesystemCollector:
    def __init__(self, watch_mounts: list[str], mountinfo_path: Path = Path("/proc/self/mountinfo")) -> None:
        self.watch_mounts = watch_mounts
        self.mountinfo_path = mountinfo_path

    def collect(self) -> list[Reading]:
        mounted = parse_mountinfo(self.mountinfo_path)
        readings: list[Reading] = []
        for mp in self.watch_mounts:
            slug = "root" if mp == "/" else mp.strip("/").replace("/", "_")
            info = mounted.get(mp)
            if not info:
                readings.append(
                    Reading(f"fs.{slug}.state", {"mountpoint": mp, "mounted": False}, ReadingStatus.UNAVAILABLE, "mountinfo", reason="not mounted")
                )
                continue
            try:
                st = os.statvfs(mp)
                total = st.f_blocks * st.f_frsize
                avail = st.f_bavail * st.f_frsize
                used = total - (st.f_bfree * st.f_frsize)
                used_pct = round(used / total * 100.0, 1) if total > 0 else 0.0
                free_gib = round(avail / (1024 ** 3), 2)
                readings.append(
                    Reading(
                        f"fs.{slug}.state",
                        {
                            "mountpoint": mp,
                            "mounted": True,
                            "fstype": info["fstype"],
                            "mode": info["mode"],
                            "used_pct": used_pct,
                            "free_gib": free_gib,
                        },
                        ReadingStatus.OK,
                        "mountinfo+statvfs",
                    )
                )
            except OSError as exc:
                readings.append(Reading(f"fs.{slug}.state", info, ReadingStatus.ERROR, "statvfs", reason=str(exc)))
        return readings
