"""Layouts that let the dashboard shrink: wrapping rows, dropping columns, collapsing sidebar."""
from __future__ import annotations

from typing import Sequence

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gtk, Pango

_H = Gtk.Orientation.HORIZONTAL
_V = Gtk.Orientation.VERTICAL


def text_px(widget: Gtk.Widget) -> float:
    """Pixel size of the widget's text, including the system font size and text scaling."""
    desc = widget.get_pango_context().get_font_description()
    size = desc.get_size() / Pango.SCALE if desc is not None else 0.0
    if size <= 0:
        return 13.0
    return size if desc.get_size_is_absolute() else size * 96.0 / 72.0


def motion_allowed(widget: Gtk.Widget | None) -> bool:
    """Return whether animations are enabled in the widget's Gtk.Settings."""
    settings = widget.get_settings() if widget is not None and hasattr(widget, "get_settings") else None
    if settings is None:
        settings = Gtk.Settings.get_default()
    if settings is None:
        return True
    return bool(settings.get_property("gtk-enable-animations"))


def sync_stack_motion(
    stack: Gtk.Stack,
    duration_ms: int,
    transition: Gtk.StackTransitionType = Gtk.StackTransitionType.CROSSFADE,
) -> None:
    """Enable a stack's transition only when system animations are allowed."""
    if motion_allowed(stack):
        stack.set_transition_type(transition)
        stack.set_transition_duration(min(duration_ms, 200))
    else:
        stack.set_transition_type(Gtk.StackTransitionType.NONE)
        stack.set_transition_duration(0)


def _children(widget: Gtk.Widget) -> list[Gtk.Widget]:
    found = []
    child = widget.get_first_child()
    while child is not None:
        if child.should_layout():
            found.append(child)
        child = child.get_next_sibling()
    return found


def _place(parent: Gtk.Widget, child: Gtk.Widget, x: int, y: int, w: int, h: int) -> None:
    rect = Gdk.Rectangle()
    rect.x = parent.get_width() - x - w if parent.get_direction() == Gtk.TextDirection.RTL else x
    rect.y, rect.width, rect.height = y, w, h
    child.size_allocate(rect, -1)


def flow_lines(widths: Sequence[int], available: int, spacing: int) -> list[list[int]]:
    """Group item indexes into lines that fit the available width."""
    lines: list[list[int]] = []
    used = 0
    for idx, width in enumerate(widths):
        if lines and used + spacing + width <= available:
            lines[-1].append(idx)
            used += spacing + width
        else:
            lines.append([idx])
            used = width
    return lines


def column_count(steps: Sequence[int], col_width: int, available: int, spacing: int) -> int:
    """Largest allowed column count that gives every column at least col_width."""
    for n in sorted(steps, reverse=True):
        if n * col_width + (n - 1) * spacing <= available:
            return n
    return 1


class _FlowLayout(Gtk.LayoutManager):
    def __init__(self, spacing: int) -> None:
        super().__init__()
        self._spacing = spacing

    def _lines(self, kids: list[Gtk.Widget], available: int) -> list[list[tuple[Gtk.Widget, int]]]:
        widths = []
        for kid in kids:
            low, nat, _, _ = kid.measure(_H, -1)
            widths.append(max(low, min(nat, available)))
        out = []
        for line in flow_lines(widths, available, self._spacing):
            spare = available - sum(widths[i] for i in line) - self._spacing * (len(line) - 1)
            growers = [i for i in line if kids[i].compute_expand(_H)]
            for pos, i in enumerate(growers):
                share = max(0, spare) // (len(growers) - pos)
                widths[i] += share
                spare -= share
            out.append([(kids[i], widths[i]) for i in line])
        return out

    @staticmethod
    def _height(line: list[tuple[Gtk.Widget, int]]) -> int:
        return max(kid.measure(_V, width)[1] for kid, width in line)

    def do_get_request_mode(self, _widget: Gtk.Widget) -> Gtk.SizeRequestMode:
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(self, widget: Gtk.Widget, orientation: Gtk.Orientation, for_size: int) -> tuple[int, int, int, int]:
        kids = _children(widget)
        if not kids:
            return 0, 0, -1, -1
        sizes = [kid.measure(_H, -1) for kid in kids]
        natural = sum(s[1] for s in sizes) + self._spacing * (len(kids) - 1)
        if orientation == _H:
            return max(s[0] for s in sizes), natural, -1, -1
        lines = self._lines(kids, for_size if for_size >= 0 else natural)
        height = sum(self._height(line) for line in lines) + self._spacing * (len(lines) - 1)
        return height, height, -1, -1

    def do_allocate(self, widget: Gtk.Widget, width: int, height: int, _baseline: int) -> None:
        lines = self._lines(_children(widget), width)
        y = 0
        for line in lines:
            line_h = max(self._height(line), height if len(lines) == 1 else 0)
            x = 0
            for kid, kid_w in line:
                _place(widget, kid, x, y, kid_w, line_h)
                x += kid_w + self._spacing
            y += line_h + self._spacing


