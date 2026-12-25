"""Tests for how much swap is used, by whom, and how fast memory moves there and back."""
from __future__ import annotations

import pytest

from lsg.collectors import system
from lsg.collectors.swap import PAGE_KIB, read_moved_pages, read_swap, read_swap_areas
from lsg.collectors.system import SystemCollector


@pytest.fixture
def proc(tmp_path):
    (tmp_path / "vmstat").write_text("nr_free_pages 1\npswpin 1000\npswpout 5000\nzswpin 7\n")
    (tmp_path / "swaps").write_text(
        "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n/my\\040swap.img  file\t\t8388604\t\t1024\t\t-1\n/dev/zram0  partition\t4194300\t\t0\t\t100\n")
    (tmp_path / "meminfo").write_text("MemTotal: 16777216 kB\nMemAvailable: 8388608 kB\nSwapTotal: 8388608 kB\nSwapFree: 6291456 kB\n")
    return tmp_path


def process(proc, pid, name, swap, command=""):
    (proc / str(pid)).mkdir()
    (proc / str(pid) / "status").write_text(f"Name:\t{name}\nState:\tS\n" + (f"VmSwap:\t{swap} kB\n" if swap is not None else ""))
    (proc / str(pid) / "cmdline").write_bytes(command.encode())


def test_what_is_in_swap(proc):
    process(proc, 10, "chrome", 300, "/opt/chrome\0--type=gpu\0")
    process(proc, 11, "chrome", 200)
    process(proc, 12, "gnome-session-b", 900, "/usr/libexec/gnome-session-binary\0")
    process(proc, 13, "MainThread", 400, "/usr/bin/node\0server.js\0")
    process(proc, 14, "bash", 0)
    process(proc, 15, "kthreadd", None)
    (proc / "16").mkdir()  # ended meanwhile
    swap = read_swap(proc)
    assert [(p["name"], p["processes"], p["swap_kib"]) for p in swap["programs"]] == [("gnome-session-binary", 1, 900), ("chrome", 2, 500), ("node", 1, 400)]
    assert [(a["path"], a["kind"], a["used_kib"]) for a in swap["areas"]] == [("/my swap.img", "file", 1024), ("/dev/zram0", "zram", 0)]
    assert (swap["in_kib"], swap["out_kib"]) == (1000 * PAGE_KIB, 5000 * PAGE_KIB)


def test_a_kernel_without_swap_counters(tmp_path):
    (tmp_path / "vmstat").write_text("nr_free_pages 1\n")
    assert read_moved_pages(tmp_path) is None and read_swap_areas(tmp_path) == []
    assert read_swap(tmp_path)["in_kib"] is None


def test_the_collector_reports_use_and_speed(proc, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(system.time, "monotonic", lambda: clock[0])
    collector = SystemCollector(proc_root=proc, sys_root=proc)

    def read():
        return {r.metric: (r.value, r.status.value) for r in collector.collect() if r.metric.startswith("swap.")}

    assert read() == {"swap.used_pct": (25.0, "OK"), "swap.used_gib": (2.0, "OK"), "swap.total_gib": (8.0, "OK"),
                      "swap.in_kib_s": (None, "UNAVAILABLE"), "swap.out_kib_s": (None, "UNAVAILABLE")}
    clock[0] += 2
    (proc / "vmstat").write_text("pswpin 1500\npswpout 5000\n")
    after = read()
    assert (after["swap.in_kib_s"], after["swap.out_kib_s"]) == ((250.0 * PAGE_KIB, "OK"), (0.0, "OK"))
