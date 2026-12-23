"""Protection: emergency keys, how soon changes reach the disk, and the watched services."""
from __future__ import annotations

from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk

from lsg.common.paths import user_config_file
from lsg.protection.audit import REISUB_MASK, decode_sysrq_mask
from lsg.ui import words
from lsg.ui.widgets import Page, RowList, StatusText, ValueRow, action_row, page_scroller

_KEY_WORDS = {
    "keyboard(r)": "take the keyboard back (R)",
    "sync(s)": "save disks (S)",
    "remount-ro(u)": "make disks read-only (U)",
    "signal(e/i)": "end programs (E, I)",
    "reboot(b/o)": "restart or power off (B, O)",
    "all-enabled": "all of them",
    "disabled": "none",
}
_SERVICE_WORDS = {
    "active": ("Running", "ok"),
    "inactive": ("Stopped", "muted"),
    "failed": ("Failed", "critical"),
    "error": ("Failed", "critical"),
    "activating": ("Starting", "ok"),
    "deactivating": ("Stopping", "ok"),
    "reloading": ("Reloading", "ok"),
}


def allowed_keys(sysrq: dict[str, Any]) -> str:
    value = sysrq.get("value")
    flags = sysrq.get("flags") or (decode_sysrq_mask(value) if isinstance(value, int) else [])
    named = list(dict.fromkeys(_KEY_WORDS.get(str(f).lower(), str(f)) for f in flags))
    return words.capitalised(words.listing(named, 9)) if named else "None of the restart keys"


def service_state(raw: Any) -> tuple[str, str]:
    state = str(raw or "").strip().lower()
    return _SERVICE_WORDS.get(state, (words.capitalised(state) or "Unknown", "muted"))


class ProtectionPage(Page):
    def __init__(self) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=30)

        self.keys = RowList("Emergency Keys", "Alt + PrtSc combinations that can restart a frozen computer without losing files")
        self.keys_state = ValueRow("Restart keys", tooltip="/proc/sys/kernel/sysrq")
        self.keys_allowed = action_row("Turned on", css_classes=["property"])
        self.keys_source = action_row("Set by", css_classes=["property"], subtitle_selectable=True)
        self.keys_fix = action_row("How to fix it", css_classes=["property"], subtitle_selectable=True)
        self.keys.show_rows("fixed", lambda: [self.keys_state, self.keys_allowed, self.keys_source, self.keys_fix])

        self.writes = RowList("Disk Writes", "Changes that are still in memory are lost if the power fails")
        self.write_after = ValueRow("Changes are written after", tooltip="/proc/sys/vm/dirty_expire_centisecs")
        self.write_check = ValueRow("The kernel looks for them every", tooltip="/proc/sys/vm/dirty_writeback_centisecs")
        self.shared = ValueRow("Shared disk")
        self.writes.show_rows("fixed", lambda: [self.write_after, self.write_check, self.shared])

        self.services = RowList("Services")
        self._states: dict[str, StatusText] = {}
        for part in (self.keys, self.writes, self.services):
            box.append(part)
        self.root = page_scroller(box, 720)

    def update(self, data: dict[str, Any], cfg: dict[str, Any]) -> None:
        audit = data.get("audit") or {}
        self._show_keys(audit.get("sysrq") or {})
        self._show_writes(audit.get("writeback") or {}, audit.get("ntfs_shared") or {})
        self._show_services(data.get("readings") or {})

    def _show_keys(self, sysrq: dict[str, Any]) -> None:
        value, target = sysrq.get("value"), sysrq.get("target", REISUB_MASK)
        problem = words.sysrq_problem(sysrq)
        whole = value is not None and (value == 1 or (value & REISUB_MASK) == REISUB_MASK)
        self.keys_allowed.set_visible(bool(value) and not whole)
        self.keys_source.set_visible(value is not None)
        self.keys_fix.set_visible(bool(problem) and value is not None)
        if value is None:
            text, level = ("Could not be read", "warning") if sysrq.get("error") else (words.MISSING, "ok")
            self.keys_state.set_value(text, level)
            self.keys_state.set_subtitle(words.sentence(str(sysrq.get("error") or "")))
            return
        text = "All on" if whole else "Off" if value == 0 else "Some are off"
        self.keys_state.set_value(text, "warning" if problem else "ok")
        self.keys_state.set_subtitle(f"The kernel has {value}, your settings want {target}" if problem else "")
        self.keys_allowed.set_subtitle(allowed_keys(sysrq))
        source = str(sysrq.get("persistent_source") or "").strip()
        self.keys_source.set_subtitle("The kernel's default" if source.lower() in ("", "kernel default") else source)
        self.keys_fix.set_subtitle(
            f"Set kernel.sysrq = {target} in a file in /etc/sysctl.d, or change target_sysrq in {user_config_file()}. "
            "LSG never changes kernel settings itself."
        )

    def _show_writes(self, writeback: dict[str, Any], shared: dict[str, Any]) -> None:
        self.write_after.set_value(words.duration(writeback.get("dirty_expire_sec")))
        self.write_check.set_value(words.duration(writeback.get("dirty_writeback_sec")))
        mode, dirty = shared.get("mode"), bool(shared.get("dirty_warning"))
        where = str(shared.get("mountpoint") or "")
        self.shared.set_visible(bool(shared))
        self.shared.set_title(words.disk_name(where) if where else "Shared disk")
        if not shared.get("mounted"):
            self.shared.set_value("Not mounted", "muted")
            self.shared.set_subtitle(where)
            return
        kind = shared.get("fstype")
        place = f"{where} ({kind})" if kind and kind != "?" else where
        why = []
        if mode == "ro":
            why.append("Programs cannot save files to it.")
        if dirty:
            why.append("It was not unmounted cleanly, so check it for errors before writing to it.")
        self.shared.set_subtitle(" ".join([f"{place}." if why else place, *why]))
        if mode == "ro":
            self.shared.set_value("Read-only", "critical")
        elif dirty:
            self.shared.set_value("May have errors", "warning")
        else:
            self.shared.set_value("Can be written to" if mode == "rw" else words.MISSING)

    def _show_services(self, readings: dict[str, Any]) -> None:
        reading = readings.get("services.summary") or {}
        found = reading["value"] if isinstance(reading.get("value"), dict) else {}
        rank = {"critical": 0, "ok": 1, "muted": 2}
        ordered = sorted(found.items(), key=lambda kv: (rank[service_state(kv[1])[1]], str(kv[0]).lower()))
        problem = words.unreadable(readings, "services.summary")

        def build() -> list[Gtk.Widget]:
            if not ordered:
                text = "Could not ask systemd about services" if problem else "No services have been reported yet"
                return [action_row(text, problem or "", css_classes=["dim-label"])]
            self._states = {}
            rows = []
            for name, _ in ordered:
                row = action_row(str(name))
                self._states[name] = StatusText(end=True)
                row.add_suffix(self._states[name])
                rows.append(row)
            return rows

        self.services.show_rows((tuple(name for name, _ in ordered), problem), build)
        for name, state in ordered:
            self._states[name].set_state(*service_state(state))
