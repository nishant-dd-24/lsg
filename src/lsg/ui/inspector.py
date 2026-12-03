"""Live Kernel & Process Explorer page for the LSG GTK4 dashboard."""
from __future__ import annotations

import threading
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("GLib", "2.0")
from gi.repository import GLib, Gtk, Pango

from lsg.common.client import query_daemon
from lsg.ui.widgets import (
    TelemetryRow,
    clear_box,
    format_local_time,
    make_card,
    make_section_label,
    make_status_pill,
    update_status_pill,
)

SORT_OPTIONS = (
    ("rss", "RSS"),
    ("threads", "Threads"),
    ("pid", "PID"),
    ("runnable", "Runnable First"),
)


def filter_and_sort_processes(
    processes: list[dict[str, Any]],
    query: str = "",
    sort_mode: str = "runnable",
) -> list[dict[str, Any]]:
    """Filter processes by comm/pid/cmdline and sort by the selected mode."""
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


def _fmt_kib(val: Any) -> str:
    if not isinstance(val, (int, float)):
        return "—"
    kib = float(val)
    if kib >= 1024.0:
        return f"{kib / 1024.0:.1f} MiB"
    return f"{int(round(kib))} KiB"


def _fmt_bytes(val: Any) -> str:
    if not isinstance(val, (int, float)):
        return "—"
    b = float(val)
    if b >= 1024.0 * 1024.0:
        return f"{b / (1024.0 * 1024.0):.2f} MiB"
    if b >= 1024.0:
        return f"{b / 1024.0:.1f} KiB"
    return f"{int(round(b))} B"


def _fmt_val(val: Any) -> str:
    if val is None or val == "":
        return "—"
    return str(val)


