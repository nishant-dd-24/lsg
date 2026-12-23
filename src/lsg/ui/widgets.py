"""Building blocks shared by the dashboard pages."""
from __future__ import annotations

import re
from typing import Any, Callable, NamedTuple

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Graphene", "1.0")
from gi.repository import Adw, Gdk, Gio, GLib, Graphene, Gtk, Pango

from lsg.ui import words

_ICONS = {"warning": "dialog-warning-symbolic", "critical": "dialog-error-symbolic"}
_CLASSES = {"warning": "warning", "critical": "error", "muted": "dim-label"}
_LONG = 120  # characters after which a name may be cut short in a row, so its tooltip has all of it


class StatusText(Gtk.Box):
    """Words for a state. Normal ones are plain text; a problem adds an icon and the theme's colour.

    A whole sentence is easier to read uncoloured: with plain set, only its icon takes the colour.
    """

    def __init__(self, text: str = "", *, css: tuple[str, ...] = (), wrap: bool = False, end: bool = False, plain: bool = False) -> None:
        # The label fills the box, but the box does not grow by itself
        super().__init__(spacing=6, hexpand=False, valign=Gtk.Align.CENTER)
        self.icon = Gtk.Image(visible=False, accessible_role=Gtk.AccessibleRole.PRESENTATION)
        self.label = Gtk.Label(label=text, xalign=0.0, hexpand=True, css_classes=list(css))
        self._end, self._wrap = end, wrap
        if end:
            self.icon.set_halign(Gtk.Align.END)
            self.label.set_xalign(1.0)
            self.label.set_justify(Gtk.Justification.RIGHT)
        self.label.set_natural_wrap_mode(Gtk.NaturalWrapMode.NONE)  # break lines only when there is no room
        self._set_wrap(text)
        self._coloured = self.icon if plain else self
        self.level = "ok"
        self.append(self.icon)
        self.append(self.label)

    def _set_wrap(self, text: str) -> None:
        """Keep a short state like "Read-only" in one piece, and break inside a word only if it could not fit a line."""
        self.label.set_wrap(self._wrap and len(text) > 12)
        self.label.set_wrap_mode(Pango.WrapMode.WORD if max(map(len, text.split()), default=0) <= 14 else Pango.WrapMode.WORD_CHAR)

    def set_state(self, text: str, level: str = "ok") -> None:
        if self.label.get_text() != text:
            self.label.set_text(text)
            self._set_wrap(text)
        if level == self.level:
            return
        if self.level in _CLASSES:
            self._coloured.remove_css_class(_CLASSES[self.level])
        if level in _CLASSES:
            self._coloured.add_css_class(_CLASSES[level])
        if level in _ICONS:
            self.icon.set_from_icon_name(_ICONS[level])
        self.icon.set_visible(level in _ICONS)
        if self._end:  # the icon stays beside the words, whichever of them the spare width goes to
            self.icon.set_hexpand(level in _ICONS)
            self.label.set_hexpand(level not in _ICONS)
        self.level = level

    def get_text(self) -> str:
        return self.label.get_text()


def text_label(text: str = "", *css: str, wrap: bool = True, selectable: bool = False) -> Gtk.Label:
    label = Gtk.Label(label=text, xalign=0.0, css_classes=list(css), selectable=selectable)
    if wrap:
        label.set_wrap(True)
        label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    return label


def name_row(row: Adw.ActionRow | Adw.ExpanderRow, title: str, subtitle: str = "") -> None:
    """Show names from the system as they are. A row that gets them when it is made reads them as markup first."""
    row.set_use_markup(False)
    row.set_title(title)
    row.set_subtitle(subtitle)


def action_row(title: str, subtitle: str = "", **props: Any) -> Adw.ActionRow:
    """A list row that is never a wall of text."""
    if "property" not in props.get("css_classes", ()):
        props = {"title_lines": 3, "subtitle_lines": 3, **props}
    row = Adw.ActionRow(**props)
    name_row(row, title, subtitle)
    if len(title) > _LONG:
        row.set_tooltip_text(title)
    return row


class ValueRow(Adw.ActionRow):
    """A named value at the end of a list row."""

    def __init__(self, title: str, subtitle: str = "", tooltip: str | None = None) -> None:
        super().__init__(tooltip_text=tooltip)
        name_row(self, title, subtitle)
        self.value = StatusText(words.MISSING, css=("numeric",), wrap=True, end=True)
        self.add_suffix(self.value)

    def set_value(self, text: str, level: str = "ok") -> None:
        self.value.set_state(text, "muted" if text == words.MISSING and level == "ok" else level)


