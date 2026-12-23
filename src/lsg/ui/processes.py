"""Processes: what is running now, and what ran before."""
from __future__ import annotations

import os
import pwd
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Sequence

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, GObject, Gtk, Pango

from lsg.common.client import query_daemon
from lsg.ui import words
from lsg.ui.charts import TrendChart, nice_ceiling
from lsg.ui.widgets import Facts, ListState, Page, ProcessMenu, ProcessRef, RowList, StatusText, action_row, name_row, text_label

Query = Callable[[str, dict[str, Any] | None], dict[str, Any] | None]

LIVE_LIMIT = 30  # the daemon reports no more than this many running programs
HISTORY_LIMIT = 150
_RANGES = (
    ("Last hour", timedelta(hours=1)),
    ("Last 24 hours", timedelta(hours=24)),
    ("Last 7 days", timedelta(days=7)),
    ("Last 30 days", timedelta(days=30)),
    ("Last 90 days", timedelta(days=90)),
)
NO_ANSWER = "The background service is not running or did not answer in time."


def query_history_daemon(cmd: str, extra: dict[str, Any] | None = None) -> dict[str, Any] | None:
    # A first look at months of history reads a large file, which takes longer than a live reading
    return query_daemon(cmd, extra, timeout=30.0)


# ---------------------------------------------------------------- history rules


@dataclass(frozen=True)
class Period:
    """A choice in the history's time menu: one session, or a stretch of time across sessions."""

    label: str
    boot_id: str | None = None
    since: timedelta | None = None


def history_query(period: Period, text: str, now: datetime | None = None) -> dict[str, Any]:
    """The daemon's process_history request for a period and what was typed in the search field."""
    query: dict[str, Any] = {"limit": HISTORY_LIMIT}
    if period.boot_id:
        query["boot_id"] = period.boot_id
    if period.since is not None:
        query["since"] = ((now or datetime.now(timezone.utc)) - period.since).isoformat()
    text = text.strip()
    if text.isdigit():
        query["pid"] = int(text)
    elif text.endswith((".service", ".scope", ".slice")):
        query["cgroup"] = text
    elif any(mark in text for mark in "/ ."):
        query["cmdline"] = text
    elif text:
        query["comm"] = text
    return query


def session_label(session: dict[str, Any], current: str | None) -> str:
    if session.get("boot_id") == current:
        return "This session"
    when = words.stretch(session.get("started_at"), session.get("ended_at"))
    return when if session.get("clean_shutdown") else f"{when}, no clean shutdown"


def this_session_start(ticks: int = 0) -> str:
    """When something in this session began, from the kernel's own count since boot.

    The recorder stores clock times, which are hours off when the clock was corrected after boot.
    """
    booted = time.time() - time.clock_gettime(time.CLOCK_BOOTTIME)
    return datetime.fromtimestamp(booted + ticks / os.sysconf("SC_CLK_TCK"), timezone.utc).isoformat()


def user_name(uid: Any) -> str:
    try:
        return pwd.getpwuid(int(uid)).pw_name
    except (KeyError, TypeError, ValueError, OverflowError):
        return "" if uid in (None, "") else f"User ID {uid}"


# ---------------------------------------------------------------- tables


class ProcessItem(GObject.Object):
    """A table row. Its cells follow `row` whenever `changed` is emitted."""

    changed = GObject.Signal("changed")

    def __init__(self, row: dict[str, Any]) -> None:
        super().__init__()
        self.row = row


@dataclass(frozen=True)
class Column:
    title: str
    text: Callable[[dict[str, Any]], str]
    order: Callable[[dict[str, Any]], Any]
    level: Callable[[dict[str, Any]], str] = lambda row: "ok"
    chars: int = 8
    end: bool = False  # numbers line up at their end
    grow: bool = False
    css: tuple[str, ...] = ("numeric",)
    leaves: int = 0  # its turn to go when the table gets narrower; the details pane still has it
    marked: bool = False  # keeps room for a warning icon


