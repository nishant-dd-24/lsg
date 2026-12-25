"""Headless unit tests for Phase 3 Run 2: View 4 History, View 5 Events/Workloads, Help overlay, and --offline mode."""
from __future__ import annotations

import curses
from datetime import datetime, timedelta, timezone
import subprocess
import sys
import time
from unittest.mock import patch

from lsg import cli
from lsg.storage.db import Storage
from lsg.tui.app import LsgTuiApp, build_help_lines, subscription_for_view
from lsg.tui.theme import TuiPalette
from lsg.tui.views_events import (
    EVENT_CATEGORIES,
    cycle_event_category,
    filter_events_by_category,
    format_gpu_wake_culprits,
    render_events_view,
)
from lsg.tui.views_history import (
    PROCMON_INACTIVE_HINT,
    build_history_query_params,
    build_timeline_lines,
    cycle_time_window,
    format_boot_subheader,
    render_history_view,
)
from lsg.tui.views_live import TuiState
from lsg.tui.widgets import ASCII_SPARK_BARS, UNICODE_SPARK_BARS, build_sparkline, format_exit_status


class FakeCursesWin:
    """In-memory curses window enforcing strict clipping & bottom-right guard."""

    def __init__(self, rows: int = 24, cols: int = 80) -> None:
        self.rows = rows
        self.cols = cols
        self.grid = [[" "] * cols for _ in range(rows)]
        self.calls: list[tuple[int, int, str, int]] = []

    def getmaxyx(self) -> tuple[int, int]:
        return self.rows, self.cols

    def erase(self) -> None:
        self.grid = [[" "] * self.cols for _ in range(self.rows)]

    def refresh(self) -> None:
        pass

    def addnstr(self, y: int, x: int, text: str, n: int, attr: int = 0) -> None:
        if y < 0 or y >= self.rows or x < 0 or x >= self.cols:
            raise curses.error("out of bounds")
        s = text[:n]
        if x + len(s) > self.cols:
            raise curses.error("line overflow")
        if y == self.rows - 1 and x + len(s) >= self.cols:
            raise curses.error("bottom-right cell write")
        self.calls.append((y, x, s, attr))
        for idx, ch in enumerate(s):
            self.grid[y][x + idx] = ch

    def text(self) -> str:
        return "\n".join("".join(row).rstrip() for row in self.grid)


def _palette() -> TuiPalette:
    # Distinct attributes so we can verify semantic color selection in tests
    return TuiPalette(
        normal=1,
        muted=2,
        accent=3,
        crimson=4,
        ok=5,
        warn=6,
        crit=7,
        steel=8,
        header=9,
        selected=10,
        badge_p=11,
        badge_e=12,
        contended=13,
        footer=14,
    )


def _wait_until(pred, timeout_sec: float = 1.0) -> None:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.005)
    raise AssertionError("Timed out waiting for async TUI worker")


def test_tui_history_and_events_zero_gtk_imports():
    code = (
        "import sys\n"
        "import lsg.tui, lsg.tui.theme, lsg.tui.widgets, lsg.tui.views_live, "
        "lsg.tui.views_history, lsg.tui.views_events, lsg.tui.app, lsg.cli\n"
        "for mod in ('gi', 'gi.repository.Gtk', 'gi.repository.GLib'):\n"
        "    assert mod not in sys.modules, f'Unexpected {mod} in sys.modules'\n"
    )
    proc = subprocess.run([sys.executable, "-W", "error", "-c", code], capture_output=True, text=True, timeout=10)
    assert proc.returncode == 0, proc.stderr


