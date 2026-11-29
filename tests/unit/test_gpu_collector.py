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


def _make_sysfs_gpu(
    root,
    status: str = "active",
    *,
    control: str = "auto",
    runtime_enabled: str = "enabled",
    runtime_usage: str | None = "2",
    pci_class: str = "0x030000",
    bdf: str = "0000:01:00.0",
):
    dev = root / "bus/pci/drivers/nvidia" / bdf
    power = dev / "power"
    power.mkdir(parents=True, exist_ok=True)
    (dev / "class").write_text(f"{pci_class}\n")
    (power / "runtime_status").write_text(f"{status}\n")
    (power / "control").write_text(f"{control}\n")
    (power / "runtime_enabled").write_text(f"{runtime_enabled}\n")
    if runtime_usage is not None:
        (power / "runtime_usage").write_text(f"{runtime_usage}\n")
    return power


def _xml_result(util: int = 0, procs_xml: str = "") -> CommandResult:
    xml_output = f"""<?xml version="1.0" ?>
<nvidia_smi_log>
    <gpu id="00000000:01:00.0">
        <temperature><gpu_temp>44 C</gpu_temp></temperature>
        <utilization><gpu_util>{util} %</gpu_util></utilization>
        <fb_memory_usage><used>1 MiB</used><total>6144 MiB</total></fb_memory_usage>
        <gpu_power_readings><instant_power_draw>5.0 W</instant_power_draw><current_power_limit>80.0 W</current_power_limit></gpu_power_readings>
        <processes>{procs_xml}</processes>
    </gpu>
</nvidia_smi_log>"""
    return CommandResult(
        argv=("nvidia-smi", "-q", "-x"),
        returncode=0,
        stdout=xml_output,
        stderr="",
        timed_out=False,
        duration_ms=50,
    )


@pytest.mark.parametrize("state", ["suspended", "suspending", "resuming"])
def test_gpu_skips_nvidia_smi_when_suspended_or_transitioning(tmp_path, state):
    """Never invoke nvidia-smi during suspended/suspending/resuming transitions."""
    _make_sysfs_gpu(tmp_path, status=state, runtime_usage="0")
    col = GpuCollector(sys_root=tmp_path)
    with patch("lsg.collectors.gpu.run_command") as mock_cmd:
        readings = col.collect(now=100.0)
        mock_cmd.assert_not_called()
    assert {r.metric for r in readings} == EXPECTED_GPU_METRICS
    assert all(r.status == ReadingStatus.SUSPENDED for r in readings)


def test_gpu_skips_nvidia_smi_when_active_with_zero_runtime_usage(tmp_path):
    """When runtime PM is auto and runtime_usage == 0, autosuspend is imminent; skip nvidia-smi."""
    _make_sysfs_gpu(tmp_path, status="active", runtime_usage="0")
    col = GpuCollector(sys_root=tmp_path)
    with patch("lsg.collectors.gpu.run_command") as mock_cmd:
        readings = col.collect(now=100.0)
        mock_cmd.assert_not_called()
    assert readings == []


def test_gpu_vendor_fallback_prefers_display_class_over_audio_function(tmp_path):
    """PCI fallback must not treat an active 0x10de audio device (0x040300) as the GPU."""
    audio = tmp_path / "bus/pci/devices/0000:01:00.0"
    (audio / "power").mkdir(parents=True)
    (audio / "vendor").write_text("0x10de\n")
    (audio / "class").write_text("0x040300\n")
    (audio / "power/runtime_status").write_text("active\n")

    gpu = tmp_path / "bus/pci/devices/0000:01:00.1"
    (gpu / "power").mkdir(parents=True)
    (gpu / "vendor").write_text("0x10de\n")
    (gpu / "class").write_text("0x030000\n")
    (gpu / "power/runtime_status").write_text("suspended\n")

    col = GpuCollector(sys_root=tmp_path)
    assert col.runtime_status() == "suspended"


