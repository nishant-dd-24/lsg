"""Overview: is anything wrong, how close is each reading to its limit, and what happened lately."""
from __future__ import annotations

from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk, Pango

from lsg.ui import words
from lsg.ui.charts import LimitBar, Point, TrendChart
from lsg.ui.layouts import Columns
from lsg.ui.widgets import Page, RowList, StatusText, action_row, name_row, page_scroller, text_label

_RECENT = 5
TEMPERATURES = (20.0, 100.0)


def series_points(data: dict[str, Any], metric: str) -> list[Point]:
    """The recent readings of a metric with their clock times. A reading that failed is a gap."""
    points: list[Point] = []
    for item in (data.get("series") or {}).get(metric) or []:
        at = words.parse_time(item.get("ts"))
        value = item.get("value")
        if at is not None:
            good = item.get("status") == "OK" and words.is_number(value)
            points.append((at.timestamp(), float(value) if good else None))
    return points


class ReadingRow(Gtk.ListBoxRow):
    """A reading: its name, its value, how far its limit is, and where it has been."""

    def __init__(self, name: str, columns: tuple[Gtk.SizeGroup, ...], page: str) -> None:
        super().__init__(activatable=True)
        self.page = page
        names = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, valign=Gtk.Align.CENTER)
        self.name = Gtk.Label(label=name, xalign=0.0, ellipsize=Pango.EllipsizeMode.END)
        self.note = Gtk.Label(xalign=0.0, ellipsize=Pango.EllipsizeMode.END, css_classes=["dim-label", "caption", "numeric"])
        names.append(self.name)
        names.append(self.note)
        self.value = StatusText(css=("numeric",), end=True)
        self.bar = LimitBar(150)
        self.limit = Gtk.Label(xalign=0.0, css_classes=["dim-label", "caption", "numeric"])
        self.trend = TrendChart(34)
        self.trend.set_hexpand(True)
        self._head = Gtk.Box(spacing=18)
        self._head.append(names)
        self._head.append(self.value)
        self._limits = Gtk.Box(spacing=12, valign=Gtk.Align.CENTER)
        self._limits.append(self.bar)
        self._limits.append(self.limit)
        self._line = Gtk.Box(spacing=24, hexpand=True)
        for part in (self._head, self._limits, self.trend):
            self._line.append(part)
        whole = Gtk.Box(spacing=12, css_classes=["lsg-row"])
        whole.append(self._line)
        whole.append(Gtk.Image(icon_name="go-next-symbolic", css_classes=["dim-label"]))
        self.set_child(whole)
        self._names, self._columns = names, columns
        self._narrow: bool | None = None
        self.set_narrow(False)

    def set_narrow(self, narrow: bool) -> None:
        if narrow == self._narrow:
            return
        self._narrow = narrow
        self._line.set_orientation(Gtk.Orientation.VERTICAL if narrow else Gtk.Orientation.HORIZONTAL)
        self._line.set_spacing(8 if narrow else 24)
        self._names.set_hexpand(narrow)
        self.bar.set_hexpand(narrow)
        self.bar.set_narrow(narrow)
        for column, part in zip(self._columns, (self._names, self.value, self._limits)):
            (column.remove_widget if narrow else column.add_widget)(part)

    def set_reading(
        self,
        value: float | None,
        say: Callable[[Any], str],
        note: str = "",
        *,
        limits: tuple[float | None, float | None] = (None, None),
        span: tuple[float, float] = (0.0, 100.0),
        points: list[Point] | None = None,
        live: bool = True,
        missing: str = "",
    ) -> None:
        warn, crit = limits
        text = say(value) if value is not None else missing or words.MISSING
        self.value.set_state(text, words.level(value, warn, crit) if value is not None else "muted")
        self.note.set_text(note)
        self.note.set_visible(bool(note))
        self._limits.set_visible(value is not None)
        self.bar.show_value(value, say, low=span[0], high=span[1], warn=warn, crit=crit)
        self.limit.set_text(f"Warns at {say(warn)}" if warn is not None else "")
        drawn = value is not None and points is not None and sum(v is not None for _, v in points) > 1
        self.trend.set_visible(drawn)
        self.set_visible(value is not None or bool(missing))
        if drawn:
            self.trend.plot(points, say, low=span[0], high=span[1], warn=warn, crit=crit, live=live)


