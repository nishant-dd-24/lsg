"""Hardware: every sensor, grouped by the part it belongs to."""
from __future__ import annotations

import pytest

from tests import samples
from tests.ui.tools import least_width, plain, rows, texts

from lsg.ui.hardware import HardwarePage, idle_shares, name_cores  # noqa: E402


@pytest.fixture
def page():
    return HardwarePage()


def block(shown):
    return (shown.get_visible(), plain(shown.value.get_text()), shown.value.level, shown.chart.get_visible())


def test_charts_show_the_value_and_its_past(page, cfg):
    page.update(samples.snapshot("trouble"), cfg)
    assert page.state.state == "content"
    assert block(page.cpu_heat) == (True, "97 °C", "critical", True)
    assert block(page.cpu_load) == (True, "93%", "ok", True)  # a busy CPU is not a problem
    assert block(page.memory) == (True, "91%", "warning", True)
    assert block(page.swap) == (True, "74%", "ok", True)
    assert block(page.gpu_heat) == (True, "84 °C", "warning", True)


def test_a_reading_this_computer_lacks_takes_no_space(page, cfg):
    data = samples.snapshot("normal")
    for source in (data["readings"], data["series"]):
        source.pop("swap.used_pct")
    data["series"].pop("memory.used_pct")
    data["readings"]["cpu.temp_c"] = samples.reading(None, "ERROR", "no sensor")
    data["series"].pop("cpu.temp_c")
    page.update(data, cfg)
    assert not page.swap.get_visible()
    assert page.memory.empty.get_text() == "The chart starts with the next reading." and page.memory.empty.get_visible()
    assert page.cpu_heat.get_visible() and page.cpu_heat.empty.get_text() == "Could not be read. No sensor."


def test_waiting_and_never_run(page, cfg):
    page.update(samples.snapshot("empty"), cfg)
    assert page.state.state == "loading"
    page.update(samples.snapshot("new"), cfg)
    assert texts(page.state) == ["No Readings Saved Yet", "They appear here once the service is started."]


# ---------------------------------------------------------------- swap


def shown(group):
    return [plain(text) for text in texts(group)] if group.get_visible() else []


def test_swap_use_and_what_moves(page, cfg):
    page.update(samples.snapshot("trouble"), cfg)
    assert shown(page.swap_use.usage) == [
        "Swap Use", "In use", "5.9 of 8.0 GiB", "Moving back to memory", "4,608 pages per second, 431 MiB since startup", "18 MiB per second",
        "Moving out to swap", "307 pages per second, 2.4 GiB since startup", "1 MiB per second"]
    page.update(samples.snapshot("normal"), cfg)
    assert shown(page.swap_use.usage)[4:6] == ["431 MiB since startup", "Nothing right now"]
    page.update(samples.snapshot("paused"), cfg)  # an old speed says nothing about now
    assert shown(page.swap_use.usage)[5] == "—"


def test_whose_memory_is_in_swap(page, cfg):
    page.update(samples.snapshot("normal"), cfg)
    assert shown(page.swap_use.programs) == [
        "Programs in Swap", "chrome", "26 processes", "100 MiB", "firefox", "50 MiB", "gnome-shell", "33 MiB",
        "Not tied to one program", "Shared memory, and copies of data that is also back in memory", "21 MiB"]
    assert shown(page.swap_use.areas) == ["Where Swap Is Kept", "/swap.img", "File", "0.2 of 8.0 GiB"]
    page.update(samples.snapshot("extreme"), cfg)
    assert "4 other programs" in shown(page.swap_use.programs) and len(page.swap_use.programs.rows) == 9


def test_a_computer_without_swap(page, cfg):
    data = samples.snapshot("normal")
    data["readings"] |= {"swap.used_gib": samples.reading(0.0), "swap.total_gib": samples.reading(0.0)}
    data["swap"] = {"areas": [], "programs": [], "in_kib": 0, "out_kib": 0}
    page.update(data, cfg)
    assert shown(page.swap_use.usage) == ["Swap Use", "In use", "Not set up"]
    assert not page.swap_use.programs.get_visible() and not page.swap_use.areas.get_visible()


# ---------------------------------------------------------------- cores


def core(core_id, temp, kind="P", alarm=False):
    return {"core_id": core_id, "label": f"Core {core_id}", "kind": kind, "temp_c": temp, "crit_alarm": alarm}


def cpu(cpu_id, core_id, load, mhz=2400.0, **more):
    return {"cpu_id": cpu_id, "core_id": core_id, "util_pct": load, "freq_mhz": mhz, **more}


def with_cores(cores, cpus):
    data = samples.snapshot("normal")
    data["deep"] = {"cores": cores, "cpus": cpus}
    return data


def table(page):
    grid, lines = page.cores.grid, {}
    child = grid.get_first_child()
    while child is not None:
        column, row, _, _ = grid.query_child(child)
        lines.setdefault(row, {})[column] = " ".join(texts(child)) if child.get_visible() else None
        child = child.get_next_sibling()
    return [[plain(text) for _, text in sorted(line.items()) if text is not None] for _, line in sorted(lines.items())]


def test_cores_are_named_by_kind_and_numbered_from_one():
    assert name_cores([core(0, 1), core(4, 1), core(8, 1, "E"), core(9, 1, "")]) == ["Performance 1", "Performance 2", "Efficiency 1", "Core 1"]