def command_markup(command: str) -> str:
    """Escape a command so that no line of it ends between a dash and the option it belongs to."""
    escaped = GLib.markup_escape_text(command)
    return re.sub(r"(?<!\S)-+\w", lambda found: f'<span allow_breaks="false">{found[0]}</span>', escaped)


class Facts(Adw.PreferencesGroup):
    """Labelled facts about one thing. A fact without a value takes no space."""

    def __init__(self, title: str = "") -> None:
        super().__init__(title=title)
        self._rows: dict[str, Adw.ActionRow] = {}

    def show_facts(self, facts: list[tuple[str, str]], monospace: tuple[str, ...] = ()) -> None:
        shown = {name: text for name, text in facts if text and text != words.MISSING}
        for name in [n for n in self._rows if n not in shown]:
            self.remove(self._rows.pop(name))
        for name, text in shown.items():
            row = self._rows.get(name)
            if row is None:
                row = action_row(name, css_classes=["property"], subtitle_selectable=True, subtitle_lines=8)
                if name in monospace:
                    row.add_css_class("lsg-code")
                    row.set_use_markup(True)
                self._rows[name] = row
                self.add(row)
            subtitle = command_markup(text) if row.get_use_markup() else text
            if row.get_subtitle() != subtitle:
                row.set_subtitle(subtitle)
                row.set_tooltip_text(text if len(text) > _LONG else None)
        self.set_visible(bool(shown))


class RowList(Adw.PreferencesGroup):
    """A titled list rebuilt only when what it shows has changed."""

    def __init__(self, title: str, description: str = "") -> None:
        super().__init__(title=title, description=description)
        self._shown: Any = None
        self._rows: list[Gtk.Widget] = []

    @property
    def rows(self) -> list[Gtk.Widget]:
        return list(self._rows)

    def show_rows(self, signature: Any, build: Callable[[], list[Gtk.Widget]]) -> None:
        if signature == self._shown:
            return
        for row in self._rows:
            self.remove(row)
        self._shown, self._rows = signature, build()
        for row in self._rows:
            self.add(row)


class ListState(Gtk.Stack):
    """Wraps a list so it always says whether it is loading, empty or could not be read."""

    def __init__(self, content: Gtk.Widget) -> None:
        super().__init__(hexpand=True, vexpand=True, vhomogeneous=False)
        self.spinner = Gtk.Spinner(halign=Gtk.Align.CENTER, width_request=32, height_request=32)
        self.loading_label = Gtk.Label(css_classes=["dim-label"], wrap=True, justify=Gtk.Justification.CENTER)
        busy = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, valign=Gtk.Align.CENTER)
        busy.append(self.spinner)
        busy.append(self.loading_label)
        self.message = Adw.StatusPage(css_classes=["compact"])
        self.button = Gtk.Button(halign=Gtk.Align.CENTER, visible=False)
        self.button.connect("clicked", lambda *_: self._on_click() if self._on_click else None)
        self.message.set_child(self.button)
        self._on_click: Callable[[], None] | None = None
        self.add_named(content, "content")
        self.add_named(busy, "loading")
        self.add_named(self.message, "message")

    @property
    def state(self) -> str:
        return self.get_visible_child_name()

    def _switch(self, name: str) -> None:
        self.spinner.set_spinning(name == "loading")
        self.set_visible_child_name(name)

    def show_content(self) -> None:
        self._switch("content")

    def show_loading(self, text: str) -> None:
        self.loading_label.set_text(text)
        self._switch("loading")

    def show_message(
        self,
        title: str,
        body: str = "",
        icon: str | None = None,
        button: str = "",
        on_click: Callable[[], None] | None = None,
    ) -> None:
        self.message.set_title(title)
        self.message.set_description(GLib.markup_escape_text(body))
        self.message.set_icon_name(icon)
        self._on_click = on_click
        self.button.set_label(button)
        self.button.set_visible(bool(button))
        self._switch("message")


