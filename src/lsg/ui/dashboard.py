"""The dashboard window of Linux System Guard."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Sequence

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from lsg import __version__
from lsg.collectors.swap import read_swap
from lsg.common.client import query_daemon
from lsg.common.config import ConfigError, load_config
from lsg.common.logging import configure_logging
from lsg.common.paths import user_css_file, window_state_file
from lsg.common.runner import run_command
from lsg.protection.audit import run_protection_audit
from lsg.recovery.tracker import read_boot_id
from lsg.storage.db import Storage
from lsg.ui import words
from lsg.ui.events import EventsPage
from lsg.ui.hardware import HardwarePage
from lsg.ui.overview import OverviewPage
from lsg.ui.processes import ProcessesPage
from lsg.ui.protection import ProtectionPage
from lsg.ui.recovery import RecoveryPage
from lsg.ui.settings import SettingsPage
from lsg.ui.widgets import Page, announce, copy_text
from lsg.ui.workloads import WorkloadsPage
from lsg.workloads.manager import (
    action_refusals,
    classify_gpu_process,
    request_ollama_unload,
    request_signal,
    snapshot_workloads,
)

APP_ID = "dev.nishant.LSG"
APP_TITLE = "Linux System Guard"
APP_NAME = "System Guard"
WEBSITE = "https://github.com/nishant-dd-24/lsg"
START_COMMAND = "systemctl --user start lsg.service"
NARROW = "max-width: 720sp"

NAV_ITEMS = (
    ("overview", "Overview", "computer-symbolic"),
    ("hardware", "Hardware", "power-profile-performance-symbolic"),
    ("processes", "Processes", "view-list-symbolic"),
    ("protection", "Protection", "security-high-symbolic"),
    ("workloads", "Workloads", "package-x-generic-symbolic"),
    ("recovery", "Recovery", "system-reboot-symbolic"),
    ("events", "Event History", "document-open-recent-symbolic"),
    ("settings", "Settings", "preferences-system-symbolic"),
)
CHART_METRICS = ("cpu.temp_c", "cpu.util_pct", "gpu.temp_c", "gpu.util_pct", "gpu.vram_pct", "memory.used_pct", "swap.used_pct")
SHORTCUTS = (
    ("General", (
        ("<Control>f", "Search processes"),
        ("<Control>comma", "Open settings"),
        ("<Control>r F5", "Read everything again now"),
        ("<Control>question F1", "Show these shortcuts"),
        ("<Control>w", "Close the window"),
        ("<Control>q", "Quit"),
    )),
    ("Pages", tuple((f"<Alt>{i}", title) for i, (_, title, _) in enumerate(NAV_ITEMS, 1))),
    ("Lists of Programs", (("Menu <Shift>F10", "Open the menu of the selected program"),)),
)

DEFAULT_WINDOW_WIDTH = 1100
DEFAULT_WINDOW_HEIGHT = 720
MIN_WINDOW_WIDTH = 360
MIN_WINDOW_HEIGHT = 294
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


# ---------------------------------------------------------------- what went wrong, in words


_FAILED = {
    "Pausing": "Could Not Pause Monitoring",
    "Resuming": "Could Not Resume Monitoring",
    "Exporting": "Could Not Export the Report",
    "Unloading": "Could Not Unload {}",
    "Stopping": "Could Not Stop {}",
    "Killing": "Could Not Kill {}",
    "Checking": "{} Was Not Killed",
}


def explain_action_error(label: str, message: str) -> tuple[str, str]:
    """A heading and an explanation for an action that failed."""
    doing, _, target = label.rstrip(".").partition(" ")
    heading = _FAILED.get(doing, "That Did Not Work").format(target)
    reason = message.strip()
    for prefix in ("Action error:", "Refused:", "Export failed:"):
        reason = reason.removeprefix(prefix).strip()
    low = reason.lower()
    if "observe-only" in low or "observe_only" in low:
        return heading, "Observe-only mode blocks this. You can turn it off in Settings."
    if "ollama unload is not allowed" in low:
        return heading, "Unloading AI models is turned off. You can allow it in Settings."
    if "cannot verify permissions" in low or "config error" in low:
        return heading, "Your settings file could not be read, so actions are blocked. Fix the file, or save again in Settings."
    if "protected" in low:
        return heading, "It is part of your desktop session or the system, so it cannot be stopped from here."
    if "unable to verify process identity" in low or "already ended" in low:
        return heading, "It had already ended, so nothing was sent to it."
    if "denied/cancelled" in low:
        return heading, "The administrator prompt was cancelled or refused. Try again and confirm it."
    if "background service is not running" in low or "daemon offline" in low:
        return heading, f"The background service is not running. Start it with: {START_COMMAND}"
    if doing == "Unloading":
        if "refused" in low or "errno 111" in low:
            return heading, "Ollama did not accept the connection. Check that it is running, then try again."
        if "timed out" in low or "timeout" in low:
            return heading, "Ollama did not answer in time. Try again in a moment."
        reason = reason.split(": ", 1)[-1]
        return heading, f"{words.sentence(reason)} Check that Ollama is running, then try again."
    if doing == "Exporting":
        if "timed out" in low or "timeout" in low:
            return heading, "It took too long. Try again in a moment."
        if "permission denied" in low:
            return heading, "Your home folder does not allow writing lsg-diagnostic-report.json. Check its permissions."
        return heading, f"{words.sentence(reason)} Check that your home folder can be written to, then try again."
    return heading, words.sentence(reason) or "No reason was given. Try again."


def explain_refresh_error(message: str) -> str:
    """One line for the banner shown when the latest readings could not be loaded."""
    reason, low = message.strip(), message.lower()
    if "permission" in low or "denied" in low:
        why = "permission was denied"
    elif any(part in low for part in ("database", "sqlite", "locked", "disk i/o")):
        why = "the saved readings could not be opened"
    elif "config" in low or "toml" in low:
        why = "your settings file could not be read"
    else:
        return f"The latest readings could not be loaded: {reason}" if reason else "The latest readings could not be loaded"
    return f"The latest readings could not be loaded, because {why} ({reason})"


# ---------------------------------------------------------------- reading


def subscription_for_page(page: str, mode: str = "live") -> tuple[int, list[str]]:
    """How much detail the daemon should collect while a page is open: its tier and scopes."""
    if page == "hardware":
        return 2, ["hardware"]
    if page == "processes" and mode == "live":
        return 2, ["hardware", "tasks"]
    return 1, []


class Reader:
    """Collects a snapshot for the open page. Checks that start other programs are not repeated every second."""

    AUDIT_SECONDS = 30.0
    WORKLOAD_SECONDS = 3.0
    SWAP_SECONDS = 3.0

    def __init__(self) -> None:
        self._kept: dict[str, tuple[float, Any]] = {}
        self._all_events: tuple[Any, list[dict[str, Any]]] = (None, [])

    def forget(self) -> None:
        self._kept.clear()

    def _keep(self, name: str, seconds: float, read: Callable[[], Any]) -> Any:
        kept = self._kept.get(name)
        if kept is None or time.monotonic() - kept[0] >= seconds:
            self._kept[name] = kept = (time.monotonic(), read())
        return kept[1]

    def read(self, page: str, cfg: dict[str, Any]) -> dict[str, Any]:
        status = query_daemon("status")
        if status:
            data = self._from_daemon(status, page)
        else:
            with Storage() as storage:
                data = {
                    "daemon_up": False, "paused": False, "deep": None, "boot_id": read_boot_id(), "procmon_connected": False, "started_at": None,
                    "readings": storage.latest_readings(),
                    "events": storage.recent_events(limit=1000 if page == "events" else 100),
                    "recovery": storage.get_state("last_recovery_report"),
                    "series": storage.recent_series_batch(CHART_METRICS, limit=60),
                }
        target = cfg["protection"]["target_sysrq"]
        data["audit"] = self._keep(f"audit {target}", self.AUDIT_SECONDS, lambda: run_protection_audit(target_sysrq=target))
        data["swap"] = self._keep("swap", self.SWAP_SECONDS, read_swap) if page == "hardware" else {}
        on_workloads = page == "workloads"
        data["workloads"] = self._keep("workloads", self.WORKLOAD_SECONDS, snapshot_workloads) if on_workloads else {}
        data["action_refusals"] = action_refusals() if on_workloads else {}
        return data

    def _from_daemon(self, status: dict[str, Any], page: str) -> dict[str, Any]:
        events = (query_daemon("events", {"limit": 100}) or {}).get("events", [])
        data = {
            "daemon_up": True,
            "paused": bool(status.get("paused")),
            "deep": status.get("deep"),
            "boot_id": status.get("boot_id"),
            "started_at": status.get("started_at"),
            "procmon_connected": bool(status.get("procmon_connected")),
            "readings": status.get("readings", {}),
            "events": events,
            "recovery": status.get("recovery_report"),
            "series": (query_daemon("series", {"metrics": list(CHART_METRICS), "limit": 60}) or {}).get("series", {}),
        }
        if page == "events":
            # The full history is a few megabytes, so it is only asked for again when something new happened
            newest = events[0].get("id") if events else None
            if newest != self._all_events[0]:
                self._all_events = newest, (query_daemon("events", {"limit": 1000}, timeout=5.0) or {}).get("events", events)
            data["all_events"] = self._all_events[1]
        return data


# ---------------------------------------------------------------- window


class LsgDashboardApp(Adw.Application):
    def __init__(self) -> None:
        super().__init__(application_id=APP_ID)
        self.cfg = load_config()
        self.win: Adw.ApplicationWindow | None = None
        self.pages: dict[str, Page] = {}
        self.page = NAV_ITEMS[0][0]
        self.data: dict[str, Any] | None = None
        self._reader = Reader()
        self._client_id = str(uuid.uuid4())
        self._reading = self._read_again = False
        self._timer: tuple[int, int] | None = None  # source id and its interval
        self._heartbeat: int | None = None
        self._pause_busy = self._export_busy = False
        self._shortcuts: Gtk.ShortcutsWindow | None = None
        self._styles: list[Gtk.CssProvider] = []

    # -- actions

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        for name, handler, keys in (
            ("quit", lambda: self._quit(), ("<Control>q",)),
            ("close", lambda: self._close_active(), ("<Control>w",)),
            ("refresh", lambda: self._refresh_now(), ("<Control>r", "F5")),
            ("settings", lambda: self.open_page("settings"), ("<Control>comma",)),
            ("search", lambda: self._search_processes(), ("<Control>f",)),
            ("shortcuts", lambda: self._show_shortcuts(), ("<Control>question", "<Control><Shift>question", "<Control><Shift>slash", "F1")),
            ("about", lambda: self._show_about(), ()),
            ("pause", lambda: self.set_paused(True), ()),
            ("resume", lambda: self.set_paused(False), ()),
            ("export", lambda: self.export_report(), ()),
        ):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda _action, _param, run=handler: run())
            self.add_action(action)
            self.set_accels_for_action(f"app.{name}", list(keys))
        page = Gio.SimpleAction.new("page", GLib.VariantType.new("s"))
        page.connect("activate", lambda _action, key: self.open_page(key.get_string()))
        self.add_action(page)
        for place, (key, _, _) in enumerate(NAV_ITEMS, 1):
            self.set_accels_for_action(f"app.page::{key}", [f"<Alt>{place}"])
        self._sync_actions()

    def _sync_actions(self) -> None:
        """Offer Pause or Resume, whichever applies, and nothing that is already running."""
        up = bool(self.data and self.data["daemon_up"])
        paused = bool(self.data and self.data["paused"])
        self.lookup_action("pause").set_enabled(up and not paused and not self._pause_busy)
        self.lookup_action("resume").set_enabled(up and paused and not self._pause_busy)
        self.lookup_action("export").set_enabled(not self._export_busy)

    def _quit(self) -> None:
        if self.win is not None:
            self.win.close()
        self.quit()

    def _close_active(self) -> None:
        active = self.get_active_window()
        if active is not None:
            active.close()

    # -- building

    def do_activate(self) -> None:
        if self.win is None:
            self._load_styles()
            self._follow_clock_format()
            self._build_window()
        self.win.present()
        self._watch()

    def _load_styles(self) -> None:
        display = Gdk.Display.get_default()
        icons = Path(__file__).resolve().parents[3] / "packaging" / "icons"
        theme = Gtk.IconTheme.get_for_display(display)
        if not theme.has_icon("lsg") and icons.is_dir():
            theme.add_search_path(str(icons))
        for path, priority in (
            (Path(__file__).with_name("style.css"), Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION),
            (user_css_file(), Gtk.STYLE_PROVIDER_PRIORITY_USER),
        ):
            if path.is_file():
                provider = Gtk.CssProvider()
                provider.load_from_path(str(path))
                Gtk.StyleContext.add_provider_for_display(display, provider, priority)
                self._styles.append(provider)

    def _follow_clock_format(self) -> None:
        source = Gio.SettingsSchemaSource.get_default()
        schema = source.lookup("org.gnome.desktop.interface", True) if source is not None else None
        if schema is not None and schema.has_key("clock-format"):
            self._desktop = Gio.Settings.new_full(schema, None, None)
            words.use_twelve_hour_clock(self._desktop.get_string("clock-format") == "12h")

    def _build_window(self) -> None:
        width, height, maximized = load_window_state()
        self.win = win = Adw.ApplicationWindow(
            application=self, title=APP_TITLE, icon_name="lsg", default_width=width, default_height=height,
            width_request=MIN_WINDOW_WIDTH, height_request=MIN_WINDOW_HEIGHT,
        )
        if maximized:
            win.maximize()
        self.split = Adw.NavigationSplitView(min_sidebar_width=190, max_sidebar_width=240, sidebar_width_fraction=0.18)
        self.split.set_sidebar(Adw.NavigationPage(child=self._build_sidebar(), title=APP_NAME))
        self.content = Adw.NavigationPage(child=self._build_content(), title=NAV_ITEMS[0][1])
        self.split.set_content(self.content)
        self.toasts = Adw.ToastOverlay(child=self.split)
        win.set_content(self.toasts)

        narrow = Adw.Breakpoint.new(Adw.BreakpointCondition.parse(NARROW))
        narrow.add_setter(self.split, "collapsed", True)
        narrow.connect("apply", lambda *_: self._set_narrow(True))
        narrow.connect("unapply", lambda *_: self._set_narrow(False))
        win.add_breakpoint(narrow)

        win.connect("notify::visible", self._visibility_changed)
        win.connect("notify::suspended", self._visibility_changed)
        win.connect("close-request", self._closing)
        self.open_page(self.page, show=False)

    def _build_sidebar(self) -> Gtk.Widget:
        self.nav = Gtk.ListBox(css_classes=["navigation-sidebar"])
        for _, title, icon in NAV_ITEMS:
            line = Gtk.Box(spacing=12)
            line.append(Gtk.Image(icon_name=icon, accessible_role=Gtk.AccessibleRole.PRESENTATION))
            line.append(Gtk.Label(label=title, xalign=0.0))
            self.nav.append(line)
        self.nav.connect("row-activated", lambda _list, row: self.open_page(NAV_ITEMS[row.get_index()][0]))

        menu = Gio.Menu()
        first, second, third = Gio.Menu(), Gio.Menu(), Gio.Menu()
        for title, action in (("Pause Monitoring", "app.pause"), ("Resume Monitoring", "app.resume")):
            item = Gio.MenuItem.new(title, action)
            item.set_attribute_value("hidden-when", GLib.Variant("s", "action-disabled"))
            first.append_item(item)
        second.append("Export Report", "app.export")
        third.append("Keyboard Shortcuts", "app.shortcuts")
        third.append(f"About {APP_NAME}", "app.about")
        for section in (first, second, third):
            menu.append_section(None, section)
        self.menu_button = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu, primary=True, tooltip_text="Main Menu")
        header = Adw.HeaderBar()
        header.pack_end(self.menu_button)
        view = Adw.ToolbarView(content=Gtk.ScrolledWindow(child=self.nav, hscrollbar_policy=Gtk.PolicyType.NEVER))
        view.add_top_bar(header)
        return view

    def _build_content(self) -> Gtk.Widget:
        self.pages = {
            "overview": OverviewPage(self.open_page),
            "hardware": HardwarePage(),
            "processes": ProcessesPage(self.toast, self._mode_changed),
            "protection": ProtectionPage(),
            "workloads": WorkloadsPage(
                self.run_action, request_ollama_unload, request_signal, classify_gpu_process,
                self.open_page, self.open_pid, self.toast,
            ),
            "recovery": RecoveryPage(self.open_session, self.open_page),
            "events": EventsPage(),
            "settings": SettingsPage(self.cfg, self._settings_saved, self.toast),
        }
        self.header = Adw.HeaderBar()
        self.title = Adw.WindowTitle()
        self.stack = Gtk.Stack(hhomogeneous=False, vhomogeneous=False, hexpand=True, vexpand=True)
        for key, page in self.pages.items():
            self.stack.add_named(page.root, key)
            for button in reversed(page.header_buttons):
                self.header.pack_end(button)

        self.offline = Adw.Banner(title="The background service is not running, so nothing here is being updated", button_label="Copy Start Command")
        self.offline.set_tooltip_text(START_COMMAND)
        self.offline.connect("button-clicked", lambda *_: self._copy_start_command())
        self.paused = Adw.Banner(title="Monitoring is paused", button_label="Resume")
        self.paused.connect("button-clicked", lambda *_: self.set_paused(False))
        self.unreadable = Adw.Banner(button_label="Try Again")
        self.unreadable.connect("button-clicked", lambda *_: self._refresh_now())
        view = Adw.ToolbarView(content=self.stack)
        for bar in (self.header, self.offline, self.paused, self.unreadable):
            view.add_top_bar(bar)
        return view

    def _set_narrow(self, narrow: bool) -> None:
        for page in self.pages.values():
            page.set_narrow(narrow)

    # -- moving around

    def open_page(self, key: str, *, show: bool = True) -> None:
        place = next((i for i, (name, _, _) in enumerate(NAV_ITEMS) if name == key), None)
        if place is None:
            return
        self.page, page, title = key, self.pages[key], NAV_ITEMS[place][1]
        self.nav.select_row(self.nav.get_row_at_index(place))
        self.title.set_title(title)
        self.header.set_title_widget(page.title_widget or self.title)
        self.content.set_title(title)
        for name, other in self.pages.items():
            for button in other.header_buttons:
                button.set_visible(name == key)
        if self.data is not None:
            page.update(self.data, self.cfg)
        page.shown()
        self.stack.set_visible_child_name(key)
        if show:
            self.split.set_show_content(True)
            self._watch()

    def open_pid(self, pid: int) -> None:
        self.open_page("processes")
        self.pages["processes"].open_pid(pid)

    def open_session(self, boot_id: str) -> None:
        self.open_page("processes")
        self.pages["processes"].open_session(boot_id)

    def _search_processes(self) -> None:
        self.win.present()
        self.open_page("processes")
        self.pages["processes"].focus_search()

    def _mode_changed(self) -> None:
        if self.page == "processes" and self.win is not None:
            self._watch()

    # -- telling the user

    def toast(self, text: str) -> None:
        self.toasts.add_toast(Adw.Toast(use_markup=False, title=text, timeout=4))
        if (Adw.get_major_version(), Adw.get_minor_version()) < (1, 6):  # later versions read it out themselves
            announce(self.toasts, text)

    @staticmethod
    def _reveal(banner: Adw.Banner, shown: bool) -> None:
        if shown and not banner.get_revealed():
            announce(banner, banner.get_title())
        banner.set_revealed(shown)

    def _copy_start_command(self) -> None:
        copy_text(self.win, START_COMMAND)
        self.toast("Copied the command. Paste it into a terminal.")

    def _show_about(self) -> None:
        about = Adw.AboutDialog(
            application_name=APP_NAME, application_icon="lsg", version=__version__, website=WEBSITE, issue_url=f"{WEBSITE}/issues",
            license_type=Gtk.License.MIT_X11, comments="Watches this computer's heat, memory, disks and graphics card.",
        )
        about.present(self.win)

    def _show_shortcuts(self) -> None:
        if self._shortcuts is None:
            groups = "".join(
                f'<child><object class="GtkShortcutsGroup"><property name="title">{GLib.markup_escape_text(title)}</property>'
                + "".join(
                    '<child><object class="GtkShortcutsShortcut">'
                    f'<property name="accelerator">{GLib.markup_escape_text(keys)}</property>'
                    f'<property name="title">{GLib.markup_escape_text(does)}</property></object></child>'
                    for keys, does in shortcuts
                )
                + "</object></child>"
                for title, shortcuts in SHORTCUTS
            )
            builder = Gtk.Builder.new_from_string(
                '<interface><object class="GtkShortcutsWindow" id="window"><property name="modal">True</property><child>'
                f'<object class="GtkShortcutsSection"><property name="section-name">all</property>{groups}</object>'
                "</child></object></interface>", -1,
            )
            self._shortcuts = builder.get_object("window")
            self._shortcuts.set_transient_for(self.win)
            self._shortcuts.set_hide_on_close(True)
        self._shortcuts.present()

    # -- doing

    def run_action(self, action: Callable[[], tuple[bool, str]], label: str, done: Callable[[], None] | None = None) -> None:
        """Run something slow away from the window, then say how it went."""

        def work() -> None:
            try:
                ok, message = action()
            except Exception as exc:
                ok, message = False, str(exc)
            GLib.idle_add(self._action_done, bool(ok), str(message or ""), label, done)

        threading.Thread(target=work, daemon=True).start()

    def _action_done(self, ok: bool, message: str, label: str, done: Callable[[], None] | None) -> bool:
        if done is not None:
            done()
        if self.win is None:
            return False
        if ok:
            self.toast(message or "Done")
        else:
            heading, body = explain_action_error(label, message)
            dialog = Adw.AlertDialog(heading=heading, body=body)
            dialog.add_response("close", "Close")
            dialog.present(self.win)
        self._refresh_now()
        return False

    def set_paused(self, paused: bool) -> None:
        if self._pause_busy:
            return
        self._pause_busy = True
        self._sync_actions()
        cmd = "pause" if paused else "resume"

        def ask() -> tuple[bool, str]:
            reply = query_daemon(cmd)
            if not reply:
                return False, "The background service is not running"
            if not reply.get("ok"):
                return False, str(reply.get("error") or "") or f"The background service did not accept the {cmd} request"
            return True, "Monitoring paused" if paused else "Monitoring resumed"

        def done() -> None:
            self._pause_busy = False
            self._sync_actions()

        self.run_action(ask, "Pausing monitoring..." if paused else "Resuming monitoring...", done)

    def export_report(self) -> None:
        if self._export_busy:
            return
        self._export_busy = True
        self._sync_actions()
        target = Path.home() / "lsg-diagnostic-report.json"

        def export() -> tuple[bool, str]:
            result = run_command([sys.executable, "-m", "lsg.cli", "export", "--out", str(target)], timeout=10.0)
            return result.ok, f"Report saved to {target}" if result.ok else result.error or result.stderr.strip() or f"exit code {result.returncode}"

        def done() -> None:
            self._export_busy = False
            self._sync_actions()

        self.run_action(export, "Exporting diagnostic report...", done)

    def _settings_saved(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self._refresh_now()

    # -- reading, only while someone can see it

    def is_watched(self) -> bool:
        return self.win is not None and self.win.get_visible() and not self.win.is_suspended()

    def _subscription(self) -> tuple[int, list[str]]:
        return subscription_for_page(self.page, self.pages["processes"].mode)

    def _subscribe(self, tier: int, scopes: Sequence[str], *, then_refresh: bool = False, wait: float = 0.0) -> None:
        request = {"client_id": self._client_id, "tier": tier, "scopes": list(scopes)}

        def work() -> None:
            query_daemon("subscribe", request, timeout=2.0 if tier else 0.5)
            if then_refresh:
                GLib.idle_add(lambda: (self.refresh(), False)[1])

        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        if wait:
            thread.join(wait)

    def _watch(self) -> None:
        """Ask the daemon for what the open page needs and keep reading it."""
        if not self.is_watched():
            return
        tier, scopes = self._subscription()
        interval = 1000 if tier >= 2 else 1500
        if self._timer is None or self._timer[1] != interval:
            if self._timer is not None:
                GLib.source_remove(self._timer[0])
            self._timer = GLib.timeout_add(interval, lambda: (self.refresh(), True)[1]), interval
        if self._heartbeat is None:
            self._heartbeat = GLib.timeout_add_seconds(5, lambda: (self._subscribe(*self._subscription()), True)[1])
        self._subscribe(tier, scopes, then_refresh=True)

    def _stop_watching(self, *, wait: float = 0.0) -> None:
        if self._timer is not None:
            GLib.source_remove(self._timer[0])
            self._timer = None
        if self._heartbeat is not None:
            GLib.source_remove(self._heartbeat)
            self._heartbeat = None
        self._subscribe(0, (), wait=wait)

    def _visibility_changed(self, *_args: Any) -> None:
        if self.is_watched():
            self._watch()
        elif self._timer is not None:
            self._stop_watching()

    def _refresh_now(self) -> None:
        self._reader.forget()
        self.refresh()

    def refresh(self) -> None:
        if self._reading or self.win is None:
            self._read_again = self._reading
            return
        self._reading, page, cfg = True, self.page, self.cfg

        def work() -> None:
            try:
                data = self._reader.read(page, cfg)
            except Exception as exc:
                GLib.idle_add(self.show_unreadable, str(exc))
            else:
                GLib.idle_add(self.show_data, data, page)

        threading.Thread(target=work, daemon=True).start()

    def _finished_reading(self) -> None:
        self._reading = False
        if self._read_again:
            self._read_again = False
            self.refresh()

    def show_unreadable(self, message: str) -> bool:
        if self.win is not None:
            self.unreadable.set_title(explain_refresh_error(message))
            self._reveal(self.unreadable, True)
        self._finished_reading()
        return False

    def show_data(self, data: dict[str, Any], page: str | None = None) -> bool:
        """Show a snapshot. One read for a page that has since been left has too little for the new one."""
        if self.win is not None:
            self._reveal(self.unreadable, False)
            if page in (None, self.page):
                self.data = data
                self._sync_actions()
                self._reveal(self.offline, not data["daemon_up"])
                self._reveal(self.paused, data["daemon_up"] and data["paused"])
                self.pages[self.page].update(data, self.cfg)
            else:
                self._read_again = True
        self._finished_reading()
        return False

    # -- closing

    def _closing(self, win: Adw.ApplicationWindow) -> bool:
        width, height = win.get_default_size()
        save_window_state(width, height, win.is_maximized())
        self._stop_watching(wait=0.15)
        if self._shortcuts is not None:
            self._shortcuts.destroy()
            self._shortcuts = None
        self.win, self.data = None, None
        return False

    def do_shutdown(self) -> None:
        display = Gdk.Display.get_default()
        for provider in self._styles:
            Gtk.StyleContext.remove_provider_for_display(display, provider)
        self._styles.clear()
        Adw.Application.do_shutdown(self)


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
