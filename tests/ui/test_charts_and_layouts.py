"""Charts draw what was measured and nothing else, in the desktop's own colours; layouts fit what they are given."""
from __future__ import annotations

import pytest

from tests.ui.tools import Gtk, least_width, wait_for

import cairo  # noqa: E402  (needs GTK, which the line above checks)

from lsg.ui import words  # noqa: E402
from lsg.ui.charts import LimitBar, ShareBar, TrendChart, axis_top, nice_ceiling, split_at_gaps  # noqa: E402
from lsg.ui.layouts import Columns, WrapRow, column_count, flow_lines  # noqa: E402

CLEAR = (0, 0, 0, 0)


class Picture:
    """What a drawing puts on an empty surface."""

    def __init__(self, drawing, width=200, height=100):
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
        drawing._draw(drawing.area, cairo.Context(surface), width, height)
        surface.flush()
        self.width, self.height = width, height
        self._data, self._stride = bytes(surface.get_data()), surface.get_stride()

    def at(self, x, y):
        blue, green, red, alpha = self._data[y * self._stride + x * 4:][:4]
        return red, green, blue, alpha

    def is_empty(self):
        return not any(self._data)

    def column(self, x):
        return [self.at(x, y) for y in range(self.height)]

    def solid(self, x):
        """The strongest colour in a column, which is the line of a chart."""
        return max(self.column(x), key=lambda pixel: pixel[3])


def ink(drawing, name="text"):
    return tuple(round(part * 255) for part in drawing.ink(name)[:3])


def near(pixel, colour, tolerance=70):
    alpha = pixel[3] / 255 or 1
    return all(abs(part / alpha - wanted) <= tolerance for part, wanted in zip(pixel, colour))


def every_5s(*values):
    return [(1000.0 + 5 * i, value) for i, value in enumerate(values)]


@pytest.mark.parametrize(("widths", "available", "expected"), [
    ([], 100, []), ([40, 40], 90, [[0, 1]]), ([40, 40], 89, [[0], [1]]), ([200, 30, 30], 100, [[0], [1, 2]]),
])
def test_flow_lines(widths, available, expected):
    assert flow_lines(widths, available, 10) == expected


@pytest.mark.parametrize(("available", "expected"), [(620, 3), (619, 1), (200, 1), (50, 1)])
def test_column_count_uses_only_allowed_steps(available, expected):
    assert column_count((3, 1), 200, available, 10) == expected


def test_columns_drop_and_rows_wrap_instead_of_overflowing(show):
    columns, row = Columns((2, 1), 10, spacing=10), WrapRow(10)
    for box in (columns, row):
        for _ in range(3):
            box.append(Gtk.Box(width_request=150, height_request=20))
    outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.START)
    outer.append(columns)
    outer.append(row)
    frame = show(outer, 640, 400)
    assert (columns.get_height(), row.get_height()) == (50, 20)
    assert least_width(outer) == 150
    frame.resize(240, 400)
    assert (columns.get_height(), row.get_height()) == (80, 80)


def test_axes_end_on_round_numbers():
    assert [nice_ceiling(v) for v in (0, 0.4, 1, 7, 42, 100, 131, 2800)] == [1, 1, 1, 8, 50, 100, 200, 3000]
    assert axis_top(20, 100, 96) == 100 and axis_top(20, 100, 101) == 120


def test_missing_readings_split_a_line():
    assert [len(piece) for piece in split_at_gaps(every_5s(1, 2, None, 4, 5, 6))] == [2, 3]
    late = [*every_5s(1, 2, 3), (1100.0, 4), (1105.0, 5)]  # the computer slept
    assert [len(piece) for piece in split_at_gaps(late)] == [3, 2]
    assert split_at_gaps([]) == [] and split_at_gaps(every_5s(None, None)) == []


@pytest.mark.parametrize("axes", [False, True])
def test_a_chart_without_readings_is_empty(axes):
    """An empty grid would look like a broken chart."""
    chart = TrendChart(100, axes=axes)
    assert Picture(chart).is_empty()
    chart.plot(every_5s(None, None), words.percent, warn=80, crit=90)
    assert Picture(chart).is_empty()
    chart.plot(every_5s(10, 20), words.percent)
    assert not Picture(chart).is_empty()


