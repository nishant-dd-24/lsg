"""Processes: what is running now, and what ran before."""
from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone

import pytest

from tests import samples
from tests.ui.tools import Gtk, buttons, least_width, plain, rows, settle, sp, texts, wait_for

from lsg.ui import processes  # noqa: E402
from lsg.ui.processes import HistoryView, LiveView, Period, ProcessesPage, history_query, session_label, this_session_start, user_name  # noqa: E402

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------- what to ask the recorder


@pytest.mark.parametrize(("text", "expected"), [
    ("", {}), ("4242", {"pid": 4242}), ("ollama", {"comm": "ollama"}), (" ollama ", {"comm": "ollama"}),
    ("ollama.service", {"cgroup": "ollama.service"}), ("app.slice", {"cgroup": "app.slice"}), ("run-1.scope", {"cgroup": "run-1.scope"}),
    ("/usr/bin/python3 app.py", {"cmdline": "/usr/bin/python3 app.py"}), ("manage.py", {"cmdline": "manage.py"}),
])
def test_what_is_typed_decides_what_is_searched(text, expected):
    assert history_query(Period("All"), text, NOW) == {"limit": 150, **expected}


def test_a_period_is_a_session_or_a_stretch_of_time():
    assert history_query(Period("", boot_id="boot-1"), "", NOW) == {"limit": 150, "boot_id": "boot-1"}
    assert history_query(Period("", since=timedelta(hours=24)), "", NOW)["since"] == "2026-12-02T12:00:00+00:00"


def test_sessions_are_named_by_when_they_were():
    day = {"started_at": "2025-12-03T08:00:00", "ended_at": "2025-12-03T17:30:00"}
    assert session_label({"boot_id": "a", **day}, "a") == "This session"
    assert session_label({"boot_id": "b", "clean_shutdown": True, **day}, "a") == "3 Dec 2025, 08:00 to 17:30"
    assert session_label({"boot_id": "b", "clean_shutdown": False, **day}, "a") == "3 Dec 2025, 08:00 to 17:30, no clean shutdown"


def test_times_of_this_session_come_from_the_kernels_own_count():
    """The recorder's clock times are hours off when the clock is corrected after boot."""
    since_boot = time.clock_gettime(time.CLOCK_BOOTTIME)
    began = datetime.fromisoformat(this_session_start(round((since_boot - 60) * os.sysconf("SC_CLK_TCK"))))
    assert abs((datetime.now(timezone.utc) - began).total_seconds() - 60) < 2


def test_users_are_named():
    assert user_name(0) == "root" and user_name(None) == "" and user_name(3_999_999) == "User ID 3999999" and user_name("x") == "User ID x"


# ---------------------------------------------------------------- running now


@pytest.fixture
def live():
    said, searched, asked, held = [], [], [], {}
    answer = samples.answer("trouble")

    def inspect(pid):
        asked.append(pid)
        return held[pid] if pid in held else answer("inspect_pid", {"pid": pid})

    view = LiveView(inspect, said.append, searched.append)
    view.said, view.searched, view.asked, view.held = said, searched, asked, held
    return view


def names(view):
    return [processes.words.program_name(row) for row in view.table.shown_rows()]


def details(view):
    return [plain(t) for t in texts(view.details)]


def test_the_largest_programs_come_first_and_can_be_sorted_otherwise(live):
    live.update(samples.snapshot("trouble"))
    assert live.state.state == "content"
    assert names(live)[:3] == ["firefox", "Isolated Web Co", "code"] and names(live)[-1] == "convert"
    live.table.sort_by("Name", descending=False)
    assert names(live)[:3] == ["bash", "code", "convert"]
    live.table.sort_by("PID", descending=False)
    assert [r["pid"] for r in live.table.shown_rows()][:2] == [1204, 1890]
    live.table.sort_by("Threads")
    assert names(live)[0] == "firefox"


def test_searching_by_name_pid_or_command(live):
    live.update(samples.snapshot("trouble"))
    for typed, expected in (("FIRE", ["firefox", "Isolated Web Co"]), ("9544", ["convert"]), ("manage.py", ["python3"]), ("  ", 11)):
        live.search.set_text(typed)
        live._show_list()
        assert (names(live) if isinstance(expected, list) else len(names(live))) == expected, typed