class ProcessTable(Adw.BreakpointBin):
    """A sortable table of processes that updates in place, keeps the selection and drops columns that do not fit."""

    def __init__(
        self,
        columns: Sequence[Column],
        identify: Callable[[dict[str, Any]], Any],
        refer: Callable[[dict[str, Any]], ProcessRef],
        menu: ProcessMenu,
        on_select: Callable[[dict[str, Any] | None], None],
    ) -> None:
        super().__init__(vexpand=True, hexpand=True, width_request=240, height_request=120)
        self._identify, self._refer, self._menu, self._on_select = identify, refer, menu, on_select
        self._items: dict[Any, ProcessItem] = {}
        self._bound: dict[Gtk.ListItem, tuple[ProcessItem, int]] = {}
        self.store = Gio.ListStore(item_type=ProcessItem)
        self.view = Gtk.ColumnView(css_classes=["data-table"], show_row_separators=True)
        self.columns: dict[str, Gtk.ColumnViewColumn] = {}
        for spec in columns:
            column = Gtk.ColumnViewColumn(title=spec.title, factory=self._factory(spec), sorter=self._sorter(spec), expand=spec.grow, resizable=True)
            self.view.append_column(column)
            self.columns[spec.title] = column
        self._align_titles(columns)
        self.sorted = Gtk.SortListModel(model=self.store, sorter=self.view.get_sorter())
        self.selection = Gtk.SingleSelection(model=self.sorted, autoselect=False, can_unselect=True, selected=Gtk.INVALID_LIST_POSITION)
        self.selection.connect("notify::selected-item", self._selected)
        self._quiet = False
        self.view.set_model(self.selection)
        menu.attach(self.view, self._selected_ref)
        self._scroller = Gtk.ScrolledWindow(child=self.view)
        self.set_child(self._scroller)
        letter = Gtk.Label(width_chars=10).measure(Gtk.Orientation.HORIZONTAL, -1)[0] / 10 / (Adw.LengthUnit.to_px(Adw.LengthUnit.SP, 1.0, None) or 1)
        for turn in sorted({spec.leaves for spec in columns if spec.leaves}):
            needed = sum(spec.chars * letter + 13 + (22 if spec.marked else 0) for spec in columns if not spec.leaves or spec.leaves >= turn)
            too_narrow = Adw.Breakpoint.new(Adw.BreakpointCondition.new_length(Adw.BreakpointConditionLengthType.MAX_WIDTH, needed - 1, Adw.LengthUnit.SP))
            too_narrow.connect("apply", lambda _point, upto=turn: self._drop_columns(columns, upto))
            too_narrow.connect("unapply", lambda _point: self._drop_columns(columns, 0))
            self.add_breakpoint(too_narrow)

    def _drop_columns(self, columns: Sequence[Column], upto: int) -> None:
        kept = [spec for spec in columns if not 0 < spec.leaves <= upto]
        for spec in columns:
            self.columns[spec.title].set_visible(spec in kept)
        # Something has to take the spare width, or the table ends before its edge
        self.columns[columns[0].title].set_expand(not any(spec.grow for spec in kept))

    def _align_titles(self, columns: Sequence[Column]) -> None:
        """Put the title of a column of numbers above their end, after its sort arrow. GTK has no property for this."""
        header = self.view.get_first_child()
        title = header.get_first_child() if header is not None else None
        for spec in columns:
            if title is None:
                return
            box = title.get_first_child()
            if spec.end and isinstance(box, Gtk.Box):
                box.set_halign(Gtk.Align.END)
                box.reorder_child_after(box.get_first_child(), box.get_last_child())
            title = title.get_next_sibling()

    @staticmethod
    def _sorter(spec: Column) -> Gtk.CustomSorter:
        def compare(a: ProcessItem, b: ProcessItem, _data: Any) -> int:
            left, right = spec.order(a.row), spec.order(b.row)
            return (left > right) - (left < right)

        return Gtk.CustomSorter.new(compare, None)

    def _factory(self, spec: Column) -> Gtk.SignalListItemFactory:
        factory = Gtk.SignalListItemFactory()

        def setup(_factory: Gtk.SignalListItemFactory, cell: Gtk.ListItem) -> None:
            shown = StatusText(css=spec.css, end=spec.end)
            shown.label.set_width_chars(spec.chars)
            shown.label.set_ellipsize(Pango.EllipsizeMode.END)
            self._menu.attach(shown, lambda: self._refer(cell.get_item().row) if cell.get_item() else None)
            cell.set_child(shown)

        def bind(_factory: Gtk.SignalListItemFactory, cell: Gtk.ListItem) -> None:
            item, shown = cell.get_item(), cell.get_child()

            def refresh(*_args: Any) -> None:
                text = spec.text(item.row)
                shown.set_state(text, spec.level(item.row))
                shown.set_tooltip_text(text if text and (spec.grow or len(text) > spec.chars + 4) else None)

            refresh()
            self._bound[cell] = (item, item.connect("changed", refresh))

        def unbind(_factory: Gtk.SignalListItemFactory, cell: Gtk.ListItem) -> None:
            item, handler = self._bound.pop(cell)
            item.disconnect(handler)

        factory.connect("setup", setup)
        factory.connect("bind", bind)
        factory.connect("unbind", unbind)
        return factory

    def sort_by(self, title: str, descending: bool = True) -> None:
        self.view.sort_by_column(self.columns[title], Gtk.SortType.DESCENDING if descending else Gtk.SortType.ASCENDING)

    def set_rows(self, rows: Sequence[dict[str, Any]], *, from_top: bool = False) -> None:
        wanted = {self._identify(row): row for row in rows}
        # Left alone, the list follows its first row when others are sorted in above it
        from_top = from_top or self._scroller.get_vadjustment().get_value() < 1
        for key in [k for k in self._items if k not in wanted]:
            found, position = self.store.find(self._items.pop(key))
            if found:
                self.store.remove(position)
        for key, row in wanted.items():
            item = self._items.get(key)
            if item is None:
                self._items[key] = item = ProcessItem(row)
                self.store.append(item)
            elif item.row != row:
                item.row = row
                item.emit("changed")
        column = self.view.get_sorter().get_primary_sort_column()
        if column is not None:
            column.get_sorter().changed(Gtk.SorterChange.DIFFERENT)
        if from_top and rows:
            self.view.scroll_to(0, None, Gtk.ListScrollFlags.NONE, None)

    def shown_rows(self) -> list[dict[str, Any]]:
        return [self.sorted.get_item(i).row for i in range(self.sorted.get_n_items())]

    def select(self, key: Any) -> bool:
        """Mark a row without reporting it as the user's choice. Returns whether it is in the list."""
        item = self._items.get(key)
        self._quiet = True
        try:
            position = Gtk.INVALID_LIST_POSITION
            for i in range(self.sorted.get_n_items() if item is not None else 0):
                if self.sorted.get_item(i) is item:
                    position = i
            self.selection.set_selected(position)
            if position != Gtk.INVALID_LIST_POSITION:
                self.view.scroll_to(position, None, Gtk.ListScrollFlags.NONE, None)
        finally:
            self._quiet = False
        return item is not None

    def _selected(self, *_args: Any) -> None:
        item = self.selection.get_selected_item()
        if not self._quiet and item is not None:
            self._on_select(item.row)

    def _selected_ref(self) -> ProcessRef | None:
        item = self.selection.get_selected_item()
        return self._refer(item.row) if item is not None else None