class OverviewPage(Page):
    def __init__(self, open_page: Callable[[str], None]) -> None:
        self._open_page = open_page
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)

        summary = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.headline = text_label("Reading the system…", "title-1")
        self.subline = text_label("", "dim-label", "numeric")
        self.subline.set_visible(False)
        summary.append(self.headline)
        summary.append(self.subline)
        box.append(summary)

        self.problems = RowList("")
        self.problems.set_visible(False)
        box.append(self.problems)

        columns = tuple(Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL) for _ in range(3))
        self.readings = {
            key: ReadingRow(name, columns, page)
            for key, name, page in (
                ("cpu.temp_c", "CPU temperature", "hardware"),
                ("cpu.util_pct", "CPU load", "processes"),
                ("memory.used_pct", "Memory", "processes"),
                ("swap.used_pct", "Swap", "hardware"),
                ("gpu.temp_c", "GPU", "hardware"),
                ("gpu.vram_pct", "GPU memory", "workloads"),
            )
        }
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, css_classes=["boxed-list"])
        self.list.connect("row-activated", lambda _list, row: open_page(row.page))
        for row in self.readings.values():
            self.list.append(row)
        self.readings_group = Adw.PreferencesGroup(title="Readings")
        self.readings_group.add(self.list)
        box.append(self.readings_group)

        lower = Columns((2, 1), 24, spacing=24)
        self.storage = RowList("Storage")
        self.storage.set_visible(False)
        self.recent = RowList("Recent Events")
        see_all = Gtk.Button(label="See All", css_classes=["flat"], valign=Gtk.Align.CENTER)
        see_all.connect("clicked", lambda *_: open_page("events"))
        self.recent.set_header_suffix(see_all)
        for part in (self.storage, self.recent):
            part.set_valign(Gtk.Align.START)
            lower.append(part)
        box.append(lower)
        self._disk_columns = tuple(Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL) for _ in range(2))
        self._disks: dict[str, DiskRow] = {}
        self._narrow = False
        self.root = page_scroller(box, 1080)

    def set_narrow(self, narrow: bool) -> None:
        self._narrow = narrow
        for row in self.readings.values():
            row.set_narrow(narrow)
        for disk in self._disks.values():
            disk.bar.set_narrow(narrow)

    def update(self, data: dict[str, Any], cfg: dict[str, Any]) -> None:
        self._show_summary(data, cfg)
        self._show_readings(data, cfg)
        self._show_storage(data, cfg)
        self._show_recent(data)

    def _show_summary(self, data: dict[str, Any], cfg: dict[str, Any]) -> None:
        readings, problems = data["readings"], words.find_problems(data, cfg)
        uptime = words.value_of(readings, "system.uptime_sec")
        subline = f"Up {words.duration(uptime)}" if uptime is not None else ""
        newest = max((str(r.get("ts") or "") for r in readings.values()), default="")
        taken = f"Taken {words.at_moment(newest)}" if newest else ""
        if not data["daemon_up"]:
            headline = "Last saved readings" if readings else "No readings have been saved yet"
            subline = taken or "Monitoring begins once the service is started"
        elif not readings:
            headline, subline = "Waiting for the first readings", "They take a few seconds after the service has started"
        elif data["paused"]:
            headline, subline = "Readings from before the pause", taken
        elif problems:
            headline = f"{words.count(len(problems), 'thing needs', 'things need')} attention"
        else:
            headline = "Everything is within limits"
        self.headline.set_text(headline)
        self.subline.set_text(subline)
        self.subline.set_visible(bool(subline))
        self.problems.set_visible(bool(problems))

        def build() -> list[Gtk.Widget]:
            rows = []
            for problem in problems:
                row = action_row(problem.text, activatable=True, title_lines=6)
                row.add_prefix(problem_mark(problem.level))
                row.add_suffix(Gtk.Image(icon_name="go-next-symbolic", css_classes=["dim-label"]))
                row.update_property([Gtk.AccessibleProperty.LABEL], [f"{words.capitalised(problem.level)}: {problem.text}"])
                row.connect("activated", lambda _row, page=problem.page: self._open_page(page))
                rows.append(row)
            return rows

        self.problems.show_rows(tuple(problems), build)

    def _show_readings(self, data: dict[str, Any], cfg: dict[str, Any]) -> None:
        readings, limits, live = data["readings"], cfg["thresholds"], data["daemon_up"] and not data["paused"]

        def number(key: str) -> float | None:
            return words.value_of(readings, key)

        def show(key: str, say: Callable[[Any], str], note: str = "", missing: str = "", **more: Any) -> None:
            why = words.unreadable(readings, key)
            self.readings[key].set_reading(
                number(key), say, why or note, points=series_points(data, key), live=live, missing="Not readable" if why else missing, **more)

        fan, load = number("fan.cpu_rpm"), number("system.load_1m")
        show("cpu.temp_c", words.temperature, f"Fan {words.quantity(fan, 'rpm')}" if fan is not None else "",
             limits=(limits["cpu"]["warn_temp_c"], limits["cpu"]["crit_temp_c"]), span=TEMPERATURES)
        show("cpu.util_pct", words.percent, f"Load average {load:.1f}" if load is not None else "")
        used, total = number("memory.used_gib"), number("memory.total_gib")
        show("memory.used_pct", words.percent,
             words.part_of(used, total) if used is not None and total is not None else "",
             limits=(limits["memory"]["warn_used_pct"], limits["memory"]["crit_used_pct"]))
        used, total = number("swap.used_gib"), number("swap.total_gib")
        show("swap.used_pct", words.percent, "" if used is None or total is None else words.part_of(used, total) if total else "Not set up")

        asleep = words.gpu_state(readings) == "asleep"
        facts = [
            words.percent(number("gpu.util_pct")) + " load" if number("gpu.util_pct") is not None else "",
            words.quantity(number("gpu.power_w"), "W") if number("gpu.power_w") is not None else "",
        ]
        self.readings["gpu.temp_c"].name.set_text("GPU" if asleep else "GPU temperature")
        show("gpu.temp_c", words.temperature, "Powered down to save energy" if asleep else ", ".join(f for f in facts if f),
             limits=(limits["gpu"]["warn_temp_c"], limits["gpu"]["crit_temp_c"]), span=TEMPERATURES,
             missing="Asleep" if asleep else "")
        vram, vram_total = number("gpu.vram_used_mib"), number("gpu.vram_total_mib")
        show("gpu.vram_pct", words.percent,
             f"{vram / 1024:.1f} of {words.gib(vram_total / 1024)}" if vram is not None and vram_total else "",
             limits=(limits["gpu"]["warn_vram_pct"], limits["gpu"]["crit_vram_pct"]))
        self.readings_group.set_visible(any(row.get_visible() for row in self.readings.values()))

        points = series_points(data, "cpu.temp_c")
        span = points[-1][0] - points[0][0] if len(points) > 1 else 0
        self.readings_group.set_description(f"Lines show the last {words.duration(round(span / 60) * 60 or span)}" if span and live else "")

    def _show_storage(self, data: dict[str, Any], cfg: dict[str, Any]) -> None:
        readings, limits = data["readings"], cfg["thresholds"]["filesystem"]
        found = words.disks(readings)
        ssd = words.value_of(readings, "nvme.temp_c")
        self.storage.set_visible(bool(found) or ssd is not None)

        def build() -> list[Gtk.Widget]:
            self._disks = {str(fs.get("mountpoint")): DiskRow(str(fs.get("mountpoint")), self._disk_columns, self._narrow) for fs in found}
            self._ssd = action_row("SSD temperature")
            self._ssd_value = StatusText(css=("numeric",), end=True)
            self._ssd.add_suffix(self._ssd_value)
            return [*self._disks.values(), *([self._ssd] if ssd is not None else [])]

        self.storage.show_rows((tuple(str(fs.get("mountpoint")) for fs in found), ssd is not None), build)
        for fs in found:
            self._disks[str(fs.get("mountpoint"))].set_disk(fs, limits)
        if ssd is not None:
            self._ssd_value.set_state(words.temperature(ssd))

    def _show_recent(self, data: dict[str, Any]) -> None:
        entries = words.group_runs(words.event_entries(data["events"]))[:_RECENT]
        self.recent.set_visible(bool(entries) or bool(data["readings"]))

        def build() -> list[Gtk.Widget]:
            if not entries:
                return [action_row("Nothing has been recorded yet", css_classes=["dim-label"])]
            times = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
            return [EventRow(entry, words.stamp(entry.at), times) for entry in entries]

        self.recent.show_rows(tuple((e.at, e.text) for e in entries), build)


