"""Headless unit tests for stdlib curses TUI engine, widgets, views, leases, and CLI."""
from __future__ import annotations

import curses
import os
import subprocess
import sys
import time
from unittest.mock import patch

from lsg import cli
from lsg.tui.app import LsgTuiApp, run_tui, subscription_for_view
from lsg.tui.theme import TuiPalette, init_theme
from lsg.tui.views_live import (
    TuiState,
    build_inspect_lines,
    render_hardware_view,
    render_inspector_view,
    render_overview_view,
)
from lsg.tui.widgets import (
    draw_bar,
    draw_footer,
    draw_header,
    format_bytes,
    format_duration,
    safe_addstr,
    truncate_middle,
)


class FakeCursesWin:
    """In-memory curses window buffer enforcing strict bounds & bottom-right guard."""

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


def _mono_palette() -> TuiPalette:
    return TuiPalette(0, 0, 1, 1, 0, 1, 1, 0, 1, 1, 1, 0, 1, 1)


def test_tui_imports_zero_gtk_or_glib():
    code = (
        "import sys\n"
        "import lsg.tui.theme, lsg.tui.widgets, lsg.tui.views_live, lsg.tui.app, lsg.cli\n"
        "for mod in ('gi', 'gi.repository.Gtk', 'gi.repository.GLib'):\n"
        "    assert mod not in sys.modules, f'Unexpected {mod} in sys.modules'\n"
    )
    proc = subprocess.run([sys.executable, "-W", "error", "-c", code], capture_output=True, text=True, timeout=10)
    assert proc.returncode == 0, proc.stderr


def test_theme_fallbacks_without_colors_and_8color():
    with patch("lsg.tui.theme.curses.has_colors", return_value=False):
        pal_mono = init_theme()
        assert pal_mono.muted == curses.A_DIM

    with (
        patch("lsg.tui.theme.curses.has_colors", return_value=True),
        patch("lsg.tui.theme.curses.start_color"),
        patch("lsg.tui.theme.curses.use_default_colors"),
        patch("lsg.tui.theme.curses.init_pair") as mock_pair,
        patch("lsg.tui.theme.curses.color_pair", side_effect=lambda i: i * 10),
        patch("lsg.tui.theme.curses.COLORS", 8, create=True),
    ):
        pal_8 = init_theme()
        assert pal_8.ok == (40 | curses.A_BOLD)
        mock_pair.assert_any_call(4, curses.COLOR_GREEN, -1)

    with (
        patch("lsg.tui.theme.curses.has_colors", return_value=True),
        patch("lsg.tui.theme.curses.start_color"),
        patch("lsg.tui.theme.curses.use_default_colors"),
        patch("lsg.tui.theme.curses.init_pair") as mock_pair256,
        patch("lsg.tui.theme.curses.color_pair", side_effect=lambda i: i * 10),
        patch("lsg.tui.theme.curses.COLORS", 256, create=True),
    ):
        pal_256 = init_theme()
        assert pal_256.crimson == (30 | curses.A_BOLD)
        mock_pair256.assert_any_call(3, 167, -1)


def test_safe_addstr_bounds_and_widgets_across_terminal_sizes():
    for rows, cols in ((12, 40), (24, 80), (40, 140)):
        win = FakeCursesWin(rows, cols)
        pal = _mono_palette()
        # Out-of-bounds, negative coords, and bottom-right line overflow must never raise
        safe_addstr(win, -1, 0, "skip")
        safe_addstr(win, rows, 0, "skip")
        safe_addstr(win, 0, cols + 5, "skip")
        safe_addstr(win, 2, -3, "abcdef", 0)
        assert "".join(win.grid[2][:3]) == "def"
        safe_addstr(win, rows - 1, 0, "X" * (cols + 20), 0)
        assert win.grid[rows - 1][cols - 1] == " "

        draw_header(win, "inspector", {"daemon_up": True, "tier": 2, "scopes": ["hardware", "tasks"], "socket_label": "remote.sock", "gpu_pill_text": "dGPU D3cold", "gpu_pill_status": "SUSPENDED"}, pal)
        draw_bar(win, 4, 2, 12, 50.0, pal.ok, pal.muted, utf8=True)
        assert "█" in "".join(win.grid[4])
        draw_bar(win, 5, 2, 10, 50.0, pal.ok, pal.muted, utf8=False)
        assert "#" in "".join(win.grid[5]) and "-" in "".join(win.grid[5])
        draw_footer(win, "1-5:Views q:Quit", pal, status_msg="offline")

    assert format_bytes(None) == "—"
    assert format_bytes(2048) == "2.0 KiB"
    assert format_bytes(5 * 1024 * 1024) == "5.0 MiB"
    assert format_duration(3665) == "1h 1m"
    assert len(truncate_middle("/very/long/path/to/some/executable/binary", 18)) <= 18


