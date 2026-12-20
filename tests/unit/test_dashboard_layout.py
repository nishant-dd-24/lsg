"""Tests for how the dashboard fits its window, reports alerts, and offers workload actions."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from importlib import resources

import pytest

from lsg.common.config import load_config
from lsg.workloads.manager import action_refusals

gi = pytest.importorskip("gi")
try:
    gi.require_version("Gtk", "4.0")
except ValueError:
    pytest.skip("GTK 4 is not installed", allow_module_level=True)

from lsg.ui.layouts import column_count, flow_lines  # noqa: E402
from lsg.ui.pages import overview_alert  # noqa: E402


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    return load_config()


def run_gtk(code: str) -> None:
    preamble = (
        "import gi\n"
        "gi.require_version('Gtk', '4.0')\n"
        "from gi.repository import Gtk\n"
        "if not Gtk.init_check():\n"
        "    print('NO DISPLAY'); raise SystemExit(0)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-W", "error", "-c", preamble + code + "\nprint('RAN')\n"],
        capture_output=True, text=True, timeout=30, env=dict(os.environ),
    )
    assert proc.returncode == 0, proc.stderr
    if "NO DISPLAY" in proc.stdout:
        pytest.skip("no display for GTK")
    assert "RAN" in proc.stdout


@pytest.mark.parametrize(
    ("widths", "available", "expected"),
    [
        ([], 100, []),
        ([40, 40], 90, [[0, 1]]),
        ([40, 40], 89, [[0], [1]]),
        ([200, 30, 30], 100, [[0], [1, 2]]),
    ],
)
def test_flow_lines(widths, available, expected):
    assert flow_lines(widths, available, 10) == expected


@pytest.mark.parametrize(("available", "expected"), [(620, 3), (619, 1), (200, 1), (50, 1)])
def test_column_count_uses_only_allowed_steps(available, expected):
    assert column_count((3, 1), 200, available, 10) == expected


def reading(value):
    return {"value": value, "unit": "", "status": "OK"}


def disk(mountpoint, used, mode="rw", mounted=True):
    return reading({"mountpoint": mountpoint, "used_pct": used, "mode": mode, "mounted": mounted})


@pytest.mark.parametrize(
    ("readings", "expected"),
    [
        ({}, None),
        ({"cpu.temp_c": reading(50.0), "gpu.temp_c": reading(None), "fs.root.state": disk("/", 40.0)}, None),
        ({"cpu.temp_c": reading(120.0)}, ("CPU critical", "CRIT")),
        ({"cpu.temp_c": reading(120.0), "memory.used_pct": reading(99.9)}, ("CPU and RAM critical", "CRIT")),
        ({"fs.home.state": disk("/home", 10.0, mode="ro")}, ("Disk /home critical", "CRIT")),
        ({"fs.shared.state": disk("/mnt/shared", 99.9, mounted=False)}, None),
    ],
)
def test_overview_alert(cfg, readings, expected):
    assert overview_alert(readings, cfg) == expected


def test_overview_alert_names_only_the_worst_level(cfg):
    warm = reading(float(cfg["thresholds"]["cpu"]["warn_temp_c"]))
    assert overview_alert({"cpu.temp_c": warm}, cfg) == ("CPU high", "WARN")
    assert overview_alert({"cpu.temp_c": warm, "memory.used_pct": reading(99.9)}, cfg) == ("RAM critical", "CRIT")


def test_action_refusals_follow_the_config(cfg, tmp_path):
    path = tmp_path / "lsg" / "config.toml"
    path.parent.mkdir(exist_ok=True)
    path.unlink(missing_ok=True)
    assert all("Observe-Only" in why for why in action_refusals().values())

    path.write_text("[protection]\nobserve_only = false\n")
    refusals = action_refusals()
    assert refusals["signal"] is None
    assert refusals["unload"] and not refusals["unload"].startswith("Refused")

    path.write_text("[protection]\nobserve_only = false\n[workloads]\nallow_ollama_unload = true\n")
    assert action_refusals() == {"signal": None, "unload": None}


def test_default_css_has_no_fixed_text_sizes():
    css = resources.files("lsg.ui").joinpath("default.css").read_text()
    sizes = re.findall(r"font-size:\s*([^;]+);", css)
    assert sizes and all(size.endswith("rem") for size in sizes), sizes


def test_workload_buttons_follow_refusals_and_kill_asks_first():
    run_gtk("""
from lsg.ui.pages import WorkloadsPage

