"""Every page in every state: it fits a phone-sized window, has no pills, and shows no raw identifiers."""
from __future__ import annotations

import re

import pytest

from tests import samples
from tests.ui.tools import Gtk, least_width, plain, settle, texts, walk

from lsg.ui.events import EventsPage  # noqa: E402
from lsg.ui.hardware import HardwarePage  # noqa: E402
from lsg.ui.overview import OverviewPage  # noqa: E402
from lsg.ui.processes import ProcessesPage  # noqa: E402
from lsg.ui.protection import ProtectionPage  # noqa: E402
from lsg.ui.recovery import RecoveryPage  # noqa: E402
from lsg.ui.settings import SettingsPage  # noqa: E402
from lsg.ui.workloads import WorkloadsPage  # noqa: E402

PAGES = ("overview", "hardware", "processes", "history", "protection", "workloads", "recovery", "events", "settings")
RAW = re.compile(r"D3cold|\bNone\b(?! loaded| running| defined)|\bnan\b|\binf\b|\bTrue\b|\bFalse\b|runtime|dGPU|cpu\.temp|_pct|/proc/|/sys/|·|Traceback|<[a-z]+>|&[a-z]+;")
LABELLED = {"pill", "badge", "tag", "chip", "status-tag"}


def build(name, kind, cfg):
    ask = samples.answer(kind)

    def nothing(*_args):
        return True, ""

    if name in ("processes", "history"):
        page = ProcessesPage(nothing, lambda: None, ask)
        if name == "history":
            page.root.set_visible_child_name("history")
        return page
    return {
        "overview": lambda: OverviewPage(nothing), "hardware": HardwarePage, "protection": ProtectionPage, "events": EventsPage,
        "workloads": lambda: WorkloadsPage(nothing, nothing, nothing, lambda pid, name, kind: {"tag": "Compute", "protected": pid % 2 == 0}, nothing, nothing, nothing),
        "recovery": lambda: RecoveryPage(nothing, nothing, ask),
        "settings": lambda: SettingsPage(cfg, nothing, nothing),
    }[name]()


@pytest.mark.parametrize("name", PAGES)
@pytest.mark.parametrize("kind", samples.KINDS)
def test_page(name, kind, cfg, show):
    page = build(name, kind, cfg)
    frame = show(page.root, 1000, 700)
    assert texts(page.root), "a page is never blank, not even before the first reading"
    data = samples.snapshot(kind)
    page.update(data, cfg)
    page.shown()
    settle(0.1)
    page.update(data, cfg)

    for narrow, width in ((False, 1000), (True, 360)):
        page.set_narrow(narrow)
        frame.resize(width, 700)
        assert least_width(page.root) <= 360 or not narrow, f"needs {least_width(page.root)} pixels"
        seen = [plain(text) for text in texts(page.root)]
        assert seen
        wrong = [text for text in seen if RAW.search(text)]
        assert wrong == []
        assert not [text for text in seen if text != text.strip()]
        styled = [w for w in walk(page.root) if LABELLED & set(w.get_css_classes())]
        assert styled == []

    for label in (w for w in walk(page.root) if isinstance(w, Gtk.Label)):
        if {"warning", "error"} & set(label.get_css_classes()):  # colour is never the only sign of a problem
            assert beside_an_icon(label) or "lsg-over" in label.get_css_classes(), label.get_text()


def beside_an_icon(label):
    sibling = label.get_prev_sibling()
    return isinstance(sibling, Gtk.Image) and sibling.get_visible() and bool(sibling.get_icon_name())