class Page:
    """One entry of the sidebar. Subclasses build `root` and refresh it in `update`."""

    root: Gtk.Widget
    title_widget: Gtk.Widget | None = None  # replaces the title in the header bar
    header_buttons: tuple[Gtk.Widget, ...] = ()  # shown at the end of the header bar

    def update(self, data: dict[str, Any], cfg: dict[str, Any]) -> None:
        """Show a new snapshot. Called only while the page is on screen."""

    def set_narrow(self, narrow: bool) -> None:
        """Adapt to a window too narrow for the sidebar."""

    def shown(self) -> None:
        """The page was opened from the sidebar."""


def page_scroller(content: Gtk.Widget, width: int) -> Gtk.ScrolledWindow:
    """Scroll a page vertically and keep its content from growing past a readable width."""
    clamp = Adw.Clamp(
        child=content, maximum_size=width, tightening_threshold=width, unit=Adw.LengthUnit.SP,
        margin_top=24, margin_bottom=36, margin_start=18, margin_end=18,
    )
    return Gtk.ScrolledWindow(child=clamp, hscrollbar_policy=Gtk.PolicyType.NEVER, hexpand=True, vexpand=True)


def announce(widget: Gtk.Widget, text: str) -> None:
    """Have a screen reader say something that appeared away from the focus."""
    if hasattr(widget, "announce"):  # GTK 4.14
        widget.announce(text, Gtk.AccessibleAnnouncementPriority.MEDIUM)


def copy_text(widget: Gtk.Widget, text: str) -> None:
    widget.get_clipboard().set(text)


class ProcessRef(NamedTuple):
    pid: int
    name: str
    command: str


class ProcessMenu:
    """The right-click menu of a program in any list. It keeps its target while the list refreshes."""

    def __init__(
        self,
        host: Gtk.Box,
        on_toast: Callable[[str], None],
        on_inspect: Callable[[int], None] | None = None,
    ) -> None:
        self._host, self._on_toast, self._on_inspect = host, on_toast, on_inspect
        self.target: ProcessRef | None = None
        self._model = Gio.Menu()
        self.popover = Gtk.PopoverMenu(menu_model=self._model, has_arrow=False, halign=Gtk.Align.START)
        host.append(self.popover)
        actions = Gio.SimpleActionGroup()
        for name, handler in (("copy-pid", self._copy_pid), ("copy-command", self._copy_command), ("inspect", self._inspect)):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda _a, _p, run=handler: run())
            actions.add_action(action)
        host.insert_action_group("process", actions)

    def attach(self, widget: Gtk.Widget, get_target: Callable[[], ProcessRef | None]) -> None:
        click = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY)

        def pressed(gesture: Gtk.GestureClick, _count: int, x: float, y: float) -> None:
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            self.open_at(widget, get_target(), x, y)

        def from_keyboard(*_args: Any) -> bool:
            self.open_at(widget, get_target(), min(48.0, widget.get_width() / 2), widget.get_height() / 2)
            return True

        click.connect("pressed", pressed)
        widget.add_controller(click)
        keys = Gtk.ShortcutController()
        keys.add_shortcut(Gtk.Shortcut.new(Gtk.ShortcutTrigger.parse_string("Menu|<Shift>F10"), Gtk.CallbackAction.new(from_keyboard)))
        widget.add_controller(keys)

    def open_at(self, widget: Gtk.Widget, target: ProcessRef | None, x: float, y: float) -> None:
        if target is None:
            return
        self.target = target
        self._model.remove_all()
        self._model.append("Copy PID", "process.copy-pid")
        self._model.append("Copy Command Line" if target.command else "Copy Name", "process.copy-command")
        if self._on_inspect is not None:
            self._model.append("Show in Processes", "process.inspect")
        found, point = widget.compute_point(self._host, Graphene.Point().init(x, y))
        spot = Gdk.Rectangle()
        spot.x, spot.y = (round(point.x), round(point.y)) if found else (0, 0)
        spot.width = spot.height = 1
        self.popover.set_pointing_to(spot)
        self.popover.popup()

    def _copy_pid(self) -> None:
        if self.target is not None:
            copy_text(self._host, str(self.target.pid))
            self._on_toast(f"Copied PID {self.target.pid}")

    def _copy_command(self) -> None:
        if self.target is not None:
            copy_text(self._host, self.target.command or self.target.name)
            self._on_toast("Copied the command line" if self.target.command else "Copied the name")

    def _inspect(self) -> None:
        if self.target is not None and self._on_inspect is not None:
            self._on_inspect(self.target.pid)