class DetailsPane(Gtk.Box):
    """The side pane for one process: a heading, a status line and whatever facts there are."""

    def __init__(self, on_close: Callable[[], None]) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        head = Gtk.Box(spacing=6, css_classes=["lsg-pane-head"])
        names = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True, valign=Gtk.Align.CENTER)
        self.title = Gtk.Label(xalign=0.0, ellipsize=Pango.EllipsizeMode.END, css_classes=["title-4"])
        self.status = StatusText(wrap=True)
        names.append(self.title)
        names.append(self.status)
        close = Gtk.Button(icon_name="window-close-symbolic", css_classes=["flat"], valign=Gtk.Align.START, tooltip_text="Close Details")
        close.connect("clicked", lambda *_: on_close())
        head.append(names)
        head.append(close)
        self.append(head)
        self.body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18, css_classes=["lsg-pane"])
        self.again = Gtk.Button(label="Try Again", halign=Gtk.Align.START, visible=False)
        self.again.connect("clicked", lambda *_: self._retry() if self._retry else None)
        self.body.append(self.again)
        self._retry: Callable[[], None] | None = None
        self.append(Gtk.ScrolledWindow(child=self.body, hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True))

    def set_heading(self, title: str, status: str, level: str = "muted", retry: Callable[[], None] | None = None) -> None:
        self.title.set_text(title)
        self.title.set_tooltip_text(title)
        self.status.set_state(status, level)
        self._retry = retry
        self.again.set_visible(retry is not None)


class _View(Gtk.Box):
    """A search row above a table, with details beside it once something is selected."""

    def __init__(self, tools: Sequence[Gtk.Widget], on_toast: Callable[[str], None]) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.menu = ProcessMenu(self, on_toast)
        self.details = DetailsPane(self.close_details)
        self.tools = Gtk.Box(spacing=12, css_classes=["toolbar", "lsg-tools"])
        for tool in tools:
            self.tools.append(tool)
        self._main = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._main.append(self.tools)
        self.split = Adw.OverlaySplitView(
            content=self._main, sidebar=self.details, sidebar_position=Gtk.PackType.END, show_sidebar=False,
            min_sidebar_width=340, max_sidebar_width=460, sidebar_width_fraction=0.32, vexpand=True,
        )
        room = Adw.BreakpointBin(child=self.split, width_request=300, height_request=200, vexpand=True)
        for condition, stacked in (("max-width: 760sp", False), ("max-width: 480sp", True)):
            point = Adw.Breakpoint.new(Adw.BreakpointCondition.parse(condition))
            point.add_setter(self.split, "collapsed", True)  # the details lie over the table instead of beside it
            if stacked:
                point.add_setter(self.split, "min-sidebar-width", 240.0)
                point.add_setter(self.split, "sidebar-width-unit", Adw.LengthUnit.PX)  # or large text would push it out of the window
                point.add_setter(self.tools, "orientation", Gtk.Orientation.VERTICAL)
            room.add_breakpoint(point)
        self.append(room)

    def set_table(self, table: ProcessTable) -> None:
        self.table = table
        self.state = ListState(table)
        self._main.append(self.state)

    def close_details(self) -> None:
        self.split.set_show_sidebar(False)
        self.table.select(None)
        self.forget()

    def forget(self) -> None:
        """Drop the selected process."""


def _search_field(placeholder: str) -> Gtk.SearchEntry:
    field = Gtk.SearchEntry(placeholder_text=placeholder, search_delay=250, max_width_chars=48, valign=Gtk.Align.CENTER)
    field.update_property([Gtk.AccessibleProperty.LABEL], [placeholder])
    return field


def _footer() -> Gtk.Label:
    return Gtk.Label(css_classes=["dim-label", "caption", "lsg-foot"], visible=False, xalign=0.0, wrap=True)


def _name(row: dict[str, Any]) -> str:
    return words.program_name(row)


# ---------------------------------------------------------------- running now

_LIVE_COLUMNS = (
    Column("Name", _name, lambda r: _name(r).lower(), chars=16, css=()),
    Column("Command", lambda r: r.get("cmdline") or "", lambda r: r.get("cmdline") or "", chars=16, grow=True, css=("dim-label",), leaves=1),
    Column("State", lambda r: words.process_state(r.get("state"))[0], lambda r: words.process_state(r.get("state"))[0],
           lambda r: words.process_state(r.get("state"))[1], chars=10, css=(), leaves=3, marked=True),
    Column("PID", lambda r: str(r["pid"]), lambda r: r["pid"], chars=7, end=True, leaves=4),
    Column("Threads", lambda r: str(r.get("threads") or 1), lambda r: r.get("threads") or 1, chars=8, end=True, leaves=2),
    Column("Memory", lambda r: words.kib(r.get("rss_kib") or None), lambda r: r.get("rss_kib") or 0, chars=9, end=True),
)


