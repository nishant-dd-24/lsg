"""Live Kernel & 90-Day History Explorer page for the LSG GTK4 dashboard."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import threading
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("GLib", "2.0")
from gi.repository import GLib, Gtk, Pango

from lsg.common.client import query_daemon
from lsg.ui.charts import ChartSeries, MultiSeriesChart, nice_axis_max
from lsg.ui.layouts import Columns, EventRow, HistoryRow, ProcessRow, WrapRow, sync_stack_motion
from lsg.ui.widgets import (
    LegendItem,
    ProcessContextMenu,
    SegmentedControl,
    TelemetryRow,
    clear_box,
    format_event_category,
    format_local_time,
    make_card,
    make_col_head,
    make_dot,
    make_section,
    make_section_label,
    make_severity_tag,
    make_status_pill,
    set_reading,
)

SORT_OPTIONS = (
    ("rss", "Memory"),
    ("threads", "Threads"),
    ("pid", "PID"),
    ("runnable", "Runnable first"),
)

_PROC_STATES = {
    "R": "Running",
    "S": "Sleeping",
    "I": "Idle",
    "D": "Waiting (disk)",
    "T": "Stopped",
    "t": "Tracing stop",
    "Z": "Stuck (zombie)",
    "X": "Dead",
    "x": "Dead",
}

TIME_FILTERS = ("1h", "24h", "7d", "30d", "90d")

_TIME_FILTER_OPTIONS = (
    ("1h", "Last hour"),
    ("24h", "Last 24 hours"),
    ("7d", "Last 7 days"),
    ("30d", "Last 30 days"),
    ("90d", "Last 90 days"),
)

_TIME_FILTER_TOOLTIPS = {
    "1h": "Show processes active in the last hour",
    "24h": "Show processes active in the last 24 hours",
    "7d": "Show processes active in the last 7 days",
    "30d": "Show processes active in the last 30 days",
    "90d": "Show processes active in the last 90 days",
}

_CRASH_SIGNALS = frozenset({3, 4, 5, 6, 7, 8, 11, 31})


def filter_and_sort_processes(
    processes: list[dict[str, Any]],
    query: str = "",
    sort_mode: str = "runnable",
) -> list[dict[str, Any]]:
    """Filter live processes by comm/pid/cmdline and sort by the selected mode."""
    q = (query or "").strip().lower()
    if q:
        filtered = [
            p
            for p in processes
            if q in str(p.get("comm", "")).lower()
            or q in str(p.get("pid", "")).lower()
            or q in str(p.get("cmdline", "")).lower()
        ]
    else:
        filtered = list(processes)

    mode = (sort_mode or "runnable").lower()
    if mode == "rss":
        filtered.sort(key=lambda p: (-(p.get("rss_kib") or 0), int(p.get("pid") or 0)))
    elif mode == "threads":
        filtered.sort(key=lambda p: (-(p.get("threads") or 0), -(p.get("rss_kib") or 0), int(p.get("pid") or 0)))
    elif mode == "pid":
        filtered.sort(key=lambda p: int(p.get("pid") or 0))
    else:
        filtered.sort(
            key=lambda p: (
                0 if str(p.get("state", "")).upper() == "R" else 1,
                -(p.get("rss_kib") or 0),
                -(p.get("threads") or 0),
                int(p.get("pid") or 0),
            )
        )
    return filtered


def since_key_to_iso(since_key: str | None, now: datetime | None = None) -> str | None:
    """Convert quick time filter key (1h/24h/7d/30d/90d) to a UTC ISO-8601 timestamp."""
    if not since_key:
        return None
    ref = now or datetime.now(timezone.utc)
    deltas = {
        "1h": timedelta(hours=1),
        "24h": timedelta(hours=24),
        "7d": timedelta(days=7),
        "30d": timedelta(days=30),
        "90d": timedelta(days=90),
    }
    delta = deltas.get(since_key.strip().lower())
    if delta is None:
        return None
    return (ref - delta).isoformat()


def build_history_query_params(
    boot_id: str | None = None,
    search_text: str = "",
    since_key: str | None = "90d",
    limit: int = 150,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build parameters for the daemon process_history RPC from UI filter state."""
    params: dict[str, Any] = {"limit": max(1, min(int(limit), 2000))}
    if boot_id and boot_id != "ALL":
        params["boot_id"] = str(boot_id)
    since_iso = since_key_to_iso(since_key, now=now)
    if since_iso:
        params["since"] = since_iso
    q = (search_text or "").strip()
    if q:
        if q.isdigit():
            params["pid"] = int(q)
        elif q.endswith((".service", ".scope", ".slice")):
            params["cgroup"] = q
        elif "/" in q or " " in q or "." in q:
            params["cmdline"] = q
        else:
            params["comm"] = q
    return params


def format_history_started(ts: str, today: date | None = None) -> str:
    """Format a start timestamp as HH:MM:SS when today in local time, else Mon D, HH:MM."""
    if not ts:
        return "—"
    try:
        dt_local = datetime.fromisoformat(str(ts)).astimezone()
    except ValueError:
        return str(ts)[:19]
    ref_today = today if today is not None else datetime.now().astimezone().date()
    if dt_local.date() == ref_today:
        return dt_local.strftime("%H:%M:%S")
    if abs((ref_today - dt_local.date()).days) > 180:
        return dt_local.strftime("%Y-%m-%d %H:%M")
    return f"{dt_local.strftime('%b')} {dt_local.day}, {dt_local.strftime('%H:%M')}"


def format_proc_duration(started_at: str | None, ended_at: str | None) -> str:
    """Format process lifetime duration cleanly, or 'Running' if still active."""
    if not ended_at:
        return "Running"
    if not started_at:
        return "—"
    try:
        dt_s = datetime.fromisoformat(str(started_at))
        dt_e = datetime.fromisoformat(str(ended_at))
        sec = max(0.0, (dt_e - dt_s).total_seconds())
    except ValueError:
        return "—"
    if sec < 1.0:
        return f"{sec:.2f}s"
    if sec < 60.0:
        return f"{int(round(sec))}s"
    mins, rem_s = divmod(int(sec), 60)
    if mins < 60:
        return f"{mins}m {rem_s}s"
    hours, rem_m = divmod(mins, 60)
    if hours < 24:
        return f"{hours}h {rem_m}m"
    days, rem_h = divmod(hours, 24)
    return f"{days}d {rem_h}h"


def exit_status_badge(exit_code: Any, ended_at: Any) -> tuple[str, str]:
    """Return (text, semantic_status) for a process exit code or running state."""
    if exit_code is None:
        return ("Still running", "OK") if not ended_at else ("—", "UNAVAILABLE")
    if isinstance(exit_code, bool):
        return ("—", "UNAVAILABLE")
    try:
        code = int(exit_code)
    except (TypeError, ValueError):
        return ("—", "UNAVAILABLE")
    if code < 0:
        return ("—", "UNAVAILABLE")
    if code == 0:
        return ("Finished", "OK")
    if code > 128:
        sig = code - 128
        verb = "Crashed" if sig in _CRASH_SIGNALS else "Killed"
        return (f"{verb} (signal {sig})", "CRIT")
    return (f"Failed (exit {code})", "WARN")


def _fmt_kib(val: Any) -> str:
    if not isinstance(val, (int, float)):
        return "—"
    kib = float(val)
    if kib >= 1024.0:
        return f"{kib / 1024.0:.1f} MiB"
    return f"{int(round(kib))} KiB"


def _fmt_proc_mem(val: Any) -> str:
    if not isinstance(val, (int, float)):
        return "—"
    kib = float(val)
    if kib >= 1024.0:
        return f"{int(round(kib / 1024.0))} MiB"
    return f"{int(round(kib))} KiB"


def _format_proc_state(raw: Any) -> tuple[str, str]:
    code = str(raw or "").strip()
    if not code or code == "?":
        return "—", "UNAVAILABLE"
    word = _PROC_STATES.get(code, code)
    status = "CRIT" if code == "Z" else ("OK" if code == "R" else "UNAVAILABLE")
    return word, status


def _fmt_wake_duration(dur: Any) -> str:
    if not isinstance(dur, (int, float)):
        return "Still awake"
    sec = max(0.0, float(dur))
    if sec >= 60.0:
        mins, rem = divmod(int(round(sec)), 60)
        return f"{mins}m {rem}s"
    if abs(sec - round(sec)) < 0.05:
        return f"{int(round(sec))} s"
    return f"{sec:.1f} s"


def _fmt_bytes(val: Any) -> str:
    if not isinstance(val, (int, float)):
        return "—"
    b = float(val)
    if b >= 1024.0 * 1024.0:
        return f"{b / (1024.0 * 1024.0):.2f} MiB"
    if b >= 1024.0:
        return f"{b / 1024.0:.1f} KiB"
    return f"{int(round(b))} B"


def _fmt_cpu_ms(user_ms: Any, sys_ms: Any) -> str:
    if user_ms is None and sys_ms is None:
        return "—"
    total_ms = int(user_ms or 0) + int(sys_ms or 0)
    if total_ms < 1000:
        return f"{total_ms} ms"
    return f"{total_ms / 1000.0:.1f} s"


def _fmt_val(val: Any) -> str:
    if val is None or val == "":
        return "—"
    return str(val)


def _format_boot_label(boot: dict[str, Any], current_boot_id: str | None) -> str:
    bid = str(boot.get("boot_id") or "")
    is_current = bool(current_boot_id and bid == current_boot_id)
    short_id = bid[:12] if bid else "unknown"
    start_txt = format_local_time(str(boot.get("started_at") or ""))
    dur_txt = format_proc_duration(boot.get("started_at"), boot.get("ended_at"))
    clean = bool(boot.get("clean_shutdown", False))
    pcount = int(boot.get("process_count") or 0)
    p_txt = "1 process" if pcount == 1 else f"{pcount} processes"

    if not boot.get("ended_at"):
        session_txt = f"{start_txt} (current, still running)" if is_current else f"{start_txt} (still running)"
        state_txt = None
    else:
        session_txt = f"{start_txt} (current, {dur_txt})" if is_current else f"{start_txt} ({dur_txt})"
        state_txt = "ended normally" if clean else "unclean shutdown"

    parts = [session_txt]
    if state_txt:
        parts.append(state_txt)
    parts.append(p_txt)
    kernel = str(boot.get("kernel") or "").strip()
    if kernel and kernel != "?":
        parts.append(kernel)
    parts.append(short_id)
    return ", ".join(parts)


def _format_history_error(resp: dict[str, Any] | None, subject: str) -> str:
    if not resp:
        return f"Could not load {subject} because the background service is not running or did not answer."
    raw_err = str(resp.get("error") or "").strip()
    if not raw_err:
        return f"Could not load {subject}."
    return f"Could not load {subject}: {raw_err}."


def _lifetime_seconds(started_at: Any, ended_at: Any) -> float | None:
    if not started_at or not ended_at:
        return None
    try:
        dt_s = datetime.fromisoformat(str(started_at))
        dt_e = datetime.fromisoformat(str(ended_at))
    except ValueError:
        return None
    return max(0.0, (dt_e - dt_s).total_seconds())


