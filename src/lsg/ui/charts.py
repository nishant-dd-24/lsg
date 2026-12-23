"""Small drawings that show a reading against time or against its limits, in the desktop's own colours."""
from __future__ import annotations

from datetime import datetime
from itertools import pairwise
from math import ceil, pi
from statistics import median
from typing import Any, Callable, Sequence

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gtk, Pango, PangoCairo

from lsg.ui import words

Point = tuple[float, float | None]  # clock time in seconds, and the value or None where nothing was read

_LINE = 1.75
_GAP = 3.0  # a wait this many times longer than usual means readings are missing


def nice_ceiling(peak: float) -> float:
    """A round number at or above peak, for the top of an axis that has no natural end."""
    if peak <= 1:
        return 1.0
    size = 10.0 ** (len(str(int(peak))) - 1)
    return next(step * size for step in (1, 2, 3, 4, 5, 6, 8, 10) if step * size >= peak)


def axis_top(low: float, high: float, peak: float) -> float:
    """The usual end of an axis, moved up by whole quarters of it when something lies beyond."""
    step = (high - low) / 4
    return high + step * max(0, ceil((peak - high) / step))


def split_at_gaps(points: Sequence[Point]) -> list[list[tuple[float, float]]]:
    """Cut a series wherever readings are missing, so no line crosses time that nobody measured."""
    steps = [b[0] - a[0] for a, b in pairwise(points)]
    longest = _GAP * median(steps) if steps else 0.0
    pieces: list[list[tuple[float, float]]] = [[]]
    before: float | None = None
    for at, value in points:
        if value is None or (before is not None and at - before > longest):
            pieces.append([])
        if value is not None:
            pieces[-1].append((at, value))
        before = at
    return [piece for piece in pieces if piece]


class _Drawing(Gtk.Box):
    """A drawing area that reads theme colours from styled children, which are never shown."""

    def __init__(self, height: int, width: int = 0) -> None:
        super().__init__(accessible_role=Gtk.AccessibleRole.IMG)
        self._inks: dict[str, Gtk.Widget] = {}
        for name, css in (("warning", "warning"), ("critical", "error")):
            self._inks[name] = Gtk.Box(visible=False, css_classes=[css])
            self.append(self._inks[name])
        self.area = Gtk.DrawingArea(hexpand=True, content_height=height, content_width=width)
        self.area.set_draw_func(self._draw)
        self.append(self.area)

    def ink(self, name: str = "text", strength: float = 1.0) -> tuple[float, float, float, float]:
        colour = self._inks.get(name, self).get_color()
        return colour.red, colour.green, colour.blue, colour.alpha * strength

    def _redraw(self, description: str) -> None:
        self.update_property([Gtk.AccessibleProperty.LABEL], [description])
        self.area.queue_draw()

    def _draw(self, _area: Gtk.DrawingArea, cr: Any, width: int, height: int) -> None:
        raise NotImplementedError

    def _start_from_reading_side(self, cr: Any, width: int) -> None:
        if self.get_direction() == Gtk.TextDirection.RTL:
            cr.translate(width, 0)
            cr.scale(-1, 1)


def _bar(cr: Any, x: float, y: float, width: float, height: float) -> None:
    """Trace a bar with fully round ends."""
    r = min(height, width) / 2
    cr.new_sub_path()
    cr.arc(x + width - r, y + r, r, -pi / 2, pi / 2)
    cr.arc(x + r, y + r, r, pi / 2, 3 * pi / 2)
    cr.close_path()


