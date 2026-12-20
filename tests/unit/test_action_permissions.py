"""Tests that config settings actually gate workload actions and drive the SysRq audit."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from unittest.mock import patch

import pytest

from lsg import cli
from lsg.common.config import load_config, save_user_config
from lsg.common.runner import CommandResult
from lsg.protection.audit import inspect_sysrq
from lsg.workloads.manager import request_ollama_unload, request_signal

ALLOW_SIGNAL = "[protection]\nobserve_only = false\n"
ALLOW_ALL = ALLOW_SIGNAL + "[workloads]\nallow_ollama_unload = true\n"


@pytest.fixture
def user_config(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    path = tmp_path / "lsg" / "config.toml"
    path.parent.mkdir()
    return path


@pytest.fixture
def raw_signal():
    with patch("lsg.workloads.manager.signal_process", return_value=(True, "sent")) as m:
        yield m


@pytest.fixture
def raw_unload():
    with patch("lsg.workloads.manager.unload_ollama_model", return_value=(True, "unloaded")) as m:
        yield m


def test_defaults_refuse_every_action(user_config, raw_signal, raw_unload):
    for ok, msg in (request_signal(4242), request_signal(4242, True), request_ollama_unload("m")):
        assert ok is False
        assert "Observe-Only" in msg
    raw_signal.assert_not_called()
    raw_unload.assert_not_called()


def test_signal_allowed_once_observe_only_is_off(user_config, raw_signal):
    user_config.write_text(ALLOW_SIGNAL)
    assert request_signal(4242, True) == (True, "sent")
    raw_signal.assert_called_once_with(4242, True)


@pytest.mark.parametrize(
    ("toml", "expected"),
    [
        (ALLOW_SIGNAL, "not allowed"),
        ("[workloads]\nallow_ollama_unload = true\n", "Observe-Only"),
    ],
)
def test_unload_needs_both_settings(user_config, raw_unload, toml, expected):
    user_config.write_text(toml)
    ok, msg = request_ollama_unload("m")
    assert ok is False
    assert expected in msg
    raw_unload.assert_not_called()


def test_unload_allowed_with_both_settings(user_config, raw_unload):
    user_config.write_text(ALLOW_ALL)
    assert request_ollama_unload("m") == (True, "unloaded")
    raw_unload.assert_called_once_with("m")


def test_saved_change_applies_to_next_action(user_config, raw_signal):
    cfg = load_config()
    cfg["protection"]["observe_only"] = False
    save_user_config(cfg)
    assert request_signal(4242)[0] is True
    cfg["protection"]["observe_only"] = True
    save_user_config(cfg)
    assert request_signal(4242)[0] is False
    raw_signal.assert_called_once()


def test_broken_config_refuses_actions(user_config, raw_signal):
    user_config.write_text(ALLOW_SIGNAL + "made_up_key = 1\n")
    ok, msg = request_signal(4242)
    assert ok is False
    assert "config error" in msg
    raw_signal.assert_not_called()


def test_retired_keys_still_load_and_are_dropped_on_save(user_config):
    user_config.write_text("[workloads]\nallow_gpu_power_limit = true\ndocker_allowlist = ['a']\n")
    cfg = load_config()
    assert cfg["workloads"] == {"allow_ollama_unload": False}
    cfg["workloads"]["docker_allowlist"] = []
    save_user_config(cfg)
    assert "docker_allowlist" not in user_config.read_text()


@pytest.mark.parametrize(
    ("value", "target", "met", "reisub"),
    [
        (244, 244, True, True),
        (176, 244, False, False),
        (176, 176, True, False),
        (1, 176, True, True),
        (0, 0, True, False),
        (244, 0, False, True),
        (244, 1, False, True),
        (1, 1, True, True),
    ],
)
def test_sysrq_audit_uses_configured_target(tmp_path, value, target, met, reisub):
    (tmp_path / "sys/kernel").mkdir(parents=True)
    (tmp_path / "sys/kernel/sysrq").write_text(f"{value}\n")
    with patch("lsg.protection.audit.run_command", return_value=CommandResult(("x",), 1, "", "", False, 1)):
        info = inspect_sysrq(proc_root=tmp_path, target=target)
    assert (info["target"], info["target_met"], info["reisub_ready"]) == (target, met, reisub)


def test_doctor_uses_configured_target_and_survives_broken_config(user_config, capsys):
    with patch("lsg.cli.snapshot_workloads", return_value={}):
        user_config.write_text("[protection]\ntarget_sysrq = 176\n")
        assert cli.main(["doctor"]) == 0
        assert json.loads(capsys.readouterr().out)["protection"]["sysrq"]["target"] == 176

        user_config.write_text("[protection]\ntarget_sysrq = 9999\n")
        assert cli.main(["doctor"]) == 0
        out = capsys.readouterr()
        assert json.loads(out.out)["protection"]["sysrq"]["target"] == 244
        assert "Config error" in out.err


def test_dashboard_buttons_settings_and_labels(user_config):
    """Click the real Kill/Unload buttons, before and after saving through the Settings page."""
    code = """
