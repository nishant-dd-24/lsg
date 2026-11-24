"""Unit tests for ServiceCollector and FilesystemCollector edge cases."""
from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import patch

from lsg.collectors.filesystems import FilesystemCollector, parse_mountinfo
from lsg.collectors.services import ServiceCollector
from lsg.common.models import ReadingStatus
from lsg.common.runner import CommandResult


def test_service_collector_parses_loaded_units_and_skips_not_found():
    stdout = (
        "Id=docker.service\nLoadState=loaded\nActiveState=active\n\n"
        "Id=ollama.service\nLoadState=loaded\nActiveState=inactive\n\n"
        "Id=mysql.service\nLoadState=not-found\nActiveState=inactive\n"
        "malformed_line_without_equals\n"
    )
    res = CommandResult(("systemctl", "show"), 0, stdout, "", False, 20)
    col = ServiceCollector(units=[("docker.service", "docker"), ("ollama", "ollama"), ("mysql", "mysql")])
    with patch("lsg.collectors.services.run_command", return_value=res):
        readings = col.collect()
    assert len(readings) == 1
    assert readings[0].status == ReadingStatus.OK
    assert readings[0].value == {"docker": "active", "ollama": "inactive"}


def test_service_collector_timeout_returns_error():
    res = CommandResult(("systemctl", "show"), None, "", "", True, 3000, "command timed out after 3.0s")
    col = ServiceCollector(units=[("docker", "docker")])
    with patch("lsg.collectors.services.run_command", return_value=res):
        readings = col.collect()
    assert len(readings) == 1
    assert readings[0].status == ReadingStatus.ERROR
    assert "timed out" in readings[0].reason


def test_mountinfo_decodes_octal_escapes(tmp_path):
    mi = tmp_path / "mountinfo"
    mi.write_text("28 1 259:4 / /mnt/my\\040drive rw,relatime shared:1 - ext4 /dev/nvme0n1p4 rw\n")
    parsed = parse_mountinfo(mi)
    assert "/mnt/my drive" in parsed
    assert parsed["/mnt/my drive"]["mode"] == "rw"


def test_filesystem_collector_handles_unmounted_and_statvfs_error(tmp_path):
    mi = tmp_path / "mountinfo"
    mi.write_text("28 1 259:4 / / rw,relatime shared:1 - ext4 /dev/nvme0n1p4 rw\n")
    col = FilesystemCollector(watch_mounts=["/", "/mnt/shared"], mountinfo_path=mi)

    fake_vfs = SimpleNamespace(f_blocks=1000, f_frsize=4096, f_bavail=500, f_bfree=500)
    with patch("os.statvfs", return_value=fake_vfs):
        readings = col.collect()
    by_m = {r.metric: r for r in readings}
    assert by_m["fs.root.state"].status == ReadingStatus.OK
    assert by_m["fs.root.state"].value["used_pct"] == 50.0
    assert by_m["fs.mnt_shared.state"].status == ReadingStatus.UNAVAILABLE

    with patch("os.statvfs", side_effect=OSError("Input/output error")):
        err_readings = col.collect()
    err_by_m = {r.metric: r for r in err_readings}
    assert err_by_m["fs.root.state"].status == ReadingStatus.ERROR
    assert "Input/output error" in err_by_m["fs.root.state"].reason
