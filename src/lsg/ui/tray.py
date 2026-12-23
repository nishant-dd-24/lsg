"""GNOME AppIndicator tray client for Linux System Guard (LSG)."""
from __future__ import annotations

import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("GLib", "2.0")
gi.require_version("Gio", "2.0")
gi.require_version("AyatanaAppIndicator3", "0.1")
from gi.repository import AyatanaAppIndicator3, Gio, GLib, Gtk

from lsg.common.config import ConfigError, load_config
from lsg.common.logging import configure_logging
from lsg.ui.client import query_daemon

FALLBACK_ICON = "utilities-system-monitor"
TRAY_ICONS = {
    "ok": "lsg-tray-ok",
    "warn": "lsg-tray-warn",
    "crit": "lsg-tray-crit",
    "paused": "lsg-tray-paused",
}


def _repo_icons_dir() -> Path:
    return Path(__file__).resolve().parents[3] / "packaging" / "icons"


def evaluate_tray_health(live: dict[str, Any] | None, cfg: dict[str, Any] | None = None) -> str:
    """Return 'paused', 'crit', 'warn', or 'ok' from live daemon status."""
    if not live or bool(live.get("paused", False)):
        return "paused"

    readings = live.get("readings") or {}
    thr = (cfg or {}).get("thresholds") or {}
    cpu_thr = thr.get("cpu") or {"warn_temp_c": 82, "crit_temp_c": 92}
    gpu_thr = thr.get("gpu") or {"warn_temp_c": 80, "crit_temp_c": 86, "warn_vram_pct": 88, "crit_vram_pct": 95}
    mem_thr = thr.get("memory") or {"warn_used_pct": 85, "crit_used_pct": 94}
    fs_thr = thr.get("filesystem") or {"warn_used_pct": 85, "crit_used_pct": 93}

    level = 0  # 0=ok, 1=warn, 2=crit

    def _bump_numeric(metric: str, warn: float, crit: float) -> None:
        nonlocal level
        r = readings.get(metric)
        if not isinstance(r, dict):
            return
        st = r.get("status")
        if st == "ERROR":
            level = max(level, 1)
            return
        if st != "OK":
            return
        val = r.get("value")
        if isinstance(val, (int, float)):
            if val >= crit:
                level = max(level, 2)
            elif val >= warn:
                level = max(level, 1)

    _bump_numeric("cpu.temp_c", cpu_thr["warn_temp_c"], cpu_thr["crit_temp_c"])
    _bump_numeric("gpu.temp_c", gpu_thr["warn_temp_c"], gpu_thr["crit_temp_c"])
    _bump_numeric("gpu.vram_pct", gpu_thr["warn_vram_pct"], gpu_thr["crit_vram_pct"])
    _bump_numeric("memory.used_pct", mem_thr["warn_used_pct"], mem_thr["crit_used_pct"])

    for key, r in readings.items():
        if not isinstance(r, dict):
            continue
        if r.get("status") == "ERROR":
            level = max(level, 1)
        if key.startswith("fs.") and r.get("status") == "OK" and isinstance(r.get("value"), dict):
            fs_val = r["value"]
            if fs_val.get("mode") == "ro":
                level = max(level, 2)
            used_pct = fs_val.get("used_pct")
            if isinstance(used_pct, (int, float)):
                if used_pct >= fs_thr["crit_used_pct"]:
                    level = max(level, 2)
                elif used_pct >= fs_thr["warn_used_pct"]:
                    level = max(level, 1)

    return ("ok", "warn", "crit")[level]


def resolve_tray_icon(
    state: str,
    icon_theme: Gtk.IconTheme | None = None,
    local_icons_dir: Path | None = None,
) -> tuple[str, str | None]:
    """Resolve state icon name and optional fallback icon_theme_path."""
    icon_name = TRAY_ICONS.get(state, TRAY_ICONS["ok"])
    theme = icon_theme
    if theme is None:
        try:
            theme = Gtk.IconTheme.get_default()
        except Exception:
            theme = None
    if theme is not None and theme.has_icon(icon_name):
        return icon_name, None

    icons_dir = local_icons_dir if local_icons_dir is not None else _repo_icons_dir()
    if (icons_dir / f"{icon_name}.svg").is_file():
        return icon_name, str(icons_dir)

    return FALLBACK_ICON, None