def test_tui_scoped_lease_view_switch_heartbeat_and_tier0_teardown():
    assert subscription_for_view("overview") == (1, [])
    assert subscription_for_view("hardware") == (2, ["hardware"])
    assert subscription_for_view("inspector") == (2, ["hardware", "tasks"])
    assert subscription_for_view("history") == (1, [])
    assert subscription_for_view("events") == (1, [])

    calls = []

    def fake_query(cmd, extra=None, timeout=2.0):
        calls.append((cmd, extra))
        if cmd == "status":
            return {"ok": True, "paused": False, "tier": 2, "scopes": ["hardware"], "readings": {}, "deep": None}
        if cmd == "events":
            return {"ok": True, "events": []}
        return {"ok": True}

    app = LsgTuiApp(initial_view="overview", query_fn=fake_query)
    # Initial poll sends Tier 1 subscribe
    app.poll_once(now_mono=100.0)
    assert calls[0] == ("subscribe", {"client_id": app.client_id, "tier": 1, "scopes": []})
    assert app.effective_poll_interval() == 1.5

    # Switch to Hardware -> immediate subscribe on next poll at Tier 2 ["hardware"] & 1.0s cadence
    app.handle_key(ord("2"))
    assert app.state.active_view == "hardware"
    assert app.effective_poll_interval() == 1.0
    app.poll_once(now_mono=101.0)
    sub_hw = [e for c, e in calls if c == "subscribe"][-1]
    assert sub_hw == {"client_id": app.client_id, "tier": 2, "scopes": ["hardware"]}

    # Heartbeat renews after >= 5s
    sub_count_before = len([c for c, _ in calls if c == "subscribe"])
    app.poll_once(now_mono=103.0)
    assert len([c for c, _ in calls if c == "subscribe"]) == sub_count_before
    app.poll_once(now_mono=106.5)
    assert len([c for c, _ in calls if c == "subscribe"]) == sub_count_before + 1

    # Switch to Inspector -> Tier 2 ["hardware", "tasks"]
    app.handle_key(ord("3"))
    app.poll_once(now_mono=107.0)
    sub_insp = [e for c, e in calls if c == "subscribe"][-1]
    assert sub_insp == {"client_id": app.client_id, "tier": 2, "scopes": ["hardware", "tasks"]}

    # Quit sends tier=0 unsubscribe
    assert app.handle_key(ord("q")) is False
    app.shutdown()
    sub_end = [e for c, e in calls if c == "subscribe"][-1]
    assert sub_end == {"client_id": app.client_id, "tier": 0, "scopes": []}


