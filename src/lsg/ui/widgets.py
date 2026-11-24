"""Reusable GTK4 helper widgets and formatters for Crimson Nocturne UI."""
from __future__ import annotations

from datetime import datetime
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("GLib", "2.0")
from gi.repository import GLib, Gtk, Pango

from lsg.ui.charts import ease_out_cubic


def clear_box(box: Gtk.Box) -> None:
    while (child := box.get_first_child()) is not None:
        box.remove(child)


def status_slug(status: str) -> str:
    low = (status or "UNAVAILABLE").strip().lower()
    if low in ("ok", "info", "normal"):
        return "ok"
    if low in ("warn", "warning", "stale"):
        return "warn"
    if low in ("crit", "critical", "error"):
        return "crit"
    if low == "suspended":
        return "suspended"
    if low == "crimson":
        return "crimson"
    return "unavailable"


def _swap_prefixed_class(widget: Gtk.Widget, prefix: str, new_suffix: str) -> None:
    for suf in ("ok", "warn", "crit", "suspended", "unavailable", "crimson"):
        widget.remove_css_class(f"{prefix}{suf}")
    widget.add_css_class(f"{prefix}{new_suffix}")


def make_card(elevated: bool = False, spacing: int = 8) -> Gtk.Box:
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=spacing)
    box.add_css_class("lsg-card-elevated" if elevated else "lsg-card")
    return box


def make_section_label(text: str) -> Gtk.Label:
    lbl = Gtk.Label(label=text.upper())
    lbl.add_css_class("lsg-section")
    lbl.set_xalign(0.0)
    return lbl


def make_status_pill(text: str = "—", status: str = "UNAVAILABLE") -> Gtk.Label:
    lbl = Gtk.Label(label=text)
    lbl.add_css_class("lsg-pill")
    lbl.set_valign(Gtk.Align.CENTER)
    update_status_pill(lbl, text, status)
    return lbl


def update_status_pill(pill: Gtk.Label, text: str, status: str) -> None:
    pill.set_text(text)
    _swap_prefixed_class(pill, "lsg-pill-", status_slug(status))


def make_dot(status: str = "UNAVAILABLE") -> Gtk.Box:
    dot = Gtk.Box()
    dot.add_css_class("lsg-dot")
    dot.set_valign(Gtk.Align.CENTER)
    dot.set_halign(Gtk.Align.CENTER)
    update_dot(dot, status)
    return dot


def update_dot(dot: Gtk.Box, status: str) -> None:
    _swap_prefixed_class(dot, "lsg-dot-", status_slug(status))


class AnimatedProgressBar(Gtk.ProgressBar):
    """ProgressBar with ~200ms cubic ease-out transitions that sleeps at 0% CPU between ticks."""

    def __init__(self, status: str = "crimson") -> None:
        super().__init__()
        self.add_css_class("lsg-bar")
        self.set_hexpand(True)
        self.set_valign(Gtk.Align.CENTER)
        self._start_frac = 0.0
        self._target_frac = 0.0
        self._anim_id: int | None = None
        self._anim_start_us = 0
        self._duration_us = 200_000
        self.connect("unmap", lambda *_: self.cancel_animation())
        self.connect("destroy", lambda *_: self.cancel_animation())
        self.set_animated(0.0, status)

    def cancel_animation(self) -> None:
        if self._anim_id is not None:
            GLib.source_remove(self._anim_id)
            self._anim_id = None
        self.set_fraction(self._target_frac)

    def _step(self) -> bool:
        if not self.get_mapped():
            self._anim_id = None
            self.set_fraction(self._target_frac)
            return False
        elapsed = GLib.get_monotonic_time() - self._anim_start_us
        progress = min(1.0, max(0.0, elapsed / self._duration_us))
        eased = ease_out_cubic(progress)
        val = self._start_frac + (self._target_frac - self._start_frac) * eased
        self.set_fraction(val)
        if progress >= 1.0:
            self.set_fraction(self._target_frac)
            self._anim_id = None
            return False
        return True

    def set_animated(self, fraction: float, status: str) -> None:
        clamped = max(0.0, min(1.0, fraction))
        for suf in ("ok", "warn", "crit"):
            self.remove_css_class(f"lsg-bar-{suf}")
        slug = status_slug(status)
        if slug in ("ok", "warn", "crit"):
            self.add_css_class(f"lsg-bar-{slug}")

        cur = self.get_fraction()
        self._target_frac = clamped
        if abs(clamped - cur) < 1e-4 or not self.get_mapped():
            self.cancel_animation()
            return

        self.cancel_animation()
        self._start_frac = cur
        self._anim_start_us = GLib.get_monotonic_time()
        self._anim_id = GLib.timeout_add(16, self._step)


