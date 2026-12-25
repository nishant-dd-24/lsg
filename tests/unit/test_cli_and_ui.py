"""Unit tests for CLI, protection audit edge cases, and PyGI warning-free imports."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import lsg.ui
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
         patch("lsg.cli.snapshot_workloads", return_value={"ollama_models": [], "docker": {}, "vms": []}):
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
    """Verify that every GTK 4 dashboard module and the GTK 3 tray import on their own with zero warnings."""
    modules = sorted(path.stem for path in Path(lsg.ui.__file__).parent.glob("*.py") if path.stem != "__init__")
    assert {"dashboard", "tray"} <= set(modules)
    for mod in (f"lsg.ui.{name}" for name in modules):
        proc = subprocess.run(
            [sys.executable, "-W", "error", "-c", f"import {mod}"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert proc.returncode == 0, f"Unexpected warning/error importing {mod}:\n{proc.stderr}"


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


def test_dashboard_names_what_is_missing(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "lsg.ui.dashboard", None)  # as if GTK or libadwaita were not installed
    assert cli.main(["dashboard"]) == 1
    printed = capsys.readouterr().err
    assert "libadwaita 1.5" in printed and "gir1.2-adw-1" in printed