def test_view4_lease_demotion_and_zero_polling():
    assert subscription_for_view("inspector") == (2, ["hardware", "tasks"])
    assert subscription_for_view("history") == (1, [])
    assert subscription_for_view("events") == (1, [])

    calls: list[tuple[str, dict | None]] = []
    workload_calls: list[int] = []

    def fake_query(cmd, extra=None, timeout=2.0):
        calls.append((cmd, extra))
        if cmd == "status":
            return {"ok": True, "paused": False, "tier": 1, "scopes": [], "procmon_connected": False, "boot_id": "boot-1", "readings": {}, "deep": None}
        if cmd == "events":
            return {"ok": True, "events": []}
        if cmd == "boot_sessions":
            return {"ok": True, "boot_sessions": [{"boot_id": "boot-1", "started_at": "2026-12-03T08:00:00+00:00", "ended_at": None, "clean_shutdown": False, "kernel": "7.0.0", "process_count": 2}]}
        if cmd == "process_history":
            return {"ok": True, "processes": [], "count": 0}
        return {"ok": True}

    app = LsgTuiApp(
        initial_view="inspector",
        query_fn=fake_query,
        workloads_fn=lambda: (workload_calls.append(1), {"ollama_models": [], "docker": {}, "vms": []})[1],
    )
    app.poll_once(now_mono=10.0)
    assert [e for c, e in calls if c == "subscribe"][-1] == {"client_id": app.client_id, "tier": 2, "scopes": ["hardware", "tasks"]}

    # Switching from inspector (3) -> history (4) demotes lease to tier=1, scopes=[]
    app.handle_key(ord("4"))
    _wait_until(lambda: app.state.history.loaded and not app.state.history.loading_procs)
    assert app.state.active_view == "history"
    assert app.current_subscription() == (1, [])
    assert app.effective_poll_interval() == 1.5

    app.poll_once(now_mono=11.0)
    assert [e for c, e in calls if c == "subscribe"][-1] == {"client_id": app.client_id, "tier": 1, "scopes": []}

    # Subsequent periodic poll_once ticks while in History view must NEVER call history RPCs or workloads
    hist_rpcs_before = [c for c, _ in calls if c in ("boot_sessions", "process_history", "process_timeline")]
    assert hist_rpcs_before == ["boot_sessions", "process_history"]
    for t in (12.5, 14.0, 15.5, 17.0):
        app.poll_once(now_mono=t)
    hist_rpcs_after = [c for c, _ in calls if c in ("boot_sessions", "process_history", "process_timeline")]
    assert hist_rpcs_after == hist_rpcs_before
    assert workload_calls == []


