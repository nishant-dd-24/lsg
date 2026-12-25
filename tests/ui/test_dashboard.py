"""The dashboard window: moving around, reading only while somebody can see it, and saying what went wrong."""
from __future__ import annotations

import itertools
import json
import os
import re
from pathlib import Path

import pytest

from tests import samples
from tests.ui.service import Service
from tests.ui.tools import Adw, Gdk, GLib, Gtk, icons, least_width, settle, sp, texts, wait_for, walk

from gi.repository import Gio  # noqa: E402

from lsg.common.config import load_config  # noqa: E402
from lsg.common.paths import user_config_file, user_css_file, window_state_file  # noqa: E402
from lsg.common.runner import CommandResult  # noqa: E402
from lsg.ui import dashboard  # noqa: E402
from lsg.ui.dashboard import (  # noqa: E402
    DEFAULT_WINDOW_HEIGHT,
    DEFAULT_WINDOW_WIDTH,
    MAX_WINDOW_HEIGHT,
    MAX_WINDOW_WIDTH,
    MIN_WINDOW_HEIGHT,
    MIN_WINDOW_WIDTH,
    NAV_ITEMS,
    SHORTCUTS,
    START_COMMAND,
    LsgDashboardApp,
    Reader,
    explain_action_error,
    explain_refresh_error,
    load_window_state,
    save_window_state,
    subscription_for_page,
)

UI = Path(dashboard.__file__).parent
_numbers = itertools.count()


class Checks:
    """Counts the checks that start other programs, which tests must not do."""

    def __init__(self):
        self.audits, self.workloads = [], 0

    def audit(self, target_sysrq):
        self.audits.append(target_sysrq)
        return samples.snapshot("normal")["audit"]

    def look_at_workloads(self):
        self.workloads += 1
        return samples.snapshot("awake")["workloads"]


@pytest.fixture(autouse=True)
def checks(monkeypatch):
    checks = Checks()
    monkeypatch.setattr(dashboard, "run_protection_audit", checks.audit)
    monkeypatch.setattr(dashboard, "snapshot_workloads", checks.look_at_workloads)
    monkeypatch.setattr(dashboard, "run_command", lambda *args, **kw: pytest.fail("a test tried to run a program"))
    return checks


@pytest.fixture
def service(own_home):
    services = []

    def start(kind="normal"):
        services.append(Service(Path(os.environ["LSG_SOCKET"]), kind))
        return services[-1]

    first = start()
    first.again = start
    yield first
    for one in services:
        one.stop()


@pytest.fixture
def start():
    """Start the dashboard the way the program does, but without handing over to its main loop."""
    running = []

    def launch():
        app = LsgDashboardApp()
        app.set_flags(Gio.ApplicationFlags.NON_UNIQUE)
        app.set_application_id(f"{dashboard.APP_ID}.Test{next(_numbers)}")  # each needs its own place on the session bus
        app.register(None)
        running.append(app)
        app.activate()
        assert wait_for(lambda: app.data is not None)
        return app

    yield launch
    for app in running:
        if app.win is not None:
            app.win.close()
        settle(0.05)
        app.emit("shutdown")


@pytest.fixture
def app(service, start):
    return start()


def said(app):
    """The last message shown at the bottom of the window."""
    return [t for w in walk(app.toasts) if w.get_css_name() == "toast" for t in texts(w)]


def dialog(app):
    return next((w for w in walk(app.win) if isinstance(w, Adw.AlertDialog)), None)


# ---------------------------------------------------------------- reading


@pytest.mark.parametrize(("page", "mode", "expected"), [
    ("overview", "live", (1, [])), ("hardware", "live", (2, ["hardware"])), ("processes", "live", (2, ["hardware", "tasks"])),
    ("processes", "history", (1, [])), ("events", "live", (1, [])), ("settings", "history", (1, [])),
])
def test_only_the_pages_that_need_detail_ask_for_it(page, mode, expected):
    assert subscription_for_page(page, mode) == expected