class InspectorPage:
    """Dual-mode Explorer: Live Kernel Inspector + On-Demand 90-Day Boot/Process History."""

    def __init__(
        self,
        inspect_fn: Callable[[int], dict[str, Any] | None] | None = None,
        on_mode_changed: Callable[[str], None] | None = None,
        query_fn: Callable[[str, dict[str, Any] | None], dict[str, Any] | None] | None = None,
        on_toast: Callable[[str], None] | None = None,
    ) -> None:
        self._query_fn = query_fn or (lambda cmd, extra=None: query_daemon(cmd, extra, timeout=3.0))
        self._inspect_fn = inspect_fn or (lambda pid: self._query_fn("inspect_pid", {"pid": pid}))
        self._on_mode_changed = on_mode_changed
        self._on_toast = on_toast
        self._mode: str = "live"

        # Live Kernel state
        self._last_data: dict[str, Any] | None = None
        self._daemon_up: bool = False
        self._has_deep: bool = False
        self._processes: list[dict[str, Any]] = []
        self._search_query: str = ""
        self._sort_mode: str = "runnable"
        self._selected_pid: int | None = None
        self._inspect_seq: int = 0
        self._runq_sig: Any = None
        self._runq_widgets: dict[int, tuple[Gtk.Box, Gtk.Label]] = {}
        self._wake_sig: Any = None
        self._proc_sig: Any = None
        self._proc_buttons: dict[int, Gtk.Button] = {}
        self._proc_meta: dict[int, dict[str, Any]] = {}
        self._proc_rows: dict[
            int,
            tuple[
                Gtk.Button,
                Gtk.Label,
                Gtk.Label,
                Gtk.Label,
                Gtk.Label,
                Gtk.Label,
                Gtk.Label,
                Gtk.Label,
            ],
        ] = {}

        # History (90d) state
        self._procmon_connected: bool = False
        self._current_boot_id: str | None = None
        self._history_loaded: bool = False
        self._hist_boot_id: str | None = None
        self._hist_since: str = "90d"
        self._hist_search: str = ""
        self._hist_search_debounce_id: int | None = None
        self._boot_choices: list[str | None] = [None]
        self._boot_labels: list[str] = ["All boots (90 days)"]
        self._boot_list_checks: dict[Any, tuple[Any, Gtk.Image]] = {}
        self._boot_sessions_error: str | None = None
        self._updating_boots_ui: bool = False
        self._boots_seq: int = 0
        self._hist_seq: int = 0
        self._tl_seq: int = 0
        self._selected_hist_key: tuple[str, int, int] | None = None
        self._last_hist_target: tuple[str, int, int | None] | None = None
        self._hist_row_buttons: dict[tuple[str, int, int], Gtk.Button] = {}

        self.root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)

        # Top Mode Header Bar
        mode_hdr = WrapRow(12)
        mode_title = Gtk.Label(label="Processes")
        mode_title.add_css_class("lsg-title")
        mode_title.set_xalign(0.0)
        mode_title.set_wrap(True)
        mode_title.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        mode_title.set_hexpand(True)
        mode_title.set_valign(Gtk.Align.CENTER)

        self._mode_seg = SegmentedControl(
            [("live", "Live"), ("history", "History (90 days)")],
            active_key=self._mode,
            on_change=self.set_mode,
            accessible_name="Processes view mode",
        )
        self._mode_seg.set_valign(Gtk.Align.CENTER)
        self.btn_mode_live: Gtk.ToggleButton = self._mode_seg.buttons["live"]
        self.btn_mode_history: Gtk.ToggleButton = self._mode_seg.buttons["history"]
        mode_hdr.append(mode_title)
        mode_hdr.append(self._mode_seg)
        self.root.append(mode_hdr)

        self.mode_stack = Gtk.Stack()
        sync_stack_motion(self.mode_stack, 120)
        self.mode_stack.set_hexpand(True)
        self.mode_stack.set_vexpand(True)

        self._live_box = self._build_live_view()
        self._history_box = self._build_history_view()
        self._proc_menu = ProcessContextMenu(self._live_box, on_toast=self._on_toast)
        self._hist_menu = ProcessContextMenu(self._history_box, on_toast=self._on_toast)
        self.mode_stack.add_named(self._live_box, "live")
        self.mode_stack.add_named(self._history_box, "history")
        self.mode_stack.set_visible_child_name("live")
        self.root.append(self.mode_stack)

    @property
    def mode(self) -> str:
        return self._mode

    def focus_search(self) -> bool:
        entry = self.hist_search_entry if self._mode == "history" else self.search_entry
        return entry.grab_focus()

    def cleanup_menus(self) -> None:
        self._proc_menu.cleanup()
        self._hist_menu.cleanup()

    def set_mode(self, mode: str, notify: bool = True, load_history: bool = True) -> None:
        target = "history" if mode == "history" else "live"
        changed = target != self._mode
        self._mode = target
        self._mode_seg.set_selected(target)
        sync_stack_motion(self.mode_stack, 120)
        self.mode_stack.set_visible_child_name(target)
        if target == "live" and self._last_data is not None:
            self.update(self._last_data)
        if changed and notify and self._on_mode_changed is not None:
            self._on_mode_changed(target)
        if target == "history" and load_history and not self._history_loaded:
            self.refresh_history(reload_boots=True)

    def cancel_animations(self) -> None:
        if self._hist_search_debounce_id is not None:
            GLib.source_remove(self._hist_search_debounce_id)
            self._hist_search_debounce_id = None
        self.tl_chart.cancel_animation()
        self.tl_mem_chart.cancel_animation()

    def _build_live_view(self) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)

        # 1. Running now (scheduler queue)
        sec_sched = make_section("Running now", spacing=10)
        sec_sched.box.set_tooltip_text("/proc/stat, /proc/[pid]/task/[tid]/stat")

        kpi_row = WrapRow(18)
        self.lbl_procs_running = Gtk.Label(label="Running processes —")
        self.lbl_procs_running.add_css_class("lsg-num")
        self.lbl_procs_running.set_xalign(0.0)
        self.lbl_procs_running.set_tooltip_text("Processes currently running or ready to run (/proc/stat)")
        self.lbl_ctxt_sec = Gtk.Label(label="Context switches —")
        self.lbl_ctxt_sec.add_css_class("lsg-num")
        self.lbl_ctxt_sec.set_xalign(0.0)
        self.lbl_ctxt_sec.set_tooltip_text("CPU task switches per second (/proc/stat)")
        self.lbl_runnable_count = Gtk.Label(label="Threads waiting for a CPU —")
        self.lbl_runnable_count.add_css_class("lsg-num")
        self.lbl_runnable_count.set_xalign(0.0)
        self.lbl_runnable_count.set_tooltip_text("Threads across all logical CPUs running or queued for a CPU")
        kpi_row.append(self.lbl_procs_running)
        kpi_row.append(self.lbl_ctxt_sec)
        kpi_row.append(self.lbl_runnable_count)

        self.runq_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.runq_box.set_visible(False)
        self.lbl_runnable_top = Gtk.Label(label="Waiting for the first detailed readings")
        self.lbl_runnable_top.add_css_class("lsg-muted")
        self.lbl_runnable_top.set_xalign(0.0)
        self.lbl_runnable_top.set_wrap(True)
        self.lbl_runnable_top.set_wrap_mode(Pango.WrapMode.WORD_CHAR)

        sec_sched.box.append(kpi_row)
        sec_sched.box.append(self.runq_box)
        sec_sched.box.append(self.lbl_runnable_top)
        box.append(sec_sched.box)

        # 2. Recent GPU wake-ups
        sec_wake = make_section("Recent GPU wake-ups", count="", spacing=10)
        assert sec_wake.count is not None
        self.wake_pill = sec_wake.count
        self.wake_pill.set_visible(False)
        sec_wake.box.set_tooltip_text("/sys/bus/pci/devices/0000:01:00.0/power/runtime_status, /proc/<pid>/fd/*")

        self._wake_col_groups = [
            Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL),
            Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL),
        ]
        self.wake_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        sec_wake.box.append(self.wake_box)
        box.append(sec_wake.box)

        # 3 & 4. Split Grid: Processes | Process details
        split = Columns((2, 1), 25, spacing=20)
        split.set_vexpand(True)

        # 3. Processes table (no outer card)
        sec_proc = make_section("Processes", count="", spacing=10)
        assert sec_proc.count is not None
        self.proc_count_pill = sec_proc.count
        self.proc_count_pill.set_visible(False)
        sec_proc.box.set_tooltip_text("/proc/[pid]/stat, /proc/[pid]/cmdline")

        controls_row = WrapRow(10)
        self.search_entry = Gtk.SearchEntry()
        self.search_entry.add_css_class("lsg-search")
        self.search_entry.set_hexpand(True)
        self.search_entry.set_placeholder_text("Search by name, PID or command")
        self.search_entry.update_property([Gtk.AccessibleProperty.LABEL], ["Search processes"])
        self.search_entry.connect("search-changed", lambda *_: self._on_search_changed())

        self._sort_seg = SegmentedControl(
            SORT_OPTIONS,
            active_key=self._sort_mode,
            on_change=self._set_sort_mode,
            accessible_name="Sort processes",
        )
        self.sort_buttons: dict[str, Gtk.ToggleButton] = self._sort_seg.buttons
        controls_row.append(self.search_entry)
        controls_row.append(self._sort_seg)

        self.proc_col_hdr = ProcessRow(spacing=12, row_spacing=3)
        self.proc_col_hdr.set_margin_start(9)
        self.proc_col_hdr.set_margin_end(9)
        self.proc_col_hdr.add_css_class("lsg-row-sep")
        self._proc_col_heads: list[tuple[Gtk.SizeGroup, Gtk.Widget] | None] = []
        for title, right_align, is_name in (
            ("PID", False, False),
            ("State", False, False),
            ("Name", False, True),
            ("Threads", True, False),
            ("Memory", True, False),
            ("CPU", True, False),
        ):
            lbl = make_col_head(title)
            if right_align:
                lbl.set_xalign(1.0)
            if is_name:
                lbl.set_hexpand(True)
                lbl.set_ellipsize(Pango.EllipsizeMode.END)
                self._proc_col_heads.append(None)
            else:
                grp = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
                grp.add_widget(lbl)
                self._proc_col_heads.append((grp, lbl))
            self.proc_col_hdr.append(lbl)
        self.proc_col_hdr.set_visible(False)

        self.proc_scroll = Gtk.ScrolledWindow()
        self.proc_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.proc_scroll.set_min_content_height(360)
        self.proc_scroll.set_vexpand(True)
        self.proc_list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.proc_scroll.set_child(self.proc_list_box)

        sec_proc.box.append(controls_row)
        sec_proc.box.append(self.proc_col_hdr)
        sec_proc.box.append(self.proc_scroll)
        split.append(sec_proc.box)

        # 4. Process details (the one box allowed here)
        self.detail_card = make_card(spacing=10)
        drawer_hdr = WrapRow(8)
        self.drawer_title = make_section_label("Process details")
        self.drawer_title.set_hexpand(True)
        self.drawer_title.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.drawer_title.set_valign(Gtk.Align.CENTER)
        self.btn_inspect_refresh = Gtk.Button(label="Refresh")
        self.btn_inspect_refresh.add_css_class("lsg-btn")
        self.btn_inspect_refresh.set_sensitive(False)
        self.btn_inspect_refresh.set_tooltip_text("Reload details for the selected process")
        self.btn_inspect_refresh.update_property([Gtk.AccessibleProperty.LABEL], ["Refresh process details"])
        self.btn_inspect_refresh.connect("clicked", lambda *_: self._refresh_selected_pid())
        drawer_hdr.append(self.drawer_title)
        drawer_hdr.append(self.btn_inspect_refresh)

        self.drawer_status = Gtk.Label(label="Select a process to see its details")
        self.drawer_status.add_css_class("lsg-muted")
        self.drawer_status.set_xalign(0.0)
        self.drawer_status.set_wrap(True)
        self.drawer_status.set_wrap_mode(Pango.WrapMode.WORD_CHAR)

        drawer_scroll = Gtk.ScrolledWindow()
        drawer_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        drawer_scroll.set_min_content_height(390)
        drawer_scroll.set_vexpand(True)
        drawer_body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)

        # Identity
        self._sec_id = self._make_detail_group("Identity", "/proc/<pid>/stat, cmdline, exe, cgroup")
        self.id_rows = {
            "pid": TelemetryRow("PID, parent, user"),
            "comm": TelemetryRow("Name", mono=False),
            "exe": TelemetryRow("Program file", long=True),
            "cmdline": TelemetryRow("Command line", long=True),
            "cgroup": TelemetryRow("Control group", long=True),
        }
        self.id_rows["pid"].set_tooltip_text("Process ID, parent process ID, and owning user ID")
        self.id_rows["exe"].set_tooltip_text("Path to the running program file on disk")
        self.id_rows["cmdline"].set_tooltip_text("Full command and arguments used to start the process")
        self.id_rows["cgroup"].set_tooltip_text("Linux control group (slice and service unit) owning this process")
        for r in self.id_rows.values():
            self._sec_id.append(r)

        # Scheduler
        self._sec_sch = self._make_detail_group("Scheduler", "/proc/<pid>/stat, status, wchan")
        self.sch_rows = {
            "state": TelemetryRow("State, waiting on"),
            "cpu": TelemetryRow("Last CPU, threads, priority", long=True, mono=False),
            "ctxt": TelemetryRow("Context switches (voluntary, forced)", long=True, mono=False),
        }
        self.sch_rows["state"].set_tooltip_text("Current state and the kernel function the process is waiting in")
        self.sch_rows["cpu"].set_tooltip_text("Last CPU used, thread count, and nice priority (lower means higher priority)")
        self.sch_rows["ctxt"].set_tooltip_text(
            "Voluntary switches happen while waiting for I/O or a lock; forced switches happen when the CPU preempts the task"
        )
        for r in self.sch_rows.values():
            self._sec_sch.append(r)

        # Memory
        self._sec_mem = self._make_detail_group("Memory", "/proc/<pid>/smaps_rollup")
        self.mem_rows = {
            "rss_pss": TelemetryRow("Memory in use (RSS), fair share (PSS)", long=True, mono=False),
            "swap_vsize": TelemetryRow("Swap, address space"),
        }
        self.mem_rows["rss_pss"].set_tooltip_text(
            "RSS is physical RAM held by this process; PSS divides shared libraries fairly across all processes using them"
        )
        self.mem_rows["swap_vsize"].set_tooltip_text("Memory paged out to swap and total virtual address space reserved")
        for r in self.mem_rows.values():
            self._sec_mem.append(r)

        # I/O
        self._sec_io = self._make_detail_group("I/O", "/proc/<pid>/io")
        self.io_rows = {
            "chars": TelemetryRow("Data read, written (all)"),
            "bytes": TelemetryRow("Data read, written (disk)"),
        }
        self.io_rows["chars"].set_tooltip_text("All bytes read and written across files, pipes, sockets, and cache")
        self.io_rows["bytes"].set_tooltip_text("Bytes read from or written directly to storage devices")
        for r in self.io_rows.values():
            self._sec_io.append(r)

        # Open files
        self._sec_fds = self._make_detail_group("Open files", "/proc/<pid>/fd/*")
        self.fds_summary_lbl = Gtk.Label(label="Count: —")
        self.fds_summary_lbl.add_css_class("lsg-num")
        self.fds_summary_lbl.add_css_class("lsg-muted")
        self.fds_summary_lbl.set_xalign(0.0)
        self._fds_scroll = Gtk.ScrolledWindow()
        self._fds_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._fds_scroll.set_propagate_natural_height(True)
        self._fds_scroll.set_max_content_height(160)
        self._fds_scroll.set_visible(False)
        self.fds_list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        self._fds_scroll.set_child(self.fds_list_box)
        self._sec_fds.append(self.fds_summary_lbl)
        self._sec_fds.append(self._fds_scroll)

        # Threads
        self._sec_threads = self._make_detail_group("Threads", "/proc/<pid>/task/*/stat")
        self.threads_summary_lbl = Gtk.Label(label="Count: —")
        self.threads_summary_lbl.add_css_class("lsg-num")
        self.threads_summary_lbl.add_css_class("lsg-muted")
        self.threads_summary_lbl.set_xalign(0.0)
        self._threads_scroll = Gtk.ScrolledWindow()
        self._threads_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._threads_scroll.set_propagate_natural_height(True)
        self._threads_scroll.set_max_content_height(160)
        self._threads_scroll.set_visible(False)
        self.threads_list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        self._threads_scroll.set_child(self.threads_list_box)
        self._sec_threads.append(self.threads_summary_lbl)
        self._sec_threads.append(self._threads_scroll)

        for sec in (self._sec_id, self._sec_sch, self._sec_mem, self._sec_io, self._sec_fds, self._sec_threads):
            drawer_body.append(sec)
        drawer_scroll.set_child(drawer_body)

        self.detail_card.append(drawer_hdr)
        self.detail_card.append(self.drawer_status)
        self.detail_card.append(drawer_scroll)
        split.append(self.detail_card)

        box.append(split)
        return box

    @staticmethod
    def _make_detail_group(title: str, tooltip: str) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_tooltip_text(tooltip)
        tl = Gtk.Label(label=title)
        tl.add_css_class("lsg-card-title")
        tl.set_xalign(0.0)
        tl.set_wrap(True)
        tl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        box.append(tl)
        return box

    def _setup_boot_dropdown_factories(self) -> None:
        btn_factory = Gtk.SignalListItemFactory()

        def _btn_setup(_f: Gtk.SignalListItemFactory, list_item: Gtk.ListItem) -> None:
            lbl = Gtk.Label(xalign=0.0)
            lbl.set_ellipsize(Pango.EllipsizeMode.END)
            lbl.set_max_width_chars(36)
            list_item.set_child(lbl)

        def _btn_bind(_f: Gtk.SignalListItemFactory, list_item: Gtk.ListItem) -> None:
            lbl = list_item.get_child()
            obj = list_item.get_item()
            if isinstance(lbl, Gtk.Label):
                lbl.set_text(obj.get_string() if obj is not None else "")

        btn_factory.connect("setup", _btn_setup)
        btn_factory.connect("bind", _btn_bind)
        self.boot_dropdown.set_factory(btn_factory)

        list_factory = Gtk.SignalListItemFactory()

        def _list_setup(_f: Gtk.SignalListItemFactory, list_item: Gtk.ListItem) -> None:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            lbl = Gtk.Label(xalign=0.0)
            lbl.set_hexpand(True)
            lbl.set_wrap(True)
            lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            lbl.set_max_width_chars(64)
            chk = Gtk.Image.new_from_icon_name("object-select-symbolic")
            chk.set_valign(Gtk.Align.CENTER)
            row.append(lbl)
            row.append(chk)
            list_item.set_child(row)

        def _list_bind(_f: Gtk.SignalListItemFactory, list_item: Gtk.ListItem) -> None:
            row = list_item.get_child()
            obj = list_item.get_item()
            if not isinstance(row, Gtk.Box):
                return
            lbl = row.get_first_child()
            chk = lbl.get_next_sibling() if lbl is not None else None
            if isinstance(lbl, Gtk.Label):
                lbl.set_text(obj.get_string() if obj is not None else "")
            if isinstance(chk, Gtk.Image):
                chk.set_opacity(1.0 if self.boot_dropdown.get_selected_item() is obj else 0.0)
                self._boot_list_checks[list_item] = (obj, chk)

        def _list_unbind(_f: Gtk.SignalListItemFactory, list_item: Gtk.ListItem) -> None:
            self._boot_list_checks.pop(list_item, None)

        list_factory.connect("setup", _list_setup)
        list_factory.connect("bind", _list_bind)
        list_factory.connect("unbind", _list_unbind)
        self.boot_dropdown.set_list_factory(list_factory)
        self.boot_dropdown.connect("notify::selected-item", lambda *_: self._sync_boot_dropdown_checks())

    def _sync_boot_dropdown_checks(self) -> None:
        selected = self.boot_dropdown.get_selected_item()
        for obj, chk in list(self._boot_list_checks.values()):
            chk.set_opacity(1.0 if obj is selected else 0.0)
        idx = int(self.boot_dropdown.get_selected())
        if 0 <= idx < len(self._boot_labels):
            self.boot_dropdown.set_tooltip_text(self._boot_labels[idx])

    def _build_history_view(self) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)

        # 1. Process recorder notice
        self.procmon_banner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.procmon_banner.add_css_class("lsg-banner-info")
        banner_dot = make_dot("WARN")
        banner_dot.set_valign(Gtk.Align.START)
        banner_dot.set_margin_top(4)
        self.procmon_banner.append(banner_dot)

        banner_txt = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        banner_txt.set_hexpand(True)
        self.procmon_banner_title = Gtk.Label(label="Process recorder is not running")
        self.procmon_banner_title.add_css_class("lsg-card-title")
        self.procmon_banner_title.set_xalign(0.0)
        self.procmon_banner_title.set_wrap(True)
        self.procmon_banner_title.set_wrap_mode(Pango.WrapMode.WORD_CHAR)

        self.procmon_banner_lbl = Gtk.Label(
            label="New processes are not being recorded, though saved history is still available. To install and start it:"
        )
        self.procmon_banner_lbl.add_css_class("lsg-muted")
        self.procmon_banner_lbl.set_xalign(0.0)
        self.procmon_banner_lbl.set_wrap(True)
        self.procmon_banner_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)

        self.procmon_banner_cmd = Gtk.Label(
            label="make install-procmon\nsudo systemctl enable --now lsg-procmon.service"
        )
        self.procmon_banner_cmd.add_css_class("lsg-mono-muted")
        self.procmon_banner_cmd.set_xalign(0.0)
        self.procmon_banner_cmd.set_wrap(True)
        self.procmon_banner_cmd.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.procmon_banner_cmd.set_selectable(True)

        banner_txt.append(self.procmon_banner_title)
        banner_txt.append(self.procmon_banner_lbl)
        banner_txt.append(self.procmon_banner_cmd)
        self.procmon_banner.append(banner_txt)
        box.append(self.procmon_banner)

        # 2. Boot Session Selector & Filter Bar (no card)
        flt_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        boot_row = WrapRow(10)
        boot_lbl = make_section_label("Boot session")
        boot_lbl.set_wrap(False)
        boot_lbl.set_valign(Gtk.Align.CENTER)
        self.boot_strings = Gtk.StringList.new(["All boots (90 days)"])
        self.boot_dropdown = Gtk.DropDown.new(self.boot_strings, None)
        self.boot_dropdown.add_css_class("lsg-dropdown")
        self.boot_dropdown.set_hexpand(True)
        self.boot_dropdown.update_property([Gtk.AccessibleProperty.LABEL], ["Boot session"])
        self._setup_boot_dropdown_factories()
        self.boot_dropdown.connect("notify::selected", lambda *_: self._on_boot_selected())

        self.btn_hist_refresh = Gtk.Button(label="Refresh")
        self.btn_hist_refresh.add_css_class("lsg-btn")
        self.btn_hist_refresh.set_tooltip_text("Reload boot sessions and process history")
        self.btn_hist_refresh.update_property([Gtk.AccessibleProperty.LABEL], ["Refresh process history"])
        self.btn_hist_refresh.connect("clicked", lambda *_: self.refresh_history(reload_boots=True))
        boot_row.append(boot_lbl)
        boot_row.append(self.boot_dropdown)
        boot_row.append(self.btn_hist_refresh)

        flt_row = WrapRow(10)
        self.hist_search_entry = Gtk.SearchEntry()
        self.hist_search_entry.add_css_class("lsg-search")
        self.hist_search_entry.set_hexpand(True)
        self.hist_search_entry.set_placeholder_text("Search by name, PID, command or cgroup")
        self.hist_search_entry.update_property([Gtk.AccessibleProperty.LABEL], ["Search past processes"])
        self.hist_search_entry.connect("search-changed", lambda *_: self._on_hist_search_changed())
        self.hist_search_entry.connect("activate", lambda *_: self.load_process_history())
        flt_row.append(self.hist_search_entry)

        self._time_seg = SegmentedControl(
            _TIME_FILTER_OPTIONS,
            active_key=self._hist_since,
            on_change=self._set_time_filter,
            accessible_name="Filter by time range",
            wrap=True,
            tooltips=_TIME_FILTER_TOOLTIPS,
        )
        self._time_seg.set_valign(Gtk.Align.CENTER)
        self.time_buttons: dict[str, Gtk.ToggleButton] = self._time_seg.buttons
        flt_row.append(self._time_seg)

        self._boot_err_row = WrapRow(8)
        self._boot_err_lbl = Gtk.Label(label="")
        self._boot_err_lbl.add_css_class("lsg-muted")
        self._boot_err_lbl.set_xalign(0.0)
        self._boot_err_lbl.set_hexpand(True)
        self._boot_err_lbl.set_wrap(True)
        self._boot_err_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        btn_boot_retry = Gtk.Button(label="Retry")
        btn_boot_retry.add_css_class("lsg-btn")
        btn_boot_retry.set_valign(Gtk.Align.CENTER)
        btn_boot_retry.connect("clicked", lambda *_: self.refresh_history(reload_boots=True))
        self._boot_err_row.append(self._boot_err_lbl)
        self._boot_err_row.append(btn_boot_retry)
        self._boot_err_row.set_visible(False)

        flt_box.append(boot_row)
        flt_box.append(flt_row)
        flt_box.append(self._boot_err_row)
        box.append(flt_box)

        # 3 & 4. Split Grid: Past processes | Process details (the only box)
        h_split = Columns((2, 1), 25, spacing=20)
        h_split.set_vexpand(True)

        # 3. Past processes section (no outer card)
        sec_hist = make_section("Past processes", count="0 processes", spacing=10)
        assert sec_hist.count is not None
        self.hist_count_pill = sec_hist.count
        sec_hist.box.set_tooltip_text("Recorded process history across boot sessions")

        self.hist_col_hdr = HistoryRow(spacing=10, row_spacing=4, min_name_rem=5.5)
        self.hist_col_hdr.set_margin_start(9)
        self.hist_col_hdr.set_margin_end(9)
        self.hist_col_hdr.add_css_class("lsg-row-sep")
        self._hist_col_heads: list[tuple[Gtk.SizeGroup, Gtk.Widget] | None] = []
        for title, right_align, is_name in (
            ("PID", False, False),
            ("Name", False, True),
            ("Started", False, False),
            ("Duration", False, False),
            ("Result", False, False),
            ("Peak memory", True, False),
        ):
            lbl = make_col_head(title)
            if right_align:
                lbl.set_xalign(1.0)
            if is_name:
                lbl.set_hexpand(True)
                lbl.set_ellipsize(Pango.EllipsizeMode.END)
                self._hist_col_heads.append(None)
            else:
                grp = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
                grp.add_widget(lbl)
                self._hist_col_heads.append((grp, lbl))
            self.hist_col_hdr.append(lbl)
        self.hist_col_hdr.set_visible(False)

        hist_scroll = Gtk.ScrolledWindow()
        hist_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        hist_scroll.set_min_content_height(360)
        hist_scroll.set_vexpand(True)
        self.hist_list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        hist_scroll.set_child(self.hist_list_box)

        sec_hist.box.append(self.hist_col_hdr)
        sec_hist.box.append(hist_scroll)
        h_split.append(sec_hist.box)

        # 4. Detail pane (the only box)
        self.tl_card = make_card(spacing=10)
        tl_hdr = WrapRow(8)
        self.tl_title = make_section_label("Process details")
        self.tl_title.set_hexpand(True)
        self.tl_title.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.tl_title.set_valign(Gtk.Align.CENTER)
        self.tl_exit_pill = Gtk.Label()
        self.tl_exit_pill.add_css_class("lsg-num")
        self.tl_exit_pill.set_valign(Gtk.Align.CENTER)
        self._set_tl_exit_badge("—", "UNAVAILABLE")
        tl_hdr.append(self.tl_title)
        tl_hdr.append(self.tl_exit_pill)

        status_row = WrapRow(8)
        self.tl_status = Gtk.Label(label="Select a process to see its details")
        self.tl_status.add_css_class("lsg-muted")
        self.tl_status.set_xalign(0.0)
        self.tl_status.set_hexpand(True)
        self.tl_status.set_wrap(True)
        self.tl_status.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.tl_status.set_valign(Gtk.Align.CENTER)

        self.tl_retry_btn = Gtk.Button(label="Retry")
        self.tl_retry_btn.add_css_class("lsg-btn")
        self.tl_retry_btn.set_valign(Gtk.Align.CENTER)
        self.tl_retry_btn.set_tooltip_text("Reload details for this process")
        self.tl_retry_btn.set_visible(False)
        self.tl_retry_btn.connect("clicked", lambda *_: self._retry_history_timeline())
        status_row.append(self.tl_status)
        status_row.append(self.tl_retry_btn)

        tl_scroll = Gtk.ScrolledWindow()
        tl_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        tl_scroll.set_min_content_height(390)
        tl_scroll.set_vexpand(True)
        tl_body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)

        # Identity & usage (no inner box)
        sec_tl_id = self._make_detail_group(
            "Identity and usage",
            "Recorded process metadata and lifetime resource totals",
        )
        self.tl_rows = {
            "pid": TelemetryRow("PID, parent, user"),
            "comm": TelemetryRow("Name", mono=False),
            "exe": TelemetryRow("Program file", long=True),
            "cmdline": TelemetryRow("Command line", long=True),
            "cgroup": TelemetryRow("Control group", long=True),
            "boot_id": TelemetryRow("Boot ID", long=True),
            "window": TelemetryRow("Started, ended", long=True, mono=False),
            "resources": TelemetryRow("Peak memory (RSS), threads", mono=False),
            "cpu": TelemetryRow("CPU time", mono=False),
            "io": TelemetryRow("Data read, written (disk)", mono=False),
        }
        self.tl_rows["pid"].set_tooltip_text("Process ID, parent process ID, and owning user ID")
        self.tl_rows["exe"].set_tooltip_text("Path to the program file on disk")
        self.tl_rows["cmdline"].set_tooltip_text("Full command and arguments used to start the process")
        self.tl_rows["cgroup"].set_tooltip_text("Linux control group (slice and service unit) owning this process")
        self.tl_rows["boot_id"].set_tooltip_text("Full kernel boot ID where this process ran")
        self.tl_rows["boot_id"].val_lbl.set_selectable(True)
        self.tl_rows["resources"].set_tooltip_text(
            "Peak physical RAM held (RSS) and peak thread count during this run"
        )
        self.tl_rows["cpu"].set_tooltip_text("Total CPU time spent in user space and kernel space")
        self.tl_rows["io"].set_tooltip_text("Bytes read from or written directly to storage devices")
        for r in self.tl_rows.values():
            sec_tl_id.append(r)

        # Related processes (no inner box, ordinary buttons without arrows or pills)
        sec_lin = self._make_detail_group(
            "Related processes",
            "Parent process and child processes started during this run",
        )
        lbl_parent = Gtk.Label(label="Parent")
        lbl_parent.add_css_class("lsg-muted")
        lbl_parent.set_xalign(0.0)
        self.tl_parent_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)

        lbl_children = Gtk.Label(label="Started by it")
        lbl_children.add_css_class("lsg-muted")
        lbl_children.set_xalign(0.0)
        self.tl_children_flow = Gtk.FlowBox()
        self.tl_children_flow.set_selection_mode(Gtk.SelectionMode.NONE)
        self.tl_children_flow.set_column_spacing(6)
        self.tl_children_flow.set_row_spacing(6)
        self.tl_children_flow.set_min_children_per_line(1)
        self.tl_children_flow.set_max_children_per_line(6)

        sec_lin.append(lbl_parent)
        sec_lin.append(self.tl_parent_box)
        sec_lin.append(lbl_children)
        sec_lin.append(self.tl_children_flow)

        # Resource charts
        sec_curve = self._make_detail_group(
            "CPU and memory over time",
            "Checkpoints recorded every 60 seconds when memory changes by 8 MiB or CPU reaches 2%",
        )
        self.tl_leg_cpu = LegendItem("CPU (%)", "series_cpu")
        self.tl_leg_cpu.set_visible(False)
        self.tl_chart = MultiSeriesChart(height=105, unit="%")
        self.tl_chart.set_series_list([], empty_text="Select a process to see its usage over time")

        self.tl_leg_rss = LegendItem("Memory (MiB)", "series_memory")
        self.tl_leg_rss.set_visible(False)
        self.tl_mem_chart = MultiSeriesChart(height=105, unit=" MiB")
        self.tl_mem_chart.set_series_list([], empty_text="No memory readings recorded")
        self.tl_mem_chart.set_visible(False)

        self.tl_chart_note = Gtk.Label(label="")
        self.tl_chart_note.add_css_class("lsg-muted")
        self.tl_chart_note.set_xalign(0.0)
        self.tl_chart_note.set_wrap(True)
        self.tl_chart_note.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.tl_chart_note.set_visible(False)
        sec_curve.append(self.tl_leg_cpu)
        sec_curve.append(self.tl_chart)
        sec_curve.append(self.tl_leg_rss)
        sec_curve.append(self.tl_mem_chart)
        sec_curve.append(self.tl_chart_note)

        # Events during its life
        sec_ev = self._make_detail_group(
            "Events during its life",
            "System events recorded while this process was running",
        )
        self.tl_events_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        sec_ev.append(self.tl_events_box)

        for sec in (sec_tl_id, sec_lin, sec_curve, sec_ev):
            tl_body.append(sec)
        tl_scroll.set_child(tl_body)

        self.tl_card.append(tl_hdr)
        self.tl_card.append(status_row)
        self.tl_card.append(tl_scroll)
        h_split.append(self.tl_card)

        box.append(h_split)
        self._reset_history_detail_pane(
            status_msg="Select a process to see its details",
            empty_chart_text="Select a process to see its usage over time",
        )
        return box

    def _set_tl_exit_badge(self, text: str, status: str, *, visible: bool = True) -> None:
        self.tl_exit_pill.set_visible(visible)
        for cls in ("lsg-pill", "lsg-pill-warn", "lsg-pill-crit", "lsg-muted"):
            self.tl_exit_pill.remove_css_class(cls)
        if status in ("WARN", "CRIT"):
            set_reading(self.tl_exit_pill, text, "OK")
            self.tl_exit_pill.add_css_class("lsg-pill")
            self.tl_exit_pill.add_css_class(f"lsg-pill-{status.lower()}")
            return
        set_reading(self.tl_exit_pill, text, status)
        if text == "Finished":
            self.tl_exit_pill.add_css_class("lsg-muted")

    def _reset_history_detail_pane(
        self,
        *,
        status_msg: str,
        empty_chart_text: str = "Select a process to see its usage over time",
        retryable: bool = False,
    ) -> None:
        self.tl_title.set_text("Process details")
        self._set_tl_exit_badge("—", "UNAVAILABLE", visible=False)
        self.tl_status.set_text(status_msg)
        self.tl_retry_btn.set_visible(retryable and self._last_hist_target is not None)
        for row in self.tl_rows.values():
            row.update("—", "UNAVAILABLE")
        self.tl_rows["cpu"].set_tooltip_text("Total CPU time spent in user space and kernel space")

        clear_box(self.tl_parent_box)
        plbl = Gtk.Label(label="—")
        plbl.add_css_class("lsg-muted")
        plbl.set_xalign(0.0)
        self.tl_parent_box.append(plbl)

        while (child := self.tl_children_flow.get_first_child()) is not None:
            self.tl_children_flow.remove(child)
        clbl = Gtk.Label(label="—")
        clbl.add_css_class("lsg-muted")
        clbl.set_xalign(0.0)
        self.tl_children_flow.append(clbl)

        self.tl_chart.set_series_list([], empty_text=empty_chart_text)
        self.tl_mem_chart.set_series_list([], empty_text="")
        self.tl_leg_cpu.set_visible(False)
        self.tl_leg_rss.set_visible(False)
        self.tl_mem_chart.set_visible(False)
        self.tl_leg_cpu.set_value("—")
        self.tl_leg_rss.set_value("—")
        self.tl_chart_note.set_text("")
        self.tl_chart_note.set_visible(False)
        clear_box(self.tl_events_box)

    def _retry_history_timeline(self) -> None:
        if self._last_hist_target is not None:
            self.select_history_process(*self._last_hist_target)

    def update(self, data: dict[str, Any]) -> None:
        self._last_data = data
        self._procmon_connected = bool(data.get("procmon_connected", False))
        if data.get("boot_id"):
            self._current_boot_id = str(data["boot_id"])
        self._update_procmon_banner(bool(data.get("daemon_up", False)))

        if self._mode != "live":
            return

        deep = data.get("deep")
        self._daemon_up = bool(data.get("daemon_up", False))
        self._has_deep = isinstance(deep, dict)

        self._update_scheduler_section(deep, self._daemon_up)
        self._update_gpu_wake_section(data, self._daemon_up)
        self._processes = list((deep.get("processes") or []) if isinstance(deep, dict) else [])
        self._render_process_table()

    def _update_procmon_banner(self, daemon_up: bool) -> None:
        if self._procmon_connected or not daemon_up:
            self.procmon_banner.set_visible(False)
            return
        self.procmon_banner.set_visible(True)
        self.procmon_banner_title.set_text("Process recorder is not running")
        self.procmon_banner_lbl.set_text(
            "New processes are not being recorded, though saved history is still available. "
            "In the project directory, install and start the recorder service:"
        )
        self.procmon_banner_cmd.set_visible(True)

    # ------------------------------------------------------------------
    # History (90d) On-Demand Queries & Rendering
    # ------------------------------------------------------------------
    def open_boot_history(self, boot_id: str) -> None:
        """Switch to History (90d) mode pre-filtered to the given boot_id."""
        self._hist_boot_id = str(boot_id)
        self._hist_since = "90d"
        self._time_seg.set_selected("90d")
        self.set_mode("history", notify=True, load_history=False)
        self.refresh_history(reload_boots=True, preferred_boot_id=str(boot_id))

    def refresh_history(self, reload_boots: bool = True, preferred_boot_id: str | None = None) -> None:
        self._history_loaded = True
        if not reload_boots:
            self.load_process_history()
            return

        self._boots_seq += 1
        seq = self._boots_seq
        target_boot = preferred_boot_id if preferred_boot_id is not None else self._hist_boot_id

        def worker() -> None:
            resp = self._query_fn("boot_sessions", {"limit": 60})
            GLib.idle_add(self._apply_boot_sessions, seq, resp, target_boot)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_boot_sessions(
        self,
        seq: int,
        resp: dict[str, Any] | None,
        preferred_boot_id: str | None,
    ) -> bool:
        if seq != self._boots_seq:
            return False
        if resp and resp.get("ok"):
            self._boot_sessions_error = None
            sessions = resp.get("boot_sessions") or []
        else:
            self._boot_sessions_error = _format_history_error(resp, "boot sessions")
            sessions = []
        self.render_boot_sessions(sessions, preferred_boot_id=preferred_boot_id)
        self.load_process_history()
        return False

    def render_boot_sessions(
        self,
        sessions: list[dict[str, Any]],
        preferred_boot_id: str | None = None,
    ) -> None:
        self._updating_boots_ui = True
        try:
            labels = ["All boots (90 days)"]
            choices: list[str | None] = [None]
            for b in sessions:
                bid = str(b.get("boot_id") or "")
                if not bid:
                    continue
                choices.append(bid)
                labels.append(_format_boot_label(b, self._current_boot_id))

            if preferred_boot_id and preferred_boot_id not in choices:
                choices.append(preferred_boot_id)
                labels.append(f"{preferred_boot_id[:12]}, selected boot")

            self._boot_choices = choices
            self._boot_labels = labels
            self.boot_strings.splice(0, self.boot_strings.get_n_items(), labels)

            target_idx = 0
            if preferred_boot_id and preferred_boot_id in choices:
                target_idx = choices.index(preferred_boot_id)
            elif self._hist_boot_id and self._hist_boot_id in choices:
                target_idx = choices.index(self._hist_boot_id)
            self._hist_boot_id = choices[target_idx]
            self.boot_dropdown.set_selected(target_idx)
            self._sync_boot_dropdown_checks()
        finally:
            self._updating_boots_ui = False

    def _on_boot_selected(self) -> None:
        if self._updating_boots_ui:
            return
        idx = int(self.boot_dropdown.get_selected())
        self._hist_boot_id = self._boot_choices[idx] if 0 <= idx < len(self._boot_choices) else None
        self._sync_boot_dropdown_checks()
        self.load_process_history()

    def _on_hist_search_changed(self) -> None:
        self._hist_search = self.hist_search_entry.get_text() or ""
        if self._hist_search_debounce_id is not None:
            GLib.source_remove(self._hist_search_debounce_id)
            self._hist_search_debounce_id = None
        self._hist_search_debounce_id = GLib.timeout_add(220, self._fire_debounced_hist_search)

    def _fire_debounced_hist_search(self) -> bool:
        self._hist_search_debounce_id = None
        self.load_process_history()
        return False

    def _set_time_filter(self, key: str) -> None:
        self._hist_since = key
        self._time_seg.set_selected(key)
        self.load_process_history()

    def load_process_history(self) -> None:
        self._hist_seq += 1
        seq = self._hist_seq
        params = build_history_query_params(
            boot_id=self._hist_boot_id,
            search_text=self._hist_search,
            since_key=self._hist_since,
            limit=150,
        )

        def worker() -> None:
            resp = self._query_fn("process_history", params)
            GLib.idle_add(self._apply_process_history, seq, resp)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_process_history(self, seq: int, resp: dict[str, Any] | None) -> bool:
        if seq != self._hist_seq:
            return False
        if not resp or not resp.get("ok"):
            self.render_history_rows([], error_msg=_format_history_error(resp, "process history"))
            return False
        self.render_history_rows(resp.get("processes") or [])
        return False

    def _clear_hist_col_groups(self) -> None:
        for entry in self._hist_col_heads:
            if entry is None:
                continue
            group, head = entry
            for widget in group.get_widgets():
                if widget is not head:
                    group.remove_widget(widget)

    def render_history_rows(self, rows: list[dict[str, Any]], error_msg: str | None = None) -> None:
        self._clear_hist_col_groups()
        clear_box(self.hist_list_box)
        self._hist_row_buttons.clear()

        if error_msg:
            self._boot_err_row.set_visible(False)
            self.hist_count_pill.set_text("")
            self.hist_count_pill.set_visible(False)
            self.hist_col_hdr.set_visible(False)

            err_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            lbl = Gtk.Label(label=error_msg)
            lbl.add_css_class("lsg-muted")
            lbl.set_xalign(0.0)
            lbl.set_wrap(True)
            lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            retry_btn = Gtk.Button(label="Retry")
            retry_btn.add_css_class("lsg-btn")
            retry_btn.set_halign(Gtk.Align.START)
            retry_btn.set_tooltip_text("Retry loading boot sessions and process history")
            retry_btn.connect("clicked", lambda *_: self.refresh_history(reload_boots=True))
            err_box.append(lbl)
            err_box.append(retry_btn)
            self.hist_list_box.append(err_box)
            return

        if self._boot_sessions_error:
            self._boot_err_lbl.set_text(self._boot_sessions_error)
            self._boot_err_row.set_visible(True)
        else:
            self._boot_err_row.set_visible(False)

        n = len(rows)
        self.hist_count_pill.set_text("1 process" if n == 1 else f"{n} processes")
        self.hist_count_pill.set_visible(True)

        if not rows:
            self.hist_col_hdr.set_visible(False)
            has_filters = bool(self._hist_search.strip()) or self._hist_boot_id is not None or self._hist_since != "90d"
            if has_filters:
                msg = "No past processes match your search or filters."
            elif not self._procmon_connected:
                msg = "No past processes have been recorded yet. Start the process recorder to capture future processes."
            else:
                msg = "No past processes have been recorded yet."
            lbl = Gtk.Label(label=msg)
            lbl.add_css_class("lsg-muted")
            lbl.set_xalign(0.0)
            lbl.set_wrap(True)
            lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            self.hist_list_box.append(lbl)
            return

        self.hist_col_hdr.set_visible(True)
        for idx, proc in enumerate(rows):
            b_id = str(proc.get("boot_id") or "")
            pid = int(proc["pid"])
            s_ticks = int(proc["start_ticks"])
            key = (b_id, pid, s_ticks)

            btn = Gtk.Button()
            btn.add_css_class("lsg-hist-row")
            if self._selected_hist_key == key:
                btn.add_css_class("active")

            outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
            top = HistoryRow(spacing=10, row_spacing=4, min_name_rem=5.5)

            pid_lbl = Gtk.Label(label=str(pid))
            pid_lbl.add_css_class("lsg-num")
            pid_lbl.add_css_class("lsg-muted")
            pid_lbl.set_xalign(0.0)
            pid_lbl.set_valign(Gtk.Align.CENTER)

            comm = str(proc.get("comm") or "?")
            comm_lbl = Gtk.Label(label=comm)
            comm_lbl.set_xalign(0.0)
            comm_lbl.set_valign(Gtk.Align.CENTER)
            comm_lbl.set_hexpand(True)
            comm_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            comm_lbl.set_tooltip_text(comm)

            raw_started = str(proc.get("started_at") or "")
            started_full = format_local_time(raw_started)
            started_short = format_history_started(raw_started)
            started_lbl = Gtk.Label(label=started_short)
            started_lbl.add_css_class("lsg-num")
            started_lbl.add_css_class("lsg-muted")
            started_lbl.set_xalign(0.0)
            started_lbl.set_valign(Gtk.Align.CENTER)
            if started_full != "—":
                started_lbl.set_tooltip_text(started_full)

            dur_txt = format_proc_duration(proc.get("started_at"), proc.get("ended_at"))
            dur_lbl = Gtk.Label(label=dur_txt)
            dur_lbl.add_css_class("lsg-num")
            dur_lbl.add_css_class("lsg-muted")
            dur_lbl.set_xalign(0.0)
            dur_lbl.set_valign(Gtk.Align.CENTER)

            ex_txt, ex_st = exit_status_badge(proc.get("exit_code"), proc.get("ended_at"))
            res_box = Gtk.Box()
            res_box.set_halign(Gtk.Align.START)
            res_box.set_valign(Gtk.Align.CENTER)
            if ex_st in ("WARN", "CRIT"):
                ex_widget: Gtk.Widget = make_status_pill(ex_txt, ex_st)
            else:
                ex_lbl = Gtk.Label()
                ex_lbl.set_xalign(0.0)
                ex_lbl.set_valign(Gtk.Align.CENTER)
                set_reading(ex_lbl, ex_txt, ex_st)
                if ex_txt == "Finished":
                    ex_lbl.add_css_class("lsg-muted")
                ex_widget = ex_lbl
            res_box.append(ex_widget)

            rss_txt = _fmt_kib(proc.get("peak_rss_kib"))
            rss_lbl = Gtk.Label(label=rss_txt)
            rss_lbl.add_css_class("lsg-num")
            rss_lbl.set_xalign(1.0)
            rss_lbl.set_valign(Gtk.Align.CENTER)

            cols = (pid_lbl, comm_lbl, started_lbl, dur_lbl, res_box, rss_lbl)
            for col_entry, widget in zip(self._hist_col_heads, cols):
                if col_entry is not None:
                    col_entry[0].add_widget(widget)
                top.append(widget)
            outer.append(top)

            cpu_txt = _fmt_cpu_ms(proc.get("cpu_user_ms"), proc.get("cpu_sys_ms"))
            read_txt = _fmt_bytes(proc.get("io_read_bytes"))
            write_txt = _fmt_bytes(proc.get("io_write_bytes"))
            sub_parts = [f"CPU {cpu_txt}", f"read {read_txt}", f"wrote {write_txt}"]
            cg_txt = str(proc.get("cgroup_unit") or "").strip()
            if cg_txt:
                sub_parts.append(cg_txt)
            sub_txt = ", ".join(sub_parts)
            sub = Gtk.Label(label=sub_txt)
            sub.add_css_class("lsg-num")
            sub.add_css_class("lsg-muted")
            sub.set_xalign(0.0)
            sub.set_ellipsize(Pango.EllipsizeMode.END)
            sub.set_max_width_chars(44)
            sub.set_tooltip_text(sub_txt)
            outer.append(sub)

            cmd_txt = str(proc.get("cmdline") or "").strip()
            if cmd_txt:
                cmd_lbl = Gtk.Label(label=cmd_txt)
                cmd_lbl.add_css_class("lsg-mono-muted")
                cmd_lbl.set_xalign(0.0)
                cmd_lbl.set_ellipsize(Pango.EllipsizeMode.END)
                cmd_lbl.set_max_width_chars(44)
                cmd_lbl.set_tooltip_text(cmd_txt)
                outer.append(cmd_lbl)

            btn.set_child(outer)
            btn.update_property([Gtk.AccessibleProperty.LABEL], [f"PID {pid}, {comm}, {ex_txt}, {rss_txt}"])
            btn.connect("clicked", lambda _, k=key: self.select_history_process(*k))
            row_target = (pid, comm, cmd_txt)
            self._hist_menu.attach(btn, lambda t=row_target: t)
            self._hist_row_buttons[key] = btn
            self.hist_list_box.append(btn)
            if idx < n - 1:
                self.hist_list_box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

    def select_history_process(self, boot_id: str, pid: int, start_ticks: int | None = None) -> None:
        self._last_hist_target = (str(boot_id), int(pid), start_ticks)
        if start_ticks is not None:
            self._selected_hist_key = (str(boot_id), int(pid), int(start_ticks))
        for k, btn in self._hist_row_buttons.items():
            if k == self._selected_hist_key:
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")

        self._tl_seq += 1
        seq = self._tl_seq
        self.tl_title.set_text("Process details")
        self._set_tl_exit_badge("—", "UNAVAILABLE", visible=False)
        self.tl_status.set_text(f"Loading details for PID {pid}...")
        self.tl_retry_btn.set_visible(False)

        payload: dict[str, Any] = {"boot_id": str(boot_id), "pid": int(pid)}
        if start_ticks is not None:
            payload["start_ticks"] = int(start_ticks)

        def worker() -> None:
            resp = self._query_fn("process_timeline", payload)
            GLib.idle_add(self._apply_timeline_result, seq, pid, resp)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_timeline_result(self, seq: int, pid: int, resp: dict[str, Any] | None) -> bool:
        if seq != self._tl_seq:
            return False
        if not resp:
            self.render_process_timeline(
                {
                    "ok": False,
                    "pid": pid,
                    "retryable": True,
                    "error": "The background service is not running or did not answer.",
                }
            )
        else:
            self.render_process_timeline(resp)
        return False

    def render_process_timeline(self, resp: dict[str, Any]) -> None:
        """Render a process_timeline RPC payload into the Process details pane."""
        if not resp.get("ok") or not isinstance(resp.get("instance"), dict):
            raw_err = str(resp.get("error") or "").strip()
            pid = resp.get("pid", "?")
            not_found = "not found" in raw_err.lower()
            if not_found:
                msg = f"No saved details were found for PID {pid}."
                retryable = False
            elif raw_err:
                msg = f"Could not load details for PID {pid}: {raw_err.rstrip('.')}."
                retryable = bool(resp.get("retryable", True))
            else:
                msg = f"Could not load details for PID {pid}."
                retryable = bool(resp.get("retryable", True))
            self._reset_history_detail_pane(
                status_msg=msg,
                empty_chart_text="No process selected",
                retryable=retryable,
            )
            return

        inst = resp["instance"]
        b_id = str(inst.get("boot_id") or "")
        pid = int(inst["pid"])
        s_ticks = int(inst["start_ticks"])
        comm = str(inst.get("comm") or "?")
        self._selected_hist_key = (b_id, pid, s_ticks)
        self._last_hist_target = (b_id, pid, s_ticks)
        self.tl_retry_btn.set_visible(False)

        ex_txt, ex_st = exit_status_badge(inst.get("exit_code"), inst.get("ended_at"))
        self.tl_title.set_text(f"{comm}, PID {pid}")
        self._set_tl_exit_badge(ex_txt, ex_st)

        start_s = format_local_time(str(inst.get("started_at") or ""))
        end_s = format_local_time(str(inst["ended_at"])) if inst.get("ended_at") else None
        dur = format_proc_duration(inst.get("started_at"), inst.get("ended_at"))
        if end_s and start_s != "—" and dur != "—":
            self.tl_status.set_text(f"Started {start_s} and ran for {dur}.")
        elif not inst.get("ended_at") and start_s != "—":
            self.tl_status.set_text(f"Started {start_s} and still running.")
        elif dur not in ("—", "Running"):
            self.tl_status.set_text(f"Ran for {dur}.")
        else:
            self.tl_status.set_text("Start and end times are not available.")

        self.tl_rows["pid"].update(
            f"{_fmt_val(pid)}, {_fmt_val(inst.get('ppid'))}, {_fmt_val(inst.get('uid'))}",
            "OK",
        )
        self.tl_rows["comm"].update(comm, "OK")
        self.tl_rows["exe"].update(_fmt_val(inst.get("exe")), "OK" if inst.get("exe") else "UNAVAILABLE")
        self.tl_rows["cmdline"].update(_fmt_val(inst.get("cmdline")), "OK" if inst.get("cmdline") else "UNAVAILABLE")
        self.tl_rows["cgroup"].update(_fmt_val(inst.get("cgroup_unit")), "OK" if inst.get("cgroup_unit") else "UNAVAILABLE")
        self.tl_rows["boot_id"].update(_fmt_val(b_id), "OK" if b_id else "UNAVAILABLE")

        if start_s != "—" or end_s:
            self.tl_rows["window"].update(
                f"{start_s}, {end_s if end_s else 'Still running'}",
                "OK",
            )
        else:
            self.tl_rows["window"].update("—", "UNAVAILABLE")

        peak_rss = inst.get("peak_rss_kib")
        thread_peak = inst.get("thread_peak")
        if peak_rss is not None or thread_peak is not None:
            self.tl_rows["resources"].update(
                f"{_fmt_kib(peak_rss)}, {_fmt_val(thread_peak)} threads",
                "OK",
            )
        else:
            self.tl_rows["resources"].update("—", "UNAVAILABLE")

        cpu_u = inst.get("cpu_user_ms")
        cpu_s = inst.get("cpu_sys_ms")
        cpu_total = _fmt_cpu_ms(cpu_u, cpu_s)
        self.tl_rows["cpu"].update(cpu_total, "OK" if cpu_total != "—" else "UNAVAILABLE")
        if cpu_u is not None or cpu_s is not None:
            self.tl_rows["cpu"].set_tooltip_text(
                f"User {_fmt_cpu_ms(cpu_u, 0)}, kernel {_fmt_cpu_ms(0, cpu_s)}"
            )
        else:
            self.tl_rows["cpu"].set_tooltip_text("Total CPU time spent in user space and kernel space")

        io_r = inst.get("io_read_bytes")
        io_w = inst.get("io_write_bytes")
        if io_r is not None or io_w is not None:
            self.tl_rows["io"].update(f"{_fmt_bytes(io_r)}, {_fmt_bytes(io_w)}", "OK")
        else:
            self.tl_rows["io"].update("—", "UNAVAILABLE")

        # Parent and children (ordinary buttons without arrows or pills)
        clear_box(self.tl_parent_box)
        parent = resp.get("parent")
        if isinstance(parent, dict):
            p_comm = str(parent.get("comm") or "?")
            p_pid = parent.get("pid", "?")
            p_txt = f"{p_comm}, PID {p_pid}"
            p_btn = Gtk.Button(label=p_txt)
            p_btn.add_css_class("lsg-btn")
            p_child = p_btn.get_child()
            if isinstance(p_child, Gtk.Label):
                p_child.set_ellipsize(Pango.EllipsizeMode.END)
            p_btn.set_tooltip_text(f"Show details for {p_txt}")
            p_btn.update_property([Gtk.AccessibleProperty.LABEL], [f"Parent process {p_txt}"])
            p_btn.connect(
                "clicked",
                lambda _, pb=str(parent.get("boot_id") or b_id), pp=int(parent["pid"]), pt=int(parent["start_ticks"]):
                self.select_history_process(pb, pp, pt),
            )
            self.tl_parent_box.append(p_btn)
        else:
            ppid = inst.get("ppid")
            plbl = Gtk.Label(label=f"PID {ppid} (not in recorded history)" if ppid else "None recorded")
            plbl.add_css_class("lsg-muted")
            plbl.set_xalign(0.0)
            plbl.set_wrap(True)
            plbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            self.tl_parent_box.append(plbl)

        while (child := self.tl_children_flow.get_first_child()) is not None:
            self.tl_children_flow.remove(child)
        children = resp.get("children") or []
        if not children:
            clbl = Gtk.Label(label="No child processes were started while this ran.")
            clbl.add_css_class("lsg-muted")
            clbl.set_xalign(0.0)
            clbl.set_wrap(True)
            clbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            self.tl_children_flow.append(clbl)
        else:
            for ch in children:
                cex, _ = exit_status_badge(ch.get("exit_code"), ch.get("ended_at"))
                c_comm = str(ch.get("comm") or "?")
                c_pid = ch.get("pid", "?")
                c_txt = f"{c_comm}, PID {c_pid} — {cex}" if cex != "—" else f"{c_comm}, PID {c_pid}"
                c_btn = Gtk.Button(label=c_txt)
                c_btn.add_css_class("lsg-btn")
                c_btn.set_halign(Gtk.Align.START)
                c_child = c_btn.get_child()
                if isinstance(c_child, Gtk.Label):
                    c_child.set_ellipsize(Pango.EllipsizeMode.END)
                c_btn.set_tooltip_text(f"Show details for {c_txt}")
                c_btn.update_property([Gtk.AccessibleProperty.LABEL], [f"Child process {c_txt}"])
                c_btn.connect(
                    "clicked",
                    lambda _, cb=str(ch.get("boot_id") or b_id), cp=int(ch["pid"]), ct=int(ch["start_ticks"]):
                    self.select_history_process(cb, cp, ct),
                )
                self.tl_children_flow.append(c_btn)

        # Resource charts (CPU % and Memory MiB on the same time range, each with its own axis)
        samples = resp.get("samples") or []
        cpu_vals = [float(s["cpu_pct"]) for s in samples if isinstance(s.get("cpu_pct"), (int, float))]
        rss_vals = [float(s["rss_kib"]) / 1024.0 for s in samples if isinstance(s.get("rss_kib"), (int, float))]
        self.tl_leg_cpu.set_value(f"{cpu_vals[-1]:.1f}%" if cpu_vals else "—")
        self.tl_leg_rss.set_value(f"{rss_vals[-1]:.1f} MiB" if rss_vals else "—")

        self.tl_chart_note.set_visible(True)
        if len(samples) >= 2 and (len(cpu_vals) >= 2 or len(rss_vals) >= 2):
            self.tl_leg_cpu.set_visible(True)
            self.tl_leg_rss.set_visible(True)
            if len(cpu_vals) >= 2:
                cpu_peak = max(cpu_vals)
                cpu_max = 100.0 if cpu_peak <= 100.0 else nice_axis_max(cpu_peak, minimum=100.0)
                self.tl_chart.set_series_list(
                    [ChartSeries("CPU%", cpu_vals, "series_cpu", unit="%", min_val=0.0, max_val=cpu_max, fill=True)]
                )
            else:
                self.tl_chart.set_series_list([], empty_text="No CPU readings recorded")

            if len(rss_vals) >= 2:
                mem_max = nice_axis_max(max(rss_vals), minimum=4.0)
                self.tl_mem_chart.set_series_list(
                    [ChartSeries("RSS", rss_vals, "series_memory", unit=" MiB", min_val=0.0, max_val=mem_max, fill=True)]
                )
            else:
                self.tl_mem_chart.set_series_list([], empty_text="No memory readings recorded")
            self.tl_mem_chart.set_visible(True)

            t0 = format_history_started(str(samples[0].get("ts") or ""))
            t1 = format_history_started(str(samples[-1].get("ts") or ""))
            span_txt = f" from {t0} to {t1}" if t0 != "—" and t1 != "—" else ""
            self.tl_chart_note.set_text(
                f"{len(samples)} checkpoints recorded{span_txt} "
                "(every 60 s when memory changed by 8 MiB or CPU reached 2%)."
            )
        else:
            self.tl_leg_cpu.set_visible(False)
            self.tl_leg_rss.set_visible(False)
            self.tl_mem_chart.set_series_list([], empty_text="")
            self.tl_mem_chart.set_visible(False)
            lifetime_sec = _lifetime_seconds(inst.get("started_at"), inst.get("ended_at"))
            ended_quickly = bool(inst.get("ended_at")) and lifetime_sec is not None and lifetime_sec < 120.0
            if len(samples) == 1:
                s0 = samples[0]
                empty_msg = (
                    "It ended after one 60-second reading"
                    if ended_quickly
                    else "Only one 60-second reading recorded so far"
                )
                self.tl_chart.set_series_list([], empty_text=empty_msg)
                self.tl_chart_note.set_text(
                    f"One reading recorded at {format_local_time(str(s0.get('ts') or ''))}: "
                    f"CPU {s0.get('cpu_pct', '—')}%, memory {_fmt_kib(s0.get('rss_kib'))}."
                )
            elif ended_quickly:
                self.tl_chart.set_series_list([], empty_text="No readings recorded")
                self.tl_chart_note.set_text(
                    "It ended before its use could be recorded (usage is sampled every 60 seconds)."
                )
            elif not inst.get("ended_at"):
                self.tl_chart.set_series_list([], empty_text="No 60-second readings recorded yet")
                self.tl_chart_note.set_text(
                    "Readings are recorded every 60 seconds when memory changes by 8 MiB or CPU reaches 2%."
                )
            else:
                self.tl_chart.set_series_list([], empty_text="Usage stayed steady while running")
                self.tl_chart_note.set_text(
                    "Memory changed by less than 8 MiB and CPU stayed under 2% at every 60-second check."
                )

        # Events during its life (using EventRow style)
        clear_box(self.tl_events_box)
        ov_events = resp.get("overlapping_events") or []
        if not ov_events:
            elbl = Gtk.Label(label="No system events happened while this process ran.")
            elbl.add_css_class("lsg-muted")
            elbl.set_xalign(0.0)
            elbl.set_wrap(True)
            elbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            self.tl_events_box.append(elbl)
        else:
            shown_events = ov_events[:40]
            ev_groups = (
                Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL),
                Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL),
                Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL),
            )
            for idx, ev in enumerate(shown_events):
                erow = EventRow(spacing=10, row_spacing=4, min_tail_rem=18.0)
                if idx < len(shown_events) - 1:
                    erow.add_css_class("lsg-row-sep")

                ts_l = Gtk.Label(label=format_local_time(str(ev.get("ts") or "")))
                ts_l.add_css_class("lsg-num")
                ts_l.add_css_class("lsg-muted")
                ts_l.set_xalign(0.0)
                ts_l.set_valign(Gtk.Align.CENTER)

                sev = str(ev.get("severity") or "INFO").upper()
                sev_box = Gtk.Box()
                sev_box.set_halign(Gtk.Align.START)
                sev_box.set_valign(Gtk.Align.CENTER)
                sev_box.append(make_severity_tag(sev))

                cat_text = format_event_category(ev.get("category"))
                cat_l = Gtk.Label(label=cat_text)
                cat_l.set_xalign(0.0)
                cat_l.set_valign(Gtk.Align.CENTER)
                cat_l.set_ellipsize(Pango.EllipsizeMode.END)
                cat_l.set_max_width_chars(24)
                cat_l.set_tooltip_text(cat_text)

                msg_l = Gtk.Label(label=str(ev.get("message") or ""))
                msg_l.set_xalign(0.0)
                msg_l.set_valign(Gtk.Align.START)
                msg_l.set_hexpand(True)
                msg_l.set_wrap(True)
                msg_l.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
                msg_l.set_max_width_chars(36)

                for grp, cell in zip(ev_groups, (ts_l, sev_box, cat_l)):
                    grp.add_widget(cell)
                erow.append(ts_l)
                erow.append(sev_box)
                erow.append(cat_l)
                erow.append(msg_l)
                self.tl_events_box.append(erow)

    # ------------------------------------------------------------------
    # Live Kernel Mode Methods
    # ------------------------------------------------------------------
    def _update_scheduler_section(self, deep: dict[str, Any] | None, daemon_up: bool = True) -> None:
        sched = deep.get("scheduler") if isinstance(deep, dict) else None
        cpus = (deep.get("cpus") or []) if isinstance(deep, dict) else []
        runnable_top = (deep.get("runnable_top") or []) if isinstance(deep, dict) else []

        if isinstance(sched, dict):
            pr = sched.get("procs_running")
            ctxt = sched.get("ctxt_per_sec")
            self.lbl_procs_running.set_text(f"Running processes {pr if pr is not None else '—'}")
            self.lbl_ctxt_sec.set_text(
                f"Context switches {int(round(ctxt))} per second"
                if isinstance(ctxt, (int, float))
                else "Context switches —"
            )
        else:
            self.lbl_procs_running.set_text("Running processes —")
            self.lbl_ctxt_sec.set_text("Context switches —")

        if cpus:
            total_run = sum(int(c.get("runnable_threads") or 0) for c in cpus)
            self.lbl_runnable_count.set_text(f"Threads waiting for a CPU {total_run}")
        else:
            self.lbl_runnable_count.set_text("Threads waiting for a CPU —")

        if not cpus:
            if self._runq_sig != ():
                clear_box(self.runq_box)
                self._runq_widgets.clear()
                self.runq_box.set_visible(False)
                self._runq_sig = ()
        else:
            cpu_ids = [int(c["cpu_id"]) for c in cpus]
            sig = tuple(cpu_ids)
            if sig != self._runq_sig:
                clear_box(self.runq_box)
                self._runq_widgets.clear()
                grid = Columns((8, 4, 2), 4.8, spacing=16)
                for cpu_id in cpu_ids:
                    cell = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                    cell.set_tooltip_text(f"Threads waiting on cpu{cpu_id} (/proc/[pid]/task/[tid]/stat)")
                    name_lbl = Gtk.Label(label=f"cpu{cpu_id}")
                    name_lbl.add_css_class("lsg-num")
                    name_lbl.add_css_class("lsg-muted")
                    name_lbl.set_width_chars(5)
                    name_lbl.set_xalign(0.0)
                    cnt_lbl = Gtk.Label(label="0")
                    cnt_lbl.add_css_class("lsg-num")
                    cnt_lbl.set_width_chars(2)
                    cnt_lbl.set_xalign(1.0)
                    cell.append(name_lbl)
                    cell.append(cnt_lbl)
                    grid.append(cell)
                    self._runq_widgets[cpu_id] = (cell, cnt_lbl)
                self.runq_box.append(grid)
                self.runq_box.set_visible(True)
                self._runq_sig = sig

            by_cpu = {int(c["cpu_id"]): int(c.get("runnable_threads") or 0) for c in cpus}
            for cpu_id, (_, cnt_lbl) in self._runq_widgets.items():
                cnt = by_cpu.get(cpu_id, 0)
                set_reading(cnt_lbl, str(cnt), "CRIT" if cnt > 1 else "OK")

        if runnable_top:
            top_txt = ", ".join(
                f"{t.get('comm', '?')} ({t.get('tid', '?')}, cpu{t.get('cpu_id', '?')})"
                for t in runnable_top[:6]
            )
            self.lbl_runnable_top.set_text(f"Active threads: {top_txt}")
        elif isinstance(deep, dict) and "runnable_top" in deep:
            self.lbl_runnable_top.set_text("No user threads waiting for a CPU in this sample")
        elif not daemon_up:
            self.lbl_runnable_top.set_text("No queue readings yet")
        else:
            self.lbl_runnable_top.set_text("Waiting for the first detailed readings")

    def _update_gpu_wake_section(self, data: dict[str, Any], daemon_up: bool = True) -> None:
        all_events = data.get("events") or []
        wake_events = (
            data["gpu_wake_events"]
            if "gpu_wake_events" in data and data["gpu_wake_events"] is not None
            else [ev for ev in all_events if ev.get("category") == "gpu_wake"]
        )
        sleep_dur_by_start: dict[str, Any] = {}
        for ev in all_events:
            if ev.get("category") == "gpu_sleep" and isinstance(ev.get("data"), dict):
                st_at = ev["data"].get("started_at")
                if st_at:
                    sleep_dur_by_start[str(st_at)] = ev["data"].get("active_duration_sec")

        visible_wakes = wake_events[:5]
        sig = (
            daemon_up,
            len(wake_events),
            tuple(
                (
                    ev.get("id"),
                    ev.get("ts"),
                    sleep_dur_by_start.get(str((ev.get("data") or {}).get("started_at", ""))),
                )
                for ev in visible_wakes
            ),
        )
        if sig == self._wake_sig:
            return
        self._wake_sig = sig

        for grp in self._wake_col_groups:
            for widget in grp.get_widgets():
                grp.remove_widget(widget)
        clear_box(self.wake_box)

        if not wake_events:
            self.wake_pill.set_text("")
            self.wake_pill.set_visible(False)
            msg = (
                "The GPU has stayed asleep"
                if daemon_up
                else "No GPU wake-ups recorded yet"
            )
            lbl = Gtk.Label(label=msg)
            lbl.add_css_class("lsg-muted")
            lbl.set_xalign(0.0)
            lbl.set_wrap(True)
            lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            self.wake_box.append(lbl)
            return

        n = len(wake_events)
        self.wake_pill.set_text("1 wake-up" if n == 1 else f"{n} wake-ups")
        self.wake_pill.set_visible(True)
        for idx, ev in enumerate(visible_wakes):
            row = EventRow(spacing=12, row_spacing=4)
            if idx < len(visible_wakes) - 1:
                row.add_css_class("lsg-row-sep")

            ts_lbl = Gtk.Label(label=format_local_time(str(ev.get("ts", ""))))
            ts_lbl.add_css_class("lsg-num")
            ts_lbl.add_css_class("lsg-muted")
            ts_lbl.set_xalign(0.0)
            ts_lbl.set_valign(Gtk.Align.CENTER)

            ev_data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
            started_at = str(ev_data.get("started_at", ""))
            dur = sleep_dur_by_start.get(started_at)
            dur_lbl = Gtk.Label(label=_fmt_wake_duration(dur))
            dur_lbl.add_css_class("lsg-num")
            if dur is None:
                dur_lbl.add_css_class("lsg-muted")
            dur_lbl.set_xalign(0.0)
            dur_lbl.set_valign(Gtk.Align.CENTER)

            culprits = ev_data.get("culprits") if isinstance(ev_data.get("culprits"), list) else []
            if culprits:
                parts = []
                tip_parts = []
                for c in culprits[:3]:
                    comm = c.get("comm") or c.get("name") or "Unknown"
                    pid = c.get("pid")
                    cmd = str(c.get("cmdline") or "").strip()
                    part = f"{comm} (PID {pid})" if pid is not None else str(comm)
                    parts.append(part)
                    tip_parts.append(f"{part}: {cmd}" if cmd else part)
                culprit_txt = ", ".join(parts)
                tip_txt = "\n".join(tip_parts)
            else:
                culprit_txt = str(ev.get("message") or "Unknown program")
                tip_txt = culprit_txt

            culprit_lbl = Gtk.Label(label=culprit_txt)
            culprit_lbl.set_xalign(0.0)
            culprit_lbl.set_valign(Gtk.Align.START)
            culprit_lbl.set_hexpand(True)
            culprit_lbl.set_wrap(True)
            culprit_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            culprit_lbl.set_max_width_chars(36)
            culprit_lbl.set_tooltip_text(tip_txt)

            self._wake_col_groups[0].add_widget(ts_lbl)
            self._wake_col_groups[1].add_widget(dur_lbl)
            row.append(ts_lbl)
            row.append(dur_lbl)
            row.append(culprit_lbl)
            self.wake_box.append(row)

    def _on_search_changed(self) -> None:
        self._search_query = self.search_entry.get_text() or ""
        self.proc_scroll.get_vadjustment().set_value(0.0)
        self._render_process_table()

    def _set_sort_mode(self, mode: str) -> None:
        self._sort_mode = mode
        self._sort_seg.set_selected(mode)
        self.proc_scroll.get_vadjustment().set_value(0.0)
        self._render_process_table()

    def _clear_proc_col_groups(self) -> None:
        for entry in self._proc_col_heads:
            if entry is None:
                continue
            group, head = entry
            for widget in group.get_widgets():
                if widget is not head:
                    group.remove_widget(widget)

    def _render_process_table(self) -> None:
        rows = filter_and_sort_processes(self._processes, self._search_query, self._sort_mode)
        if not self._processes and (not self._daemon_up or not self._has_deep):
            self.proc_count_pill.set_text("")
            self.proc_count_pill.set_visible(False)
        else:
            n = len(rows)
            self.proc_count_pill.set_text("1 process" if n == 1 else f"{n} processes")
            self.proc_count_pill.set_visible(True)

        sig = (
            self._daemon_up,
            self._has_deep,
            bool(self._processes),
            tuple(
                (
                    p.get("pid"),
                    p.get("state"),
                    p.get("threads"),
                    p.get("rss_kib"),
                    p.get("cpu_id"),
                    p.get("comm"),
                    p.get("cmdline"),
                )
                for p in rows
            ),
        )
        if sig == self._proc_sig:
            return
        self._proc_sig = sig

        if not rows:
            self._clear_proc_col_groups()
            clear_box(self.proc_list_box)
            self._proc_buttons.clear()
            self._proc_meta.clear()
            self._proc_rows.clear()
            self.proc_col_hdr.set_visible(False)
            if self._processes:
                empty_msg = "No processes match your search"
            elif not self._daemon_up:
                empty_msg = "No process list yet"
            elif not self._has_deep:
                empty_msg = "Waiting for the first detailed readings"
            else:
                empty_msg = "No processes reported"
            lbl = Gtk.Label(label=empty_msg)
            lbl.add_css_class("lsg-muted")
            lbl.set_xalign(0.0)
            lbl.set_wrap(True)
            lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            self.proc_list_box.append(lbl)
            return

        self.proc_col_hdr.set_visible(True)
        pid_order = tuple(int(p["pid"]) for p in rows)
        if pid_order == tuple(self._proc_rows):
            for proc in rows:
                pid = int(proc["pid"])
                btn, _pid_l, st_l, comm_l, th_l, rss_l, cpu_l, cmd_l = self._proc_rows[pid]
                st_text, st_status = _format_proc_state(proc.get("state"))
                comm = str(proc.get("comm") or "?")
                threads = int(proc.get("threads") or 1)
                rss_txt = _fmt_proc_mem(proc.get("rss_kib"))
                cpu_id = proc.get("cpu_id")
                cpu_txt = str(cpu_id) if cpu_id is not None else "—"
                cmdline = str(proc.get("cmdline") or "")
                self._proc_meta[pid] = {"pid": pid, "name": comm, "cmdline": cmdline.strip()}

                set_reading(st_l, st_text, st_status)
                if comm_l.get_text() != comm:
                    comm_l.set_text(comm)
                    comm_l.set_tooltip_text(comm)
                th_str = str(threads)
                if th_l.get_text() != th_str:
                    th_l.set_text(th_str)
                if rss_l.get_text() != rss_txt:
                    rss_l.set_text(rss_txt)
                if cpu_l.get_text() != cpu_txt:
                    cpu_l.set_text(cpu_txt)
                if cmdline:
                    if cmd_l.get_text() != cmdline:
                        cmd_l.set_text(cmdline)
                        cmd_l.set_tooltip_text(cmdline)
                    cmd_l.set_visible(True)
                else:
                    cmd_l.set_visible(False)
                btn.update_property([Gtk.AccessibleProperty.LABEL], [f"PID {pid}, {comm}, {st_text}, {rss_txt}"])
                if self._selected_pid == pid:
                    btn.add_css_class("active")
                else:
                    btn.remove_css_class("active")
            return

        vadj = self.proc_scroll.get_vadjustment()
        saved_scroll = float(vadj.get_value())
        focused_pid: int | None = None
        for fpid, fbtn in self._proc_buttons.items():
            if fbtn.has_focus():
                focused_pid = fpid
                break

        self._clear_proc_col_groups()
        clear_box(self.proc_list_box)
        self._proc_buttons.clear()
        self._proc_meta.clear()
        self._proc_rows.clear()

        for idx, proc in enumerate(rows):
            pid = int(proc["pid"])
            st_text, st_status = _format_proc_state(proc.get("state"))
            comm = str(proc.get("comm") or "?")
            threads = int(proc.get("threads") or 1)
            rss_txt = _fmt_proc_mem(proc.get("rss_kib"))
            cpu_id = proc.get("cpu_id")
            cpu_txt = str(cpu_id) if cpu_id is not None else "—"
            cmdline = str(proc.get("cmdline") or "")

            btn = Gtk.Button()
            btn.add_css_class("lsg-proc-row")
            btn.update_property([Gtk.AccessibleProperty.LABEL], [f"PID {pid}, {comm}, {st_text}, {rss_txt}"])
            if self._selected_pid == pid:
                btn.add_css_class("active")

            outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            top = ProcessRow(spacing=12, row_spacing=3)

            pid_lbl = Gtk.Label(label=str(pid))
            pid_lbl.add_css_class("lsg-num")
            pid_lbl.add_css_class("lsg-muted")
            pid_lbl.set_xalign(0.0)
            pid_lbl.set_valign(Gtk.Align.CENTER)

            st_lbl = Gtk.Label()
            st_lbl.set_xalign(0.0)
            st_lbl.set_valign(Gtk.Align.CENTER)
            set_reading(st_lbl, st_text, st_status)

            comm_lbl = Gtk.Label(label=comm)
            comm_lbl.set_xalign(0.0)
            comm_lbl.set_valign(Gtk.Align.CENTER)
            comm_lbl.set_hexpand(True)
            comm_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            comm_lbl.set_tooltip_text(comm)

            th_lbl = Gtk.Label(label=str(threads))
            th_lbl.add_css_class("lsg-num")
            th_lbl.add_css_class("lsg-muted")
            th_lbl.set_xalign(1.0)
            th_lbl.set_valign(Gtk.Align.CENTER)

            rss_lbl = Gtk.Label(label=rss_txt)
            rss_lbl.add_css_class("lsg-num")
            rss_lbl.set_xalign(1.0)
            rss_lbl.set_valign(Gtk.Align.CENTER)

            cpu_lbl = Gtk.Label(label=cpu_txt)
            cpu_lbl.add_css_class("lsg-num")
            cpu_lbl.add_css_class("lsg-muted")
            cpu_lbl.set_xalign(1.0)
            cpu_lbl.set_valign(Gtk.Align.CENTER)

            cols = (pid_lbl, st_lbl, comm_lbl, th_lbl, rss_lbl, cpu_lbl)
            for col_entry, widget in zip(self._proc_col_heads, cols):
                if col_entry is not None:
                    col_entry[0].add_widget(widget)
                top.append(widget)
            outer.append(top)

            cmd_lbl = Gtk.Label(label=cmdline)
            cmd_lbl.add_css_class("lsg-mono-muted")
            cmd_lbl.set_xalign(0.0)
            cmd_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            cmd_lbl.set_max_width_chars(40)
            if cmdline:
                cmd_lbl.set_tooltip_text(cmdline)
            else:
                cmd_lbl.set_visible(False)
            outer.append(cmd_lbl)

            btn.set_child(outer)
            btn.connect("clicked", lambda _, target_pid=pid: self.select_pid(target_pid))
            self._proc_meta[pid] = {"pid": pid, "name": comm, "cmdline": cmdline.strip()}
            self._proc_menu.attach(
                btn,
                lambda target_pid=pid: (
                    int(self._proc_meta[target_pid]["pid"]),
                    str(self._proc_meta[target_pid]["name"]),
                    str(self._proc_meta[target_pid]["cmdline"]),
                ),
            )
            self._proc_buttons[pid] = btn
            self._proc_rows[pid] = (btn, pid_lbl, st_lbl, comm_lbl, th_lbl, rss_lbl, cpu_lbl, cmd_lbl)
            self.proc_list_box.append(btn)
            if idx < len(rows) - 1:
                self.proc_list_box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        if saved_scroll > 0.0:
            vadj.set_value(saved_scroll)
        if focused_pid is not None and focused_pid in self._proc_buttons:
            self._proc_buttons[focused_pid].grab_focus()

    def select_pid(self, pid: int) -> None:
        self._selected_pid = int(pid)
        for p, btn in self._proc_buttons.items():
            if p == self._selected_pid:
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")
        self.btn_inspect_refresh.set_sensitive(True)
        self._refresh_selected_pid()

    def _refresh_selected_pid(self) -> None:
        if self._selected_pid is None:
            return
        pid = self._selected_pid
        self._inspect_seq += 1
        seq = self._inspect_seq
        self.drawer_title.set_text("Process details")
        self.drawer_status.remove_css_class("lsg-card-title")
        self.drawer_status.add_css_class("lsg-muted")
        self.drawer_status.set_text(f"Loading details for PID {pid}...")
        self.drawer_status.set_tooltip_text(f"/proc/{pid}")

        def worker() -> None:
            try:
                resp = self._inspect_fn(pid)
            except Exception as exc:
                resp = {"ok": False, "pid": pid, "error": str(exc)}
            GLib.idle_add(self._apply_inspect_result, seq, pid, resp)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_inspect_result(self, seq: int, pid: int, resp: dict[str, Any] | None) -> bool:
        if seq != self._inspect_seq:
            return False
        if not resp:
            self.render_inspect_payload({"ok": False, "pid": pid, "error": "Background service not running or unreachable"})
        else:
            self.render_inspect_payload(resp)
        return False

    def render_inspect_payload(self, resp: dict[str, Any]) -> None:
        """Render an inspect_pid response (including exited PIDs or permission-restricted fields)."""
        pid = resp.get("pid", self._selected_pid or "?")
        self.drawer_title.set_text("Process details")
        if not resp.get("ok"):
            err = str(resp.get("error") or "process unavailable")
            self.drawer_status.remove_css_class("lsg-card-title")
            self.drawer_status.add_css_class("lsg-muted")
            self.drawer_status.set_text(f"PID {pid}: {err}")
            self.drawer_status.set_tooltip_text(None)
            for group in (self.id_rows, self.sch_rows, self.mem_rows, self.io_rows):
                for row in group.values():
                    row.update("—", "UNAVAILABLE")
            self.fds_summary_lbl.set_text("Count: —")
            clear_box(self.fds_list_box)
            self._fds_scroll.set_visible(False)
            self.threads_summary_lbl.set_text("Count: —")
            clear_box(self.threads_list_box)
            self._threads_scroll.set_visible(False)
            return

        ident = resp.get("identity") or {}
        sched = resp.get("scheduler") or {}
        mem = resp.get("memory") or {}
        io_data = resp.get("io") or {}
        fds = resp.get("fds") or {}
        threads = resp.get("threads") or []

        comm = _fmt_val(ident.get("comm"))
        self.drawer_status.remove_css_class("lsg-muted")
        self.drawer_status.add_css_class("lsg-card-title")
        self.drawer_status.set_text(f"{comm}, PID {pid}")
        self.drawer_status.set_tooltip_text(f"Live kernel details from {resp.get('source', f'/proc/{pid}')}")

        # Identity
        self._sec_id.set_tooltip_text(f"{ident.get('source', f'/proc/{pid}/stat')}, cmdline, exe, cgroup")
        self.id_rows["pid"].update(
            f"{_fmt_val(ident.get('pid'))}, {_fmt_val(ident.get('ppid'))}, {_fmt_val(ident.get('uid'))}",
            "OK",
        )
        self.id_rows["comm"].update(comm, "OK")
        exe_val = ident.get("exe")
        if exe_val:
            self.id_rows["exe"].update(str(exe_val), "OK")
        else:
            self.id_rows["exe"].update(_fmt_val(ident.get("exe_reason")), "UNAVAILABLE")
        self.id_rows["cmdline"].update(_fmt_val(ident.get("cmdline")), "OK" if ident.get("cmdline") else "UNAVAILABLE")
        self.id_rows["cgroup"].update(_fmt_val(ident.get("cgroup")), "OK" if ident.get("cgroup") else "UNAVAILABLE")

        # Scheduler
        self._sec_sch.set_tooltip_text(f"{sched.get('source') or f'/proc/{pid}/stat'}, status, wchan")
        st_word, st_status = _format_proc_state(sched.get("state"))
        raw_wchan = sched.get("wchan")
        if raw_wchan is None or str(raw_wchan).strip() == "":
            wchan_txt = "—"
        elif str(raw_wchan).strip() == "0":
            wchan_txt = "not waiting"
        else:
            wchan_txt = str(raw_wchan).strip()
        self.sch_rows["state"].update(
            f"{st_word}, {wchan_txt}" if st_word != "—" else "—",
            st_status if st_word == "—" or st_status == "CRIT" else "OK",
        )
        cpu_val = _fmt_val(sched.get("last_cpu"))
        cpu_txt = f"cpu{cpu_val}" if cpu_val != "—" else "—"
        self.sch_rows["cpu"].update(
            f"{cpu_txt}, {_fmt_val(sched.get('num_threads'))} threads, nice {_fmt_val(sched.get('nice'))}",
            "OK",
        )
        vol_ctxt = sched.get("voluntary_ctxt_switches")
        nonvol_ctxt = sched.get("nonvoluntary_ctxt_switches")
        self.sch_rows["ctxt"].update(
            f"{_fmt_val(vol_ctxt)}, {_fmt_val(nonvol_ctxt)}",
            "OK" if vol_ctxt is not None or nonvol_ctxt is not None else "UNAVAILABLE",
        )

        # Memory
        mem_src = str(mem.get("source") or f"/proc/{pid}/smaps_rollup")
        if mem.get("reason"):
            mem_src = f"{mem_src} ({mem['reason']})"
        self._sec_mem.set_tooltip_text(mem_src)
        self.mem_rows["rss_pss"].update(
            f"{_fmt_kib(mem.get('rss_kib'))}, {_fmt_kib(mem.get('pss_kib'))}",
            "OK" if mem.get("rss_kib") is not None else "UNAVAILABLE",
        )
        self.mem_rows["swap_vsize"].update(
            f"{_fmt_kib(mem.get('swap_kib'))}, {_fmt_kib(mem.get('vsize_kib'))}",
            "OK" if mem.get("vsize_kib") is not None else "UNAVAILABLE",
        )

        # I/O
        io_src = str(io_data.get("source") or f"/proc/{pid}/io")
        if io_data.get("reason"):
            io_src = f"{io_src} ({io_data['reason']})"
        self._sec_io.set_tooltip_text(io_src)
        io_ok = io_data.get("rchar") is not None or io_data.get("read_bytes") is not None
        if io_ok:
            self.io_rows["chars"].update(
                f"{_fmt_bytes(io_data.get('rchar'))}, {_fmt_bytes(io_data.get('wchar'))}",
                "OK",
            )
            self.io_rows["bytes"].update(
                f"{_fmt_bytes(io_data.get('read_bytes'))}, {_fmt_bytes(io_data.get('write_bytes'))}",
                "OK",
            )
        else:
            io_fallback = str(io_data.get("reason") or "—")
            self.io_rows["chars"].update(io_fallback, "UNAVAILABLE")
            self.io_rows["bytes"].update(io_fallback, "UNAVAILABLE")

        # Open files
        self._sec_fds.set_tooltip_text(str(fds.get("source") or f"/proc/{pid}/fd/*"))
        clear_box(self.fds_list_box)
        fd_count = fds.get("count")
        fd_reason = fds.get("reason")
        if fd_reason and fd_count is None:
            self.fds_summary_lbl.set_text(f"Count: — ({fd_reason})")
            self._fds_scroll.set_visible(False)
        else:
            sample = fds.get("sample") or []
            suffix = f" (showing {len(sample)})" if isinstance(fd_count, int) and fd_count > len(sample) else ""
            self.fds_summary_lbl.set_text(f"Count: {_fmt_val(fd_count)}{suffix}")
            for entry in sample:
                fd_txt = f"fd {entry.get('fd', '?')}: {entry.get('target', '?')}"
                lbl = Gtk.Label(label=fd_txt)
                lbl.add_css_class("lsg-mono-muted")
                lbl.set_xalign(0.0)
                lbl.set_ellipsize(Pango.EllipsizeMode.END)
                lbl.set_tooltip_text(fd_txt)
                self.fds_list_box.append(lbl)
            if not sample:
                lbl = Gtk.Label(label="No open file descriptors visible")
                lbl.add_css_class("lsg-muted")
                lbl.set_xalign(0.0)
                lbl.set_wrap(True)
                self.fds_list_box.append(lbl)
            self._fds_scroll.set_visible(True)

        # Threads
        self._sec_threads.set_tooltip_text(f"/proc/{pid}/task/*/stat")
        clear_box(self.threads_list_box)
        self.threads_summary_lbl.set_text(f"Count: {len(threads)}")
        for th in threads[:64]:
            t_state, _ = _format_proc_state(th.get("state"))
            t_cpu = th.get("cpu_id")
            t_cpu_txt = f"cpu{t_cpu}" if t_cpu is not None else "—"
            th_txt = f"Thread {th.get('tid', '?')}, {th.get('comm', '?')}, {t_state}, {t_cpu_txt}"
            lbl = Gtk.Label(label=th_txt)
            lbl.add_css_class("lsg-muted")
            lbl.add_css_class("lsg-num")
            lbl.set_xalign(0.0)
            lbl.set_ellipsize(Pango.EllipsizeMode.END)
            lbl.set_tooltip_text(th_txt)
            self.threads_list_box.append(lbl)
        if not threads:
            lbl = Gtk.Label(label="No thread entries visible")
            lbl.add_css_class("lsg-muted")
            lbl.set_xalign(0.0)
            lbl.set_wrap(True)
            self.threads_list_box.append(lbl)
        self._threads_scroll.set_visible(True)