def test_views_overview_and_hardware_deep_and_none():
    pal = _mono_palette()
    # 1. Offline / deep=None renders gracefully across 40x12 and 80x24
    for rows, cols in ((12, 40), (24, 80)):
        win = FakeCursesWin(rows, cols)
        st_off = TuiState(client_id="c1", daemon_up=False, last_error="socket missing", status_data={"readings": {}, "deep": None})
        render_overview_view(win, st_off, pal, 3, rows - 1, cols)
        assert "Daemon unreachable" in win.text()
        win.erase()
        render_hardware_view(win, st_off, pal, 3, rows - 1, cols)
        assert "Waiting for Tier 2 hardware telemetry" in win.text()

    # 2. Live deep Hardware P/E cores, logical CPUs, C-states, and Overview fans/D3cold
    win = FakeCursesWin(40, 140)
    deep = {
        "tier": 2,
        "scopes": ["hardware", "tasks"],
        "fans": {"cpu_rpm": 1900, "gpu_rpm": 2100},
        "cores": [
            {"core_id": 0, "label": "Core 0", "kind": "P", "temp_c": 66.0, "crit_alarm": False, "source": "/sys/class/hwmon/hwmon7/temp2_input"},
            {"core_id": 24, "label": "Core 24", "kind": "E", "temp_c": 85.0, "crit_alarm": False, "source": "/sys/class/hwmon/hwmon7/temp6_input"},
        ],
        "cpus": [
            {"cpu_id": 0, "kind": "P", "util_pct": 55.0, "freq_mhz": 3800.0, "cstate_pct": {"C0": 25.0, "POLL": 5.0, "C1_ACPI": 20.0, "C3_ACPI": 50.0}, "runnable_threads": 2},
            {"cpu_id": 1, "kind": "E", "util_pct": 12.0, "freq_mhz": 2400.0, "cstate_pct": {"C0": 15.0, "POLL": 0.0, "C1_ACPI": 15.0, "C3_ACPI": 70.0}, "runnable_threads": 0},
        ],
    }
    readings = {
        "cpu.temp_c": {"value": 64.0, "status": "OK"},
        "cpu.util_pct": {"value": 28.0, "status": "OK"},
        "gpu.temp_c": {"value": None, "status": "SUSPENDED"},
        "fan.cpu_rpm": {"value": 1900, "status": "OK"},
        "fan.gpu_rpm": {"value": 2100, "status": "OK"},
        "memory.used_pct": {"value": 42.0, "status": "OK"},
        "memory.used_gib": {"value": 6.4, "status": "OK"},
        "memory.total_gib": {"value": 15.3, "status": "OK"},
        "nvme.temp_c": {"value": 44.0, "status": "OK"},
        "swap.used_pct": {"value": 25.0, "status": "OK"},
        "swap.used_gib": {"value": 2.0, "status": "OK"},
        "swap.total_gib": {"value": 8.0, "status": "OK"},
        "swap.in_kib_s": {"value": 2048.0, "status": "OK"},
        "swap.out_kib_s": {"value": 0.0, "status": "OK"},
        "system.load_1m": {"value": 0.45, "status": "OK"},
        "system.uptime_sec": {"value": 3660, "status": "OK"},
    }
    st_live = TuiState(client_id="c1", daemon_up=True, status_data={"readings": readings, "deep": deep}, events=[])
    render_overview_view(win, st_live, pal, 3, 39, 140)
    ov_txt = win.text()
    assert "D3cold" in ov_txt and "1900 RPM" in ov_txt
    assert "25.0% (2.0/8.0 GiB)" in ov_txt and "In: 2.0 MiB/s   Out: 0 KiB/s" in ov_txt and "NVMe: 44" in ov_txt

    win.erase()
    render_hardware_view(win, st_live, pal, 3, 39, 140)
    hw_txt = win.text()
    assert "P-Cores (1):" in hw_txt
    assert "E-Cores (1):" in hw_txt
    assert "Core 0" in hw_txt and "Core 24" in hw_txt
    assert "/sys/class/hwmon/hwmon7/temp*_input" in hw_txt
    assert "3800M" in hw_txt and "C0:20.0%" in hw_txt


