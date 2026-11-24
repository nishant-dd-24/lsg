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
