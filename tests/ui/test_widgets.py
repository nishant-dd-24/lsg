"""The building blocks every page uses."""
from __future__ import annotations

from tests.ui.tools import Adw, GLib, Gtk, buttons, icons, settle, texts, wait_for

from lsg.ui import widgets  # noqa: E402
from lsg.ui.widgets import Facts, ListState, ProcessMenu, ProcessRef, RowList, StatusText, ValueRow, action_row, command_markup  # noqa: E402


def test_a_normal_state_is_plain_text_and_a_problem_has_an_icon():
    status = StatusText("Running")

    def look():
        return texts(status), icons(status), [c for c in status.get_css_classes() if c != "horizontal"]

    assert look() == (["Running"], [], [])
    for level, icon, css in (("warning", "dialog-warning-symbolic", "warning"), ("critical", "dialog-error-symbolic", "error")):
        status.set_state("Hot", level)
        assert look() == (["Hot"], [icon], [css])
    status.set_state("Asleep", "muted")
    assert look() == (["Asleep"], [], ["dim-label"])
    status.set_state("Running")
    assert look() == (["Running"], [], [])


def test_a_whole_sentence_keeps_its_colour_and_only_the_icon_changes():
    status = StatusText("Fine", plain=True)
    status.set_state("The last session ended without a clean shutdown", "warning")
    assert "warning" not in status.get_css_classes() and "warning" in status.icon.get_css_classes()


def test_an_icon_stays_next_to_words_at_the_end_of_a_row(show):
    status = StatusText(end=True)
    status.set_state("97 °C", "critical")
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    box.append(status)
    show(box, 400, 100)
    _, icon = status.icon.compute_bounds(status)
    _, label = status.label.compute_bounds(status)
    assert abs(label.get_x() - (icon.get_x() + icon.get_width()) - status.get_spacing()) < 1
    assert abs(label.get_x() + label.get_width() - status.get_width()) < 1


def test_names_from_the_system_are_not_read_as_markup():
    name = "<b>a & b</b>"
    row = action_row(name, name)
    assert texts(row) == [name, name]
    assert row.get_title_lines() == 3 and row.get_tooltip_text() is None
    long = "worker" * 40
    assert action_row(long).get_tooltip_text() == long  # it may be cut in the row


def test_a_missing_value_is_a_quiet_dash():
    row = ValueRow("Fan")
    row.set_value("—")
    assert row.value.level == "muted"
    row.set_value("2,680 rpm")
    assert row.value.level == "ok" and texts(row) == ["Fan", "2,680 rpm"]


def test_facts_without_a_value_take_no_space():
    facts = Facts("Program")
    facts.show_facts([("Command", "sh -c 'a && b'"), ("PID", "12"), ("User", ""), ("Peak memory", "—")], monospace=("Command",))
    assert texts(facts) == ["Program", "Command", "sh -c 'a && b'", "PID", "12"]
    kept = facts._rows["PID"]
    facts.show_facts([("PID", "13"), ("User", "meera")])
    assert facts._rows["PID"] is kept and texts(facts) == ["Program", "PID", "13", "User", "meera"]
    facts.show_facts([("PID", "")])
    assert not facts.get_visible()


def test_a_command_never_breaks_between_a_dash_and_its_option():
    markup = command_markup("run -x --long=1 a-b <&>")
    assert markup == 'run <span allow_breaks="false">-x</span> <span allow_breaks="false">--l</span>ong=1 a-b &lt;&amp;&gt;'
    ok, _, text, _ = widgets.Pango.parse_markup(markup, -1, "\0")
    assert ok and text == "run -x --long=1 a-b <&>"  # what gets copied


def test_a_list_is_only_rebuilt_when_it_shows_something_else():
    rows, built = RowList("Things"), []

    def build(*names):
        built.append(names)
        return [action_row(name) for name in names]

    rows.show_rows(("a",), lambda: build("a"))
    first = rows.rows[0]
    rows.show_rows(("a",), lambda: build("a"))
    assert rows.rows == [first] and built == [("a",)]
    rows.show_rows(("a", "b"), lambda: build("a", "b"))
    assert texts(rows) == ["Things", "a", "b"] and first.get_parent() is None


