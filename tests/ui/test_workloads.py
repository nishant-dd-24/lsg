"""Workloads: what is using GPU memory and what can be stopped to free it."""
from __future__ import annotations

import threading

import pytest

from tests import samples
from tests.ui.tools import buttons, icons, plain, rows, settle, texts, wait_for

from lsg.common.config import load_config, save_user_config  # noqa: E402
from lsg.common.paths import user_config_file  # noqa: E402
from lsg.ui import dashboard  # noqa: E402
from lsg.ui.settings import SettingsPage  # noqa: E402
from lsg.ui.workloads import WorkloadsPage, container_level, machine_facts  # noqa: E402

FREE = {"signal": None, "unload": None}


class World:
    """Everything the page reaches outside of itself."""

    def __init__(self):
        self.sent, self.unloaded, self.results, self.asked, self.opened, self.said = [], [], [], [], [], []

    def run(self, action, label):
        self.results.append((label, *action()))

    def unload(self, name):
        self.unloaded.append(name)
        return True, f"Unloaded {name}"

    def signal(self, pid, force):
        self.sent.append((pid, force))
        return True, "Sent"

    @staticmethod
    def classify(pid, name, kind):
        return {"tag": {"C": "LLM", "G": "Graphics"}.get(kind, "?"), "protected": "shell" in name}


@pytest.fixture
def world():
    return World()


@pytest.fixture
def page(world):
    return WorkloadsPage(world.run, world.unload, world.signal, world.classify, world.opened.append, world.opened.append, world.said.append,
                         confirm_kill=lambda pid, name, proceed: world.asked.append((pid, name, proceed)))


def snapshot(kind="awake", refusals=FREE, **changes):
    return {**samples.snapshot(kind), "action_refusals": refusals, **changes}


def program(pid, name="ollama", kind="C", mib=10):
    return samples.reading([{"pid": pid, "name": name, "type": kind, "mib": mib, "cmdline": ""}])


def words(widget):
    return [plain(t) for t in texts(widget)]


def test_everything_that_uses_the_gpu(page, cfg):
    page.update(snapshot(), cfg)
    assert words(page.models) == ["AI Models", "qwen2.5-coder:7b-instruct-q4_K_M", "4.6 GiB of GPU memory", "Unload"]
    assert words(page.programs) == [
        "Programs Using the GPU", "python3", "3.8 GiB of GPU memory, AI model, PID 9120", "Stop", "Kill…",
        "gnome-shell", "212 MiB of GPU memory, graphics, PID 2411", "Protected", "firefox", "418 MiB of GPU memory, graphics, PID 4210", "Stop", "Kill…"]
    assert rows(page.programs)["python3"].get_tooltip_text().startswith("/home/meera/")  # the driver reports whole paths
    assert words(page.machines)[:2] == ["Virtual Machines", "gitbox-win"]
    assert not page.idle.get_visible() and not page.blocked.get_visible()


def test_virtual_machines_and_whether_they_run(page, world, cfg):
    page.update(snapshot(), cfg)
    _, name, facts, state, *rest = words(page.machines)
    assert name == "gitbox-win" and state == "Running" and rest == ["windows-11-test", "libvirt", "Off"]
    assert facts.startswith("KVM, 4.0 GiB of memory, 6 CPUs, started ") and facts.endswith(", PID 83275")
    assert [row.get_focusable() for row in page.machines.rows] == [True, False]  # only a running one has a process to show
    assert plain(machine_facts({"kind": "crosvm", "used_mib": 300, "cpus": 1})) == "crosvm, using 300 MiB of memory, 1 CPU"


def test_containers_and_their_health(page, cfg):
    page.update(snapshot("trouble"), cfg)
    assert words(page.containers) == ["Containers", "invoices-db", "postgres:16-alpine", "Up 3 hours (healthy)",
                                      "invoices-queue", "rabbitmq:3.13-management", "Up 3 hours (unhealthy)"]
    assert icons(page.containers) == ["dialog-warning-symbolic"]
    assert [container_level(s) for s in ("Up 2 minutes", "Up 1 hour (unhealthy)", "Restarting (1) 3 seconds ago", "Dead", "Exited (0) 2 days ago")] == [
        "ok", "warning", "warning", "critical", "ok"]


