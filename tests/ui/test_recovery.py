"""Recovery: how the last session ended, earlier sessions, and how to restart a frozen computer."""
from __future__ import annotations

import pytest

from tests import samples
from tests.ui.tools import buttons, icons, plain, rows, texts, wait_for

from lsg.ui.processes import NO_ANSWER  # noqa: E402
from lsg.ui.recovery import RecoveryPage  # noqa: E402


@pytest.fixture
def opened():
    return []


@pytest.fixture
def page(opened):
    return RecoveryPage(lambda boot_id: opened.append(("session", boot_id)), lambda name: opened.append(("page", name)), samples.answer("normal"))


def summary(page):
    return page.headline.get_text(), page.headline.level, plain(page.detail.get_text()) if page.detail.get_visible() else ""


def sessions(*endings):
    """This session, then earlier ones that ended cleanly or not."""
    found = samples.answer("normal")("boot_sessions")["boot_sessions"]
    earlier = [{**found[1], "boot_id": f"earlier-{i}", "clean_shutdown": clean} for i, clean in enumerate(endings)]
    return {"ok": True, "boot_sessions": [found[0], *earlier]}


CRASHED = "The last session ended without a clean shutdown"


@pytest.mark.parametrize(("kind", "reply", "headline", "level"), [
    ("normal", None, "The last session could not be checked", "ok"),
    ("normal", sessions(), "No earlier session has been recorded", "ok"),
    ("normal", sessions(True), "The last session ended cleanly", "ok"),
    ("normal", sessions(False, True), CRASHED, "warning"),
    ("trouble", sessions(True), CRASHED, "warning"),  # the service's own report comes first
    ("trouble", None, CRASHED, "warning"),
])
def test_how_the_last_session_ended(page, cfg, kind, reply, headline, level):
    page.update(samples.snapshot(kind), cfg)
    assert page.headline.get_text() == (CRASHED if kind == "trouble" else "Checking the last session…")
    page.show_sessions(reply)
    assert summary(page)[:2] == (headline, level)


def test_what_is_known_about_a_crash(page, cfg):
    page.update(samples.snapshot("trouble"), cfg)
    detail = summary(page)[2]
    assert detail.startswith("LSG last saw it running ") and detail.endswith("These services were running: docker and postgresql.")
    data = samples.snapshot("trouble")
    data["recovery"] = {"current_boot_id": samples.BOOT_ID}
    page.update(data, cfg)
    assert summary(page) == (CRASHED, "warning", "")


def test_an_old_crash_is_not_blamed_on_the_last_session(page, cfg):
    page.update(samples.snapshot("normal"), cfg)
    page.show_sessions(sessions(True))
    assert summary(page)[2].startswith("The last unexpected shutdown was on ")


def test_a_problem_shows_its_colour_only_on_the_icon(page, cfg):
    page.update(samples.snapshot("trouble"), cfg)
    assert "warning" not in page.headline.get_css_classes() and page.headline.icon.get_visible()


def test_sessions_open_their_programs(page, cfg, opened):
    page.update(samples.snapshot("normal"), cfg)
    page.shown()
    assert texts(page.sessions)[-1] == "Reading earlier sessions…"
    assert wait_for(lambda: len(page.sessions.rows) == 5)
    shown = [plain(row.get_title()) for row in page.sessions.rows]
    assert shown[0] == "This session" and shown[1].startswith("Yesterday, ") or " to " in shown[1]
    assert page.sessions.rows[0].get_subtitle().startswith("Since ") and page.sessions.rows[0].get_subtitle().endswith("74,314 programs recorded")
    assert plain(page.sessions.rows[1].get_subtitle()) == "4 h 12 min, 2,053 programs recorded"
    assert "Boot ID " in page.sessions.rows[1].get_tooltip_text()
    assert [("No clean shutdown" in texts(row)) for row in page.sessions.rows] == [False, False, False, False, True]
    page.sessions.rows[2].emit("activated")
    assert opened == [("session", samples.EARLIER[1])]


def test_sessions_that_cannot_be_read(cfg, opened):
    replies = [None, {"ok": False, "error": "database is locked"}, {"ok": True, "boot_sessions": []}]
    page = RecoveryPage(lambda boot_id: None, lambda name: None, lambda cmd, extra: replies.pop(0))
    page.load()
    assert wait_for(lambda: "Try Again" in buttons(page.sessions))
    assert texts(page.sessions)[2:] == ["Could not read earlier sessions", NO_ANSWER, "Try Again"]
    buttons(page.sessions)["Try Again"].emit("clicked")
    assert wait_for(lambda: "Database is locked." in texts(page.sessions))
    buttons(page.sessions)["Try Again"].emit("clicked")
    assert wait_for(lambda: texts(page.sessions)[-1] == "No sessions have been recorded yet")


def test_a_late_answer_is_ignored(page):
    page._asked = 3
    page._answered(2, sessions(True))
    assert page.sessions.rows == []


def test_the_keys_to_press_in_order(page, cfg, opened):
    page.update(samples.snapshot("normal"), cfg)
    assert not page.keys_off.get_visible()
    assert [t for t in texts(page.keys) if len(t) == 1] == list("REISUB")
    assert "Hold Alt + PrtSc" in page.keys.get_description() and "Wait 5 seconds after E." in page.keys.get_description()
    page.update(samples.snapshot("trouble"), cfg)
    assert "Some emergency keys are turned off" in rows(page.keys) and icons(page.keys)[0] == "dialog-warning-symbolic"
    page.keys_off.emit("activated")
    assert opened == [("page", "protection")]