def test_reading_from_the_service(service, cfg, checks):
    data = Reader().read("overview", cfg)
    assert data["daemon_up"] and not data["paused"] and data["readings"] == service.data["readings"] and data["recovery"] == service.data["recovery"]
    assert data["events"] == service.data["events"][:100] and "all_events" not in data
    assert (data["workloads"], data["action_refusals"], checks.workloads) == ({}, {}, 0)


def test_swap_is_only_read_for_the_page_that_shows_it(service, cfg, monkeypatch):
    reads = []
    monkeypatch.setattr(dashboard, "read_swap", lambda: (reads.append(1), {"areas": []})[1])
    reader = Reader()
    assert reader.read("overview", cfg)["swap"] == {} and reads == []
    assert reader.read("hardware", cfg)["swap"] == {"areas": []} == reader.read("hardware", cfg)["swap"] and reads == [1]


def test_checks_that_start_programs_are_not_repeated_every_second(service, cfg, checks):
    reader = Reader()
    for _ in range(4):
        data = reader.read("workloads", cfg)
    assert checks.audits == [244] and checks.workloads == 1 and data["workloads"]["ollama_models"] and set(data["action_refusals"]) == {"signal", "unload"}
    cfg["protection"]["target_sysrq"] = 176  # a saved change counts at once
    reader.read("protection", cfg)
    assert checks.audits == [244, 176]
    reader.forget()
    reader.read("workloads", cfg)
    assert checks.audits == [244, 176, 176] and checks.workloads == 2


def test_the_long_event_list_is_only_read_again_when_something_happened(service, cfg):
    reader = Reader()
    for _ in range(3):
        data = reader.read("events", cfg)
    assert [r["limit"] for r in service.requests("events")] == [100, 1000, 100, 100] and data["all_events"] == service.data["events"]
    service.data["events"].insert(0, {**service.data["events"][0], "id": 999})
    assert reader.read("events", cfg)["all_events"][0]["id"] == 999


def test_without_the_service_the_saved_readings_are_shown(cfg):
    data = Reader().read("events", cfg)
    assert (data["daemon_up"], data["readings"], data["events"], data["deep"], data["procmon_connected"]) == (False, {}, [], None, False)
    assert set(data["series"]) == set(dashboard.CHART_METRICS)


def test_an_empty_answer_does_not_break_a_read(service, cfg):
    service.replies = {"events": None, "series": None}
    data = Reader().read("events", cfg)
    assert data["daemon_up"] and data["events"] == [] and data["all_events"] == [] and data["series"] == {}


# ---------------------------------------------------------------- the open window


def test_it_opens_on_the_overview(app, service):
    assert app.page == "overview" and app.title.get_title() == "Overview" and app.nav.get_selected_row().get_index() == 0
    assert wait_for(lambda: service.requests("subscribe"))
    first = service.requests("subscribe")[0]
    assert (first["tier"], first["scopes"]) == (1, []) and first["client_id"]
    assert not any(banner.get_revealed() for banner in (app.offline, app.paused, app.unreadable))
    assert "CPU" in " ".join(texts(app.pages["overview"].root))


def test_every_page_opens_and_asks_for_what_it_needs(app, service):
    for place, (key, title, _) in enumerate(NAV_ITEMS):
        app.nav.emit("row-activated", app.nav.get_row_at_index(place))
        settle(0.05)
        assert app.stack.get_visible_child() is app.pages[key].root and app.nav.get_selected_row().get_index() == place
        assert app.header.get_title_widget() is (app.pages[key].title_widget or app.title) and app.content.get_title() == title
        shown = [b.get_label() for b in walk(app.header) if isinstance(b, Gtk.Button) and b.get_label()]
        assert ("Save" in shown) == (key == "settings")
        assert app._timer[1] == (1000 if key in ("hardware", "processes") else 1500)
        assert wait_for(lambda: (service.requests("subscribe")[-1]["tier"], service.requests("subscribe")[-1]["scopes"]) == subscription_for_page(key))
    assert len({r["client_id"] for r in service.requests("subscribe")}) == 1
    app.open_page("no such page")
    assert app.page == "settings"