def test_a_list_says_whether_it_is_loading_empty_or_failed():
    clicked = []
    state = ListState(Gtk.Label(label="the list"))
    state.show_loading("Reading…")
    assert state.state == "loading" and state.spinner.get_spinning() and texts(state) == ["Reading…"]
    state.show_message("Could Not Read <it>", "Because & why.", button="Try Again", on_click=lambda: clicked.append(1))
    assert not state.spinner.get_spinning()
    assert texts(state) == ["Could Not Read <it>", "Because & why.", "Try Again"]
    buttons(state)["Try Again"].emit("clicked")
    assert clicked == [1]
    state.show_message("Nothing Recorded")
    assert texts(state) == ["Nothing Recorded"]
    state.show_content()
    assert texts(state) == ["the list"]


def clipboard_text(widget) -> str:
    found = []
    widget.get_clipboard().read_text_async(None, lambda board, result: found.append(board.read_text_finish(result)))
    assert wait_for(lambda: found)
    return found[0]


def menu_labels(model) -> list[str]:
    return [model.get_item_attribute_value(i, "label", GLib.VariantType.new("s")).get_string() for i in range(model.get_n_items())]


def test_the_program_menu_copies_and_never_stops_anything(show):
    host, said, inspected = Gtk.Box(), [], []
    menu = ProcessMenu(host, said.append, inspected.append)
    row = Gtk.Button(label="worker")
    host.append(row)
    target = [ProcessRef(4121, "worker", "/usr/bin/worker --fast")]
    menu.attach(row, lambda: target[0])
    show(host, 300, 200)

    keys = next(c for c in row.observe_controllers() if isinstance(c, Gtk.ShortcutController) and "F10" in c.get_item(0).get_trigger().to_string())
    assert keys.get_item(0).get_trigger().to_string() == "Menu|<Shift>F10"
    keys.get_item(0).get_action().activate(Gtk.ShortcutActionFlags.EXCLUSIVE, row, None)
    assert wait_for(menu.popover.get_visible)
    assert menu_labels(menu.popover.get_menu_model()) == ["Copy PID", "Copy Command Line", "Show in Processes"]

    target[0] = None  # the list changed underneath; the menu keeps what it was opened for
    host.activate_action("process.copy-pid", None)
    assert clipboard_text(host) == "4121" and said == ["Copied PID 4121"]
    host.activate_action("process.copy-command", None)
    assert clipboard_text(host) == "/usr/bin/worker --fast"
    host.activate_action("process.inspect", None)
    assert inspected == [4121]

    menu.popover.popdown()
    menu.open_at(row, ProcessRef(7, "kworker/0:1", ""), 1, 1)
    assert menu_labels(menu.popover.get_menu_model())[1] == "Copy Name"
    host.activate_action("process.copy-command", None)
    assert clipboard_text(host) == "kworker/0:1" and said[-1] == "Copied the name"
    menu.popover.popdown()
    settle(0.1)


def test_text_stays_within_a_readable_width(show):
    content = Gtk.Box(height_request=50)
    show(widgets.page_scroller(content, 600), 1400, 300)
    assert abs(content.get_width() - Adw.LengthUnit.to_px(Adw.LengthUnit.SP, 600, None)) <= 1


def test_a_short_state_is_not_broken_into_pieces_beside_a_long_explanation(show):
    row = ValueRow("Archive disk", "/mnt/archive (ntfs3). Programs cannot save files to it. It was not unmounted cleanly, so check it for errors.")
    row.set_value("Read-only", "critical")
    group = RowList("")
    group.show_rows(1, lambda: [row])
    show(group, 320, 200)
    assert row.value.label.get_layout().get_line_count() == 1
