from __future__ import annotations

import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gdk, GLib, Gtk

from lsg import __version__
from lsg.common.config import ConfigError, load_config
from lsg.common.logging import configure_logging
from lsg.common.paths import user_config_file, user_css_file
from lsg.common.runner import run_command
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


def _status_css_class(status: str) -> str:
    low = status.lower()
    if low == "error":
        return "lsg-status-crit"
    if low == "stale":
        return "lsg-status-warn"
    return f"lsg-status-{low}"


def _clear_box(box: Gtk.Box) -> None:
    while (child := box.get_first_child()) is not None:
        box.remove(child)


def _card() -> Gtk.Box:
    b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    b.add_css_class("lsg-card")
    return b


def _section_label(text: str) -> Gtk.Label:
    lbl = Gtk.Label(label=text.upper())
    lbl.add_css_class("lsg-section")
    lbl.set_xalign(0.0)
    return lbl


def _fmt_reading(readings: dict[str, Any], key: str, fallback: str = "—") -> tuple[str, str]:
    r = readings.get(key)
    if not r:
        return fallback, "UNAVAILABLE"
    st = r.get("status", "UNAVAILABLE")
    if st == "SUSPENDED":
        return "Sleeping", "SUSPENDED"
    if st != "OK" or r.get("value") is None:
        return st.title(), st
    unit = r.get("unit", "")
    return f"{r['value']}{unit}", "OK"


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

    def _ensure_timer(self) -> None:
        if self._timer_id is None:
            self._timer_id = GLib.timeout_add_seconds(3, self._periodic)

    def do_activate(self) -> None:
        if self.win:
            self.win.present()
            self._ensure_timer()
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
        self.win.set_default_size(920, 620)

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
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
            box.set_margin_top(16)
            box.set_margin_bottom(16)
            box.set_margin_start(18)
            box.set_margin_end(18)
            scroll.set_child(box)
            stack.add_titled(scroll, key, title)
            self.pages[key] = box

        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        right.set_hexpand(True)
        right.append(stack)

        self.status_bar = Gtk.Label(label="Connecting to LSG daemon...")
        self.status_bar.add_css_class("lsg-muted")
        self.status_bar.set_xalign(0.0)
        self.status_bar.set_margin_top(6)
        self.status_bar.set_margin_bottom(8)
        self.status_bar.set_margin_start(18)
        right.append(self.status_bar)

        outer.append(right)
        self.win.set_child(outer)
        self.win.present()

        self.trigger_refresh()
        self._ensure_timer()

    def _periodic(self) -> bool:
        if self.win and self.win.get_visible():
            self.trigger_refresh()
            return True
        self._timer_id = None
        return False

    def on_toggle_pause(self, *_: Any) -> None:
        def toggle() -> tuple[bool, str]:
            live = query_daemon("status")
            if not live:
                return False, "Daemon offline"
            cmd = "resume" if live.get("paused") else "pause"
            resp = query_daemon(cmd)
            if not resp or not resp.get("ok"):
                return False, f"Failed to {cmd} monitoring"
            return True, "Monitoring paused" if cmd == "pause" else "Monitoring resumed"

        self._run_action(toggle, "Updating daemon state...")

    def _run_action(self, fn, label: str) -> None:
        if self.status_bar:
            self.status_bar.set_text(label)
        def worker():
            try:
                _, msg = fn()
            except Exception as exc:
                msg = f"Action error: {exc}"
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
                data: dict[str, Any] = {
                    "daemon_up": daemon_up,
                    "paused": paused,
                    "readings": readings,
                    "events": events,
                    "recovery": recovery,
                    "audit": audit,
                    "workloads": workloads,
                }
                GLib.idle_add(self._render_all, data)
            except Exception as exc:
                GLib.idle_add(self._render_error, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _render_error(self, msg: str) -> bool:
        self._busy = False
        if self.status_bar:
            self.status_bar.set_text(f"Refresh error: {msg}")
        return False

    def _render_all(self, data: dict[str, Any]) -> bool:
        self._busy = False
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

        box.append(_section_label("System Health Overview"))
        banner = _card()
        state_txt = "Monitoring Paused" if data["paused"] else ("Healthy · Daemon Active" if data["daemon_up"] else "Daemon Not Running")
        lbl = Gtk.Label(label=state_txt)
        lbl.add_css_class("lsg-title")
        lbl.add_css_class("lsg-status-ok" if (data["daemon_up"] and not data["paused"]) else "lsg-status-warn")
        lbl.set_xalign(0.0)
        sub = Gtk.Label(label=f"Observe-only: {'Yes' if self.cfg['protection']['observe_only'] else 'No'}  ·  SysRq: {data['audit']['sysrq'].get('value')}  ·  /mnt/shared: {data['audit']['ntfs_shared'].get('mode', 'unmounted')}")
        sub.add_css_class("lsg-muted")
        sub.set_xalign(0.0)
        banner.append(lbl)
        banner.append(sub)
        box.append(banner)

        grid = Gtk.Grid(column_spacing=12, row_spacing=12)
        grid.set_column_homogeneous(True)
        cards = [
            ("CPU Temp", *_fmt_reading(readings, "cpu.temp_c"), f"Load {_fmt_reading(readings, 'system.load_1m')[0]} · Util {_fmt_reading(readings, 'cpu.util_pct')[0]}"),
            ("RTX 3050", *_fmt_reading(readings, "gpu.temp_c"), f"VRAM {_fmt_reading(readings, 'gpu.vram_used_mib')[0]} / {_fmt_reading(readings, 'gpu.vram_total_mib')[0]}"),
            ("Memory", *_fmt_reading(readings, "memory.used_pct"), f"{_fmt_reading(readings, 'memory.used_gib')[0]} / {_fmt_reading(readings, 'memory.total_gib')[0]}"),
            ("NVMe Temp", *_fmt_reading(readings, "nvme.temp_c"), f"Root {_fmt_reading(readings, 'fs.root.state')[1]}"),
        ]
        for idx, (title, val, st, detail) in enumerate(cards):
            c = _card()
            t = Gtk.Label(label=title)
            t.add_css_class("lsg-section")
            t.set_xalign(0.0)
            v = Gtk.Label(label=val)
            v.add_css_class("lsg-big")
            v.add_css_class(_status_css_class(st))
            v.set_xalign(0.0)
            d = Gtk.Label(label=detail)
            d.add_css_class("lsg-muted")
            d.set_xalign(0.0)
            c.append(t)
            c.append(v)
            c.append(d)
            grid.attach(c, idx % 2, idx // 2, 1, 1)
        box.append(grid)

    def _render_hardware(self, readings: dict[str, Any]) -> None:
        box = self.pages["hardware"]
        _clear_box(box)
        box.append(_section_label("Live Hardware Telemetry"))

        rows = [
            ("CPU Utilization", "cpu.util_pct"),
            ("CPU Package Temp", "cpu.temp_c"),
            ("GPU Temperature", "gpu.temp_c"),
            ("GPU Utilization", "gpu.util_pct"),
            ("GPU VRAM Used", "gpu.vram_used_mib"),
            ("GPU Power Draw", "gpu.power_w"),
            ("GPU Power Limit", "gpu.power_limit_w"),
            ("Memory Used", "memory.used_gib"),
            ("Swap Used", "swap.used_pct"),
            ("NVMe Temperature", "nvme.temp_c"),
            ("1-Min Load Avg", "system.load_1m"),
        ]
        card = _card()
        for label, key in rows:
            val, st = _fmt_reading(readings, key)
            rbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            l = Gtk.Label(label=label)
            l.set_xalign(0.0)
            l.set_hexpand(True)
            v = Gtk.Label(label=val)
            v.add_css_class("lsg-mono")
            v.add_css_class(_status_css_class(st))
            rbox.append(l)
            rbox.append(v)
            card.append(rbox)
        box.append(card)

        box.append(_section_label("Filesystems"))
        fcard = _card()
        for k, r in sorted(readings.items()):
            if k.startswith("fs.") and isinstance(r.get("value"), dict):
                v = r["value"]
                txt = f"{v.get('mountpoint')}  ({v.get('fstype', '?')}, {v.get('mode', '?')})  —  {v.get('used_pct', '?')}% used · {v.get('free_gib', '?')} GiB free"
                fl = Gtk.Label(label=txt)
                fl.add_css_class("lsg-mono")
                fl.set_xalign(0.0)
                fcard.append(fl)
        box.append(fcard)

    def _render_protection(self, audit: dict[str, Any], readings: dict[str, Any]) -> None:
        box = self.pages["protection"]
        _clear_box(box)
        box.append(_section_label("Kernel & Filesystem Protection"))

        sr = audit["sysrq"]
        wb = audit["writeback"]
        ntfs = audit["ntfs_shared"]

        c1 = _card()
        lines = [
            f"Magic SysRq: {sr.get('value')}  [{', '.join(sr.get('flags', []))}]  ({'REISUB Ready' if sr.get('reisub_ready') else 'Partial — target 244'})",
            f"SysRq Source: {sr.get('persistent_source')}",
            f"Dirty Writeback: expire {wb.get('dirty_expire_sec')}s · flusher wake {wb.get('dirty_writeback_sec')}s",
            f"Shared NTFS (/mnt/shared): mounted={ntfs.get('mounted')} · mode={ntfs.get('mode', 'n/a')} · dirty_log={ntfs.get('dirty_warning')}",
        ]
        for line in lines:
            l = Gtk.Label(label=line)
            l.add_css_class("lsg-mono")
            l.set_xalign(0.0)
            l.set_wrap(True)
            c1.append(l)
        box.append(c1)

        box.append(_section_label("Detected Local Services"))
        scard = _card()
        svcs = (readings.get("services.summary") or {}).get("value") or {}
        for name, state in sorted(svcs.items()):
            r = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            n = Gtk.Label(label=name)
            n.set_xalign(0.0)
            n.set_hexpand(True)
            s = Gtk.Label(label=state)
            s.add_css_class("lsg-mono")
            s.add_css_class("lsg-status-ok" if state == "active" else "lsg-status-unavailable")
            r.append(n)
            r.append(s)
            scard.append(r)
        box.append(scard)

    def _render_workloads(self, workloads: dict[str, Any], readings: dict[str, Any]) -> None:
        box = self.pages["workloads"]
        _clear_box(box)

        box.append(_section_label("Loaded Local LLM Models (Ollama)"))
        models = workloads.get("ollama_models", [])
        if not models:
            m = Gtk.Label(label="No Ollama models currently loaded in VRAM.")
            m.add_css_class("lsg-muted")
            m.set_xalign(0.0)
            box.append(m)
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
                row.append(btn)
                box.append(row)

        box.append(_section_label("Active GPU Processes (Compute + Graphics)"))
        procs = (readings.get("gpu.processes") or {}).get("value") or []
        if not procs:
            e = Gtk.Label(label="No active GPU processes (or dGPU is sleeping).")
            e.add_css_class("lsg-muted")
            e.set_xalign(0.0)
            box.append(e)
        else:
            for p in procs:
                meta = classify_gpu_process(p["pid"], p["name"], p.get("type", "?"))
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
                row.add_css_class("lsg-card")
                lbl = Gtk.Label(label=f"{p['name']}  (PID {p['pid']})  ·  {p['mib']} MiB")
                lbl.add_css_class("lsg-mono")
                lbl.set_xalign(0.0)
                lbl.set_hexpand(True)
                badge = Gtk.Label(label=meta["tag"])
                badge.add_css_class("lsg-badge")
                if meta["tag"] == "LLM":
                    badge.add_css_class("lsg-badge-llm")
                row.append(lbl)
                row.append(badge)
                if meta["protected"]:
                    prot = Gtk.Label(label="Protected")
                    prot.add_css_class("lsg-badge")
                    row.append(prot)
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

        box.append(_section_label("Docker Containers"))
        dk = workloads.get("docker", {})
        dcard = _card()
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
                dl = Gtk.Label(label=f"{c['name']}  ({c['image']})  —  {c['status']}")
                dl.add_css_class("lsg-mono")
                dl.set_xalign(0.0)
                dcard.append(dl)
        box.append(dcard)

    def _render_recovery(self, report: dict[str, Any] | None) -> None:
        box = self.pages["recovery"]
        _clear_box(box)
        box.append(_section_label("Session & Boot Recovery"))

        c = _card()
        b1 = Gtk.Label(label=f"Current Boot ID: {read_boot_id()}")
        b1.add_css_class("lsg-mono")
        b1.set_xalign(0.0)
        c.append(b1)
        if report:
            b2 = Gtk.Label(label=f"Last Unclean Shutdown: {report.get('detected_at')} (prev boot {str(report.get('previous_boot_id'))[:8]})")
            b2.add_css_class("lsg-status-warn")
            b2.set_xalign(0.0)
            c.append(b2)
        else:
            b2 = Gtk.Label(label="No unclean shutdown recorded.")
            b2.add_css_class("lsg-status-ok")
            b2.set_xalign(0.0)
            c.append(b2)
        box.append(c)

        box.append(_section_label("Emergency Kernel Reboot Reference (REISUB)"))
        rc = _card()
        info = Gtk.Label(label="If the display freezes while the kernel is alive: hold Alt + PrtSc (or Fn+PrtSc) and tap R · E · I · S · U · B slowly (5s between E and I). Requires kernel.sysrq=244.")
        info.add_css_class("lsg-muted")
        info.set_wrap(True)
        info.set_xalign(0.0)
        rc.append(info)
        box.append(rc)

    def _render_events(self, events: list[dict[str, Any]]) -> None:
        box = self.pages["events"]
        _clear_box(box)

        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        hl = _section_label(f"Event History ({len(events)})")
        hl.set_hexpand(True)
        btn_exp = Gtk.Button(label="Export JSON")
        btn_exp.add_css_class("lsg-btn")
        btn_exp.connect("clicked", self._export_report)
        hdr.append(hl)
        hdr.append(btn_exp)
        box.append(hdr)

        card = _card()
        if not events:
            e = Gtk.Label(label="No events recorded yet.")
            e.add_css_class("lsg-muted")
            e.set_xalign(0.0)
            card.append(e)
        else:
            for ev in events[:25]:
                ts = str(ev.get("ts", ""))[11:19]
                line = Gtk.Label(label=f"[{ts}] {ev.get('severity', ''):<8} {ev.get('category', ''):<10} {ev.get('message', '')}")
                line.add_css_class("lsg-mono")
                line.set_xalign(0.0)
                line.set_wrap(True)
                card.append(line)
        box.append(card)

    def _export_report(self, *_: Any) -> None:
        out = Path.home() / "lsg-diagnostic-report.json"

        def do_export() -> tuple[bool, str]:
            res = run_command([sys.executable, "-m", "lsg.cli", "export", "--out", str(out)], timeout=10.0)
            if res.ok:
                return True, f"Exported diagnostic report to {out}"
            return False, f"Export failed: {res.error or res.stderr.strip() or f'exit={res.returncode}'}"

        self._run_action(do_export, "Exporting diagnostic report...")

    def _render_settings(self) -> None:
        box = self.pages["settings"]
        _clear_box(box)
        box.append(_section_label("Active Configuration"))

        c = _card()
        txt = (
            f"User Config: {user_config_file()}\n"
            f"Theme CSS:   {user_css_file()}\n"
            f"Observe-Only: {self.cfg['protection']['observe_only']}\n"
            f"GPU Thresholds: Warn {self.cfg['thresholds']['gpu']['warn_temp_c']}°C / Crit {self.cfg['thresholds']['gpu']['crit_temp_c']}°C · VRAM {self.cfg['thresholds']['gpu']['warn_vram_pct']}%/{self.cfg['thresholds']['gpu']['crit_vram_pct']}%\n"
            f"CPU Thresholds: Warn {self.cfg['thresholds']['cpu']['warn_temp_c']}°C / Crit {self.cfg['thresholds']['cpu']['crit_temp_c']}°C\n"
            f"Retention: {self.cfg['storage']['raw_retention_hours']}h raw · {self.cfg['storage']['event_retention_days']}d events"
        )
        lbl = Gtk.Label(label=txt)
        lbl.add_css_class("lsg-mono")
        lbl.set_xalign(0.0)
        lbl.set_wrap(True)
        c.append(lbl)
        box.append(c)


def run_dashboard() -> int:
    logger = configure_logging("INFO")
    if not Gtk.init_check():
        logger.error("dashboard_display_unavailable", extra={"lsg_extra": {"reason": "Gtk.init_check failed"}})
        return 1
    try:
        app = LsgDashboardApp()
    except ConfigError as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2
    return app.run(sys.argv[:1])