def test_history_boot_picker_search_time_window_and_procmon_banner():
    ref_now = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)
    p1 = build_history_query_params("boot-a", "ollama", "24h", now=ref_now)
    assert p1["boot_id"] == "boot-a" and p1["comm"] == "ollama"
    assert p1["since"] == "2026-12-02T12:00:00+00:00"
    assert build_history_query_params(None, "4242", "7d", now=ref_now)["pid"] == 4242
    assert build_history_query_params(None, "ollama.service", "90d")["cgroup"] == "ollama.service"
    assert build_history_query_params(None, "/usr/bin/python3 app.py", "1h")["cmdline"] == "/usr/bin/python3 app.py"

    # Time window cycles 1h -> 24h -> 7d -> 30d -> 90d -> 1h
    w = "1h"
    seen_wins = [w]
    for _ in range(5):
        w = cycle_time_window(w)
        seen_wins.append(w)
    assert seen_wins == ["1h", "24h", "7d", "30d", "90d", "1h"]

    boots = [
        {"boot_id": "boot-cur-123456", "started_at": "2026-12-03T08:00:00+00:00", "ended_at": None, "clean_shutdown": False, "kernel": "7.0.0", "process_count": 5},
        {"boot_id": "boot-prev-abcdef", "started_at": "2026-12-02T18:00:00+00:00", "ended_at": "2026-12-02T22:00:00+00:00", "clean_shutdown": True, "kernel": "7.0.0", "process_count": 120},
    ]
    procs = [
        {
            "boot_id": "boot-cur-123456", "pid": 500, "start_ticks": 50, "ppid": 1, "uid": 1000,
            "comm": "ollama", "cmdline": "ollama serve", "cgroup_unit": "ollama.service",
            "started_at": "2026-12-03T08:01:00+00:00", "ended_at": "2026-12-03T08:05:00+00:00",
            "exit_code": 0, "peak_rss_kib": 131072, "cpu_user_ms": 2500, "cpu_sys_ms": 400,
            "io_read_bytes": 8192, "io_write_bytes": 1024,
        },
        {
            "boot_id": "boot-cur-123456", "pid": 501, "start_ticks": 90, "ppid": 500, "uid": 1000,
            "comm": "curl", "cmdline": "curl -f http://localhost", "cgroup_unit": "ollama.service",
            "started_at": "2026-12-03T08:02:00+00:00", "ended_at": "2026-12-03T08:02:00.200000+00:00",
            "exit_code": 137, "peak_rss_kib": 4096, "cpu_user_ms": 10, "cpu_sys_ms": 5,
            "io_read_bytes": 0, "io_write_bytes": 0,
        },
    ]

    rpc_log: list[tuple[str, dict | None]] = []

    def fake_query(cmd, extra=None, timeout=2.0):
        rpc_log.append((cmd, extra))
        if cmd == "boot_sessions":
            return {"ok": True, "boot_sessions": boots}
        if cmd == "process_history":
            return {"ok": True, "processes": procs, "count": len(procs)}
        return {"ok": True}

    app = LsgTuiApp(initial_view="overview", query_fn=fake_query)
    app.state.daemon_up = True
    app.state.status_data = {"procmon_connected": False, "boot_id": "boot-cur-123456", "readings": {}}

    # Enter View 4 -> triggers boot_sessions + process_history
    app.handle_key(ord("4"))
    _wait_until(lambda: app.state.history.loaded and not app.state.history.loading_procs)

    pal = _palette()
    win = FakeCursesWin(28, 110)
    app.render(win, pal)
    txt = win.text()
    assert PROCMON_INACTIVE_HINT in txt
    assert "All Boots (90d)" in txt
    assert "ollama" in txt and "curl" in txt

    # When procmon_connected=True, hint disappears
    app.state.status_data["procmon_connected"] = True
    win.erase()
    app.render(win, pal)
    assert PROCMON_INACTIVE_HINT not in win.text()

    # Check exit code color attributes (0 -> ok, 137 -> crit) both in helper & rendered cells
    assert format_exit_status(0, "2026-12-03T08:05:00+00:00") == ("0", "OK")
    assert format_exit_status(1, "2026-12-03T08:05:00+00:00") == ("1", "WARN")
    assert format_exit_status(137, "2026-12-03T08:05:00+00:00") == ("137", "CRIT")
    # Row 0 (ollama) is selected; row 1 (curl, exit 137) is unselected and rendered with palette.crit
    assert any(text.strip() == "137" and attr == pal.crit for _, _, text, attr in win.calls)
    # Move down with 'j' to row 1 (curl), then row 0 (ollama) becomes unselected and renders '0' with palette.ok
    app.handle_key(ord("j"))
    assert app.state.history.selected_idx == 1
    win.erase()
    win.calls.clear()
    app.render(win, pal)
    assert any(text.strip() == "0" and attr == pal.ok for _, _, text, attr in win.calls)
    app.handle_key(getattr(curses, "KEY_PPAGE", 339))
    assert app.state.history.selected_idx == 0
    app.handle_key(getattr(curses, "KEY_NPAGE", 338))
    assert app.state.history.selected_idx == 1
    app.handle_key(ord("k"))
    assert app.state.history.selected_idx == 0

    # Cycle boot with 'b' -> boot-cur-123456 -> boot-prev-abcdef -> None
    app.handle_key(ord("b"))
    _wait_until(lambda: not app.state.history.loading_procs)
    assert app.state.history.selected_boot_id == "boot-cur-123456"
    assert rpc_log[-1][0] == "process_history" and rpc_log[-1][1]["boot_id"] == "boot-cur-123456"
    sub_hdr = format_boot_subheader("boot-cur-123456", boots, current_boot_id="boot-cur-123456")
    assert "Boot: boot-cur-123" in sub_hdr and "ACTIVE" in sub_hdr and "5 procs" in sub_hdr

    app.handle_key(ord("b"))
    _wait_until(lambda: not app.state.history.loading_procs)
    assert app.state.history.selected_boot_id == "boot-prev-abcdef"
    sub_hdr_prev = format_boot_subheader("boot-prev-abcdef", boots, current_boot_id="boot-cur-123456")
    assert "clean" in sub_hdr_prev and "120 procs" in sub_hdr_prev

    # Open boot picker modal with 'B', move up, select All Boots (90d)
    app.handle_key(ord("B"))
    assert app.state.history.boot_modal_open is True
    win.erase()
    app.render(win, pal)
    assert "SELECT BOOT SESSION" in win.text()
    app.handle_key(ord("k"))
    app.handle_key(ord("k"))
    app.handle_key(10)
    _wait_until(lambda: not app.state.history.loading_procs)
    assert app.state.history.boot_modal_open is False
    assert app.state.history.selected_boot_id is None

    # Cycle time window 't': 90d -> 1h
    app.handle_key(ord("t"))
    _wait_until(lambda: not app.state.history.loading_procs)
    assert app.state.history.time_window == "1h"

    # Inline '/' search filter: '/ollama.service' + Enter -> cgroup query
    app.handle_key(ord("/"))
    for ch in "ollama.service":
        app.handle_key(ord(ch))
    app.handle_key(10)
    _wait_until(lambda: not app.state.history.loading_procs)
    assert rpc_log[-1][0] == "process_history" and rpc_log[-1][1]["cgroup"] == "ollama.service"

    # 'r' re-queries boot_sessions + process_history
    count_before = len(rpc_log)
    app.handle_key(ord("r"))
    _wait_until(lambda: not app.state.history.loading_procs and not app.state.history.loading_boots)
    assert [c for c, _ in rpc_log[count_before:]] == ["boot_sessions", "process_history"]

    # Narrow terminal resize-safety check (40x12 and 80x24)
    for rows, cols in ((12, 40), (24, 80)):
        nwin = FakeCursesWin(rows, cols)
        render_history_view(nwin, app.state, pal, 3, rows - 1, cols)


