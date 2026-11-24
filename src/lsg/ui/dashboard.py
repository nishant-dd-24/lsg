from __future__ import annotations

import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

import gi
gi.require_version("Gdk", "4.0")
gi.require_version("GLib", "2.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, GLib, Gtk

from lsg import __version__
from lsg.common.config import load_config
from lsg.common.paths import user_config_file, user_css_file
from lsg.protection.audit import run_protection_audit
from lsg.recovery.tracker import read_boot_id
from lsg.storage.db import Storage
from lsg.ui.client import query_daemon
from lsg.workloads.manager import (
    classify_gpu_process,
    signal_process,
    snapshot_workloads,
    unload_ollama_model,
)


def _clear_box(box: Gtk.Box) -> None:
    while (child := box.get_first_child()) is not None:
        box.remove(child)


def _card(hero: bool = False, spacing: int = 8) -> Gtk.Box:
    b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=spacing)
    b.add_css_class("lsg-hero" if hero else "lsg-card")
    return b


def _section(text: str) -> Gtk.Label:
    lbl = Gtk.Label(label=text.upper())
    lbl.add_css_class("lsg-section")
    lbl.set_xalign(0.0)
    lbl.set_margin_top(4)
    return lbl


def _pill(text: str, variant: str = "") -> Gtk.Label:
    lbl = Gtk.Label(label=text)
    lbl.add_css_class("lsg-pill")
    if variant:
        lbl.add_css_class(f"lsg-pill-{variant}")
    return lbl


def _bar(fraction: float, level: str = "crimson") -> Gtk.ProgressBar:
    pb = Gtk.ProgressBar()
    pb.set_fraction(min(max(fraction, 0.0), 1.0))
    if level in ("ok", "warn", "crit"):
        pb.add_css_class(f"lsg-bar-{level}")
    return pb


def _fmt_local_time(iso_ts: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_ts).astimezone()
        return dt.strftime("%H:%M:%S")
    except Exception:
        return str(iso_ts)[11:19]


