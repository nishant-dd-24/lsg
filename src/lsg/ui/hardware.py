"""Hardware: every sensor, grouped by the part it belongs to."""
from __future__ import annotations

from typing import Any, Callable, Sequence

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from lsg.collectors.swap import PAGE_KIB
from lsg.ui import words
from lsg.ui.charts import LimitBar, Point, ShareBar, ShareKey, TrendChart
from lsg.ui.layouts import Columns, WrapRow
from lsg.ui.overview import TEMPERATURES, DiskRow, series_points
from lsg.ui.widgets import ListState, Page, RowList, StatusText, ValueRow, page_scroller, text_label

IDLE_STATES = ("Working", "Light sleep", "Deep sleep", "Deepest sleep")


def idle_shares(cpus: Sequence[dict[str, Any]]) -> list[tuple[str, float]] | None:
    """How the CPU spent its time, averaged over all CPUs and scaled to 100%.

    State names differ between machines (C6, C10, C3_ACPI), but the kernel always lists them from
    lightest to deepest.
    """
    order: list[str] = []
    totals: dict[str, float] = {}
    for cpu in cpus:
        for state, share in (cpu.get("cstate_pct") or {}).items():
            if words.is_number(share):
                order += [state] if state not in totals else []
                totals[state] = totals.get(state, 0.0) + share
    whole = sum(totals.values())
    if whole <= 0:
        return None
    sleeping = [s for s in order if s not in ("C0", "POLL")]
    shares = [totals.get("C0", 0.0), totals.get("POLL", 0.0), 0.0, 0.0]
    for depth, state in enumerate(sleeping):
        shares[3 if depth and depth == len(sleeping) - 1 else 2 if depth else 1] += totals[state]
    return [(name, share / whole * 100) for name, share in zip(IDLE_STATES, shares)]


def name_cores(cores: Sequence[dict[str, Any]]) -> list[str]:
    """Number cores from 1 within their kind; the kernel's own numbers have gaps."""
    kinds = {"P": "Performance", "E": "Efficiency"}
    seen: dict[str, int] = {}
    names = []
    for core in cores:
        kind = kinds.get(str(core.get("kind", "")).upper(), "Core")
        seen[kind] = seen.get(kind, 0) + 1
        names.append(f"{kind} {seen[kind]}")
    return names


class ChartBlock(Gtk.Box):
    """A titled chart of one measure with its current value."""

    def __init__(self, title: str, height: int = 132) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        head = Gtk.Box(spacing=12)
        name = text_label(title, "heading")
        name.set_hexpand(True)
        head.append(name)
        self.value = StatusText(css=("numeric",), end=True)
        head.append(self.value)
        self.chart = TrendChart(height, axes=True)
        self.empty = text_label("", "dim-label")
        self.append(head)
        self.append(self.chart)
        self.append(self.empty)

    def show_reading(
        self,
        value: float | None,
        say: Callable[[Any], str],
        points: list[Point],
        *,
        limits: tuple[float | None, float | None] = (None, None),
        span: tuple[float, float] = (0.0, 100.0),
        live: bool = True,
        failure: str | None = None,
    ) -> None:
        """Show a reading and its past, why it could not be read, or nothing when this computer does not have it."""
        self.value.set_state("" if value is None else say(value), words.level(value, *limits))
        drawn = sum(v is not None for _, v in points) > 1
        self.set_visible(value is not None or drawn or failure is not None)
        self.chart.set_visible(drawn)
        self.empty.set_visible(not drawn)
        self.empty.set_text(f"Could not be read. {failure}" if failure else "The chart starts with the next reading.")
        if drawn:
            self.chart.plot(points, say, low=span[0], high=span[1], warn=limits[0], crit=limits[1], live=live)


