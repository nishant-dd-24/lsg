"""Event History: what happened, in plain sentences, grouped by day."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from lsg.ui import words
from lsg.ui.overview import EventRow, lead_in
from lsg.ui.widgets import ListState, Page, RowList, name_row, page_scroller

_STEP = 60  # lines shown at first, and added by Show Older

FILTERS: tuple[tuple[str, str, Callable[[words.Entry], bool], str], ...] = (
    ("all", "Everything", lambda e: True, "Nothing has happened yet"),
    ("problems", "Problems", lambda e: e.level != "ok", "No problems recorded"),
    ("gpu", "GPU", lambda e: e.kind == "gpu", "The GPU has not woken up"),
    ("service", "Monitoring", lambda e: e.kind in ("service", "recovery"), "Monitoring has not stopped or started"),
)


class RunRow(Adw.ExpanderRow):
    """Several similar events as one line that opens into the separate ones."""

    def __init__(self, entry: words.Entry, when: str, times: Gtk.SizeGroup) -> None:
        super().__init__(title_lines=3, subtitle_lines=2)
        name_row(self, entry.text, entry.detail)
        self.add_prefix(lead_in(entry, when, times))
        self._entry, self._times = entry, times
        self.connect("notify::expanded", self._open)

    def _open(self, *_args: Any) -> None:
        for part in self._entry.parts:
            self.add_row(EventRow(part, words.clock(part.at), self._times))
        self._entry = words.Entry(self._entry.at, self._entry.text)


class EventsPage(Page):
    def __init__(self) -> None:
        self._entries: list[words.Entry] = []
        self._signature: Any = None
        self._drawn: Any = None
        self._limit = _STEP
        self._filter = FILTERS[0][0]
        self._loaded = False

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        self._toggles = toggles = Gtk.Box(css_classes=["linked"], halign=Gtk.Align.START, accessible_role=Gtk.AccessibleRole.GROUP)
        toggles.update_property([Gtk.AccessibleProperty.LABEL], ["Show"])
        self.toggles: dict[str, Gtk.ToggleButton] = {}
        for key, label, _, _ in FILTERS:
            toggle = Gtk.ToggleButton(label=label, active=key == self._filter, group=next(iter(self.toggles.values()), None))
            toggle.connect("toggled", lambda button, k=key: self._choose(k) if button.get_active() else None)
            self.toggles[key] = toggle
            toggles.append(toggle)
        box.append(toggles)
        # The same choice for a window that is too narrow for the buttons
        self.picker = Gtk.DropDown.new_from_strings([label for _, label, _, _ in FILTERS])
        self.picker.set_halign(Gtk.Align.START)
        self.picker.set_visible(False)
        self.picker.update_property([Gtk.AccessibleProperty.LABEL], ["Show"])
        self.picker.connect("notify::selected", lambda *_: self._choose(FILTERS[self.picker.get_selected()][0]))
        box.append(self.picker)
        self.days = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        self.older = Gtk.Button(label="Show Older", halign=Gtk.Align.CENTER, visible=False)
        self.older.connect("clicked", lambda *_: self._show_older())
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        content.append(self.days)
        content.append(self.older)
        self.state = ListState(content)
        self.state.show_loading("Reading events…")
        box.append(self.state)
        self.root = page_scroller(box, 860)

    def update(self, data: dict[str, Any], cfg: dict[str, Any]) -> None:
        events = data.get("all_events") or data["events"]
        signature = (len(events), tuple(e.get("id") for e in events[:3]), datetime.now().date())
        if self._loaded and signature == self._signature:
            return
        self._signature, self._loaded = signature, True
        self._entries = words.event_entries(events)
        self._draw()

    def set_narrow(self, narrow: bool) -> None:
        self._toggles.set_visible(not narrow)
        self.picker.set_visible(narrow)

    def _choose(self, key: str) -> None:
        if key == self._filter:
            return
        self._filter, self._limit = key, _STEP
        self.toggles[key].set_active(True)
        self.picker.set_selected(list(self.toggles).index(key))
        self._draw()

    def _show_older(self) -> None:
        self._limit += _STEP
        self._draw()

    def _draw(self) -> None:
        if not self._loaded:
            return
        _, _, wanted, none = next(f for f in FILTERS if f[0] == self._filter)
        entries = words.group_runs([e for e in self._entries if wanted(e)])
        shown = entries[: self._limit]
        self.older.set_visible(len(entries) > len(shown))
        if not shown:
            self.state.show_message(none)
            return
        self.state.show_content()
        drawn = (datetime.now().date(), tuple((e.at, e.text) for e in shown))
        if drawn == self._drawn:
            return
        self._drawn = drawn
        while (child := self.days.get_first_child()) is not None:
            self.days.remove(child)
        times = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        by_day: dict[Any, list[words.Entry]] = {}
        for entry in shown:
            by_day.setdefault(entry.at.date(), []).append(entry)
        for date, lines in by_day.items():
            group = RowList(words.day(date, drawn[0]))
            group.show_rows(date, lambda lines=lines: [self._row(e, times) for e in lines])
            self.days.append(group)

    @staticmethod
    def _row(entry: words.Entry, times: Gtk.SizeGroup) -> Gtk.Widget:
        return (RunRow if entry.parts else EventRow)(entry, words.clock(entry.at), times)
