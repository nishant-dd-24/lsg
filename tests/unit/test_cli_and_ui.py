"""Unit tests for CLI, protection audit edge cases, and PyGI warning-free imports."""
from __future__ import annotations

import json
import subprocess
import sys
from unittest.mock import patch

from lsg import cli
from lsg.common.runner import CommandResult
from lsg.protection.audit import inspect_ntfs_shared, inspect_sysrq, run_protection_audit


def test_inspect_sysrq_ignores_comments_and_uses_last_override(tmp_path):
    proc = tmp_path / "proc"
    (proc / "sys/kernel").mkdir(parents=True)
    (proc / "sys/kernel/sysrq").write_text("244\n")

    sysctl_out = (
        "# /usr/lib/sysctl.d/10-magic-sysrq.conf\n"
        "# kernel.sysrq = 0\n"
        "kernel.sysrq = 176\n"
        "# /etc/sysctl.d/99-lsg-sysrq.conf\n"
        "kernel.sysrq = 244\n"
    )
    res = CommandResult(("systemd-analyze", "cat-config", "sysctl.d"), 0, sysctl_out, "", False, 10)
    with patch("lsg.protection.audit.run_command", return_value=res):
        info = inspect_sysrq(proc_root=proc)
    assert info["value"] == 244
    assert info["reisub_ready"] is True
    assert info["persistent_source"] == "/etc/sysctl.d/99-lsg-sysrq.conf (kernel.sysrq = 244)"


def test_inspect_ntfs_shared_detects_dirty_log(tmp_path):
    mi = tmp_path / "mountinfo"
    mi.write_text("99 28 259:5 / /mnt/shared rw,nosuid shared:2 - ntfs3 /dev/nvme0n1p5 rw\n")
    res = CommandResult(("journalctl",), 0, "ntfs3: nvme0n1p5: volume is dirty\n", "", False, 10)
    with patch("lsg.protection.audit.run_command", return_value=res):
        info = inspect_ntfs_shared("/mnt/shared", mountinfo_path=mi)
    assert info["mounted"] is True
    assert info["dirty_warning"] is True


def test_run_protection_audit_accepts_mountinfo_path(tmp_path):
    proc = tmp_path / "proc"
    (proc / "sys/kernel").mkdir(parents=True)
    (proc / "sys/kernel/sysrq").write_text("176\n")
    (proc / "sys/vm").mkdir(parents=True)
    (proc / "sys/vm/dirty_expire_centisecs").write_text("3000\n")
    (proc / "sys/vm/dirty_writeback_centisecs").write_text("500\n")
    mi = tmp_path / "mountinfo"
    mi.write_text("")
    with patch("lsg.protection.audit.run_command", return_value=CommandResult(("x",), 1, "", "", False, 1)):
        audit = run_protection_audit(proc_root=proc, mountinfo_path=mi)
    assert audit["sysrq"]["value"] == 176
    assert audit["ntfs_shared"]["mounted"] is False