class InspectorPage:
    """Live Kernel & Process Explorer (Scheduler Queue, gpu_wake Attribution, Process Table, PID Drawer)."""

    def __init__(
        self,
        inspect_fn: Callable[[int], dict[str, Any] | None] | None = None,
    ) -> None:
        self._inspect_fn = inspect_fn or (lambda pid: query_daemon("inspect_pid", {"pid": pid}, timeout=3.0))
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

        self.root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)

        # 1. Scheduler & Runnable Queue Header
        sched_card = make_card(elevated=True, spacing=8)
        sched_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        sched_title = make_section_label("Scheduler & Runnable Queue")
        sched_title.set_hexpand(True)
        sched_title.set_valign(Gtk.Align.CENTER)
        self.tier_pill = make_status_pill("Tier 0", "UNAVAILABLE")
        sched_hdr.append(sched_title)
        sched_hdr.append(self.tier_pill)

        sched_src = Gtk.Label(label="/proc/stat · /proc/[pid]/task/[tid]/stat")
        sched_src.add_css_class("lsg-mono-muted")
        sched_src.set_xalign(0.0)
        sched_card.set_tooltip_text("/proc/stat + /proc/[pid]/task/[tid]/stat")

        kpi_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        self.lbl_procs_running = Gtk.Label(label="procs_running: —")
        self.lbl_procs_running.add_css_class("lsg-mono")
        self.lbl_ctxt_sec = Gtk.Label(label="ctxt/s: —")
        self.lbl_ctxt_sec.add_css_class("lsg-mono")
        self.lbl_runnable_count = Gtk.Label(label="runnable threads: —")
        self.lbl_runnable_count.add_css_class("lsg-mono-muted")
        self.lbl_runnable_count.set_hexpand(True)
        self.lbl_runnable_count.set_xalign(1.0)
        kpi_row.append(self.lbl_procs_running)
        kpi_row.append(self.lbl_ctxt_sec)
        kpi_row.append(self.lbl_runnable_count)

        self.runq_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.lbl_runnable_top = Gtk.Label(label="Waiting for Tier 2 tasks telemetry...")
        self.lbl_runnable_top.add_css_class("lsg-mono-muted")
        self.lbl_runnable_top.set_xalign(0.0)
        self.lbl_runnable_top.set_ellipsize(Pango.EllipsizeMode.END)

        sched_card.append(sched_hdr)
        sched_card.append(sched_src)
        sched_card.append(kpi_row)
        sched_card.append(self.runq_box)
        sched_card.append(self.lbl_runnable_top)
        self.root.append(sched_card)

        # 2. Recent gpu_wake Attribution Strip
        wake_card = make_card(spacing=8)
        wake_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        wake_title = make_section_label("Recent dGPU Wake Attribution (gpu_wake)")
        wake_title.set_hexpand(True)
        wake_title.set_valign(Gtk.Align.CENTER)
        self.wake_pill = make_status_pill("D3cold Calm", "OK")
        wake_hdr.append(wake_title)
        wake_hdr.append(self.wake_pill)

        wake_src = Gtk.Label(label="/sys/bus/pci/devices/0000:01:00.0/power/runtime_status · /proc/<pid>/fd/*")
        wake_src.add_css_class("lsg-mono-muted")
        wake_src.set_xalign(0.0)
        wake_src.set_ellipsize(Pango.EllipsizeMode.END)
        wake_card.set_tooltip_text("/sys/bus/pci/devices/0000:01:00.0/power/runtime_status + /proc/<pid>/fd/*")

        self.wake_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        wake_card.append(wake_hdr)
        wake_card.append(wake_src)
        wake_card.append(self.wake_box)
        self.root.append(wake_card)

        # 3 & 4. Split Grid: Live Process & Thread Table | On-Demand Kernel Process Drawer
        split = Gtk.Grid(column_spacing=14, row_spacing=14)
        split.set_column_homogeneous(True)
        split.set_vexpand(True)

        # 3. Live Process & Thread Table
        proc_card = make_card(spacing=8)
        proc_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        proc_title = make_section_label("Live Process & Thread Table")
        proc_title.set_hexpand(True)
        proc_title.set_valign(Gtk.Align.CENTER)
        self.proc_count_pill = make_status_pill("0 procs", "UNAVAILABLE")
        proc_hdr.append(proc_title)
        proc_hdr.append(self.proc_count_pill)

        proc_src = Gtk.Label(label="/proc/[pid]/stat · /proc/[pid]/cmdline")
        proc_src.add_css_class("lsg-mono-muted")
        proc_src.set_xalign(0.0)

        self.search_entry = Gtk.SearchEntry()
        self.search_entry.add_css_class("lsg-search")
        self.search_entry.set_placeholder_text("Filter by comm, pid, or cmdline...")
        self.search_entry.connect("search-changed", lambda *_: self._on_search_changed())

        sort_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.sort_buttons: dict[str, Gtk.Button] = {}
        for mode, label in SORT_OPTIONS:
            btn = Gtk.Button(label=label)
            btn.add_css_class("lsg-filter-btn")
            if mode == self._sort_mode:
                btn.add_css_class("active")
            btn.connect("clicked", lambda _, m=mode: self._set_sort_mode(m))
            self.sort_buttons[mode] = btn
            sort_row.append(btn)

        proc_scroll = Gtk.ScrolledWindow()
        proc_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        proc_scroll.set_min_content_height(360)
        proc_scroll.set_vexpand(True)
        self.proc_list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        proc_scroll.set_child(self.proc_list_box)

        proc_card.append(proc_hdr)
        proc_card.append(proc_src)
        proc_card.append(self.search_entry)
        proc_card.append(sort_row)
        proc_card.append(proc_scroll)
        split.attach(proc_card, 0, 0, 1, 1)

        # 4. On-Demand Kernel Process Drawer
        drawer_card = make_card(spacing=8)
        drawer_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.drawer_title = make_section_label("On-Demand Kernel Process Drawer")
        self.drawer_title.set_hexpand(True)
        self.drawer_title.set_valign(Gtk.Align.CENTER)
        self.btn_inspect_refresh = Gtk.Button(label="Refresh")
        self.btn_inspect_refresh.add_css_class("lsg-btn")
        self.btn_inspect_refresh.set_sensitive(False)
        self.btn_inspect_refresh.connect("clicked", lambda *_: self._refresh_selected_pid())
        drawer_hdr.append(self.drawer_title)
        drawer_hdr.append(self.btn_inspect_refresh)

        self.drawer_status = Gtk.Label(label="Click any process row to inspect /proc/<pid> internals.")
        self.drawer_status.add_css_class("lsg-mono-muted")
        self.drawer_status.set_xalign(0.0)
        self.drawer_status.set_wrap(True)

        drawer_scroll = Gtk.ScrolledWindow()
        drawer_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        drawer_scroll.set_min_content_height(390)
        drawer_scroll.set_vexpand(True)
        drawer_body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)

        # Identity Section
        sec_id, self.id_src_lbl = self._make_drawer_section("Identity", "/proc/<pid>/stat · cmdline · exe · cgroup")
        self.id_rows = {
            "pid": TelemetryRow("PID / PPID / UID"),
            "comm": TelemetryRow("Comm"),
            "exe": TelemetryRow("Executable"),
            "cmdline": TelemetryRow("Cmdline"),
            "cgroup": TelemetryRow("CGroup"),
        }
        for r in self.id_rows.values():
            sec_id.append(r)

        # Scheduler Section
        sec_sch, self.sch_src_lbl = self._make_drawer_section("Scheduler", "/proc/<pid>/stat · status · wchan")
        self.sch_rows = {
            "state": TelemetryRow("State / Wchan"),
            "cpu": TelemetryRow("Last CPU / Threads / Nice"),
            "ctxt": TelemetryRow("Vol / Nonvol Ctxt"),
        }
        for r in self.sch_rows.values():
            sec_sch.append(r)

        # Memory Section
        sec_mem, self.mem_src_lbl = self._make_drawer_section("Memory", "/proc/<pid>/smaps_rollup")
        self.mem_rows = {
            "rss_pss": TelemetryRow("RSS / PSS"),
            "swap_vsize": TelemetryRow("Swap / VSize"),
        }
        for r in self.mem_rows.values():
            sec_mem.append(r)

        # I/O Section
        sec_io, self.io_src_lbl = self._make_drawer_section("I/O", "/proc/<pid>/io")
        self.io_rows = {
            "chars": TelemetryRow("rchar / wchar"),
            "bytes": TelemetryRow("read_bytes / write_bytes"),
        }
        for r in self.io_rows.values():
            sec_io.append(r)

        # Open FDs Section
        sec_fds, self.fds_src_lbl = self._make_drawer_section("Open FDs", "/proc/<pid>/fd/*")
        self.fds_summary_lbl = Gtk.Label(label="Count: —")
        self.fds_summary_lbl.add_css_class("lsg-mono-muted")
        self.fds_summary_lbl.set_xalign(0.0)
        fds_scroll = Gtk.ScrolledWindow()
        fds_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        fds_scroll.set_min_content_height(105)
        self.fds_list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        fds_scroll.set_child(self.fds_list_box)
        sec_fds.append(self.fds_summary_lbl)
        sec_fds.append(fds_scroll)

        # Threads Section
        sec_th, self.threads_src_lbl = self._make_drawer_section("Threads", "/proc/<pid>/task/*/stat")
        self.threads_summary_lbl = Gtk.Label(label="Threads: —")
        self.threads_summary_lbl.add_css_class("lsg-mono-muted")
        self.threads_summary_lbl.set_xalign(0.0)
        th_scroll = Gtk.ScrolledWindow()
        th_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        th_scroll.set_min_content_height(105)
        self.threads_list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        th_scroll.set_child(self.threads_list_box)
        sec_th.append(self.threads_summary_lbl)
        sec_th.append(th_scroll)

        for sec in (sec_id, sec_sch, sec_mem, sec_io, sec_fds, sec_th):
            drawer_body.append(sec)
        drawer_scroll.set_child(drawer_body)

        drawer_card.append(drawer_hdr)
        drawer_card.append(self.drawer_status)
        drawer_card.append(drawer_scroll)
        split.attach(drawer_card, 1, 0, 1, 1)

        self.root.append(split)

    @staticmethod
    def _make_drawer_section(title: str, source_path: str) -> tuple[Gtk.Box, Gtk.Label]:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.add_css_class("lsg-drawer-section")
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        tl = make_section_label(title)
        tl.set_valign(Gtk.Align.CENTER)
        src = Gtk.Label(label=source_path)
        src.add_css_class("lsg-mono-muted")
        src.set_xalign(1.0)
        src.set_hexpand(True)
        src.set_ellipsize(Pango.EllipsizeMode.START)
        hdr.append(tl)
        hdr.append(src)
        box.append(hdr)
        return box, src

    def update(self, data: dict[str, Any]) -> None:
        deep = data.get("deep")
        daemon_up = bool(data.get("daemon_up", False))
        tier = data.get("tier")
        scopes = data.get("scopes") or []

        if not daemon_up:
            update_status_pill(self.tier_pill, "Daemon Offline", "WARN")
        elif isinstance(deep, dict):
            eff_tier = deep.get("tier", tier or 0)
            eff_scopes = deep.get("scopes", scopes)
            scope_txt = ", ".join(eff_scopes) if eff_scopes else "none"
            update_status_pill(self.tier_pill, f"Tier {eff_tier} · {scope_txt}", "OK")
        else:
            update_status_pill(self.tier_pill, f"Tier {tier or 0}", "UNAVAILABLE")

        self._update_scheduler_section(deep)
        self._update_gpu_wake_section(data)
        self._processes = list((deep.get("processes") or []) if isinstance(deep, dict) else [])
        self._render_process_table()

    def _update_scheduler_section(self, deep: dict[str, Any] | None) -> None:
        sched = deep.get("scheduler") if isinstance(deep, dict) else None
        cpus = (deep.get("cpus") or []) if isinstance(deep, dict) else []
        runnable_top = (deep.get("runnable_top") or []) if isinstance(deep, dict) else []

        if isinstance(sched, dict):
            pr = sched.get("procs_running")
            ctxt = sched.get("ctxt_per_sec")
            self.lbl_procs_running.set_text(f"procs_running: {pr if pr is not None else '—'}")
            self.lbl_ctxt_sec.set_text(f"ctxt/s: {ctxt:.1f}" if isinstance(ctxt, (int, float)) else "ctxt/s: —")
        else:
            self.lbl_procs_running.set_text("procs_running: —")
            self.lbl_ctxt_sec.set_text("ctxt/s: —")

        if cpus:
            total_run = sum(int(c.get("runnable_threads") or 0) for c in cpus)
            self.lbl_runnable_count.set_text(f"runnable threads: {total_run}")
        else:
            self.lbl_runnable_count.set_text("runnable threads: —")

        cpu_ids = [int(c["cpu_id"]) for c in cpus] if cpus else list(range(16))
        sig = tuple(cpu_ids)
        if sig != self._runq_sig:
            clear_box(self.runq_box)
            self._runq_widgets.clear()
            grid = Gtk.Grid(column_spacing=6, row_spacing=6)
            grid.set_column_homogeneous(True)
            cols = 8
            for idx, cpu_id in enumerate(cpu_ids):
                cell = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
                cell.add_css_class("lsg-runq-cell")
                cell.set_tooltip_text(f"/proc/[pid]/task/[tid]/stat on cpu{cpu_id}")
                name_lbl = Gtk.Label(label=f"cpu{cpu_id}")
                name_lbl.add_css_class("lsg-mono-muted")
                name_lbl.set_hexpand(True)
                name_lbl.set_xalign(0.0)
                cnt_lbl = Gtk.Label(label="0")
                cnt_lbl.add_css_class("lsg-mono")
                cnt_lbl.set_xalign(1.0)
                cell.append(name_lbl)
                cell.append(cnt_lbl)
                grid.attach(cell, idx % cols, idx // cols, 1, 1)
                self._runq_widgets[cpu_id] = (cell, cnt_lbl)
            self.runq_box.append(grid)
            self._runq_sig = sig

        by_cpu = {int(c["cpu_id"]): int(c.get("runnable_threads") or 0) for c in cpus}
        for cpu_id, (cell, cnt_lbl) in self._runq_widgets.items():
            cnt = by_cpu.get(cpu_id, 0)
            cnt_lbl.set_text(str(cnt) if cpus else "—")
            cell.remove_css_class("lsg-runq-busy")
            cell.remove_css_class("lsg-runq-contended")
            if cnt > 1:
                cell.add_css_class("lsg-runq-contended")
            elif cnt == 1:
                cell.add_css_class("lsg-runq-busy")

        if runnable_top:
            top_txt = " · ".join(
                f"{t.get('comm', '?')}({t.get('tid', '?')})@cpu{t.get('cpu_id', '?')}"
                for t in runnable_top[:6]
            )
            self.lbl_runnable_top.set_text(f"Runnable: {top_txt}")
        elif isinstance(deep, dict) and "runnable_top" in deep:
            self.lbl_runnable_top.set_text("No user-space runnable threads sampled in current window.")
        else:
            self.lbl_runnable_top.set_text("Waiting for Tier 2 tasks telemetry...")

    def _update_gpu_wake_section(self, data: dict[str, Any]) -> None:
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

        sig = tuple(
            (
                ev.get("id"),
                ev.get("ts"),
                sleep_dur_by_start.get(str((ev.get("data") or {}).get("started_at", ""))),
            )
            for ev in wake_events[:5]
        )
        if sig == self._wake_sig:
            return
        self._wake_sig = sig

        clear_box(self.wake_box)
        if not wake_events:
            update_status_pill(self.wake_pill, "D3cold Calm", "OK")
            lbl = Gtk.Label(label="dGPU has stayed in D3cold — no recent D3cold → active wake events.")
            lbl.add_css_class("lsg-muted")
            lbl.set_xalign(0.0)
            self.wake_box.append(lbl)
            return

        update_status_pill(self.wake_pill, f"{len(wake_events)} wake(s)", "WARN")
        for ev in wake_events[:5]:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            row.add_css_class("lsg-wake-row")

            ts_lbl = Gtk.Label(label=format_local_time(str(ev.get("ts", ""))))
            ts_lbl.add_css_class("lsg-mono-muted")
            ts_lbl.set_xalign(0.0)

            ev_data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
            started_at = str(ev_data.get("started_at", ""))
            dur = sleep_dur_by_start.get(started_at)
            dur_txt = f"{dur}s" if isinstance(dur, (int, float)) else "active / open"
            dur_pill = make_status_pill(dur_txt, "OK" if isinstance(dur, (int, float)) else "WARN")

            culprits = ev_data.get("culprits") if isinstance(ev_data.get("culprits"), list) else []
            if culprits:
                parts = []
                for c in culprits[:3]:
                    comm = c.get("comm") or c.get("name") or "unknown"
                    pid = c.get("pid", "?")
                    cmd = c.get("cmdline") or ""
                    part = f"{comm} (PID {pid})"
                    if cmd:
                        part += f" — {cmd}"
                    parts.append(part)
                culprit_txt = " | ".join(parts)
            else:
                culprit_txt = str(ev.get("message") or "No culprit fd/process captured")

            culprit_lbl = Gtk.Label(label=culprit_txt)
            culprit_lbl.add_css_class("lsg-mono")
            culprit_lbl.set_xalign(0.0)
            culprit_lbl.set_hexpand(True)
            culprit_lbl.set_ellipsize(Pango.EllipsizeMode.END)

            row.append(ts_lbl)
            row.append(dur_pill)
            row.append(culprit_lbl)
            self.wake_box.append(row)

    def _on_search_changed(self) -> None:
        self._search_query = self.search_entry.get_text() or ""
        self._render_process_table()

    def _set_sort_mode(self, mode: str) -> None:
        self._sort_mode = mode
        for key, btn in self.sort_buttons.items():
            if key == mode:
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")
        self._render_process_table()

    def _render_process_table(self) -> None:
        rows = filter_and_sort_processes(self._processes, self._search_query, self._sort_mode)
        update_status_pill(self.proc_count_pill, f"{len(rows)} procs", "OK" if rows else "UNAVAILABLE")
        sig = (
            self._selected_pid,
            tuple(
                (p.get("pid"), p.get("state"), p.get("threads"), p.get("rss_kib"), p.get("cpu_id"), p.get("comm"))
                for p in rows
            ),
        )
        if sig == self._proc_sig:
            return
        self._proc_sig = sig

        clear_box(self.proc_list_box)
        self._proc_buttons.clear()
        if not rows:
            empty_msg = (
                "No processes match current filter."
                if self._processes
                else "Waiting for Tier 2 tasks process snapshot..."
            )
            lbl = Gtk.Label(label=empty_msg)
            lbl.add_css_class("lsg-muted")
            lbl.set_xalign(0.0)
            self.proc_list_box.append(lbl)
            return

        for proc in rows:
            pid = int(proc["pid"])
            state = str(proc.get("state") or "?")
            comm = str(proc.get("comm") or "?")
            threads = int(proc.get("threads") or 1)
            rss_txt = _fmt_kib(proc.get("rss_kib"))
            cpu_id = proc.get("cpu_id")
            cmdline = str(proc.get("cmdline") or "")

            btn = Gtk.Button()
            btn.add_css_class("lsg-proc-row")
            if self._selected_pid == pid:
                btn.add_css_class("active")

            outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)

            pid_lbl = Gtk.Label(label=str(pid))
            pid_lbl.add_css_class("lsg-mono-muted")
            pid_lbl.set_width_chars(7)
            pid_lbl.set_xalign(0.0)

            st_pill = make_status_pill(state, "OK" if state == "R" else ("CRIT" if state == "Z" else "UNAVAILABLE"))

            comm_lbl = Gtk.Label(label=comm)
            comm_lbl.add_css_class("lsg-mono")
            comm_lbl.set_xalign(0.0)
            comm_lbl.set_hexpand(True)
            comm_lbl.set_ellipsize(Pango.EllipsizeMode.END)

            th_lbl = Gtk.Label(label=f"{threads}T")
            th_lbl.add_css_class("lsg-mono-muted")

            rss_lbl = Gtk.Label(label=rss_txt)
            rss_lbl.add_css_class("lsg-mono")

            cpu_lbl = Gtk.Label(label=f"c{cpu_id}" if cpu_id is not None else "c—")
            cpu_lbl.add_css_class("lsg-mono-muted")

            top.append(pid_lbl)
            top.append(st_pill)
            top.append(comm_lbl)
            top.append(th_lbl)
            top.append(rss_lbl)
            top.append(cpu_lbl)
            outer.append(top)

            if cmdline:
                cmd_lbl = Gtk.Label(label=cmdline)
                cmd_lbl.add_css_class("lsg-mono-muted")
                cmd_lbl.set_xalign(0.0)
                cmd_lbl.set_ellipsize(Pango.EllipsizeMode.END)
                outer.append(cmd_lbl)

            btn.set_child(outer)
            btn.connect("clicked", lambda _, target_pid=pid: self.select_pid(target_pid))
            self._proc_buttons[pid] = btn
            self.proc_list_box.append(btn)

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
        self.drawer_title.set_text(f"ON-DEMAND KERNEL DRAWER · PID {pid}")
        self.drawer_status.set_text(f"Inspecting /proc/{pid}...")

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
            self.render_inspect_payload({"ok": False, "pid": pid, "error": "Daemon offline or unreachable"})
        else:
            self.render_inspect_payload(resp)
        return False

    def render_inspect_payload(self, resp: dict[str, Any]) -> None:
        """Render an inspect_pid response (including exited PIDs or permission-restricted fields)."""
        pid = resp.get("pid", self._selected_pid or "?")
        if not resp.get("ok"):
            err = str(resp.get("error") or "process unavailable")
            self.drawer_title.set_text(f"ON-DEMAND KERNEL DRAWER · PID {pid}")
            self.drawer_status.set_text(f"PID {pid}: {err}")
            for group in (self.id_rows, self.sch_rows, self.mem_rows, self.io_rows):
                for row in group.values():
                    row.update("—", "UNAVAILABLE")
            self.fds_summary_lbl.set_text("Count: —")
            clear_box(self.fds_list_box)
            self.threads_summary_lbl.set_text("Threads: —")
            clear_box(self.threads_list_box)
            return

        ident = resp.get("identity") or {}
        sched = resp.get("scheduler") or {}
        mem = resp.get("memory") or {}
        io_data = resp.get("io") or {}
        fds = resp.get("fds") or {}
        threads = resp.get("threads") or []

        comm = _fmt_val(ident.get("comm"))
        self.drawer_title.set_text(f"ON-DEMAND KERNEL DRAWER · PID {pid} ({comm})")
        self.drawer_status.set_text(f"Live kernel snapshot from {resp.get('source', f'/proc/{pid}')}")

        # Identity
        self.id_src_lbl.set_text(f"{ident.get('source', f'/proc/{pid}/stat')} · cmdline · exe · cgroup")
        self.id_rows["pid"].update(
            f"{_fmt_val(ident.get('pid'))} / {_fmt_val(ident.get('ppid'))} / {_fmt_val(ident.get('uid'))}",
            "OK",
        )
        self.id_rows["comm"].update(comm, "OK")
        exe_val = ident.get("exe")
        if exe_val:
            self.id_rows["exe"].update(str(exe_val), "OK")
        else:
            self.id_rows["exe"].update(_fmt_val(ident.get("exe_reason")), "WARN" if ident.get("exe_reason") else "UNAVAILABLE")
        self.id_rows["cmdline"].update(_fmt_val(ident.get("cmdline")), "OK" if ident.get("cmdline") else "UNAVAILABLE")
        self.id_rows["cgroup"].update(_fmt_val(ident.get("cgroup")), "OK" if ident.get("cgroup") else "UNAVAILABLE")

        # Scheduler
        self.sch_src_lbl.set_text(str(sched.get("source") or f"/proc/{pid}/stat"))
        st_code = _fmt_val(sched.get("state"))
        wchan = _fmt_val(sched.get("wchan"))
        self.sch_rows["state"].update(f"{st_code} · {wchan}", "OK" if sched.get("state") else "UNAVAILABLE")
        self.sch_rows["cpu"].update(
            f"cpu{_fmt_val(sched.get('last_cpu'))} · {_fmt_val(sched.get('num_threads'))}T · nice {_fmt_val(sched.get('nice'))}",
            "OK",
        )
        self.sch_rows["ctxt"].update(
            f"{_fmt_val(sched.get('voluntary_ctxt_switches'))} / {_fmt_val(sched.get('nonvoluntary_ctxt_switches'))}",
            "OK" if sched.get("voluntary_ctxt_switches") is not None else "UNAVAILABLE",
        )

        # Memory
        mem_src = str(mem.get("source") or f"/proc/{pid}/smaps_rollup")
        if mem.get("reason"):
            mem_src = f"{mem_src} ({mem['reason']})"
        self.mem_src_lbl.set_text(mem_src)
        self.mem_rows["rss_pss"].update(
            f"{_fmt_kib(mem.get('rss_kib'))} / {_fmt_kib(mem.get('pss_kib'))}",
            "OK" if mem.get("rss_kib") is not None else "UNAVAILABLE",
        )
        self.mem_rows["swap_vsize"].update(
            f"{_fmt_kib(mem.get('swap_kib'))} / {_fmt_kib(mem.get('vsize_kib'))}",
            "OK" if mem.get("vsize_kib") is not None else "UNAVAILABLE",
        )

        # I/O
        io_src = str(io_data.get("source") or f"/proc/{pid}/io")
        if io_data.get("reason"):
            io_src = f"{io_src} ({io_data['reason']})"
        self.io_src_lbl.set_text(io_src)
        io_ok = io_data.get("rchar") is not None or io_data.get("read_bytes") is not None
        io_st = "OK" if io_ok else ("WARN" if io_data.get("reason") else "UNAVAILABLE")
        self.io_rows["chars"].update(
            f"{_fmt_bytes(io_data.get('rchar'))} / {_fmt_bytes(io_data.get('wchar'))}",
            io_st,
        )
        self.io_rows["bytes"].update(
            f"{_fmt_bytes(io_data.get('read_bytes'))} / {_fmt_bytes(io_data.get('write_bytes'))}",
            io_st,
        )

        # Open FDs
        self.fds_src_lbl.set_text(str(fds.get("source") or f"/proc/{pid}/fd"))
        clear_box(self.fds_list_box)
        fd_count = fds.get("count")
        fd_reason = fds.get("reason")
        if fd_reason and fd_count is None:
            self.fds_summary_lbl.set_text(f"Count: — ({fd_reason})")
        else:
            sample = fds.get("sample") or []
            suffix = f" (showing {len(sample)})" if isinstance(fd_count, int) and fd_count > len(sample) else ""
            self.fds_summary_lbl.set_text(f"Count: {_fmt_val(fd_count)}{suffix}")
            for entry in sample:
                lbl = Gtk.Label(label=f"fd {entry.get('fd', '?')} -> {entry.get('target', '?')}")
                lbl.add_css_class("lsg-mono-muted")
                lbl.set_xalign(0.0)
                lbl.set_ellipsize(Pango.EllipsizeMode.END)
                self.fds_list_box.append(lbl)
            if not sample:
                lbl = Gtk.Label(label="No open file descriptors visible.")
                lbl.add_css_class("lsg-muted")
                lbl.set_xalign(0.0)
                self.fds_list_box.append(lbl)

        # Threads
        self.threads_src_lbl.set_text(f"/proc/{pid}/task/*/stat")
        clear_box(self.threads_list_box)
        self.threads_summary_lbl.set_text(f"Threads: {len(threads)}")
        for th in threads[:64]:
            lbl = Gtk.Label(
                label=f"tid {th.get('tid', '?')} · {th.get('comm', '?')} · state {th.get('state', '?')} · cpu{th.get('cpu_id', '?')}"
            )
            lbl.add_css_class("lsg-mono-muted")
            lbl.set_xalign(0.0)
            lbl.set_ellipsize(Pango.EllipsizeMode.END)
            self.threads_list_box.append(lbl)
        if not threads:
            lbl = Gtk.Label(label="No thread entries visible.")
            lbl.add_css_class("lsg-muted")
            lbl.set_xalign(0.0)
            self.threads_list_box.append(lbl)