def test_a_program_that_is_not_listed_can_be_looked_for_in_the_history(live):
    live.update(samples.snapshot("trouble"))
    live.search.set_text("gimp")
    live._show_list()
    assert texts(live.state)[0] == "Not in This List"
    buttons(live.state)["Search History"].emit("clicked")
    assert live.searched == ["gimp"]


@pytest.mark.parametrize(("change", "state", "words"), [
    ({"deep": None}, "loading", ["Reading running programs…"]),
    ({"deep": {}}, "loading", ["Reading running programs…"]),
    ({"deep": {"processes": []}}, "message", ["No Programs Reported"]),
    ({"deep": None, "daemon_up": False}, "message", ["No Live List", "Running programs appear here once the service is started."]),
])
def test_an_empty_list_says_why(live, change, state, words):
    live.update({**samples.snapshot("normal"), **change})
    assert live.state.state == state and texts(live.state) == words and not live.footer.get_visible()


def test_a_full_list_says_that_there_are_more(live):
    live.update(samples.snapshot("extreme"))
    assert live.footer.get_visible() and live.footer.get_text().startswith("The 30 programs that are working right now")
    live.update(samples.snapshot("normal"))
    assert not live.footer.get_visible()


def test_the_summary_counts_what_is_waiting_for_the_cpu(live):
    live.update(samples.snapshot("normal"))
    assert live.summary.get_text() == "2 running, 1 thread ready, 14,210 task switches a second"
    assert live.summary.get_tooltip_text() == "Ready: python3 on CPU 4"
    live.update({**samples.snapshot("normal"), "deep": {"processes": [], "runnable_top": [], "scheduler": {}}})
    assert live.summary.get_text() == "0 threads ready" and live.summary.get_tooltip_text() is None


def test_refreshing_keeps_the_rows_the_selection_and_the_place(live, show):
    data = samples.snapshot("extreme")
    show(live, 900, 300)
    live.update(data)
    settle(0.1)
    scroller = live.table._scroller.get_vadjustment()
    live.table.selection.set_selected(12)
    chosen = live.table.selection.get_selected_item()
    assert live._pid == chosen.row["pid"] and live.split.get_show_sidebar()
    scroller.set_value(200)
    settle(0.1)
    place = scroller.get_value()
    assert place > 0
    for program in data["deep"]["processes"]:
        program["threads"] += 1
    live.update(data)
    settle(0.1)
    assert live.table.selection.get_selected_item() is chosen and chosen.row["threads"] > 1
    assert abs(scroller.get_value() - place) < 1


def test_a_list_left_at_the_top_stays_there(live, show):
    data = samples.snapshot("extreme")
    show(live, 900, 300)
    live.update(data)
    settle(0.1)
    data["deep"]["processes"].append({"pid": 5, "comm": "hog", "state": "R", "threads": 1, "rss_kib": 9_999_999_999, "cmdline": "hog"})
    live.update(data)
    settle(0.2)
    assert names(live)[0] == "hog" and live.table._scroller.get_vadjustment().get_value() < 1


def titles_shown(table):
    return [title for title, column in table.columns.items() if column.get_visible()]


def test_columns_leave_one_by_one_when_there_is_no_room(live, show):
    live.update(samples.snapshot("normal"))
    frame = show(live, sp(1100), 400)
    assert titles_shown(live.table) == ["Name", "Command", "State", "PID", "Threads", "Memory"]
    seen = []
    for width in (900, 640, 520, 420, 360, 300):
        frame.resize(sp(width), 400)
        shown = titles_shown(live.table)
        assert live.table.view.measure(Gtk.Orientation.HORIZONTAL, -1)[0] <= sp(width) or shown == ["Name", "Memory"], width
        assert live.table.columns["Command" if "Command" in shown else "Name"].get_expand()
        seen.append(len(shown))
    assert seen == sorted(seen, reverse=True) and len(set(seen)) >= 4 and {"Name", "Memory"} <= set(titles_shown(live.table))
    frame.resize(sp(1100), 400)
    assert len(titles_shown(live.table)) == 6