def test_the_past_needs_no_live_detail(app, service):
    app.open_page("processes")
    assert app._timer[1] == 1000
    app.pages["processes"].root.set_visible_child_name("history")
    assert app._timer[1] == 1500 and wait_for(lambda: service.requests("subscribe")[-1]["tier"] == 1)


def test_nothing_is_read_while_nobody_can_see_it(app, service):
    beat = app._heartbeat
    app.open_page("hardware")
    assert beat is not None and app._heartbeat == beat  # still only one
    app.win.set_visible(False)
    assert wait_for(lambda: service.requests("subscribe")[-1]["tier"] == 0)
    assert app._timer is None and app._heartbeat is None
    settle(0.2)
    before = len(service.asked)
    settle(1.7)  # longer than the time between two reads
    assert len(service.asked) == before
    app.activate()
    assert wait_for(lambda: service.requests("subscribe")[-1]["tier"] == 2) and app._timer is not None


def test_closing_tells_the_service_and_saves_the_window(app, service):
    size = app.win.get_default_size()
    app.win.close()
    assert wait_for(lambda: app.win is None)
    assert wait_for(lambda: service.requests("subscribe")[-1]["tier"] == 0) and app._timer is None and app._heartbeat is None
    saved = json.loads(window_state_file().read_text())
    assert (saved["width"], saved["height"]) == tuple(size)
    app.activate()  # a second start only brings the window back
    assert app.win is not None and wait_for(lambda: app.data is not None)


def test_a_read_for_a_page_that_was_left_is_not_shown(app, service):
    app.open_page("workloads")
    assert wait_for(lambda: not app._reading)
    late = samples.snapshot("trouble")
    app.show_data(late, "overview")
    assert app.data is not late and app._reading  # it reads again at once instead of waiting for the next turn
    assert wait_for(lambda: app.data["workloads"])


def test_a_request_during_a_read_is_not_lost(app, service):
    assert wait_for(lambda: not app._reading)
    service.hold.clear()
    before = len(service.requests("status"))
    app.refresh()
    app.refresh()
    app.refresh()
    assert wait_for(lambda: len(service.requests("status")) == before + 1)
    service.hold.set()
    assert wait_for(lambda: len(service.requests("status")) == before + 2) and wait_for(lambda: not app._reading)


# ---------------------------------------------------------------- what is wrong


def announced(monkeypatch):
    heard = []
    monkeypatch.setattr(dashboard, "announce", lambda widget, text: heard.append(text))
    return heard


def test_the_service_stops_and_comes_back(app, service, monkeypatch):
    heard = announced(monkeypatch)
    service.stop()
    app.refresh()
    assert wait_for(app.offline.get_revealed)
    app.refresh()
    settle(0.3)
    assert heard == [app.offline.get_title()] and "not running" in heard[0]
    app.offline.emit("button-clicked")
    found = []
    app.win.get_clipboard().read_text_async(None, lambda board, result: found.append(board.read_text_finish(result)))
    assert wait_for(lambda: found) and found == [START_COMMAND] and wait_for(lambda: said(app) == ["Copied the command. Paste it into a terminal."])
    assert not app.lookup_action("pause").get_enabled() and not app.lookup_action("resume").get_enabled()
    service.again("normal")
    app.refresh()
    assert wait_for(lambda: not app.offline.get_revealed())


def test_pausing_and_resuming(app, service):
    assert app.lookup_action("pause").get_enabled() and not app.lookup_action("resume").get_enabled()
    service.hold.clear()
    app.activate_action("pause", None)
    app.activate_action("pause", None)
    app.set_paused(True)  # a second click while the first is on its way
    assert not app.lookup_action("pause").get_enabled()
    service.hold.set()
    assert wait_for(app.paused.get_revealed) and len(service.requests("pause")) == 1
    assert app.lookup_action("resume").get_enabled() and not app.lookup_action("pause").get_enabled()
    assert wait_for(lambda: said(app) == ["Monitoring paused"])
    app.paused.emit("button-clicked")
    assert wait_for(lambda: not app.paused.get_revealed()) and len(service.requests("resume")) == 1


