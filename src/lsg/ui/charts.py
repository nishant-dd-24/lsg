"""Cairo real-time sparkline and multi-series chart widgets for LSG GTK4 UI."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("GLib", "2.0")
from gi.repository import GLib, Gtk

# Crimson Nocturne palette (normalized RGB tuples)
RGB_BG = (0x12 / 255.0, 0x14 / 255.0, 0x1A / 255.0)
RGB_BORDER = (0x25 / 255.0, 0x28 / 255.0, 0x34 / 255.0)
RGB_MUTED = (0x8B / 255.0, 0x92 / 255.0, 0xA3 / 255.0)
RGB_TEXT = (0xEC / 255.0, 0xEE / 255.0, 0xF2 / 255.0)
RGB_CRIMSON = (0x8C / 255.0, 0x24 / 255.0, 0x34 / 255.0)
RGB_OK = (0x6E / 255.0, 0xC8 / 255.0, 0x9B / 255.0)
RGB_WARN = (0xE0 / 255.0, 0xA4 / 255.0, 0x58 / 255.0)
RGB_CRIT = (0xE0 / 255.0, 0x4F / 255.0, 0x5F / 255.0)
RGB_STEEL = (0x6E / 255.0, 0xA8 / 255.0, 0xE0 / 255.0)

_ANIM_DURATION_US = 200_000  # 200 ms eased update transition


@dataclass
class ChartSeries:
    label: str
    values: list[float]
    color: tuple[float, float, float]
    unit: str = ""
    min_val: float = 0.0
    max_val: float = 100.0
    fill: bool = False


def ease_out_cubic(t: float) -> float:
    clamped = max(0.0, min(1.0, t))
    return 1.0 - (1.0 - clamped) ** 3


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


def _draw_surface_and_grid(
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
) -> tuple[float, float, float, float]:
    _rounded_rect(cr, 0.5, 0.5, max(1.0, w - 1.0), max(1.0, h - 1.0), 8.0)
    cr.set_source_rgb(*RGB_BG)
    cr.fill_preserve()
    cr.set_source_rgb(*RGB_BORDER)
    cr.set_line_width(1.0)
    cr.stroke()

    plot_x = left_pad
    plot_y = top_pad
    plot_w = max(10.0, w - left_pad - right_pad)
    plot_h = max(10.0, h - top_pad - bottom_pad)

    cr.select_font_face("JetBrainsMono Nerd Font", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
    cr.set_font_size(10.0)

    for frac in (0.25, 0.5, 0.75):
        gy = round(plot_y + plot_h * frac) + 0.5
        cr.set_source_rgba(*RGB_MUTED, 0.14)
        cr.set_line_width(1.0)
        cr.move_to(plot_x, gy)
        cr.line_to(plot_x + plot_w, gy)
        cr.stroke()

        if show_labels:
            val = max_val - (max_val - min_val) * frac
            txt = f"{int(round(val))}{unit}"
            cr.set_source_rgba(*RGB_MUTED, 0.65)
            cr.move_to(8.0, gy + 3.5)
            cr.show_text(txt)

    if show_labels:
        cr.set_source_rgba(*RGB_MUTED, 0.65)
        cr.move_to(8.0, plot_y + 9.0)
        cr.show_text(f"{int(round(max_val))}{unit}")
        cr.move_to(8.0, plot_y + plot_h)
        cr.show_text(f"{int(round(min_val))}{unit}")

    return plot_x, plot_y, plot_w, plot_h


class SparklineChart(Gtk.DrawingArea):
    """Smooth anti-aliased single-metric sparkline area chart with ~200ms tick easing."""

    def __init__(
        self,
        min_val: float = 0.0,
        max_val: float = 100.0,
        warn_threshold: float | None = None,
        crit_threshold: float | None = None,
        unit: str = "",
        height: int = 72,
        show_labels: bool = False,
        base_color: tuple[float, float, float] = RGB_CRIMSON,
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
        self._anim_id: int | None = None
        self._anim_start_us: int = 0
        self._empty_text = "Collecting samples..."

        self.set_content_height(height)
        self.set_hexpand(True)
        self.set_draw_func(self._on_draw)
        self.connect("unmap", lambda *_: self.cancel_animation())
        self.connect("destroy", lambda *_: self.cancel_animation())

    def cancel_animation(self) -> None:
        """Stop active animation timer and snap to target values (0% idle CPU)."""
        if self._anim_id is not None:
            GLib.source_remove(self._anim_id)
            self._anim_id = None
        if self._target_values:
            self._values = list(self._target_values)

    def _step_animation(self) -> bool:
        if not self.get_mapped():
            self._anim_id = None
            self._values = list(self._target_values)
            return False
        elapsed = GLib.get_monotonic_time() - self._anim_start_us
        progress = min(1.0, max(0.0, elapsed / _ANIM_DURATION_US))
        eased = ease_out_cubic(progress)
        self._values = interpolate_series(self._start_values, self._target_values, eased)
        self.queue_draw()
        if progress >= 1.0:
            self._values = list(self._target_values)
            self._anim_id = None
            return False
        return True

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

        prev = list(self._values)
        self._target_values = cleaned

        if len(prev) < 2 or len(cleaned) < 2 or not self.get_mapped():
            self.cancel_animation()
            self._values = list(cleaned)
            if self.get_mapped() or len(cleaned) < 2:
                self.queue_draw()
            return

        self.cancel_animation()
        self._start_values = align_series(prev, cleaned)
        self._anim_start_us = GLib.get_monotonic_time()
        self._anim_id = GLib.timeout_add(16, self._step_animation)

    def _active_color(self) -> tuple[float, float, float]:
        if not self._values:
            return self.base_color
        latest = self._values[-1]
        if self.crit_threshold is not None and latest >= self.crit_threshold:
            return RGB_CRIT
        if self.warn_threshold is not None and latest >= self.warn_threshold:
            return RGB_WARN
        return self.base_color

    def _on_draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, w: int, h: int) -> None:
        left_pad = 42.0 if self.show_labels else 8.0
        right_pad = 8.0
        top_pad = 8.0
        bottom_pad = 8.0

        lo = self.min_val
        hi = self.max_val
        if self._values:
            vmax = max(self._values)
            if vmax > hi:
                hi = vmax * 1.1

        px, py, pw, ph = _draw_surface_and_grid(
            cr, w, h, left_pad, right_pad, top_pad, bottom_pad, lo, hi, self.show_labels, self.unit
        )

        # Optional threshold guide line
        for thr, col in ((self.warn_threshold, RGB_WARN), (self.crit_threshold, RGB_CRIT)):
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

        if len(self._values) < 2:
            mid_y = round(py + ph * 0.65) + 0.5
            cr.set_source_rgba(*RGB_MUTED, 0.25)
            cr.set_line_width(1.2)
            cr.move_to(px, mid_y)
            cr.line_to(px + pw, mid_y)
            cr.stroke()

            cr.select_font_face("Inter", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
            cr.set_font_size(11.0)
            ext = cr.text_extents(self._empty_text)
            cr.set_source_rgba(*RGB_MUTED, 0.85)
            cr.move_to(px + max(0.0, (pw - ext.width) / 2.0), py + ph * 0.45)
            cr.show_text(self._empty_text)
            return

        span = max(1e-6, hi - lo)
        n = len(self._values)
        pts: list[tuple[float, float]] = []
        for idx, val in enumerate(self._values):
            norm = max(0.0, min(1.0, (val - lo) / span))
            x = px + (idx / max(1, n - 1)) * pw
            y = py + ph * (1.0 - norm)
            pts.append((x, y))

        color = self._active_color()

        cr.save()
        _trace_smooth_points(cr, pts, py, py + ph)
        cr.line_to(pts[-1][0], py + ph)
        cr.line_to(pts[0][0], py + ph)
        cr.close_path()
        grad = cairo.LinearGradient(0.0, py, 0.0, py + ph)
        grad.add_color_stop_rgba(0.0, *color, 0.34)
        grad.add_color_stop_rgba(1.0, *color, 0.02)
        cr.set_source(grad)
        cr.fill()
        cr.restore()

        _trace_smooth_points(cr, pts, py, py + ph)
        cr.set_source_rgb(*color)
        cr.set_line_width(2.0)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.stroke()

        lx, ly = pts[-1]
        cr.set_source_rgba(*color, 0.28)
        cr.arc(lx, ly, 5.5, 0.0, 6.28318530718)
        cr.fill()
        cr.set_source_rgb(*RGB_TEXT)
        cr.arc(lx, ly, 2.5, 0.0, 6.28318530718)
        cr.fill()


class MultiSeriesChart(Gtk.DrawingArea):
    """Multi-line real-time Cairo history chart with ~200ms eased tick updates."""

    def __init__(self, height: int = 190, unit: str = "%") -> None:
        super().__init__()
        self.unit = unit
        self._series: list[ChartSeries] = []
        self._target_series: list[ChartSeries] = []
        self._start_values: list[list[float]] = []
        self._anim_id: int | None = None
        self._anim_start_us: int = 0
        self._empty_text = "Waiting for daemon telemetry history..."

        self.set_content_height(height)
        self.set_hexpand(True)
        self.set_draw_func(self._on_draw)
        self.connect("unmap", lambda *_: self.cancel_animation())
        self.connect("destroy", lambda *_: self.cancel_animation())

    def cancel_animation(self) -> None:
        if self._anim_id is not None:
            GLib.source_remove(self._anim_id)
            self._anim_id = None
        if self._target_series:
            self._series = [
                ChartSeries(
                    label=s.label,
                    values=list(s.values),
                    color=s.color,
                    unit=s.unit,
                    min_val=s.min_val,
                    max_val=s.max_val,
                    fill=s.fill,
                )
                for s in self._target_series
            ]

    def _step_animation(self) -> bool:
        if not self.get_mapped():
            self._anim_id = None
            self.cancel_animation()
            return False
        elapsed = GLib.get_monotonic_time() - self._anim_start_us
        progress = min(1.0, max(0.0, elapsed / _ANIM_DURATION_US))
        eased = ease_out_cubic(progress)

        updated: list[ChartSeries] = []
        for idx, tgt in enumerate(self._target_series):
            st = self._start_values[idx] if idx < len(self._start_values) else tgt.values
            vals = interpolate_series(st, tgt.values, eased) if len(st) == len(tgt.values) else list(tgt.values)
            updated.append(
                ChartSeries(
                    label=tgt.label,
                    values=vals,
                    color=tgt.color,
                    unit=tgt.unit,
                    min_val=tgt.min_val,
                    max_val=tgt.max_val,
                    fill=tgt.fill,
                )
            )
        self._series = updated
        self.queue_draw()
        if progress >= 1.0:
            self.cancel_animation()
            return False
        return True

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
            )
            for s in series_list
        ]
        text_changed = empty_text is not None and empty_text != self._empty_text
        if empty_text is not None:
            self._empty_text = empty_text

        same = (
            len(normalized) == len(self._target_series)
            and all(
                a.label == b.label and a.values == b.values and a.color == b.color
                for a, b in zip(normalized, self._target_series)
            )
        )
        if same and not text_changed:
            return

        prev_by_label = {s.label: s.values for s in self._series if len(s.values) >= 2}
        self._target_series = normalized

        any_animatable = any(len(s.values) >= 2 and s.label in prev_by_label for s in normalized)
        if not any_animatable or not self.get_mapped():
            self.cancel_animation()
            self._series = [
                ChartSeries(s.label, list(s.values), s.color, s.unit, s.min_val, s.max_val, s.fill)
                for s in normalized
            ]
            if self.get_mapped() or not any_animatable:
                self.queue_draw()
            return

        self.cancel_animation()
        self._start_values = [
            align_series(prev_by_label[s.label], s.values) if (s.label in prev_by_label and len(s.values) >= 2) else list(s.values)
            for s in normalized
        ]
        self._anim_start_us = GLib.get_monotonic_time()
        self._anim_id = GLib.timeout_add(16, self._step_animation)

    def _on_draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, w: int, h: int) -> None:
        px, py, pw, ph = _draw_surface_and_grid(
            cr, w, h, left_pad=44.0, right_pad=12.0, top_pad=12.0, bottom_pad=12.0,
            min_val=0.0, max_val=100.0, show_labels=True, unit=self.unit,
        )

        drawable = [s for s in self._series if len(s.values) >= 2]
        if not drawable:
            cr.select_font_face("Inter", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
            cr.set_font_size(12.0)
            ext = cr.text_extents(self._empty_text)
            cr.set_source_rgba(*RGB_MUTED, 0.85)
            cr.move_to(px + max(0.0, (pw - ext.width) / 2.0), py + ph * 0.52)
            cr.show_text(self._empty_text)
            return

        for series in drawable:
            vals = series.values[-60:]
            span = max(1e-6, series.max_val - series.min_val)
            n = len(vals)
            pts: list[tuple[float, float]] = []
            for idx, val in enumerate(vals):
                norm = max(0.0, min(1.0, (val - series.min_val) / span))
                x = px + (idx / max(1, n - 1)) * pw
                y = py + ph * (1.0 - norm)
                pts.append((x, y))

            if series.fill:
                cr.save()
                _trace_smooth_points(cr, pts, py, py + ph)
                cr.line_to(pts[-1][0], py + ph)
                cr.line_to(pts[0][0], py + ph)
                cr.close_path()
                grad = cairo.LinearGradient(0.0, py, 0.0, py + ph)
                grad.add_color_stop_rgba(0.0, *series.color, 0.24)
                grad.add_color_stop_rgba(1.0, *series.color, 0.01)
                cr.set_source(grad)
                cr.fill()
                cr.restore()

            _trace_smooth_points(cr, pts, py, py + ph)
            cr.set_source_rgb(*series.color)
            cr.set_line_width(2.0)
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.set_line_join(cairo.LINE_JOIN_ROUND)
            cr.stroke()

            lx, ly = pts[-1]
            cr.set_source_rgb(*series.color)
            cr.arc(lx, ly, 3.0, 0.0, 6.28318530718)
            cr.fill()