def test_titles_of_numbers_stand_above_their_end(live, show):
    live.update(samples.snapshot("normal"))
    show(live, 1100, 400)
    title = live.table.view.get_first_child().get_first_child()
    ends = {}
    while title is not None:
        label = title.get_first_child().get_last_child() if title.get_first_child().get_halign() == Gtk.Align.END else None
        if label is not None:
            _, bounds = label.compute_bounds(title)
            ends[label.get_text()] = title.get_width() - bounds.get_x() - bounds.get_width()
        title = title.get_next_sibling()
    assert set(ends) == {"PID", "Threads", "Memory"} and all(gap <= 8 for gap in ends.values()), ends


def test_details_answer_who_what_and_how_much(live):
    live.update(samples.snapshot("trouble"))
    live.open_pid(9120)
    assert details(live) == ["python3", "Reading details…"] and live.split.get_show_sidebar()
    assert wait_for(lambda: "Program" in details(live))
    shown = details(live)
    assert shown[:2] == ["python3", "PID 9120, running"]
    pairs = dict(zip(shown[2:], shown[3:]))
    assert pairs["Command"] == "/home/meera/projects/invoices/.venv/bin/python3 manage.py runserver 0.0.0.0:8000"
    assert pairs["Service unit"] == "app-code.scope" and pairs["Started by"] == "code, PID 3391"
    assert pairs["In use"] == "161 MiB" and pairs["Moved to swap"] == "0 KiB" and pairs["Read from disk"] == "5 MiB"
    assert pairs["Gave up the CPU by itself"] == "38,940 times"
    assert plain(live.files.get_title()) == "Open files" and "96" in texts(live.files)
    live.files.set_expanded(True)
    assert "and 32 more" in " ".join(texts(live.files))
    asked = len(live.asked)
    live.update(samples.snapshot("trouble"))
    assert wait_for(lambda: len(live.asked) == asked + 1)  # what is shown stays current
    live.close_details()
    live.update(samples.snapshot("trouble"))
    settle(0.05)
    assert len(live.asked) == asked + 1 and not live.split.get_show_sidebar()


def test_details_that_cannot_be_read(live):
    live.update(samples.snapshot("trouble"))
    for reply, words, level in (
        ({"ok": False, "error": "Process 77 not found"}, "It has ended", "muted"),
        ({"ok": False, "error": "timed out"}, "Could not read details: timed out", "warning"),
        (None, "The background service is not running or did not answer in time.", "warning"),
    ):
        live.show_details(77, reply)
        assert (live.details.status.get_text(), live.details.status.level) == (words, level)
    private = samples.answer("trouble")("inspect_pid", {"pid": 1890})
    private["identity"]["exe"], private["identity"]["exe_reason"] = None, "permission denied"
    private["fds"] = {"count": None, "sample": [], "reason": "permission denied"}
    live.show_details(1890, private)
    shown = details(live)
    assert shown[shown.index("Program file") + 1] == "permission denied" and shown[shown.index("Not readable") + 1] == "Belongs to another user"
    assert "Fair share, with shared parts split" not in shown
    assert texts(live.files) == ["Open files", "permission denied", "—"]


def test_an_answer_about_a_program_that_was_left_is_ignored(live):
    live.update(samples.snapshot("trouble"))
    live._pid, live._asked = 4210, 7
    live._answered(6, 9120, samples.answer("trouble")("inspect_pid", {"pid": 9120}))
    assert live.details.title.get_text() == ""


# ---------------------------------------------------------------- history


class Recorder:
    """The recorder's side of the conversation."""

    def __init__(self, kind="normal"):
        self.asked, self.answer, self.replies = [], samples.answer(kind), {}

    def __call__(self, cmd, extra=None):
        self.asked.append((cmd, extra))
        reply = self.replies.get(cmd, self.answer)
        return reply(cmd, extra) if callable(reply) else reply

    def count(self, cmd):
        return sum(1 for asked, _ in self.asked if asked == cmd)

    def last(self, cmd):
        return next(extra for asked, extra in reversed(self.asked) if asked == cmd)


@pytest.fixture
def recorder():
    return Recorder()


@pytest.fixture
def history(recorder):
    said = []
    view = HistoryView(recorder, said.append)
    view.said = said
    return view