def test_a_refused_pause_says_so(app, service):
    service.replies["pause"] = {"ok": False, "error": ""}
    app.activate_action("pause", None)
    assert wait_for(lambda: dialog(app))
    assert dialog(app).get_heading() == "Could Not Pause Monitoring" and dialog(app).get_body() == "The background service did not accept the pause request."
    dialog(app).force_close()
    settle(0.3)


def test_exporting_a_report(app, monkeypatch):
    ran, results = [], [CommandResult(("export",), 0, "", "", False, 1), CommandResult(("export",), 1, "", "[Errno 13] Permission denied", False, 1)]
    monkeypatch.setattr(dashboard, "run_command", lambda args, timeout: (ran.append(args), results.pop(0))[1])
    app.activate_action("export", None)
    app.export_report()
    target = str(Path.home() / "lsg-diagnostic-report.json")
    assert wait_for(lambda: said(app) == [f"Report saved to {target}"]) and len(ran) == 1 and ran[0][-3:] == ["export", "--out", target]
    app.activate_action("export", None)
    assert wait_for(lambda: dialog(app)) and dialog(app).get_heading() == "Could Not Export the Report"
    assert "Check its permissions" in dialog(app).get_body() and app.lookup_action("export").get_enabled()
    dialog(app).force_close()
    settle(0.3)


def test_readings_that_cannot_be_loaded(app, monkeypatch):
    heard = announced(monkeypatch)
    assert wait_for(lambda: not app._reading)

    def broken(page, cfg):
        raise OSError("database is locked")

    working, app._reader.read = app._reader.read, broken
    app.refresh()
    assert wait_for(app.unreadable.get_revealed)
    assert heard == [app.unreadable.get_title()] == ["The latest readings could not be loaded, because the saved readings could not be opened (database is locked)"]
    app._reader.read = working
    app.unreadable.emit("button-clicked")
    assert wait_for(lambda: not app.unreadable.get_revealed())


@pytest.mark.parametrize(("label", "message", "heading", "body"), [
    ("Stopping PID 7...", "Refused: observe-only mode is on", "Could Not Stop PID 7", "Observe-only mode blocks this. You can turn it off in Settings."),
    ("Unloading llama3...", "Ollama unload is not allowed", "Could Not Unload llama3", "Unloading AI models is turned off. You can allow it in Settings."),
    ("Killing PID 7...", "Refused: cannot verify permissions (config error)", "Could Not Kill PID 7",
     "Your settings file could not be read, so actions are blocked. Fix the file, or save again in Settings."),
    ("Stopping PID 7...", "Refused: PID 7 is protected", "Could Not Stop PID 7", "It is part of your desktop session or the system, so it cannot be stopped from here."),
    ("Checking PID 7...", "PID 7 already ended; nothing was killed", "PID 7 Was Not Killed", "It had already ended, so nothing was sent to it."),
    ("Killing PID 7...", "Authentication denied/cancelled", "Could Not Kill PID 7", "The administrator prompt was cancelled or refused. Try again and confirm it."),
    ("Pausing monitoring...", "The background service is not running", "Could Not Pause Monitoring", f"The background service is not running. Start it with: {START_COMMAND}"),
    ("Unloading llama3...", "[Errno 111] Connection refused", "Could Not Unload llama3", "Ollama did not accept the connection. Check that it is running, then try again."),
    ("Unloading llama3...", "timed out", "Could Not Unload llama3", "Ollama did not answer in time. Try again in a moment."),
    ("Unloading llama3...", "HTTP 500: model busy", "Could Not Unload llama3", "Model busy. Check that Ollama is running, then try again."),
    ("Exporting diagnostic report...", "Command timed out", "Could Not Export the Report", "It took too long. Try again in a moment."),
    ("Exporting diagnostic report...", "no space left on device", "Could Not Export the Report",
     "No space left on device. Check that your home folder can be written to, then try again."),
    ("Dancing...", "", "That Did Not Work", "No reason was given. Try again."),
])
def test_failed_actions_say_what_happened_and_what_to_do(label, message, heading, body):
    assert explain_action_error(label, message) == (heading, body)


