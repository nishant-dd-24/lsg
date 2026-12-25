"""Every test in this folder uses its own home folder, no background service, and may not upset GTK."""
from __future__ import annotations

import re

import pytest

from tests.ui import display

_COMPLAINT = re.compile(r"(Gtk|Gdk|Gsk|Adwaita|Pango|GLib-GObject)-(CRITICAL|WARNING)|Traceback \(most recent call last\)")


def pytest_configure(config):
    """GTK connects to a display as soon as the first test file is imported, so this comes before that."""
    if not display.wanted():
        return
    desktop = display.HiddenDesktop()
    config.add_cleanup(desktop.stop)
    try:
        desktop.start()
    except (OSError, RuntimeError) as why:
        # Neither skip the tests nor let them open windows on the desktop in use
        raise pytest.UsageError(f"The invisible desktop for the UI tests could not be started: {why}") from why


def pytest_collection_modifyitems(items):
    for item in items:
        if item.path.parent.name == "ui":
            item.add_marker(pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning"))


@pytest.fixture(autouse=True)
def quiet_gtk(capfd):
    """Fail when GTK complains, or when a signal handler raises, which GTK only prints."""
    yield
    from tests.ui.tools import settle

    settle()
    printed = capfd.readouterr().err
    assert not _COMPLAINT.search(printed), printed


@pytest.fixture(autouse=True)
def own_home(tmp_path, monkeypatch):
    from lsg.ui import words

    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("CONFIG", "STATE", "DATA", "CACHE"):
        monkeypatch.setenv(f"XDG_{name}_HOME", str(tmp_path / name.lower()))
    monkeypatch.setenv("LSG_SOCKET", str(tmp_path / "no-service.sock"))
    words.use_twelve_hour_clock(False)
    return tmp_path


@pytest.fixture
def show():
    """Show a widget at a given size, by default about what a page gets in the dashboard."""
    from tests.ui.tools import Adw, Frame, frames, settle, wait_for

    shown = []

    def place(widget, width=1000, height=760):
        frame = Frame(widget, width, height)
        window = Adw.Window(content=frame)
        shown.append((window, widget))
        window.present()
        assert wait_for(lambda: widget.get_mapped() and widget.get_width() > 1)
        frames(frame)
        return frame

    yield place
    for window, widget in shown:
        widget.unparent()
        window.destroy()
    settle()