def loaded(view):
    assert wait_for(lambda: view._loaded and not view._waiting)
    settle(0.02)


def periods(view):
    return [p.label for p in view.periods]


def test_the_history_is_read_when_it_is_opened_and_never_by_itself(history, recorder):
    for _ in range(3):
        history.update(samples.snapshot("normal"))
    assert recorder.asked == []
    history.open()
    loaded(history)
    assert recorder.count("process_history") == 1 and history.period.label == "Last hour"
    assert set(recorder.last("process_history")) == {"limit", "since"}
    for _ in range(3):
        history.update(samples.snapshot("normal"))
    history.open()
    settle(0.05)
    assert recorder.count("process_history") == 1
    history.reload.emit("clicked")
    loaded(history)
    assert recorder.count("process_history") == 2


def test_the_newest_come_first_with_their_result(history):
    history.open()
    loaded(history)
    assert names(history) == ["evolution-data-server", "grep", "node", "ffmpeg", "pytest", "python3"]
    assert history.state.state == "content" and history.footer.get_text() == "6 programs"


def test_the_menu_offers_this_session_times_and_earlier_sessions(history, recorder):
    history.update(samples.snapshot("normal"))
    assert periods(history) == ["This session", "Last hour", "Last 24 hours", "Last 7 days", "Last 30 days", "Last 90 days"]
    history.open()
    assert wait_for(lambda: len(history.periods) > 6)
    assert len(history.periods) == 10 and periods(history).count("This session") == 1 and history.period.label == "Last hour"
    history.period_menu.set_selected(0)
    loaded(history)
    assert recorder.last("process_history") == {"limit": 150, "boot_id": samples.BOOT_ID}
    history.period_menu.set_selected(6)
    loaded(history)
    assert recorder.last("process_history")["boot_id"] == samples.EARLIER[0]
    history.load(sessions=True)
    loaded(history)
    assert history.period.boot_id == samples.EARLIER[0]  # reading the sessions again keeps the choice


def test_opening_a_session_the_menu_does_not_know_yet(history, recorder):
    history.open(boot_id="boot-from-long-ago", text="")
    assert history.period.label == "Chosen session"
    loaded(history)
    assert recorder.last("process_history")["boot_id"] == "boot-from-long-ago" and history.period.boot_id == "boot-from-long-ago"


def test_searching_the_history_asks_once(history, recorder):
    history.search.set_text("too early")
    settle(0.4)
    assert recorder.asked == []  # nobody has opened it
    history.open(text="grep")
    loaded(history)
    settle(0.4)
    assert recorder.count("process_history") == 1 and recorder.last("process_history")["comm"] == "grep" and names(history) == ["grep"]
    history.search.set_text("node")
    assert wait_for(lambda: recorder.count("process_history") == 2) and recorder.last("process_history")["comm"] == "node"
    loaded(history)
    assert names(history) == ["node"]
    history.search.set_text("")  # clearing it shows everything again without a wait
    assert wait_for(lambda: recorder.count("process_history") == 3, 0.2) and "comm" not in recorder.last("process_history")


def test_an_empty_history_says_what_was_looked_for(history, recorder):
    recorder.replies["process_history"] = {"ok": True, "processes": []}
    history.open()
    loaded(history)
    assert texts(history.state) == ["Nothing Recorded", "No programs were recorded in this time."]
    history.open(text="gimp")
    loaded(history)
    assert texts(history.state) == ["No Matches", "Nothing recorded in this time matches “gimp”."]


def test_a_failed_read_says_why_and_can_be_repeated(history, recorder):
    recorder.replies["process_history"] = {"ok": False, "error": "database disk image is malformed"}
    history.open()
    loaded(history)
    assert texts(history.state) == ["Could Not Read the History", "Database disk image is malformed.", "Try Again"]
    recorder.replies["process_history"] = None
    buttons(history.state)["Try Again"].emit("clicked")
    loaded(history)
    assert texts(history.state)[1] == processes.NO_ANSWER
    del recorder.replies["process_history"]
    buttons(history.state)["Try Again"].emit("clicked")
    loaded(history)
    assert history.state.state == "content"