@pytest.mark.parametrize(("message", "why"), [
    ("[Errno 13] Permission denied: lsg.db", "because permission was denied (["), ("unable to open database file", "because the saved readings could not be opened ("),
    ("Expected '=' in TOML", "because your settings file could not be read ("), ("boom", ": boom"), ("", "The latest readings could not be loaded"),
])
def test_failed_reads_say_why(message, why):
    assert why in explain_refresh_error(message) and not explain_refresh_error(message).endswith(".")


# ---------------------------------------------------------------- keyboard, menu and windows


def test_every_listed_shortcut_works_and_every_working_one_is_listed(app):
    listed = {key for _, shortcuts in SHORTCUTS for keys, _ in shortcuts for key in keys.split()} - {"Menu", "<Shift>F10"}
    names = [name for name in app.list_actions() if name != "page"]
    found = {accel for name in names for accel in app.get_accels_for_action(f"app.{name}")}
    found |= {accel for key, _, _ in NAV_ITEMS for accel in app.get_accels_for_action(f"app.page::{key}")}
    parsed = {Gtk.accelerator_parse(accel)[1:] for accel in listed}
    known = {Gtk.accelerator_parse(accel)[1:] for accel in found}
    same_key = {Gtk.accelerator_parse(accel)[1:] for accel in ("<Control><Shift>question", "<Control><Shift>slash")}  # how ? is typed
    assert parsed <= known and known - parsed <= same_key


def test_actions(app):
    app.activate_action("settings", None)
    assert app.page == "settings"
    app.lookup_action("page").activate(GLib.Variant("s", "recovery"))
    assert app.page == "recovery"
    app.activate_action("search", None)
    focus = app.win.get_focus()
    assert app.page == "processes" and focus is not None and focus.is_ancestor(app.pages["processes"].live.search)
    app.pages["processes"].root.set_visible_child_name("history")
    app.activate_action("search", None)
    assert app.win.get_focus().is_ancestor(app.pages["processes"].history.search)


def test_the_menu(app):
    model, entries = app.menu_button.get_menu_model(), []
    for i in range(model.get_n_items()):
        section = model.get_item_link(i, Gio.MENU_LINK_SECTION)
        entries.append([section.get_item_attribute_value(j, "label", None).get_string() for j in range(section.get_n_items())])
    assert entries == [["Pause Monitoring", "Resume Monitoring"], ["Export Report"], ["Keyboard Shortcuts", "About System Guard"]]


def test_the_shortcuts_and_about_windows(app):
    app.activate_action("shortcuts", None)
    window = app._shortcuts
    assert wait_for(window.get_mapped)
    window.close()
    assert wait_for(lambda: not window.get_mapped()) and app.win is not None
    app.activate_action("shortcuts", None)
    assert app._shortcuts is window
    window.close()
    app.activate_action("about", None)
    about = next(w for w in walk(app.win) if isinstance(w, Adw.AboutDialog))
    assert (about.get_application_name(), about.get_license_type()) == ("System Guard", Gtk.License.MIT_X11) and "@" not in " ".join(texts(about))
    about.force_close()
    settle(0.3)


def test_from_one_page_to_the_thing_it_is_about(app):
    app.open_pid(9120)
    live = app.pages["processes"].live
    assert app.page == "processes" and wait_for(lambda: live.details.title.get_text() == "python3")
    app.open_session(samples.EARLIER[0])
    history = app.pages["processes"].history
    assert app.pages["processes"].mode == "history" and history.period.boot_id == samples.EARLIER[0]


def test_a_saved_change_is_used_at_once(app, service):
    app.open_page("settings")
    page = app.pages["settings"]
    page.rows["thresholds.cpu.warn_temp_c"].set_value(41)
    page.save()
    assert app.cfg["thresholds"]["cpu"]["warn_temp_c"] == 41 and wait_for(lambda: page.restart.get_revealed())
    app.open_page("overview")
    assert "warning" in " ".join(icons(app.pages["overview"].root))  # 54 °C is above the new limit


