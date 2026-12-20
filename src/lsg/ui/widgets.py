"""Reusable GTK4 helper widgets and formatters for Crimson Nocturne UI."""
from __future__ import annotations

from datetime import datetime
import re
from typing import Any, Callable, NamedTuple, Sequence

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("GLib", "2.0")
gi.require_version("Graphene", "1.0")
from gi.repository import Gdk, Gio, GLib, Graphene, Gtk, Pango

from lsg.ui.charts import ease_out_cubic, stroke_series_style
from lsg.ui.layouts import WrapRow, apply_wrap_layout, motion_allowed
from lsg.ui.palette import rgb


def copy_to_clipboard(widget: Gtk.Widget | None, text: str) -> bool:
    """Copy non-empty text to the widget's or display's clipboard."""
    if not text:
        return False
    clipboard: Gdk.Clipboard | None = widget.get_clipboard() if widget is not None else None
    if clipboard is None:
        display = Gdk.Display.get_default()
        if display is not None:
            clipboard = display.get_clipboard()
    if clipboard is None:
        return False
    clipboard.set(text)
    return True


class ProcessContextMenu:
    """Shared PopoverMenu for process rows that keeps its opened target across row refreshes."""

    def __init__(
        self,
        host: Gtk.Widget,
        *,
        show_inspect: bool = False,
        on_inspect: Callable[[int], None] | None = None,
        on_toast: Callable[[str], None] | None = None,
    ) -> None:
        self._host = host
        self._show_inspect = show_inspect
        self._on_inspect = on_inspect
        self._on_toast = on_toast
        self._target: dict[str, Any] | None = None

        self._menu = Gio.Menu()
        self._popover = Gtk.PopoverMenu.new_from_model(self._menu)
        self._popover.set_parent(host)
        self._popover.set_has_arrow(False)
        self._popover.set_halign(Gtk.Align.START)

        self._actions = Gio.SimpleActionGroup()
        self._act_copy_pid = Gio.SimpleAction.new("copy-pid", None)
        self._act_copy_pid.connect("activate", self._handle_copy_pid)
        self._actions.add_action(self._act_copy_pid)

        self._act_copy_cmd = Gio.SimpleAction.new("copy-command", None)
        self._act_copy_cmd.connect("activate", self._handle_copy_command)
        self._actions.add_action(self._act_copy_cmd)

        self._act_inspect: Gio.SimpleAction | None = None
        if self._show_inspect:
            self._act_inspect = Gio.SimpleAction.new("show-in-inspector", None)
            self._act_inspect.connect("activate", self._handle_inspect)
            self._actions.add_action(self._act_inspect)

        self._popover.insert_action_group("proc", self._actions)

    @property
    def popover(self) -> Gtk.PopoverMenu:
        return self._popover

    @property
    def target(self) -> dict[str, Any] | None:
        return dict(self._target) if self._target is not None else None

    def cleanup(self) -> None:
        if self._popover.get_parent() is not None:
            self._popover.popdown()
            self._popover.unparent()

    def attach(self, widget: Gtk.Widget, get_target: Callable[[], tuple[int, str, str]]) -> None:
        click = Gtk.GestureClick()
        click.set_button(3)
        click.connect("pressed", self._on_right_click, widget, get_target)
        widget.add_controller(click)

        sc_ctrl = Gtk.ShortcutController()
        sc_ctrl.set_scope(Gtk.ShortcutScope.LOCAL)
        sc_ctrl.add_shortcut(
            Gtk.Shortcut.new(
                Gtk.ShortcutTrigger.parse_string("Menu|<Shift>F10"),
                Gtk.CallbackAction.new(self._on_keyboard_popup, widget, get_target),
            )
        )
        widget.add_controller(sc_ctrl)

    def _on_right_click(
        self,
        gesture: Gtk.GestureClick,
        _n_press: int,
        x: float,
        y: float,
        widget: Gtk.Widget,
        get_target: Callable[[], tuple[int, str, str]],
    ) -> None:
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        pid, name, cmdline = get_target()
        self.open_for(widget, pid, name, cmdline, x=x, y=y)

    def _on_keyboard_popup(
        self,
        _widget: Gtk.Widget,
        _args: Any,
        row_widget: Gtk.Widget,
        get_target: Callable[[], tuple[int, str, str]],
    ) -> bool:
        pid, name, cmdline = get_target()
        self.open_for(row_widget, pid, name, cmdline)
        return True

    def open_for(
        self,
        widget: Gtk.Widget,
        pid: int,
        name: str = "",
        cmdline: str = "",
        *,
        x: float | None = None,
        y: float | None = None,
    ) -> None:
        clean_name = str(name or "").strip()
        clean_cmd = str(cmdline or "").strip()
        self._target = {
            "pid": int(pid),
            "name": clean_name,
            "cmdline": clean_cmd,
        }
        self._rebuild_menu(clean_name, clean_cmd)
        rect = self._pointing_rect(widget, x, y)
        if rect is not None:
            self._popover.set_pointing_to(rect)
        self._popover.popup()

    def _rebuild_menu(self, name: str, cmdline: str) -> None:
        self._menu.remove_all()
        self._menu.append("Copy PID", "proc.copy-pid")
        has_cmd = bool(cmdline)
        copy_label = "Copy command line" if has_cmd else "Copy name"
        self._act_copy_cmd.set_enabled(bool(cmdline or name))
        self._menu.append(copy_label, "proc.copy-command")
        if self._show_inspect and self._act_inspect is not None:
            self._act_inspect.set_enabled(self._on_inspect is not None)
            self._menu.append("Show in Inspector", "proc.show-in-inspector")

    def _pointing_rect(
        self,
        widget: Gtk.Widget,
        x: float | None,
        y: float | None,
    ) -> Gdk.Rectangle | None:
        rect = Gdk.Rectangle()
        w = max(1, widget.get_width())
        h = max(1, widget.get_height())
        px = float(x) if x is not None else min(48.0, w / 2.0)
        py = float(y) if y is not None else h / 2.0
        ok, pt = widget.compute_point(self._host, Graphene.Point().init(px, py))
        if not ok:
            rect.x, rect.y, rect.width, rect.height = 0, 0, 1, 1
            return rect
        host_w = self._host.get_width()
        host_h = self._host.get_height()
        rx = round(pt.x)
        ry = round(pt.y)
        if host_w > 0:
            rx = max(0, min(host_w - 1, rx))
        if host_h > 0:
            ry = max(0, min(host_h - 1, ry))
        rect.x, rect.y, rect.width, rect.height = rx, ry, 1, 1
        return rect

    def _handle_copy_pid(self, *_args: Any) -> None:
        target = self._target
        if target is None:
            return
        pid_str = str(target["pid"])
        if copy_to_clipboard(self._popover, pid_str) and self._on_toast is not None:
            self._on_toast(f"Copied PID {pid_str} to clipboard")

    def _handle_copy_command(self, *_args: Any) -> None:
        target = self._target
        if target is None:
            return
        has_cmd = bool(target["cmdline"])
        text = target["cmdline"] if has_cmd else target["name"]
        if copy_to_clipboard(self._popover, text) and self._on_toast is not None:
            self._on_toast(
                "Copied command line to clipboard" if has_cmd else "Copied name to clipboard"
            )

    def _handle_inspect(self, *_args: Any) -> None:
        target = self._target
        if target is None or self._on_inspect is None:
            return
        self._popover.popdown()
        self._on_inspect(int(target["pid"]))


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


