"""Tests for GPU collector: suspended zero-wake, errors, timeouts, and malformed XML."""
from __future__ import annotations

from unittest.mock import patch

import pytest

from lsg.collectors.gpu import GpuCollector, _parse_float
from lsg.common.models import ReadingStatus
from lsg.common.runner import CommandResult

EXPECTED_GPU_METRICS = {
    "gpu.temp_c",
    "gpu.util_pct",
    "gpu.vram_used_mib",
    "gpu.vram_total_mib",
    "gpu.vram_pct",
    "gpu.power_w",
    "gpu.power_limit_w",
    "gpu.processes",
}


def test_gpu_suspended_produces_all_suspended_without_waking(tmp_path):
    """When dGPU runtime_status is suspended, all 8 readings are SUSPENDED and nvidia-smi is NOT called."""
    dev = tmp_path / "bus/pci/drivers/nvidia/0000:01:00.0/power"
    dev.mkdir(parents=True)
    (dev / "runtime_status").write_text("suspended\n")

    col = GpuCollector(sys_root=tmp_path)

    with patch("lsg.collectors.gpu.run_command") as mock_cmd:
        readings = col.collect()
        mock_cmd.assert_not_called()

    assert {r.metric for r in readings} == EXPECTED_GPU_METRICS
    for r in readings:
        assert r.status == ReadingStatus.SUSPENDED
        assert "D3cold" in r.reason or "suspended" in r.reason.lower()


def test_gpu_nvidia_smi_not_found(tmp_path):
    col = GpuCollector(sys_root=tmp_path)
    result = CommandResult(
        argv=("nvidia-smi", "-q", "-x"),
        returncode=None,
        stdout="",
        stderr="",
        timed_out=False,
        duration_ms=10,
        error="[Errno 2] No such file or directory: 'nvidia-smi'",
    )
    with patch("lsg.collectors.gpu.run_command", return_value=result):
        readings = col.collect()
    assert {r.metric for r in readings} == EXPECTED_GPU_METRICS
    assert all(r.status == ReadingStatus.UNAVAILABLE for r in readings)


def test_gpu_nvidia_smi_timeout(tmp_path):
    col = GpuCollector(sys_root=tmp_path)
    result = CommandResult(
        argv=("nvidia-smi", "-q", "-x"),
        returncode=None,
        stdout="",
        stderr="",
        timed_out=True,
        duration_ms=3000,
        error="command timed out after 3.0s",
    )
    with patch("lsg.collectors.gpu.run_command", return_value=result):
        readings = col.collect()
    assert {r.metric for r in readings} == EXPECTED_GPU_METRICS
    assert all(r.status == ReadingStatus.ERROR for r in readings)


def test_gpu_nvidia_smi_nonzero_exit(tmp_path):
    col = GpuCollector(sys_root=tmp_path)
    result = CommandResult(
        argv=("nvidia-smi", "-q", "-x"),
        returncode=1,
        stdout="",
        stderr="NVIDIA-SMI has failed because it couldn't communicate with the NVIDIA driver.",
        timed_out=False,
        duration_ms=50,
    )
    with patch("lsg.collectors.gpu.run_command", return_value=result):
        readings = col.collect()
    assert {r.metric for r in readings} == EXPECTED_GPU_METRICS
    assert all(r.status == ReadingStatus.ERROR for r in readings)


def test_gpu_malformed_xml(tmp_path):
    col = GpuCollector(sys_root=tmp_path)
    result = CommandResult(
        argv=("nvidia-smi", "-q", "-x"),
        returncode=0,
        stdout="<nvidia_smi_log><gpu><broken_tag",
        stderr="",
        timed_out=False,
        duration_ms=50,
    )
    with patch("lsg.collectors.gpu.run_command", return_value=result):
        readings = col.collect()
    assert {r.metric for r in readings} == EXPECTED_GPU_METRICS
    assert all(r.status == ReadingStatus.ERROR for r in readings)
    assert all("xml parse error" in r.reason for r in readings)


def test_gpu_no_gpu_node_in_xml(tmp_path):
    col = GpuCollector(sys_root=tmp_path)
    result = CommandResult(
        argv=("nvidia-smi", "-q", "-x"),
        returncode=0,
        stdout='<?xml version="1.0" ?><nvidia_smi_log></nvidia_smi_log>',
        stderr="",
        timed_out=False,
        duration_ms=50,
    )
    with patch("lsg.collectors.gpu.run_command", return_value=result):
        readings = col.collect()
    assert {r.metric for r in readings} == EXPECTED_GPU_METRICS
    assert all(r.status == ReadingStatus.UNAVAILABLE for r in readings)
    assert all("no <gpu>" in r.reason for r in readings)