def test_history_lifecycle_detail_sparklines_lineage_stack_and_events():
    # Sparkline Unicode + ASCII fallback
    u_sp = build_sparkline([0.0, 25.0, 50.0, 100.0], min_val=0.0, max_val=100.0, utf8=True)
    a_sp = build_sparkline([0.0, 25.0, 50.0, 100.0], min_val=0.0, max_val=100.0, utf8=False)
    assert len(u_sp) == 4 and all(ch in UNICODE_SPARK_BARS for ch in u_sp)
    assert len(a_sp) == 4 and all(ch in ASCII_SPARK_BARS for ch in a_sp)
    assert u_sp[0] == "▁" and u_sp[-1] == "█"
    assert a_sp[0] == "_" and a_sp[-1] == "#"

    parent_proc = {
        "boot_id": "boot-1", "pid": 100, "start_ticks": 10, "ppid": 1, "uid": 1000,
        "comm": "systemd", "exe": "/lib/systemd/systemd", "cmdline": "systemd --user",
        "cgroup_unit": "init.scope", "started_at": "2026-12-03T07:59:00+00:00", "ended_at": None, "exit_code": None,
    }
    long_proc = {
        "boot_id": "boot-1", "pid": 500, "start_ticks": 50, "ppid": 100, "uid": 1000,
        "comm": "ollama", "exe": "/usr/local/bin/ollama", "cmdline": "ollama serve",
        "cgroup_unit": "ollama.service", "started_at": "2026-12-03T08:00:00+00:00",
        "ended_at": "2026-12-03T08:05:00+00:00", "exit_code": 0, "peak_rss_kib": 131072,
        "cpu_user_ms": 2500, "cpu_sys_ms": 400, "io_read_bytes": 8192, "io_write_bytes": 1024, "thread_peak": 6,
    }
    child_proc = {
        "boot_id": "boot-1", "pid": 501, "start_ticks": 90, "ppid": 500, "uid": 1000,
        "comm": "curl", "exe": "/usr/bin/curl", "cmdline": "curl -f http://localhost",
        "cgroup_unit": "ollama.service", "started_at": "2026-12-03T08:01:00+00:00",
        "ended_at": "2026-12-03T08:01:00.200000+00:00", "exit_code": 137, "peak_rss_kib": 4096,
        "cpu_user_ms": 10, "cpu_sys_ms": 5, "io_read_bytes": 0, "io_write_bytes": 0, "thread_peak": 1,
    }
    samples = [
        {"ts": "2026-12-03T08:01:00+00:00", "cpu_pct": 10.0, "rss_kib": 32768},
        {"ts": "2026-12-03T08:02:00+00:00", "cpu_pct": 50.0, "rss_kib": 65536},
        {"ts": "2026-12-03T08:03:00+00:00", "cpu_pct": 90.0, "rss_kib": 131072},
    ]
    wake_ev = {
        "id": 7, "ts": "2026-12-03T08:01:30+00:00", "category": "gpu_wake",
        "severity": "INFO", "metric": "gpu.runtime_status",
        "message": "dGPU woke from D3cold; culprits: ollama(500)",
        "data": {"culprits": [{"pid": 500, "comm": "ollama"}]},
    }
    thresh_ev = {
        "id": 8, "ts": "2026-12-03T08:02:30+00:00", "category": "threshold",
        "severity": "WARN", "metric": "gpu.temp_c",
        "message": "gpu.temp_c transitioned OK -> WARN (82°C)",
        "data": {},
    }

    timelines = {
        ("boot-1", 500, 50): {
            "ok": True, "boot_id": "boot-1", "pid": 500, "instance": long_proc,
            "parent": parent_proc, "children": [child_proc], "samples": samples,
            "overlapping_events": [wake_ev, thresh_ev],
        },
        ("boot-1", 501, 90): {
            "ok": True, "boot_id": "boot-1", "pid": 501, "instance": child_proc,
            "parent": long_proc, "children": [], "samples": [],
            "overlapping_events": [],
        },
        ("boot-1", 100, 10): {
            "ok": True, "boot_id": "boot-1", "pid": 100, "instance": parent_proc,
            "parent": None, "children": [long_proc], "samples": [],
            "overlapping_events": [],
        },
    }

    def fake_query(cmd, extra=None, timeout=2.0):
        if cmd == "boot_sessions":
            return {"ok": True, "boot_sessions": [{"boot_id": "boot-1", "started_at": "2026-12-03T07:59:00+00:00", "ended_at": None, "clean_shutdown": False, "process_count": 3}]}
        if cmd == "process_history":
            return {"ok": True, "processes": [long_proc, child_proc], "count": 2}
        if cmd == "process_timeline":
            return timelines[(extra["boot_id"], extra["pid"], extra.get("start_ticks"))]
        return {"ok": True}

    app = LsgTuiApp(initial_view="history", query_fn=fake_query)
    app.trigger_refresh_history(reload_boots=True)
    _wait_until(lambda: app.state.history.loaded and not app.state.history.loading_procs)

    # Press Enter on first row (PID 500 ollama) -> opens Detail View
    app.handle_key(10)
    _wait_until(lambda: not app.state.history.detail_loading)
    assert app.state.history.detail_open is True
    assert app.state.history.detail_target == ("boot-1", 500, 50)

    pal = _palette()
    win = FakeCursesWin(36, 110)
    app.render(win, pal)
    detail_txt = win.text()
    assert "ollama" in detail_txt and "ollama.service" in detail_txt
    assert "[p] Parent: systemd" in detail_txt
    assert "[1] curl" in detail_txt
    assert "gpu_wake" in detail_txt and "threshold" in detail_txt
    assert any(ch in detail_txt for ch in UNICODE_SPARK_BARS)

    # Press '1' to jump directly to child #1 (PID 501 curl) -> pushes (boot-1, 500, 50) onto nav_stack
    app.handle_key(ord("1"))
    _wait_until(lambda: not app.state.history.detail_loading)
    assert app.state.history.detail_target == ("boot-1", 501, 90)
    assert app.state.history.nav_stack == [("boot-1", 500, 50)]
    win.erase()
    app.render(win, pal)
    child_txt = win.text()
    assert "curl" in child_txt and "exit_code=137" in child_txt
    assert "No 60s checkpoint samples recorded" in child_txt

    # Press Backspace -> pops back to PID 500
    app.handle_key(getattr(curses, "KEY_BACKSPACE", 263))
    _wait_until(lambda: not app.state.history.detail_loading)
    assert app.state.history.detail_target == ("boot-1", 500, 50)
    assert app.state.history.nav_stack == []

    # Press 'p' to jump to Parent (PID 100 systemd) -> pushes PID 500 onto nav_stack
    app.handle_key(ord("p"))
    _wait_until(lambda: not app.state.history.detail_loading)
    assert app.state.history.detail_target == ("boot-1", 100, 10)
    assert app.state.history.nav_stack == [("boot-1", 500, 50)]

    # Press Backspace back to PID 500, then test Tab + Enter child jump, then Backspace + Esc
    app.handle_key(127)
    _wait_until(lambda: not app.state.history.detail_loading)
    assert app.state.history.detail_target == ("boot-1", 500, 50)
    app.handle_key(9)  # Tab cycles child selection
    app.handle_key(10)  # Enter jumps to selected child (PID 501)
    _wait_until(lambda: not app.state.history.detail_loading)
    assert app.state.history.detail_target == ("boot-1", 501, 90)
    app.handle_key(127)
    _wait_until(lambda: not app.state.history.detail_loading)
    assert app.state.history.detail_target == ("boot-1", 500, 50)
    app.handle_key(27)
    assert app.state.history.detail_open is False

    # Pure build_timeline_lines ASCII fallback check
    ascii_lines = "\n".join(
        t for _, t in build_timeline_lines(timelines[("boot-1", 500, 50)], pid=500, width=90, utf8=False)
    )
    assert any(ch in ascii_lines for ch in ASCII_SPARK_BARS)
    assert not any(ch in ascii_lines for ch in UNICODE_SPARK_BARS)