def test_a_small_window_shows_one_pane_at_a_time(app):
    app.win.set_default_size(sp(420), 640)
    if not wait_for(lambda: app.win.get_width() <= sp(520), 1.5):
        pytest.skip("this desktop chooses the size of windows itself")
    assert wait_for(app.split.get_collapsed) and app.pages["events"].picker.get_visible()
    app.split.set_show_content(False)
    app.nav.emit("row-activated", app.nav.get_row_at_index(1))
    assert app.split.get_show_content() and app.page == "hardware"
    app.win.set_default_size(sp(900), 720)
    assert wait_for(lambda: not app.split.get_collapsed()) and not app.pages["events"].picker.get_visible()


def test_the_window_can_be_as_narrow_as_a_phone(app):
    for key, _, _ in NAV_ITEMS:
        app.open_page(key)
        app._set_narrow(True)
        settle(0.02)
        assert least_width(app.stack) <= MIN_WINDOW_WIDTH, key
        assert least_width(app.header) <= sp(MIN_WINDOW_WIDTH), key  # its buttons grow with the text


# ---------------------------------------------------------------- window size


def test_window_size_is_checked_before_it_is_used(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    path, default = window_state_file(), (DEFAULT_WINDOW_WIDTH, DEFAULT_WINDOW_HEIGHT, False)
    assert path == tmp_path / "lsg" / "window.json" and load_window_state() == default == (1100, 720, False)
    for size in ((900, 620, False), (880, 600, True), (MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT, False), (MAX_WINDOW_WIDTH, MAX_WINDOW_HEIGHT, True)):
        assert save_window_state(*size) and load_window_state() == size
    assert not save_window_state(MIN_WINDOW_WIDTH - 1, 720, False) and load_window_state() == size

    good = {"width": 900, "height": 720, "maximized": False}
    for change in (
        {"width": MIN_WINDOW_WIDTH - 1}, {"height": MIN_WINDOW_HEIGHT - 1}, {"width": 0, "height": 0}, {"width": -800}, {"width": MAX_WINDOW_WIDTH + 1},
        {"height": MAX_WINDOW_HEIGHT + 1}, {"width": 900.5}, {"width": "900"}, {"width": True}, {"height": False}, {"maximized": "yes"}, {"maximized": 1},
        {"width": None}, {"height": None},
    ):
        path.write_text(json.dumps({**good, **change}))
        assert load_window_state() == default, change
    for raw in (b"", b"{bad json", b"[1100, 720]", b"null", b'"hello"', b"\xff\xfe\xfd"):
        path.write_bytes(raw)
        assert load_window_state() == default, raw


@pytest.mark.skipif(os.geteuid() == 0, reason="root may read and write everything")
def test_a_state_folder_that_cannot_be_used(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    path, default = window_state_file(), (DEFAULT_WINDOW_WIDTH, DEFAULT_WINDOW_HEIGHT, False)
    assert save_window_state(900, 620, False)
    path.chmod(0o000)
    assert load_window_state() == default
    path.unlink()
    path.parent.chmod(0o500)
    try:
        assert not save_window_state(900, 620, False) and list(path.parent.iterdir()) == []  # no half-written file either
    finally:
        path.parent.chmod(0o700)
    path.mkdir()
    assert load_window_state() == default and not save_window_state(900, 620, False)
    (tmp_path / "file").write_text("not a folder")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "file"))
    assert not save_window_state(900, 620, False)


def test_the_window_comes_back_as_it_was_but_on_the_first_page(service, start, monkeypatch):
    asked = []
    monkeypatch.setattr(Adw.ApplicationWindow, "maximize", lambda win: asked.append(win))
    save_window_state(880, 620, False)
    app = start()
    assert app.win.get_default_size() == (880, 620) and asked == []
    app.open_page("hardware")
    app.win.close()
    assert load_window_state() == (880, 620, False)
    again = start()
    assert again.page == "overview"
    monkeypatch.setattr(Adw.ApplicationWindow, "is_maximized", lambda _win: True)
    again.win.close()
    assert load_window_state() == (880, 620, True)
    last = start()
    assert asked == [last.win]