def test_cli_config_status_and_export_isolated(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    bad_cfg = tmp_path / "bad.toml"
    bad_cfg.write_text("[thresholds.memory]\nwarn_used_pct = 95\ncrit_used_pct = 80\n")
    assert cli.main(["config", "check", "--config", str(bad_cfg)]) == 2
    assert cli.main(["daemon", "--config", str(bad_cfg)]) == 2

    # Offline status reads isolated tmp state DB
    assert cli.main(["status"]) == 0
    out_status = json.loads(capsys.readouterr().out)
    assert out_status["daemon_running"] is False

    # Export writes only to tmp_path
    out_file = tmp_path / "out" / "report.json"
    with patch("lsg.cli.run_protection_audit", return_value={"sysrq": {}, "writeback": {}, "ntfs_shared": {}}), \
         patch("lsg.cli.snapshot_workloads", return_value={"ollama_models": [], "docker": {}, "vms": {}}):
        assert cli.main(["export", "--out", str(out_file)]) == 0
    exported = json.loads(out_file.read_text())
    assert "exported_at" in exported


def test_ui_modules_import_without_pygi_warnings():
    """Verify GTK4 dashboard/charts/widgets/pages and GTK3 tray import with zero warnings."""
    for mod in ("lsg.ui.charts", "lsg.ui.widgets", "lsg.ui.pages", "lsg.ui.dashboard", "lsg.ui.tray"):
        proc = subprocess.run(
            [sys.executable, "-W", "error", "-c", f"import {mod}"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert proc.returncode == 0, f"Unexpected warning/error importing {mod}:\n{proc.stderr}"


def test_ui_css_and_cairo_charts_render_cleanly():
    """Verify default.css parses cleanly in GTK4 and Cairo charts render without error."""
    code = (
        "from pathlib import Path\n"
        "import cairo\n"
        "import gi\n"
        "gi.require_version('Gtk', '4.0')\n"
        "from gi.repository import Gtk\n"
        "from lsg.ui.charts import SparklineChart, MultiSeriesChart, ChartSeries, RGB_CRIMSON, RGB_OK\n"
        "if not Gtk.init_check():\n"
        "    raise SystemExit(0)\n"
        "p = Gtk.CssProvider()\n"
        "errs = []\n"
        "p.connect('parsing-error', lambda _p, s, e: errs.append(e.message))\n"
        "p.load_from_path('src/lsg/ui/default.css')\n"
        "assert not errs, errs\n"
        "surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 320, 120)\n"
        "cr = cairo.Context(surf)\n"
        "sp = SparklineChart(warn_threshold=80, crit_threshold=90)\n"
        "sp._on_draw(sp, cr, 320, 120)\n"
        "sp.set_series([40, 55, 82, 93])\n"
        "sp._on_draw(sp, cr, 320, 120)\n"
        "ms = MultiSeriesChart()\n"
        "ms._on_draw(ms, cr, 320, 120)\n"
        "ms.set_series_list([ChartSeries('CPU', [40, 50, 60], RGB_CRIMSON, fill=True), ChartSeries('Util', [10, 20, 30], RGB_OK)])\n"
        "ms._on_draw(ms, cr, 320, 120)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-W", "error", "-c", code],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, f"UI CSS/Cairo test failed:\n{proc.stderr}"


def test_ui_pages_update_in_place_without_errors():
    """Verify persistent page controllers instantiate and update cleanly with sample telemetry."""
    code = (
        "import gi\n"
        "gi.require_version('Gtk', '4.0')\n"
        "from gi.repository import Gtk\n"
        "if not Gtk.init_check():\n"
        "    raise SystemExit(0)\n"
        "from lsg.common.config import load_config\n"
        "from lsg.ui.pages import OverviewPage, HardwarePage, ProtectionPage, WorkloadsPage, RecoveryPage, EventsPage, SettingsPage\n"
        "cfg = load_config()\n"
        "data = {\n"
        "  'daemon_up': True, 'paused': False,\n"
        "  'readings': {\n"
        "    'cpu.temp_c': {'value': 58.0, 'status': 'OK', 'unit': '°C'},\n"
        "    'cpu.util_pct': {'value': 8.2, 'status': 'OK', 'unit': '%'},\n"
        "    'gpu.temp_c': {'value': None, 'status': 'SUSPENDED', 'unit': '°C'},\n"
        "    'memory.used_pct': {'value': 42.0, 'status': 'OK', 'unit': '%'},\n"
        "    'memory.used_gib': {'value': 6.4, 'status': 'OK', 'unit': 'GiB'},\n"
        "    'memory.total_gib': {'value': 15.3, 'status': 'OK', 'unit': 'GiB'},\n"
        "    'nvme.temp_c': {'value': 45.0, 'status': 'OK', 'unit': '°C'},\n"
        "    'system.load_1m': {'value': 0.5, 'status': 'OK', 'unit': ''},\n"
        "    'system.uptime_sec': {'value': 3660, 'status': 'OK', 'unit': 's'},\n"
        "    'fs.root.state': {'value': {'mountpoint': '/', 'mounted': True, 'fstype': 'ext4', 'mode': 'rw', 'used_pct': 22.8, 'free_gib': 459.0}, 'status': 'OK'},\n"
        "    'services.summary': {'value': {'ollama': 'active', 'docker': 'inactive'}, 'status': 'OK'},\n"
        "    'gpu.processes': {'value': [{'pid': 100, 'name': 'gnome-shell', 'type': 'G', 'mib': 1}], 'status': 'OK'},\n"
        "  },\n"
        "  'series': {'cpu.temp_c': [{'ts': 't1', 'value': 55.0, 'status': 'OK'}, {'ts': 't2', 'value': 58.0, 'status': 'OK'}]},\n"
        "  'events': [{'id': 1, 'ts': '2026-11-24T21:00:00+00:00', 'severity': 'INFO', 'category': 'daemon', 'message': 'started'}],\n"
        "  'recovery': None,\n"
        "  'audit': {'sysrq': {'value': 176, 'flags': ['sync(S)'], 'persistent_source': 'test', 'reisub_ready': False}, 'writeback': {'dirty_expire_sec': 30.0, 'dirty_writeback_sec': 5.0}, 'ntfs_shared': {'mounted': True, 'fstype': 'ntfs3', 'mode': 'rw', 'dirty_warning': False}},\n"
        "  'workloads': {'ollama_models': [], 'docker': {'available': False, 'containers': []}, 'vms': {'available': False, 'vms': []}},\n"
        "}\n"
        "ov = OverviewPage(cfg); ov.update(data, cfg); ov.update(data, cfg)\n"
        "hw = HardwarePage(cfg); hw.update(data, cfg); hw.update(data, cfg)\n"
        "pr = ProtectionPage(); pr.update(data); pr.update(data)\n"
        "wk = WorkloadsPage(lambda f, l: None, lambda m: (True, ''), lambda p, f: (True, '')); wk.update(data, lambda p, n, t: {'tag': 'Graphics', 'protected': True})\n"
        "rc = RecoveryPage(); rc.update(data)\n"
        "ev = EventsPage(lambda: None); ev.update(data)\n"
        "st = SettingsPage(cfg, lambda c, m: None)\n"
        "assert st.collect_config()['protection']['observe_only'] == cfg['protection']['observe_only']\n"
    )
    proc = subprocess.run(
        [sys.executable, "-W", "error", "-c", code],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, f"Page update test failed:\n{proc.stderr}"


def test_ui_micro_animations_easing_and_zero_idle_cpu():
    """Verify 200ms chart/progress easing, hidden/unmapped snapping, and timer cleanup."""
    code = (
        "from unittest.mock import patch\n"
        "import gi\n"
        "gi.require_version('Gtk', '4.0')\n"
        "gi.require_version('GLib', '2.0')\n"
        "from gi.repository import GLib, Gtk\n"
        "if not Gtk.init_check():\n"
        "    raise SystemExit(0)\n"
        "from lsg.ui.charts import SparklineChart, MultiSeriesChart, ChartSeries, RGB_CRIMSON, ease_out_cubic, align_series, interpolate_series\n"
        "from lsg.ui.widgets import AnimatedProgressBar\n"
        "assert ease_out_cubic(0.0) == 0.0\n"
        "assert ease_out_cubic(1.0) == 1.0\n"
        "assert 0.8 < ease_out_cubic(0.5) < 0.95\n"
        "assert align_series([10.0, 20.0, 30.0], [20.0, 30.0, 40.0]) == [20.0, 30.0, 30.0]\n"
        "assert interpolate_series([0.0, 10.0], [10.0, 20.0], 0.5) == [5.0, 15.0]\n"
        "# Unmapped widgets must snap immediately with zero timer scheduled\n"
        "sp = SparklineChart()\n"
        "sp.set_series([40.0, 50.0])\n"
        "sp.set_series([50.0, 60.0])\n"
        "assert sp._anim_id is None\n"
        "assert sp._values == [50.0, 60.0]\n"
        "# Simulated mapped tick progression stops cleanly at >= 200ms\n"
        "with patch.object(sp, 'get_mapped', return_value=True), patch.object(GLib, 'get_monotonic_time', side_effect=[1_000_000, 1_100_000, 1_250_000]):\n"
        "    sp.set_series([60.0, 80.0])\n"
        "    assert sp._anim_id is not None\n"
        "    assert sp._step_animation() is True\n"
        "    assert sp._values[-1] > 70.0 and sp._values[-1] < 80.0\n"
        "    assert sp._step_animation() is False\n"
        "    assert sp._anim_id is None\n"
        "    assert sp._values == [60.0, 80.0]\n"
        "# ProgressBar easing + unmap cancellation\n"
        "bar = AnimatedProgressBar()\n"
        "bar.set_animated(0.2, 'OK')\n"
        "assert bar._anim_id is None\n"
        "with patch.object(bar, 'get_mapped', return_value=True), patch.object(GLib, 'get_monotonic_time', side_effect=[2_000_000, 2_100_000]):\n"
        "    bar.set_animated(0.8, 'WARN')\n"
        "    assert bar._anim_id is not None\n"
        "    assert bar._step() is True\n"
        "    assert 0.5 < bar.get_fraction() < 0.8\n"
        "    bar.cancel_animation()\n"
        "    assert bar._anim_id is None\n"
        "    assert abs(bar.get_fraction() - 0.8) < 1e-6\n"
        "ms = MultiSeriesChart()\n"
        "ms.set_series_list([ChartSeries('CPU', [40.0, 50.0], RGB_CRIMSON)])\n"
        "assert ms._anim_id is None\n"
    )
    proc = subprocess.run(
        [sys.executable, "-W", "error", "-c", code],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, f"Animation test failed:\n{proc.stderr}"


def test_ui_tray_and_dashboard_headless_degrade_cleanly():
    """Verify tray and dashboard return exit code 1 cleanly when display is absent."""
    tray_code = (
        "from unittest.mock import patch\n"
        "from lsg.ui import tray\n"
        "with patch.object(tray.Gtk, 'init_check', return_value=(False, [])):\n"
        "    raise SystemExit(tray.run_tray())\n"
    )
    dash_code = (
        "from unittest.mock import patch\n"
        "from lsg.ui import dashboard\n"
        "with patch.object(dashboard.Gtk, 'init_check', return_value=False):\n"
        "    raise SystemExit(dashboard.run_dashboard())\n"
    )
    for code in (tray_code, dash_code):
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert proc.returncode == 1, f"Expected exit code 1, got {proc.returncode}: {proc.stderr}"


def test_packaging_svg_icons_valid_and_tray_state_logic(tmp_path):
    """Verify SVG vector icons and tray health/fallback icon resolution."""
    import xml.etree.ElementTree as ET
    from pathlib import Path

    icons_dir = Path("packaging/icons")
    expected_specs = {
        "lsg.svg": ("0 0 64 64", ("#181A20", "#8C2434", "#ECEEF2")),
        "lsg-tray-ok.svg": ("0 0 24 24", ("#ECEEF2",)),
        "lsg-tray-warn.svg": ("0 0 24 24", ("#E0A458",)),
        "lsg-tray-crit.svg": ("0 0 24 24", ("#E04F5F",)),
        "lsg-tray-paused.svg": ("0 0 24 24", ("#6E7687",)),
    }
    for fname, (vbox, colors) in expected_specs.items():
        p = icons_dir / fname
        assert p.is_file(), f"Missing {p}"
        txt = p.read_text()
        root = ET.fromstring(txt)
        assert root.attrib.get("viewBox") == vbox
        for col in colors:
            assert col in txt

    tray_code = (
        "from pathlib import Path\n"
        "from unittest.mock import MagicMock\n"
        "from lsg.ui.tray import evaluate_tray_health, resolve_tray_icon, FALLBACK_ICON\n"
        "assert evaluate_tray_health(None) == 'paused'\n"
        "assert evaluate_tray_health({'paused': True, 'readings': {}}) == 'paused'\n"
        "assert evaluate_tray_health({'paused': False, 'readings': {'cpu.temp_c': {'value': 55.0, 'status': 'OK'}}}) == 'ok'\n"
        "assert evaluate_tray_health({'paused': False, 'readings': {'cpu.temp_c': {'value': 84.0, 'status': 'OK'}}}) == 'warn'\n"
        "assert evaluate_tray_health({'paused': False, 'readings': {'cpu.temp_c': {'value': 95.0, 'status': 'OK'}}}) == 'crit'\n"
        "assert evaluate_tray_health({'paused': False, 'readings': {'fs.mnt_shared.state': {'status': 'OK', 'value': {'mode': 'ro', 'used_pct': 10}}}}) == 'crit'\n"
        "t_has = MagicMock(); t_has.has_icon.return_value = True\n"
        "assert resolve_tray_icon('warn', icon_theme=t_has) == ('lsg-tray-warn', None)\n"
        "t_none = MagicMock(); t_none.has_icon.return_value = False\n"
        "name, path = resolve_tray_icon('crit', icon_theme=t_none, local_icons_dir=Path('packaging/icons'))\n"
        "assert name == 'lsg-tray-crit' and path is not None\n"
        f"assert resolve_tray_icon('ok', icon_theme=t_none, local_icons_dir=Path({repr(str(tmp_path))})) == (FALLBACK_ICON, None)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-W", "error", "-c", tray_code],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, f"Tray icon test failed:\n{proc.stderr}"