def test_view5_events_category_filter_culprits_and_on_demand_workloads():
    assert EVENT_CATEGORIES == ("ALL", "gpu_wake", "threshold", "daemon", "recovery")
    cat = "ALL"
    cycled = [cat]
    for _ in range(5):
        cat = cycle_event_category(cat)
        cycled.append(cat)
    assert cycled == ["ALL", "gpu_wake", "threshold", "daemon", "recovery", "ALL"]

    events = [
        {
            "id": 3, "ts": "2026-12-03T10:02:00+00:00", "category": "gpu_wake", "severity": "INFO",
            "metric": "gpu.runtime_status", "message": "dGPU woke from D3cold",
            "data": {"started_at": "2026-12-03T10:02:00+00:00", "culprits": [{"pid": 305, "comm": "ollama", "vram_mib": 2048, "devices": ["/dev/nvidia0"], "cmdline": "ollama serve"}]},
        },
        {
            "id": 2, "ts": "2026-12-03T10:01:00+00:00", "category": "threshold", "severity": "WARN",
            "metric": "cpu.temp_c", "message": "cpu.temp_c transitioned OK -> WARN", "data": {},
        },
        {
            "id": 1, "ts": "2026-12-03T10:00:00+00:00", "category": "daemon", "severity": "INFO",
            "metric": "", "message": "LSG daemon started", "data": {},
        },
    ]
    assert len(filter_events_by_category(events, "ALL")) == 3
    assert [e["id"] for e in filter_events_by_category(events, "gpu_wake")] == [3]
    assert [e["id"] for e in filter_events_by_category(events, "threshold")] == [2]
    assert any("PID 305 ollama" in line and "/dev/nvidia0" in line for line in format_gpu_wake_culprits(events[0], events))

    wl_calls = []
    event_limits = []

    def fake_workloads():
        wl_calls.append(1)
        return {
            "ollama_models": [{"name": "qwen2.5:7b", "vram_mib": 4096}],
            "docker": {"available": True, "containers": [{"id": "c1", "name": "api", "status": "Up 1h", "image": "app"}]},
            "vms": [
                {"name": "ubuntu-dev", "kind": "KVM", "state": "running", "pid": 77},
                {"name": "win11", "kind": "libvirt", "state": "off", "pid": None},
            ],
        }

    def fake_query(cmd, extra=None, timeout=2.0):
        if cmd == "events":
            event_limits.append(extra["limit"])
            return {"ok": True, "events": events}
        if cmd == "status":
            return {"ok": True, "readings": {"gpu.processes": {"value": [{"pid": 305, "name": "ollama", "type": "C", "mib": 2048}], "status": "OK"}}}
        return {"ok": True}

    app = LsgTuiApp(initial_view="overview", query_fn=fake_query, workloads_fn=fake_workloads)
    # Staying on Overview/Hardware/Inspector/History never calls workloads_fn
    app.poll_once(now_mono=1.0)
    app.handle_key(ord("2"))
    app.poll_once(now_mono=2.0)
    assert wl_calls == []
    assert event_limits == [40, 40]

    # Switching to View 5 loads events(limit=100) + on-demand workloads
    app.handle_key(ord("5"))
    _wait_until(lambda: app.state.events_view.loaded and app.state.events_view.workloads_loaded)
    assert len(wl_calls) == 1
    assert event_limits[-1] == 100

    pal = _palette()
    win = FakeCursesWin(24, 100)
    app.render(win, pal)
    txt = win.text()
    assert "Filter [f]: ALL" in txt
    assert "PID 305 ollama" in txt  # expanded culprit details for selected row #0 (gpu_wake)
    assert "qwen2.5:7b" in txt
    assert "api [Up 1h]" in txt
    assert "ubuntu-dev" in txt

    # Press 'f' to cycle ALL -> gpu_wake -> threshold -> daemon -> recovery -> ALL
    app.handle_key(ord("f"))
    assert app.state.events_view.category_filter == "gpu_wake"
    app.handle_key(ord("f"))
    assert app.state.events_view.category_filter == "threshold"
    win.erase()
    app.render(win, pal)
    t_txt = win.text()
    assert "Filter [f]: threshold" in t_txt
    assert "cpu.temp_c transitioned OK -> WARN" in t_txt
    assert "Culprit (" not in t_txt

    # Cycle back to ALL, verify moving selection off gpu_wake hides culprit, and back onto gpu_wake expands it
    for _ in range(3):
        app.handle_key(ord("f"))
    assert app.state.events_view.category_filter == "ALL"
    app.handle_key(ord("j"))  # move to threshold row
    win.erase()
    app.render(win, pal)
    assert "Culprit (" not in win.text()
    app.handle_key(ord("k"))  # move back to gpu_wake row
    win.erase()
    app.render(win, pal)
    assert "Culprit (" in win.text() and "PID 305 ollama" in win.text()

    # 'r' on View 5 refreshes events + workloads on demand
    app.handle_key(ord("r"))
    _wait_until(lambda: len(wl_calls) == 2)

    # Narrow 40x12 render check
    nwin = FakeCursesWin(12, 40)
    render_events_view(nwin, app.state, pal, 3, 11, 40)