class LiveView(_View):
    """The daemon's list of running programs, refreshed while it is on screen."""

    def __init__(self, inspect: Callable[[int], dict[str, Any] | None], on_toast: Callable[[str], None], search_history: Callable[[str], None]) -> None:
        self.search = _search_field("Search by name, PID or command")
        self.summary = Gtk.Label(
            xalign=1.0, justify=Gtk.Justification.RIGHT, hexpand=True, css_classes=["dim-label", "numeric"],
            wrap=True, max_width_chars=30,
        )
        super().__init__((self.search, self.summary), on_toast)
        self.tools.connect("notify::orientation", self._place_summary)
        self._inspect, self._search_history = inspect, search_history
        self._pid: int | None = None
        self._asked = 0
        self._processes: list[dict[str, Any]] = []
        self._ready = self._online = False
        self._place_summary()
        self.set_table(ProcessTable(
            _LIVE_COLUMNS, lambda r: r["pid"], lambda r: ProcessRef(r["pid"], _name(r), r.get("cmdline") or ""), self.menu,
            lambda row: self.open_pid(row["pid"]),
        ))
        self.table.sort_by("Memory")
        self.search.connect("search-changed", lambda *_: self._show_list())
        self.footer = _footer()
        self._main.append(self.footer)
        self.facts = {name: Facts(name) for name in ("Program", "Activity", "Memory", "Disk and Network")}
        self.files = _Expandable("Open files")
        self.threads = _Expandable("Threads")
        self.extra = Adw.PreferencesGroup()
        self.extra.add(self.files)
        self.extra.add(self.threads)
        for part in (*self.facts.values(), self.extra):
            self.details.body.append(part)

    def update(self, data: dict[str, Any]) -> None:
        deep = data.get("deep") if isinstance(data.get("deep"), dict) else {}
        self._online, self._ready = bool(data["daemon_up"]), "processes" in deep
        self._processes = list(deep.get("processes") or [])
        self._show_summary(deep)
        self._show_list()
        if self._pid is not None:
            self._ask()

    def _show_summary(self, deep: dict[str, Any]) -> None:
        scheduler, ready = deep.get("scheduler") or {}, deep.get("runnable_top") or []
        parts = []
        if words.is_number(scheduler.get("procs_running")):
            parts.append(f"{scheduler['procs_running']} running")
        if "runnable_top" in deep:
            parts.append(f"{words.count(len(ready), 'thread')} ready")
        if words.is_number(scheduler.get("ctxt_per_sec")):
            parts.append(f"{words.count(round(scheduler['ctxt_per_sec']), 'task switch', 'task switches')} a second")
        self.summary.set_text(", ".join(parts))
        names = [f"{t.get('comm')} on CPU {t.get('cpu_id')}" for t in ready]
        self.summary.set_tooltip_text(f"Ready: {words.listing(names, 8)}" if names else None)

    def _place_summary(self, *_args: Any) -> None:
        """Beside the search field it ends with the table; on a line of its own it starts like the text above it."""
        beside = self.tools.get_orientation() == Gtk.Orientation.HORIZONTAL
        self.search.set_width_chars(26 if beside else -1)  # the summary wraps before the field gets too short
        self.summary.set_xalign(1.0 if beside else 0.0)
        self.summary.set_justify(Gtk.Justification.RIGHT if beside else Gtk.Justification.LEFT)

    def _show_list(self) -> None:
        wanted = self.search.get_text().strip().lower()
        rows = [r for r in self._processes if not wanted or any(wanted in str(r.get(k, "")).lower() for k in ("comm", "pid", "cmdline"))]
        self.table.set_rows(rows)
        size = len(self._processes)
        self.footer.set_text(f"The {size} programs that are working right now or use the most memory. All others are in the history.")
        self.footer.set_visible(bool(rows) and size >= LIVE_LIMIT)
        if rows:
            self.state.show_content()
        elif not self._online:
            self.state.show_message("No Live List", "Running programs appear here once the service is started.")
        elif not self._ready:
            self.state.show_loading("Reading running programs…")
        elif wanted:
            self.state.show_message(
                "Not in This List", f"It holds the {size} programs that are working right now or use the most memory.",
                button="Search History", on_click=lambda: self._search_history(self.search.get_text()),
            )
        else:
            self.state.show_message("No Programs Reported")

    def forget(self) -> None:
        self._pid = None
        self._asked += 1

    def open_pid(self, pid: int) -> None:
        self.table.select(pid)
        if pid != self._pid:
            self._pid = pid
            self.details.set_heading(next((_name(r) for r in self._processes if r["pid"] == pid), f"PID {pid}"), "Reading details…")
            self._show_facts({})
        self.split.set_show_sidebar(True)
        self._ask()

    def _ask(self) -> None:
        self._asked += 1
        asked, pid = self._asked, self._pid

        def work() -> None:
            GLib.idle_add(self._answered, asked, pid, self._inspect(pid))

        threading.Thread(target=work, daemon=True).start()

    def _answered(self, asked: int, pid: int, reply: dict[str, Any] | None) -> bool:
        if asked == self._asked:
            self.show_details(pid, reply)
        return False

    def show_details(self, pid: int, reply: dict[str, Any] | None) -> None:
        if not reply or not reply.get("ok"):
            error = str((reply or {}).get("error") or "")
            gone = "not found" in error.lower() or "no such" in error.lower() or "exited" in error.lower()
            why = "It has ended" if gone else f"Could not read details: {error}" if error else NO_ANSWER
            self.details.set_heading(self.details.title.get_text() or f"PID {pid}", why, "muted" if gone else "warning")
            return
        who = reply.get("identity") or {}
        state, level = words.process_state((reply.get("scheduler") or {}).get("state"))
        self.details.set_heading(_name(who), f"PID {pid}, {state.lower()}", "muted" if level == "ok" else level)
        self._show_facts(reply)

    def _refer_to(self, pid: int) -> str:
        name = next((_name(r) for r in self._processes if r["pid"] == pid), "")
        return f"{name}, PID {pid}" if name else f"PID {pid}"

    def _show_facts(self, reply: dict[str, Any]) -> None:
        who, run, memory, disk = (reply.get(k) or {} for k in ("identity", "scheduler", "memory", "io"))
        unit = str(who.get("cgroup") or "").rsplit("/", 1)[-1]
        waiting = str(run.get("wchan") or "")

        def text(value: Any, form: Callable[[Any], str] = str) -> str:
            return form(value) if value not in (None, "") else ""

        self.facts["Program"].show_facts([
            ("Command", text(who.get("cmdline"))),
            ("Program file", text(who.get("exe")) or text(who.get("exe_reason"))),
            ("Service unit", unit),
            ("Started by", text(who.get("ppid"), self._refer_to)),
            ("User", user_name(who.get("uid"))),
        ], monospace=("Command", "Program file"))
        self.facts["Activity"].show_facts([
            ("Last ran on", text(run.get("last_cpu"), lambda v: f"CPU {v}")),
            ("Waiting in the kernel at", waiting if waiting != "0" else ""),
            ("Priority (nice)", text(run.get("nice"))),
            ("Gave up the CPU by itself", text(run.get("voluntary_ctxt_switches"), lambda v: words.count(v, "time"))),
            ("Was made to give up the CPU", text(run.get("nonvoluntary_ctxt_switches"), lambda v: words.count(v, "time"))),
        ], monospace=("Waiting in the kernel at",))
        self.facts["Memory"].show_facts([
            ("In use", words.kib(memory.get("rss_kib"))),
            ("Fair share, with shared parts split", words.kib(memory.get("pss_kib"))),
            ("Moved to swap", words.kib(memory.get("swap_kib"))),
            ("Address space reserved", words.kib(memory.get("vsize_kib"))),
        ])
        self.facts["Disk and Network"].show_facts([
            ("Read from disk", words.data_size(disk.get("read_bytes"))),
            ("Written to disk", words.data_size(disk.get("write_bytes"))),
            ("Read in total, with cache and network", words.data_size(disk.get("rchar"))),
            ("Written in total, with cache and network", words.data_size(disk.get("wchar"))),
            ("Not readable", text(disk.get("reason")) if disk.get("rchar") is None else ""),
        ])
        files, threads = reply.get("fds") or {}, reply.get("threads") or []
        self.files.set_visible(bool(files))
        self.files.show(files.get("count"), [str(f.get("target")) for f in files.get("sample") or []], text(files.get("reason")))
        self.threads.set_visible(bool(threads))
        self.threads.show(len(threads), [f"{t.get('comm')}, {words.process_state(t.get('state'))[0].lower()} on CPU {t.get('cpu_id')}" for t in threads[:64]])


