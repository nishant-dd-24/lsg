"""Settings: limits, alerts and what the dashboard may do, saved to ~/.config/lsg/config.toml."""
from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from lsg.common.config import ConfigError, load_config, save_user_config
from lsg.common.paths import user_config_file, user_css_file
from lsg.ui.widgets import Facts, Page, announce, copy_text, page_scroller

RESTART_COMMAND = "systemctl --user restart lsg.service"


@dataclass(frozen=True)
class Setting:
    """One config key and how to ask for it. Without a range it is a switch."""

    key: str
    title: str
    subtitle: str = ""
    low: int = 0
    high: int = 0
    step: int = 1
    below: str = ""  # key of the setting this one has to stay under

    @property
    def is_switch(self) -> bool:
        return self.low == self.high


GROUPS: tuple[tuple[str, str, tuple[Setting, ...]], ...] = (
    ("Actions", "", (
        Setting("protection.observe_only", "Observe Only", "Blocks Stop, Kill and Unload on the Workloads page"),
        Setting("workloads.allow_ollama_unload", "Allow Unloading AI Models", "Also needs Observe Only to be off"),
    )),
    ("Notifications", "", (
        Setting("notifications.enabled", "Desktop Notifications", "When a reading passes a limit"),
        Setting("protection.dry_run", "Test Mode", "Records alerts in the event history without showing them"),
        Setting("notifications.dwell_checks", "Checks Before an Alert", "How many in a row must be over the limit. CPU temperature always needs at least 3.", 1, 20),
        Setting("notifications.cooldown_sec", "Seconds Before Repeating an Alert", "", 10, 86400, 10),
    )),
    ("How Often to Check", "Seconds between readings", (
        Setting("polling.system_interval_sec", "System", "Load, memory, temperature and fans", 1, 300),
        Setting("polling.gpu_interval_sec", "GPU", "Only while it is awake", 1, 300),
    )),
    ("Temperature Limits", "In °C", (
        Setting("thresholds.cpu.warn_temp_c", "CPU Warning", "", 40, 105, below="thresholds.cpu.crit_temp_c"),
        Setting("thresholds.cpu.crit_temp_c", "CPU Critical", "", 45, 110),
        Setting("thresholds.gpu.warn_temp_c", "GPU Warning", "", 40, 100, below="thresholds.gpu.crit_temp_c"),
        Setting("thresholds.gpu.crit_temp_c", "GPU Critical", "", 45, 105),
    )),
    ("Memory Limits", "Percent used", (
        Setting("thresholds.memory.warn_used_pct", "Memory Warning", "", 50, 98, below="thresholds.memory.crit_used_pct"),
        Setting("thresholds.memory.crit_used_pct", "Memory Critical", "", 55, 99),
        Setting("thresholds.gpu.warn_vram_pct", "GPU Memory Warning", "", 50, 99, below="thresholds.gpu.crit_vram_pct"),
        Setting("thresholds.gpu.crit_vram_pct", "GPU Memory Critical", "", 55, 100),
    )),
)
SETTINGS = {setting.key: setting for _, _, group in GROUPS for setting in group}


def get_key(cfg: dict[str, Any], key: str) -> Any:
    for part in key.split("."):
        cfg = cfg[part]
    return cfg