class LimitBar(_Drawing):
    """A bar for the current value with a mark at each limit, so the distance left can be seen."""

    _THICK = 6

    def __init__(self, width: int = 120) -> None:
        super().__init__(self._THICK + 8, width)
        self.set_valign(Gtk.Align.CENTER)
        self.set_hexpand(False)
        self._width = width
        self._value: float | None = None
        self._range = (0.0, 100.0)
        self._limits: tuple[float | None, float | None] = (None, None)

    def set_narrow(self, narrow: bool) -> None:
        self.area.set_content_width(self._width // 3 if narrow else self._width)

    def show_value(
        self,
        value: float | None,
        say: Callable[[Any], str],
        *,
        low: float = 0.0,
        high: float = 100.0,
        warn: float | None = None,
        crit: float | None = None,
    ) -> None:
        self._value, self._range, self._limits = value, (low, high), (warn, crit)
        limits = f", warns at {say(warn)}" if warn is not None else ""
        self._redraw(f"{say(value)}{limits}")

    def _draw(self, _area: Gtk.DrawingArea, cr: Any, width: int, height: int) -> None:
        self._start_from_reading_side(cr, width)
        low, high = self._range
        warn, crit = self._limits
        top = (height - self._THICK) / 2

        def at(value: float) -> float:
            return max(0.0, min(1.0, (value - low) / (high - low))) * width

        _bar(cr, 0, top, width, self._THICK)
        cr.set_source_rgba(*self.ink(strength=0.14))
        cr.fill()
        if self._value is not None and at(self._value) >= 1:
            state = words.level(self._value, warn, crit)
            _bar(cr, 0, top, max(self._THICK, at(self._value)), self._THICK)
            cr.set_source_rgba(*(self.ink(strength=0.6) if state == "ok" else self.ink(state)))
            cr.fill()
        for limit, name in ((warn, "warning"), (crit, "critical")):
            if limit is not None:
                cr.set_source_rgba(*self.ink(name))
                cr.rectangle(round(at(limit)) - 1, top - 3, 2, self._THICK + 6)
                cr.fill()


class ShareBar(_Drawing):
    """Parts of a whole, from strongest to faintest, in the order they are given."""

    STRENGTHS = (0.85, 0.5, 0.28, 0.14)

    def __init__(self, height: int = 10) -> None:
        super().__init__(height)
        self._shares: list[float] = []

    def show_shares(self, shares: Sequence[tuple[str, float]]) -> None:
        self._shares = [max(0.0, share) for _, share in shares]
        self._redraw(", ".join(f"{name} {words.percent(share)}" for name, share in shares))

    def _draw(self, _area: Gtk.DrawingArea, cr: Any, width: int, height: int) -> None:
        self._start_from_reading_side(cr, width)
        total, x = sum(self._shares), 0.0
        if total <= 0:
            return
        _bar(cr, 0, 0, width, height)
        cr.clip()
        for share, strength in zip(self._shares, self.STRENGTHS):
            wide = share / total * width
            cr.rectangle(x, 0, max(0.0, wide - 1), height)
            cr.set_source_rgba(*self.ink(strength=strength))
            cr.fill()
            x += wide


class ShareKey(_Drawing):
    """The square that names one part of a ShareBar."""

    def __init__(self, strength: float) -> None:
        super().__init__(10, 10)
        self.set_valign(Gtk.Align.CENTER)
        self.area.set_hexpand(False)
        self._strength = strength

    def _draw(self, _area: Gtk.DrawingArea, cr: Any, width: int, height: int) -> None:
        cr.rectangle(0, 0, width, height)
        cr.set_source_rgba(*self.ink(strength=self._strength))
        cr.fill()


class TrendChart(_Drawing):
    """One reading over time, joined by straight lines. Parts past a limit take that limit's colour."""

    def __init__(self, height: int, *, axes: bool = False) -> None:
        super().__init__(height)
        self._axes = axes
        self.points: list[Point] = []
        self._range = (0.0, 100.0)
        self._limits: tuple[float | None, float | None] = (None, None)
        self._say: Callable[[Any], str] = str
        self._live = True

    def plot(
        self,
        points: Sequence[Point],
        say: Callable[[Any], str],
        *,
        low: float = 0.0,
        high: float = 100.0,
        warn: float | None = None,
        crit: float | None = None,
        live: bool = True,
    ) -> None:
        self.points, self._say, self._live = list(points), say, live
        values = [v for _, v in points if v is not None]
        peak = max([high, *values, *(limit for limit in (warn, crit) if limit is not None)])
        self._range, self._limits = (low, axis_top(low, high, peak)), (warn, crit)
        if values:
            span = words.duration(points[-1][0] - points[0][0])
            self._redraw(f"Between {say(min(values))} and {say(max(values))} over {span}, now {say(values[-1])}")
        else:
            self._redraw("No readings")

    def _label(self, cr: Any, text: str) -> tuple[Pango.Layout, int, int]:
        layout = self.area.create_pango_layout(text)
        attrs = Pango.AttrList()
        attrs.insert(Pango.attr_scale_new(0.82))
        attrs.insert(Pango.attr_font_features_new("tnum=1"))
        layout.set_attributes(attrs)
        PangoCairo.update_layout(cr, layout)
        return layout, *layout.get_pixel_size()

    def _draw(self, _area: Gtk.DrawingArea, cr: Any, width: int, height: int) -> None:
        pieces = split_at_gaps(self.points)
        if not pieces:
            return
        low, high = self._range
        warn, crit = self._limits
        limits = [(v, name) for v, name in ((warn, "warning"), (crit, "critical")) if v is not None and low < v < high]
        left, right, top, bottom = 1.0, 1.0, 2.0, 2.0
        scale: list[tuple[float, tuple[Pango.Layout, int, int]]] = []
        marks: list[tuple[float, tuple[Pango.Layout, int, int]]] = []
        if self._axes:
            scale = [(v, self._label(cr, self._say(v))) for v in (low, (low + high) / 2, high)]
            marks = [(v, self._label(cr, self._say(v))) for v, _ in limits]
            line_height = scale[0][1][2]
            left = max(label[1] for _, label in scale) + 8
            right = max((label[1] + 6 for _, label in marks), default=1)
            top, bottom = line_height / 2, line_height + 6
        plot_w, plot_h = max(1.0, width - left - right), max(1.0, height - top - bottom)
        first, last = self.points[0][0], self.points[-1][0]

        def x(at: float) -> float:
            return left + (at - first) / max(1e-6, last - first) * plot_w

        def y(value: float) -> float:
            return top + (1 - (value - low) / max(1e-6, high - low)) * plot_h

        cr.set_line_width(1)
        for value, (layout, text_w, text_h) in scale:
            cr.set_source_rgba(*self.ink(strength=0.12))
            cr.move_to(left, round(y(value)) + 0.5)
            cr.rel_line_to(plot_w, 0)
            cr.stroke()
            cr.set_source_rgba(*self.ink(strength=0.65))
            cr.move_to(left - 8 - text_w, y(value) - text_h / 2)
            PangoCairo.show_layout(cr, layout)
        cr.save()
        cr.set_dash([3, 3])
        for value, name in limits:
            cr.set_source_rgba(*self.ink(name, 0.75 if self._axes else 0.45))
            cr.move_to(left, round(y(value)) + 0.5)
            cr.rel_line_to(plot_w, 0)
            cr.stroke()
        cr.restore()
        places = [y(value) for value, _ in marks]
        if len(places) == 2 and places[0] - places[1] < marks[0][1][2]:
            middle, half = sum(places) / 2, marks[0][1][2] / 2
            places = [middle + half, middle - half]
        for middle, (_, (layout, _, text_h)) in zip(places, marks):
            cr.set_source_rgba(*self.ink(strength=0.65))
            cr.move_to(left + plot_w + 6, middle - text_h / 2)
            PangoCairo.show_layout(cr, layout)
        if self._axes:
            self._draw_times(cr, left, plot_w, top + plot_h + 6, first, last)

        edges = [low, *(v for v, _ in limits), high]
        for (start, end), name in zip(pairwise(edges), ["text", *(name for _, name in limits)]):
            self._draw_band(cr, pieces, x, y, (left - 1, plot_w + 2), (start, end), name)

    def _draw_times(self, cr: Any, left: float, plot_w: float, at_y: float, first: float, last: float) -> None:
        if self._live:
            begin, end = f"{words.duration(round((last - first) / 60) * 60 or last - first)} ago", "Now"
        else:
            begin, end = (words.clock(datetime.fromtimestamp(t).astimezone()) for t in (first, last))
        cr.set_source_rgba(*self.ink(strength=0.65))
        layout, start_w, _ = self._label(cr, begin)
        cr.move_to(left, at_y)
        PangoCairo.show_layout(cr, layout)
        layout, end_w, _ = self._label(cr, end)
        if start_w + end_w + 8 < plot_w:
            cr.move_to(left + plot_w - end_w, at_y)
            PangoCairo.show_layout(cr, layout)

    def _draw_band(
        self,
        cr: Any,
        pieces: list[list[tuple[float, float]]],
        x: Callable[[float], float],
        y: Callable[[float], float],
        across: tuple[float, float],
        band: tuple[float, float],
        name: str,
    ) -> None:
        """Draw the part of the line whose values lie between two limits."""
        upper = 0.0 if band[1] == self._range[1] else y(band[1])
        cr.save()
        cr.rectangle(across[0], upper, across[1], y(band[0]) - upper + (_LINE if band[0] == self._range[0] else 0))
        cr.clip()
        cr.set_line_width(_LINE)
        for piece in pieces:
            for idx, (at, value) in enumerate(piece):
                (cr.line_to if idx else cr.move_to)(x(at), y(value))
            if len(piece) == 1:
                cr.arc(x(piece[0][0]), y(piece[0][1]), _LINE, 0, 2 * pi)
                cr.set_source_rgba(*self.ink(name))
                cr.fill()
                continue
            line = cr.copy_path()
            cr.line_to(x(piece[-1][0]), y(self._range[0]))
            cr.line_to(x(piece[0][0]), y(self._range[0]))
            cr.close_path()
            cr.set_source_rgba(*self.ink(name, 0.08))
            cr.fill()
            cr.append_path(line)
            cr.set_source_rgba(*(self.ink(strength=0.8) if name == "text" else self.ink(name)))
            cr.stroke()
        cr.restore()