class Section(NamedTuple):
    """Plain section container with a wrapping header row and optional count label."""

    box: Gtk.Box
    header: WrapRow
    count: Gtk.Label | None


def make_section(title: str, count: str | None = None, spacing: int = 10) -> Section:
    """Create a borderless, background-free section with a wrapping header and optional count."""
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=spacing)
    header = WrapRow(8)
    heading = make_section_label(title)
    heading.set_valign(Gtk.Align.CENTER)
    header.append(heading)

    count_lbl: Gtk.Label | None = None
    if count is not None:
        count_lbl = make_count_label(count)
        count_lbl.set_hexpand(True)
        header.append(count_lbl)
    else:
        heading.set_hexpand(True)

    box.append(header)
    return Section(box=box, header=header, count=count_lbl)


class SegmentedControl(Gtk.Box):
    """Connected group of Gtk.ToggleButtons acting as a single-selection segmented control."""

    def __init__(
        self,
        options: Sequence[tuple[str, str]],
        active_key: str,
        on_change: Callable[[str], None],
        *,
        accessible_name: str | None = None,
        wrap: bool = False,
        tooltips: dict[str, str] | None = None,
    ) -> None:
        super().__init__(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=2,
            accessible_role=Gtk.AccessibleRole.GROUP,
        )
        if wrap:
            apply_wrap_layout(self, 2)
        self.add_css_class("lsg-segmented")
        if accessible_name:
            self.update_property([Gtk.AccessibleProperty.LABEL], [accessible_name])
        self.buttons: dict[str, Gtk.ToggleButton] = {}
        self._on_change = on_change
        self._syncing = False

        first: Gtk.ToggleButton | None = None
        for key, label in options:
            btn = Gtk.ToggleButton(label=label)
            btn.add_css_class("lsg-segment")
            if tooltips and key in tooltips:
                btn.set_tooltip_text(tooltips[key])
            if first is None:
                first = btn
            else:
                btn.set_group(first)
            if key == active_key:
                btn.set_active(True)
            btn.connect("toggled", self._on_btn_toggled, key)
            self.buttons[key] = btn
            self.append(btn)

    def _on_btn_toggled(self, btn: Gtk.ToggleButton, key: str) -> None:
        if self._syncing or not btn.get_active():
            return
        self._on_change(key)

    def set_selected(self, key: str) -> None:
        """Select a segment without re-firing the change callback."""
        btn = self.buttons.get(key)
        if btn is None or btn.get_active():
            return
        self._syncing = True
        try:
            btn.set_active(True)
        finally:
            self._syncing = False


