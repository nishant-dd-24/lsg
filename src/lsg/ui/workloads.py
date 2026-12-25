"""Workloads: what is using GPU memory and what can be stopped to free it."""
from __future__ import annotations

import threading
from pathlib import PurePath
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from lsg.ui import words
from lsg.ui.widgets import Page, ProcessMenu, ProcessRef, RowList, StatusText, ValueRow, action_row, page_scroller, text_label

Action = Callable[[], tuple[bool, str]]
_KINDS = {"LLM": "AI model", "VM": "virtual machine", "Docker": "container", "Game": "game", "Compute": "computing", "Graphics": "graphics"}


def _short(name: Any) -> str:
    """The GPU driver reports some programs by their whole path."""
    return PurePath(str(name)).name or str(name)


_MACHINE_STATES = {"running": "Running", "paused": "Paused", "off": "Off"}


def machine_facts(vm: dict[str, Any]) -> str:
    memory, used, cpus = vm.get("memory_mib"), vm.get("used_mib"), vm.get("cpus")
    size = f"{words.kib(memory * 1024)} of memory" if memory else f"using {words.kib(used * 1024)} of memory" if used else ""
    started = f"started {words.at_moment(vm['started_at'])}" if vm.get("started_at") else ""
    return ", ".join(f for f in (str(vm["kind"]), size, words.count(cpus, "CPU") if cpus else "", started, f"PID {vm['pid']}" if vm.get("pid") else "") if f)


def container_level(status: str) -> str:
    low = status.lower()
    if "dead" in low:
        return "critical"
    return "warning" if "unhealthy" in low or "restarting" in low else "ok"