def test_a_maximized_window_remembers_the_size_to_go_back_to(service, start):
    save_window_state(880, 620, False)
    app = start()
    app.win.maximize()
    if not wait_for(app.win.is_maximized, 1.5):
        pytest.skip("this desktop does not maximize windows")
    app.win.close()
    assert load_window_state() == (880, 620, True)


def test_a_broken_size_file_is_not_an_error(service, start):
    window_state_file().parent.mkdir(parents=True, exist_ok=True)
    window_state_file().write_text("{not valid json")
    app = start()
    assert app.win.get_default_size()[1] == DEFAULT_WINDOW_HEIGHT and not app.unreadable.get_revealed()


# ---------------------------------------------------------------- looks


def test_icons_exist_in_the_standard_theme():
    theme = Gtk.IconTheme(theme_name="Adwaita")
    if not theme.has_icon("open-menu-symbolic"):
        pytest.skip("the Adwaita icon theme is not installed")
    used = {name for path in UI.glob("*.py") if path.name != "tray.py" for name in re.findall(r'"([a-z0-9-]+-symbolic)"', path.read_text())}
    assert len({icon for _, _, icon in NAV_ITEMS}) == len(NAV_ITEMS) <= len(used)
    assert [name for name in sorted(used) if not theme.has_icon(name)] == []


def test_the_stylesheet_leaves_colours_fonts_and_sizes_to_the_desktop():
    css, problems = (UI / "style.css").read_text(), []
    provider = Gtk.CssProvider()
    provider.connect("parsing-error", lambda _provider, section, error: problems.append(f"{section.to_string()}: {error.message}"))
    provider.load_from_string(css) if hasattr(provider, "load_from_string") else provider.load_from_data(css, -1)
    assert problems == []
    rules = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(|\d(px|pt)\b|font-size|border-radius", rules)
    assert set(re.findall(r"font-family:\s*([^;]+);", rules)) <= {"monospace"}
    code = "".join(path.read_text() for path in UI.glob("*.py"))
    assert [name for name in set(re.findall(r"\.(lsg-[\w-]+)", rules)) if f'"{name}"' not in code] == []


def test_no_colours_or_pill_styles_in_the_code():
    for path in UI.glob("*.py"):
        if path.name == "tray.py":
            continue
        code = path.read_text()
        assert not re.search(r"""["']#[0-9a-fA-F]{3,8}["']|["'](pill|badge|chip)["']""", code), path.name


def test_your_own_styles_win(service, own_home, start):
    user_css_file().parent.mkdir(parents=True, exist_ok=True)
    user_css_file().write_text(".lsg-row label { color: rgb(1, 2, 3); }")
    app = start()
    row = next(w for w in walk(app.pages["overview"].root) if "lsg-row" in w.get_css_classes())
    wanted = Gdk.RGBA()
    wanted.parse("rgb(1, 2, 3)")
    label = next(w for w in walk(row) if isinstance(w, Gtk.Label))
    assert wait_for(lambda: label.get_color().to_string() == wanted.to_string(), 2), label.get_color().to_string()


# ---------------------------------------------------------------- starting


def test_a_broken_settings_file_stops_the_start_with_a_reason(capfd):
    user_config_file().parent.mkdir(parents=True, exist_ok=True)
    user_config_file().write_text("[polling]\nsystem_interval_sec = 0\n")
    assert dashboard.run_dashboard() == 2
    assert "Config error: " in capfd.readouterr().err
    user_config_file().unlink()
    assert load_config()


def test_no_display(monkeypatch):
    monkeypatch.setattr(dashboard.Gtk, "init_check", lambda: False)
    assert dashboard.run_dashboard() == 1


def test_buttons_have_names(app):
    for key, _, _ in NAV_ITEMS:
        app.open_page(key)
        settle(0.02)
        nameless = [w for w in walk(app.pages[key].root) if isinstance(w, Gtk.Button) and not isinstance(w, Gtk.MenuButton) and not (w.get_label() or w.get_tooltip_text() or w.get_child())]
        assert nameless == [], key