class _Expandable(Adw.ExpanderRow):
    """A count that opens into the list behind it."""

    def __init__(self, title: str) -> None:
        super().__init__()
        name_row(self, title)
        self._total = Gtk.Label(css_classes=["numeric", "dim-label"])
        self.add_suffix(self._total)
        self._lines: list[str] = []
        self._list = text_label("", "monospace", "caption", "lsg-lines", selectable=True)
        self.add_row(self._list)

    def show(self, total: Any, lines: list[str], reason: str = "") -> None:
        self._total.set_text(f"{total:,}" if words.is_number(total) else words.MISSING)
        self.set_subtitle(reason)
        self.set_enable_expansion(bool(lines))
        if lines != self._lines:
            self._lines = lines
            more = total - len(lines) if words.is_number(total) else 0
            self._list.set_text("\n".join([*lines, *([f"and {more:,} more"] if more > 0 else [])]))


# ---------------------------------------------------------------- history


def _result(row: dict[str, Any]) -> tuple[str, str]:
    return words.exit_result(row.get("exit_code"), row.get("ended_at"))


def _ran_for(row: dict[str, Any]) -> float | None:
    end = row.get("ended_at")
    return words.seconds_between(row.get("started_at"), end or datetime.now(timezone.utc).isoformat())


_HISTORY_COLUMNS = (
    Column("Name", _name, lambda r: _name(r).lower(), chars=16, css=()),
    Column("Command", lambda r: r.get("cmdline") or "", lambda r: r.get("cmdline") or "", chars=16, grow=True, css=("dim-label",), leaves=3),
    Column("Started", lambda r: words.stamp(r.get("started_at")), lambda r: str(r.get("started_at")), chars=12),
    Column("Ran For", lambda r: words.duration(_ran_for(r)), lambda r: _ran_for(r) or 0.0, chars=9, end=True, leaves=4),
    Column("Result", lambda r: _result(r)[0], lambda r: _result(r)[0], lambda r: _result(r)[1], chars=14, css=(), leaves=5, marked=True),
    Column("Peak Memory", lambda r: words.kib(r.get("peak_rss_kib") or None), lambda r: r.get("peak_rss_kib") or 0, chars=11, end=True, leaves=2),
    Column("PID", lambda r: str(r["pid"]), lambda r: r["pid"], chars=7, end=True, leaves=1),
)

