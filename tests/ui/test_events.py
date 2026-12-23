"""Event History: what happened, in plain sentences, grouped by day."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from tests import samples
from tests.ui.tools import buttons, least_width, plain, rows, texts

from lsg.ui.events import FILTERS, EventsPage, RunRow  # noqa: E402


@pytest.fixture
def page():
    return EventsPage()


def give(page, events, **more):
    page.update({"events": events, **more}, {})


def many(count):
    """One event a minute, too different from each other to be folded."""
    start = datetime.now().astimezone() - timedelta(minutes=count)
    return [{"id": i, "ts": (start + timedelta(minutes=i)).isoformat(), "category": "maintenance", "severity": "INFO", "message": f"Step {i}"} for i in range(count)][::-1]


def lines(page):
    return [plain(title) for title in rows(page.days)]


def test_loading_until_the_first_answer(page):
    assert page.state.state == "loading" and texts(page.state) == ["Reading events…"]
    page.toggles["gpu"].set_active(True)
    assert page.state.state == "loading"  # choosing a filter does not turn "not known yet" into "nothing"
    give(page, [])
    assert page.state.state == "message"


@pytest.mark.parametrize(("key", "words"), [(key, words) for key, _, _, words in FILTERS])
def test_every_filter_says_when_it_is_empty(page, key, words):
    give(page, [])
    page.toggles[key].set_active(True)
    assert texts(page.state) == [words]


def test_days_are_headings_and_similar_events_are_one_line(page):
    give(page, samples.events("normal"))
    headings = [group.get_title() for group in children(page.days)]
    assert {"Today", "Yesterday"} & set(headings) and len(headings) >= 3
    shown = lines(page)
    assert "CPU passed its limit 3 times, reaching 91 °C" in shown and "GPU woke 4 times, awake for 2 min 4 s in total" in shown
    assert "CPU reached 96 °C (critical), past its limit for 1 min" in shown


def children(box):
    child, found = box.get_first_child(), []
    while child is not None:
        found.append(child)
        child = child.get_next_sibling()
    return found


def test_a_folded_line_opens_into_the_single_events(page):
    give(page, samples.events("normal"))
    run = next(row for row in rows(page.days).values() if isinstance(row, RunRow) and "CPU" in row.get_title())
    run.set_expanded(True)
    inside = [plain(t) for t in rows(run) if t != run.get_title()]
    assert inside == [f"CPU reached {peak} °C, past its limit for 1 min" for peak in (91, 88, 83)]
    run.set_expanded(False)
    run.set_expanded(True)
    assert len(rows(run)) == 4  # opening it again does not add them twice


def test_filters(page):
    give(page, samples.events("trouble"))
    page.toggles["problems"].set_active(True)
    assert lines(page) and all("GPU" not in line and "Monitoring" not in line for line in lines(page))
    page.toggles["gpu"].set_active(True)
    assert lines(page) and all(line.startswith("GPU") for line in lines(page))
    page.toggles["service"].set_active(True)
    assert any("Monitoring started" in line for line in lines(page)) and any("without a clean shutdown" in line for line in lines(page))
    assert [key for key, toggle in page.toggles.items() if toggle.get_active()] == ["service"]


def test_a_narrow_window_offers_the_same_filters_as_a_menu(page):
    give(page, samples.events("trouble"))
    page.toggles["gpu"].set_active(True)
    page.set_narrow(True)
    assert not page._toggles.get_visible() and page.picker.get_visible() and page.picker.get_selected() == 2
    page.picker.set_selected(1)
    assert page.toggles["problems"].get_active() and "GPU" not in " ".join(lines(page))
    assert least_width(page.root) <= 360
    page.set_narrow(False)
    assert page._toggles.get_visible() and not page.picker.get_visible()


def test_a_long_history_starts_short(page):
    give(page, many(150))
    assert len(lines(page)) == 60 and lines(page)[0] == "Step 149"
    buttons(page.root)["Show Older"].emit("clicked")
    assert len(lines(page)) == 120
    buttons(page.root)["Show Older"].emit("clicked")
    assert len(lines(page)) == 150 and "Show Older" not in buttons(page.root)
    page.toggles["problems"].set_active(True)
    page.toggles["all"].set_active(True)
    assert len(lines(page)) == 60


def test_the_page_only_changes_when_something_happened(page):
    events = many(5)
    give(page, events)
    before = children(page.days)
    give(page, [dict(e) for e in events])
    assert children(page.days) == before
    newer = {**events[0], "id": 99, "message": "Something new"}
    give(page, [newer, *events])
    assert lines(page)[0] == "Something new"


def test_the_full_history_is_used_when_it_was_read(page):
    give(page, many(2), all_events=many(9))
    assert len(lines(page)) == 9
    give(page, many(2), all_events=None)
    assert len(lines(page)) == 2
