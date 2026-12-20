"""Crimson Nocturne GTK4 Dashboard for Linux System Guard (LSG)."""
from __future__ import annotations

import sys
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gdk, GLib, Gtk, Pango

from lsg import __version__
from lsg.common.client import query_daemon
from lsg.common.config import ConfigError, load_config
from lsg.common.logging import configure_logging
from lsg.common.paths import user_css_file
from lsg.common.runner import run_command
from lsg.protection.audit import run_protection_audit
from lsg.storage.db import Storage
from lsg.ui.inspector import InspectorPage
from lsg.ui.layouts import SidebarShell
from lsg.ui.palette import active as active_palette
from lsg.ui.palette import css as palette_css
from lsg.ui.pages import (
    EventsPage,
    HardwarePage,
    OverviewPage,
    ProtectionPage,
    RecoveryPage,
    SettingsPage,
    WorkloadsPage,
)
from lsg.ui.widgets import make_dot, update_dot
from lsg.workloads.manager import (
    action_refusals,
    classify_gpu_process,
    request_ollama_unload,
    request_signal,
    snapshot_workloads,
)

CHART_METRICS = [
    "cpu.temp_c",
    "cpu.util_pct",
    "gpu.temp_c",
    "gpu.util_pct",
    "gpu.vram_pct",
    "memory.used_pct",
    "swap.used_pct",
]

NAV_ITEMS = [
    ("overview", "Overview", "computer-symbolic"),
    ("hardware", "Hardware", "video-display-symbolic"),
    ("inspector", "Inspector", "utilities-system-monitor-symbolic"),
    ("protection", "Protection", "security-high-symbolic"),
    ("workloads", "Workloads", "system-run-symbolic"),
    ("recovery", "Recovery", "document-open-recent-symbolic"),
    ("events", "Event History", "view-list-symbolic"),
    ("settings", "Settings", "preferences-system-symbolic"),
]


def subscription_for_page(page_key: str | None, inspector_mode: str = "live") -> tuple[int, list[str]]:
    """Map active dashboard tab key to daemon subscribe (tier, scopes)."""
    if page_key == "hardware":
        return 2, ["hardware"]
    if page_key == "inspector":
        if inspector_mode == "history":
            return 1, []
        return 2, ["hardware", "tasks"]
    return 1, []