class CoreTable(Adw.PreferencesGroup):
    """One line per core: its temperature, the load of each of its threads and its speed."""

    def __init__(self) -> None:
        super().__init__(title="Cores")
        self.empty = text_label("", "dim-label")
        self.add(self.empty)
        self.grid = Gtk.Grid(column_spacing=18, row_spacing=0, css_classes=["lsg-table"])
        # A computer with many threads per core, or large text, scrolls the table instead of widening the page
        self.table = Gtk.ScrolledWindow(child=self.grid, vscrollbar_policy=Gtk.PolicyType.NEVER, overflow=Gtk.Overflow.HIDDEN, css_classes=["card"])
        self.add(self.table)
        self._built: Any = None
        self._narrow = False
        self._cores: list[Gtk.Label] = []
        self._threads: dict[int, tuple[LimitBar, Gtk.Label]] = {}
        self._speeds: list[Gtk.Label] = []

    def set_narrow(self, narrow: bool) -> None:
        """Keep the numbers and drop their bars and the speeds."""
        self._narrow = narrow
        self.grid.set_column_spacing(12 if narrow else 18)
        for bar, _ in self._threads.values():
            bar.set_visible(not narrow)
        for speed in self._speeds:
            speed.set_visible(not narrow)

    def _build(self, cores: Sequence[dict[str, Any]], threads: Sequence[list[dict[str, Any]]]) -> None:
        while (child := self.grid.get_first_child()) is not None:
            self.grid.remove(child)
        self._cores, self._threads, self._speeds = [], {}, []
        widest = max((len(t) for t in threads), default=1) or 1
        load = "Load" if widest == 1 else "Load per Thread"
        for column, (title, across, xalign) in enumerate((("Core", 1, 0.0), ("Temperature", 1, 1.0), (load, widest, 0.0), ("Speed", 1, 1.0))):
            head = Gtk.Label(label=title, xalign=xalign, css_classes=["dim-label", "caption-heading"])
            self.grid.attach(head, column if column < 3 else 2 + widest, 0, across, 1)
            if title == "Speed":
                self._speeds.append(head)
        for row, (name, core, cpus) in enumerate(zip(name_cores(cores), cores, threads), start=1):
            ids = [str(c["cpu_id"]) for c in cpus]
            label = Gtk.Label(label=name, xalign=0.0, hexpand=True)
            label.set_tooltip_text(f"{core.get('label') or 'Core'}: CPU {words.listing(ids, 8)}" if ids else str(core.get("label") or name))
            self.grid.attach(label, 0, row, 1, 1)
            heat = Gtk.Label(xalign=1.0, css_classes=["numeric"])
            self.grid.attach(heat, 1, row, 1, 1)
            self._cores.append(heat)
            for place, cpu in enumerate(cpus):
                cell = Gtk.Box(spacing=8, hexpand=True)
                bar = LimitBar(56)
                bar.set_hexpand(True)
                share = Gtk.Label(width_chars=5, xalign=1.0, css_classes=["numeric"])
                cell.append(bar)
                cell.append(share)
                self.grid.attach(cell, 2 + place, row, 1, 1)
                self._threads[int(cpu["cpu_id"])] = (bar, share)
            speed = Gtk.Label(xalign=1.0, width_chars=8, css_classes=["numeric"])
            self.grid.attach(speed, 2 + widest, row, 1, 1)
            self._speeds.append(speed)
        self.set_narrow(self._narrow)

    def show_cores(self, cores: list[dict[str, Any]], cpus: list[dict[str, Any]], limits: dict[str, Any], waiting: str) -> None:
        if not cores and cpus:
            cores = [{"core_id": c, "kind": "", "label": ""} for c in dict.fromkeys(cpu.get("core_id") for cpu in cpus)]
        self.table.set_visible(bool(cores))
        self.empty.set_visible(not cores)
        self.empty.set_text(waiting)
        if not cores:
            return
        threads = [[cpu for cpu in cpus if cpu.get("core_id") == core.get("core_id")] for core in cores]
        shape = tuple((c.get("core_id"), c.get("kind"), tuple(t["cpu_id"] for t in ts)) for c, ts in zip(cores, threads))
        if shape != self._built:
            self._build(cores, threads)
            self._built = shape
        for core, own, heat, speed in zip(cores, threads, self._cores, self._speeds[1:]):
            value = float(core["temp_c"]) if words.is_number(core.get("temp_c")) else None
            level = "critical" if core.get("crit_alarm") else words.level(value, limits["warn_temp_c"], limits["crit_temp_c"])
            heat.set_text(words.temperature(value))
            # The colour marks the hot cores among the others; the icon is on the CPU's own reading
            heat.set_css_classes(["numeric", *({"warning": ["warning", "lsg-over"], "critical": ["error", "lsg-over"]}.get(level, []))])
            speeds = [c["freq_mhz"] for c in own if words.is_number(c.get("freq_mhz"))]
            speed.set_text(words.frequency(max(speeds)) if speeds else words.MISSING)
            for cpu in own:
                bar, share = self._threads[int(cpu["cpu_id"])]
                load = float(cpu["util_pct"]) if words.is_number(cpu.get("util_pct")) else None
                bar.show_value(load, words.percent)
                share.set_text(words.percent(load))