class DiskRow(Adw.ActionRow):
    """How full a watched disk is, and whether it can be written to."""

    def __init__(self, mountpoint: str, columns: tuple[Gtk.SizeGroup, ...], narrow: bool = False) -> None:
        super().__init__()
        name_row(self, words.disk_name(mountpoint))
        self.bar = LimitBar(140)
        self.bar.set_narrow(narrow)
        self.value = StatusText(css=("numeric",), end=True)
        for part, column in zip((self.bar, self.value), columns):
            self.add_suffix(part)
            column.add_widget(part)

    def set_disk(self, fs: dict[str, Any], limits: dict[str, Any]) -> None:
        warn, crit = limits["warn_used_pct"], limits["crit_used_pct"]
        used, where = fs.get("used_pct"), str(fs.get("mountpoint"))
        mounted = bool(fs.get("mounted"))
        self.bar.set_visible(mounted and words.is_number(used))
        free = f", {words.gib(fs['free_gib'])} free" if mounted and words.is_number(fs.get("free_gib")) else ""
        self.set_subtitle(f"{where}{free}")
        if not mounted:
            self.value.set_state("Not mounted", "muted")
        elif fs.get("mode") == "ro":
            self.value.set_state("Read-only", "critical")
        else:
            level = words.level(float(used), warn, crit) if words.is_number(used) else "muted"
            self.value.set_state(words.percent(used), level)
        self.bar.show_value(float(used) if words.is_number(used) else None, words.percent, warn=warn, crit=crit)


def problem_mark(level: str) -> Gtk.Widget:
    """The icon that stands before a sentence about a problem. Its space stays empty when there is none."""
    mark = StatusText()
    mark.set_state("", level)
    mark.set_size_request(16, -1)
    mark.label.set_visible(False)
    if level != "ok":
        mark.set_tooltip_text(words.capitalised(level))
    return mark


def lead_in(entry: words.Entry, when: str, times: Gtk.SizeGroup) -> Gtk.Widget:
    """The time of an event and whether it was a problem."""
    lead = Gtk.Box(spacing=12, valign=Gtk.Align.CENTER)
    time = Gtk.Label(label=when, xalign=0.0, css_classes=["dim-label", "numeric"])
    times.add_widget(time)
    lead.append(time)
    lead.append(problem_mark(entry.level))
    return lead


class EventRow(Adw.ActionRow):
    """One line of history."""

    def __init__(self, entry: words.Entry, when: str, times: Gtk.SizeGroup) -> None:
        super().__init__(title_lines=3, subtitle_lines=2)
        name_row(self, entry.text, entry.detail)
        if len(entry.text) > 200:
            self.set_tooltip_text(entry.text)
        self.add_prefix(lead_in(entry, when, times))