def test_gpu_partial_and_na_xml_fields(tmp_path):
    """Partial/N/A/empty XML elements must not crash with IndexError or ValueError."""
    col = GpuCollector(sys_root=tmp_path)
    xml_output = """<?xml version="1.0" ?>
<nvidia_smi_log>
    <gpu id="00000000:01:00.0">
        <temperature>
            <gpu_temp>   </gpu_temp>
        </temperature>
        <utilization>
            <gpu_util>N/A</gpu_util>
        </utilization>
        <fb_memory_usage>
            <used>nan</used>
            <total>0 MiB</total>
        </fb_memory_usage>
        <power_readings>
            <instant_power_draw>N/A</instant_power_draw>
            <average_power_draw>18.4 W</average_power_draw>
            <power_limit>N/A</power_limit>
        </power_readings>
        <processes>
            <process_info>
                <pid>notapid</pid>
                <process_name>/usr/bin/skip_me</process_name>
            </process_info>
            <process_info>
                <pid>4321</pid>
                <process_name>   </process_name>
                <type></type>
                <used_memory>N/A</used_memory>
            </process_info>
        </processes>
    </gpu>
</nvidia_smi_log>"""
    result = CommandResult(
        argv=("nvidia-smi", "-q", "-x"),
        returncode=0,
        stdout=xml_output,
        stderr="",
        timed_out=False,
        duration_ms=80,
    )
    with patch("lsg.collectors.gpu.run_command", return_value=result):
        readings = col.collect()
    by_metric = {r.metric: r for r in readings}
    assert by_metric["gpu.temp_c"].status == ReadingStatus.UNAVAILABLE
    assert by_metric["gpu.util_pct"].status == ReadingStatus.UNAVAILABLE
    assert by_metric["gpu.vram_used_mib"].status == ReadingStatus.UNAVAILABLE
    assert by_metric["gpu.vram_pct"].status == ReadingStatus.UNAVAILABLE
    assert by_metric["gpu.power_w"].value == 18.4
    assert by_metric["gpu.power_w"].status == ReadingStatus.OK
    assert by_metric["gpu.power_limit_w"].status == ReadingStatus.UNAVAILABLE
    procs = by_metric["gpu.processes"].value
    assert len(procs) == 1
    assert procs[0]["pid"] == 4321
    assert procs[0]["name"] == "unknown"
    assert procs[0]["type"] == "?"
    assert procs[0]["mib"] == 0


def test_gpu_valid_xml_parsing(tmp_path):
    col = GpuCollector(sys_root=tmp_path)
    xml_output = """<?xml version="1.0" ?>
<nvidia_smi_log>
    <gpu id="00000000:01:00.0">
        <temperature>
            <gpu_temp>52 C</gpu_temp>
        </temperature>
        <utilization>
            <gpu_util>15 %</gpu_util>
        </utilization>
        <fb_memory_usage>
            <used>1024 MiB</used>
            <total>6144 MiB</total>
        </fb_memory_usage>
        <gpu_power_readings>
            <instant_power_draw>25.50 W</instant_power_draw>
            <current_power_limit>75.00 W</current_power_limit>
        </gpu_power_readings>
        <processes>
            <process_info>
                <pid>12345</pid>
                <process_name>/usr/bin/some_app</process_name>
                <type>C</type>
                <used_memory>512 MiB</used_memory>
            </process_info>
        </processes>
    </gpu>
</nvidia_smi_log>"""
    result = CommandResult(
        argv=("nvidia-smi", "-q", "-x"),
        returncode=0,
        stdout=xml_output,
        stderr="",
        timed_out=False,
        duration_ms=100,
    )
    with patch("lsg.collectors.gpu.run_command", return_value=result):
        readings = col.collect()
    by_metric = {r.metric: r for r in readings}
    assert by_metric["gpu.temp_c"].value == 52
    assert by_metric["gpu.temp_c"].status == ReadingStatus.OK
    assert by_metric["gpu.util_pct"].value == 15
    assert by_metric["gpu.vram_used_mib"].value == 1024
    assert by_metric["gpu.vram_total_mib"].value == 6144
    assert by_metric["gpu.vram_pct"].value == pytest.approx(16.7, abs=0.1)
    assert by_metric["gpu.power_w"].value == 25.5
    assert by_metric["gpu.power_limit_w"].value == 75.0
    procs = by_metric["gpu.processes"].value
    assert len(procs) == 1
    assert procs[0]["pid"] == 12345
    assert procs[0]["name"] == "some_app"
    assert procs[0]["mib"] == 512


def test_gpu_runtime_status_vendor_fallback(tmp_path):
    pci_dev = tmp_path / "bus/pci/devices/0000:01:00.0"
    pci_dev.mkdir(parents=True)
    (pci_dev / "vendor").write_text("0x10de\n")
    power = pci_dev / "power"
    power.mkdir()
    (power / "runtime_status").write_text("active\n")

    col = GpuCollector(sys_root=tmp_path)
    assert col.runtime_status() == "active"


def test_gpu_runtime_status_unknown(tmp_path):
    col = GpuCollector(sys_root=tmp_path)
    assert col.runtime_status() == "unknown"


def test_parse_float_handles_edge_cases():
    assert _parse_float(None) is None
    assert _parse_float("") is None
    assert _parse_float("   ") is None
    assert _parse_float("not_a_number") is None
    assert _parse_float("nan") is None
    assert _parse_float("inf") is None
    assert _parse_float("42.5 W") == 42.5
    assert _parse_float("  100  ") == 100.0