def test_waiting_is_shown_only_when_it_takes_a_while(history, recorder):
    release = []
    recorder.replies["process_history"] = lambda cmd, extra: (wait_until(release), {"ok": True, "processes": samples.history()})[1]
    history.open()
    assert history.state.state == "content"
    assert wait_for(lambda: history.state.state == "loading", 2) and texts(history.state) == ["Reading the history…"]
    release.append(1)
    loaded(history)
    assert history.state.state == "content"


def wait_until(flag):
    until = time.monotonic() + 5
    while not flag and time.monotonic() < until:
        time.sleep(0.005)


def test_a_late_answer_does_not_replace_a_newer_one(history):
    history._asked_list = 5
    history._waiting = True
    history._list_answered(4, Period(""), {"ok": True, "processes": samples.history()})
    assert names(history) == [] and history._waiting


def test_a_limited_list_says_so(history, recorder):
    row = samples.history()[4]
    recorder.replies["process_history"] = {"ok": True, "processes": [{**row, "pid": pid} for pid in range(1, 151)]}
    history.open()
    loaded(history)
    assert plain(history.footer.get_text()) == "The 150 most recent. Search or choose another time to see others."


def test_a_period_leaves_out_what_ended_before_it(history):
    rows = [{**row, "started_at": f"2020-01-0{i}T00:00:00+00:00", "ended_at": end} for i, (row, end) in enumerate(
        zip(samples.history(), ("2020-01-05T00:00:00+00:00", None, datetime.now(timezone.utc).isoformat())), 1)]
    history.show_rows(rows, Period("Last hour", since=timedelta(hours=1)))
    assert len(names(history)) == 2


def test_starting_the_recorder(history):
    history.update({**samples.snapshot("normal"), "procmon_connected": False})
    assert history.recorder.get_revealed() and "recorder service is not running" in history.recorder.get_title()
    history.recorder.emit("button-clicked")
    found = []
    history.get_clipboard().read_text_async(None, lambda board, result: found.append(board.read_text_finish(result)))
    assert wait_for(lambda: found) and found == ["sudo systemctl enable --now lsg-procmon.service"]
    assert history.said == ["Copied the command. Paste it into a terminal."]
    history.update(samples.snapshot("normal"))
    assert not history.recorder.get_revealed()
    history.update(samples.snapshot("offline"))
    assert not history.recorder.get_revealed()  # nobody knows while the service is off


def opened(view, pid):
    row = next(r for r in view.table.shown_rows() if r["pid"] == pid)
    view.open_process(*processes._key(row))
    assert wait_for(lambda: details(view)[1] != "Reading details…")
    return details(view)


def test_details_of_a_program_that_ended(history, recorder):
    history.open()
    loaded(history)
    shown = opened(history, 9377)
    assert shown[:2] == ["ffmpeg", "Crashed (signal 11), ran for 17 min"] and history.details.status.level == "critical"
    pairs = dict(zip(shown[2:], shown[3:]))
    assert pairs["Peak memory"] == "1.3 GiB" and pairs["CPU time"] == "2 s" and pairs["Most threads at once"] == "9"
    assert pairs["Time"].startswith("Started ") and ", ended " in pairs["Time"]
    assert history.charts.get_visible() and "Related Programs" in shown and "What Else Happened" in shown
    assert [v is None for _, v in history.memory_chart.points].count(True) == 0
    assert history.cpu_chart._range == (0, 100) and history.memory_chart._range[1] % (1024 * 100) == 0


def test_following_a_program_to_its_parent(history, recorder):
    history.open()
    loaded(history)
    opened(history, 9377)
    link = rows(history.related)["code"]
    assert link.get_subtitle() == "Started this one, PID 3391"
    link.emit("activated")
    assert wait_for(lambda: recorder.last("process_timeline")["pid"] == 3391)
    assert details(history)[0] == "PID 3391" and history.table.selection.get_selected_item() is None