def test_inspector_filter_sort_clamping_and_inspect_modal():
    procs = [
        {"pid": 200, "comm": "python3", "state": "S", "cpu_id": 0, "threads": 2, "rss_kib": 40960, "cmdline": "python3 app.py"},
        {"pid": 101, "comm": "worker", "state": "R", "cpu_id": 1, "threads": 8, "rss_kib": 10240, "cmdline": "worker --fast"},
        {"pid": 305, "comm": "ollama", "state": "S", "cpu_id": 2, "threads": 12, "rss_kib": 204800, "cmdline": "ollama serve"},
    ]
    inspect_map = {
        101: {
            "ok": True, "pid": 101,
            "identity": {"pid": 101, "ppid": 1, "uid": 1000, "comm": "worker", "exe": "/usr/bin/worker", "cmdline": "worker --fast", "cgroup": "0::/user.slice", "source": "/proc/101/stat"},
            "scheduler": {"state": "R", "wchan": "0", "last_cpu": 1, "num_threads": 8, "nice": 0, "voluntary_ctxt_switches": 12, "nonvoluntary_ctxt_switches": 3, "source": "/proc/101/stat"},
            "memory": {"rss_kib": 10240, "pss_kib": 8192, "swap_kib": 0, "vsize_kib": 40960, "source": "/proc/101/smaps_rollup"},
            "io": {"rchar": 1024, "wchar": 512, "read_bytes": 4096, "write_bytes": 0, "source": "/proc/101/io"},
            "fds": {"count": 1, "sample": [{"fd": "3", "target": "/dev/nvidia0"}], "source": "/proc/101/fd"},
            "threads": [{"tid": 101, "comm": "worker", "state": "R", "cpu_id": 1}],
        },
        305: {"ok": False, "pid": 305, "error": "process not found"},
    }

    def fake_query(cmd, extra=None, timeout=2.0):
        if cmd == "inspect_pid":
            return inspect_map.get(extra["pid"])
        return {"ok": True}

    app = LsgTuiApp(initial_view="inspector", query_fn=fake_query)
    app.state.daemon_up = True
    app.state.status_data = {
        "readings": {},
        "deep": {
            "scheduler": {"procs_running": 3, "ctxt_per_sec": 950.0},
            "cpus": [{"cpu_id": 0, "runnable_threads": 0}, {"cpu_id": 1, "runnable_threads": 2}],
            "processes": procs,
        },
    }

    win = FakeCursesWin(24, 90)
    pal = _mono_palette()

    # Default sort is runnable -> PID 101 first
    app.render(win, pal)
    assert app.state.inspector_selected_pid == 101
    assert "c1:2*" in win.text()

    # Cycle sort: runnable -> rss -> threads -> pid
    app.handle_key(ord("s"))
    assert app.state.inspector_sort == "rss"
    app.render(win, pal)
    assert app.state.inspector_selected_pid == 305

    # Move down & clamp within bounds
    app.handle_key(ord("j"))
    app.handle_key(ord("j"))
    app.handle_key(ord("j"))
    assert app.state.inspector_selected_idx == 2

    # Filter with '/' + 'oll' + Enter, then Esc clears
    app.handle_key(ord("/"))
    for ch in "oll":
        app.handle_key(ord(ch))
    app.handle_key(10)  # Enter applies filter
    app.render(win, pal)
    assert app.state.inspector_selected_pid == 305
    assert "ollama" in win.text()

    # Enter opens inspect_pid modal (here PID 305 exited -> graceful error)
    app.handle_key(10)
    for _ in range(50):
        if not app.state.inspect_loading:
            break
        time.sleep(0.01)
    assert app.state.inspect_modal_open is True
    win.erase()
    render_inspector_view(win, app.state, pal, 3, 23, 90)
    assert "process not found" in win.text()

    # Esc closes modal, second Esc clears filter
    app.handle_key(27)
    assert app.state.inspect_modal_open is False
    app.handle_key(27)
    assert app.state.inspector_filter == ""

    # Inspect active PID 101 -> renders all /proc/<pid> sections
    app.trigger_inspect_pid(101)
    for _ in range(50):
        if not app.state.inspect_loading:
            break
        time.sleep(0.01)
    lines_txt = "\n".join(txt for _, txt in build_inspect_lines(app.state.inspect_payload, pid=101))
    assert "/proc/101/smaps_rollup" in lines_txt
    assert "/dev/nvidia0" in lines_txt
    assert "tid 101" in lines_txt


def test_cli_tui_arg_parsing_and_curses_error_cleanup(capsys):
    seen = {}

    def fake_run_tui(initial_view="overview", interval=None):
        seen["view"] = initial_view
        seen["interval"] = interval
        seen["LSG_SOCKET"] = os.environ.get("LSG_SOCKET")
        return 0

    with patch("lsg.tui.app.run_tui", side_effect=fake_run_tui):
        assert cli.main(["tui", "--socket", "/tmp/ssh-tui.sock", "--view", "inspector", "--interval", "2.0"]) == 0
    assert seen == {"view": "inspector", "interval": 2.0, "LSG_SOCKET": "/tmp/ssh-tui.sock"}
    assert "LSG_SOCKET" not in os.environ

    # Missing TTY (curses.error) still sends tier=0 unsubscribe & returns 1 cleanly
    sub_calls = []
    with (
        patch("lsg.tui.app.curses.wrapper", side_effect=curses.error("no tty")),
        patch("lsg.tui.app.query_daemon", side_effect=lambda cmd, extra=None, timeout=2.0: sub_calls.append((cmd, extra))),
    ):
        assert run_tui() == 1
    assert any(c == "subscribe" and e["tier"] == 0 for c, e in sub_calls)
    assert "TTY" in capsys.readouterr().err
