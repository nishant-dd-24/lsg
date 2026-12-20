"""Cairo real-time sparkline and multi-series chart widgets with Wayland VSync animations."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("GLib", "2.0")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import GLib, Gtk, Pango, PangoCairo

from lsg.ui.layouts import motion_allowed, text_px
from lsg.ui.palette import rgb

_CHART_ANIM_US = 200_000  # <=200ms VSync eased transition
_BASE_TEXT_PX = 13.0  # chart font sizes and label gaps below are drawn for this text size
SERIES_LINE_WIDTH = 2.0
SERIES_DASH_PATTERN = (6.0, 4.0)


def nice_axis_max(peak: float, *, minimum: float = 4.0, headroom: float = 1.1) -> float:
    """Return a 4-divisible integer axis ceiling at or above max(minimum, peak * headroom)."""
    target = max(float(minimum), float(peak) * headroom if peak > 0 else float(minimum))
    raw_step = max(1.0, target / 4.0)
    magnitude = 10.0 ** int(len(str(int(raw_step))) - 1) if raw_step >= 10.0 else 1.0
    while magnitude * 10.0 <= raw_step:
        magnitude *= 10.0
    for mult in (1, 2, 3, 4, 5, 6, 8, 10):
        step = int(round(mult * magnitude))
        if step >= raw_step:
            return float(step * 4)
    return float(int(round(10 * magnitude)) * 4)


@dataclass
class ChartSeries:
    label: str
    values: list[float]
    color: str
    unit: str = ""
    min_val: float = 0.0
    max_val: float = 100.0
    fill: bool = False
    dashed: bool = False


def stroke_series_style(
    cr: cairo.Context, color_rgb: tuple[float, float, float], dashed: bool = False
) -> None:
    """Apply consistent line width, caps, and optional dash pattern for series and legend swatches."""
    cr.set_source_rgb(*color_rgb)
    cr.set_line_width(SERIES_LINE_WIDTH)
    cr.set_line_join(cairo.LINE_JOIN_ROUND)
    if dashed:
        cr.set_line_cap(cairo.LINE_CAP_BUTT)
        cr.set_dash(SERIES_DASH_PATTERN)
    else:
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_dash([])


def ease_out_cubic(t: float) -> float:
    clamped = max(0.0, min(1.0, t))
    return 1.0 - (1.0 - clamped) ** 3


def detect_slide_shift(prev: list[float], target: list[float]) -> int:
    """Return step shift k (1..3) if target is a sliding-window advance of prev, else 0."""
    if len(prev) != len(target) or len(prev) < 4:
        return 0
    for k in (1, 2, 3):
        if k < len(prev) and prev[k:] == target[:-k]:
            return k
    return 0


def align_series(prev: list[float], target: list[float]) -> list[float]:
    """Align a previous sample series to target length for smooth tick interpolation."""
    if not prev or not target:
        return list(target)
    if len(prev) == len(target):
        if len(prev) >= 2 and prev[1:] == target[:-1]:
            return prev[1:] + [prev[-1]]
        return list(prev)
    if len(target) == len(prev) + 1 and target[:-1] == prev:
        return prev + [prev[-1]]
    n_prev = len(prev)
    n_tgt = len(target)
    if n_prev == 1:
        return [prev[0]] * n_tgt
    out: list[float] = []
    for i in range(n_tgt):
        pos = (i / max(1, n_tgt - 1)) * (n_prev - 1)
        lo = int(pos)
        hi = min(n_prev - 1, lo + 1)
        frac = pos - lo
        out.append(prev[lo] + (prev[hi] - prev[lo]) * frac)
    return out


def interpolate_series(start: list[float], target: list[float], eased: float) -> list[float]:
    return [s + (t - s) * eased for s, t in zip(start, target)]


def compute_slide_points(
    prev: list[float],
    target: list[float],
    shift: int,
    eased: float,
    px: float,
    py: float,
    pw: float,
    ph: float,
    lo: float,
    hi: float,
) -> list[tuple[float, float]]:
    """Compute smooth sliding waveform points with live right-edge endpoint interpolation."""
    n = len(target)
    span = max(1e-6, hi - lo)
    dx = pw / max(1, n - 1)

    def _y(v: float) -> float:
        norm = max(0.0, min(1.0, (v - lo) / span))
        return py + ph * (1.0 - norm)

    pts: list[tuple[float, float]] = []
    # Historical points slide smoothly left by shift * eased * dx
    extended = prev[:shift] + target[:-1]
    for j, val in enumerate(extended):
        x = px + (j - shift * eased) * dx
        pts.append((x, _y(val)))

    # Rightmost live tip remains anchored at right edge, easing smoothly to new endpoint
    if eased > 1e-4:
        tip_val = prev[-1] + (target[-1] - prev[-1]) * eased
        pts.append((px + pw, _y(tip_val)))
    return pts


def _rounded_rect(cr: cairo.Context, x: float, y: float, w: float, h: float, r: float) -> None:
    r = min(r, w / 2.0, h / 2.0)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -1.57079632679, 0.0)
    cr.arc(x + w - r, y + h - r, r, 0.0, 1.57079632679)
    cr.arc(x + r, y + h - r, r, 1.57079632679, 3.14159265359)
    cr.arc(x + r, y + r, r, 3.14159265359, 4.71238898038)
    cr.close_path()


def _trace_smooth_points(cr: cairo.Context, pts: Sequence[tuple[float, float]], top: float, bottom: float) -> None:
    if not pts:
        return
    cr.move_to(pts[0][0], pts[0][1])
    if len(pts) == 1:
        return
    if len(pts) == 2:
        cr.line_to(pts[1][0], pts[1][1])
        return
    for i in range(len(pts) - 1):
        p0 = pts[i - 1] if i > 0 else pts[i]
        p1 = pts[i]
        p2 = pts[i + 1]
        p3 = pts[i + 2] if i + 2 < len(pts) else pts[i + 1]

        c1x = p1[0] + (p2[0] - p0[0]) / 6.0
        c1y = max(top, min(bottom, p1[1] + (p2[1] - p0[1]) / 6.0))
        c2x = p2[0] - (p3[0] - p1[0]) / 6.0
        c2y = max(top, min(bottom, p2[1] - (p3[1] - p1[1]) / 6.0))
        cr.curve_to(c1x, c1y, c2x, c2y, p2[0], p2[1])


def _make_chart_layout(
    widget: Gtk.Widget,
    cr: cairo.Context,
    text: str,
    size_px: float,
    tabular: bool = False,
) -> tuple[Pango.Layout, float, float]:
    layout = widget.create_pango_layout(text)
    ctx_desc = widget.get_pango_context().get_font_description()
    desc = ctx_desc.copy() if ctx_desc is not None else Pango.FontDescription()
    desc.set_weight(Pango.Weight.NORMAL)
    desc.set_absolute_size(max(1.0, size_px) * Pango.SCALE)
    layout.set_font_description(desc)
    if tabular:
        attrs = Pango.AttrList()
        attrs.insert(Pango.attr_font_features_new("tnum=1"))
        layout.set_attributes(attrs)
    PangoCairo.update_layout(cr, layout)
    _, logical = layout.get_extents()
    return layout, logical.width / Pango.SCALE, logical.height / Pango.SCALE


def _draw_surface_and_grid(
    widget: Gtk.Widget,
    cr: cairo.Context,
    w: int,
    h: int,
    left_pad: float,
    right_pad: float,
    top_pad: float,
    bottom_pad: float,
    min_val: float,
    max_val: float,
    show_labels: bool,
    unit: str,
    scale: float = 1.0,
    draw_grid: bool = True,
) -> tuple[float, float, float, float]:
    _rounded_rect(cr, 0.5, 0.5, max(1.0, w - 1.0), max(1.0, h - 1.0), 8.0)
    cr.set_source_rgb(*rgb("surface"))
    cr.fill_preserve()
    cr.set_source_rgb(*rgb("border"))
    cr.set_line_width(1.0)
    cr.stroke()

    font_size = 10.0 * scale
    tick_layouts: dict[float, tuple[Pango.Layout, float, float]] = {}
    if show_labels:
        for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
            val = max_val - (max_val - min_val) * frac
            tick_layouts[frac] = _make_chart_layout(
                widget, cr, f"{int(round(val))}{unit}", font_size, tabular=True
            )
        max_lbl_w = max(item[1] for item in tick_layouts.values())
        left_pad = max(left_pad, 8.0 + max_lbl_w + 6.0 * scale)

    plot_x = left_pad
    plot_y = top_pad
    plot_w = max(10.0, w - left_pad - right_pad)
    plot_h = max(10.0, h - top_pad - bottom_pad)

    if not draw_grid and not show_labels:
        return plot_x, plot_y, plot_w, plot_h

    sample_lh = tick_layouts[0.0][2] if show_labels else 0.0
    label_fracs = (0.25, 0.5, 0.75) if (not show_labels or plot_h >= 4.8 * sample_lh) else (0.5,)

    muted_rgb = rgb("text_muted")
    for frac in (0.25, 0.5, 0.75):
        gy = round(plot_y + plot_h * frac) + 0.5
        if draw_grid:
            cr.set_source_rgba(*muted_rgb, 0.14)
            cr.set_line_width(1.0)
            cr.move_to(plot_x, gy)
            cr.line_to(plot_x + plot_w, gy)
            cr.stroke()

        if show_labels and frac in label_fracs:
            layout, _, lh = tick_layouts[frac]
            cr.set_source_rgb(*muted_rgb)
            cr.move_to(8.0, gy - lh / 2.0)
            PangoCairo.show_layout(cr, layout)

    if show_labels:
        cr.set_source_rgb(*muted_rgb)
        max_layout, _, _ = tick_layouts[0.0]
        cr.move_to(8.0, plot_y)
        PangoCairo.show_layout(cr, max_layout)
        min_layout, _, min_lh = tick_layouts[1.0]
        cr.move_to(8.0, plot_y + plot_h - min_lh)
        PangoCairo.show_layout(cr, min_layout)

    return plot_x, plot_y, plot_w, plot_h


def _draw_empty_text(
    widget: Gtk.Widget,
    cr: cairo.Context,
    text: str,
    size: float,
    px: float,
    pw: float,
    y: float,
) -> None:
    """Centre a message in the plot, shrinking it when the plot is narrower than the text."""
    layout, width, height = _make_chart_layout(widget, cr, text, size)
    if width > pw and pw > 1.0:
        layout, width, height = _make_chart_layout(widget, cr, text, size * pw / width)
    cr.set_source_rgb(*rgb("text_muted"))
    cr.move_to(px + (pw - width) / 2.0, y - height / 2.0)
    PangoCairo.show_layout(cr, layout)


class SparklineChart(Gtk.DrawingArea):
    """Smooth anti-aliased single-metric sparkline area chart with VSync frame-clock slide."""

    def __init__(
        self,
        min_val: float = 0.0,
        max_val: float = 100.0,
        warn_threshold: float | None = None,
        crit_threshold: float | None = None,
        unit: str = "",
        height: int = 72,
        show_labels: bool = False,
        base_color: str = "accent",
    ) -> None:
        super().__init__()
        self.min_val = min_val
        self.max_val = max_val
        self.warn_threshold = warn_threshold
        self.crit_threshold = crit_threshold
        self.unit = unit
        self.show_labels = show_labels
        self.base_color = base_color

        self._values: list[float] = []
        self._start_values: list[float] = []
        self._target_values: list[float] = []
        self._slide_shift: int = 0
        self._slide_prev: list[float] = []
        self._eased: float = 1.0
        self._tick_id: int | None = None
        self._anim_start_us: int = 0
        self._empty_text = "Collecting samples..."

        self.set_content_height(height)
        self.set_hexpand(True)
        self.set_draw_func(self._on_draw)
        self.connect("unmap", lambda *_: self.cancel_animation(snap=True))

    def cancel_animation(self, snap: bool = True) -> None:
        """Stop VSync tick callback and optionally snap to target values (0% idle CPU)."""
        if self._tick_id is not None:
            self.remove_tick_callback(self._tick_id)
            self._tick_id = None
        self._slide_shift = 0
        self._slide_prev = []
        self._eased = 1.0
        if snap and self._target_values:
            self._values = list(self._target_values)

    def _on_tick(self, _widget: Gtk.Widget, frame_clock: Any) -> bool:
        if not self.get_mapped() or not motion_allowed(self):
            mapped = self.get_mapped()
            self._tick_id = None
            self.cancel_animation()
            if mapped:
                self.queue_draw()
            return GLib.SOURCE_REMOVE

        now_us = int(frame_clock.get_frame_time())
        if self._anim_start_us <= 0:
            self._anim_start_us = now_us
        elapsed = max(0, now_us - self._anim_start_us)
        progress = min(1.0, elapsed / _CHART_ANIM_US)
        self._eased = ease_out_cubic(progress)

        if self._slide_shift == 0:
            self._values = interpolate_series(self._start_values, self._target_values, self._eased)

        self.queue_draw()
        if progress >= 1.0:
            self._tick_id = None
            self._slide_shift = 0
            self._slide_prev = []
            self._eased = 1.0
            self._values = list(self._target_values)
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def set_series(
        self,
        values: Sequence[float | int | None],
        empty_text: str | None = None,
        warn_threshold: float | None = None,
        crit_threshold: float | None = None,
    ) -> None:
        thr_changed = (
            (warn_threshold is not None and warn_threshold != self.warn_threshold)
            or (crit_threshold is not None and crit_threshold != self.crit_threshold)
        )
        if warn_threshold is not None:
            self.warn_threshold = warn_threshold
        if crit_threshold is not None:
            self.crit_threshold = crit_threshold

        cleaned = [float(v) for v in values if isinstance(v, (int, float))][-60:]
        text_changed = empty_text is not None and empty_text != self._empty_text
        if empty_text is not None:
            self._empty_text = empty_text

        if cleaned == self._target_values and not thr_changed and not text_changed:
            return

        # Snap any in-progress animation cleanly as the starting frame
        prev = list(self._target_values) if self._target_values else list(self._values)
        self.cancel_animation()
        self._target_values = cleaned

        if len(prev) < 2 or len(cleaned) < 2 or not self.get_mapped() or not motion_allowed(self):
            self._values = list(cleaned)
            if self.get_mapped() or len(cleaned) < 2:
                self.queue_draw()
            return

        shift = detect_slide_shift(prev, cleaned)
        if shift > 0:
            self._slide_shift = shift
            self._slide_prev = prev
            self._values = prev
        else:
            self._slide_shift = 0
            self._slide_prev = []
            self._start_values = align_series(prev, cleaned)
            self._values = list(self._start_values)

        self._eased = 0.0
        self._anim_start_us = 0
        self._tick_id = self.add_tick_callback(self._on_tick)

    def _active_color(self) -> tuple[float, float, float]:
        vals = self._target_values if self._target_values else self._values
        if not vals:
            return rgb(self.base_color)
        latest = vals[-1]
        if self.crit_threshold is not None and latest >= self.crit_threshold:
            return rgb("crit")
        if self.warn_threshold is not None and latest >= self.warn_threshold:
            return rgb("warn")
        return rgb(self.base_color)

    def _on_draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, w: int, h: int) -> None:
        scale = text_px(self) / _BASE_TEXT_PX
        active_vals = self._target_values if self._slide_shift > 0 else self._values
        has_data = len(active_vals) >= 2
        left_pad = 8.0 + 34.0 * scale if (self.show_labels and has_data) else 8.0
        right_pad = 8.0
        top_pad = 8.0
        bottom_pad = 8.0

        lo = self.min_val
        hi = self.max_val
        ref_vals = self._target_values if self._slide_shift > 0 else self._values
        if ref_vals:
            vmax = max(ref_vals)
            if self._slide_prev:
                vmax = max(vmax, max(self._slide_prev))
            if vmax > hi:
                hi = vmax * 1.1

        px, py, pw, ph = _draw_surface_and_grid(
            self,
            cr,
            w,
            h,
            left_pad,
            right_pad,
            top_pad,
            bottom_pad,
            lo,
            hi,
            self.show_labels and has_data,
            self.unit,
            scale,
            draw_grid=has_data,
        )

        if not has_data:
            _draw_empty_text(self, cr, self._empty_text, 11.0 * scale, px, pw, py + ph * 0.5)
            return

        for thr, col in ((self.warn_threshold, rgb("warn")), (self.crit_threshold, rgb("crit"))):
            if thr is not None and lo < thr < hi:
                ty = py + ph * (1.0 - (thr - lo) / (hi - lo))
                cr.save()
                cr.set_dash([4.0, 4.0])
                cr.set_source_rgba(*col, 0.25)
                cr.set_line_width(1.0)
                cr.move_to(px, ty)
                cr.line_to(px + pw, ty)
                cr.stroke()
                cr.restore()

        if self._slide_shift > 0 and self._slide_prev:
            pts = compute_slide_points(
                self._slide_prev, self._target_values, self._slide_shift, self._eased,
                px, py, pw, ph, lo, hi,
            )
        else:
            span = max(1e-6, hi - lo)
            n = len(active_vals)
            pts = []
            for idx, val in enumerate(active_vals):
                norm = max(0.0, min(1.0, (val - lo) / span))
                x = px + (idx / max(1, n - 1)) * pw
                y = py + ph * (1.0 - norm)
                pts.append((x, y))

        color = self._active_color()

        cr.save()
        cr.rectangle(px, py - 6.0, pw + 2.0, ph + 12.0)
        cr.clip()

        _trace_smooth_points(cr, pts, py, py + ph)
        cr.line_to(pts[-1][0], py + ph)
        cr.line_to(pts[0][0], py + ph)
        cr.close_path()
        grad = cairo.LinearGradient(0.0, py, 0.0, py + ph)
        grad.add_color_stop_rgba(0.0, *color, 0.24)
        grad.add_color_stop_rgba(1.0, *color, 0.02)
        cr.set_source(grad)
        cr.fill()

        _trace_smooth_points(cr, pts, py, py + ph)
        stroke_series_style(cr, color, dashed=False)
        cr.stroke()
        cr.restore()

        lx, ly = pts[-1]
        cr.set_source_rgba(*color, 0.28)
        cr.arc(lx, ly, 5.5, 0.0, 6.28318530718)
        cr.fill()
        cr.set_source_rgb(*rgb("text"))
        cr.arc(lx, ly, 2.5, 0.0, 6.28318530718)
        cr.fill()


class MultiSeriesChart(Gtk.DrawingArea):
    """Multi-line real-time Cairo history chart with VSync frame-clock slide."""

    def __init__(
        self,
        height: int = 190,
        unit: str = "%",
        min_val: float = 0.0,
        max_val: float = 100.0,
    ) -> None:
        super().__init__()
        self.unit = unit
        self.min_val = min_val
        self.max_val = max_val
        self._series: list[ChartSeries] = []
        self._target_series: list[ChartSeries] = []
        self._start_values: list[list[float]] = []
        self._slide_info: list[tuple[int, list[float]]] = []
        self._eased: float = 1.0
        self._tick_id: int | None = None
        self._anim_start_us: int = 0
        self._empty_text = "Waiting for daemon telemetry history..."

        self.set_content_height(height)
        self.set_hexpand(True)
        self.set_draw_func(self._on_draw)
        self.connect("unmap", lambda *_: self.cancel_animation(snap=True))

    def cancel_animation(self, snap: bool = True) -> None:
        if self._tick_id is not None:
            self.remove_tick_callback(self._tick_id)
            self._tick_id = None
        self._slide_info = []
        self._eased = 1.0
        if snap and self._target_series:
            self._series = [
                ChartSeries(
                    label=s.label,
                    values=list(s.values),
                    color=s.color,
                    unit=s.unit,
                    min_val=s.min_val,
                    max_val=s.max_val,
                    fill=s.fill,
                    dashed=s.dashed,
                )
                for s in self._target_series
            ]

    def _on_tick(self, _widget: Gtk.Widget, frame_clock: Any) -> bool:
        if not self.get_mapped() or not motion_allowed(self):
            mapped = self.get_mapped()
            self._tick_id = None
            self.cancel_animation()
            if mapped:
                self.queue_draw()
            return GLib.SOURCE_REMOVE

        now_us = int(frame_clock.get_frame_time())
        if self._anim_start_us <= 0:
            self._anim_start_us = now_us
        elapsed = max(0, now_us - self._anim_start_us)
        progress = min(1.0, elapsed / _CHART_ANIM_US)
        self._eased = ease_out_cubic(progress)

        updated: list[ChartSeries] = []
        for idx, tgt in enumerate(self._target_series):
            shift = self._slide_info[idx][0] if idx < len(self._slide_info) else 0
            if shift > 0:
                vals = tgt.values
            else:
                st = self._start_values[idx] if idx < len(self._start_values) else tgt.values
                vals = interpolate_series(st, tgt.values, self._eased) if len(st) == len(tgt.values) else list(tgt.values)
            updated.append(
                ChartSeries(
                    label=tgt.label,
                    values=vals,
                    color=tgt.color,
                    unit=tgt.unit,
                    min_val=tgt.min_val,
                    max_val=tgt.max_val,
                    fill=tgt.fill,
                    dashed=tgt.dashed,
                )
            )
        self._series = updated
        self.queue_draw()
        if progress >= 1.0:
            self._tick_id = None
            self.cancel_animation()
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def set_series_list(self, series_list: list[ChartSeries], empty_text: str | None = None) -> None:
        normalized = [
            ChartSeries(
                label=s.label,
                values=[float(v) for v in s.values[-60:]],
                color=s.color,
                unit=s.unit,
                min_val=s.min_val,
                max_val=s.max_val,
                fill=s.fill,
                dashed=s.dashed,
            )
            for s in series_list
        ]
        text_changed = empty_text is not None and empty_text != self._empty_text
        if empty_text is not None:
            self._empty_text = empty_text

        same = (
            len(normalized) == len(self._target_series)
            and all(
                a.label == b.label and a.values == b.values and a.color == b.color and a.dashed == b.dashed
                for a, b in zip(normalized, self._target_series)
            )
        )
        if same and not text_changed:
            return

        prev_by_label = {s.label: list(s.values) for s in (self._target_series or self._series) if len(s.values) >= 2}
        self.cancel_animation()
        self._target_series = normalized

        any_animatable = any(len(s.values) >= 2 and s.label in prev_by_label for s in normalized)
        if not any_animatable or not self.get_mapped() or not motion_allowed(self):
            self._series = [
                ChartSeries(s.label, list(s.values), s.color, s.unit, s.min_val, s.max_val, s.fill, s.dashed)
                for s in normalized
            ]
            if self.get_mapped() or not any_animatable:
                self.queue_draw()
            return

        self._start_values = []
        self._slide_info = []
        for s in normalized:
            prev_vals = prev_by_label.get(s.label, [])
            if prev_vals and len(s.values) >= 2:
                shift = detect_slide_shift(prev_vals, s.values)
                if shift > 0:
                    self._slide_info.append((shift, prev_vals))
                    self._start_values.append(list(s.values))
                else:
                    self._slide_info.append((0, []))
                    self._start_values.append(align_series(prev_vals, s.values))
            else:
                self._slide_info.append((0, []))
                self._start_values.append(list(s.values))

        self._eased = 0.0
        self._anim_start_us = 0
        self._tick_id = self.add_tick_callback(self._on_tick)

    def axis_range(self) -> tuple[float, float]:
        """Return (min_val, max_val) used to label the Y-axis for the current series."""
        drawable = [s for s in (self._target_series or self._series) if len(s.values) >= 2]
        if not drawable:
            return self.min_val, self.max_val
        lo = min(s.min_val for s in drawable)
        hi = max(s.max_val for s in drawable)
        if hi <= lo:
            hi = lo + 1.0
        return lo, hi

    def _on_draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, w: int, h: int) -> None:
        scale = text_px(self) / _BASE_TEXT_PX
        drawable = [(idx, s) for idx, s in enumerate(self._series) if len(s.values) >= 2]
        if not drawable:
            px, py, pw, ph = _draw_surface_and_grid(
                self,
                cr,
                w,
                h,
                left_pad=8.0,
                right_pad=8.0,
                top_pad=12.0,
                bottom_pad=12.0,
                min_val=self.min_val,
                max_val=self.max_val,
                show_labels=False,
                unit=self.unit,
                scale=scale,
                draw_grid=False,
            )
            _draw_empty_text(self, cr, self._empty_text, 12.0 * scale, px, pw, py + ph * 0.5)
            return

        axis_lo, axis_hi = self.axis_range()
        px, py, pw, ph = _draw_surface_and_grid(
            self,
            cr,
            w,
            h,
            left_pad=8.0 + 36.0 * scale,
            right_pad=12.0,
            top_pad=12.0,
            bottom_pad=12.0,
            min_val=axis_lo,
            max_val=axis_hi,
            show_labels=True,
            unit=self.unit,
            scale=scale,
            draw_grid=True,
        )

        for idx, series in drawable:
            vals = series.values[-60:]
            shift, prev_vals = self._slide_info[idx] if idx < len(self._slide_info) else (0, [])
            if shift > 0 and prev_vals:
                pts = compute_slide_points(
                    prev_vals, vals, shift, self._eased,
                    px, py, pw, ph, series.min_val, series.max_val,
                )
            else:
                span = max(1e-6, series.max_val - series.min_val)
                n = len(vals)
                pts = []
                for p_i, val in enumerate(vals):
                    norm = max(0.0, min(1.0, (val - series.min_val) / span))
                    x = px + (p_i / max(1, n - 1)) * pw
                    y = py + ph * (1.0 - norm)
                    pts.append((x, y))

            series_rgb = rgb(series.color)
            cr.save()
            cr.rectangle(px, py - 6.0, pw + 2.0, ph + 12.0)
            cr.clip()

            if series.fill:
                _trace_smooth_points(cr, pts, py, py + ph)
                cr.line_to(pts[-1][0], py + ph)
                cr.line_to(pts[0][0], py + ph)
                cr.close_path()
                grad = cairo.LinearGradient(0.0, py, 0.0, py + ph)
                grad.add_color_stop_rgba(0.0, *series_rgb, 0.24)
                grad.add_color_stop_rgba(1.0, *series_rgb, 0.01)
                cr.set_source(grad)
                cr.fill()

            _trace_smooth_points(cr, pts, py, py + ph)
            stroke_series_style(cr, series_rgb, dashed=series.dashed)
            cr.stroke()
            cr.restore()

            lx, ly = pts[-1]
            cr.set_source_rgb(*series_rgb)
            cr.arc(lx, ly, 3.0, 0.0, 6.28318530718)
            cr.fill()
