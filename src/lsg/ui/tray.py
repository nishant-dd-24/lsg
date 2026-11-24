from __future__ import annotations

import subprocess
import sys

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")
from gi.repository import AyatanaAppIndicator3, GLib, Gtk

from lsg.ui.client import query_daemon


class LsgTray:
    def __init__(self) -> None:
        self.ind = AyatanaAppIndicator3.Indicator.new(
            "lsg-tray",
            "utilities-system-monitor",
            AyatanaAppIndicator3.IndicatorCategory.SYSTEM_SERVICES,
        )
        self.ind.set_status(AyatanaAppIndicator3.IndicatorStatus.ACTIVE)

        self.menu = Gtk.Menu()
        self.item_summary = Gtk.MenuItem(label="LSG: connecting...")
        self.item_summary.set_sensitive(False)
        self.menu.append(self.item_summary)
        self.menu.append(Gtk.SeparatorMenuItem())

        item_open = Gtk.MenuItem(label="Open LSG Dashboard")
        item_open.connect("activate", self.on_open)
        self.menu.append(item_open)

        self.item_pause = Gtk.MenuItem(label="Pause Monitoring")
        self.item_pause.connect("activate", self.on_toggle_pause)
        self.menu.append(self.item_pause)

        self.menu.append(Gtk.SeparatorMenuItem())
        item_quit = Gtk.MenuItem(label="Quit Tray")
        item_quit.connect("activate", lambda *_: Gtk.main_quit())
        self.menu.append(item_quit)

        self.menu.show_all()
        self.ind.set_menu(self.menu)
        self.paused = False
        self.refresh()
        GLib.timeout_add_seconds(5, self.refresh)

    def on_open(self, *_) -> None:
        subprocess.Popen([sys.executable, "-m", "lsg.cli", "dashboard"], start_new_session=True)

    def on_toggle_pause(self, *_) -> None:
        query_daemon("resume" if self.paused else "pause")
        self.refresh()

    def refresh(self) -> bool:
        live = query_daemon("status")
        if not live:
            self.ind.set_label(" LSG off", "")
            self.item_summary.set_label("Daemon offline")
            return True

        self.paused = bool(live.get("paused", False))
        self.item_pause.set_label("Resume Monitoring" if self.paused else "Pause Monitoring")
        r = live.get("readings", {})
        cpu_t = (r.get("cpu.temp_c") or {}).get("value")
        gpu_r = r.get("gpu.temp_c") or {}
        gpu_lbl = "Zzz" if gpu_r.get("status") == "SUSPENDED" else (f"{gpu_r.get('value')}°" if gpu_r.get("value") is not None else "—")
        cpu_lbl = f"{round(cpu_t)}°" if isinstance(cpu_t, (int, float)) else "—"

        if self.paused:
            self.ind.set_label(" LSG paused", "")
        else:
            self.ind.set_label(f" {cpu_lbl} · {gpu_lbl}", "")

        mem = (r.get("memory.used_pct") or {}).get("value")
        self.item_summary.set_label(f"CPU {cpu_lbl} · GPU {gpu_lbl} · RAM {mem or '—'}%")
        return True


def run_tray() -> int:
    LsgTray()
    Gtk.main()
    return 0