def test_a_short_life_has_no_charts(history, recorder):
    row = {**samples.history()[4], "started_at": "2026-12-03T08:01:00+00:00", "ended_at": "2026-12-03T08:01:00.200000+00:00"}
    recorder.replies["process_timeline"] = {"ok": True, "instance": row, "parent": None, "children": [], "samples": [], "overlapping_events": []}
    history.open()
    loaded(history)
    shown = opened(history, 9466)
    assert shown[:2] == ["grep", "Exit code 1, ran for under 1 s"] and history.details.status.level == "muted"
    assert "Command" not in shown and "Peak memory" not in shown  # neither was recorded
    assert not history.charts.get_visible() and not history.related.get_visible() and not history.happened.get_visible()


def test_a_program_that_still_runs(history):
    history.open()
    loaded(history)
    shown = opened(history, 9120)
    assert shown[1] == "Still running" and "ended" not in dict(zip(shown, shown[1:]))["Time"]


def test_saved_details_that_cannot_be_read(history, recorder):
    history.open()
    loaded(history)
    recorder.replies["process_timeline"] = None
    assert opened(history, 9377) == ["PID 9377", processes.NO_ANSWER, "Try Again"]
    asked = recorder.count("process_timeline")
    buttons(history.details)["Try Again"].emit("clicked")
    assert wait_for(lambda: recorder.count("process_timeline") == asked + 1) and recorder.last("process_timeline")["pid"] == 9377
    recorder.replies["process_timeline"] = {"ok": False, "error": "process instance not found"}
    assert opened(history, 9377) == ["PID 9377", "No details were saved for it"]
    del recorder.replies["process_timeline"]
    assert opened(history, 9377)[0] == "ffmpeg" and "Try Again" not in buttons(history.details)


def test_start_times_of_this_session_are_corrected(history):
    history.update(samples.snapshot("normal"))
    row = {**samples.history()[0], "boot_id": samples.BOOT_ID, "started_at": "2001-01-01T00:00:00+00:00", "start_ticks": 0}
    assert history._corrected(row)["started_at"] > "2020"
    assert history._corrected({**row, "boot_id": "other"})["started_at"].startswith("2001")


# ---------------------------------------------------------------- the page


@pytest.fixture
def page(recorder):
    changes = []
    page = ProcessesPage(lambda text: None, lambda: changes.append(page.mode), recorder)
    page.changes = changes
    return page


def test_switching_between_now_and_the_past(page, recorder, cfg):
    assert page.mode == "live"
    page.update(samples.snapshot("normal"), cfg)
    page.root.set_visible_child_name("history")
    assert page.changes == ["history"] and wait_for(lambda: recorder.count("process_history") == 1)
    loaded(page.history)
    page.update(samples.snapshot("normal"), cfg)
    page.root.set_visible_child_name("live")
    page.root.set_visible_child_name("history")
    settle(0.05)
    assert page.changes == ["history", "live", "history"] and recorder.count("process_history") == 1


def test_other_pages_open_a_program_or_a_session(page, recorder, cfg):
    page.update(samples.snapshot("normal"), cfg)
    page.open_session(samples.EARLIER[1])
    loaded(page.history)
    assert page.mode == "history" and recorder.last("process_history")["boot_id"] == samples.EARLIER[1] and recorder.count("process_history") == 1
    page.open_pid(9120)
    assert page.mode == "live" and wait_for(lambda: details(page.live)[1] == "PID 9120, running")
    page.search_history("gimp")
    loaded(page.history)
    assert page.mode == "history" and recorder.last("process_history")["comm"] == "gimp"


@pytest.mark.parametrize("mode", ["live", "history"])
def test_a_small_window_lays_the_details_over_the_table(page, show, cfg, mode):
    page.update(samples.snapshot("normal"), cfg)
    page.root.set_visible_child_name(mode)
    view = page.live if mode == "live" else page.history
    frame = show(page.root, sp(1000), 600)
    look = lambda: (view.split.get_collapsed(), view.tools.get_orientation() == Gtk.Orientation.VERTICAL)  # noqa: E731
    assert look() == (False, False)
    frame.resize(sp(700), 600)
    assert look() == (True, False)
    frame.resize(360, 600)
    assert look() == (True, True) and least_width(page.root) <= 360
    assert view.split.measure(Gtk.Orientation.HORIZONTAL, -1)[0] <= 360
    frame.resize(sp(1000), 600)
    assert look() == (False, False)