class WorkloadsPage(Page):
    def __init__(
        self,
        run_action: Callable[[Action, str], None],
        unload: Callable[[str], tuple[bool, str]],
        signal: Callable[[int, bool], tuple[bool, str]],
        classify: Callable[[int, str, str], dict[str, Any]],
        open_page: Callable[[str], None],
        inspect: Callable[[int], None],
        on_toast: Callable[[str], None],
        confirm_kill: Callable[[int, str, Callable[[], None]], None] | None = None,
    ) -> None:
        self._run_action, self._unload, self._signal, self._classify = run_action, unload, signal, classify
        self._confirm_kill = confirm_kill or self._ask_before_kill
        self._running: set[tuple[str, Any]] = set()
        self._buttons: dict[tuple[str, Any], list[Gtk.Button]] = {}
        self._refusals: dict[str, str | None] = {}
        self._names: dict[int, str] = {}

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=30)
        self.blocked = Gtk.Box(spacing=12, visible=False)
        self.blocked_text = text_label("", "dim-label")
        self.blocked_text.set_hexpand(True)
        open_settings = Gtk.Button(label="Open Settings", css_classes=["flat"], valign=Gtk.Align.CENTER)
        open_settings.connect("clicked", lambda *_: open_page("settings"))
        self.blocked.append(self.blocked_text)
        self.blocked.append(open_settings)
        box.append(self.blocked)
        self._menu = ProcessMenu(box, on_toast, inspect)
        self.models = RowList("AI Models")
        self.programs = RowList("Programs Using the GPU")
        self.containers = RowList("Containers")
        self.machines = RowList("Virtual Machines")
        self.idle = RowList("")
        self._idle_rows = {
            "models": ValueRow("AI models"),
            "programs": ValueRow("Programs using the GPU"),
            "containers": ValueRow("Containers"),
            "machines": ValueRow("Virtual machines"),
        }
        self.idle.show_rows("fixed", lambda: list(self._idle_rows.values()))
        for part in (self.models, self.programs, self.containers, self.machines, self.idle):
            box.append(part)
        self.root = page_scroller(box, 720)

    # -- showing

    def update(self, data: dict[str, Any], cfg: dict[str, Any]) -> None:
        readings, work = data["readings"], data["workloads"]
        self._refusals = dict(data.get("action_refusals") or {})
        models = work.get("ollama_models") or []
        gpu = readings.get("gpu.processes") or {}
        programs = gpu["value"] if isinstance(gpu.get("value"), list) else []
        docker, machines = work.get("docker") or {}, work.get("vms") or []
        self._names = {int(p["pid"]): _short(p["name"]) for p in programs}
        refusals = (self._refusals.get("signal"), self._refusals.get("unload"))
        unread = "" if work else "Checking…"  # the first snapshot after opening the page was read for another one

        self._show("models", self.models, unread or "None loaded", models, refusals, self._model_row, lambda m: (m["name"], m.get("vram_mib")))
        state = words.gpu_state(readings)
        none = {"asleep": "The GPU is asleep", "awake": "None", "unreadable": "Not readable"}.get(state, "No supported GPU found" if gpu else "No readings yet")
        self._show("programs", self.programs, none, programs, refusals, self._program_row, lambda p: (p["pid"], p["name"], p.get("type"), p.get("mib")))
        self._show("containers", self.containers, unread or ("None running" if docker.get("available") else "Docker is not running"),
                   docker.get("containers") or [], None, self._container_row, lambda c: tuple(sorted((k, str(v)) for k, v in c.items())))
        self._show("machines", self.machines, unread or "None running", machines, None, self._machine_row,
                   lambda vm: (vm["name"], vm["state"], machine_facts(vm)))
        self._idle_rows["programs"].set_subtitle(words.unreadable(readings, "gpu.processes") or "")
        self.idle.set_visible(any(row.get_visible() for row in self._idle_rows.values()))
        self._show_blocked(bool(models), bool(programs))

    def _show(self, key: str, group: RowList, none: str, items: list[Any], refusals: Any, build: Callable[[Any], Gtk.Widget], sign: Callable[[Any], Any]) -> None:
        group.set_visible(bool(items))
        self._idle_rows[key].set_visible(not items)
        self._idle_rows[key].set_value(none, "muted")
        group.show_rows((refusals, tuple(sign(item) for item in items)), lambda: [build(item) for item in items])

    def _show_blocked(self, models: bool, programs: bool) -> None:
        """Say once why the buttons that would act on these lists are missing."""
        signal, unload = (self._refusals.get(kind) if shown else None for kind, shown in (("signal", programs), ("unload", models)))
        self.blocked.set_visible(bool(signal or unload))
        if not signal and not unload:
            return
        what = " or ".join(part for part in ("stopped" if signal else "", "unloaded" if unload else "") if part)
        why = str(signal or unload).lower()
        reason = "observe-only mode is on" if "observe-only" in why else "the settings file could not be read" if "config" in why else "that is turned off in Settings"
        self.blocked_text.set_text(f"Nothing here can be {what}, because {reason}.")

    def _add_button(self, row: Adw.ActionRow, label: str, name: str, key: tuple[str, Any], clicked: Callable[[], None]) -> None:
        """Offer an action, unless the settings refuse it."""
        if self._refusals.get(key[0]):
            return
        button = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
        button.update_property([Gtk.AccessibleProperty.LABEL], [f"{label} {name}"])
        button.set_sensitive(key not in self._running)
        button.connect("clicked", lambda *_: clicked())
        self._buttons.setdefault(key, []).append(button)
        row.add_suffix(button)

    def _model_row(self, model: dict[str, Any]) -> Gtk.Widget:
        name, key = str(model["name"]), ("unload", str(model["name"]))
        size = model.get("vram_mib")
        row = action_row(name, f"{words.kib(size * 1024)} of GPU memory" if words.is_number(size) else "")
        self._buttons.pop(key, None)
        self._add_button(row, "Unload", name, key, lambda: self._run(key, lambda: self._unload(name), f"Unloading {name}..."))
        return row

    def _program_row(self, program: dict[str, Any]) -> Gtk.Widget:
        pid, name, key = int(program["pid"]), _short(program["name"]), ("signal", int(program["pid"]))
        about = self._classify(pid, str(program["name"]), str(program.get("type") or "?"))
        size = program.get("mib")
        facts = [f"{words.kib(size * 1024)} of GPU memory" if words.is_number(size) else "", _KINDS.get(str(about.get("tag")), ""), f"PID {pid}"]
        row = action_row(name, words.capitalised(", ".join(f for f in facts if f)), focusable=True, tooltip_text=str(program["name"]))
        self._menu.attach(row, lambda: ProcessRef(pid, name, str(program.get("cmdline") or "").strip()))
        self._buttons.pop(key, None)
        if about.get("protected"):
            if not self._refusals.get("signal"):
                row.add_suffix(Gtk.Label(
                    label="Protected", css_classes=["dim-label"],
                    tooltip_text="Part of your desktop session or the system, so it cannot be stopped from here",
                ))
            return row
        self._add_button(row, "Stop", name, key, lambda: self._run(key, lambda: self._signal(pid, False), f"Stopping PID {pid}..."))
        self._add_button(row, "Kill…", name, key, lambda: self._confirm_kill(pid, name, lambda: self._kill(pid, name)))
        return row

    @staticmethod
    def _container_row(container: dict[str, Any]) -> Gtk.Widget:
        status = str(container.get("status") or words.MISSING)
        row = action_row(str(container.get("name") or "Unnamed"), str(container.get("image") or ""))
        shown = StatusText(wrap=True, end=True)
        shown.set_state(status, container_level(status))
        row.add_suffix(shown)
        return row

    def _machine_row(self, vm: dict[str, Any]) -> Gtk.Widget:
        name, pid = str(vm["name"]), vm.get("pid")
        row = action_row(name, machine_facts(vm), focusable=bool(pid))
        if pid:
            self._menu.attach(row, lambda: ProcessRef(pid, name, ""))
        state = str(vm["state"])
        row.add_suffix(StatusText(_MACHINE_STATES.get(state, words.capitalised(state)), css=("dim-label",) if state == "off" else (), end=True))
        return row

    # -- acting

    def _run(self, key: tuple[str, Any], action: Action, label: str) -> None:
        if key in self._running:
            return
        self._running.add(key)
        for button in self._buttons.get(key, ()):
            button.set_sensitive(False)
        caller = threading.get_ident()

        def run() -> tuple[bool, str]:
            try:
                return action()
            finally:
                if threading.get_ident() == caller:
                    self._finished(key)
                else:
                    GLib.idle_add(self._finished, key)

        self._run_action(run, label)

    def _finished(self, key: tuple[str, Any]) -> bool:
        self._running.discard(key)
        for button in self._buttons.get(key, ()):
            button.set_sensitive(True)
        return False

    def _kill(self, pid: int, name: str) -> None:
        # The list keeps refreshing behind the dialog and the kernel can reuse a PID
        if self._names.get(pid) != name:
            self._run(("signal", pid), lambda: (False, f"PID {pid} already ended; nothing was killed"), f"Checking PID {pid}...")
        else:
            self._run(("signal", pid), lambda: self._signal(pid, True), f"Killing PID {pid}...")

    def _ask_before_kill(self, pid: int, name: str, proceed: Callable[[], None]) -> None:
        dialog = Adw.AlertDialog(heading=f"Kill {name}?", body=f"PID {pid} ends at once and unsaved work in it is lost. Stop lets it close by itself.")
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("kill", "Kill")
        dialog.set_response_appearance("kill", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", lambda _dialog, answer: proceed() if answer == "kill" else None)
        dialog.present(self.root)