def make_section_label(text: str) -> Gtk.Label:
    lbl = Gtk.Label(label=text)
    lbl.add_css_class("lsg-section")
    lbl.set_xalign(0.0)
    lbl.set_wrap(True)
    return lbl


def make_col_head(text: str) -> Gtk.Label:
    lbl = Gtk.Label(label=text)
    lbl.add_css_class("lsg-col-head")
    lbl.set_xalign(0.0)
    return lbl


_MISSING_VALUE_RE = re.compile(r"^(?:[?—]+(?:\s*[A-Za-z%°/]+)?|None(?:[°%A-Za-z/]+)?)$")


def normalize_telemetry_value(value: Any, status: str = "OK") -> tuple[str, str]:
    """Normalize missing or unknown values (including with units like '?s') to ('—', 'UNAVAILABLE')."""
    if value is None:
        return "—", "UNAVAILABLE"
    text = str(value)
    stripped = text.strip()
    if not stripped or _MISSING_VALUE_RE.fullmatch(stripped):
        return "—", "UNAVAILABLE"
    return text, status


def make_status_pill(text: str = "—", status: str = "UNAVAILABLE") -> Gtk.Label:
    lbl = Gtk.Label(label=text)
    lbl.add_css_class("lsg-pill")
    lbl.set_valign(Gtk.Align.CENTER)
    update_status_pill(lbl, text, status)
    return lbl


def update_status_pill(pill: Gtk.Label, text: str, status: str) -> None:
    pill.set_text(text)
    slug = status_slug(status)
    for suf in ("ok", "warn", "crit", "suspended", "unavailable", "crimson"):
        pill.remove_css_class(f"lsg-pill-{suf}")
    if slug in ("warn", "crit"):
        pill.add_css_class(f"lsg-pill-{slug}")
        pill.set_visible(True)
    else:
        pill.set_visible(False)


def make_severity_tag(severity: str) -> Gtk.Label:
    slug = status_slug(severity)
    if slug == "warn":
        return make_status_pill("Warning", "WARN")
    if slug == "crit":
        return make_status_pill("Critical", "CRIT")
    raw = (severity or "").strip()
    text = "Info" if raw.upper() in ("", "INFO", "OK", "NORMAL") else raw.title()
    lbl = Gtk.Label(label=text)
    lbl.add_css_class("lsg-muted")
    lbl.set_valign(Gtk.Align.CENTER)
    lbl.set_xalign(0.0)
    return lbl


def make_count_label(text: str = "") -> Gtk.Label:
    lbl = Gtk.Label(label=text)
    lbl.add_css_class("lsg-num")
    lbl.add_css_class("lsg-muted")
    lbl.set_valign(Gtk.Align.CENTER)
    lbl.set_xalign(0.0)
    return lbl