def with_values(cfg: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
    changed = copy.deepcopy(cfg)
    for key, value in values.items():
        *path, last = key.split(".")
        get_key(changed, ".".join(path))[last] = value
    return changed


def explain_config_error(error: ConfigError) -> tuple[str, str | None]:
    """The config's own message in the words of this page, and the setting it is about."""
    raw = str(error)
    named = re.findall(r"'([^']+)'", raw)
    known = [key for key in named if key in SETTINGS]
    if not known:
        return f"Settings were not saved: {raw}", None
    first = SETTINGS[known[0]]
    if "must be less than" in raw and len(known) > 1:
        return f"{first.title} must be lower than {SETTINGS[known[1]].title}", first.key
    bounds = re.search(r"between (-?\d+) and (-?\d+)", raw)
    if bounds:
        return f"{first.title} must be a whole number from {bounds[1]} to {bounds[2]}", first.key
    return f"{first.title} has a value that cannot be used", first.key


class SettingsPage(Page):
    def __init__(self, cfg: dict[str, Any], on_saved: Callable[[dict[str, Any]], None], on_toast: Callable[[str], None]) -> None:
        self._cfg, self._on_saved, self._on_toast = copy.deepcopy(cfg), on_saved, on_toast
        self._loading = False
        self._service_started: Any = None
        self._outdated_service: Any = None
        self.rows: dict[str, Adw.ActionRow] = {}

        self.save_button = Gtk.Button(label="Save", css_classes=["suggested-action"], sensitive=False, tooltip_text="Save Settings")
        self.save_button.connect("clicked", lambda *_: self.save())
        self.undo_button = Gtk.Button(label="Undo Changes", sensitive=False, tooltip_text="Undo Changes")
        self.undo_button.connect("clicked", lambda *_: self.load(self._cfg))
        self.header_buttons = (self.undo_button, self.save_button)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.error = Adw.Banner(button_label="Dismiss")
        self.error.connect("button-clicked", lambda *_: self.error.set_revealed(False))
        self.restart = Adw.Banner(title="Restart the background service to use the new settings", button_label="Copy Command")
        self.restart.set_tooltip_text(RESTART_COMMAND)
        self.restart.connect("button-clicked", lambda *_: self._copy_restart_command())
        outer.append(self.error)
        outer.append(self.restart)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=30)
        for title, about, group in GROUPS:
            shown = Adw.PreferencesGroup(title=title, description=about)
            for setting in group:
                self.rows[setting.key] = self._row(setting)
                shown.add(self.rows[setting.key])
            box.append(shown)
        self.files = Facts("Files")
        self.files.show_facts([("Settings", str(user_config_file())), ("Your own styles, if you add any", str(user_css_file()))], monospace=("Settings", "Your own styles, if you add any"))
        box.append(self.files)
        outer.append(page_scroller(box, 640))
        self.root = outer
        self.load(cfg)

    def _row(self, setting: Setting) -> Adw.ActionRow:
        if setting.is_switch:
            row = Adw.SwitchRow(title=setting.title, subtitle=setting.subtitle)
            row.connect("notify::active", self._changed)
        else:
            row = Adw.SpinRow.new_with_range(setting.low, setting.high, setting.step)
            row.set_title(setting.title)
            row.set_subtitle(setting.subtitle)
            row.set_numeric(True)
            row.connect("notify::value", self._changed)
        return row

    def set_narrow(self, narrow: bool) -> None:
        if narrow:
            self.undo_button.set_icon_name("edit-undo-symbolic")
        else:
            self.undo_button.set_label("Undo Changes")

    def _copy_restart_command(self) -> None:
        copy_text(self.root, RESTART_COMMAND)
        self._on_toast("Copied the command. Paste it into a terminal.")

    def update(self, data: dict[str, Any], cfg: dict[str, Any]) -> None:
        self._service_started = data.get("started_at")
        if self._service_started and self._service_started != self._outdated_service:
            self.restart.set_revealed(False)

    def values(self) -> dict[str, Any]:
        return {
            key: bool(row.get_active()) if SETTINGS[key].is_switch else int(row.get_value())
            for key, row in self.rows.items()
        }

    def load(self, cfg: dict[str, Any]) -> None:
        self._loading = True
        self._cfg = copy.deepcopy(cfg)
        for key, row in self.rows.items():
            value = get_key(cfg, key)
            row.set_active(bool(value)) if SETTINGS[key].is_switch else row.set_value(value)
        self._loading = False
        self.error.set_revealed(False)
        self._changed()

    def _changed(self, *_args: Any) -> None:
        if self._loading:
            return
        values, conflict = self.values(), False
        for key, setting in SETTINGS.items():
            if not setting.below:
                continue
            clash = values[key] >= values[setting.below]
            conflict = conflict or clash
            other = SETTINGS[setting.below]
            self.rows[key].set_subtitle(f"Must be lower than {other.title} ({values[setting.below]})" if clash else setting.subtitle)
            (self.rows[key].add_css_class if clash else self.rows[key].remove_css_class)("error")
        dirty = with_values(self._cfg, values) != self._cfg
        self.save_button.set_sensitive(dirty and not conflict)
        self.undo_button.set_sensitive(dirty)

    def save(self) -> None:
        try:
            reloaded = load_config(user_path=save_user_config(with_values(self._cfg, self.values())))
        except (ConfigError, OSError) as exc:
            text, key = explain_config_error(exc) if isinstance(exc, ConfigError) else (
                f"Settings were not saved to {user_config_file()}: {exc.strerror or exc}", None)
            self.error.set_title(text)
            self.error.set_revealed(True)
            announce(self.error, text)
            if key is not None:
                self.rows[key].grab_focus()
            return
        self.load(reloaded)
        self._outdated_service = self._service_started
        self.restart.set_revealed(True)
        self._on_saved(reloaded)
        self._on_toast("Settings saved")