def test_gpu_idle_yield_backoff_lets_active_gpu_sleep_and_resets_on_suspend(tmp_path):
    """Idle active GPU backs off nvidia-smi (35s -> 70s -> 120s) so RTD3 can sleep, then resets."""
    power = _make_sysfs_gpu(tmp_path, status="active", runtime_usage="2")
    col = GpuCollector(sys_root=tmp_path, idle_backoff_sec=35.0, max_idle_backoff_sec=120.0)

    with patch("lsg.collectors.gpu.run_command", return_value=_xml_result(util=0, procs_xml="")) as mock_cmd:
        # t=0: probes once, sees idle -> starts 35s yield
        r0 = col.collect(now=0.0)
        assert len(r0) == 8 and r0[0].status == ReadingStatus.OK
        assert mock_cmd.call_count == 1

        # t=5, 15, 30: still active, inside 35s yield -> nvidia-smi NOT called
        assert col.collect(now=5.0) == []
        assert col.collect(now=15.0) == []
        assert col.collect(now=30.0) == []
        assert mock_cmd.call_count == 1

        # t=35: yield expired, still active & idle -> probes once, backs off to 70s
        r35 = col.collect(now=35.0)
        assert len(r35) == 8
        assert mock_cmd.call_count == 2

        # t=100: inside 70s yield (35+70=105) -> skipped
        assert col.collect(now=100.0) == []
        assert mock_cmd.call_count == 2

        # t=105: yield expired, still idle -> probes once, backs off to 120s
        assert len(col.collect(now=105.0)) == 8
        assert mock_cmd.call_count == 3

        # GPU finally transitions to suspended -> immediately reports SUSPENDED & resets streak
        (power / "runtime_status").write_text("suspended\n")
        (power / "runtime_usage").write_text("0\n")
        r_susp = col.collect(now=110.0)
        assert all(r.status == ReadingStatus.SUSPENDED for r in r_susp)
        assert col._idle_streak == 0
        assert col._idle_yield_until == 0.0

        # GPU wakes later -> probes immediately on next active cycle
        (power / "runtime_status").write_text("active\n")
        (power / "runtime_usage").write_text("2\n")
        assert len(col.collect(now=115.0)) == 8
        assert mock_cmd.call_count == 4


def test_gpu_busy_workload_polls_normally_then_yields_when_idle(tmp_path):
    """Active GPU with running process or >0% util polls every cycle; backs off once idle."""
    _make_sysfs_gpu(tmp_path, status="active", runtime_usage="3")
    col = GpuCollector(sys_root=tmp_path, idle_backoff_sec=35.0)
    proc_xml = (
        "<process_info><pid>999</pid><process_name>/usr/bin/ollama</process_name>"
        "<type>C</type><used_memory>2048 MiB</used_memory></process_info>"
    )

    with patch("lsg.collectors.gpu.run_command", return_value=_xml_result(util=25, procs_xml=proc_xml)) as mock_cmd:
        assert len(col.collect(now=0.0)) == 8
        assert len(col.collect(now=5.0)) == 8
        assert len(col.collect(now=10.0)) == 8
        assert mock_cmd.call_count == 3

    # Workload finishes -> next probe sees idle and enters yield window
    with patch("lsg.collectors.gpu.run_command", return_value=_xml_result(util=0, procs_xml="")) as mock_cmd:
        assert len(col.collect(now=15.0)) == 8
        assert col.collect(now=20.0) == []
        assert col.collect(now=30.0) == []
        assert mock_cmd.call_count == 1


def test_gpu_no_backoff_when_runtime_pm_disabled(tmp_path):
    """Desktop/fixed GPUs with power/control=on or runtime_enabled=disabled poll normally."""
    _make_sysfs_gpu(tmp_path, status="active", control="on", runtime_enabled="disabled", runtime_usage="0")
    col = GpuCollector(sys_root=tmp_path, idle_backoff_sec=35.0)

    with patch("lsg.collectors.gpu.run_command", return_value=_xml_result(util=0, procs_xml="")) as mock_cmd:
        assert len(col.collect(now=0.0)) == 8
        assert len(col.collect(now=5.0)) == 8
        assert len(col.collect(now=10.0)) == 8
        assert mock_cmd.call_count == 3
