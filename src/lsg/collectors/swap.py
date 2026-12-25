"""What is in swap: the files and partitions it is kept in, and the programs whose memory was moved there."""
from __future__ import annotations

import os
from pathlib import Path, PurePath
from typing import Any

PAGE_KIB = os.sysconf("SC_PAGE_SIZE") // 1024


def read_moved_pages(proc_root: Path = Path("/proc")) -> tuple[int, int] | None:
    """Pages read back from swap and pages written to it since the computer started."""
    found: dict[str, int] = {}
    try:
        for line in (proc_root / "vmstat").read_text().splitlines():
            name, _, count = line.partition(" ")
            if name in ("pswpin", "pswpout"):
                found[name] = int(count)
    except (OSError, ValueError):
        return None
    return (found["pswpin"], found["pswpout"]) if len(found) == 2 else None


def read_swap_areas(proc_root: Path = Path("/proc")) -> list[dict[str, Any]]:
    areas = []
    try:
        lines = (proc_root / "swaps").read_text().splitlines()[1:]
    except OSError:
        return []
    for line in lines:
        try:
            path, kind, size, used, _priority = line.split()
            path = path.replace("\\040", " ")  # the kernel writes a space this way
            areas.append({"path": path, "kind": "zram" if path.startswith("/dev/zram") else kind, "size_kib": int(size), "used_kib": int(used)})
        except ValueError:
            continue
    return areas


def read_swapped_programs(proc_root: Path = Path("/proc")) -> list[dict[str, Any]]:
    """Programs with memory in swap, the largest first. Processes of the same program are added up."""
    programs: dict[str, dict[str, Any]] = {}
    for pdir in proc_root.iterdir():
        if not pdir.name.isdecimal():
            continue
        try:
            status = dict(line.split(":", 1) for line in (pdir / "status").read_text(errors="replace").splitlines() if ":" in line)
            kib = int(status.get("VmSwap", "0").split()[0])
            if kib <= 0:
                continue
            name = status["Name"].strip()
            if len(name) == 15 or name == "MainThread":  # cut short by the kernel, or what every Node.js program calls itself
                full = PurePath((pdir / "cmdline").read_bytes().split(b"\0")[0].decode(errors="replace")).name
                name = full if full and (name == "MainThread" or full.startswith(name)) else name
        except (OSError, ValueError, KeyError, IndexError):
            continue  # it ended meanwhile
        program = programs.setdefault(name, {"name": name, "processes": 0, "swap_kib": 0})
        program["processes"] += 1
        program["swap_kib"] += kib
    return sorted(programs.values(), key=lambda p: (-p["swap_kib"], p["name"]))


def read_swap(proc_root: Path = Path("/proc")) -> dict[str, Any]:
    moved = read_moved_pages(proc_root)
    return {
        "areas": read_swap_areas(proc_root),
        "programs": read_swapped_programs(proc_root),
        "in_kib": moved[0] * PAGE_KIB if moved else None,
        "out_kib": moved[1] * PAGE_KIB if moved else None,
    }