class IdleBlock(Adw.PreferencesGroup):
    """How much of the time the CPU could sleep, and how deeply."""

    def __init__(self) -> None:
        super().__init__(title="CPU Sleep")
        self.bar = ShareBar()
        keys = WrapRow(18)
        self._shares: list[Gtk.Label] = []
        for name, strength in zip(IDLE_STATES, ShareBar.STRENGTHS):
            key = Gtk.Box(spacing=6)
            key.append(ShareKey(strength))
            key.append(Gtk.Label(label=name, css_classes=["dim-label"]))
            share = Gtk.Label(css_classes=["numeric"])
            key.append(share)
            self._shares.append(share)
            keys.append(key)
        both = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        both.append(self.bar)
        both.append(keys)
        self.add(both)

    def show_cpus(self, cpus: list[dict[str, Any]]) -> None:
        shares = idle_shares(cpus)
        self.set_visible(shares is not None)
        if shares is not None:
            self.bar.show_shares(shares)
            for label, (_, share) in zip(self._shares, shares):
                label.set_text(words.percent(share))


class SwapBlock(Gtk.Box):
    """How full swap is, what moves in and out of it, and whose memory is in there."""

    SHOWN = 8

    def __init__(self) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        self.usage = RowList("Swap Use")
        page = "Memory moves in pages, the smallest pieces the system handles"
        self.used = ValueRow("In use")
        self.back = ValueRow("Moving back to memory", tooltip=page)
        self.out = ValueRow("Moving out to swap", tooltip=page)
        self.areas = RowList("Where Swap Is Kept")
        self.programs = RowList("Programs in Swap")
        self.usage.show_rows("fixed", lambda: [self.used, self.back, self.out])
        for part in (self.usage, self.programs, self.areas):
            self.append(part)

    def show_swap(self, swap: dict[str, Any], number: Callable[[str], float | None], live: bool) -> None:
        used, total = number("swap.used_gib"), number("swap.total_gib")
        self.used.set_visible(used is not None and total is not None)
        if used is not None and total is not None:
            self.used.set_value(words.part_of(used, total) if total else "Not set up", "ok" if total else "muted")
        for row, key, ever in ((self.back, "swap.in_kib_s", swap.get("in_kib")), (self.out, "swap.out_kib_s", swap.get("out_kib"))):
            rate = number(key) if live else None
            row.set_visible(bool(total) and (rate is not None or ever is not None))
            row.set_value(words.MISSING if rate is None else f"{words.data_size(rate * 1024)} per second" if rate else "Nothing right now")
            pages = words.count(max(1, round(rate / PAGE_KIB)), "page") + " per second" if rate else ""
            row.set_subtitle(words.capitalised(", ".join(f for f in (pages, f"{words.kib(ever)} since startup" if ever is not None else "") if f)))
        self.usage.set_visible(any(row.get_visible() for row in (self.used, self.back, self.out)))

        kinds = {"file": "File", "partition": "Partition", "zram": "Compressed memory"}
        areas = [(a["path"], kinds.get(a["kind"], ""), words.part_of(a["used_kib"] / 1024**2, a["size_kib"] / 1024**2)) for a in swap.get("areas") or []]
        self._show(self.areas, areas)

        programs = swap.get("programs") or []
        lines = [(p["name"], words.count(p["processes"], "process", "processes") if p["processes"] > 1 else "", words.kib(p["swap_kib"])) for p in programs[: self.SHOWN]]
        rest = programs[self.SHOWN :]
        if rest:
            lines.append((words.count(len(rest), "other program"), "", words.kib(sum(p["swap_kib"] for p in rest))))
        shared = sum(a["used_kib"] for a in swap.get("areas") or []) - sum(p["swap_kib"] for p in programs)
        if shared >= 1024:
            lines.append(("Not tied to one program", "Shared memory, and copies of data that is also back in memory", words.kib(shared)))
        self._show(self.programs, lines)

    @staticmethod
    def _show(group: RowList, lines: list[tuple[str, str, str]]) -> None:
        def build() -> list[Gtk.Widget]:
            rows = []
            for title, subtitle, value in lines:
                row = ValueRow(title, subtitle)
                row.set_title_lines(2)
                row.set_value(value)
                rows.append(row)
            return rows

        group.set_visible(bool(lines))
        group.show_rows(tuple(lines), build)


