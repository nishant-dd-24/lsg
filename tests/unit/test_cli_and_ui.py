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


def test_headless_imports_zero_gi_or_gtk():
    """Verify CLI, common client, daemon, and collectors import cleanly without gi/Gtk."""
    code = (
        "import sys\n"
        "import lsg.cli, lsg.common.client, lsg.daemon.service, lsg.collectors.system\n"
        "assert 'gi' not in sys.modules, list(sys.modules)\n"
        "assert 'gi.repository.Gtk' not in sys.modules\n"
    )
    proc = subprocess.run(
        [sys.executable, "-W", "error", "-c", code],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, f"Headless import failed:\n{proc.stderr}"


def test_cli_socket_flag_and_subcommands(tmp_path, monkeypatch, capsys):
    import os
    from lsg.storage.db import Storage

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("LSG_SOCKET", raising=False)

    # Seed isolated Storage events for offline fallback tests
    with Storage() as st:
        st.record_event("daemon", "INFO", "started")
        st.record_event("gpu_wake", "INFO", "dGPU woke", metric="gpu.runtime_status", data={"culprits": [{"pid": 777}]})

    # 1. --socket works both before and after subcommand, and restores LSG_SOCKET afterward
    seen_env = {}

    def fake_query(cmd, extra=None, **_kw):
        seen_env["LSG_SOCKET"] = os.environ.get("LSG_SOCKET")
        if cmd == "status":
            return {"ok": True, "tier": 0, "scopes": [], "readings": {}, "deep": None}
        return None

    with patch("lsg.cli.query_daemon", side_effect=fake_query):
        assert cli.main(["--socket", "/tmp/ssh-a.sock", "status"]) == 0
        assert seen_env["LSG_SOCKET"] == "/tmp/ssh-a.sock"
        assert "LSG_SOCKET" not in os.environ
        capsys.readouterr()

        assert cli.main(["status", "--socket", "/tmp/ssh-b.sock"]) == 0
        assert seen_env["LSG_SOCKET"] == "/tmp/ssh-b.sock"
        assert "LSG_SOCKET" not in os.environ
        capsys.readouterr()

    # 2. lsg status --deep subscribes Tier 2 (hardware, tasks) and unsubscribes tier 0 on exit
    calls = []

    def fake_deep_query(cmd, extra=None, **_kw):
        calls.append((cmd, extra))
        if cmd == "subscribe" and extra and extra.get("tier") == 2:
            return {"ok": True, "tier": 2, "scopes": ["hardware", "tasks"]}
        if cmd == "subscribe" and extra and extra.get("tier") == 0:
            return {"ok": True, "tier": 0, "scopes": []}
        if cmd == "status":
            has_sub = any(c == "subscribe" and e.get("tier") == 2 for c, e in calls)
            if has_sub:
                return {
                    "ok": True,
                    "tier": 2,
                    "scopes": ["hardware", "tasks"],
                    "readings": {},
                    "deep": {"tier": 2, "scopes": ["hardware", "tasks"], "cores": [], "cpus": []},
                }
            return {"ok": True, "tier": 0, "scopes": [], "readings": {}, "deep": None}
        return None

    with patch("lsg.cli.query_daemon", side_effect=fake_deep_query):
        assert cli.main(["status", "--deep"]) == 0
    deep_out = json.loads(capsys.readouterr().out)
    assert deep_out["daemon_running"] is True
    assert deep_out["deep"]["scopes"] == ["hardware", "tasks"]
    assert any(c == "subscribe" and e.get("tier") == 2 and e.get("scopes") == ["hardware", "tasks"] for c, e in calls)
    assert calls[-1][0] == "subscribe" and calls[-1][1]["tier"] == 0

    # 3. lsg inspect <pid>: daemon path + offline fallback + invalid PID
    with patch("lsg.cli.query_daemon", return_value={"ok": True, "pid": 4242, "identity": {"comm": "demo"}}):
        assert cli.main(["inspect", "4242"]) == 0
    insp_live = json.loads(capsys.readouterr().out)
    assert insp_live["identity"]["comm"] == "demo"

    with patch("lsg.cli.query_daemon", return_value=None):
        assert cli.main(["inspect", str(os.getpid())]) == 0
        insp_self = json.loads(capsys.readouterr().out)
        assert insp_self["ok"] is True
        assert insp_self["pid"] == os.getpid()

        assert cli.main(["inspect", "999999999"]) == 1
        insp_miss = json.loads(capsys.readouterr().out)
        assert insp_miss["ok"] is False

    # 4. lsg events --category gpu_wake (offline fallback + live daemon)
    with patch("lsg.cli.query_daemon", return_value=None):
        assert cli.main(["events", "--category", "gpu_wake", "--limit", "5"]) == 0
    ev_off = json.loads(capsys.readouterr().out)
    assert ev_off["daemon_running"] is False
    assert ev_off["count"] == 1
    assert ev_off["events"][0]["category"] == "gpu_wake"

    live_events = [
        {"id": 1, "category": "daemon", "severity": "INFO", "message": "boot"},
        {"id": 2, "category": "gpu_wake", "severity": "INFO", "message": "wake"},
    ]
    with patch("lsg.cli.query_daemon", return_value={"ok": True, "events": live_events}):
        assert cli.main(["events", "--category", "gpu_wake"]) == 0
    ev_on = json.loads(capsys.readouterr().out)
    assert ev_on["daemon_running"] is True
    assert ev_on["count"] == 1
    assert ev_on["events"][0]["id"] == 2

    # 5. lsg watch --count 1 --jsonl emits one compact JSON line & unsubscribes tier 0
    watch_calls = []

    def fake_watch_query(cmd, extra=None, **_kw):
        watch_calls.append((cmd, extra))
        if cmd == "subscribe":
            return {"ok": True, "tier": extra["tier"], "scopes": extra.get("scopes", [])}
        if cmd == "status":
            return {
                "ok": True,
                "tier": 2,
                "scopes": ["hardware", "tasks"],
                "paused": False,
                "poll_interval_sec": 1.0,
                "readings": {"cpu.temp_c": {"value": 55.0, "status": "OK"}},
                "deep": {"tier": 2, "scopes": ["hardware", "tasks"], "cores": [], "cpus": []},
            }
        return None

    with patch("lsg.cli.query_daemon", side_effect=fake_watch_query):
        assert cli.main(["watch", "--interval", "0.2", "--tier", "2", "--scopes", "hardware,tasks", "--jsonl", "--count", "1"]) == 0
    watch_lines = capsys.readouterr().out.strip().splitlines()
    assert len(watch_lines) == 1
    watch_obj = json.loads(watch_lines[0])
    assert watch_obj["tier"] == 2
    assert watch_obj["deep"]["scopes"] == ["hardware", "tasks"]
    assert watch_calls[0][0] == "subscribe" and watch_calls[0][1]["tier"] == 2
    assert watch_calls[-1][0] == "subscribe" and watch_calls[-1][1]["tier"] == 0

    # 6. lsg watch handles KeyboardInterrupt (SIGINT) cleanly & unsubscribes tier 0
    sigint_calls = []

    def fake_watch_sigint(cmd, extra=None, **_kw):
        sigint_calls.append((cmd, extra))
        if cmd == "subscribe":
            return {"ok": True, "tier": extra["tier"], "scopes": extra.get("scopes", [])}
        if cmd == "status":
            raise KeyboardInterrupt
        return None

    with patch("lsg.cli.query_daemon", side_effect=fake_watch_sigint):
        assert cli.main(["watch", "--tier", "1"]) == 0
    assert sigint_calls[0][0] == "subscribe" and sigint_calls[0][1]["tier"] == 1
    assert sigint_calls[-1][0] == "subscribe" and sigint_calls[-1][1]["tier"] == 0


def test_cli_history_boots_procs_trace_and_procmon(tmp_path, monkeypatch, capsys):
    from datetime import datetime, timedelta, timezone
    from lsg.storage.db import Storage

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    now = datetime.now(timezone.utc)
    t_start = (now - timedelta(hours=2)).isoformat()
    t_mid = (now - timedelta(hours=1)).isoformat()
    t_end = (now - timedelta(minutes=30)).isoformat()

    with Storage() as st:
        st.upsert_boot_session("boot-cli-1", started_at=t_start, kernel="7.0.0")
        st.upsert_process_instances([
            {
                "boot_id": "boot-cli-1", "pid": 100, "start_ticks": 10, "ppid": 1, "uid": 1000,
                "comm": "systemd", "exe": "/lib/systemd/systemd", "cmdline": "/lib/systemd/systemd --user",
                "cgroup_unit": "init.scope", "started_at": t_start,
            },
            {
                "boot_id": "boot-cli-1", "pid": 404, "start_ticks": 88, "ppid": 100, "uid": 1000,
                "comm": "ollama", "exe": "/usr/local/bin/ollama", "cmdline": "ollama serve --port 11434",
                "cgroup_unit": "ollama.service", "started_at": t_mid, "ended_at": t_end, "exit_code": 0,
                "peak_rss_kib": 131072, "thread_peak": 6,
            },
        ])
        st.record_process_samples([
            {"boot_id": "boot-cli-1", "pid": 404, "start_ticks": 88, "ts": t_mid, "state": "R", "cpu_pct": 14.0, "rss_kib": 131072, "num_threads": 6},
        ])

    # Offline Storage fallback
    with patch("lsg.cli.query_daemon", return_value=None):
        assert cli.main(["history", "boots", "--limit", "10"]) == 0
        boots_off = json.loads(capsys.readouterr().out)
        assert boots_off["daemon_running"] is False
        assert boots_off["boot_sessions"][0]["boot_id"] == "boot-cli-1"
        assert boots_off["boot_sessions"][0]["process_count"] == 2

        assert cli.main([
            "history", "procs", "--boot", "boot-cli-1", "--comm", "olla",
            "--cmdline", "11434", "--cgroup", "ollama.service", "--since", "24h", "--limit", "50",
        ]) == 0
        procs_off = json.loads(capsys.readouterr().out)
        assert procs_off["daemon_running"] is False
        assert procs_off["count"] == 1
        assert procs_off["processes"][0]["pid"] == 404

        assert cli.main(["history", "trace", "404", "--boot", "boot-cli-1", "--start-ticks", "88"]) == 0
        trace_off = json.loads(capsys.readouterr().out)
        assert trace_off["daemon_running"] is False
        assert trace_off["instance"]["comm"] == "ollama"
        assert trace_off["parent"]["pid"] == 100
        assert len(trace_off["samples"]) == 1

        assert cli.main(["history", "trace", "999999", "--boot", "boot-cli-1"]) == 1
        trace_miss = json.loads(capsys.readouterr().out)
        assert trace_miss["ok"] is False

    # Daemon-connected path
    def fake_hist_query(cmd, extra=None, **_kw):
        if cmd == "boot_sessions":
            return {"ok": True, "boot_sessions": [{"boot_id": "boot-live", "process_count": 5}]}
        if cmd == "process_history":
            return {"ok": True, "processes": [{"boot_id": "boot-live", "pid": 55, "comm": "python3"}], "count": 1}
        if cmd == "process_timeline":
            return {"ok": True, "boot_id": "boot-live", "pid": 55, "instance": {"pid": 55, "comm": "python3"}, "parent": None, "children": [], "samples": [], "overlapping_events": []}
        return None

    with patch("lsg.cli.query_daemon", side_effect=fake_hist_query):
        assert cli.main(["history", "boots"]) == 0
        assert json.loads(capsys.readouterr().out)["daemon_running"] is True

        assert cli.main(["history", "procs", "--since", "7d"]) == 0
        assert json.loads(capsys.readouterr().out)["processes"][0]["pid"] == 55

        assert cli.main(["history", "trace", "55"]) == 0
        assert json.loads(capsys.readouterr().out)["instance"]["comm"] == "python3"

    # lsg procmon --socket wiring & permission error handling
    async def _noop_serve():
        return None

    with patch("lsg.cli.ProcmonService") as mock_pm_cls:
        mock_pm_cls.return_value.serve = _noop_serve
        assert cli.main(["procmon", "--socket", "/tmp/pm-test.sock", "--sample-interval", "30"]) == 0
        assert mock_pm_cls.call_args.kwargs["socket_path"].as_posix() == "/tmp/pm-test.sock"
        assert mock_pm_cls.call_args.kwargs["sample_interval_sec"] == 30.0

    async def _perm_err_serve():
        raise PermissionError("Operation not permitted")

    with patch("lsg.cli.ProcmonService") as mock_pm_cls:
        mock_pm_cls.return_value.serve = _perm_err_serve
        assert cli.main(["procmon", "--socket", "/tmp/pm-test.sock"]) == 1


def test_ui_modules_import_without_pygi_warnings():
    """Verify GTK4 dashboard/charts/widgets/pages/inspector and GTK3 tray import with zero warnings."""
    for mod in ("lsg.ui.palette", "lsg.ui.charts", "lsg.ui.widgets", "lsg.ui.pages", "lsg.ui.inspector", "lsg.ui.dashboard", "lsg.ui.tray"):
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
        "from lsg.ui.charts import SparklineChart, MultiSeriesChart, ChartSeries\n"
        "from lsg.ui.palette import active, css\n"
        "if not Gtk.init_check():\n"
        "    raise SystemExit(0)\n"
        "pal_p = Gtk.CssProvider()\n"
        "errs = []\n"
        "pal_p.connect('parsing-error', lambda _p, s, e: errs.append(e.message))\n"
        "pal_css = css(active())\n"
        "if hasattr(pal_p, 'load_from_string'):\n"
        "    pal_p.load_from_string(pal_css)\n"
        "else:\n"
        "    pal_p.load_from_data(pal_css.encode('utf-8'))\n"
        "p = Gtk.CssProvider()\n"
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
        "ms.set_series_list([ChartSeries('CPU', [40, 50, 60], 'accent', fill=True), ChartSeries('Util', [10, 20, 30], 'ok')])\n"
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


def test_overview_fans_and_hardware_silicon_matrix():
    """Verify Overview fan RPM badges and HardwarePage P/E-core matrix + C-state + graceful deep=None."""
    code = (
        "import cairo\n"
        "import gi\n"
        "gi.require_version('Gtk', '4.0')\n"
        "from gi.repository import Gtk\n"
        "if not Gtk.init_check():\n"
        "    raise SystemExit(0)\n"
        "from lsg.common.config import load_config\n"
        "from lsg.ui.pages import OverviewPage, HardwarePage\n"
        "cfg = load_config()\n"
        "base = {\n"
        "  'daemon_up': True, 'paused': False, 'series': {}, 'events': [], 'recovery': None,\n"
        "  'audit': {'sysrq': {'value': 244, 'flags': [], 'reisub_ready': True}, 'writeback': {}, 'ntfs_shared': {}},\n"
        "  'workloads': {'ollama_models': [], 'docker': {}, 'vms': {}},\n"
        "  'readings': {\n"
        "    'cpu.temp_c': {'value': 62.0, 'status': 'OK', 'unit': '°C'},\n"
        "    'gpu.temp_c': {'value': 45.0, 'status': 'OK', 'unit': '°C'},\n"
        "    'fan.cpu_rpm': {'value': None, 'status': 'UNAVAILABLE', 'unit': 'RPM'},\n"
        "    'fan.gpu_rpm': {'value': None, 'status': 'UNAVAILABLE', 'unit': 'RPM'},\n"
        "  },\n"
        "  'deep': None,\n"
        "}\n"
        "ov = OverviewPage(cfg)\n"
        "hw = HardwarePage(cfg)\n"
        "# Graceful deep=None & unavailable fans -> '—'\n"
        "ov.update(base, cfg)\n"
        "assert ov.cpu_fan_badge.get_text() == 'Fan —'\n"
        "assert ov.gpu_fan_badge.get_text() == 'Fan —'\n"
        "hw.update(base, cfg)\n"
        "assert hw.sensor_rows['fan.cpu_rpm'].val_lbl.get_text() == '—'\n"
        "assert hw.cores_pill.get_text() == '' and not hw.cores_pill.get_visible()\n"
        "assert hw.cores_box.get_first_child().get_text() == 'Waiting for the first detailed readings'\n"
        "# Populate fans + deep Tier 2 P/E cores, logical CPUs, and C-states\n"
        "base['readings']['fan.cpu_rpm'] = {'value': 2100, 'status': 'OK', 'unit': 'RPM'}\n"
        "base['readings']['fan.gpu_rpm'] = {'value': 1850, 'status': 'OK', 'unit': 'RPM'}\n"
        "base['deep'] = {\n"
        "  'tier': 2, 'scopes': ['hardware'],\n"
        "  'fans': {'cpu_rpm': 2100, 'gpu_rpm': 1850},\n"
        "  'cores': [\n"
        "    {'core_id': 0, 'label': 'Core 0', 'kind': 'P', 'temp_c': 68.0, 'crit_alarm': False, 'source': '/sys/class/hwmon/hwmon7/temp2_input'},\n"
        "    {'core_id': 24, 'label': 'Core 24', 'kind': 'E', 'temp_c': 86.0, 'crit_alarm': False, 'source': '/sys/class/hwmon/hwmon7/temp6_input'},\n"
        "  ],\n"
        "  'cpus': [\n"
        "    {'cpu_id': 0, 'core_id': 0, 'kind': 'P', 'util_pct': 52.0, 'freq_mhz': 3800.0, 'cstate_pct': {'C0': 25.0, 'POLL': 5.0, 'C1_ACPI': 20.0, 'C3_ACPI': 50.0}},\n"
        "    {'cpu_id': 2, 'core_id': 24, 'kind': 'E', 'util_pct': 15.0, 'freq_mhz': 2400.0, 'cstate_pct': {'C0': 15.0, 'POLL': 0.0, 'C1_ACPI': 10.0, 'C3_ACPI': 75.0}},\n"
        "  ],\n"
        "}\n"
        "ov.update(base, cfg)\n"
        "assert ov.cpu_fan_badge.get_text() == 'Fan 2100 RPM'\n"
        "assert ov.gpu_fan_badge.get_text() == 'Fan 1850 RPM'\n"
        "hw.update(base, cfg)\n"
        "assert hw.sensor_rows['fan.cpu_rpm'].val_lbl.get_text() == '2100 RPM'\n"
        "assert set(hw._core_group_boxes) == {'P-cores', 'E-cores'}\n"
        "tile0_before = hw._core_widgets[(0, 'Core 0')][0]\n"
        "cpu0_before = hw._cpu_widgets[0][0]\n"
        "assert hw._core_widgets[(0, 'Core 0')][0].get_tooltip_text() == '/sys/class/hwmon/hwmon7/temp2_input'\n"
        "assert hw.leg_c0.val_lbl.get_text() == '20.0%'\n"
        "# Subsequent update updates widgets in place without rebuilding\n"
        "base['deep']['cores'][0]['temp_c'] = 72.5\n"
        "base['deep']['cpus'][0]['freq_mhz'] = 4100.0\n"
        "hw.update(base, cfg)\n"
        "assert hw._core_widgets[(0, 'Core 0')][0] is tile0_before\n"
        "assert hw._cpu_widgets[0][0] is cpu0_before\n"
        "assert hw._core_widgets[(0, 'Core 0')][1].get_text() == '72.5°C'\n"
        "assert hw._cpu_widgets[0][1].get_text() == '4100 MHz'\n"
        "surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 300, 16)\n"
        "hw.cstate_bar._on_draw(hw.cstate_bar, cairo.Context(surf), 300, 16)\n"
        "hw.cancel_animations()\n"
    )
    proc = subprocess.run(
        [sys.executable, "-W", "error", "-c", code],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, f"Overview/Hardware matrix test failed:\n{proc.stderr}"


def test_inspector_page_search_sort_gpu_wake_and_pid_drawer():
    """Verify InspectorPage search/sort, runnable queue contention, gpu_wake, and inspect_pid drawer."""
    code = (
        "import threading\n"
        "from unittest.mock import patch\n"
        "import gi\n"
        "gi.require_version('Gtk', '4.0')\n"
        "gi.require_version('GLib', '2.0')\n"
        "from gi.repository import GLib, Gtk\n"
        "if not Gtk.init_check():\n"
        "    raise SystemExit(0)\n"
        "from lsg.ui.inspector import InspectorPage, filter_and_sort_processes\n"
        "procs = [\n"
        "  {'pid': 200, 'ppid': 1, 'comm': 'python3', 'state': 'S', 'cpu_id': 0, 'threads': 2, 'rss_kib': 40960, 'cmdline': '/usr/bin/python3 app.py'},\n"
        "  {'pid': 101, 'ppid': 1, 'comm': 'worker', 'state': 'R', 'cpu_id': 1, 'threads': 8, 'rss_kib': 10240, 'cmdline': '/usr/bin/worker --fast'},\n"
        "  {'pid': 305, 'ppid': 1, 'comm': 'ollama', 'state': 'S', 'cpu_id': 2, 'threads': 12, 'rss_kib': 204800, 'cmdline': 'ollama serve'},\n"
        "]\n"
        "# Pure search + sort modes\n"
        "assert [p['pid'] for p in filter_and_sort_processes(procs, '', 'rss')] == [305, 200, 101]\n"
        "assert [p['pid'] for p in filter_and_sort_processes(procs, '', 'threads')] == [305, 101, 200]\n"
        "assert [p['pid'] for p in filter_and_sort_processes(procs, '', 'pid')] == [101, 200, 305]\n"
        "assert [p['pid'] for p in filter_and_sort_processes(procs, '', 'runnable')] == [101, 305, 200]\n"
        "assert [p['pid'] for p in filter_and_sort_processes(procs, 'app.py', 'pid')] == [200]\n"
        "assert [p['pid'] for p in filter_and_sort_processes(procs, '305', 'pid')] == [305]\n"
        "# InspectorPage widget lifecycle + gpu_wake + runnable contention + drawer\n"
        "inspect_responses = {\n"
        "  101: {\n"
        "    'ok': True, 'pid': 101, 'source': '/proc/101',\n"
        "    'identity': {'pid': 101, 'ppid': 1, 'uid': 1000, 'comm': 'worker', 'exe': '/usr/bin/worker', 'cmdline': '/usr/bin/worker --fast', 'cgroup': '0::/user.slice', 'source': '/proc/101/stat'},\n"
        "    'scheduler': {'state': 'R', 'wchan': '0', 'last_cpu': 1, 'num_threads': 8, 'nice': 0, 'voluntary_ctxt_switches': 40, 'nonvoluntary_ctxt_switches': 5, 'source': '/proc/101/stat'},\n"
        "    'memory': {'rss_kib': 10240, 'pss_kib': 8192, 'swap_kib': 0, 'vsize_kib': 51200, 'source': '/proc/101/smaps_rollup'},\n"
        "    'io': {'rchar': 2048, 'wchar': 1024, 'read_bytes': 4096, 'write_bytes': 0, 'source': '/proc/101/io'},\n"
        "    'fds': {'count': 2, 'sample': [{'fd': '0', 'target': '/dev/null'}, {'fd': '3', 'target': '/dev/nvidia0'}], 'source': '/proc/101/fd'},\n"
        "    'threads': [{'tid': 101, 'comm': 'worker', 'state': 'R', 'cpu_id': 1}],\n"
        "  },\n"
        "  200: {\n"
        "    'ok': True, 'pid': 200, 'source': '/proc/200',\n"
        "    'identity': {'pid': 200, 'ppid': 1, 'uid': 0, 'comm': 'python3', 'exe': None, 'exe_reason': 'permission denied', 'cmdline': '', 'cgroup': None, 'source': '/proc/200/stat'},\n"
        "    'scheduler': {'state': 'S', 'wchan': None, 'last_cpu': 0, 'num_threads': 2, 'nice': 0, 'voluntary_ctxt_switches': None, 'nonvoluntary_ctxt_switches': None, 'source': '/proc/200/stat'},\n"
        "    'memory': {'rss_kib': 40960, 'pss_kib': None, 'swap_kib': None, 'vsize_kib': 100000, 'source': '/proc/200/status', 'reason': 'permission denied'},\n"
        "    'io': {'rchar': None, 'wchar': None, 'read_bytes': None, 'write_bytes': None, 'source': '/proc/200/io', 'reason': 'permission denied'},\n"
        "    'fds': {'count': None, 'sample': [], 'source': '/proc/200/fd', 'reason': 'permission denied'},\n"
        "    'threads': [],\n"
        "  },\n"
        "  999: {'ok': False, 'pid': 999, 'error': 'process not found'},\n"
        "}\n"
        "page = InspectorPage(inspect_fn=lambda pid: inspect_responses.get(pid))\n"
        "# Calm GPU state\n"
        "page.update({'daemon_up': True, 'tier': 1, 'scopes': [], 'deep': None, 'events': [], 'gpu_wake_events': []})\n"
        "assert not page.wake_pill.get_visible()\n"
        "assert page.wake_box.get_first_child().get_text() == 'The GPU has stayed asleep'\n"
        "# Live state with contention and gpu_wake\n"
        "cpus = [{'cpu_id': i, 'runnable_threads': (2 if i == 1 else (1 if i == 0 else 0))} for i in range(16)]\n"
        "ev_wake = {'id': 10, 'ts': '2026-12-03T06:00:00+00:00', 'category': 'gpu_wake', 'data': {'started_at': '2026-12-03T06:00:00+00:00', 'culprits': [{'pid': 305, 'comm': 'ollama', 'cmdline': 'ollama serve'}]}}\n"
        "ev_sleep = {'id': 11, 'ts': '2026-12-03T06:00:12+00:00', 'category': 'gpu_sleep', 'data': {'started_at': '2026-12-03T06:00:00+00:00', 'active_duration_sec': 12.0}}\n"
        "page.update({\n"
        "  'daemon_up': True, 'tier': 2, 'scopes': ['hardware', 'tasks'],\n"
        "  'deep': {'tier': 2, 'scopes': ['hardware', 'tasks'], 'scheduler': {'procs_running': 3, 'ctxt_per_sec': 1420.5}, 'cpus': cpus, 'runnable_top': [{'pid': 101, 'tid': 101, 'comm': 'worker', 'cpu_id': 1}], 'processes': procs},\n"
        "  'events': [ev_sleep, ev_wake], 'gpu_wake_events': [ev_wake],\n"
        "})\n"
        "assert page._runq_widgets[1][1].has_css_class('lsg-status-crit')\n"
        "assert not any(c.startswith('lsg-status-') for c in page._runq_widgets[0][1].get_css_classes())\n"
        "assert not any(c.startswith('lsg-runq-') for c in page._runq_widgets[0][0].get_css_classes())\n"
        "assert page.wake_pill.get_text() == '1 wake-up'\n"
        "assert set(page._proc_buttons) == {101, 200, 305}\n"
        "page.search_entry.set_text('ollama')\n"
        "page._on_search_changed()\n"
        "assert list(page._proc_buttons) == [305]\n"
        "page.search_entry.set_text('')\n"
        "page._on_search_changed()\n"
        "page._set_sort_mode('pid')\n"
        "assert list(page._proc_buttons) == [101, 200, 305]\n"
        "# Worker-thread inspect_pid via GLib.idle_add\n"
        "scheduled = []\n"
        "with patch('lsg.ui.inspector.GLib.idle_add', side_effect=lambda fn, *a: scheduled.append((fn, a))):\n"
        "    page.select_pid(101)\n"
        "    # wait briefly for daemon worker thread\n"
        "    import time\n"
        "    for _ in range(50):\n"
        "        if scheduled: break\n"
        "        time.sleep(0.01)\n"
        "assert scheduled, 'GLib.idle_add was not called from worker thread'\n"
        "fn, args = scheduled.pop(0)\n"
        "fn(*args)\n"
        "assert page.drawer_title.get_text() == 'Process details'\n"
        "assert page.drawer_status.get_text() == 'worker, PID 101'\n"
        "assert page.id_rows['exe'].val_lbl.get_text() == '/usr/bin/worker'\n"
        "assert '2' in page.fds_summary_lbl.get_text()\n"
        "# Permission-restricted + exited PID handled cleanly\n"
        "page.render_inspect_payload(inspect_responses[200])\n"
        "assert 'permission denied' in page.id_rows['exe'].val_lbl.get_text()\n"
        "assert not page.id_rows['exe'].dot.get_visible()\n"
        "assert 'permission denied' in page.fds_summary_lbl.get_text()\n"
        "page.render_inspect_payload(inspect_responses[999])\n"
        "assert 'process not found' in page.drawer_status.get_text()\n"
        "assert page.id_rows['comm'].val_lbl.get_text() == '—'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-W", "error", "-c", code],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, f"InspectorPage test failed:\n{proc.stderr}"


def test_dashboard_scoped_subscriptions_heartbeat_and_zero_wakeup_teardown():
    """Verify dashboard tab->(tier, scopes) mapping, 5s heartbeat, 1000/1500ms cadence, and tier=0 on hide/close."""
    code = (
        "import time\n"
        "import uuid\n"
        "from unittest.mock import MagicMock, patch\n"
        "import gi\n"
        "gi.require_version('Gtk', '4.0')\n"
        "gi.require_version('GLib', '2.0')\n"
        "from gi.repository import GLib, Gtk\n"
        "if not Gtk.init_check():\n"
        "    raise SystemExit(0)\n"
        "from lsg.ui.dashboard import NAV_ITEMS, LsgDashboardApp, subscription_for_page\n"
        "nav_keys = [k for k, _, _ in NAV_ITEMS]\n"
        "assert nav_keys.index('inspector') == nav_keys.index('hardware') + 1\n"
        "assert subscription_for_page('hardware') == (2, ['hardware'])\n"
        "assert subscription_for_page('inspector') == (2, ['hardware', 'tasks'])\n"
        "for k in ('overview', 'protection', 'workloads', 'recovery', 'events', 'settings'):\n"
        "    assert subscription_for_page(k) == (1, [])\n"
        "app = LsgDashboardApp()\n"
        "assert uuid.UUID(app._client_id)\n"
        "fake_win = MagicMock()\n"
        "fake_win.get_visible.return_value = True\n"
        "app.win = fake_win\n"
        "app.stack = MagicMock()\n"
        "sub_calls = []\n"
        "def fake_query(cmd, extra=None, timeout=2.0):\n"
        "    sub_calls.append((cmd, extra))\n"
        "    if cmd == 'status':\n"
        "        return {\n"
        "            'ok': True, 'paused': False, 'tier': 2, 'scopes': ['hardware', 'tasks'],\n"
        "            'readings': {}, 'deep': {'tier': 2, 'scopes': ['hardware', 'tasks'], 'cores': [], 'cpus': [], 'processes': []},\n"
        "            'recovery_report': None,\n"
        "        }\n"
        "    if cmd == 'events':\n"
        "        return {'ok': True, 'events': [{'id': 1, 'category': 'gpu_wake', 'ts': 't', 'data': {}}]}\n"
        "    if cmd == 'series':\n"
        "        return {'ok': True, 'series': {}}\n"
        "    return {'ok': True}\n"
        "timeouts = []\n"
        "heartbeats = []\n"
        "removed = []\n"
        "next_id = iter(range(100, 200))\n"
        "with (\n"
        "    patch('lsg.ui.dashboard.query_daemon', side_effect=fake_query),\n"
        "    patch('lsg.ui.dashboard.GLib.timeout_add', side_effect=lambda ms, fn: (timeouts.append(ms), next(next_id))[1]),\n"
        "    patch('lsg.ui.dashboard.GLib.timeout_add_seconds', side_effect=lambda s, fn: (heartbeats.append(s), next(next_id))[1]),\n"
        "    patch('lsg.ui.dashboard.GLib.source_remove', side_effect=lambda sid: removed.append(sid)),\n"
        "    patch('lsg.ui.dashboard.GLib.idle_add', side_effect=lambda fn, *a: None),\n"
        "):\n"
        "    app._select_page('overview')\n"
        "    assert timeouts[-1] == 1500\n"
        "    assert heartbeats == [5]\n"
        "    app._select_page('hardware')\n"
        "    assert timeouts[-1] == 1000\n"
        "    app._select_page('inspector')\n"
        "    assert app._timer_interval_ms == 1000\n"
        "    assert app._send_heartbeat() is True\n"
        "    for _ in range(50):\n"
        "        if len([c for c in sub_calls if c[0] == 'subscribe']) >= 4:\n"
        "            break\n"
        "        time.sleep(0.01)\n"
        "    sub_payloads = [extra for cmd, extra in sub_calls if cmd == 'subscribe']\n"
        "    assert any(p['tier'] == 2 and p['scopes'] == ['hardware'] for p in sub_payloads)\n"
        "    assert any(p['tier'] == 2 and p['scopes'] == ['hardware', 'tasks'] for p in sub_payloads)\n"
        "    # Hide window -> stops timers & sends tier=0\n"
        "    fake_win.get_visible.return_value = False\n"
        "    app._on_visibility_changed(fake_win, None)\n"
        "    assert app._timer_id is None and app._heartbeat_id is None\n"
        "    assert app._send_heartbeat() is False\n"
        "    for _ in range(50):\n"
        "        if any(p['tier'] == 0 for c, p in sub_calls if c == 'subscribe'):\n"
        "            break\n"
        "        time.sleep(0.01)\n"
        "    assert any(p['tier'] == 0 and p['client_id'] == app._client_id for c, p in sub_calls if c == 'subscribe')\n"
        "    # Close request -> cancels timers & sends tier=0\n"
        "    sub_calls.clear()\n"
        "    app.win = fake_win\n"
        "    fake_win.get_visible.return_value = True\n"
        "    app._ensure_timer()\n"
        "    assert app._on_close_request(fake_win) is False\n"
        "    assert app.win is None and app._timer_id is None and app._heartbeat_id is None\n"
        "    assert any(p['tier'] == 0 for c, p in sub_calls if c == 'subscribe')\n"
        "    # trigger_refresh never passes legacy ui_active=True and forwards deep + gpu_wake_events\n"
        "    rendered = []\n"
        "    with (\n"
        "        patch('lsg.ui.dashboard.run_protection_audit', return_value={'sysrq': {}, 'writeback': {}, 'ntfs_shared': {}}),\n"
        "        patch('lsg.ui.dashboard.snapshot_workloads', return_value={'ollama_models': [], 'docker': {}, 'vms': {}}),\n"
        "        patch('lsg.ui.dashboard.GLib.idle_add', side_effect=lambda fn, *a: rendered.append((fn, a))),\n"
        "    ):\n"
        "        sub_calls.clear()\n"
        "        app.trigger_refresh()\n"
        "        for _ in range(50):\n"
        "            if rendered:\n"
        "                break\n"
        "            time.sleep(0.01)\n"
        "    assert rendered\n"
        "    data_arg = rendered[0][1][0]\n"
        "    assert data_arg['deep']['scopes'] == ['hardware', 'tasks']\n"
        "    assert len(data_arg['gpu_wake_events']) == 1\n"
        "    for cmd, extra in sub_calls:\n"
        "        assert not (extra and extra.get('ui_active') is True)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-W", "error", "-c", code],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, f"Dashboard subscription test failed:\n{proc.stderr}"


def test_ui_micro_animations_easing_and_zero_idle_cpu():
    """Verify <=200ms VSync animations for bars/charts, immediate number labels, and 0% idle CPU."""
    code = (
        "from unittest.mock import patch\n"
        "import gi\n"
        "gi.require_version('Gtk', '4.0')\n"
        "gi.require_version('GLib', '2.0')\n"
        "from gi.repository import GLib, Gtk\n"
        "if not Gtk.init_check():\n"
        "    raise SystemExit(0)\n"
        "from lsg.ui.charts import (\n"
        "    _CHART_ANIM_US,\n"
        "    SparklineChart, MultiSeriesChart, ChartSeries,\n"
        "    ease_out_cubic, align_series, interpolate_series, detect_slide_shift, compute_slide_points,\n"
        ")\n"
        "from lsg.ui.widgets import AnimatedProgressBar, AnimatedNumberLabel\n"
        "class _FakeClock:\n"
        "    def __init__(self, times):\n"
        "        self._it = iter(times)\n"
        "    def get_frame_time(self):\n"
        "        return next(self._it)\n"
        "Gtk.Settings.get_default().set_property('gtk-enable-animations', True)\n"
        "assert _CHART_ANIM_US <= 200_000\n"
        "assert ease_out_cubic(0.0) == 0.0\n"
        "assert ease_out_cubic(1.0) == 1.0\n"
        "assert 0.8 < ease_out_cubic(0.5) < 0.95\n"
        "assert detect_slide_shift([10.0, 20.0, 30.0, 40.0], [20.0, 30.0, 40.0, 50.0]) == 1\n"
        "pts0 = compute_slide_points([10.0, 20.0, 30.0, 40.0], [20.0, 30.0, 40.0, 50.0], 1, 0.0, 0.0, 0.0, 90.0, 100.0, 0.0, 100.0)\n"
        "pts5 = compute_slide_points([10.0, 20.0, 30.0, 40.0], [20.0, 30.0, 40.0, 50.0], 1, 0.5, 0.0, 0.0, 90.0, 100.0, 0.0, 100.0)\n"
        "assert len(pts0) == 4 and len(pts5) == 5 and pts5[1][0] < 30.0 and pts5[-1][0] == 90.0\n"
        "# Unmapped widgets must snap immediately with zero tick callback scheduled\n"
        "sp = SparklineChart()\n"
        "sp.set_series([40.0, 50.0, 60.0, 70.0])\n"
        "sp.set_series([50.0, 60.0, 70.0, 80.0])\n"
        "assert sp._tick_id is None\n"
        "assert sp._values == [50.0, 60.0, 70.0, 80.0]\n"
        "# Simulated mapped VSync tick progression (<=200ms) stops cleanly with GLib.SOURCE_REMOVE\n"
        "clk_sp = _FakeClock([1_000_000, 1_100_000, 1_210_000])\n"
        "with patch.object(sp, 'get_mapped', return_value=True), patch.object(sp, 'add_tick_callback', return_value=42), patch.object(sp, 'remove_tick_callback'):\n"
        "    sp.set_series([60.0, 70.0, 80.0, 90.0])\n"
        "    assert sp._tick_id == 42 and sp._slide_shift == 1\n"
        "    assert sp._on_tick(sp, clk_sp) == GLib.SOURCE_CONTINUE\n"
        "    assert sp._on_tick(sp, clk_sp) == GLib.SOURCE_CONTINUE\n"
        "    assert 0.8 < sp._eased < 1.0\n"
        "    assert sp._on_tick(sp, clk_sp) == GLib.SOURCE_REMOVE\n"
        "    assert sp._tick_id is None and sp._slide_shift == 0\n"
        "    assert sp._values == [60.0, 70.0, 80.0, 90.0]\n"
        "# ProgressBar VSync easing (<=200ms) + unmap cancellation\n"
        "bar = AnimatedProgressBar()\n"
        "assert bar._duration_us <= 200_000\n"
        "bar.set_animated(0.2, 'OK')\n"
        "assert bar._tick_id is None\n"
        "clk_bar = _FakeClock([2_000_000, 2_100_000, 2_210_000])\n"
        "with patch.object(bar, 'get_mapped', return_value=True), patch.object(bar, 'add_tick_callback', return_value=77), patch.object(bar, 'remove_tick_callback'):\n"
        "    bar.set_animated(0.8, 'WARN')\n"
        "    assert bar._tick_id == 77\n"
        "    assert bar._on_tick(bar, clk_bar) == GLib.SOURCE_CONTINUE\n"
        "    assert bar._on_tick(bar, clk_bar) == GLib.SOURCE_CONTINUE\n"
        "    assert 0.5 < bar.get_fraction() < 0.8\n"
        "    assert bar._on_tick(bar, clk_bar) == GLib.SOURCE_REMOVE\n"
        "    assert bar._tick_id is None and abs(bar.get_fraction() - 0.8) < 1e-6\n"
        "# AnimatedNumberLabel updates at once without counting through intermediate values\n"
        "num = AnimatedNumberLabel('—')\n"
        "num.set_animated_value(50.0, unit='°C', decimals=1)\n"
        "assert num.get_text() == '50.0°C' and num._tick_id is None\n"
        "with patch.object(num, 'get_mapped', return_value=True), patch.object(num, 'add_tick_callback', side_effect=AssertionError('number label must not animate')):\n"
        "    num.set_animated_value(60.0, unit='°C', decimals=1)\n"
        "    assert num._tick_id is None and num.get_text() == '60.0°C'\n"
        "    num.set_animated_value(64.6, unit='°C', decimals=0)\n"
        "    assert num.get_text() == '65°C'\n"
        "    num.set_animated_value(None, fallback_text='Sleeping')\n"
        "    assert num.get_text() == 'Sleeping'\n"
        "    num.cancel_animation(snap=False)\n"
        "    assert num.get_text() == 'Sleeping'\n"
        "ms = MultiSeriesChart()\n"
        "ms.set_series_list([ChartSeries('CPU', [40.0, 50.0], 'accent')])\n"
        "assert ms._tick_id is None\n"
        "# Destroy-safe teardown: cancel_animation(snap=False) stops ticks without mutating GTK widgets\n"
        "with patch.object(bar, 'get_mapped', return_value=True), patch.object(bar, 'add_tick_callback', return_value=91), patch.object(bar, 'remove_tick_callback') as rm_bar:\n"
        "    bar.set_animated(0.1, 'OK')\n"
        "    with patch.object(bar, 'set_fraction', side_effect=AssertionError('must not mutate on destroy')):\n"
        "        bar.cancel_animation(snap=False)\n"
        "    assert bar._tick_id is None and rm_bar.called\n"
        "with patch.object(sp, 'get_mapped', return_value=True), patch.object(sp, 'add_tick_callback', return_value=93), patch.object(sp, 'remove_tick_callback') as rm_sp:\n"
        "    sp.set_series([70.0, 80.0, 90.0, 95.0])\n"
        "    sp.cancel_animation(snap=False)\n"
        "    assert sp._tick_id is None and rm_sp.called and sp._values == [60.0, 70.0, 80.0, 90.0]\n"
        "with patch.object(ms, 'get_mapped', return_value=True), patch.object(ms, 'add_tick_callback', return_value=94), patch.object(ms, 'remove_tick_callback') as rm_ms:\n"
        "    ms.set_series_list([ChartSeries('CPU', [50.0, 60.0], 'accent')])\n"
        "    ms.cancel_animation(snap=False)\n"
        "    assert ms._tick_id is None and rm_ms.called and ms._series[0].values == [40.0, 50.0]\n"
    )
    proc = subprocess.run(
        [sys.executable, "-W", "error", "-c", code],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, f"Animation test failed:\n{proc.stderr}"


def test_ui_reduced_motion_setting():
    """Verify gtk-enable-animations=False disables tick callbacks and stack cross-fades immediately."""
    code = (
        "from unittest.mock import patch\n"
        "import gi\n"
        "gi.require_version('Gtk', '4.0')\n"
        "gi.require_version('GLib', '2.0')\n"
        "from gi.repository import GLib, Gtk\n"
        "if not Gtk.init_check():\n"
        "    raise SystemExit(0)\n"
        "from lsg.ui.charts import ChartSeries, MultiSeriesChart, SparklineChart\n"
        "from lsg.ui.dashboard import LsgDashboardApp\n"
        "from lsg.ui.inspector import InspectorPage\n"
        "from lsg.ui.layouts import motion_allowed\n"
        "from lsg.ui.widgets import AnimatedNumberLabel, AnimatedProgressBar\n"
        "\n"
        "def pump():\n"
        "    ctx = GLib.MainContext.default()\n"
        "    for _ in range(5):\n"
        "        while ctx.pending():\n"
        "            ctx.iteration(False)\n"
        "\n"
        "win = Gtk.Window()\n"
        "box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)\n"
        "sp = SparklineChart()\n"
        "ms = MultiSeriesChart()\n"
        "bar = AnimatedProgressBar()\n"
        "num = AnimatedNumberLabel('—')\n"
        "stack = Gtk.Stack()\n"
        "stack.add_titled(Gtk.Label(label='A'), 'a', 'A')\n"
        "stack.add_titled(Gtk.Label(label='B'), 'b', 'B')\n"
        "ins = InspectorPage(query_fn=lambda *_: {'ok': True, 'boot_sessions': [], 'processes': []})\n"
        "for w in (sp, ms, bar, num, stack, ins.root):\n"
        "    box.append(w)\n"
        "win.set_child(box)\n"
        "win.present()\n"
        "pump()\n"
        "\n"
        "settings = sp.get_settings()\n"
        "settings.set_property('gtk-enable-animations', True)\n"
        "assert motion_allowed(sp) is True\n"
        "sp.set_series([10.0, 20.0, 30.0, 40.0])\n"
        "ms.set_series_list([ChartSeries('CPU', [10.0, 20.0], 'series_cpu')])\n"
        "bar.set_animated(0.2, 'OK')\n"
        "pump()\n"
        "\n"
        "# Switching gtk-enable-animations off takes effect immediately with zero tick callbacks\n"
        "settings.set_property('gtk-enable-animations', False)\n"
        "assert motion_allowed(sp) is False\n"
        "with (\n"
        "    patch.object(sp, 'add_tick_callback', side_effect=AssertionError('sp tick must not start')),\n"
        "    patch.object(ms, 'add_tick_callback', side_effect=AssertionError('ms tick must not start')),\n"
        "    patch.object(bar, 'add_tick_callback', side_effect=AssertionError('bar tick must not start')),\n"
        "    patch.object(num, 'add_tick_callback', side_effect=AssertionError('num tick must not start')),\n"
        "):\n"
        "    sp.set_series([20.0, 30.0, 40.0, 50.0])\n"
        "    assert sp._tick_id is None and sp._values == [20.0, 30.0, 40.0, 50.0]\n"
        "    ms.set_series_list([ChartSeries('CPU', [25.0, 35.0], 'series_cpu')])\n"
        "    assert ms._tick_id is None and ms._series[0].values == [25.0, 35.0]\n"
        "    bar.set_animated(0.75, 'WARN')\n"
        "    assert bar._tick_id is None and abs(bar.get_fraction() - 0.75) < 1e-6\n"
        "    num.set_animated_value(64.2, unit='°C', decimals=1)\n"
        "    assert num._tick_id is None and num.get_text() == '64.2°C'\n"
        "\n"
        "# Page and mode stack transitions disable cross-fade when animations are off, and restore when re-enabled\n"
        "app = LsgDashboardApp()\n"
        "app.stack = stack\n"
        "with patch.object(app, '_is_window_visible', return_value=False):\n"
        "    app._select_page('b')\n"
        "assert stack.get_transition_type() == Gtk.StackTransitionType.NONE\n"
        "assert stack.get_transition_duration() == 0\n"
        "assert stack.get_transition_running() is False\n"
        "ins.set_mode('history', notify=False, load_history=False)\n"
        "assert ins.mode_stack.get_transition_type() == Gtk.StackTransitionType.NONE\n"
        "assert ins.mode_stack.get_transition_duration() == 0\n"
        "assert ins.mode_stack.get_transition_running() is False\n"
        "\n"
        "settings.set_property('gtk-enable-animations', True)\n"
        "assert motion_allowed(sp) is True\n"
        "with patch.object(app, '_is_window_visible', return_value=False):\n"
        "    app._select_page('a')\n"
        "assert stack.get_transition_type() == Gtk.StackTransitionType.CROSSFADE\n"
        "assert 0 < stack.get_transition_duration() <= 200\n"
        "ins.set_mode('live', notify=False, load_history=False)\n"
        "assert ins.mode_stack.get_transition_type() == Gtk.StackTransitionType.CROSSFADE\n"
        "assert 0 < ins.mode_stack.get_transition_duration() <= 200\n"
        "\n"
        "# Toggling animations off mid-flight cancels an active tick on next frame and snaps to target\n"
        "class _FakeClock:\n"
        "    def get_frame_time(self):\n"
        "        return 1_050_000\n"
        "with (\n"
        "    patch.object(sp, 'add_tick_callback', return_value=51),\n"
        "    patch.object(ms, 'add_tick_callback', return_value=52),\n"
        "    patch.object(bar, 'add_tick_callback', return_value=53),\n"
        "    patch.object(sp, 'remove_tick_callback'),\n"
        "    patch.object(ms, 'remove_tick_callback'),\n"
        "    patch.object(bar, 'remove_tick_callback'),\n"
        "):\n"
        "    sp.set_series([30.0, 40.0, 50.0, 60.0])\n"
        "    ms.set_series_list([ChartSeries('CPU', [40.0, 55.0], 'series_cpu')])\n"
        "    bar.set_animated(0.25, 'OK')\n"
        "    assert sp._tick_id == 51 and ms._tick_id == 52 and bar._tick_id == 53\n"
        "    settings.set_property('gtk-enable-animations', False)\n"
        "    clk = _FakeClock()\n"
        "    assert sp._on_tick(sp, clk) == GLib.SOURCE_REMOVE\n"
        "    assert sp._tick_id is None and sp._values == [30.0, 40.0, 50.0, 60.0]\n"
        "    assert ms._on_tick(ms, clk) == GLib.SOURCE_REMOVE\n"
        "    assert ms._tick_id is None and ms._series[0].values == [40.0, 55.0]\n"
        "    assert bar._on_tick(bar, clk) == GLib.SOURCE_REMOVE\n"
        "    assert bar._tick_id is None and abs(bar.get_fraction() - 0.25) < 1e-6\n"
        "\n"
        "win.destroy()\n"
    )
    proc = subprocess.run(
        [sys.executable, "-W", "error", "-c", code],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, f"Reduced motion test failed:\n{proc.stderr}"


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
