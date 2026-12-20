"""Crimson Nocturne GTK4 Dashboard for Linux System Guard (LSG)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Sequence

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

from lsg import __version__
from lsg.common.client import query_daemon
from lsg.common.config import ConfigError, load_config
from lsg.common.logging import configure_logging
from lsg.common.paths import user_css_file, window_state_file
from lsg.common.runner import run_command
from lsg.protection.audit import run_protection_audit
from lsg.storage.db import Storage
from lsg.ui.inspector import InspectorPage
from lsg.ui.layouts import SidebarShell, WrapRow, sync_stack_motion
from lsg.ui.palette import Palette
from lsg.ui.palette import active as active_palette
from lsg.ui.palette import choose_palette
from lsg.ui.palette import css as palette_css
from lsg.ui.palette import set_active as set_active_palette
from lsg.ui.pages import (
    EventsPage,
    HardwarePage,
    OverviewPage,
    ProtectionPage,
    RecoveryPage,
    SettingsPage,
    WorkloadsPage,
)
from lsg.ui.widgets import copy_to_clipboard, make_dot, make_section, update_dot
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
    ("hardware", "Hardware", "application-x-firmware-symbolic"),
    ("inspector", "Inspector", "system-search-symbolic"),
    ("protection", "Protection", "security-high-symbolic"),
    ("workloads", "Workloads", "system-run-symbolic"),
    ("recovery", "Recovery", "document-open-recent-symbolic"),
    ("events", "Event History", "view-list-symbolic"),
    ("settings", "Settings", "preferences-system-symbolic"),
]

_START_SERVICE_CMD = "systemctl --user start lsg.service"

DEFAULT_WINDOW_WIDTH = 1100
DEFAULT_WINDOW_HEIGHT = 720
MIN_WINDOW_WIDTH = 360
MIN_WINDOW_HEIGHT = 360
MAX_WINDOW_WIDTH = 8192
MAX_WINDOW_HEIGHT = 8192


def _valid_window_state(width: Any, height: Any, maximized: Any) -> tuple[int, int, bool] | None:
    for val, low, high in (
        (width, MIN_WINDOW_WIDTH, MAX_WINDOW_WIDTH),
        (height, MIN_WINDOW_HEIGHT, MAX_WINDOW_HEIGHT),
    ):
        if not (isinstance(val, int) and not isinstance(val, bool) and low <= val <= high):
            return None
    if not isinstance(maximized, bool):
        return None
    return width, height, maximized


def load_window_state(path: Path | None = None) -> tuple[int, int, bool]:
    """Load saved (width, height, maximized) from JSON, falling back to defaults."""
    target = path if path is not None else window_state_file()
    default = (DEFAULT_WINDOW_WIDTH, DEFAULT_WINDOW_HEIGHT, False)
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return default
    if not isinstance(data, dict):
        return default
    parsed = _valid_window_state(data.get("width"), data.get("height"), data.get("maximized", False))
    return parsed if parsed is not None else default


def save_window_state(
    width: int,
    height: int,
    maximized: bool,
    path: Path | None = None,
) -> bool:
    """Persist (width, height, maximized) atomically; return False on invalid data or write error."""
    parsed = _valid_window_state(width, height, maximized)
    if parsed is None:
        return False
    valid_width, valid_height, valid_max = parsed
    target = path if path is not None else window_state_file()
    payload = json.dumps({"width": valid_width, "height": valid_height, "maximized": valid_max}) + "\n"
    tmp_path: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
            encoding="utf-8",
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(payload)
        os.replace(tmp_path, target)
        return True
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return False


def _announce_notice(widget: Gtk.Widget | None, message: str, *, high: bool = False) -> None:
    if widget is None or not message:
        return
    if not hasattr(Gtk.Accessible, "announce") or not hasattr(Gtk, "AccessibleAnnouncementPriority"):
        return
    priority = (
        Gtk.AccessibleAnnouncementPriority.HIGH
        if high
        else Gtk.AccessibleAnnouncementPriority.MEDIUM
    )
    Gtk.Accessible.announce(widget, message, priority)


def _clean_reason(raw: str) -> str:
    text = str(raw or "").strip()
    for prefix in ("Action error:", "Refused:", "Export failed:"):
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
    return text


def format_action_error(label: str, raw_msg: str) -> tuple[str, str]:
    """Turn an action label and raw error string into plain-word (title, body) notice text."""
    low_lbl = label.lower()
    if low_lbl.startswith("pausing"):
        title = "Could not pause monitoring"
    elif low_lbl.startswith("resuming"):
        title = "Could not resume monitoring"
    elif "monitoring state" in low_lbl:
        title = "Could not update monitoring state"
    elif low_lbl.startswith("exporting"):
        title = "Could not export diagnostic report"
    elif low_lbl.startswith("unloading "):
        target = label[len("Unloading "):].rstrip(".").strip()
        title = f"Could not unload {target}" if target else "Could not unload AI model"
    elif low_lbl.startswith("stopping "):
        target = label[len("Stopping "):].rstrip(".").strip()
        title = f"Could not stop {target}" if target else "Could not stop process"
    elif low_lbl.startswith("killing "):
        target = label[len("Killing "):].rstrip(".").strip()
        title = f"Could not kill {target}" if target else "Could not kill process"
    elif "already ended" in raw_msg.lower():
        target = label[len("Checking "):].rstrip(".").strip() if low_lbl.startswith("checking ") else ""
        title = f"Did not kill {target}" if target else "Process already ended"
    else:
        title = "Action failed"

    cleaned = _clean_reason(raw_msg)
    low = cleaned.lower()
    if "observe-only" in low or "observe_only" in low:
        body = "Actions are blocked by observe-only mode. Turn off Observe-only mode in Settings to allow this action."
    elif "ollama unload is not allowed" in low:
        body = 'Unloading AI models is turned off in Settings. Enable "Let Workloads unload AI models" in Settings and save.'
    elif "cannot verify permissions" in low or "config error" in low:
        body = "Your settings file could not be read, so actions are blocked. Fix the settings file or save again in Settings."
    elif "protected" in low:
        body = "This is a protected desktop or system process, so it cannot be stopped or killed from here."
    elif "unable to verify process identity" in low:
        body = "The process ended or could not be verified before elevating permissions. Refresh and check if it is still running."
    elif "denied/cancelled" in low:
        body = "Administrator permission was cancelled or denied. Try again and confirm the prompt to continue."
    elif "already ended" in low:
        body = "That process already ended or its PID was reused before confirmation, so nothing was sent."
    elif "background service is not running" in low or "daemon offline" in low:
        body = f"The background service is not running. Start it with: {_START_SERVICE_CMD}"
    elif low_lbl.startswith("unloading") or "failed to unload" in low:
        detail = cleaned.split(":", 1)[1].strip() if cleaned.lower().startswith("failed to unload") and ":" in cleaned else cleaned
        if "connection refused" in low or "errno 111" in low:
            body = "Could not connect to Ollama on this machine. Make sure Ollama is running and try again."
        elif "timed out" in low or "timeout" in low:
            body = "Ollama did not answer in time. Try again in a moment."
        else:
            body = f"{detail}. Make sure Ollama is running and try again." if detail else "Make sure Ollama is running and try again."
    elif low_lbl.startswith("exporting"):
        if "timed out" in low or "timeout" in low:
            body = "Exporting the report took too long to finish. Try again in a moment."
        elif "permission denied" in low:
            body = "Permission was denied writing to ~/lsg-diagnostic-report.json. Check permissions on your home folder."
        else:
            body = f"{cleaned}. Check that your home folder is writable and try again." if cleaned else "Check that your home folder is writable and try again."
    elif cleaned:
        body = cleaned if cleaned.endswith((".", "!", "?")) else f"{cleaned}."
    else:
        body = "An unexpected problem occurred. Try again."

    return title, body


def format_refresh_error(raw_msg: str) -> tuple[str, str]:
    """Turn a refresh exception message into plain-word (title, body) notice text."""
    cleaned = str(raw_msg or "").strip()
    low = cleaned.lower()
    if "permission" in low or "denied" in low:
        body = f"Permission was denied while reading system data ({cleaned}). Check permissions on your settings or data files and click Refresh."
    elif "database" in low or "sqlite" in low or "locked" in low or "disk i/o" in low:
        body = f"Could not read the saved readings database ({cleaned}). Click Refresh to try again."
    elif "config" in low or "toml" in low:
        body = f"Could not read your settings file ({cleaned}). Fix the settings file or save new settings in Settings."
    elif cleaned:
        sent = cleaned if cleaned.endswith((".", "!", "?")) else f"{cleaned}."
        body = f"Could not load the latest readings ({sent}) Click Refresh to try again."
    else:
        body = "Could not load the latest readings. Click Refresh to try again."
    return "Could not refresh readings", body


def subscription_for_page(page_key: str | None, inspector_mode: str = "live") -> tuple[int, list[str]]:
    """Map active dashboard tab key to daemon subscribe (tier, scopes)."""
    if page_key == "hardware":
        return 2, ["hardware"]
    if page_key == "inspector":
        if inspector_mode == "history":
            return 1, []
        return 2, ["hardware", "tasks"]
    return 1, []


def _open_a11y_settings() -> Gio.Settings | None:
    source = Gio.SettingsSchemaSource.get_default()
    if source is None:
        return None
    schema = source.lookup("org.gnome.desktop.a11y.interface", True)
    if schema is None or not schema.has_key("high-contrast"):
        return None
    return Gio.Settings.new_full(schema, None, None)


def _redraw_drawing_areas(root: Gtk.Widget | None) -> None:
    if root is None:
        return
    stack = [root]
    while stack:
        widget = stack.pop()
        if isinstance(widget, Gtk.DrawingArea):
            widget.queue_draw()
        child = widget.get_first_child()
        while child is not None:
            stack.append(child)
            child = child.get_next_sibling()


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
        self.btn_menu: Gtk.MenuButton | None = None
        self._shortcuts_win: Gtk.Window | None = None
        self._actions_ready: bool = False
        self._export_action: Gio.SimpleAction | None = None
        self.notices_box: Gtk.Box | None = None
        self.offline_notice: Gtk.Box | None = None
        self.offline_title: Gtk.Label | None = None
        self.offline_body: Gtk.Label | None = None
        self.offline_cmd: Gtk.Label | None = None
        self.btn_copy_start_cmd: Gtk.Button | None = None
        self.error_notice: Gtk.Box | None = None
        self.error_title: Gtk.Label | None = None
        self.error_body: Gtk.Label | None = None
        self.btn_dismiss_error: Gtk.Button | None = None
        self._busy = False
        self._daemon_up = False
        self._paused = False
        self._has_rendered = False
        self._pause_busy = False
        self._export_busy = False
        self._error_kind: str | None = None
        self._error_raw: str | None = None
        self._dismissed_refresh_err: str | None = None
        self._timer_id: int | None = None
        self._timer_interval_ms: int | None = None
        self._heartbeat_id: int | None = None
        self._toast_until: float = 0.0
        self._palette_provider: Gtk.CssProvider | None = None
        self._css_provider: Gtk.CssProvider | None = None
        self._gtk_settings: Gtk.Settings | None = None
        self._gtk_theme_handler_id: int | None = None
        self._a11y_settings: Gio.Settings | None = None
        self._a11y_contrast_handler_id: int | None = None

        self.page_overview: OverviewPage | None = None
        self.page_hardware: HardwarePage | None = None
        self.page_inspector: InspectorPage | None = None
        self.page_protection: ProtectionPage | None = None
        self.page_workloads: WorkloadsPage | None = None
        self.page_recovery: RecoveryPage | None = None
        self.page_events: EventsPage | None = None
        self.page_settings: SettingsPage | None = None

    def do_startup(self) -> None:
        Gtk.Application.do_startup(self)
        self._setup_actions()

    def _setup_actions(self) -> None:
        if self._actions_ready:
            return
        self._actions_ready = True

        def add_simple(name: str, handler: Callable[..., None], accels: Sequence[str] = ()) -> Gio.SimpleAction:
            act = Gio.SimpleAction.new(name, None)
            act.connect("activate", handler)
            self.add_action(act)
            if accels:
                self.set_accels_for_action(f"app.{name}", list(accels))
            return act

        add_simple("quit", self._on_quit_action, ["<Ctrl>q"])
        add_simple("close", self._on_close_action, ["<Ctrl>w"])
        add_simple("refresh", lambda *_: self.trigger_refresh(), ["<Ctrl>r", "F5"])
        add_simple("settings", lambda *_: self._select_page("settings"), ["<Ctrl>comma"])
        add_simple("search", lambda *_: self._focus_inspector_search(), ["<Ctrl>f"])
        add_simple(
            "shortcuts",
            lambda *_: self._show_shortcuts(),
            ["<Ctrl>question", "<Ctrl><Shift>question", "<Ctrl><Shift>slash", "F1"],
        )
        self._export_action = add_simple("export", self._export_report)

        page_act = Gio.SimpleAction.new("page", GLib.VariantType.new("s"))
        page_act.connect("activate", self._on_page_action)
        self.add_action(page_act)
        for idx, (key, _title, _icon) in enumerate(NAV_ITEMS, start=1):
            self.set_accels_for_action(f"app.page::{key}", [f"<Alt>{idx}"])

    def _on_quit_action(self, *_args: Any) -> None:
        if self._shortcuts_win is not None:
            sc_win = self._shortcuts_win
            self._shortcuts_win = None
            sc_win.destroy()
        if self.win is not None:
            self.win.close()
        self.quit()

    def _on_close_action(self, *_args: Any) -> None:
        active = self.get_active_window()
        if self._shortcuts_win is not None and active is self._shortcuts_win:
            self._shortcuts_win.close()
            return
        if self.win is not None:
            self.win.close()

    def _on_page_action(self, _action: Gio.SimpleAction, param: GLib.Variant | None) -> None:
        key = param.get_string() if param is not None else ""
        if key in {k for k, _t, _i in NAV_ITEMS}:
            self._select_page(key)

    def _focus_inspector_search(self) -> None:
        if self.win is not None and self.get_active_window() is not self.win:
            self.win.present()
        if self._active_page != "inspector":
            self._select_page("inspector")
        if self.page_inspector is not None:
            self.page_inspector.focus_search()

    def open_pid_inspector(self, pid: int) -> None:
        if self.page_inspector is not None:
            if self.page_inspector.mode != "live":
                self.page_inspector.set_mode("live", notify=False)
            self.page_inspector.select_pid(int(pid))
        self._select_page("inspector")

    @staticmethod
    def _build_keycap_group(combos: Sequence[Sequence[str]]) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        box.set_valign(Gtk.Align.CENTER)
        for c_idx, combo in enumerate(combos):
            if c_idx > 0:
                sep = Gtk.Label(label="/")
                sep.add_css_class("lsg-muted")
                sep.set_margin_start(2)
                sep.set_margin_end(2)
                box.append(sep)
            for k_idx, key_name in enumerate(combo):
                if k_idx > 0:
                    plus = Gtk.Label(label="+")
                    plus.add_css_class("lsg-muted")
                    box.append(plus)
                cap = Gtk.Label(label=key_name)
                cap.add_css_class("lsg-keycap")
                cap.set_valign(Gtk.Align.CENTER)
                box.append(cap)
        return box

    def _on_shortcuts_close_request(self, _win: Gtk.Window) -> bool:
        self._shortcuts_win = None
        return False

    def _show_shortcuts(self) -> None:
        if self._shortcuts_win is not None:
            self._shortcuts_win.present()
            return

        win = Gtk.Window(application=self, title="Keyboard shortcuts")
        win.add_css_class("lsg-window")
        win.set_default_size(520, 560)
        if self.win is not None:
            win.set_transient_for(self.win)
            win.set_destroy_with_parent(True)

        header = Gtk.HeaderBar()
        header.add_css_class("lsg-header")
        header_title = Gtk.Label(label="Keyboard shortcuts")
        header_title.add_css_class("title")
        header_title.set_ellipsize(Pango.EllipsizeMode.END)
        header_title.set_single_line_mode(True)
        header.set_title_widget(header_title)
        win.set_titlebar(header)

        esc_ctrl = Gtk.ShortcutController()
        esc_ctrl.set_scope(Gtk.ShortcutScope.LOCAL)
        esc_ctrl.add_shortcut(
            Gtk.Shortcut.new(
                Gtk.ShortcutTrigger.parse_string("Escape"),
                Gtk.CallbackAction.new(lambda *_: (win.close(), True)[1]),
            )
        )
        win.add_controller(esc_ctrl)
        win.connect("close-request", self._on_shortcuts_close_request)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_hexpand(True)
        scroll.set_vexpand(True)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        body.set_margin_top(18)
        body.set_margin_bottom(18)
        body.set_margin_start(22)
        body.set_margin_end(22)

        key_col_group = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        groups: list[tuple[str, list[tuple[Sequence[Sequence[str]], str]]]] = [
            (
                "General",
                [
                    ((("Ctrl", "R"), ("F5",)), "Refresh readings"),
                    ((("Ctrl", ","),), "Open Settings"),
                    ((("Ctrl", "F"),), "Focus process search"),
                    ((("Ctrl", "?"), ("F1",)), "Show keyboard shortcuts"),
                    ((("Ctrl", "W"),), "Close window"),
                    ((("Ctrl", "Q"),), "Quit"),
                ],
            ),
            (
                "Pages",
                [
                    ((("Alt", str(idx)),), f"Open {title}")
                    for idx, (_key, title, _icon) in enumerate(NAV_ITEMS, start=1)
                ],
            ),
            (
                "Process lists",
                [
                    ((("Menu",), ("Shift", "F10")), "Open process menu (or right-click a row)"),
                ],
            ),
        ]

        for group_title, items in groups:
            sec = make_section(group_title, spacing=10)
            rows_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            for idx, (combos, desc) in enumerate(items):
                row = WrapRow(12)
                if idx < len(items) - 1:
                    row.add_css_class("lsg-row-sep")
                keys = self._build_keycap_group(combos)
                key_col_group.add_widget(keys)
                lbl = Gtk.Label(label=desc)
                lbl.set_xalign(0.0)
                lbl.set_valign(Gtk.Align.CENTER)
                lbl.set_hexpand(True)
                lbl.set_wrap(True)
                lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
                row.append(keys)
                row.append(lbl)
                rows_box.append(row)
            sec.box.append(rows_box)
            body.append(sec.box)

        scroll.set_child(body)
        win.set_child(scroll)
        self._shortcuts_win = win
        win.present()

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

    def _ensure_contrast_watchers(self, display: Gdk.Display) -> None:
        if self._gtk_settings is None:
            settings = Gtk.Settings.get_for_display(display)
            if settings is None:
                settings = Gtk.Settings.get_default()
            if settings is not None:
                self._gtk_settings = settings
                self._gtk_theme_handler_id = settings.connect(
                    "notify::gtk-theme-name",
                    self._on_contrast_setting_changed,
                )
        if self._a11y_settings is None:
            a11y = _open_a11y_settings()
            if a11y is not None:
                self._a11y_settings = a11y
                a11y.get_boolean("high-contrast")
                self._a11y_contrast_handler_id = a11y.connect(
                    "changed::high-contrast",
                    self._on_contrast_setting_changed,
                )

    def _disconnect_contrast_watchers(self) -> None:
        if self._gtk_settings is not None and self._gtk_theme_handler_id is not None:
            self._gtk_settings.disconnect(self._gtk_theme_handler_id)
        self._gtk_settings = None
        self._gtk_theme_handler_id = None
        if self._a11y_settings is not None and self._a11y_contrast_handler_id is not None:
            self._a11y_settings.disconnect(self._a11y_contrast_handler_id)
        self._a11y_settings = None
        self._a11y_contrast_handler_id = None

    def _desired_palette(self) -> Palette:
        high_contrast = False
        if self._a11y_settings is not None:
            high_contrast = bool(self._a11y_settings.get_boolean("high-contrast"))
        theme_name: str | None = None
        if self._gtk_settings is not None:
            theme_name = self._gtk_settings.get_property("gtk-theme-name")
        return choose_palette(high_contrast=high_contrast, theme_name=theme_name)

    def _apply_palette(self, palette: Palette, *, force_reload: bool = False) -> None:
        changed = palette != active_palette()
        set_active_palette(palette)
        if self._palette_provider is not None and (changed or force_reload):
            pal_css = palette_css(palette)
            if hasattr(self._palette_provider, "load_from_string"):
                self._palette_provider.load_from_string(pal_css)
            else:
                self._palette_provider.load_from_data(pal_css.encode("utf-8"))
        if changed:
            _redraw_drawing_areas(self.win)

    def _on_contrast_setting_changed(self, *_args: Any) -> None:
        self._apply_palette(self._desired_palette(), force_reload=False)

    def _load_css(self) -> None:
        display = Gdk.Display.get_default()
        if display is None:
            return
        repo_icons = Path(__file__).resolve().parents[3] / "packaging" / "icons"
        theme = Gtk.IconTheme.get_for_display(display)
        if not theme.has_icon("lsg") and repo_icons.is_dir():
            theme.add_search_path(str(repo_icons))

        self._ensure_contrast_watchers(display)

        if self._palette_provider is None:
            self._palette_provider = Gtk.CssProvider()
            Gtk.StyleContext.add_provider_for_display(
                display, self._palette_provider, Gtk.STYLE_PROVIDER_PRIORITY_USER - 1
            )
        self._apply_palette(self._desired_palette(), force_reload=True)

        css_path = user_css_file()
        if not css_path.is_file():
            css_path = Path(__file__).with_name("default.css")
        if css_path.is_file():
            if self._css_provider is None:
                self._css_provider = Gtk.CssProvider()
                Gtk.StyleContext.add_provider_for_display(
                    display, self._css_provider, Gtk.STYLE_PROVIDER_PRIORITY_USER
                )
            self._css_provider.load_from_path(str(css_path))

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
        bs = Gtk.Label(label=f"v{__version__}")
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
        hint.add_css_class("lsg-muted")
        hint.set_xalign(0.0)
        hint.set_wrap(True)
        hint.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        hint.set_margin_start(6)
        hint.set_margin_bottom(4)
        sidebar.append(hint)
        return sidebar

    def _show_guard_mode(self, refused: bool) -> None:
        if self.guard_hint:
            self.guard_hint.set_text("Actions blocked (observe-only)" if refused else "Actions allowed")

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
            sync_stack_motion(self.stack, 140)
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

    def _build_notices(self) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_top(14)
        box.set_margin_start(22)
        box.set_margin_end(22)
        box.set_visible(False)

        self.offline_notice = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.offline_notice.add_css_class("lsg-banner-info")
        off_dot = make_dot("WARN")
        off_dot.set_valign(Gtk.Align.START)
        off_dot.set_margin_top(5)
        self.offline_notice.append(off_dot)

        off_row = WrapRow(10)
        off_row.set_hexpand(True)
        off_txt = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        off_txt.set_hexpand(True)

        self.offline_title = Gtk.Label(label="The background service is not running")
        self.offline_title.add_css_class("lsg-card-title")
        self.offline_body = Gtk.Label(label="You are seeing the last saved readings.")
        self.offline_body.add_css_class("lsg-muted")
        self.offline_cmd = Gtk.Label(label=_START_SERVICE_CMD)
        self.offline_cmd.add_css_class("lsg-mono")
        self.offline_cmd.set_selectable(True)

        for lbl in (self.offline_title, self.offline_body, self.offline_cmd):
            lbl.set_xalign(0.0)
            lbl.set_wrap(True)
            lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            lbl.set_max_width_chars(42)
            off_txt.append(lbl)

        self.btn_copy_start_cmd = Gtk.Button(label="Copy command")
        self.btn_copy_start_cmd.add_css_class("lsg-btn")
        self.btn_copy_start_cmd.set_valign(Gtk.Align.CENTER)
        self.btn_copy_start_cmd.set_tooltip_text(f"Copy {_START_SERVICE_CMD} to the clipboard")
        self.btn_copy_start_cmd.connect("clicked", self._copy_start_command)

        off_row.append(off_txt)
        off_row.append(self.btn_copy_start_cmd)
        self.offline_notice.append(off_row)
        self.offline_notice.set_visible(False)
        box.append(self.offline_notice)

        self.error_notice = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.error_notice.add_css_class("lsg-banner-crit")
        err_dot = make_dot("CRIT")
        err_dot.set_valign(Gtk.Align.START)
        err_dot.set_margin_top(5)
        self.error_notice.append(err_dot)

        err_row = WrapRow(10)
        err_row.set_hexpand(True)
        err_txt = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        err_txt.set_hexpand(True)

        self.error_title = Gtk.Label(label="")
        self.error_title.add_css_class("lsg-card-title")
        self.error_body = Gtk.Label(label="")
        self.error_body.add_css_class("lsg-muted")

        for lbl in (self.error_title, self.error_body):
            lbl.set_xalign(0.0)
            lbl.set_wrap(True)
            lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            lbl.set_max_width_chars(44)
            err_txt.append(lbl)

        self.btn_dismiss_error = Gtk.Button(label="Dismiss")
        self.btn_dismiss_error.add_css_class("lsg-btn")
        self.btn_dismiss_error.set_valign(Gtk.Align.CENTER)
        self.btn_dismiss_error.set_tooltip_text("Dismiss this notice")
        self.btn_dismiss_error.connect("clicked", lambda *_: self._dismiss_error_notice())

        err_row.append(err_txt)
        err_row.append(self.btn_dismiss_error)
        self.error_notice.append(err_row)
        self.error_notice.set_visible(False)
        box.append(self.error_notice)
        return box

    def _sync_notices_visibility(self) -> None:
        if self.notices_box is None:
            return
        show = bool(
            (self.offline_notice is not None and self.offline_notice.get_visible())
            or (self.error_notice is not None and self.error_notice.get_visible())
        )
        self.notices_box.set_visible(show)

    def _copy_start_command(self, *_args: Any) -> None:
        if copy_to_clipboard(self.btn_copy_start_cmd, _START_SERVICE_CMD):
            self._set_toast("Copied command to clipboard", duration_sec=3.0)

    def _show_error_notice(self, kind: str, title: str, body: str, *, raw: str = "") -> None:
        self._error_kind = kind
        self._error_raw = raw
        if self.error_title is not None:
            self.error_title.set_text(title)
        if self.error_body is not None:
            self.error_body.set_text(body)
        if self.error_notice is not None:
            self.error_notice.set_visible(True)
        self._sync_notices_visibility()
        _announce_notice(self.error_notice, f"{title}. {body}", high=True)

    def _clear_error_notice(self) -> None:
        self._error_kind = None
        self._error_raw = None
        if self.error_notice is not None:
            self.error_notice.set_visible(False)
        self._sync_notices_visibility()

    def _dismiss_error_notice(self) -> None:
        if self._error_kind == "refresh" and self._error_raw is not None:
            self._dismissed_refresh_err = self._error_raw
        self._clear_error_notice()

    def do_activate(self) -> None:
        if self.win:
            self.win.present()
            tier, scopes = self._current_subscription()
            self._send_subscribe_async(tier, scopes, refresh_after=False)
            self._ensure_timer()
            self.trigger_refresh()
            return

        self._load_css()

        width, height, maximized = load_window_state()
        self.win = Gtk.ApplicationWindow(application=self, title="Linux System Guard")
        self.win.set_icon_name("lsg")
        self.win.add_css_class("lsg-window")
        self.win.set_default_size(width, height)
        if maximized:
            self.win.maximize()

        header = Gtk.HeaderBar()
        header.add_css_class("lsg-header")
        header_title = Gtk.Label(label="Linux System Guard")
        header_title.add_css_class("title")
        header_title.set_ellipsize(Pango.EllipsizeMode.END)
        header_title.set_single_line_mode(True)
        header.set_title_widget(header_title)

        btn_ref = Gtk.Button()
        btn_ref.add_css_class("lsg-btn")
        ref_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        ref_box.append(Gtk.Image.new_from_icon_name("view-refresh-symbolic"))
        ref_box.append(Gtk.Label(label="Refresh"))
        btn_ref.set_child(ref_box)
        btn_ref.set_tooltip_text("Refresh readings now")
        btn_ref.connect("clicked", lambda *_: self.trigger_refresh())
        header.pack_start(btn_ref)

        main_menu = Gio.Menu()
        menu_actions = Gio.Menu()
        menu_actions.append("Settings", "app.settings")
        menu_actions.append("Export report", "app.export")
        main_menu.append_section(None, menu_actions)
        menu_help = Gio.Menu()
        menu_help.append("Keyboard shortcuts", "app.shortcuts")
        main_menu.append_section(None, menu_help)

        self.btn_menu = Gtk.MenuButton()
        self.btn_menu.set_icon_name("open-menu-symbolic")
        self.btn_menu.set_menu_model(main_menu)
        self.btn_menu.add_css_class("lsg-menu-btn")
        self.btn_menu.set_tooltip_text("Main menu")
        self.btn_menu.update_property([Gtk.AccessibleProperty.LABEL], ["Main menu"])
        header.pack_end(self.btn_menu)

        self.btn_pause = Gtk.Button(label="Pause")
        self.btn_pause.add_css_class("lsg-btn")
        self.btn_pause.set_tooltip_text("Pause collecting readings and alerts")
        self.btn_pause.connect("clicked", self.on_toggle_pause)
        header.pack_end(self.btn_pause)
        self.win.set_titlebar(header)

        self.stack = Gtk.Stack()
        sync_stack_motion(self.stack, 140)
        self.stack.set_hexpand(True)
        self.stack.set_vexpand(True)

        toast_cb = lambda msg: self._set_toast(msg, duration_sec=3.0)
        self.page_overview = OverviewPage(self.cfg)
        self.page_hardware = HardwarePage(self.cfg)
        self.page_inspector = InspectorPage(
            on_mode_changed=self._on_inspector_mode_changed,
            on_toast=toast_cb,
        )
        self.page_protection = ProtectionPage()
        self.page_workloads = WorkloadsPage(
            self._run_action, request_ollama_unload, request_signal,
            on_open_settings=lambda: self._select_page("settings"),
            on_inspect_pid=self.open_pid_inspector,
            on_toast=toast_cb,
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
        self.notices_box = self._build_notices()
        right.append(self.notices_box)
        right.append(self.stack)

        sb_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        sb_box.add_css_class("lsg-statusbar")
        self.status_dot = make_dot("UNAVAILABLE")
        self.status_bar = Gtk.Label(label="Checking background service...")
        self.status_bar.add_css_class("lsg-num")
        self.status_bar.add_css_class("lsg-muted")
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

    def _save_window_geometry(self, win: Gtk.Window) -> None:
        if not isinstance(win, Gtk.Window):
            return
        width = win.get_property("default-width")
        height = win.get_property("default-height")
        maximized = bool(win.is_maximized())
        if not maximized and (width <= 0 or height <= 0):
            if width <= 0:
                width = win.get_width()
            if height <= 0:
                height = win.get_height()
        save_window_state(width, height, maximized)

    def _on_close_request(self, win: Gtk.ApplicationWindow) -> bool:
        self._save_window_geometry(win)
        self._stop_timers()
        self._pause_animations()
        self._send_subscribe_async(0, (), refresh_after=False, wait_briefly=True)
        if self._shortcuts_win is not None:
            sc_win = self._shortcuts_win
            self._shortcuts_win = None
            sc_win.destroy()
        if self.page_inspector is not None:
            self.page_inspector.cleanup_menus()
        if self.page_workloads is not None:
            self.page_workloads.cleanup_menus()
        self.win = None
        return False

    def do_shutdown(self) -> None:
        self._disconnect_contrast_watchers()
        display = Gdk.Display.get_default()
        if display is not None:
            for provider in (self._css_provider, self._palette_provider):
                if provider is not None:
                    Gtk.StyleContext.remove_provider_for_display(display, provider)
        self._css_provider = None
        self._palette_provider = None
        Gtk.Application.do_shutdown(self)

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

    def _default_status_text(self) -> str:
        if not self._has_rendered:
            return "Checking background service..."
        if not self._daemon_up:
            return "Background service not running, showing saved readings"
        if self._paused:
            return "Paused"
        return f"Live, updated {datetime.now().strftime('%H:%M:%S')}"

    def on_toggle_pause(self, *_: Any) -> None:
        if self._pause_busy:
            return
        resuming = self.btn_pause is not None and self.btn_pause.get_label() == "Resume"
        self._pause_busy = True
        if self.btn_pause is not None:
            self.btn_pause.set_sensitive(False)

        def toggle() -> tuple[bool, str]:
            live = query_daemon("status")
            if not live:
                return False, "The background service is not running"
            cmd = "resume" if live.get("paused") else "pause"
            resp = query_daemon(cmd)
            if not resp or not resp.get("ok"):
                err = str(resp.get("error") or "").strip() if isinstance(resp, dict) else ""
                return False, err or f"The background service did not accept the {cmd} request"
            return True, "Monitoring paused" if cmd == "pause" else "Monitoring resumed"

        def done() -> None:
            self._pause_busy = False
            if self.btn_pause is not None:
                self.btn_pause.set_sensitive(self._daemon_up)

        label = "Resuming monitoring..." if resuming else "Pausing monitoring..."
        self._run_action(toggle, label, on_done=done)

    def _run_action(
        self,
        fn: Callable[[], tuple[bool, str]],
        label: str,
        on_done: Callable[[], None] | None = None,
    ) -> None:
        self._set_toast(label, duration_sec=6.0)

        def worker() -> None:
            try:
                ok, msg = fn()
                ok = bool(ok)
                msg = str(msg or "")
            except Exception as exc:
                ok, msg = False, str(exc)
            GLib.idle_add(self._after_action, ok, msg, label, on_done)

        threading.Thread(target=worker, daemon=True).start()

    def _after_action(
        self,
        ok: bool,
        msg: str,
        label: str = "",
        on_done: Callable[[], None] | None = None,
    ) -> bool:
        if on_done is not None:
            on_done()
        if ok:
            self._clear_error_notice()
            self._set_toast(msg or "Done", duration_sec=4.5)
        else:
            self._toast_until = 0.0
            if self.status_bar is not None:
                self.status_bar.set_text(self._default_status_text())
                self.status_bar.set_tooltip_text(None)
            title, body = format_action_error(label, msg)
            self._show_error_notice("action", title, body, raw=msg)
        self.trigger_refresh()
        return False

    def _export_report(self, *_: Any) -> None:
        if self._export_busy:
            return
        self._export_busy = True
        if self._export_action is not None:
            self._export_action.set_enabled(False)
        if self.page_events is not None and hasattr(self.page_events, "btn_export"):
            self.page_events.btn_export.set_sensitive(False)
        out = Path.home() / "lsg-diagnostic-report.json"

        def do_export() -> tuple[bool, str]:
            res = run_command([sys.executable, "-m", "lsg.cli", "export", "--out", str(out)], timeout=10.0)
            if res.ok:
                return True, f"Exported diagnostic report to {out}"
            return False, res.error or res.stderr.strip() or f"exit code {res.returncode}"

        def done() -> None:
            self._export_busy = False
            if self._export_action is not None:
                self._export_action.set_enabled(True)
            if self.page_events is not None and hasattr(self.page_events, "btn_export"):
                self.page_events.btn_export.set_sensitive(True)

        self._run_action(do_export, "Exporting diagnostic report...", on_done=done)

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
        now_mono = GLib.get_monotonic_time() / 1_000_000.0
        if self.status_bar and now_mono >= self._toast_until:
            self.status_bar.set_text("Could not refresh readings")
            self.status_bar.set_tooltip_text(None)
        if self._error_kind != "action" and self._dismissed_refresh_err != msg:
            already_shown = (
                self._error_kind == "refresh"
                and self._error_raw == msg
                and self.error_notice is not None
                and self.error_notice.get_visible()
            )
            if not already_shown:
                title, body = format_refresh_error(msg)
                self._show_error_notice("refresh", title, body, raw=msg)
        return False

    def _render_all(self, data: dict[str, Any]) -> bool:
        self._busy = False
        daemon_up = bool(data["daemon_up"])
        paused = bool(data["paused"])
        self._daemon_up = daemon_up
        self._paused = paused
        self._has_rendered = True
        self._dismissed_refresh_err = None

        if self._error_kind == "refresh":
            self._clear_error_notice()

        if self.offline_notice is not None:
            was_visible = self.offline_notice.get_visible()
            self.offline_notice.set_visible(not daemon_up)
            self._sync_notices_visibility()
            if not daemon_up and not was_visible:
                _announce_notice(
                    self.offline_notice,
                    "The background service is not running. You are seeing the last saved readings.",
                )

        if self.btn_pause:
            self.btn_pause.set_label("Resume" if paused else "Pause")
            if not daemon_up:
                self.btn_pause.set_tooltip_text("Pause monitoring (background service is not running)")
            elif paused:
                self.btn_pause.set_tooltip_text("Resume collecting readings and alerts")
            else:
                self.btn_pause.set_tooltip_text("Pause collecting readings and alerts")
            self.btn_pause.set_sensitive(daemon_up and not self._pause_busy)

        if self.status_dot:
            update_dot(self.status_dot, "WARN" if (paused or not daemon_up) else "OK")

        now_mono = GLib.get_monotonic_time() / 1_000_000.0
        if self.status_bar and now_mono >= self._toast_until:
            self.status_bar.set_text(self._default_status_text())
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