def set_reading(label: Gtk.Label, text: str, status: str) -> None:
    norm_text, norm_status = normalize_telemetry_value(text, status)
    if label.get_text() != norm_text:
        label.set_text(norm_text)
    for suf in ("ok", "warn", "crit", "suspended", "unavailable"):
        label.remove_css_class(f"lsg-status-{suf}")
    slug = status_slug(norm_status)
    if slug in ("warn", "crit", "suspended", "unavailable"):
        label.add_css_class(f"lsg-status-{slug}")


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
    """ProgressBar with VSync <=200ms cubic ease-out transitions (0% CPU when settled)."""

    def __init__(self, status: str = "OK") -> None:
        super().__init__()
        self.add_css_class("lsg-bar")
        self.set_hexpand(True)
        self.set_valign(Gtk.Align.CENTER)
        self._start_frac = 0.0
        self._target_frac = 0.0
        self._tick_id: int | None = None
        self._anim_start_us = 0
        self._duration_us = 200_000
        self.connect("unmap", lambda *_: self.cancel_animation(snap=True))
        self.set_animated(0.0, status)

    def cancel_animation(self, snap: bool = True) -> None:
        if self._tick_id is not None:
            self.remove_tick_callback(self._tick_id)
            self._tick_id = None
        if snap:
            self.set_fraction(self._target_frac)

    def _on_tick(self, _widget: Gtk.Widget, frame_clock: Any) -> bool:
        if not self.get_mapped() or not motion_allowed(self):
            self._tick_id = None
            self.set_fraction(self._target_frac)
            return GLib.SOURCE_REMOVE
        now_us = int(frame_clock.get_frame_time())
        if self._anim_start_us <= 0:
            self._anim_start_us = now_us
        elapsed = max(0, now_us - self._anim_start_us)
        progress = min(1.0, elapsed / self._duration_us)
        eased = ease_out_cubic(progress)
        val = self._start_frac + (self._target_frac - self._start_frac) * eased
        self.set_fraction(val)
        if progress >= 1.0:
            self.set_fraction(self._target_frac)
            self._tick_id = None
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def set_animated(self, fraction: float, status: str) -> None:
        clamped = max(0.0, min(1.0, fraction))
        for suf in ("warn", "crit"):
            self.remove_css_class(f"lsg-bar-{suf}")
        slug = status_slug(status)
        if slug in ("warn", "crit"):
            self.add_css_class(f"lsg-bar-{slug}")

        cur = self.get_fraction()
        self._target_frac = clamped
        if abs(clamped - cur) < 1e-4 or not self.get_mapped() or not motion_allowed(self):
            self.cancel_animation()
            return

        self.cancel_animation()
        self._start_frac = cur
        self._anim_start_us = 0
        self._tick_id = self.add_tick_callback(self._on_tick)


class AnimatedNumberLabel(Gtk.Label):
    """Numeric telemetry label that updates immediately without counting through intermediate values."""

    def __init__(self, initial: str = "—") -> None:
        super().__init__(label=initial)
        self._tick_id: int | None = None

    def cancel_animation(self, snap: bool = True) -> None:
        return

    def set_animated_value(
        self,
        target: float | None,
        unit: str = "",
        decimals: int = 1,
        fallback_text: str = "—",
    ) -> None:
        if target is None:
            text = fallback_text
        elif decimals <= 0:
            text = f"{int(round(float(target)))}{unit}"
        else:
            text = f"{float(target):.{decimals}f}{unit}"
        if self.get_text() != text:
            self.set_text(text)


def make_progress_bar(status: str = "OK") -> AnimatedProgressBar:
    return AnimatedProgressBar(status=status)


def update_progress_bar(bar: Gtk.ProgressBar, fraction: float, status: str) -> None:
    if isinstance(bar, AnimatedProgressBar):
        bar.set_animated(fraction, status)
        return
    bar.set_fraction(max(0.0, min(1.0, fraction)))
    for suf in ("warn", "crit"):
        bar.remove_css_class(f"lsg-bar-{suf}")
    slug = status_slug(status)
    if slug in ("warn", "crit"):
        bar.add_css_class(f"lsg-bar-{slug}")


