from lsg.collectors.filesystems import parse_mountinfo
from lsg.collectors.gpu import GpuCollector
from lsg.collectors.system import SystemCollector
from lsg.common.models import ReadingStatus


def test_system_collector_with_fixtures(tmp_path):
    proc = tmp_path / "proc"
    sysf = tmp_path / "sys"
    proc.mkdir()
    (proc / "stat").write_text("cpu  100 0 50 850 0 0 0 0\n")
    (proc / "meminfo").write_text("MemTotal:       16000000 kB\nMemAvailable:    8000000 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n")
    (proc / "loadavg").write_text("1.25 0.90 0.80 1/500 1234\n")
    (proc / "uptime").write_text("3600.50 1200.00\n")

    hw0 = sysf / "class/hwmon/hwmon0"
    hw0.mkdir(parents=True)
    (hw0 / "name").write_text("coretemp\n")
    (hw0 / "temp1_input").write_text("54000\n")

    hw1 = sysf / "class/hwmon/hwmon1"
    hw1.mkdir(parents=True)
    (hw1 / "name").write_text("nvme\n")
    (hw1 / "temp1_input").write_text("39500\n")

    col = SystemCollector(proc_root=proc, sys_root=sysf)
    by_metric = {r.metric: r for r in col.collect()}
    assert by_metric["cpu.temp_c"].value == 54.0
    assert by_metric["nvme.temp_c"].value == 39.5
    assert by_metric["memory.used_pct"].value == 50.0
    assert by_metric["system.load_1m"].value == 1.25


def test_gpu_collector_skips_when_suspended(tmp_path):
    dev = tmp_path / "bus/pci/drivers/nvidia/0000:01:00.0/power"
    dev.mkdir(parents=True)
    (dev / "runtime_status").write_text("suspended\n")

    col = GpuCollector(sys_root=tmp_path)
    readings = col.collect()
    assert all(r.status == ReadingStatus.SUSPENDED for r in readings)


def test_mountinfo_detects_ntfs_ro(tmp_path):
    mi = tmp_path / "mountinfo"
    mi.write_text(
        "28 1 259:4 / / rw,relatime shared:1 - ext4 /dev/nvme0n1p4 rw\n"
        "99 28 259:5 / /mnt/shared ro,nosuid shared:2 - ntfs3 /dev/nvme0n1p5 ro\n"
    )
    parsed = parse_mountinfo(mi)
    assert parsed["/"]["mode"] == "rw"
    assert parsed["/mnt/shared"]["fstype"] == "ntfs3"
    assert parsed["/mnt/shared"]["mode"] == "ro"


def _make_coretemp_fixture(tmp_path, pkg_mc: int, core_mcs: list[int], crit_alarm: int = 0):
    proc = tmp_path / "proc"
    sysf = tmp_path / "sys"
    proc.mkdir(exist_ok=True)
    (proc / "stat").write_text("cpu  100 0 50 850 0 0 0 0\n")
    (proc / "meminfo").write_text("MemTotal: 16000000 kB\nMemAvailable: 8000000 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n")
    (proc / "loadavg").write_text("0.50 0.50 0.50 1/500 1234\n")
    (proc / "uptime").write_text("3600.00 1200.00\n")

    hw = sysf / "class/hwmon/hwmon1"
    hw.mkdir(parents=True, exist_ok=True)
    (hw / "name").write_text("coretemp\n")
    (hw / "temp1_input").write_text(f"{pkg_mc}\n")
    (hw / "temp1_label").write_text("Package id 0\n")
    (hw / "temp1_crit_alarm").write_text(f"{crit_alarm}\n")
    for idx, val in enumerate(core_mcs, start=2):
        (hw / f"temp{idx}_input").write_text(f"{val}\n")
        (hw / f"temp{idx}_label").write_text(f"Core {idx - 2}\n")
    return proc, sysf


def test_single_core_turbo_spike_damped_to_avoid_false_99c_alert(tmp_path):
    """One hot core at 98C while 9 cores are 42-73C must not report 99C effective CPU temp."""
    cores = [98000, 73000, 57000, 46000, 45000, 44000, 44000, 43000, 43000, 42000]
    proc, sysf = _make_coretemp_fixture(tmp_path, pkg_mc=99000, core_mcs=cores, crit_alarm=0)
    by_m = {r.metric: r for r in SystemCollector(proc_root=proc, sys_root=sysf).collect()}
    assert by_m["cpu.temp_c"].value == 73.8
    assert by_m["cpu.package_temp_c"].value == 99.0


def test_sustained_multicore_heat_reports_full_package_temp(tmp_path):
    """When >= 50% of cores are genuinely hot, cpu.temp_c reports full package temp."""
    cores = [94000, 93000, 91000, 90000, 88000, 70000, 68000, 65000, 64000, 62000]
    proc, sysf = _make_coretemp_fixture(tmp_path, pkg_mc=95000, core_mcs=cores, crit_alarm=0)
    by_m = {r.metric: r for r in SystemCollector(proc_root=proc, sys_root=sysf).collect()}
    assert by_m["cpu.temp_c"].value == 95.0
    assert "cpu.package_temp_c" not in by_m


def test_hardware_crit_alarm_bypasses_damping(tmp_path):
    cores = [99000, 50000, 50000, 50000, 50000, 50000]
    proc, sysf = _make_coretemp_fixture(tmp_path, pkg_mc=99000, core_mcs=cores, crit_alarm=1)
    by_m = {r.metric: r for r in SystemCollector(proc_root=proc, sys_root=sysf).collect()}
    assert by_m["cpu.temp_c"].value == 99.0


def test_coretemp_preferred_over_earlier_acpitz_hwmon(tmp_path):
    cores = [52000, 50000, 49000, 48000]
    proc, sysf = _make_coretemp_fixture(tmp_path, pkg_mc=54000, core_mcs=cores)
    acpi = sysf / "class/hwmon/hwmon0"
    acpi.mkdir(parents=True)
    (acpi / "name").write_text("acpitz\n")
    (acpi / "temp1_input").write_text("25000\n")
    by_m = {r.metric: r for r in SystemCollector(proc_root=proc, sys_root=sysf).collect()}
    assert by_m["cpu.temp_c"].source == "hwmon:coretemp"
    assert by_m["cpu.temp_c"].value == 54.0
