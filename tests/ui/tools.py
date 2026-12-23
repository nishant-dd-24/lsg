"""Helpers for tests that show real GTK widgets. Importing this skips a test file where GTK cannot run."""
from __future__ import annotations

import time
from typing import Any, Callable, Iterator

import pytest

gi = pytest.importorskip("gi", reason="PyGObject is not installed")
try:
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
except ValueError as missing:
    pytest.skip(str(missing), allow_module_level=True)

from gi.repository import Adw, Gdk, GLib, Gtk  # noqa: E402

if not Gtk.init_check():
    pytest.skip("no display for GTK", allow_module_level=True)
Adw.init()


def settle(seconds: float = 0.0) -> None:
    """Let GTK finish its work, and give it some more time if asked."""
    context, start = GLib.MainContext.default(), time.monotonic()
    while time.monotonic() - start < max(seconds, 1.0):
        if not context.iteration(False):
            if time.monotonic() - start >= seconds:
                return
            time.sleep(0.002)


def wait_for(condition: Callable[[], Any], seconds: float = 5.0) -> bool:
    context, until = GLib.MainContext.default(), time.monotonic() + seconds
    while not condition():
        if time.monotonic() > until:
            return False
        context.iteration(False) or time.sleep(0.002)
    return True


def frames(widget: Gtk.Widget, count: int = 5) -> None:
    """Let GTK draw a widget a few more times. A new size can take several to reach everything inside."""
    drawn: list[int] = []

    def tick(*_args: Any) -> bool:
        drawn.append(1)
        return len(drawn) < count

    widget.add_tick_callback(tick)
    wait_for(lambda: len(drawn) >= count, 0.6)
    settle()


def walk(widget: Gtk.Widget) -> Iterator[Gtk.Widget]:
    """A widget and everything inside it that is meant to be seen."""
    yield widget
    child = widget.get_first_child()
    while child is not None:
        if child.get_visible() and child.get_child_visible():
            yield from walk(child)
        child = child.get_next_sibling()


def texts(widget: Gtk.Widget) -> list[str]:
    """Everything there is to read in a widget, in order."""
    return [w.get_text() for w in walk(widget) if isinstance(w, Gtk.Label) and w.get_text()]


def buttons(widget: Gtk.Widget) -> dict[str, Gtk.Button]:
    """The visible buttons by their label, or by their tooltip when they only have an icon."""
    found = [(w.get_label() or w.get_tooltip_text(), w) for w in walk(widget) if isinstance(w, Gtk.Button)]
    return {name: button for name, button in found if name}


def rows(widget: Gtk.Widget) -> dict[str, Adw.PreferencesRow]:
    """The visible list rows by their title. A row that opens has another one inside for its first line."""
    found: dict[str, Adw.PreferencesRow] = {}
    for w in walk(widget):
        if isinstance(w, Adw.PreferencesRow):
            found.setdefault(w.get_title(), w)
    return found


def icons(widget: Gtk.Widget) -> list[str]:
    return [w.get_icon_name() for w in walk(widget) if isinstance(w, Gtk.Image) and w.get_icon_name()]


class Frame(Gtk.Widget):
    """Gives a widget exactly the size asked for, whatever the desktop makes of the window around it."""

    def __init__(self, child: Gtk.Widget, width: int, height: int) -> None:
        super().__init__(halign=Gtk.Align.START, valign=Gtk.Align.START, overflow=Gtk.Overflow.HIDDEN)
        self.child, self.size = child, (width, height)
        child.set_parent(self)

    def do_measure(self, orientation: Gtk.Orientation, _for_size: int) -> tuple[int, int, int, int]:
        size = self.size[0 if orientation == Gtk.Orientation.HORIZONTAL else 1]
        return size, size, -1, -1

    def do_size_allocate(self, _width: int, _height: int, _baseline: int) -> None:
        area = Gdk.Rectangle()
        area.width, area.height = self.size
        self.child.size_allocate(area, -1)

    def resize(self, width: int, height: int) -> None:
        self.size = (width, height)
        self.queue_resize()
        assert wait_for(lambda: self.child.get_width() == width)
        frames(self)


def sp(size: float) -> int:
    """Pixels for a width that depends on how large the desktop's text is."""
    return round(Adw.LengthUnit.to_px(Adw.LengthUnit.SP, size, None))


def least_width(widget: Gtk.Widget) -> int:
    return widget.measure(Gtk.Orientation.HORIZONTAL, -1)[0]


def plain(text: str) -> str:
    """Text with ordinary spaces, so an expected string can be typed."""
    return text.replace("\u202f", " ")