class LegendItem(Gtk.Box):
    """Compact chart legend sample with drawn swatch, label, and live tabular value."""

    def __init__(self, label: str, role: str, dashed: bool = False, *, square: bool = False) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        rgb(role)
        self.role = role
        self.dashed = dashed
        self.square = square

        self.swatch = Gtk.DrawingArea()
        self.swatch.set_valign(Gtk.Align.CENTER)
        if square:
            self.swatch.set_content_width(10)
            self.swatch.set_content_height(10)
        else:
            self.swatch.set_content_width(18)
            self.swatch.set_content_height(12)
        self.swatch.set_draw_func(self._on_draw_swatch)

        self.name_lbl = Gtk.Label(label=label)
        self.name_lbl.add_css_class("lsg-muted")

        self.val_lbl = Gtk.Label(label="—")
        self.val_lbl.add_css_class("lsg-num")

        self.append(self.swatch)
        self.append(self.name_lbl)
        self.append(self.val_lbl)

    def _on_draw_swatch(self, _area: Gtk.DrawingArea, cr: Any, w: int, h: int) -> None:
        color = rgb(self.role)
        if self.square:
            side = float(min(w, h))
            x = (w - side) / 2.0
            y = (h - side) / 2.0
            cr.set_source_rgb(*color)
            cr.rectangle(x, y, side, side)
            cr.fill()
            return
        y = h / 2.0
        stroke_series_style(cr, color, dashed=self.dashed)
        pad = 1.0 if self.dashed else 2.0
        cr.move_to(pad, y)
        cr.line_to(max(pad, w - pad), y)
        cr.stroke()

    def set_value(self, text: str) -> None:
        self.val_lbl.set_text(text)


class TelemetryRow(Gtk.Box):
    """Persistent key-value telemetry row updated in place.

    Values shorten to the space available and show in full as a tooltip. With long=True the
    value sits on its own lines under the label, for paths and command lines.
    """

    def __init__(self, label: str, long: bool = False, mono: bool | None = None) -> None:
        super().__init__(
            orientation=Gtk.Orientation.VERTICAL if long else Gtk.Orientation.HORIZONTAL,
            spacing=2 if long else 10,
        )
        self.dot = make_dot("UNAVAILABLE")
        self.dot.set_visible(False)
        self.key_lbl = Gtk.Label(label=label)
        self.key_lbl.add_css_class("lsg-muted")
        self.key_lbl.set_xalign(0.0)
        self.key_lbl.set_hexpand(True)
        self.key_lbl.set_ellipsize(Pango.EllipsizeMode.END)

        use_mono = long if mono is None else mono
        self.val_lbl = Gtk.Label(label="—")
        self.val_lbl.add_css_class("lsg-mono" if use_mono else "lsg-num")
        self.val_lbl.set_xalign(0.0 if long else 1.0)
        self.val_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        set_reading(self.val_lbl, "—", "UNAVAILABLE")

        if long:
            self.val_lbl.set_wrap(True)
            self.val_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            self.val_lbl.set_lines(4)
            self.val_lbl.set_max_width_chars(60)
            head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            head.append(self.key_lbl)
            head.append(self.dot)
            self.append(head)
            self.append(self.val_lbl)
        else:
            val_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            val_box.append(self.dot)
            val_box.append(self.val_lbl)
            self.append(self.key_lbl)
            self.append(val_box)

    def update(self, value_text: str, status: str) -> None:
        text, norm_status = normalize_telemetry_value(value_text, status)
        if text != self.val_lbl.get_text():
            self.val_lbl.set_tooltip_text(text)
        set_reading(self.val_lbl, text, norm_status)
        slug = status_slug(norm_status)
        update_dot(self.dot, norm_status)
        self.dot.set_visible(slug in ("warn", "crit"))


def format_reading(readings: dict[str, Any], key: str, fallback: str = "—") -> tuple[str, str]:
    r = readings.get(key)
    if not r:
        return fallback, "UNAVAILABLE"
    st = str(r.get("status", "UNAVAILABLE"))
    if st == "SUSPENDED":
        return "Sleeping", "SUSPENDED"
    if st == "UNAVAILABLE" or (st == "OK" and r.get("value") is None):
        return fallback, "UNAVAILABLE"
    if st != "OK":
        return st.title(), st
    unit = r.get("unit", "")
    return normalize_telemetry_value(f"{r['value']}{unit}", "OK")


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


_EVENT_CATEGORIES = {
    "gpu_wake": "GPU wake",
    "gpu_sleep": "GPU sleep",
    "daemon": "Service",
    "threshold": "Limit",
    "recovery": "Recovery",
}


def format_event_category(raw: Any) -> str:
    """Turn an internal event category slug into plain words."""
    text = str(raw or "").strip()
    if not text:
        return "—"
    mapped = _EVENT_CATEGORIES.get(text.lower())
    if mapped:
        return mapped
    words = " ".join(text.replace("_", " ").replace("-", " ").split())
    return f"{words[0].upper()}{words[1:]}" if words else "—"