class LsgDashboardApp(Gtk.Application):
    def __init__(self) -> None:
        super().__init__(application_id="dev.nishant.LSG")
        self.win: Gtk.ApplicationWindow | None = None
        self.cfg = load_config()
        self._client_id: str = str(uuid.uuid4())
        self._active_page: str = "overview"
        self.stack: Gtk.Stack | None = None
        self._nav_buttons: dict[str, Gtk.Button] = {}
        self._rail_buttons: dict[str, Gtk.Button] = {}
        self.guard_hint: Gtk.Label | None = None
        self.status_dot: Gtk.Box | None = None
        self.status_bar: Gtk.Label | None = None
        self.btn_pause: Gtk.Button | None = None
        self._busy = False
        self._timer_id: int | None = None
        self._timer_interval_ms: int | None = None
        self._heartbeat_id: int | None = None
        self._toast_until: float = 0.0
        self._palette_provider: Gtk.CssProvider | None = None

        self.page_overview: OverviewPage | None = None
        self.page_hardware: HardwarePage | None = None
        self.page_inspector: InspectorPage | None = None
        self.page_protection: ProtectionPage | None = None
        self.page_workloads: WorkloadsPage | None = None
        self.page_recovery: RecoveryPage | None = None
        self.page_events: EventsPage | None = None
        self.page_settings: SettingsPage | None = None

    def _current_subscription(self) -> tuple[int, list[str]]:
        insp_mode = self.page_inspector.mode if self.page_inspector is not None else "live"
        return subscription_for_page(self._active_page, inspector_mode=insp_mode)

    def _on_inspector_mode_changed(self, _mode: str) -> None:
        if self._active_page == "inspector" and self._is_window_visible():
            tier, scopes = self._current_subscription()
            self._ensure_timer()
            self._send_subscribe_async(tier, scopes, refresh_after=True)

    def open_boot_history(self, boot_id: str) -> None:
        if self.page_inspector is not None:
            self.page_inspector.open_boot_history(boot_id)
        self._select_page("inspector")

    def _is_window_visible(self, win: Any | None = None) -> bool:
        target = win if win is not None else self.win
        if target is None or not target.get_visible():
            return False
        if isinstance(target, Gtk.Window):
            if hasattr(target, "is_suspended") and target.is_suspended() is True:
                return False
            surface = target.get_surface()
            if surface is not None and isinstance(surface, Gdk.Toplevel):
                if bool(surface.get_state() & Gdk.ToplevelState.MINIMIZED):
                    return False
        return True

    def _ensure_timer(self) -> None:
        tier, _ = self._current_subscription()
        desired_ms = 1000 if tier >= 2 else 1500
        if self._timer_id is None or self._timer_interval_ms != desired_ms:
            if self._timer_id is not None:
                GLib.source_remove(self._timer_id)
                self._timer_id = None
            self._timer_interval_ms = desired_ms
            self._timer_id = GLib.timeout_add(desired_ms, self._periodic)
        if self._heartbeat_id is None:
            self._heartbeat_id = GLib.timeout_add_seconds(5, self._send_heartbeat)

    def _stop_timers(self) -> None:
        if self._timer_id is not None:
            GLib.source_remove(self._timer_id)
            self._timer_id = None
            self._timer_interval_ms = None
        if self._heartbeat_id is not None:
            GLib.source_remove(self._heartbeat_id)
            self._heartbeat_id = None

    def _send_subscribe_async(
        self,
        tier: int,
        scopes: Sequence[str] = (),
        refresh_after: bool = False,
        wait_briefly: bool = False,
    ) -> None:
        payload = {
            "client_id": self._client_id,
            "tier": int(tier),
            "scopes": list(scopes) if int(tier) >= 2 else [],
        }

        def worker() -> None:
            query_daemon("subscribe", payload, timeout=0.5 if tier == 0 else 2.0)
            if refresh_after and tier > 0:
                GLib.idle_add(self._trigger_refresh_if_visible)

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        if wait_briefly:
            t.join(timeout=0.15)

    def _trigger_refresh_if_visible(self) -> bool:
        if self._is_window_visible():
            self.trigger_refresh()
        return False

    def _send_heartbeat(self) -> bool:
        if self._is_window_visible():
            tier, scopes = self._current_subscription()
            self._send_subscribe_async(tier, scopes, refresh_after=False)
            return True
        self._heartbeat_id = None
        return False

    def _load_css(self) -> None:
        display = Gdk.Display.get_default()
        if display is None:
            return
        repo_icons = Path(__file__).resolve().parents[3] / "packaging" / "icons"
        theme = Gtk.IconTheme.get_for_display(display)
        if not theme.has_icon("lsg") and repo_icons.is_dir():
            theme.add_search_path(str(repo_icons))

        if self._palette_provider is None:
            self._palette_provider = Gtk.CssProvider()
            Gtk.StyleContext.add_provider_for_display(
                display, self._palette_provider, Gtk.STYLE_PROVIDER_PRIORITY_USER
            )
        pal_css = palette_css(active_palette())
        if hasattr(self._palette_provider, "load_from_string"):
            self._palette_provider.load_from_string(pal_css)
        else:
            self._palette_provider.load_from_data(pal_css.encode("utf-8"))

        css_path = user_css_file()
        if not css_path.is_file():
            css_path = Path(__file__).with_name("default.css")
        if css_path.is_file():
            provider = Gtk.CssProvider()
            provider.load_from_path(str(css_path))
            Gtk.StyleContext.add_provider_for_display(
                display, provider, Gtk.STYLE_PROVIDER_PRIORITY_USER
            )

    def _build_brand_icon(self) -> Gtk.Widget:
        display = Gdk.Display.get_default()
        if display is not None:
            theme = Gtk.IconTheme.get_for_display(display)
            if theme.has_icon("lsg"):
                img = Gtk.Image.new_from_icon_name("lsg")
                img.set_pixel_size(32)
                img.set_valign(Gtk.Align.CENTER)
                return img
        repo_svg = Path(__file__).resolve().parents[3] / "packaging" / "icons" / "lsg.svg"
        if repo_svg.is_file():
            img = Gtk.Image.new_from_file(str(repo_svg))
            img.set_pixel_size(32)
            img.set_valign(Gtk.Align.CENTER)
            return img
        mark = Gtk.Label(label="LSG")
        mark.add_css_class("lsg-brand-mark")
        mark.set_valign(Gtk.Align.CENTER)
        return mark

    def _build_sidebar(self) -> Gtk.Box:
        sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        sidebar.add_css_class("lsg-sidebar")

        # Branded LSG Crimson Header Block with vector SVG shield
        brand = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        brand.add_css_class("lsg-brand")
        mark = self._build_brand_icon()

        brand_txt = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        bt = Gtk.Label(label="System Guard")
        bt.add_css_class("lsg-brand-title")
        bt.set_xalign(0.0)
        bs = Gtk.Label(label=f"v{__version__} · NOCTURNE")
        bs.add_css_class("lsg-brand-sub")
        bs.set_xalign(0.0)
        brand_txt.append(bt)
        brand_txt.append(bs)

        brand.append(mark)
        brand.append(brand_txt)
        sidebar.append(brand)

        self._nav_buttons.clear()
        for key, title, icon_name in NAV_ITEMS:
            btn = Gtk.Button()
            btn.add_css_class("lsg-nav-btn")
            if key == "overview":
                btn.add_css_class("active")
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            ic = Gtk.Image.new_from_icon_name(icon_name)
            ic.set_pixel_size(16)
            lbl = Gtk.Label(label=title)
            lbl.set_xalign(0.0)
            row.append(ic)
            row.append(lbl)
            btn.set_child(row)
            btn.connect("clicked", lambda _, k=key: self._select_page(k))
            self._nav_buttons[key] = btn
            sidebar.append(btn)

        spacer = Gtk.Box()
        spacer.set_vexpand(True)
        sidebar.append(spacer)

        hint = Gtk.Label()
        self.guard_hint = hint
        self._show_guard_mode(bool(self.cfg["protection"]["observe_only"]))
        hint.add_css_class("lsg-mono-muted")
        hint.set_xalign(0.0)
        hint.set_margin_start(6)
        hint.set_margin_bottom(4)
        sidebar.append(hint)
        return sidebar

    def _show_guard_mode(self, refused: bool) -> None:
        if self.guard_hint:
            self.guard_hint.set_text("Observe-only guard" if refused else "Actions allowed")

    def _build_rail(self) -> Gtk.Box:
        """Icon-only navigation that replaces the sidebar in a narrow window."""
        rail = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        rail.add_css_class("lsg-rail")
        self._rail_buttons.clear()
        for key, title, icon_name in NAV_ITEMS:
            icon = Gtk.Image.new_from_icon_name(icon_name)
            icon.set_pixel_size(16)
            btn = Gtk.Button()
            btn.set_child(icon)
            btn.add_css_class("lsg-nav-btn")
            if key == self._active_page:
                btn.add_css_class("active")
            btn.set_tooltip_text(title)
            btn.update_property([Gtk.AccessibleProperty.LABEL], [title])
            btn.connect("clicked", lambda _, k=key: self._select_page(k))
            self._rail_buttons[key] = btn
            rail.append(btn)
        return rail

    def _select_page(self, key: str) -> None:
        self._active_page = key
        if self.stack:
            self.stack.set_visible_child_name(key)
        for k, btn in [*self._nav_buttons.items(), *self._rail_buttons.items()]:
            if k == key:
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")
        tier, scopes = self._current_subscription()
        if self._is_window_visible():
            self._ensure_timer()
            self._send_subscribe_async(tier, scopes, refresh_after=True)

    def do_activate(self) -> None:
        if self.win:
            self.win.present()
            tier, scopes = self._current_subscription()
            self._send_subscribe_async(tier, scopes, refresh_after=False)
            self._ensure_timer()
            self.trigger_refresh()
            return

        self._load_css()

        self.win = Gtk.ApplicationWindow(application=self, title=f"Linux System Guard · v{__version__}")
        self.win.set_icon_name("lsg")
        self.win.add_css_class("lsg-window")
        self.win.set_default_size(1100, 720)

        header = Gtk.HeaderBar()
        header.add_css_class("lsg-header")

        btn_ref = Gtk.Button()
        btn_ref.add_css_class("lsg-btn")
        ref_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        ref_box.append(Gtk.Image.new_from_icon_name("view-refresh-symbolic"))
        ref_box.append(Gtk.Label(label="Refresh"))
        btn_ref.set_child(ref_box)
        btn_ref.connect("clicked", lambda *_: self.trigger_refresh())
        header.pack_start(btn_ref)

        self.btn_pause = Gtk.Button(label="Pause")
        self.btn_pause.add_css_class("lsg-btn")
        self.btn_pause.connect("clicked", self.on_toggle_pause)
        header.pack_end(self.btn_pause)
        self.win.set_titlebar(header)

        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.stack.set_transition_duration(140)
        self.stack.set_hexpand(True)
        self.stack.set_vexpand(True)

        self.page_overview = OverviewPage(self.cfg)
        self.page_hardware = HardwarePage(self.cfg)
        self.page_inspector = InspectorPage(on_mode_changed=self._on_inspector_mode_changed)
        self.page_protection = ProtectionPage()
        self.page_workloads = WorkloadsPage(
            self._run_action, request_ollama_unload, request_signal,
            on_open_settings=lambda: self._select_page("settings"),
        )
        self.page_recovery = RecoveryPage(on_inspect_boot=self.open_boot_history)
        self.page_events = EventsPage(self._export_report)
        self.page_settings = SettingsPage(self.cfg, self._on_config_saved)

        page_map: list[tuple[str, str, Gtk.Widget]] = [
            ("overview", "Overview", self.page_overview.root),
            ("hardware", "Hardware", self.page_hardware.root),
            ("inspector", "Inspector", self.page_inspector.root),
            ("protection", "Protection", self.page_protection.root),
            ("workloads", "Workloads", self.page_workloads.root),
            ("recovery", "Recovery", self.page_recovery.root),
            ("events", "Event History", self.page_events.root),
            ("settings", "Settings", self.page_settings.root),
        ]

        for key, title, content in page_map:
            scroll = Gtk.ScrolledWindow()
            scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            scroll.set_hexpand(True)
            scroll.set_vexpand(True)

            wrap = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            wrap.set_margin_top(18)
            wrap.set_margin_bottom(18)
            wrap.set_margin_start(22)
            wrap.set_margin_end(22)
            wrap.set_hexpand(True)
            wrap.set_vexpand(True)
            wrap.append(content)
            scroll.set_child(wrap)
            self.stack.add_titled(scroll, key, title)

        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        right.set_hexpand(True)
        right.set_vexpand(True)
        right.append(self.stack)

        sb_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        sb_box.add_css_class("lsg-statusbar")
        self.status_dot = make_dot("UNAVAILABLE")
        self.status_bar = Gtk.Label(label="Connecting to LSG daemon...")
        self.status_bar.add_css_class("lsg-mono-muted")
        self.status_bar.set_xalign(0.0)
        self.status_bar.set_hexpand(True)
        self.status_bar.set_ellipsize(Pango.EllipsizeMode.END)
        sb_box.append(self.status_dot)
        sb_box.append(self.status_bar)
        right.append(sb_box)

        self.win.set_child(SidebarShell(self._build_sidebar(), self._build_rail(), right))
        self.win.connect("notify::visible", self._on_visibility_changed)
        if self.win.find_property("suspended") is not None:
            self.win.connect("notify::suspended", self._on_visibility_changed)
        self.win.connect("realize", self._on_window_realized)
        self.win.connect("close-request", self._on_close_request)
        self.win.present()

        tier, scopes = self._current_subscription()
        self._send_subscribe_async(tier, scopes, refresh_after=False)
        self._ensure_timer()
        self.trigger_refresh()

    def _on_window_realized(self, win: Gtk.ApplicationWindow) -> None:
        surface = win.get_surface()
        if surface is not None and surface.find_property("state") is not None:
            surface.connect("notify::state", lambda *_: self._on_visibility_changed(win, None))

    def _on_close_request(self, _win: Gtk.ApplicationWindow) -> bool:
        self._stop_timers()
        self._pause_animations()
        self._send_subscribe_async(0, (), refresh_after=False, wait_briefly=True)
        self.win = None
        return False

    def _on_visibility_changed(self, win: Any, _pspec: Any = None) -> None:
        if self._is_window_visible(win):
            tier, scopes = self._current_subscription()
            self._send_subscribe_async(tier, scopes, refresh_after=False)
            self._ensure_timer()
            self.trigger_refresh()
        else:
            self._stop_timers()
            self._pause_animations()
            self._send_subscribe_async(0, (), refresh_after=False)

    def _pause_animations(self) -> None:
        if self.page_overview:
            for w in (
                self.page_overview.cpu_val,
                self.page_overview.gpu_val,
                self.page_overview.mem_val,
                self.page_overview.cpu_chart,
                self.page_overview.gpu_chart,
                self.page_overview.mem_chart,
                self.page_overview.history_chart,
            ):
                w.cancel_animation()
        if self.page_hardware:
            self.page_hardware.cancel_animations()
        if self.page_inspector:
            self.page_inspector.cancel_animations()

    def _periodic(self) -> bool:
        if self._is_window_visible():
            self.trigger_refresh()
            return True
        self._timer_id = None
        self._timer_interval_ms = None
        return False

    def _on_config_saved(self, new_cfg: dict[str, Any], toast: str) -> None:
        self.cfg = new_cfg
        self._set_toast(toast)
        self.trigger_refresh()

    def _set_toast(self, msg: str, duration_sec: float = 4.0) -> None:
        self._toast_until = GLib.get_monotonic_time() / 1_000_000.0 + duration_sec
        if self.status_bar:
            self.status_bar.set_text(msg)
            self.status_bar.set_tooltip_text(msg)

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
        self._set_toast(label, duration_sec=6.0)

        def worker() -> None:
            try:
                _, msg = fn()
            except Exception as exc:
                msg = f"Action error: {exc}"
            GLib.idle_add(self._after_action, msg)

        threading.Thread(target=worker, daemon=True).start()

    def _after_action(self, msg: str) -> bool:
        self._set_toast(msg, duration_sec=4.5)
        self.trigger_refresh()
        return False

    def _export_report(self, *_: Any) -> None:
        out = Path.home() / "lsg-diagnostic-report.json"

        def do_export() -> tuple[bool, str]:
            res = run_command([sys.executable, "-m", "lsg.cli", "export", "--out", str(out)], timeout=10.0)
            if res.ok:
                return True, f"Exported diagnostic report to {out}"
            return False, f"Export failed: {res.error or res.stderr.strip() or f'exit={res.returncode}'}"

        self._run_action(do_export, "Exporting diagnostic report...")

    def trigger_refresh(self) -> None:
        if self._busy:
            return
        self._busy = True

        def worker() -> None:
            try:
                live = query_daemon("status")
                if live:
                    daemon_up = True
                    paused = bool(live.get("paused", False))
                    readings = live.get("readings", {})
                    deep = live.get("deep")
                    tier = live.get("tier", 0)
                    scopes = live.get("scopes", [])
                    boot_id = live.get("boot_id")
                    procmon_connected = bool(live.get("procmon_connected", False))
                    recovery = live.get("recovery_report")
                    ev_resp = query_daemon("events", {"limit": 100}) or {}
                    events = ev_resp.get("events", [])
                    sr_resp = query_daemon("series", {"metrics": CHART_METRICS, "limit": 60}) or {}
                    series = sr_resp.get("series", {})
                else:
                    daemon_up = False
                    paused = False
                    deep = None
                    tier = 0
                    scopes = []
                    boot_id = None
                    procmon_connected = False
                    with Storage() as st:
                        readings = st.latest_readings()
                        events = st.recent_events(limit=100)
                        recovery = st.get_state("last_recovery_report")
                        series = st.recent_series_batch(CHART_METRICS, limit=60)
                gpu_wake_events = [ev for ev in events if ev.get("category") == "gpu_wake"]
                audit = run_protection_audit(target_sysrq=self.cfg["protection"]["target_sysrq"])
                workloads = snapshot_workloads()
                data: dict[str, Any] = {
                    "daemon_up": daemon_up,
                    "paused": paused,
                    "tier": tier,
                    "scopes": scopes,
                    "boot_id": boot_id,
                    "procmon_connected": procmon_connected,
                    "readings": readings,
                    "deep": deep,
                    "series": series,
                    "events": events,
                    "gpu_wake_events": gpu_wake_events,
                    "recovery": recovery,
                    "audit": audit,
                    "workloads": workloads,
                    "action_refusals": action_refusals(),
                }
                GLib.idle_add(self._render_all, data)
            except Exception as exc:
                GLib.idle_add(self._render_error, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _render_error(self, msg: str) -> bool:
        self._busy = False
        if self.status_dot:
            update_dot(self.status_dot, "CRIT")
        if self.status_bar:
            self.status_bar.set_text(f"Refresh error: {msg}")
        return False

    def _render_all(self, data: dict[str, Any]) -> bool:
        self._busy = False
        daemon_up = data["daemon_up"]
        paused = data["paused"]

        if self.btn_pause:
            self.btn_pause.set_label("Resume" if paused else "Pause")
            self.btn_pause.set_sensitive(daemon_up)

        if self.status_dot:
            update_dot(self.status_dot, "WARN" if (paused or not daemon_up) else "OK")

        now_mono = GLib.get_monotonic_time() / 1_000_000.0
        if self.status_bar and now_mono >= self._toast_until:
            mode = "PAUSED" if paused else ("LIVE" if daemon_up else "DAEMON OFFLINE (cached)")
            self.status_bar.set_text(f"LSG v{__version__} · {mode} · Updated {datetime.now().strftime('%H:%M:%S')}")
            self.status_bar.set_tooltip_text(None)

        if self.page_overview:
            self.page_overview.update(data, self.cfg)
        if self.page_hardware:
            self.page_hardware.update(data, self.cfg)
        if self.page_inspector:
            self.page_inspector.update(data)
        if self.page_protection:
            self.page_protection.update(data)
        if "action_refusals" in data:
            self._show_guard_mode(bool(data["action_refusals"].get("signal")))
        if self.page_workloads:
            self.page_workloads.update(data, classify_gpu_process)
        if self.page_recovery:
            self.page_recovery.update(data)
        if self.page_events:
            self.page_events.update(data)
        return False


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