class LsgTray:
    def __init__(self) -> None:
        try:
            self.cfg: dict[str, Any] | None = load_config()
        except ConfigError:
            self.cfg = None

        init_icon, init_theme_dir = resolve_tray_icon("paused")
        self.ind = AyatanaAppIndicator3.Indicator.new(
            "lsg-tray",
            init_icon,
            AyatanaAppIndicator3.IndicatorCategory.SYSTEM_SERVICES,
        )
        if init_theme_dir:
            self.ind.set_icon_theme_path(init_theme_dir)
        self.ind.set_status(AyatanaAppIndicator3.IndicatorStatus.ACTIVE)
        self._last_icon = init_icon
        self._last_theme_dir = init_theme_dir

        self.menu = Gtk.Menu()
        self.item_summary = Gtk.MenuItem(label="Connecting…")
        self.item_summary.set_sensitive(False)
        self.menu.append(self.item_summary)
        self.menu.append(Gtk.SeparatorMenuItem())

        item_open = Gtk.MenuItem(label="Open Dashboard")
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

    def _apply_state_icon(self, state: str) -> None:
        icon_name, theme_dir = resolve_tray_icon(state)
        if theme_dir and theme_dir != self._last_theme_dir:
            self.ind.set_icon_theme_path(theme_dir)
            self._last_theme_dir = theme_dir
        if icon_name != self._last_icon:
            self.ind.set_icon_full(icon_name, f"LSG status: {state}")
            self._last_icon = icon_name

    def on_open(self, *_) -> None:
        proc = subprocess.Popen([sys.executable, "-m", "lsg.cli", "dashboard"], start_new_session=True)
        GLib.child_watch_add(proc.pid, lambda *_: None)

    def on_toggle_pause(self, *_) -> None:
        query_daemon("resume" if self.paused else "pause")
        self.refresh()

    def refresh(self) -> bool:
        live = query_daemon("status")
        state = evaluate_tray_health(live, self.cfg)
        self._apply_state_icon(state)

        if not live:
            self.ind.set_label(" LSG off", "")
            self.item_summary.set_label("The background service is not running")
            self.item_pause.set_sensitive(False)
            return True

        self.item_pause.set_sensitive(True)
        self.paused = bool(live.get("paused", False))
        self.item_pause.set_label("Resume Monitoring" if self.paused else "Pause Monitoring")
        r = live.get("readings", {})
        cpu_t = (r.get("cpu.temp_c") or {}).get("value")
        gpu_r = r.get("gpu.temp_c") or {}
        gpu_t = gpu_r.get("value")
        gpu_lbl = "asleep" if gpu_r.get("status") == "SUSPENDED" else (f"{round(gpu_t)}°" if isinstance(gpu_t, (int, float)) else "—")
        cpu_lbl = f"{round(cpu_t)}°" if isinstance(cpu_t, (int, float)) else "—"

        if self.paused:
            self.ind.set_label(" LSG paused", "")
        else:
            self.ind.set_label(f" {cpu_lbl}" if gpu_t is None else f" CPU {cpu_lbl}, GPU {gpu_lbl}", "")

        mem = (r.get("memory.used_pct") or {}).get("value")
        mem_lbl = f"{round(mem)}%" if isinstance(mem, (int, float)) else "—"
        self.item_summary.set_label(f"CPU {cpu_lbl}, GPU {gpu_lbl}, memory {mem_lbl}")
        return True


def run_tray() -> int:
    logger = configure_logging("INFO")
    ok, _ = Gtk.init_check([])
    if not ok:
        logger.error("tray_display_unavailable", extra={"lsg_extra": {"reason": "Gtk.init_check failed"}})
        return 1
    try:
        Gio.bus_get_sync(Gio.BusType.SESSION, None)
    except GLib.Error as exc:
        logger.error("tray_dbus_unavailable", extra={"lsg_extra": {"error": str(exc)}})
        return 1

    LsgTray()
    for sig in (signal.SIGINT, signal.SIGTERM):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, lambda *_: (Gtk.main_quit(), False)[1])
    Gtk.main()
    return 0