def _fmt_uptime(secs: int | float | None) -> str:
    if not isinstance(secs, (int, float)):
        return "—"
    s = int(secs)
    d, rem = divmod(s, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d > 0:
        return f"{d}d {h}h {m}m"
    if h > 0:
        return f"{h}h {m}m"
    return f"{m}m"


def _val(readings: dict[str, Any], key: str) -> tuple[Any, str, str]:
    r = readings.get(key)
    if not r:
        return None, "UNAVAILABLE", ""
    return r.get("value"), r.get("status", "UNAVAILABLE"), r.get("unit", "")


def _level_for_temp(val: float | None, warn: float, crit: float) -> str:
    if val is None:
        return ""
    if val >= crit:
        return "crit"
    if val >= warn:
        return "warn"
    return "ok"


def _kv_row(label: str, value: str, pill_variant: str = "") -> Gtk.Box:
    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    l = Gtk.Label(label=label)
    l.add_css_class("lsg-muted")
    l.set_xalign(0.0)
    l.set_hexpand(True)
    row.append(l)
    if pill_variant:
        row.append(_pill(value, pill_variant))
    else:
        v = Gtk.Label(label=value)
        v.add_css_class("lsg-mono")
        row.append(v)
    return row


class LsgDashboardApp(Gtk.Application):
    def __init__(self) -> None:
        super().__init__(application_id="dev.nishant.LSG")
        self.win: Gtk.ApplicationWindow | None = None
        self.cfg = load_config()
        self.pages: dict[str, Gtk.Box] = {}
        self.status_bar: Gtk.Label | None = None
        self.btn_pause: Gtk.Button | None = None
        self._busy = False
        self._timer_id: int | None = None

    def do_activate(self) -> None:
        if self.win:
            self.win.present()
            self.trigger_refresh()
            return

        css_path = user_css_file()
        display = Gdk.Display.get_default()
        if css_path.is_file() and display is not None:
            provider = Gtk.CssProvider()
            provider.load_from_path(str(css_path))
            Gtk.StyleContext.add_provider_for_display(
                display, provider, Gtk.STYLE_PROVIDER_PRIORITY_USER
            )

        self.win = Gtk.ApplicationWindow(application=self, title=f"Linux System Guard · v{__version__}")
        self.win.add_css_class("lsg-window")
        self.win.set_default_size(1060, 680)

        header = Gtk.HeaderBar()
        btn_ref = Gtk.Button(label="Refresh")
        btn_ref.add_css_class("lsg-btn")
        btn_ref.connect("clicked", lambda *_: self.trigger_refresh())
        header.pack_start(btn_ref)

        self.btn_pause = Gtk.Button(label="Pause")
        self.btn_pause.add_css_class("lsg-btn")
        self.btn_pause.connect("clicked", self.on_toggle_pause)
        header.pack_end(self.btn_pause)
        self.win.set_titlebar(header)

        outer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        stack = Gtk.Stack()
        stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        stack.set_hexpand(True)
        stack.set_vexpand(True)

        sidebar = Gtk.StackSidebar()
        sidebar.set_stack(stack)
        outer.append(sidebar)

        sections = [
            ("overview", "Overview"),
            ("hardware", "Hardware"),
            ("protection", "Protection"),
            ("workloads", "Workloads"),
            ("recovery", "Recovery"),
            ("events", "Event History"),
            ("settings", "Settings"),
        ]
        for key, title in sections:
            scroll = Gtk.ScrolledWindow()
            scroll.set_hexpand(True)
            scroll.set_vexpand(True)
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
            box.set_margin_top(20)
            box.set_margin_bottom(24)
            box.set_margin_start(24)
            box.set_margin_end(24)
            scroll.set_child(box)
            stack.add_titled(scroll, key, title)
            self.pages[key] = box

        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        right.set_hexpand(True)
        right.append(stack)

        sb_wrap = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        sb_wrap.add_css_class("lsg-statusbar")
        self.status_bar = Gtk.Label(label="Connecting to LSG daemon...")
        self.status_bar.add_css_class("lsg-muted")
        self.status_bar.set_xalign(0.0)
        sb_wrap.append(self.status_bar)
        right.append(sb_wrap)

        outer.append(right)
        self.win.set_child(outer)
        self.win.present()

        self.trigger_refresh()
        self._timer_id = GLib.timeout_add_seconds(3, self._periodic)

    def _periodic(self) -> bool:
        if self.win and self.win.get_visible():
            self.trigger_refresh()
            return True
        self._timer_id = None
        return False

    def on_toggle_pause(self, *_: Any) -> None:
        def task() -> tuple[bool, str]:
            live = query_daemon("status")
            if not live:
                return False, "Daemon offline."
            cmd = "resume" if live.get("paused") else "pause"
            query_daemon(cmd)
            return True, f"Monitoring {'resumed' if cmd == 'resume' else 'paused'}."
        self._run_action(task, "Updating daemon state...")

    def _run_action(self, fn, label: str) -> None:
        if self.status_bar:
            self.status_bar.set_text(label)
        def worker():
            try:
                _, msg = fn()
            except Exception as exc:
                msg = f"Action failed: {exc}"
            GLib.idle_add(self._after_action, msg)
        threading.Thread(target=worker, daemon=True).start()

    def _after_action(self, msg: str) -> bool:
        if self.status_bar:
            self.status_bar.set_text(msg)
        self.trigger_refresh()
        return False

    def trigger_refresh(self) -> None:
        if self._busy:
            return
        self._busy = True
        def worker():
            try:
                live = query_daemon("status")
                if live:
                    daemon_up = True
                    paused = bool(live.get("paused", False))
                    readings = live.get("readings", {})
                    ev_resp = query_daemon("events", {"limit": 40}) or {}
                    events = ev_resp.get("events", [])
                    with Storage() as st:
                        recovery = st.get_state("last_recovery_report")
                else:
                    daemon_up = False
                    paused = False
                    with Storage() as st:
                        readings = st.latest_readings()
                        events = st.recent_events(limit=40)
                        recovery = st.get_state("last_recovery_report")
                audit = run_protection_audit()
                workloads = snapshot_workloads()
                data = {
                    "daemon_up": daemon_up,
                    "paused": paused,
                    "readings": readings,
                    "events": events,
                    "recovery": recovery,
                    "audit": audit,
                    "workloads": workloads,
                }
            except Exception as exc:
                data = {"error": str(exc)}
            GLib.idle_add(self._render_all, data)
        threading.Thread(target=worker, daemon=True).start()

    def _render_all(self, data: dict[str, Any]) -> bool:
        self._busy = False
        if "error" in data:
            if self.status_bar:
                self.status_bar.set_text(f"Refresh error: {data['error']}")
            return False

        readings = data["readings"]
        daemon_up = data["daemon_up"]
        paused = data["paused"]

        if self.btn_pause:
            self.btn_pause.set_label("Resume" if paused else "Pause")
            self.btn_pause.set_sensitive(daemon_up)

        if self.status_bar:
            mode = "PAUSED" if paused else ("LIVE" if daemon_up else "DAEMON OFFLINE (cached)")
            self.status_bar.set_text(f"LSG v{__version__} · {mode} · Updated {datetime.now().strftime('%H:%M:%S')}")

        self._render_overview(data)
        self._render_hardware(readings)
        self._render_protection(data["audit"], readings)
        self._render_workloads(data["workloads"], readings)
        self._render_recovery(data["recovery"])
        self._render_events(data["events"])
        self._render_settings()
        return False

    def _render_overview(self, data: dict[str, Any]) -> None:
        box = self.pages["overview"]
        _clear_box(box)
        readings = data["readings"]
        audit = data["audit"]

        # Hero banner
        hero = _card(hero=True, spacing=8)
        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        state_txt = "Monitoring Paused" if data["paused"] else ("System Healthy" if data["daemon_up"] else "Daemon Offline")
        title = Gtk.Label(label=state_txt)
        title.add_css_class("lsg-title")
        title.set_xalign(0.0)
        title.set_hexpand(True)
        top.append(title)
        top.append(_pill("OBSERVE-ONLY" if self.cfg["protection"]["observe_only"] else "ACTIVE", "crimson"))
        top.append(_pill("REISUB 244" if audit["sysrq"].get("reisub_ready") else f"SYSRQ {audit['sysrq'].get('value')}", "ok" if audit["sysrq"].get("reisub_ready") else "warn"))
        ntfs_mode = audit["ntfs_shared"].get("mode", "unmounted")
        top.append(_pill(f"/mnt/shared {ntfs_mode}", "ok" if ntfs_mode == "rw" else "warn"))
        hero.append(top)

        up_v, _, _ = _val(readings, "system.uptime_sec")
        load_v, _, _ = _val(readings, "system.load_1m")
        sub = Gtk.Label(label=f"Dell G15 5530 · Uptime {_fmt_uptime(up_v)} · 1m Load {load_v if load_v is not None else '—'} · Writeback {audit['writeback'].get('dirty_expire_sec')}s/{audit['writeback'].get('dirty_writeback_sec')}s")
        sub.add_css_class("lsg-muted")
        sub.set_xalign(0.0)
        hero.append(sub)
        box.append(hero)

        # 4-card live metric grid with progress bars
        box.append(_section("Live Telemetry"))
        grid = Gtk.Grid(column_spacing=14, row_spacing=14)
        grid.set_column_homogeneous(True)

        cpu_t, _, _ = _val(readings, "cpu.temp_c")
        cpu_u, _, _ = _val(readings, "cpu.util_pct")
        gpu_t, gpu_st, _ = _val(readings, "gpu.temp_c")
        gpu_vu, _, _ = _val(readings, "gpu.vram_used_mib")
        gpu_vt, _, _ = _val(readings, "gpu.vram_total_mib")
        gpu_vp, _, _ = _val(readings, "gpu.vram_pct")
        mem_p, _, _ = _val(readings, "memory.used_pct")
        mem_u, _, _ = _val(readings, "memory.used_gib")
        mem_t, _, _ = _val(readings, "memory.total_gib")
        nvme_t, _, _ = _val(readings, "nvme.temp_c")
        root_fs, _, _ = _val(readings, "fs.root.state")

        cpu_lvl = _level_for_temp(cpu_t, self.cfg["thresholds"]["cpu"]["warn_temp_c"], self.cfg["thresholds"]["cpu"]["crit_temp_c"])
        gpu_lvl = "ok" if gpu_st == "SUSPENDED" else _level_for_temp(gpu_t, self.cfg["thresholds"]["gpu"]["warn_temp_c"], self.cfg["thresholds"]["gpu"]["crit_temp_c"])
        mem_lvl = "crit" if (mem_p or 0) >= 94 else ("warn" if (mem_p or 0) >= 85 else "crimson")

        tiles = [
            (
                "Processor (i5-13450HX)",
                f"{cpu_t:.0f}°C" if isinstance(cpu_t, (int, float)) else "—",
                f"Util {cpu_u}%" if cpu_u is not None else "—",
                (cpu_t / 100.0) if isinstance(cpu_t, (int, float)) else 0.0,
                cpu_lvl,
                f"Utilization {cpu_u}% · Load {load_v}",
            ),
            (
                "NVIDIA RTX 3050 6GB",
                "Sleeping" if gpu_st == "SUSPENDED" else (f"{gpu_t}°C" if gpu_t is not None else "—"),
                "D3cold" if gpu_st == "SUSPENDED" else (f"{gpu_vp}% VRAM" if gpu_vp is not None else "—"),
                0.0 if gpu_st == "SUSPENDED" else ((gpu_vp or 0) / 100.0),
                gpu_lvl,
                "Runtime-suspended (0W wake)" if gpu_st == "SUSPENDED" else f"VRAM {gpu_vu} / {gpu_vt} MiB",
            ),
            (
                "System Memory",
                f"{mem_p}%" if mem_p is not None else "—",
                f"{mem_u} / {mem_t} GiB" if mem_u is not None else "—",
                (mem_p or 0) / 100.0,
                mem_lvl,
                f"{mem_u} GiB used of {mem_t} GiB",
            ),
            (
                "NVMe Storage",
                f"{nvme_t:.0f}°C" if isinstance(nvme_t, (int, float)) else "—",
                f"{root_fs.get('used_pct')}% root" if isinstance(root_fs, dict) else "—",
                (root_fs.get("used_pct", 0) / 100.0) if isinstance(root_fs, dict) else 0.0,
                "ok",
                f"Root {root_fs.get('free_gib')} GiB free" if isinstance(root_fs, dict) else "—",
            ),
        ]
        for idx, (label, big, badge_txt, frac, lvl, foot) in enumerate(tiles):
            c = _card(spacing=8)
            h = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            tl = Gtk.Label(label=label)
            tl.add_css_class("lsg-card-label")
            tl.set_xalign(0.0)
            tl.set_hexpand(True)
            h.append(tl)
            h.append(_pill(badge_txt, lvl if lvl in ("ok", "warn", "crit") else ""))
            c.append(h)

            bv = Gtk.Label(label=big)
            bv.add_css_class("lsg-big")
            bv.set_xalign(0.0)
            c.append(bv)
            c.append(_bar(frac, lvl))

            fl = Gtk.Label(label=foot)
            fl.add_css_class("lsg-muted")
            fl.set_xalign(0.0)
            c.append(fl)
            grid.attach(c, idx % 2, idx // 2, 1, 1)
        box.append(grid)

        # Quick Services Strip right on Overview
        svcs = (readings.get("services.summary") or {}).get("value") or {}
        if svcs:
            box.append(_section("Detected Dev Services"))
            sc = _card(spacing=8)
            flow = Gtk.FlowBox()
            flow.set_selection_mode(Gtk.SelectionMode.NONE)
            flow.set_column_spacing(8)
            flow.set_row_spacing(8)
            for name, st in sorted(svcs.items()):
                dot = "●" if st == "active" else "○"
                flow.append(_pill(f"{dot} {name}", "ok" if st == "active" else ""))
            sc.append(flow)
            box.append(sc)

    def _render_hardware(self, readings: dict[str, Any]) -> None:
        box = self.pages["hardware"]
        _clear_box(box)
        box.append(_section("Compute & Graphics"))

        grid = Gtk.Grid(column_spacing=14, row_spacing=14)
        grid.set_column_homogeneous(True)

        # Left card: CPU & Memory
        c_cpu = _card(spacing=10)
        h1 = Gtk.Label(label="CPU & Memory")
        h1.add_css_class("lsg-title")
        h1.set_xalign(0.0)
        c_cpu.append(h1)

        cpu_u, _, _ = _val(readings, "cpu.util_pct")
        cpu_t, _, _ = _val(readings, "cpu.temp_c")
        mem_p, _, _ = _val(readings, "memory.used_pct")
        mem_u, _, _ = _val(readings, "memory.used_gib")
        mem_t, _, _ = _val(readings, "memory.total_gib")
        swap_p, _, _ = _val(readings, "swap.used_pct")
        load1, _, _ = _val(readings, "system.load_1m")

        c_cpu.append(_kv_row("CPU Utilization", f"{cpu_u}%" if cpu_u is not None else "—"))
        c_cpu.append(_bar((cpu_u or 0) / 100.0, "crimson"))
        c_cpu.append(_kv_row("Package Temperature", f"{cpu_t}°C" if cpu_t is not None else "—"))
        c_cpu.append(_kv_row("RAM Usage", f"{mem_u} / {mem_t} GiB ({mem_p}%)" if mem_u is not None else "—"))
        c_cpu.append(_bar((mem_p or 0) / 100.0, "crimson"))
        c_cpu.append(_kv_row("Swap Usage", f"{swap_p}%" if swap_p is not None else "—"))
        c_cpu.append(_kv_row("1-Min Load Average", f"{load1}" if load1 is not None else "—"))
        grid.attach(c_cpu, 0, 0, 1, 1)

        # Right card: RTX 3050
        c_gpu = _card(spacing=10)
        h2 = Gtk.Label(label="NVIDIA RTX 3050 6GB")
        h2.add_css_class("lsg-title")
        h2.set_xalign(0.0)
        c_gpu.append(h2)

        gt, gst, _ = _val(readings, "gpu.temp_c")
        gu, _, _ = _val(readings, "gpu.util_pct")
        vu, _, _ = _val(readings, "gpu.vram_used_mib")
        vt, _, _ = _val(readings, "gpu.vram_total_mib")
        vp, _, _ = _val(readings, "gpu.vram_pct")
        pw, _, _ = _val(readings, "gpu.power_w")
        pl, _, _ = _val(readings, "gpu.power_limit_w")

        if gst == "SUSPENDED":
            c_gpu.append(_kv_row("State", "Runtime Suspended (D3cold)", "ok"))
        else:
            c_gpu.append(_kv_row("Temperature", f"{gt}°C" if gt is not None else "—"))
            c_gpu.append(_bar((gt or 0) / 100.0, _level_for_temp(gt, 80, 86)))
            c_gpu.append(_kv_row("VRAM", f"{vu} / {vt} MiB ({vp}%)" if vu is not None else "—"))
            c_gpu.append(_bar((vp or 0) / 100.0, "crimson"))
            c_gpu.append(_kv_row("GPU Utilization", f"{gu}%" if gu is not None else "—"))
            c_gpu.append(_kv_row("Power Draw / Limit", f"{pw if pw is not None else '—'}W / {pl if pl is not None else '—'}W"))
        grid.attach(c_gpu, 1, 0, 1, 1)
        box.append(grid)

        # Storage & Filesystems
        box.append(_section("Storage & Filesystems"))
        fgrid = Gtk.Grid(column_spacing=14, row_spacing=14)
        fgrid.set_column_homogeneous(True)
        col_i = 0
        for k, r in sorted(readings.items()):
            if k.startswith("fs.") and isinstance(r.get("value"), dict):
                v = r["value"]
                fc = _card(spacing=8)
                fh = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                mp = Gtk.Label(label=v.get("mountpoint", k))
                mp.add_css_class("lsg-title")
                mp.set_xalign(0.0)
                mp.set_hexpand(True)
                fh.append(mp)
                fh.append(_pill(v.get("fstype", "?")))
                fh.append(_pill(v.get("mode", "?"), "ok" if v.get("mode") == "rw" else "warn"))
                fc.append(fh)
                pct = v.get("used_pct", 0) or 0
                fc.append(_bar(pct / 100.0, "warn" if pct >= 85 else "crimson"))
                fc.append(_kv_row("Capacity", f"{pct}% used · {v.get('free_gib', '?')} GiB free"))
                fgrid.attach(fc, col_i % 2, col_i // 2, 1, 1)
                col_i += 1
        box.append(fgrid)

    def _render_protection(self, audit: dict[str, Any], readings: dict[str, Any]) -> None:
        box = self.pages["protection"]
        _clear_box(box)
        box.append(_section("Kernel & Filesystem Safeguards"))

        sr = audit["sysrq"]
        wb = audit["writeback"]
        ntfs = audit["ntfs_shared"]

        grid = Gtk.Grid(column_spacing=14, row_spacing=14)
        grid.set_column_homogeneous(True)

        # SysRq Card
        c_sr = _card(spacing=10)
        sh = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        sl = Gtk.Label(label="Magic SysRq")
        sl.add_css_class("lsg-title")
        sl.set_xalign(0.0)
        sl.set_hexpand(True)
        sh.append(sl)
        sh.append(_pill("REISUB Ready" if sr.get("reisub_ready") else "Partial", "ok" if sr.get("reisub_ready") else "warn"))
        c_sr.append(sh)
        c_sr.append(_kv_row("Runtime Value", str(sr.get("value"))))
        pills_row = Gtk.FlowBox()
        pills_row.set_selection_mode(Gtk.SelectionMode.NONE)
        pills_row.set_column_spacing(6)
        pills_row.set_row_spacing(6)
        for fl in sr.get("flags", []):
            pills_row.append(_pill(fl, "crimson"))
        c_sr.append(pills_row)
        src_l = Gtk.Label(label=f"Source: {sr.get('persistent_source')}")
        src_l.add_css_class("lsg-muted")
        src_l.set_xalign(0.0)
        src_l.set_wrap(True)
        c_sr.append(src_l)
        grid.attach(c_sr, 0, 0, 1, 1)

        # Writeback & NTFS Card
        c_io = _card(spacing=10)
        ih = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        il = Gtk.Label(label="Writeback & Shared NTFS")
        il.add_css_class("lsg-title")
        il.set_xalign(0.0)
        il.set_hexpand(True)
        ih.append(il)
        ih.append(_pill("Clean" if not ntfs.get("dirty_warning") else "Dirty Flag", "ok" if not ntfs.get("dirty_warning") else "crit"))
        c_io.append(ih)
        c_io.append(_kv_row("Dirty Page Expire", f"{wb.get('dirty_expire_sec')}s"))
        c_io.append(_kv_row("Flusher Wake Interval", f"{wb.get('dirty_writeback_sec')}s"))
        c_io.append(_kv_row("/mnt/shared Mount", f"{ntfs.get('fstype', '?')} ({ntfs.get('mode', 'unmounted')})", "ok" if ntfs.get("mode") == "rw" else "warn"))
        grid.attach(c_io, 1, 0, 1, 1)
        box.append(grid)

        box.append(_section("Detected Local Services"))
        scard = _card(spacing=8)
        svcs = (readings.get("services.summary") or {}).get("value") or {}
        for name, state in sorted(svcs.items()):
            scard.append(_kv_row(name, f"{'●' if state == 'active' else '○'} {state}", "ok" if state == "active" else ""))
        box.append(scard)

    def _render_workloads(self, workloads: dict[str, Any], readings: dict[str, Any]) -> None:
        box = self.pages["workloads"]
        _clear_box(box)

        box.append(_section("Loaded Local LLM Models (Ollama)"))
        models = workloads.get("ollama_models", [])
        if not models:
            c = _card()
            m = Gtk.Label(label="No Ollama models currently loaded in VRAM.")
            m.add_css_class("lsg-muted")
            m.set_xalign(0.0)
            c.append(m)
            box.append(c)
        else:
            for item in models:
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
                row.add_css_class("lsg-card")
                lbl = Gtk.Label(label=f"{item['name']}  ·  {item['vram_mib']} MiB VRAM")
                lbl.add_css_class("lsg-mono")
                lbl.set_xalign(0.0)
                lbl.set_hexpand(True)
                btn = Gtk.Button(label="Unload")
                btn.add_css_class("lsg-btn-danger")
                btn.connect("clicked", lambda _, mname=item["name"]: self._run_action(lambda: unload_ollama_model(mname), f"Unloading {mname}..."))
                row.append(lbl)
                row.append(_pill("LLM", "crimson"))
                row.append(btn)
                box.append(row)

        box.append(_section("Active GPU Processes (Compute + Graphics)"))
        procs = (readings.get("gpu.processes") or {}).get("value") or []
        if not procs:
            c = _card()
            e = Gtk.Label(label="No active GPU processes (or dGPU is sleeping).")
            e.add_css_class("lsg-muted")
            e.set_xalign(0.0)
            c.append(e)
            box.append(c)
        else:
            for p in procs:
                meta = classify_gpu_process(p["pid"], p["name"], p.get("type", "?"))
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
                row.add_css_class("lsg-card")
                lbl = Gtk.Label(label=f"{p['name']}   (PID {p['pid']})   ·   {p['mib']} MiB")
                lbl.add_css_class("lsg-mono")
                lbl.set_xalign(0.0)
                lbl.set_hexpand(True)
                row.append(lbl)
                row.append(_pill(meta["tag"], "crimson" if meta["tag"] == "LLM" else ""))
                if meta["protected"]:
                    row.append(_pill("Protected"))
                else:
                    b_stop = Gtk.Button(label="Stop")
                    b_stop.add_css_class("lsg-btn")
                    b_stop.connect("clicked", lambda _, pid=p["pid"]: self._run_action(lambda: signal_process(pid, False), f"Stopping PID {pid}..."))
                    b_kill = Gtk.Button(label="Kill")
                    b_kill.add_css_class("lsg-btn-danger")
                    b_kill.connect("clicked", lambda _, pid=p["pid"]: self._run_action(lambda: signal_process(pid, True), f"Killing PID {pid}..."))
                    row.append(b_stop)
                    row.append(b_kill)
                box.append(row)

        box.append(_section("Docker Containers"))
        dk = workloads.get("docker", {})
        dcard = _card(spacing=8)
        if not dk.get("available"):
            dl = Gtk.Label(label="Docker daemon inactive or unavailable.")
            dl.add_css_class("lsg-muted")
            dl.set_xalign(0.0)
            dcard.append(dl)
        elif not dk.get("containers"):
            dl = Gtk.Label(label="Docker active · 0 running containers.")
            dl.add_css_class("lsg-muted")
            dl.set_xalign(0.0)
            dcard.append(dl)
        else:
            for c in dk["containers"]:
                dcard.append(_kv_row(f"{c['name']} ({c['image']})", c["status"], "ok"))
        box.append(dcard)

    def _render_recovery(self, report: dict[str, Any] | None) -> None:
        box = self.pages["recovery"]
        _clear_box(box)
        box.append(_section("Session & Boot Recovery"))

        c = _card(hero=True, spacing=10)
        c.append(_kv_row("Current Boot ID", read_boot_id()))
        if report:
            c.append(_kv_row("Last Unclean Shutdown", f"{report.get('detected_at')} (boot {str(report.get('previous_boot_id'))[:8]})", "warn"))
        else:
            c.append(_kv_row("Shutdown History", "Clean — No unclean shutdown recorded", "ok"))
        box.append(c)

        box.append(_section("Emergency Kernel Reboot Reference (REISUB)"))
        rc = _card(spacing=8)
        info = Gtk.Label(label="If the display freezes while the kernel is still responsive: hold Alt + PrtSc (or Fn+PrtSc) and tap R · E · I · S · U · B slowly (wait 5–10s between E and I so services flush cleanly). For a dead screen, S · U · B alone flushes disks, remounts read-only, and reboots.")
        info.add_css_class("lsg-muted")
        info.set_wrap(True)
        info.set_xalign(0.0)
        rc.append(info)
        box.append(rc)

    def _render_events(self, events: list[dict[str, Any]]) -> None:
        box = self.pages["events"]
        _clear_box(box)

        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        hl = _section(f"Event History ({len(events)})")
        hl.set_hexpand(True)
        btn_exp = Gtk.Button(label="Export JSON")
        btn_exp.add_css_class("lsg-btn")
        btn_exp.connect("clicked", self._export_report)
        hdr.append(hl)
        hdr.append(btn_exp)
        box.append(hdr)

        card = _card(spacing=8)
        if not events:
            e = Gtk.Label(label="No events recorded yet.")
            e.add_css_class("lsg-muted")
            e.set_xalign(0.0)
            card.append(e)
        else:
            for ev in events[:25]:
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
                ts_lbl = Gtk.Label(label=_fmt_local_time(str(ev.get("ts", ""))))
                ts_lbl.add_css_class("lsg-muted")
                sev = str(ev.get("severity", "INFO")).upper()
                sev_var = "crit" if sev == "CRITICAL" else ("warn" if sev == "WARN" else ("ok" if sev == "NORMAL" else ""))
                cat_lbl = _pill(str(ev.get("category", "")))
                msg_lbl = Gtk.Label(label=str(ev.get("message", "")))
                msg_lbl.add_css_class("lsg-mono")
                msg_lbl.set_xalign(0.0)
                msg_lbl.set_hexpand(True)
                msg_lbl.set_wrap(True)
                row.append(ts_lbl)
                row.append(_pill(sev, sev_var))
                row.append(cat_lbl)
                row.append(msg_lbl)
                card.append(row)
        box.append(card)

    def _export_report(self, *_: Any) -> None:
        out = Path.home() / "lsg-diagnostic-report.json"
        def task() -> tuple[bool, str]:
            r = subprocess.run([sys.executable, "-m", "lsg.cli", "export", "--out", str(out)], capture_output=True, text=True, timeout=10)
            return (True, f"Exported diagnostic report to {out}") if r.returncode == 0 else (False, f"Export failed: {r.stderr.strip()}")
        self._run_action(task, "Exporting diagnostic report...")

    def _render_settings(self) -> None:
        box = self.pages["settings"]
        _clear_box(box)
        box.append(_section("Active Configuration"))

        c = _card(spacing=10)
        c.append(_kv_row("User Config Path", str(user_config_file())))
        c.append(_kv_row("Crimson Nocturne CSS", str(user_css_file())))
        c.append(_kv_row("Observe-Only Mode", "Enabled" if self.cfg["protection"]["observe_only"] else "Disabled", "crimson"))
        c.append(_kv_row("GPU Thresholds", f"Warn {self.cfg['thresholds']['gpu']['warn_temp_c']}°C / Crit {self.cfg['thresholds']['gpu']['crit_temp_c']}°C · VRAM {self.cfg['thresholds']['gpu']['warn_vram_pct']}% / {self.cfg['thresholds']['gpu']['crit_vram_pct']}%"))
        c.append(_kv_row("CPU Thresholds", f"Warn {self.cfg['thresholds']['cpu']['warn_temp_c']}°C / Crit {self.cfg['thresholds']['cpu']['crit_temp_c']}°C"))
        c.append(_kv_row("SQLite Retention", f"{self.cfg['storage']['raw_retention_hours']}h raw · {self.cfg['storage']['event_retention_days']}d events"))
        box.append(c)


def run_dashboard() -> int:
    if not Gtk.init_check():
        print("Cannot initialize GTK4 display.", file=sys.stderr)
        return 1
    app = LsgDashboardApp()
    return app.run(sys.argv[:1])