class _ColumnsLayout(Gtk.LayoutManager):
    def __init__(self, steps: Sequence[int], col_rem: float, spacing: int) -> None:
        super().__init__()
        self._steps = tuple(steps)
        self._col_rem = col_rem
        self._spacing = spacing

    def _grid(self, widget: Gtk.Widget, available: int) -> tuple[list[list[Gtk.Widget]], int]:
        kids = _children(widget)
        narrowest = max((kid.measure(_H, -1)[0] for kid in kids), default=0)
        comfortable = max(narrowest, round(self._col_rem * text_px(widget)))
        n = column_count(self._steps, comfortable, available, self._spacing)
        col_w = max(narrowest, (available - self._spacing * (n - 1)) // n)
        return [kids[i:i + n] for i in range(0, len(kids), n)], col_w

    def do_get_request_mode(self, _widget: Gtk.Widget) -> Gtk.SizeRequestMode:
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(self, widget: Gtk.Widget, orientation: Gtk.Orientation, for_size: int) -> tuple[int, int, int, int]:
        kids = _children(widget)
        if not kids:
            return 0, 0, -1, -1
        sizes = [kid.measure(_H, -1) for kid in kids]
        most = max(self._steps)
        natural = max(s[1] for s in sizes) * most + self._spacing * (most - 1)
        if orientation == _H:
            return max(s[0] for s in sizes), natural, -1, -1
        rows, col_w = self._grid(widget, for_size if for_size >= 0 else natural)
        gaps = self._spacing * (len(rows) - 1)
        low = sum(max(k.measure(_V, col_w)[0] for k in row) for row in rows) + gaps
        nat = sum(max(k.measure(_V, col_w)[1] for k in row) for row in rows) + gaps
        return low, nat, -1, -1

    def do_allocate(self, widget: Gtk.Widget, width: int, height: int, _baseline: int) -> None:
        rows, col_w = self._grid(widget, width)
        if not rows:
            return
        heights = [max(k.measure(_V, col_w)[0] for k in row) for row in rows]
        spare = max(0, height - sum(heights) - self._spacing * (len(rows) - 1))
        y = 0
        for idx, row in enumerate(rows):
            share = spare // (len(rows) - idx)
            spare -= share
            for col, kid in enumerate(row):
                _place(widget, kid, col * (col_w + self._spacing), y, col_w, heights[idx] + share)
            y += heights[idx] + share + self._spacing


class _SidebarLayout(Gtk.LayoutManager):
    """Children are the full sidebar, its icon-only version, and the content."""

    _CONTENT_REM = 40.0

    def do_get_request_mode(self, _widget: Gtk.Widget) -> Gtk.SizeRequestMode:
        return Gtk.SizeRequestMode.CONSTANT_SIZE

    def do_measure(self, widget: Gtk.Widget, orientation: Gtk.Orientation, _for_size: int) -> tuple[int, int, int, int]:
        full, rail, content = (kid.measure(orientation, -1) for kid in _children(widget))
        if orientation == _H:
            return rail[0] + content[0], full[1] + content[1], -1, -1
        low = max(full[0], rail[0], content[0])
        return low, max(low, content[1]), -1, -1

    def do_allocate(self, widget: Gtk.Widget, width: int, height: int, _baseline: int) -> None:
        full, rail, content = _children(widget)
        full_w = full.measure(_H, -1)[0]
        comfortable = max(content.measure(_H, -1)[0], round(self._CONTENT_REM * text_px(widget)))
        wide = width >= full_w + comfortable
        full.set_child_visible(wide)
        rail.set_child_visible(not wide)
        side, side_w = (full, full_w) if wide else (rail, rail.measure(_H, -1)[0])
        _place(widget, side, 0, 0, side_w, height)
        _place(widget, content, side_w, 0, width - side_w, height)


class WrapRow(Gtk.Box):
    """A row whose items continue on the next line when they run out of width."""

    def __init__(self, spacing: int = 8) -> None:
        super().__init__()
        self.set_layout_manager(_FlowLayout(spacing))


class Columns(Gtk.Box):
    """Equal columns that drop to a smaller allowed count when each gets under col_rem wide."""

    def __init__(self, steps: Sequence[int], col_rem: float, spacing: int = 14) -> None:
        super().__init__()
        self.set_layout_manager(_ColumnsLayout(steps, col_rem, spacing))


class _EventRowLayout(Gtk.LayoutManager):
    """Keep every event row in the same inline or stacked layout at a given width."""

    def __init__(self, spacing: int, row_spacing: int, min_tail_rem: float) -> None:
        super().__init__()
        self._spacing = spacing
        self._row_spacing = row_spacing
        self._min_tail_rem = min_tail_rem

    def _arrange(
        self,
        widget: Gtk.Widget,
        kids: list[Gtk.Widget],
        available: int,
    ) -> tuple[bool, list[list[tuple[Gtk.Widget, int]]], int]:
        meta = kids[:-1]
        tail = kids[-1]
        meta_widths = []
        for kid in meta:
            low, nat, _, _ = kid.measure(_H, -1)
            meta_widths.append(max(low, min(nat, available)))

        meta_total = sum(meta_widths) + self._spacing * max(0, len(meta_widths) - 1)
        min_tail = round(self._min_tail_rem * text_px(widget))
        tail_low = tail.measure(_H, -1)[0]
        if meta and meta_total + self._spacing + min_tail <= available:
            tail_w = max(tail_low, available - meta_total - self._spacing)
            return True, [list(zip(meta, meta_widths))], tail_w

        lines = [
            [(meta[i], meta_widths[i]) for i in line]
            for line in flow_lines(meta_widths, available, self._spacing)
        ]
        return False, lines, max(tail_low, available)

    def do_get_request_mode(self, _widget: Gtk.Widget) -> Gtk.SizeRequestMode:
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(self, widget: Gtk.Widget, orientation: Gtk.Orientation, for_size: int) -> tuple[int, int, int, int]:
        kids = _children(widget)
        if not kids:
            return 0, 0, -1, -1
        if len(kids) == 1:
            return kids[0].measure(orientation, for_size)
        sizes = [k.measure(_H, -1) for k in kids]
        min_w = max(s[0] for s in sizes)
        nat_w = sum(s[1] for s in sizes) + self._spacing * (len(kids) - 1)
        if orientation == _H:
            return min_w, nat_w, -1, -1

        avail = for_size if for_size >= 0 else nat_w
        inline, meta_lines, tail_w = self._arrange(widget, kids, avail)
        if inline:
            meta_items = meta_lines[0]
            tail = kids[-1]
            meta_low = max(k.measure(_V, w)[0] for k, w in meta_items)
            meta_nat = max(k.measure(_V, w)[1] for k, w in meta_items)
            first_h = meta_items[0][0].measure(_V, meta_items[0][1])[1]
            top_off = max(0, (meta_nat - first_h) // 2)
            tail_low, tail_nat, _, _ = tail.measure(_V, tail_w)
            return max(meta_low, top_off + tail_low), max(meta_nat, top_off + tail_nat), -1, -1

        rows = meta_lines + [[(kids[-1], tail_w)]]
        gaps = self._row_spacing * (len(rows) - 1)
        low = sum(max(k.measure(_V, w)[0] for k, w in row) for row in rows) + gaps
        nat = sum(max(k.measure(_V, w)[1] for k, w in row) for row in rows) + gaps
        return low, nat, -1, -1

    def do_allocate(self, widget: Gtk.Widget, width: int, height: int, _baseline: int) -> None:
        kids = _children(widget)
        if not kids:
            return
        if len(kids) == 1:
            _place(widget, kids[0], 0, 0, width, height)
            return

        inline, meta_lines, tail_w = self._arrange(widget, kids, width)
        if inline:
            meta_items = meta_lines[0]
            tail = kids[-1]
            meta_h = max(k.measure(_V, w)[1] for k, w in meta_items)
            first_h = meta_items[0][0].measure(_V, meta_items[0][1])[1]
            tail_h = tail.measure(_V, tail_w)[1]
            x = 0
            for kid, kid_w in meta_items:
                _place(widget, kid, x, 0, kid_w, meta_h)
                x += kid_w + self._spacing
            tail_y = max(0, (meta_h - tail_h) // 2) if tail_h <= meta_h else max(0, (meta_h - first_h) // 2)
            _place(widget, tail, x, tail_y, tail_w, max(0, min(tail_h, height - tail_y)))
            return

        y = 0
        for line in meta_lines:
            line_h = max(k.measure(_V, w)[1] for k, w in line)
            x = 0
            for kid, kid_w in line:
                _place(widget, kid, x, y, kid_w, line_h)
                x += kid_w + self._spacing
            y += line_h + self._row_spacing
        tail = kids[-1]
        tail_h = tail.measure(_V, tail_w)[1]
        _place(widget, tail, 0, y, tail_w, max(tail_h, height - y))


class EventRow(Gtk.Box):
    """Event table row that keeps its message inline or stacked uniformly across all rows."""

    def __init__(self, spacing: int = 12, row_spacing: int = 4, min_tail_rem: float = 20.0) -> None:
        super().__init__()
        self.set_layout_manager(_EventRowLayout(spacing, row_spacing, min_tail_rem))


class _ProcessRowLayout(Gtk.LayoutManager):
    """Keep process header and rows aligned on one line, or stacked uniformly when narrow."""

    def __init__(self, spacing: int, row_spacing: int, min_name_rem: float) -> None:
        super().__init__()
        self._spacing = spacing
        self._row_spacing = row_spacing
        self._min_name_rem = min_name_rem

    def _arrange(
        self,
        widget: Gtk.Widget,
        kids: list[Gtk.Widget],
        available: int,
    ) -> tuple[bool, list[int], int]:
        widths = [kid.measure(_H, -1)[1] for kid in kids]
        name_low = kids[2].measure(_H, -1)[0]
        fixed = widths[0] + widths[1] + widths[3] + widths[4] + widths[5] + 5 * self._spacing
        min_name = max(name_low, round(self._min_name_rem * text_px(widget)))
        if fixed + min_name <= available:
            return True, widths, max(name_low, available - fixed)
        line1_fixed = widths[0] + widths[1] + 2 * self._spacing
        return False, widths, max(name_low, available - line1_fixed)

    def do_get_request_mode(self, _widget: Gtk.Widget) -> Gtk.SizeRequestMode:
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(self, widget: Gtk.Widget, orientation: Gtk.Orientation, for_size: int) -> tuple[int, int, int, int]:
        kids = _children(widget)
        if len(kids) != 6:
            return 0, 0, -1, -1
        sizes = [k.measure(_H, -1) for k in kids]
        nat_w = sum(s[1] for s in sizes) + self._spacing * 5
        if orientation == _H:
            line1_min = sizes[0][1] + sizes[1][1] + sizes[2][0] + self._spacing * 2
            line2_min = sizes[3][1] + sizes[4][1] + sizes[5][1] + self._spacing * 2
            return max(line1_min, line2_min), nat_w, -1, -1

        avail = for_size if for_size >= 0 else nat_w
        inline, widths, name_w = self._arrange(widget, kids, avail)
        col_ws = [widths[0], widths[1], name_w, widths[3], widths[4], widths[5]]
        if inline:
            low = max(k.measure(_V, w)[0] for k, w in zip(kids, col_ws))
            nat = max(k.measure(_V, w)[1] for k, w in zip(kids, col_ws))
            return low, nat, -1, -1

        line1 = list(zip(kids[:3], col_ws[:3]))
        line2 = list(zip(kids[3:], col_ws[3:]))
        h1_low = max(k.measure(_V, w)[0] for k, w in line1)
        h1_nat = max(k.measure(_V, w)[1] for k, w in line1)
        h2_low = max(k.measure(_V, w)[0] for k, w in line2)
        h2_nat = max(k.measure(_V, w)[1] for k, w in line2)
        return h1_low + self._row_spacing + h2_low, h1_nat + self._row_spacing + h2_nat, -1, -1

    def do_allocate(self, widget: Gtk.Widget, width: int, height: int, _baseline: int) -> None:
        kids = _children(widget)
        if len(kids) != 6:
            return
        inline, widths, name_w = self._arrange(widget, kids, width)
        col_ws = [widths[0], widths[1], name_w, widths[3], widths[4], widths[5]]
        if inline:
            x = 0
            for kid, col_w in zip(kids, col_ws):
                _place(widget, kid, x, 0, col_w, height)
                x += col_w + self._spacing
            return

        h1 = max(k.measure(_V, w)[1] for k, w in zip(kids[:3], col_ws[:3]))
        h2 = max(k.measure(_V, w)[1] for k, w in zip(kids[3:], col_ws[3:]))
        x = 0
        for kid, col_w in zip(kids[:3], col_ws[:3]):
            _place(widget, kid, x, 0, col_w, h1)
            x += col_w + self._spacing

        line2_w = col_ws[3] + col_ws[4] + col_ws[5] + self._spacing * 2
        indent = widths[0] + self._spacing
        x = indent if indent + line2_w <= width else max(0, width - line2_w)
        y = h1 + self._row_spacing
        for kid, col_w in zip(kids[3:], col_ws[3:]):
            _place(widget, kid, x, y, col_w, max(h2, height - y))
            x += col_w + self._spacing


class ProcessRow(Gtk.Box):
    """Six-column process row that stays aligned inline or wraps uniformly when narrow."""

    def __init__(self, spacing: int = 10, row_spacing: int = 3, min_name_rem: float = 8.0) -> None:
        super().__init__()
        self.set_layout_manager(_ProcessRowLayout(spacing, row_spacing, min_name_rem))


class _HistoryRowLayout(Gtk.LayoutManager):
    """Keep history header and rows on one line when wide, or stack in two or three lines."""

    def __init__(self, spacing: int, row_spacing: int, min_name_rem: float) -> None:
        super().__init__()
        self._spacing = spacing
        self._row_spacing = row_spacing
        self._min_name_rem = min_name_rem

    def _lines(
        self,
        widget: Gtk.Widget,
        kids: list[Gtk.Widget],
        available: int,
    ) -> list[list[tuple[Gtk.Widget, int]]]:
        sizes = [kid.measure(_H, -1) for kid in kids]
        widths = [s[1] for s in sizes]
        name_low = sizes[1][0]
        fixed = widths[0] + widths[2] + widths[3] + widths[4] + widths[5] + 5 * self._spacing
        min_name = max(name_low, round(self._min_name_rem * text_px(widget)))
        if fixed + min_name <= available:
            name_w = max(name_low, available - fixed)
            return [[
                (kids[0], widths[0]),
                (kids[1], name_w),
                (kids[2], widths[2]),
                (kids[3], widths[3]),
                (kids[4], widths[4]),
                (kids[5], widths[5]),
            ]]

        name_w = max(name_low, available - widths[0] - self._spacing)
        line1 = [(kids[0], widths[0]), (kids[1], name_w)]
        line2_w = widths[2] + widths[3] + widths[4] + widths[5] + 3 * self._spacing
        if line2_w <= available:
            return [
                line1,
                [
                    (kids[2], widths[2]),
                    (kids[3], widths[3]),
                    (kids[4], widths[4]),
                    (kids[5], widths[5]),
                ],
            ]

        return [
            line1,
            [
                (kids[2], min(widths[2], available)),
                (kids[3], min(widths[3], available)),
                (kids[5], min(widths[5], available)),
            ],
            [(kids[4], min(widths[4], available))],
        ]

    def do_get_request_mode(self, _widget: Gtk.Widget) -> Gtk.SizeRequestMode:
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(self, widget: Gtk.Widget, orientation: Gtk.Orientation, for_size: int) -> tuple[int, int, int, int]:
        kids = _children(widget)
        if len(kids) != 6:
            return 0, 0, -1, -1
        sizes = [k.measure(_H, -1) for k in kids]
        nat_w = sum(s[1] for s in sizes) + self._spacing * 5
        if orientation == _H:
            line1_min = sizes[0][1] + sizes[1][0] + self._spacing
            line2_min = sizes[2][1] + sizes[3][1] + sizes[5][1] + self._spacing * 2
            line3_min = sizes[4][0]
            return max(line1_min, line2_min, line3_min), nat_w, -1, -1

        avail = for_size if for_size >= 0 else nat_w
        lines = self._lines(widget, kids, avail)
        gaps = self._row_spacing * (len(lines) - 1)
        low = sum(max(k.measure(_V, w)[0] for k, w in line) for line in lines) + gaps
        nat = sum(max(k.measure(_V, w)[1] for k, w in line) for line in lines) + gaps
        return low, nat, -1, -1

    def do_allocate(self, widget: Gtk.Widget, width: int, height: int, _baseline: int) -> None:
        kids = _children(widget)
        if len(kids) != 6:
            return
        lines = self._lines(widget, kids, width)
        heights = [max(k.measure(_V, w)[1] for k, w in line) for line in lines]
        y = 0
        for idx, line in enumerate(lines):
            row_h = max(heights[idx], height - y) if idx == len(lines) - 1 and len(lines) == 1 else heights[idx]
            x = 0
            if idx > 0:
                indent = kids[0].measure(_H, -1)[1] + self._spacing
                line_w = sum(w for _, w in line) + self._spacing * (len(line) - 1)
                if indent + line_w <= width:
                    x = indent
            for kid, col_w in line:
                _place(widget, kid, x, y, col_w, row_h)
                x += col_w + self._spacing
            y += row_h + self._row_spacing


class HistoryRow(Gtk.Box):
    """Six-column history row (PID, name, started, duration, result, peak memory) that wraps cleanly."""

    def __init__(self, spacing: int = 10, row_spacing: int = 4, min_name_rem: float = 8.0) -> None:
        super().__init__()
        self.set_layout_manager(_HistoryRowLayout(spacing, row_spacing, min_name_rem))


class _MaxWidthLayout(Gtk.LayoutManager):
    """Cap child width at max_rem while shrinking freely down to the minimum width."""

    def __init__(self, max_rem: float) -> None:
        super().__init__()
        self._max_rem = max_rem

    def _cap(self, widget: Gtk.Widget, min_w: int) -> int:
        return max(min_w, round(self._max_rem * text_px(widget)))

    def do_get_request_mode(self, _widget: Gtk.Widget) -> Gtk.SizeRequestMode:
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(self, widget: Gtk.Widget, orientation: Gtk.Orientation, for_size: int) -> tuple[int, int, int, int]:
        kids = _children(widget)
        if not kids:
            return 0, 0, -1, -1
        child = kids[0]
        min_w = child.measure(_H, -1)[0]
        cap = self._cap(widget, min_w)
        if orientation == _H:
            return min_w, cap, -1, -1
        avail = max(min_w, min(for_size, cap)) if for_size >= 0 else cap
        return child.measure(_V, avail)

    def do_allocate(self, widget: Gtk.Widget, width: int, height: int, _baseline: int) -> None:
        kids = _children(widget)
        if not kids:
            return
        child = kids[0]
        min_w = child.measure(_H, -1)[0]
        child_w = max(min_w, min(width, self._cap(widget, min_w)))
        _place(widget, child, 0, 0, child_w, height)


class MaxWidthBox(Gtk.Box):
    """Left-aligned container that caps content width to max_rem and shrinks cleanly."""

    def __init__(self, max_rem: float = 54.0) -> None:
        super().__init__()
        self.set_layout_manager(_MaxWidthLayout(max_rem))


class _SettingRowLayout(Gtk.LayoutManager):
    """Place label and control side by side when wide, or stack cleanly when narrow."""

    def __init__(self, spacing: int, row_spacing: int, min_left_rem: float) -> None:
        super().__init__()
        self._spacing = spacing
        self._row_spacing = row_spacing
        self._min_left_rem = min_left_rem

    def _inline(self, widget: Gtk.Widget, left: Gtk.Widget, ctrl: Gtk.Widget, available: int) -> tuple[bool, int, int]:
        left_min = left.measure(_H, -1)[0]
        ctrl_min, ctrl_nat, _, _ = ctrl.measure(_H, -1)
        min_left = max(left_min, round(self._min_left_rem * text_px(widget)))
        if min_left + self._spacing + ctrl_nat <= available:
            ctrl_w = ctrl_nat
            left_w = max(left_min, available - self._spacing - ctrl_w)
            return True, left_w, ctrl_w
        return False, max(left_min, available), max(ctrl_min, min(ctrl_nat, available))

    def do_get_request_mode(self, _widget: Gtk.Widget) -> Gtk.SizeRequestMode:
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(self, widget: Gtk.Widget, orientation: Gtk.Orientation, for_size: int) -> tuple[int, int, int, int]:
        kids = _children(widget)
        if len(kids) != 2:
            return (0, 0, -1, -1) if not kids else kids[0].measure(orientation, for_size)
        left, ctrl = kids
        l_min, l_nat, _, _ = left.measure(_H, -1)
        c_min, c_nat, _, _ = ctrl.measure(_H, -1)
        nat_w = l_nat + self._spacing + c_nat
        if orientation == _H:
            return max(l_min, c_min), nat_w, -1, -1
        avail = for_size if for_size >= 0 else nat_w
        inline, left_w, ctrl_w = self._inline(widget, left, ctrl, avail)
        lh_low, lh_nat, _, _ = left.measure(_V, left_w)
        ch_low, ch_nat, _, _ = ctrl.measure(_V, ctrl_w)
        if inline:
            return max(lh_low, ch_low), max(lh_nat, ch_nat), -1, -1
        return lh_low + self._row_spacing + ch_low, lh_nat + self._row_spacing + ch_nat, -1, -1

    def do_allocate(self, widget: Gtk.Widget, width: int, height: int, _baseline: int) -> None:
        kids = _children(widget)
        if len(kids) != 2:
            if kids:
                _place(widget, kids[0], 0, 0, width, height)
            return
        left, ctrl = kids
        inline, left_w, ctrl_w = self._inline(widget, left, ctrl, width)
        lh = left.measure(_V, left_w)[1]
        ch = ctrl.measure(_V, ctrl_w)[1]
        if inline:
            left_y = max(0, (height - lh) // 2)
            ctrl_y = max(0, (height - ch) // 2)
            _place(widget, left, 0, left_y, left_w, min(lh, height - left_y))
            _place(widget, ctrl, width - ctrl_w, ctrl_y, ctrl_w, min(ch, height - ctrl_y))
            return
        _place(widget, left, 0, 0, left_w, lh)
        y = lh + self._row_spacing
        _place(widget, ctrl, 0, y, ctrl_w, min(ch, max(0, height - y)))


class SettingRow(Gtk.Box):
    """Responsive setting row keeping label and control aligned or stacked cleanly."""

    def __init__(self, spacing: int = 12, row_spacing: int = 6, min_left_rem: float = 10.5) -> None:
        super().__init__()
        self.set_layout_manager(_SettingRowLayout(spacing, row_spacing, min_left_rem))


def apply_wrap_layout(widget: Gtk.Widget, spacing: int = 2) -> None:
    """Attach a wrapping flow layout manager to a container widget."""
    widget.set_layout_manager(_FlowLayout(spacing))


class SidebarShell(Gtk.Box):
    """Window body that swaps the full sidebar for icons when the window is narrow."""

    def __init__(self, full: Gtk.Widget, rail: Gtk.Widget, content: Gtk.Widget) -> None:
        super().__init__()
        self.set_layout_manager(_SidebarLayout())
        for child in (full, rail, content):
            self.append(child)