asked, sent, results = [], [], []
page = WorkloadsPage(
    lambda action, _msg: results.append(action()),
    lambda m: (True, m),
    lambda pid, force: (sent.append((pid, force)), (True, 'sent'))[1],
    confirm_kill=lambda pid, name, proceed: asked.append((pid, name, proceed)),
)

def show(refusals, name='ollama'):
    page.update({
        'readings': {'gpu.processes': {'value': [{'pid': 4121, 'name': name, 'type': 'C', 'mib': 100}]}},
        'workloads': {'ollama_models': [{'name': 'm', 'vram_mib': 100}]},
        'action_refusals': refusals,
    }, lambda *_: {'tag': 'LLM', 'protected': False})

def walk(w):
    yield w
    c = w.get_first_child()
    while c:
        yield from walk(c)
        c = c.get_next_sibling()

def buttons():
    return {w.get_label(): w for w in walk(page.root) if isinstance(w, Gtk.Button)}

show({'signal': 'Observe-Only Mode is on', 'unload': 'Observe-Only Mode is on'})
assert page.notice.get_visible() and 'Observe-Only' in page.notice_why.get_text()
for b in buttons().values():
    assert not b.get_sensitive() and 'Observe-Only' in b.get_tooltip_text()
    assert b.get_opacity() < 1 and not b.has_css_class('lsg-btn-danger')

show({'signal': None, 'unload': 'not allowed'})
assert page.notice_title.get_text() == 'Unload is turned off'
assert {k: b.get_sensitive() for k, b in buttons().items()} == {'Stop': True, 'Kill': True, 'Unload': False}

show({'signal': None, 'unload': None})
assert not page.notice.get_visible()
assert all(b.get_sensitive() for b in buttons().values())
tag = next(w for w in walk(page.root) if isinstance(w, Gtk.Label) and w.get_text() == 'LLM')
assert [c for c in tag.get_css_classes() if c.startswith('lsg-')] == ['lsg-badge']

buttons()['Kill'].emit('clicked')
assert asked[0][:2] == (4121, 'ollama') and sent == []
asked[0][2]()
assert sent == [(4121, True)]

# The PID now belongs to something else, so the old confirmation must not kill it
buttons()['Kill'].emit('clicked')
show({'signal': None, 'unload': None}, name='postgres')
asked[1][2]()
assert sent == [(4121, True)] and results[-1][0] is False
""")


def test_long_text_does_not_widen_pages():
    run_gtk("""
from lsg.ui.pages import EventsPage, OverviewPage, WorkloadsPage
from lsg.ui.widgets import TelemetryRow
from lsg.common.config import load_config

LONG = '/opt/models/' + 'x' * 440
def width(w):
    return w.measure(Gtk.Orientation.HORIZONTAL, -1)[0]

events = EventsPage(lambda *_: None)
events.update({'events': [{'id': 1, 'ts': '2026-12-20T09:00:00+00:00', 'severity': 'CRITICAL', 'category': LONG, 'message': LONG, 'data': {}}]})
work = WorkloadsPage(lambda *_: None, lambda *_: (True, ''), lambda *_: (True, ''))
work.update({
    'readings': {'gpu.processes': {'value': [{'pid': 1, 'name': LONG, 'type': 'C', 'mib': 1}]}},
    'workloads': {'ollama_models': [{'name': LONG, 'vram_mib': 1}],
                  'docker': {'available': True, 'containers': [{'id': '1', 'name': LONG, 'image': LONG, 'status': 'Up'}]},
                  'vms': {'available': True, 'vms': [LONG]}},
}, lambda *_: {'tag': 'Compute', 'protected': False})
row = TelemetryRow('Cmdline', long=True)
row.update(LONG, "OK")
found = {'events': width(events.root), 'work': width(work.root), 'overview': width(OverviewPage(load_config()).root), 'row': width(row)}
assert max(found.values()) <= 420, found
""")


def test_overview_ram_legend_matches_its_line():
    run_gtk("""
from lsg.ui.pages import OverviewPage
from lsg.common.config import load_config

def walk(w):
    yield w
    c = w.get_first_child()
    while c:
        yield from walk(c)
        c = c.get_next_sibling()

page = OverviewPage(load_config())
ram = next(w for w in walk(page.root) if isinstance(w, Gtk.Label) and w.get_text().startswith('RAM%'))
classes = [c for s in walk(ram.get_parent()) for c in s.get_css_classes()]
assert 'lsg-dot-steel' in classes, classes
""")