@pytest.mark.parametrize(("kind", "changes", "expected"), [
    ("normal", {}, ["None loaded", "The GPU is asleep", "Docker is not running", "None running"]),
    ("awake", {"workloads": {"docker": {"available": True}, "vms": []}, "readings": {"gpu.processes": samples.reading([])}},
     ["None loaded", "None", "None running", "None running"]),
    ("awake", {"workloads": {}, "readings": {}}, ["Checking…", "No readings yet", "Checking…", "Checking…"]),
    ("awake", {"workloads": {}, "readings": {"gpu.processes": samples.reading(None, "UNAVAILABLE")}}, ["Checking…", "No supported GPU found", "Checking…", "Checking…"]),
    ("awake", {"workloads": {}, "readings": {"gpu.processes": samples.reading(None, "ERROR", "nvidia-smi timed out")}},
     ["Checking…", "Not readable", "Checking…", "Checking…"]),
])
def test_what_is_empty_says_why(page, cfg, kind, changes, expected):
    page.update(snapshot(kind, **changes), cfg)
    assert [page._idle_rows[key].value.get_text() for key in ("models", "programs", "containers", "machines")] == expected
    assert not any(group.get_visible() for group in (page.models, page.programs, page.containers, page.machines))
    assert "Nvidia-smi timed out." in words(page.idle) or expected[1] != "Not readable"


@pytest.mark.parametrize(("refusals", "sentence", "offered"), [
    (FREE, "", {"Unload", "Stop", "Kill…"}),
    ({"signal": "Refused: observe-only mode is on", "unload": "Refused: observe-only mode is on"},
     "Nothing here can be stopped or unloaded, because observe-only mode is on.", {"Open Settings"}),
    ({"signal": None, "unload": "Ollama unload is not allowed"}, "Nothing here can be unloaded, because that is turned off in Settings.", {"Open Settings", "Stop", "Kill…"}),
    ({"signal": "Refused: cannot verify permissions (config error)", "unload": "Refused: cannot verify permissions (config error)"},
     "Nothing here can be stopped or unloaded, because the settings file could not be read.", {"Open Settings"}),
])
def test_what_the_settings_forbid_is_not_offered_and_said_once(page, world, cfg, refusals, sentence, offered):
    page.update(snapshot(refusals=refusals), cfg)
    assert set(buttons(page.root)) == offered
    assert page.blocked.get_visible() == bool(sentence)
    if sentence:
        assert page.blocked_text.get_text() == sentence and words(page.root).count(sentence) == 1
        buttons(page.blocked)["Open Settings"].emit("clicked")
        assert world.opened == ["settings"]
    assert ("Protected" in words(page.programs)) == (refusals["signal"] is None)


def test_nothing_is_said_about_buttons_that_would_not_be_there_anyway(page, cfg):
    page.update(snapshot("normal", {"signal": "Refused: observe-only mode is on", "unload": "Refused: observe-only mode is on"}), cfg)
    assert not page.blocked.get_visible()


def test_stopping_and_unloading(page, world, cfg):
    page.update(snapshot(), cfg)
    buttons(page.programs)["Stop"].emit("clicked")
    buttons(page.models)["Unload"].emit("clicked")
    assert world.sent == [(4210, False)] and world.unloaded == ["qwen2.5-coder:7b-instruct-q4_K_M"]
    assert [label for label, *_ in world.results] == ["Stopping PID 4210...", "Unloading qwen2.5-coder:7b-instruct-q4_K_M..."]


def test_killing_asks_first_and_checks_that_the_pid_still_belongs_to_it(page, world, cfg):
    page.update(snapshot(readings={"gpu.processes": program(4121)}), cfg)
    buttons(page.programs)["Kill…"].emit("clicked")
    pid, name, proceed = world.asked[0]
    assert (pid, name) == (4121, "ollama") and world.sent == []
    proceed()
    assert world.sent == [(4121, True)]
    page.update(snapshot(readings={"gpu.processes": program(4121, "firefox")}), cfg)  # the kernel reused the PID
    proceed()
    assert world.sent == [(4121, True)] and world.results[-1] == ("Checking PID 4121...", False, "PID 4121 already ended; nothing was killed")


