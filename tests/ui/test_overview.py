"""Overview: is anything wrong, how close is each reading to its limit, and what happened lately."""
from __future__ import annotations

import pytest

from tests import samples
from tests.ui.tools import buttons, icons, plain, rows, texts

from lsg.ui.overview import OverviewPage, series_points  # noqa: E402


@pytest.fixture
def opened():
    return []


@pytest.fixture
def page(opened):
    return OverviewPage(opened.append)


def value(page, key):
    row = page.readings[key]
    return plain(row.value.get_text()), row.value.level, plain(row.note.get_text()) if row.note.get_visible() else ""


@pytest.mark.parametrize(("kind", "headline", "subline"), [
    ("normal", "Everything is within limits", "Up 3 h 3 min"),
    ("trouble", "11 things need attention", "Up 3 h 3 min"),
    ("empty", "Waiting for the first readings", "They take a few seconds after the service has started"),
    ("new", "No readings have been saved yet", "Monitoring begins once the service is started"),
])
def test_the_headline_answers_whether_anything_is_wrong(page, cfg, kind, headline, subline):
    assert page.headline.get_text() == "Reading the system…"
    page.update(samples.snapshot(kind), cfg)
    assert page.headline.get_text() == headline and plain(page.subline.get_text()) == subline


@pytest.mark.parametrize(("kind", "headline"), [("offline", "Last saved readings"), ("paused", "Readings from before the pause")])
def test_old_readings_are_named_as_old(page, cfg, kind, headline):
    page.update(samples.snapshot(kind), cfg)
    assert page.headline.get_text() == headline and page.subline.get_text().startswith("Taken ")
    assert not page.problems.get_visible() and not page.readings_group.get_description()


def test_one_problem_and_many(page, cfg):
    data = samples.snapshot("normal")
    data["readings"]["cpu.temp_c"] = samples.reading(85.0)
    page.update(data, cfg)
    assert page.headline.get_text() == "1 thing needs attention"
    assert [plain(t) for t in texts(page.problems)] == ["The CPU is at 85 °C, past its warning limit of 82 °C"]


def test_each_problem_leads_to_its_page(page, cfg, opened):
    page.update(samples.snapshot("trouble"), cfg)
    assert icons(page.problems)[:2] == ["dialog-error-symbolic", "go-next-symbolic"]
    page.problems.rows[0].emit("activated")
    next(r for t, r in rows(page.problems).items() if "unmounted" in t).emit("activated")
    assert opened == ["hardware", "protection"]
    page.update(samples.snapshot("normal"), cfg)
    assert not page.problems.get_visible()


def test_readings_show_their_value_detail_and_limit(page, cfg):
    page.update(samples.snapshot("awake"), cfg)
    assert value(page, "cpu.temp_c") == ("54 °C", "ok", "Fan 2,680 rpm")
    assert value(page, "cpu.util_pct") == ("12%", "ok", "Load average 1.3")
    assert value(page, "memory.used_pct") == ("59%", "ok", "18.3 of 31.1 GiB")
    assert value(page, "swap.used_pct") == ("2%", "ok", "0.2 of 8.0 GiB")
    assert value(page, "gpu.temp_c") == ("67 °C", "ok", "42% load, 61 W")
    assert value(page, "gpu.vram_pct") == ("62%", "ok", "5.0 of 8.0 GiB")
    assert plain(page.readings["cpu.temp_c"].limit.get_text()) == "Warns at 82 °C"
    assert page.readings["cpu.util_pct"].limit.get_text() == ""  # it has no limit
    assert page.readings["cpu.temp_c"].trend.get_visible()
    assert plain(page.readings_group.get_description()) == "Lines show the last 5 min"


def test_readings_past_a_limit_stand_out(page, cfg):
    page.update(samples.snapshot("trouble"), cfg)
    assert [value(page, key)[1] for key in ("cpu.temp_c", "cpu.util_pct", "memory.used_pct", "swap.used_pct", "gpu.temp_c")] == [
        "critical", "ok", "warning", "ok", "warning"]