Key = tuple[str, int, int]


def _key(row: dict[str, Any]) -> Key:
    return str(row.get("boot_id")), int(row["pid"]), int(row["start_ticks"])


class HistoryView(_View):
    """Processes the recorder has seen, asked for only when the user looks."""

    def __init__(self, query: Query, on_toast: Callable[[str], None]) -> None:
        self.search = _search_field("Search by name, PID, command or service unit")
        self.period_menu = Gtk.DropDown(tooltip_text="Time Shown", valign=Gtk.Align.CENTER, hexpand=True)
        self.period_menu.update_property([Gtk.AccessibleProperty.LABEL], ["Time shown"])
        self.reload = Gtk.Button(icon_name="view-refresh-symbolic", css_classes=["flat"], valign=Gtk.Align.CENTER, tooltip_text="Reload")
        self.reload.connect("clicked", lambda *_: self.load(sessions=True))
        when = Gtk.Box(spacing=6, hexpand=False)  # the menu fills the row in a narrow window, where it is on a line of its own
        when.append(self.period_menu)
        when.append(self.reload)
        super().__init__((self.search, when), on_toast)
        self._query = query
        self._boot_id: str | None = None
        self._asked_list = self._asked_details = self._asked_sessions = 0
        self._loaded = False
        self._searched = ""
        self._chosen: Key | None = None
        self.periods: list[Period] = []
        self._filling = False
        self._set_periods([])
        self.recorder = Adw.Banner(title="New programs are not being recorded, because the recorder service is not running", button_label="Copy Start Command")
        self.recorder.connect("button-clicked", lambda *_: self._copy_recorder_command(on_toast))
        self.prepend(self.recorder)
        self.set_table(ProcessTable(
            _HISTORY_COLUMNS, _key, lambda r: ProcessRef(r["pid"], _name(r), r.get("cmdline") or ""), self.menu,
            lambda row: self.open_process(*_key(row)),
        ))
        self.table.sort_by("Started")
        self.footer = _footer()
        self._main.append(self.footer)
        self.period_menu.connect("notify::selected", lambda *_: None if self._filling else self.load())
        self.search.connect("search-changed", lambda *_: GLib.idle_add(self._search_changed))

        self.about = Facts("Program")
        self.usage = Facts("Resources Used")
        self.related = RowList("Related Programs")
        self.charts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.cpu_chart, self.memory_chart = TrendChart(110, axes=True), TrendChart(110, axes=True)
        for title, chart in (("CPU Load", self.cpu_chart), ("Memory", self.memory_chart)):
            self.charts.append(text_label(title, "heading"))
            self.charts.append(chart)
        self.happened = RowList("What Else Happened")
        for part in (self.about, self.usage, self.charts, self.related, self.happened):
            self.details.body.append(part)

    @staticmethod
    def _recorder_command() -> str:
        return "sudo systemctl enable --now lsg-procmon.service"

    def _copy_recorder_command(self, on_toast: Callable[[str], None]) -> None:
        self.get_clipboard().set(self._recorder_command())
        on_toast("Copied the command. Paste it into a terminal.")

    def update(self, data: dict[str, Any]) -> None:
        self.recorder.set_revealed(bool(data["daemon_up"]) and not data.get("procmon_connected"))
        boot_id = data.get("boot_id")
        if boot_id and boot_id != "unknown" and boot_id != self._boot_id:
            self._boot_id = str(boot_id)
            if not self._loaded:
                self._set_periods([])

    # -- choosing a period

    def _set_periods(self, sessions: Sequence[dict[str, Any]], select: str | None = None) -> None:
        """Fill the menu and choose the session named by select, or what was chosen before, or the last hour."""
        chosen = self.period
        self.periods = [Period("This session", self._boot_id)] if self._boot_id else []
        self.periods += [Period(label, since=since) for label, since in _RANGES]
        self.periods += [Period(session_label(s, self._boot_id), str(s["boot_id"])) for s in sessions if s.get("boot_id") and s["boot_id"] != self._boot_id]
        if select and all(p.boot_id != select for p in self.periods):
            self.periods.append(Period("Chosen session", select))
        self._filling = True
        self.period_menu.set_model(Gtk.StringList.new([p.label for p in self.periods]))
        wanted = Period("", select) if select else chosen or Period("", since=_RANGES[0][1])
        self.period_menu.set_selected(next((i for i, p in enumerate(self.periods) if (p.boot_id, p.since) == (wanted.boot_id, wanted.since)), 0))
        self._filling = False

    @property
    def period(self) -> Period | None:
        at = self.period_menu.get_selected()
        return self.periods[at] if at < len(self.periods) else None

    def open(self, boot_id: str | None = None, text: str | None = None) -> None:
        """Load on first use, or again for a given session or search text."""
        if text is not None:
            self._loaded = False
            self.search.set_text(text)
        if boot_id is not None:
            self._set_periods([], select=boot_id)
        if boot_id is not None or text is not None or not self._loaded:
            self.load(sessions=True)

    def _search_changed(self) -> bool:
        # Replacing the text clears it first, which GTK reports at once
        if self._loaded and self.search.get_text() != self._searched:
            self.load()
        return False

    def _ask(self, cmd: str, extra: dict[str, Any], then: Callable[[dict[str, Any] | None], None]) -> None:
        def answered(reply: dict[str, Any] | None) -> bool:
            then(reply)
            return False

        threading.Thread(target=lambda: GLib.idle_add(answered, self._query(cmd, extra)), daemon=True).start()

    def load(self, *, sessions: bool = False) -> None:
        period = self.period
        if period is None:
            return
        self._loaded, self._searched = True, self.search.get_text()
        self._asked_list += 1
        asked = self._asked_list
        # Quick answers replace the old rows without a flash of the loading page
        GLib.timeout_add(250, lambda: (asked == self._asked_list and self._waiting and self.state.show_loading("Reading the history…"), False)[1])
        self._waiting = True
        self.footer.set_visible(False)
        self._ask("process_history", history_query(period, self.search.get_text()), lambda reply: self._list_answered(asked, period, reply))
        if sessions:
            self._asked_sessions += 1
            turn = self._asked_sessions
            self._ask("boot_sessions", {"limit": 60}, lambda reply: self._sessions_answered(turn, reply))

    def _sessions_answered(self, turn: int, reply: dict[str, Any] | None) -> None:
        if turn == self._asked_sessions and reply and reply.get("ok"):
            chosen = self.period
            self._set_periods(reply.get("boot_sessions") or [], select=chosen.boot_id if chosen else None)

    def _list_answered(self, asked: int, period: Period, reply: dict[str, Any] | None) -> None:
        if asked != self._asked_list:
            return
        self._waiting = False
        if not reply or not reply.get("ok"):
            why = words.sentence(str((reply or {}).get("error") or "")) or NO_ANSWER
            self.table.set_rows([])
            self.state.show_message("Could Not Read the History", why, "dialog-error-symbolic", "Try Again", lambda: self.load(sessions=True))
            return
        self.show_rows([self._corrected(row) for row in reply.get("processes") or []], period)

    def _corrected(self, row: dict[str, Any]) -> dict[str, Any]:
        return {**row, "started_at": this_session_start(row["start_ticks"])} if self._boot_id and row.get("boot_id") == self._boot_id else row

    def show_rows(self, rows: list[dict[str, Any]], period: Period) -> None:
        full = len(rows) >= HISTORY_LIMIT
        if period.since is not None:
            earliest = (datetime.now(timezone.utc) - period.since).isoformat()
            rows = [r for r in rows if max(str(r.get("started_at")), str(r.get("ended_at") or "")) >= earliest or not r.get("ended_at")]
        self.table.set_rows(rows, from_top=True)
        if rows:
            self.state.show_content()
            self.footer.set_text(f"The {len(rows)} most recent. Search or choose another time to see others." if full else words.count(len(rows), "program"))
            self.footer.set_visible(True)
        elif self.search.get_text().strip():
            self.state.show_message("No Matches", f"Nothing recorded in this time matches “{self.search.get_text().strip()}”.")
        else:
            self.state.show_message("Nothing Recorded", "No programs were recorded in this time.")

    # -- details

    def forget(self) -> None:
        self._chosen = None
        self._asked_details += 1

    def open_process(self, boot_id: str, pid: int, start_ticks: int) -> None:
        self._chosen = (boot_id, pid, start_ticks)
        self.table.select(self._chosen)
        self._asked_details += 1
        asked = self._asked_details
        self.details.set_heading(f"PID {pid}", "Reading details…")
        self.split.set_show_sidebar(True)
        self._ask("process_timeline", {"boot_id": boot_id, "pid": pid, "start_ticks": start_ticks},
                  lambda reply: self.show_details(pid, reply) if asked == self._asked_details else None)

    def show_details(self, pid: int, reply: dict[str, Any] | None) -> None:
        row = (reply or {}).get("instance")
        parts = (self.about, self.usage, self.charts, self.related, self.happened)
        if not reply or not reply.get("ok") or not isinstance(row, dict):
            error = str((reply or {}).get("error") or "")
            missing = "not found" in error.lower()
            why = "No details were saved for it" if missing else f"Could not read details: {error}" if error else NO_ANSWER
            chosen = self._chosen
            self.details.set_heading(f"PID {pid}", why, "muted" if missing else "warning", (lambda: self.open_process(*chosen)) if chosen and not missing else None)
            for part in parts:
                part.set_visible(False)
            return
        row = self._corrected(row)
        result, level = _result(row)
        ran = words.duration(_ran_for(row))
        start = f"Started {words.moment(row.get('started_at'))}"
        self.details.set_heading(_name(row), f"{result}, ran for {ran}" if row.get("ended_at") and ran != words.MISSING else result, "muted" if level == "ok" else level)
        self.about.show_facts([
            ("Command", str(row.get("cmdline") or "")),
            ("Program file", str(row.get("exe") or "")),
            ("Service unit", str(row.get("cgroup_unit") or "")),
            ("PID", str(row["pid"])),
            ("Time", start + (f", ended {words.moment(row['ended_at'])}" if row.get("ended_at") else "")),
        ], monospace=("Command", "Program file"))
        self.about.set_tooltip_text(f"Boot ID {row.get('boot_id')}")
        cpu = [row.get("cpu_user_ms"), row.get("cpu_sys_ms")]
        self.usage.show_facts([
            ("Peak memory", words.kib(row.get("peak_rss_kib") or None)),
            ("CPU time", words.duration(sum(v or 0 for v in cpu) / 1000) if any(v is not None for v in cpu) else ""),
            ("Most threads at once", str(row.get("thread_peak") or "")),
            ("Read from disk", words.data_size(row.get("io_read_bytes"))),
            ("Written to disk", words.data_size(row.get("io_write_bytes"))),
        ])
        self._show_charts(reply.get("samples") or [])
        self._show_related(row, reply.get("parent"), reply.get("children") or [])
        self._show_happened(reply.get("overlapping_events") or [])

    def _show_charts(self, samples: list[dict[str, Any]]) -> None:
        times = [(words.parse_time(s.get("ts")), s) for s in samples]
        cpu = [(at.timestamp(), s.get("cpu_pct")) for at, s in times if at is not None]
        memory = [(at.timestamp(), s["rss_kib"] if words.is_number(s.get("rss_kib")) else None) for at, s in times if at is not None]
        self.charts.set_visible(len(cpu) > 1)
        if len(cpu) > 1:
            top = max((v for _, v in cpu if v is not None), default=0)
            self.cpu_chart.plot(cpu, words.percent, high=100 if top <= 100 else nice_ceiling(top), live=False)
            peak = max((v for _, v in memory if v is not None), default=1024)
            unit = 1024 ** (2 if peak >= 1024**2 else 1)
            self.memory_chart.plot(memory, words.kib, high=nice_ceiling(peak / unit) * unit, live=False)

    def _show_related(self, row: dict[str, Any], parent: Any, children: list[dict[str, Any]]) -> None:
        def link(other: dict[str, Any], role: str) -> Gtk.Widget:
            line = action_row(_name(other), role, activatable=True, subtitle_lines=1)
            line.add_suffix(Gtk.Image(icon_name="go-next-symbolic", css_classes=["dim-label"]))
            line.connect("activated", lambda *_: self.open_process(*_key({"boot_id": row.get("boot_id"), **other})))
            return line

        def build() -> list[Gtk.Widget]:
            lines = [link(parent, f"Started this one, PID {parent['pid']}")] if isinstance(parent, dict) else []
            for child in children[:20]:
                lines.append(link(child, f"Started by it, {_result(child)[0].lower()}"))
            if len(children) > 20:
                lines.append(action_row(f"and {len(children) - 20:,} more", css_classes=["dim-label"]))
            return lines

        self.related.show_rows((_key(row), len(children), tuple(_result(c)[0] for c in children[:20])), build)
        self.related.set_visible(bool(children) or isinstance(parent, dict))

    def _show_happened(self, events: list[dict[str, Any]]) -> None:
        entries = words.group_runs(words.event_entries(events))[:20]
        self.happened.set_visible(bool(entries))
        self.happened.show_rows(
            tuple((e.at, e.text) for e in entries),
            lambda: [action_row(e.text, words.capitalised(words.moment(e.at)) + (f". {e.detail}" if e.detail else "")) for e in entries],
        )