def test_cli_offline_flag_and_temp_sqlite_storage_forensics(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    # 1. CLI --offline flag defaults to view="history", or respects explicit --view events
    seen_calls = []

    def fake_run_tui(initial_view="overview", interval=None, offline=False):
        seen_calls.append((initial_view, interval, offline))
        return 0

    with patch("lsg.tui.app.run_tui", side_effect=fake_run_tui):
        assert cli.main(["tui", "--offline"]) == 0
        assert cli.main(["tui", "--offline", "--view", "events", "--interval", "3.0"]) == 0
    assert seen_calls == [
        ("history", None, True),
        ("events", 3.0, True),
    ]

    # 2. Seed a real temporary SQLite Storage DB with boots, processes, samples, and events
    t0 = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    t1 = (datetime.now(timezone.utc) - timedelta(hours=2, minutes=58)).isoformat()
    t2 = (datetime.now(timezone.utc) - timedelta(hours=2, minutes=55)).isoformat()

    with Storage() as st:
        st.upsert_boot_session("boot-offline-999", started_at=t0, ended_at=t2, clean_shutdown=False, kernel="7.0.0-offline")
        st.upsert_process_instances([
            {
                "boot_id": "boot-offline-999", "pid": 10, "start_ticks": 1, "ppid": 1, "uid": 0,
                "comm": "systemd", "exe": "/sbin/init", "cmdline": "/sbin/init",
                "cgroup_unit": "init.scope", "started_at": t0,
            },
            {
                "boot_id": "boot-offline-999", "pid": 888, "start_ticks": 42, "ppid": 10, "uid": 1000,
                "comm": "llama-server", "exe": "/usr/local/bin/llama-server", "cmdline": "llama-server -m model.gguf",
                "cgroup_unit": "llm.service", "started_at": t1, "ended_at": t2, "exit_code": 137,
                "peak_rss_kib": 524288, "cpu_user_ms": 12000, "cpu_sys_ms": 1500,
                "io_read_bytes": 1048576, "io_write_bytes": 4096, "thread_peak": 8,
            },
        ])
        st.record_process_samples([
            {"boot_id": "boot-offline-999", "pid": 888, "start_ticks": 42, "ts": t1, "state": "R", "cpu_pct": 25.0, "rss_kib": 262144, "num_threads": 6},
            {"boot_id": "boot-offline-999", "pid": 888, "start_ticks": 42, "ts": t2, "state": "R", "cpu_pct": 85.0, "rss_kib": 524288, "num_threads": 8},
        ])
        st.record_event(
            category="gpu_wake",
            severity="INFO",
            metric="gpu.runtime_status",
            message="dGPU woke from D3cold; culprits: llama-server(888)",
            data={"culprits": [{"pid": 888, "comm": "llama-server"}]},
            ts=t1,
        )

    # Ensure zero daemon socket calls occur in --offline mode
    daemon_calls = []

    def fail_if_called(cmd, extra=None, timeout=2.0):
        daemon_calls.append((cmd, extra))
        raise AssertionError(f"Daemon query {cmd} must not be called in --offline mode")

    app = LsgTuiApp(
        initial_view="history",
        query_fn=fail_if_called,
        offline=True,
        workloads_fn=lambda: {"ollama_models": [], "docker": {"available": False}, "vms": []},
    )
    assert app.current_subscription() == (0, [])
    app.poll_once()
    app.trigger_refresh_history(reload_boots=True)
    _wait_until(lambda: app.state.history.loaded and not app.state.history.loading_procs)
    assert daemon_calls == []
    assert app.state.history.source_mode == "sqlite"
    assert app.state.history.boots[0]["boot_id"] == "boot-offline-999"
    assert {p["pid"] for p in app.state.history.processes} == {10, 888}

    # Render History offline (procmon inactive hint must NOT appear when offline)
    pal = _palette()
    win = FakeCursesWin(24, 100)
    app.render(win, pal)
    htxt = win.text()
    assert "llama-server" in htxt
    assert PROCMON_INACTIVE_HINT not in htxt
    assert "offline DB" in htxt

    # Open PID 888 Detail View directly from temp SQLite DB
    idx_888 = [p["pid"] for p in app.state.history.processes].index(888)
    app.state.history.selected_idx = idx_888
    app.handle_key(10)
    _wait_until(lambda: not app.state.history.detail_loading)
    assert app.state.history.detail_open is True
    win.erase()
    app.render(win, pal)
    dtxt = win.text()
    assert "llama-server" in dtxt and "exit_code=137" in dtxt
    assert "[p] Parent: systemd" in dtxt
    assert "gpu_wake" in dtxt

    # Close Detail View & switch to View 5 Events offline -> reads from SQLite Storage
    app.handle_key(27)
    app.handle_key(ord("5"))
    _wait_until(lambda: app.state.events_view.loaded and not app.state.events_view.loading_events)
    assert app.state.events_view.source_mode == "sqlite"
    assert len(app.state.events_view.events) == 1
    win.erase()
    app.render(win, pal)
    assert "llama-server(888)" in win.text()

    # Shutdown in offline mode never sends subscribe(tier=0)
    app.shutdown()
    assert daemon_calls == []

    # 3. Also test non-offline stopped-daemon transparent fallback (query_fn returning None)
    app_fallback = LsgTuiApp(
        initial_view="overview",
        query_fn=lambda cmd, extra=None, timeout=2.0: None,
        offline=False,
        workloads_fn=lambda: {"ollama_models": [], "docker": {"available": False}, "vms": []},
    )
    app_fallback.handle_key(ord("4"))
    _wait_until(lambda: app_fallback.state.history.loaded and not app_fallback.state.history.loading_procs)
    assert app_fallback.state.history.source_mode == "sqlite"
    assert any(p["pid"] == 888 for p in app_fallback.state.history.processes)

    app_fallback.handle_key(ord("5"))
    _wait_until(lambda: app_fallback.state.events_view.loaded and not app_fallback.state.events_view.loading_events)
    assert app_fallback.state.events_view.source_mode == "sqlite"
    assert len(app_fallback.state.events_view.events) == 1


def test_help_overlay_toggle_scroll_and_narrow_render():
    help_txt = "\n".join(line for _, line in build_help_lines())
    assert "VIEW 4" in help_txt and "VIEW 5" in help_txt and "Backspace" in help_txt

    app = LsgTuiApp(initial_view="overview", offline=True)
    pal = _palette()
    app.handle_key(ord("?"))
    assert app.state.help_open is True

    for rows, cols in ((12, 40), (24, 80), (40, 140)):
        win = FakeCursesWin(rows, cols)
        app.render(win, pal)
        assert "LSG TUI KEYBINDINGS" in win.text()

    app.handle_key(ord("j"))
    assert app.state.help_scroll >= 0
    app.handle_key(27)
    assert app.state.help_open is False