def test_each_core_has_its_heat_the_load_of_its_threads_and_its_speed(page, cfg):
    page.update(with_cores([core(0, 60.0), core(4, 84.0, "E"), core(5, 95.0, "E")], [cpu(0, 0, 12.4, 800.0), cpu(1, 0, 40.0, 4500.0), cpu(2, 4, 99.0), cpu(3, 5, 7.0)]), cfg)
    assert table(page) == [
        ["Core", "Temperature", "Load per Thread", "Speed"],
        ["Performance 1", "60 °C", "12%", "40%", "4.5 GHz"],
        ["Efficiency 1", "84 °C", "99%", "2.4 GHz"],
        ["Efficiency 2", "95 °C", "7%", "2.4 GHz"],
    ]
    assert [set(heat.get_css_classes()) - {"numeric"} for heat in page.cores._cores] == [set(), {"warning", "lsg-over"}, {"error", "lsg-over"}]


def test_cores_update_in_place(page, cfg):
    page.update(with_cores([core(0, 60.0)], [cpu(0, 0, 12.0)]), cfg)
    heat, share = page.cores._cores[0], page.cores._threads[0][1]
    page.update(with_cores([core(0, 72.4, alarm=True)], [cpu(0, 0, 13.0)]), cfg)
    assert page.cores._cores[0] is heat and page.cores._threads[0][1] is share
    assert plain(heat.get_text()) == "72 °C" and "error" in heat.get_css_classes() and share.get_text() == "13%"
    page.update(with_cores([core(0, 60.0), core(1, 60.0)], [cpu(0, 0, 12.0), cpu(1, 1, 1.0)]), cfg)
    assert len(table(page)) == 3


def test_missing_core_values_are_dashes(page, cfg):
    page.update(with_cores([core(0, None, "")], [cpu(0, 0, None, None)]), cfg)
    assert table(page)[1] == ["Core 1", "—", "—", "—"]
    page.update(with_cores([], [cpu(0, 3, 5.0), cpu(1, 3, 6.0)]), cfg)  # no sensors, but the load is known
    assert table(page)[1] == ["Core 1", "—", "5%", "6%", "2.4 GHz"]


@pytest.mark.parametrize(("kind", "deep", "expected"), [
    ("normal", None, "Waiting for the first detailed readings"),
    ("offline", None, "Per-core readings need the background service"),
    ("normal", {"cores": [], "cpus": []}, "This computer reports nothing per core"),
])
def test_why_there_are_no_cores(page, cfg, kind, deep, expected):
    page.update({**samples.snapshot(kind), "deep": deep}, cfg)
    assert texts(page.cores) == ["Cores", expected] and not page.idle.get_visible()


def test_a_narrow_window_keeps_the_numbers(page, cfg):
    page.update(samples.snapshot("trouble"), cfg)
    wide = least_width(page.cores.grid)
    page.set_narrow(True)
    assert table(page)[0] == ["Core", "Temperature", "Load per Thread"] and least_width(page.cores.grid) < wide
    assert least_width(page.root) <= 360
    page.set_narrow(False)
    assert least_width(page.cores.grid) == wide


def test_sleep_states_are_ordered_by_depth_whatever_they_are_called():
    intel = [{"cstate_pct": {"C0": 20.0, "POLL": 0.0, "C1E": 10.0, "C6": 30.0, "C10": 40.0}}, {"cstate_pct": {}}]
    assert [(name, round(share)) for name, share in idle_shares(intel)] == [("Working", 20), ("Light sleep", 10), ("Deep sleep", 30), ("Deepest sleep", 40)]
    amd = [{"cstate_pct": {"POLL": 2.0, "C1_ACPI": 48.0, "C2_ACPI": 50.0}}]
    assert [round(share) for _, share in idle_shares(amd)] == [0, 50, 0, 50]
    assert sum(share for _, share in idle_shares([{"cstate_pct": {"C0": 3.0, "C1": 1.0}}])) == 100
    assert idle_shares([]) is None and idle_shares([{"cstate_pct": None}]) is None


# ---------------------------------------------------------------- graphics, storage, sensors


def test_gpu_states(page, cfg):
    page.update(samples.snapshot("awake"), cfg)
    assert page.graphics.get_visible() and plain(" ".join(texts(page.gpu))) == "Graphics GPU Awake GPU memory 5.0 of 8.0 GiB Power 61 W of 115 W"
    page.update(samples.snapshot("normal"), cfg)
    assert not page.graphics.get_visible() and texts(page.gpu) == ["Graphics", "GPU", "Powered down to save energy", "Asleep"]
    data = samples.snapshot("normal")
    data["readings"] |= {key: samples.reading(None, "ERROR", "driver not loaded") for key in ("gpu.temp_c", "gpu.util_pct", "gpu.processes")}
    page.update(data, cfg)
    assert texts(page.gpu) == ["Graphics", "GPU", "Driver not loaded.", "Not readable"]
    data["readings"] = {k: r for k, r in data["readings"].items() if not k.startswith("gpu.")}
    page.update(data, cfg)
    assert not page.gpu.get_visible()


def test_gpu_memory_is_judged_by_its_share(page, cfg):
    data = samples.snapshot("trouble")
    page.update(data, cfg)
    assert plain(page.gpu_memory.value.get_text()) == "7.6 of 8.0 GiB" and page.gpu_memory.value.level == "critical"


def test_disks_and_other_sensors(page, cfg):
    page.update(samples.snapshot("trouble"), cfg)
    assert list(rows(page.storage)) == ["System disk", "Home disk", "Archive disk", "Backup disk"]
    shown = [plain(t) for t in texts(page.sensors)]
    assert shown == ["Other Sensors", "CPU package", "99 °C", "SSD", "44 °C", "CPU fan", "4,870 rpm", "GPU fan", "2,510 rpm", "Load average", "18.4"]
    assert page._sensor_rows["cpu.package_temp_c"].value.level == "critical"
    data = samples.snapshot("normal")
    data["readings"] = {"cpu.util_pct": samples.reading(5.0)}
    page.update(data, cfg)
    assert not page.sensors.get_visible() and not page.storage.get_visible()