from unittest.mock import patch
import gi
gi.require_version('Gtk', '4.0')
from gi.repository import Gtk
if not Gtk.init_check():
    raise SystemExit(0)
from lsg.common.config import load_config
from lsg.ui import dashboard
from lsg.ui.pages import SettingsPage, WorkloadsPage, sysrq_status

def buttons(w):
    found = {}
    child = w.get_first_child()
    while child:
        if isinstance(child, Gtk.Button):
            found[child.get_label()] = child
        found.update(buttons(child))
        child = child.get_next_sibling()
    return found

# The dashboard must only be able to reach the guarded versions
assert not hasattr(dashboard, 'signal_process') and not hasattr(dashboard, 'unload_ollama_model')

results = []
page = WorkloadsPage(lambda fn, label: results.append(fn()), dashboard.request_ollama_unload, dashboard.request_signal,
                     confirm_kill=lambda pid, name, proceed: proceed())
page.update(
    {'workloads': {'ollama_models': [{'name': 'm', 'vram_mib': 10}]},
     'readings': {'gpu.processes': {'value': [{'pid': 4242, 'name': 'x', 'type': 'C', 'mib': 1}], 'status': 'OK'}}},
    lambda pid, name, ptype: {'tag': 'GPU', 'protected': False},
)
b = buttons(page.root)
with patch('lsg.workloads.manager.signal_process', return_value=(True, 'sent')) as sig, \\
     patch('lsg.workloads.manager.unload_ollama_model', return_value=(True, 'unloaded')) as unl:
    for name in ('Stop', 'Kill', 'Unload'):
        b[name].emit('clicked')
    assert [ok for ok, _ in results] == [False] * 3, results
    assert not sig.called and not unl.called

    st = SettingsPage(load_config(), lambda cfg, msg: None)
    st.sw_observe.set_active(False)
    st.sw_ollama_unload.set_active(True)
    st._handle_save()
    results.clear()
    for name in ('Stop', 'Kill', 'Unload'):
        b[name].emit('clicked')
    assert [ok for ok, _ in results] == [True] * 3, results
    assert sig.call_count == 2 and unl.call_count == 1

assert sysrq_status({'value': 244, 'target': 244, 'target_met': True, 'reisub_ready': True}) == ('REISUB Ready', 'OK')
assert sysrq_status({'value': 176, 'target': 176, 'target_met': True, 'reisub_ready': False}) == ('SysRq 176 (target met)', 'OK')
assert sysrq_status({'value': 16, 'target': 176, 'target_met': False, 'reisub_ready': False}) == ('SysRq 16 (target 176)', 'WARN')
print('RAN')
"""
    proc = subprocess.run(
        [sys.executable, "-W", "error", "-c", code],
        capture_output=True, text=True, timeout=20, env=dict(os.environ),
    )
    assert proc.returncode == 0, proc.stderr