# ---------------------------------------------------------------- page


class ProcessesPage(Page):
    """Two views of the same question: which program? Running now, or in the past."""

    def __init__(self, on_toast: Callable[[str], None], on_mode_changed: Callable[[], None], query: Query | None = None) -> None:
        ask = query or query_history_daemon
        self._on_mode_changed = on_mode_changed
        self.live = LiveView(lambda pid: ask("inspect_pid", {"pid": pid}), on_toast, self.search_history)
        self.history = HistoryView(ask, on_toast)
        self.root = Adw.ViewStack()
        self.root.add_titled_with_icon(self.live, "live", "Running Now", "media-playback-start-symbolic")
        self.root.add_titled_with_icon(self.history, "history", "History", "document-open-recent-symbolic")
        self.title_widget = Adw.ViewSwitcher(stack=self.root, policy=Adw.ViewSwitcherPolicy.WIDE)
        self.root.connect("notify::visible-child", self._mode_changed)
        self._quiet = False

    @property
    def mode(self) -> str:
        return self.root.get_visible_child_name()

    def _mode_changed(self, *_args: Any) -> None:
        if self.mode == "history" and not self._quiet:
            self.history.open()
        self._on_mode_changed()

    def _show(self, mode: str) -> None:
        self._quiet = True
        self.root.set_visible_child_name(mode)
        self._quiet = False

    def update(self, data: dict[str, Any], cfg: dict[str, Any]) -> None:
        self.history.update(data)
        if self.mode == "live":
            self.live.update(data)

    def set_narrow(self, narrow: bool) -> None:
        self.title_widget.set_policy(Adw.ViewSwitcherPolicy.NARROW if narrow else Adw.ViewSwitcherPolicy.WIDE)

    def focus_search(self) -> None:
        (self.live if self.mode == "live" else self.history).search.grab_focus()

    def open_pid(self, pid: int) -> None:
        self._show("live")
        self.live.open_pid(pid)

    def open_session(self, boot_id: str) -> None:
        self._show("history")
        self.history.open(boot_id=boot_id, text="")

    def search_history(self, text: str) -> None:
        self._show("history")
        self.history.open(text=text)
