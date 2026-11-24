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
    """Verify dashboard (GTK4) and tray (GTK3) each import with zero PyGI warnings."""
    for mod in ("lsg.ui.dashboard", "lsg.ui.tray"):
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