def test_the_line_takes_the_colour_of_the_limit_it_has_passed(show):
    chart = TrendChart(100)
    show(chart, 220, 120)
    chart.plot(every_5s(*[50] * 10, *[85] * 10, *[95] * 10), words.percent, warn=80, crit=90)
    picture = Picture(chart, 300, 100)
    assert near(picture.solid(40), ink(chart))
    assert near(picture.solid(150), ink(chart, "warning"))
    assert near(picture.solid(260), ink(chart, "critical"))


def test_no_line_crosses_a_gap():
    chart = TrendChart(100)
    chart.plot(every_5s(*[50] * 10, *[None] * 10, *[50] * 10), words.percent)
    picture = Picture(chart, 300, 100)
    assert picture.solid(40)[3] > 100 and picture.solid(260)[3] > 100
    assert picture.column(150) == [CLEAR] * 100


def test_a_reading_past_the_axis_makes_the_axis_longer():
    chart = TrendChart(100, axes=True)
    chart.plot(every_5s(50, 150), words.percent, high=100)
    assert chart._range == (0, 150)


def test_a_limit_bar_shows_the_value_and_where_the_limits_are(show):
    bar = LimitBar(200)
    show(bar, 240, 60)
    bar.show_value(50, words.percent, warn=80, crit=90)
    picture = Picture(bar, 200, 14)
    assert picture.at(80, 7)[3] > picture.at(120, 7)[3] > 0  # filled up to the value
    assert near(picture.at(160, 1), ink(bar, "warning"), 5) and near(picture.at(180, 1), ink(bar, "critical"), 5)
    bar.show_value(95, words.percent, warn=80, crit=90)
    assert near(Picture(bar, 200, 14).at(20, 7), ink(bar, "critical"), 5)
    bar.show_value(None, words.percent, warn=80, crit=90)
    assert Picture(bar, 200, 14).at(20, 7) == Picture(bar, 200, 14).at(190, 7)  # only the empty track


def test_a_bar_fills_from_the_side_people_read_from():
    bar = LimitBar(200)
    bar.show_value(30, words.percent)
    assert Picture(bar, 200, 14).at(20, 7)[3] > Picture(bar, 200, 14).at(180, 7)[3]
    bar.set_direction(Gtk.TextDirection.RTL)
    assert Picture(bar, 200, 14).at(20, 7)[3] < Picture(bar, 200, 14).at(180, 7)[3]


def test_shares_fill_their_part_of_the_bar():
    bar = ShareBar()
    bar.show_shares([("Working", 25), ("Light sleep", 75), ("Deep sleep", 0), ("Deepest sleep", 0)])
    picture = Picture(bar, 200, 10)
    assert picture.at(25, 5)[3] == picture.at(45, 5)[3] > picture.at(60, 5)[3] == picture.at(190, 5)[3] > 0
    bar.show_shares([("Working", 0)])
    assert Picture(bar, 200, 10).is_empty()


def test_charts_follow_a_theme_change_while_open(show):
    """Nothing of our own decides the colours, so switching to light, dark or high contrast has to reach the drawings."""
    chart, drawn = TrendChart(60), []
    chart.plot(every_5s(50, 60, 95), words.percent, warn=80, crit=90)
    chart.area.set_draw_func(lambda *_: drawn.append((ink(chart), ink(chart, "critical"))))
    show(chart, 240, 100)
    theme = Gtk.CssProvider()
    theme.load_from_string("* { color: #102030; } .error { color: #405060; }")
    Gtk.StyleContext.add_provider_for_display(chart.get_display(), theme, Gtk.STYLE_PROVIDER_PRIORITY_USER + 1)
    try:
        assert wait_for(lambda: drawn and drawn[-1] == ((0x10, 0x20, 0x30), (0x40, 0x50, 0x60))), drawn
    finally:
        Gtk.StyleContext.remove_provider_for_display(chart.get_display(), theme)


def test_drawings_can_be_read_out():
    """Screen readers get the numbers that the picture shows."""
    said = []
    chart = TrendChart(60)
    chart.update_property = lambda _names, values: said.append(words.THIN.join(values))
    chart.plot(every_5s(50, 60, 95), words.percent)
    assert said == ["Between 50% and 95% over 10\u202fs, now 95%"]
    chart.plot([], words.percent)
    assert said[-1] == "No readings"