def make_progress_bar(status: str = "crimson") -> AnimatedProgressBar:
    return AnimatedProgressBar(status=status)


def update_progress_bar(bar: Gtk.ProgressBar, fraction: float, status: str) -> None:
    if isinstance(bar, AnimatedProgressBar):
        bar.set_animated(fraction, status)
        return
    bar.set_fraction(max(0.0, min(1.0, fraction)))
    for suf in ("ok", "warn", "crit"):
        bar.remove_css_class(f"lsg-bar-{suf}")
    slug = status_slug(status)
    if slug in ("ok", "warn", "crit"):
        bar.add_css_class(f"lsg-bar-{slug}")


class LegendItem(Gtk.Box):
    """Compact chart legend badge with colored dot, label, and live mono value."""

    def __init__(self, label: str, dot_hex_class: str) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.add_css_class("lsg-pill")
        self.dot = Gtk.Box()
        self.dot.add_css_class("lsg-dot")
        self.dot.add_css_class(dot_hex_class)
        self.dot.set_valign(Gtk.Align.CENTER)

        self.name_lbl = Gtk.Label(label=label)
        self.name_lbl.add_css_class("lsg-muted")

        self.val_lbl = Gtk.Label(label="—")
        self.val_lbl.add_css_class("lsg-mono")

        self.append(self.dot)
        self.append(self.name_lbl)
        self.append(self.val_lbl)

    def set_value(self, text: str) -> None:
        self.val_lbl.set_text(text)


class TelemetryRow(Gtk.Box):
    """Persistent 2-column key-value telemetry row updated in place."""

    def __init__(self, label: str) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.dot = make_dot("UNAVAILABLE")
        self.key_lbl = Gtk.Label(label=label)
        self.key_lbl.add_css_class("lsg-muted")
        self.key_lbl.set_xalign(0.0)
        self.key_lbl.set_hexpand(True)
        self.key_lbl.set_ellipsize(Pango.EllipsizeMode.END)

        self.val_lbl = Gtk.Label(label="—")
        self.val_lbl.add_css_class("lsg-mono")
        self.val_lbl.set_xalign(1.0)

        self.append(self.dot)
        self.append(self.key_lbl)
        self.append(self.val_lbl)

    def update(self, value_text: str, status: str) -> None:
        self.val_lbl.set_text(value_text)
        update_dot(self.dot, status)


def format_reading(readings: dict[str, Any], key: str, fallback: str = "—") -> tuple[str, str]:
    r = readings.get(key)
    if not r:
        return fallback, "UNAVAILABLE"
    st = str(r.get("status", "UNAVAILABLE"))
    if st == "SUSPENDED":
        return "Sleeping", "SUSPENDED"
    if st != "OK" or r.get("value") is None:
        return st.title(), st
    unit = r.get("unit", "")
    return f"{r['value']}{unit}", "OK"


def reading_num(readings: dict[str, Any], key: str) -> float | None:
    r = readings.get(key)
    if not r or r.get("status") != "OK":
        return None
    val = r.get("value")
    return float(val) if isinstance(val, (int, float)) else None


def metric_status(value: float | None, raw_status: str, warn: float | None = None, crit: float | None = None) -> str:
    if raw_status != "OK" or value is None:
        return raw_status
    if crit is not None and value >= crit:
        return "CRIT"
    if warn is not None and value >= warn:
        return "WARN"
    return "OK"


def format_local_time(ts: str) -> str:
    if not ts:
        return "—"
    try:
        dt = datetime.fromisoformat(ts)
        return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return str(ts)[:19]


def format_uptime(sec: Any) -> str:
    if not isinstance(sec, (int, float)) or sec < 0:
        return "—"
    total = int(sec)
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    mins, _ = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h {mins}m"
    if hours > 0:
        return f"{hours}h {mins}m"
    return f"{mins}m"