def test_a_sleeping_gpu_is_not_a_missing_one(page, cfg):
    data = samples.snapshot("normal")
    page.update(data, cfg)
    row = page.readings["gpu.temp_c"]
    assert row.name.get_text() == "GPU" and value(page, "gpu.temp_c") == ("Asleep", "muted", "Powered down to save energy")
    assert not row.trend.get_visible() and not row.bar.get_mapped()
    assert not page.readings["gpu.vram_pct"].get_visible()
    data["readings"] = {k: r for k, r in data["readings"].items() if not k.startswith("gpu.")}
    page.update(data, cfg)
    assert not row.get_visible()


def test_a_reading_that_failed_says_why(page, cfg):
    data = samples.snapshot("normal")
    data["readings"]["cpu.temp_c"] = samples.reading(None, "ERROR", "no temperature sensor was found")
    data["readings"]["memory.used_pct"] = samples.reading(None, "UNAVAILABLE")
    page.update(data, cfg)
    assert value(page, "cpu.temp_c") == ("Not readable", "muted", "No temperature sensor was found.")
    assert not page.readings["memory.used_pct"].get_visible()


def test_a_failed_reading_is_a_gap_in_the_line():
    items = [{"ts": "2026-12-23T18:00:00+00:00", "value": 5, "status": "OK"}, {"ts": "2026-12-23T18:00:05+00:00", "value": 9, "status": "ERROR"},
             {"ts": "nonsense", "value": 5, "status": "OK"}, {"ts": "2026-12-23T18:00:10+00:00", "value": None, "status": "OK"}]
    assert [v for _, v in series_points({"series": {"x": items}}, "x")] == [5.0, None, None]
    assert series_points({}, "x") == [] and series_points({"series": None}, "x") == []


def test_a_reading_opens_the_page_that_explains_it(page, cfg, opened):
    page.update(samples.snapshot("awake"), cfg)
    for key in ("cpu.temp_c", "memory.used_pct", "gpu.vram_pct"):
        page.list.emit("row-activated", page.readings[key])
    assert opened == ["hardware", "processes", "workloads"]


def disk_text(row):
    return plain(row.get_title()), plain(row.get_subtitle()), plain(row.value.get_text()), row.value.level


def test_storage(page, cfg):
    data = samples.snapshot("normal")
    readings = data["readings"]
    readings["fs.a"] = samples.disk("/mnt/archive", 95.2, 23.4, mode="ro")
    readings["fs.b"] = samples.disk("/mnt/backup", None, None, mounted=False)
    readings["fs.c"] = samples.disk("/mnt/odd", None, None)
    readings["fs.home.state"] = samples.disk("/home", 88.0, 18.2)
    page.update(data, cfg)
    assert [disk_text(page._disks[m]) for m in ("/", "/home", "/mnt/archive", "/mnt/backup", "/mnt/odd")] == [
        ("System disk", "/, 272 GiB free", "41%", "ok"),
        ("Home disk", "/home, 18.2 GiB free", "88%", "warning"),
        ("Archive disk", "/mnt/archive, 23.4 GiB free", "Read-only", "critical"),
        ("Backup disk", "/mnt/backup", "Not mounted", "muted"),
        ("Odd disk", "/mnt/odd", "—", "muted"),
    ]
    assert [page._disks[m].bar.get_visible() for m in ("/", "/mnt/backup", "/mnt/odd")] == [True, False, False]
    assert plain(texts(rows(page.storage)["SSD temperature"])[-1]) == "44 °C"


def test_recent_events_are_few_and_lead_to_all_of_them(page, cfg, opened):
    page.update(samples.snapshot("normal"), cfg)
    assert len(page.recent.rows) == 5
    buttons(page.recent)["See All"].emit("clicked")
    assert opened == ["events"]
    page.update({**samples.snapshot("normal"), "events": []}, cfg)
    assert "Nothing has been recorded yet" in texts(page.recent)


def test_an_update_changes_rows_in_place(page, cfg):
    data = samples.snapshot("trouble")
    page.update(data, cfg)
    before = page.problems.rows + page.storage.rows + page.recent.rows
    page.update(data, cfg)
    assert page.problems.rows + page.storage.rows + page.recent.rows == before