class HardwarePage(Page):
    def __init__(self) -> None:
        columns = Columns((2, 1), 36, spacing=36)
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)

        processor = Columns((2, 1), 17, spacing=24)
        self.cpu_heat = ChartBlock("CPU Temperature")
        self.cpu_load = ChartBlock("CPU Load")
        processor.append(self.cpu_heat)
        processor.append(self.cpu_load)
        self.cores = CoreTable()
        self.idle = IdleBlock()

        memory = Columns((2, 1), 17, spacing=24)
        self.memory = ChartBlock("Memory")
        self.swap = ChartBlock("Swap")
        memory.append(self.memory)
        memory.append(self.swap)
        self.swap_use = SwapBlock()
        self.graphics = Columns((2, 1), 17, spacing=24)
        self.gpu_heat = ChartBlock("GPU Temperature")
        self.gpu_load = ChartBlock("GPU Load")
        self.graphics.append(self.gpu_heat)
        self.graphics.append(self.gpu_load)
        self.gpu = RowList("Graphics")
        self.gpu_state = ValueRow("GPU")
        self.gpu_memory = ValueRow("GPU memory")
        self.gpu_power = ValueRow("Power")
        self.gpu.show_rows("fixed", lambda: [self.gpu_state, self.gpu_memory, self.gpu_power])
        self.storage = RowList("Storage")
        self.sensors = RowList("Other Sensors")
        self._sensor_rows = {
            "cpu.package_temp_c": ValueRow("CPU package", tooltip="The hottest point the CPU reports for the whole chip"),
            "nvme.temp_c": ValueRow("SSD"),
            "fan.cpu_rpm": ValueRow("CPU fan"),
            "fan.gpu_rpm": ValueRow("GPU fan"),
            "system.load_1m": ValueRow("Load average", tooltip="Programs running or waiting, averaged over the last minute"),
        }
        self.sensors.show_rows("fixed", lambda: list(self._sensor_rows.values()))
        for part in (processor, self.cores, self.idle, self.graphics, self.gpu):
            left.append(part)
        for part in (memory, self.swap_use, self.storage, self.sensors):
            right.append(part)
        columns.append(left)
        columns.append(right)
        self._disks: dict[str, DiskRow] = {}
        self._disk_columns = tuple(Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL) for _ in range(2))
        self.state = ListState(page_scroller(columns, 1480))
        self.root = self.state
        self._narrow = False

    def set_narrow(self, narrow: bool) -> None:
        self._narrow = narrow
        self.cores.set_narrow(narrow)
        for disk in self._disks.values():
            disk.bar.set_narrow(narrow)

    def update(self, data: dict[str, Any], cfg: dict[str, Any]) -> None:
        readings, limits = data["readings"], cfg["thresholds"]
        deep = data.get("deep") if isinstance(data.get("deep"), dict) else None
        live = data["daemon_up"] and not data["paused"]
        if readings:
            self.state.show_content()
        elif data["daemon_up"]:
            self.state.show_loading("Waiting for the first readings…")
        else:
            self.state.show_message("No Readings Saved Yet", "They appear here once the service is started.")

        def number(key: str) -> float | None:
            return words.value_of(readings, key)

        def plot(block: ChartBlock, key: str, say: Callable[[Any], str], **more: Any) -> None:
            block.show_reading(number(key), say, series_points(data, key), live=live, failure=words.unreadable(readings, key), **more)

        cpu, gpu, ram = limits["cpu"], limits["gpu"], limits["memory"]
        plot(self.cpu_heat, "cpu.temp_c", words.temperature, limits=(cpu["warn_temp_c"], cpu["crit_temp_c"]), span=TEMPERATURES)
        plot(self.cpu_load, "cpu.util_pct", words.percent)
        plot(self.memory, "memory.used_pct", words.percent, limits=(ram["warn_used_pct"], ram["crit_used_pct"]))
        plot(self.swap, "swap.used_pct", words.percent)
        self.swap_use.show_swap(data.get("swap") or {}, number, live)

        waiting = "Waiting for the first detailed readings" if data["daemon_up"] else "Per-core readings need the background service"
        cores, cpus = ((deep.get(k) or []) for k in ("cores", "cpus")) if deep else ([], [])
        if deep is not None and not cores and not cpus:
            waiting = "This computer reports nothing per core"
        self.cores.show_cores(cores, cpus, cpu, waiting)
        self.idle.show_cpus(cpus)

        state = words.gpu_state(readings)
        self.graphics.set_visible(state == "awake")
        if state == "awake":
            plot(self.gpu_heat, "gpu.temp_c", words.temperature, limits=(gpu["warn_temp_c"], gpu["crit_temp_c"]), span=TEMPERATURES)
            plot(self.gpu_load, "gpu.util_pct", words.percent)
        self.gpu.set_visible(state != "absent")
        self.gpu_state.set_value({"awake": "Awake", "asleep": "Asleep"}.get(state, "Not readable"), "muted" if state == "unreadable" else "ok")
        self.gpu_state.set_subtitle("Powered down to save energy" if state == "asleep" else words.unreadable(readings, "gpu.temp_c") or "")
        used, total = number("gpu.vram_used_mib"), number("gpu.vram_total_mib")
        self.gpu_memory.set_visible(used is not None)
        if used is not None:
            share = number("gpu.vram_pct")
            of = f" of {words.gib(total / 1024)}" if total else ""
            self.gpu_memory.set_value(f"{used / 1024:.1f}{of}", words.level(share, gpu["warn_vram_pct"], gpu["crit_vram_pct"]))
        power, cap = number("gpu.power_w"), number("gpu.power_limit_w")
        self.gpu_power.set_visible(power is not None)
        self.gpu_power.set_value(words.quantity(power, "W") + (f" of {words.quantity(cap, 'W')}" if cap else ""))

        self._show_storage(readings, limits["filesystem"])
        package = number("cpu.package_temp_c")
        for key, say in (("cpu.package_temp_c", words.temperature), ("nvme.temp_c", words.temperature),
                         ("fan.cpu_rpm", lambda v: words.quantity(v, "rpm")), ("fan.gpu_rpm", lambda v: words.quantity(v, "rpm")),
                         ("system.load_1m", lambda v: f"{v:.1f}")):
            value = number(key)
            self._sensor_rows[key].set_visible(value is not None)
            if value is not None:
                self._sensor_rows[key].set_value(say(value))
        self._sensor_rows["cpu.package_temp_c"].value.set_state(
            words.temperature(package), words.level(package, cpu["warn_temp_c"], cpu["crit_temp_c"]))
        self.sensors.set_visible(any(row.get_visible() for row in self._sensor_rows.values()))

    def _show_storage(self, readings: dict[str, Any], limits: dict[str, Any]) -> None:
        found = words.disks(readings)
        self.storage.set_visible(bool(found))

        def build() -> list[Gtk.Widget]:
            self._disks = {str(fs.get("mountpoint")): DiskRow(str(fs.get("mountpoint")), self._disk_columns, self._narrow) for fs in found}
            return list(self._disks.values())

        self.storage.show_rows(tuple(str(fs.get("mountpoint")) for fs in found), build)
        for fs in found:
            self._disks[str(fs.get("mountpoint"))].set_disk(fs, limits)