def test_the_question_before_a_kill(world, cfg, show):
    page = WorkloadsPage(world.run, world.unload, world.signal, world.classify, world.opened.append, world.opened.append, world.said.append)
    show(page.root)
    page.update(snapshot(readings={"gpu.processes": program(4121)}), cfg)
    buttons(page.programs)["Kill…"].emit("clicked")
    window = page.root.get_root()
    assert wait_for(lambda: "Kill ollama?" in texts(window))
    assert {"Cancel", "Kill"} <= set(buttons(window)) and world.sent == []
    dialogs = [w for w in walk_dialogs(window)]
    assert dialogs[0].get_default_response() == "cancel" and dialogs[0].get_close_response() == "cancel"
    dialogs[0].emit("response", "cancel")
    assert world.sent == []
    dialogs[0].emit("response", "kill")
    assert world.sent == [(4121, True)]
    dialogs[0].force_close()
    settle(0.3)


def walk_dialogs(window):
    from tests.ui.tools import Adw, walk

    return [w for w in walk(window) if isinstance(w, Adw.AlertDialog)]


def test_an_action_cannot_be_sent_twice(cfg, world):
    entered, release, calls = threading.Event(), threading.Event(), []

    def slow(pid, force):
        calls.append(pid)
        entered.set()
        release.wait(5)
        return True, ""

    page = WorkloadsPage(lambda action, label: threading.Thread(target=action, daemon=True).start(), world.unload, slow, world.classify,
                         world.opened.append, world.opened.append, world.said.append)
    data = snapshot(readings={"gpu.processes": program(4121)})
    page.update(data, cfg)
    stop = buttons(page.programs)["Stop"]
    stop.emit("clicked")
    stop.emit("clicked")
    assert entered.wait(2) and not stop.get_sensitive() and not buttons(page.programs)["Kill…"].get_sensitive()
    data["readings"]["gpu.processes"]["value"][0]["mib"] = 11  # the list is rebuilt meanwhile
    page.update(data, cfg)
    assert not buttons(page.programs)["Stop"].get_sensitive()
    release.set()
    assert wait_for(lambda: buttons(page.programs)["Stop"].get_sensitive()) and calls == [4121]


def test_a_program_leads_to_its_details(page, world, cfg, show):
    show(page.root)
    page.update(snapshot(readings={"gpu.processes": program(4121)}), cfg)
    row = rows(page.programs)["ollama"]
    assert row.get_focusable()  # the menu also opens from the keyboard
    page._menu.open_at(row, page._menu.target or dashboard_ref(4121), 5, 5)
    page.root.get_child()
    page._menu._host.activate_action("process.inspect", None)
    assert world.opened == [4121]
    page._menu.popover.popdown()
    settle(0.1)


def dashboard_ref(pid):
    from lsg.ui.widgets import ProcessRef

    return ProcessRef(pid, "ollama", "")


def test_updates_do_not_rebuild_the_lists(page, cfg):
    data = snapshot()
    page.update(data, cfg)
    before = [group.rows for group in (page.models, page.programs, page.containers, page.machines)]
    page.update(data, cfg)
    assert [group.rows for group in (page.models, page.programs, page.containers, page.machines)] == before


def test_the_settings_page_decides_what_the_buttons_really_do(monkeypatch, world):
    """The dashboard can only reach the guarded actions, and a saved change counts for the next click."""
    assert not hasattr(dashboard, "signal_process") and not hasattr(dashboard, "unload_ollama_model")
    raw = []
    monkeypatch.setattr("lsg.workloads.manager.signal_process", lambda *args, **kw: (raw.append("signal"), (True, "sent"))[1])
    monkeypatch.setattr("lsg.workloads.manager.unload_ollama_model", lambda *args, **kw: (raw.append("unload"), (True, "unloaded"))[1])
    page = WorkloadsPage(world.run, dashboard.request_ollama_unload, dashboard.request_signal, world.classify, world.opened.append, world.opened.append,
                         world.said.append, confirm_kill=lambda pid, name, proceed: proceed())
    page.update(snapshot(readings={"gpu.processes": program(4242)}), load_config())  # buttons that stayed on screen too long
    clicks = [buttons(page.root)[name] for name in ("Stop", "Kill…", "Unload")]
    for button in clicks:
        button.emit("clicked")
    assert [ok for _, ok, _ in world.results] == [False] * 3 and raw == []

    settings = SettingsPage(load_config(), lambda cfg: None, world.said.append)
    settings.rows["protection.observe_only"].set_active(False)
    settings.rows["workloads.allow_ollama_unload"].set_active(True)
    settings.save()
    assert user_config_file().is_file()
    world.results.clear()
    for button in clicks:
        button.emit("clicked")
    assert [ok for _, ok, _ in world.results] == [True] * 3 and raw == ["signal", "signal", "unload"]
    save_user_config(load_config())
