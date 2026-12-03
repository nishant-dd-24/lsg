"""Unit tests for SystemCollector hwmon caching, Tier 1/2 deep telemetry, and inspect_pid."""
from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

from lsg.collectors.system import SystemCollector, inspect_pid
from lsg.common.models import ReadingStatus


def _seed_basic_proc_sys(tmp_path: Path) -> tuple[Path, Path]:
    proc = tmp_path / "proc"
    sysf = tmp_path / "sys"
    proc.mkdir()
    sysf.mkdir()
    (proc / "stat").write_text(
        "cpu  100 0 50 850 0 0 0 0\n"
        "cpu0 50 0 25 425 0 0 0 0\n"
        "cpu1 50 0 25 425 0 0 0 0\n"
        "cpu2 20 0 10 470 0 0 0 0\n"
        "ctxt 10000\n"
        "procs_running 2\n"
    )
    (proc / "meminfo").write_text("MemTotal: 16000000 kB\nMemAvailable: 8000000 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n")
    (proc / "loadavg").write_text("0.75 0.50 0.40 1/200 100\n")
    (proc / "uptime").write_text("1200.0 800.0\n")
    return proc, sysf


def test_hwmon_cached_at_init_and_rescans_on_filenotfound(tmp_path):
    proc, sysf = _seed_basic_proc_sys(tmp_path)
    hw_cpu = sysf / "class/hwmon/hwmon0"
    hw_cpu.mkdir(parents=True)
    (hw_cpu / "name").write_text("coretemp\n")
    (hw_cpu / "temp1_input").write_text("55000\n")

    hw_fan = sysf / "class/hwmon/hwmon1"
    hw_fan.mkdir(parents=True)
    (hw_fan / "name").write_text("dell_smm\n")
    (hw_fan / "fan1_input").write_text("1800\n")
    (hw_fan / "fan2_input").write_text("2100\n")

    col = SystemCollector(proc_root=proc, sys_root=sysf)

    # First read uses cached paths; even if hwmon dir scan were blocked, reading succeeds
    with patch.object(Path, "iterdir", side_effect=AssertionError("unexpected directory walk in Tier 0")):
        by_m = {r.metric: r for r in col.collect(tier=0)}
    assert by_m["cpu.temp_c"].value == 55.0
    assert by_m["fan.cpu_rpm"].value == 1800
    assert by_m["fan.cpu_rpm"].unit == "RPM"
    assert by_m["fan.cpu_rpm"].source == "hwmon:dell_smm"
    assert by_m["fan.gpu_rpm"].value == 2100

    # Simulate sysfs hwmon renumbering: remove hwmon1 and add hwmon2 -> FileNotFoundError triggers rescan
    (hw_fan / "fan1_input").unlink()
    (hw_fan / "fan2_input").unlink()
    hw_fan2 = sysf / "class/hwmon/hwmon2"
    hw_fan2.mkdir(parents=True)
    (hw_fan2 / "name").write_text("dell_smm\n")
    (hw_fan2 / "fan1_input").write_text("2400\n")
    (hw_fan2 / "fan2_input").write_text("2600\n")

    by_m2 = {r.metric: r for r in col.collect(tier=0)}
    assert by_m2["fan.cpu_rpm"].value == 2400
    assert by_m2["fan.gpu_rpm"].value == 2600


def test_missing_dell_smm_reports_unavailable_fans_and_tier0_zero_deep_overhead(tmp_path):
    proc, sysf = _seed_basic_proc_sys(tmp_path)
    # Create a process task tree and cpufreq dir that Tier 0 MUST NOT read
    bad_task = proc / "123/task/123"
    bad_task.mkdir(parents=True)
    (bad_task / "stat").write_text("123 (bad) R 1 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 1 1 1 " + "0 " * 30)
    cpufreq = sysf / "devices/system/cpu/cpu0/cpufreq"
    cpufreq.mkdir(parents=True)
    (cpufreq / "scaling_cur_freq").write_text("3200000\n")

    col = SystemCollector(proc_root=proc, sys_root=sysf)
    assert col.collect_deep(tier=0) is None

    by_m = {r.metric: r for r in col.collect(tier=0)}
    assert by_m["fan.cpu_rpm"].status == ReadingStatus.UNAVAILABLE
    assert by_m["fan.cpu_rpm"].unit == "RPM"
    assert by_m["fan.cpu_rpm"].source == "hwmon:dell_smm"
    assert by_m["fan.gpu_rpm"].status == ReadingStatus.UNAVAILABLE
    assert col._prev_per_cpu == {}
    assert col._last_tasks_scan_ts < 0


def test_tier1_and_tier2_hardware_deep_telemetry(tmp_path):
    proc, sysf = _seed_basic_proc_sys(tmp_path)
    hw = sysf / "class/hwmon/hwmon0"
    hw.mkdir(parents=True)
    (hw / "name").write_text("coretemp\n")
    (hw / "temp1_input").write_text("68000\n")
    (hw / "temp1_label").write_text("Package id 0\n")
    (hw / "temp2_input").write_text("65000\n")
    (hw / "temp2_label").write_text("Core 0\n")
    (hw / "temp2_crit_alarm").write_text("0\n")
    (hw / "temp6_input").write_text("58000\n")
    (hw / "temp6_label").write_text("Core 24\n")
    (hw / "temp6_crit_alarm").write_text("1\n")

    hw_fan = sysf / "class/hwmon/hwmon1"
    hw_fan.mkdir(parents=True)
    (hw_fan / "name").write_text("dell_smm\n")
    (hw_fan / "fan1_input").write_text("1200\n")
    (hw_fan / "fan2_input").write_text("1500\n")

    # P-core (cpu0, cpu1 -> core_id 0, core_cpus_list 0-1) + E-core (cpu2 -> core_id 24, core_cpus_list 2)
    for cpu_id, cid, ccl, khz, idle_vals in [
        (0, 0, "0-1", 3600000, (1000, 200000)),
        (1, 0, "0-1", 3500000, (500, 300000)),
        (2, 24, "2", 2400000, (0, 500000)),
    ]:
        cdir = sysf / f"devices/system/cpu/cpu{cpu_id}"
        (cdir / "topology").mkdir(parents=True)
        (cdir / "topology/core_id").write_text(f"{cid}\n")
        (cdir / "topology/core_cpus_list").write_text(f"{ccl}\n")
        (cdir / "cpufreq").mkdir(parents=True)
        (cdir / "cpufreq/scaling_cur_freq").write_text(f"{khz}\n")
        for st_idx, (st_name, st_time) in enumerate([("POLL", idle_vals[0]), ("C3_ACPI", idle_vals[1])]):
            st_dir = cdir / f"cpuidle/state{st_idx}"
            st_dir.mkdir(parents=True)
            (st_dir / "name").write_text(f"{st_name}\n")
            (st_dir / "time").write_text(f"{st_time}\n")

    col = SystemCollector(proc_root=proc, sys_root=sysf)

    # First Tier 1 snapshot establishes baseline deltas
    snap1 = col.collect_deep(tier=1, now=100.0)
    assert snap1 is not None
    assert snap1["fans"]["cpu_rpm"] == 1200
    assert snap1["fans"]["gpu_rpm"] == 1500
    assert "/class/hwmon/hwmon1" in snap1["fans"]["source"]
    assert len(snap1["cores"]) == 2
    assert snap1["cores"][0] == {
        "core_id": 0,
        "label": "Core 0",
        "kind": "P",
        "temp_c": 65.0,
        "crit_alarm": False,
        "source": str(hw / "temp2_input"),
    }
    assert snap1["cores"][1]["core_id"] == 24
    assert snap1["cores"][1]["kind"] == "E"
    assert snap1["cores"][1]["crit_alarm"] is True
    assert [c["kind"] for c in snap1["cpus"]] == ["P", "P", "E"]
    assert "scheduler" not in snap1

    # Advance /proc/stat and cpuidle over 1.0s and query Tier 2 hardware scope
    snap2_base = col.collect_deep(tier=2, scopes=("hardware",), now=100.0)
    assert snap2_base is not None
    assert snap2_base["scheduler"]["procs_running"] == 2
    assert snap2_base["scheduler"]["source"] == "/proc/stat"

    (proc / "stat").write_text(
        "cpu  150 0 50 900 0 0 0 0\n"
        "cpu0 100 0 25 475 0 0 0 0\n"  # +50 busy, +50 idle -> 50.0%
        "cpu1 50 0 25 525 0 0 0 0\n"   # +0 busy, +100 idle -> 0.0%
        "cpu2 45 0 10 545 0 0 0 0\n"   # +25 busy, +75 idle -> 25.0%
        "ctxt 12500\n"
        "procs_running 4\n"
    )
    # cpu0: POLL +100_000us (10%), C3_ACPI +700_000us (70%) -> C0 = 20%
    (sysf / "devices/system/cpu/cpu0/cpuidle/state0/time").write_text("101000\n")
    (sysf / "devices/system/cpu/cpu0/cpuidle/state1/time").write_text("900000\n")

    snap3 = col.collect_deep(tier=2, scopes=("hardware",), now=101.0)
    assert snap3 is not None
    assert snap3["cpus"][0]["util_pct"] == 50.0
    assert snap3["cpus"][0]["freq_mhz"] == 3600.0
    assert snap3["cpus"][0]["cstate_pct"] == {"C0": 20.0, "POLL": 10.0, "C3_ACPI": 70.0}
    assert snap3["cpus"][1]["util_pct"] == 0.0
    assert snap3["cpus"][2]["util_pct"] == 25.0
    assert snap3["cpus"][2]["freq_mhz"] == 2400.0
    assert snap3["scheduler"] == {"procs_running": 4, "ctxt_per_sec": 2500.0, "source": "/proc/stat"}
    assert "runnable_top" not in snap3


def _make_proc_stat_line(pid: int, comm: str, state: str, ppid: int, threads: int, rss_pages: int, cpu_id: int) -> str:
    # Trailing fields after ')' start at index 0 = field 3 (state) .. index 36 = field 39 (processor)
    fields = ["0"] * 40
    fields[0] = state
    fields[1] = str(ppid)
    fields[16] = "0"           # nice
    fields[17] = str(threads)  # num_threads
    fields[19] = "123456"      # starttime
    fields[20] = "4096000"     # vsize bytes
    fields[21] = str(rss_pages)
    fields[36] = str(cpu_id)   # processor
    return f"{pid} ({comm}) " + " ".join(fields) + "\n"


def test_tier2_tasks_scope_parses_paren_comm_and_throttles(tmp_path):
    proc, sysf = _seed_basic_proc_sys(tmp_path)

    # Process 101: runnable thread with spaces and ')' in comm on cpu1
    p101 = proc / "101"
    (p101 / "task/101").mkdir(parents=True)
    (p101 / "task/102").mkdir(parents=True)
    (p101 / "stat").write_text(_make_proc_stat_line(101, "Web (Main) Worker", "R", 1, 2, 1000, 1))
    (p101 / "cmdline").write_bytes(b"/usr/bin/web\x00--worker\x00")
    (p101 / "task/101/stat").write_text(_make_proc_stat_line(101, "Web (Main) Worker", "R", 1, 2, 1000, 1))
    # Sleeping thread on cpu0 MUST be skipped from runnable_threads
    (p101 / "task/102/stat").write_text(_make_proc_stat_line(102, "Idle (IO)", "S", 1, 2, 1000, 0))

    # Process 202: sleeping parent, runnable child thread on cpu1
    p202 = proc / "202"
    (p202 / "task/203").mkdir(parents=True)
    (p202 / "stat").write_text(_make_proc_stat_line(202, "python3", "S", 1, 1, 500, 0))
    (p202 / "cmdline").write_bytes(b"python3\x00app.py\x00")
    (p202 / "task/203/stat").write_text(_make_proc_stat_line(203, "pool ) thread", "R", 1, 1, 500, 1))

    col = SystemCollector(proc_root=proc, sys_root=sysf, tasks_interval_sec=4.0)
    snap1 = col.collect_deep(tier=2, scopes=("tasks",), now=100.0)
    assert snap1 is not None
    by_cpu = {c["cpu_id"]: c for c in snap1["cpus"]}
    assert by_cpu[0]["runnable_threads"] == 0
    assert by_cpu[1]["runnable_threads"] == 2
    assert len(snap1["runnable_top"]) == 2
    comms = {t["comm"] for t in snap1["runnable_top"]}
    assert comms == {"Web (Main) Worker", "pool ) thread"}
    assert len(snap1["processes"]) == 2
    assert snap1["processes"][0]["pid"] == 101
    assert snap1["processes"][0]["cmdline"] == "/usr/bin/web --worker"

    # Mutate task 102 to runnable, but within 4s throttle window -> cached result returned
    (p101 / "task/102/stat").write_text(_make_proc_stat_line(102, "Idle (IO)", "R", 1, 2, 1000, 0))
    snap2 = col.collect_deep(tier=2, scopes=("tasks",), now=102.0)
    assert snap2 is not None
    assert {c["cpu_id"]: c["runnable_threads"] for c in snap2["cpus"]}[0] == 0

    # After 4s window -> fresh scan picks up thread 102 on cpu0
    snap3 = col.collect_deep(tier=2, scopes=("tasks",), now=105.0)
    assert snap3 is not None
    assert {c["cpu_id"]: c["runnable_threads"] for c in snap3["cpus"]}[0] == 1


def test_inspect_pid_full_and_missing_and_permission_handling(tmp_path):
    proc = tmp_path / "proc"
    pdir = proc / "4242"
    (pdir / "task/4242").mkdir(parents=True)
    (pdir / "task/4243").mkdir(parents=True)
    (pdir / "fd").mkdir(parents=True)

    (pdir / "stat").write_text(_make_proc_stat_line(4242, "worker ) x", "R", 100, 2, 2500, 3))
    (pdir / "task/4242/stat").write_text(_make_proc_stat_line(4242, "worker ) x", "R", 100, 2, 2500, 3))
    (pdir / "task/4243/stat").write_text(_make_proc_stat_line(4243, "helper", "S", 100, 2, 2500, 1))
    (pdir / "status").write_text(
        "Uid:\t1000\t1000\t1000\t1000\n"
        "VmSize:\t4000 kB\n"
        "VmRSS:\t10000 kB\n"
        "VmSwap:\t128 kB\n"
        "voluntary_ctxt_switches:\t55\n"
        "nonvoluntary_ctxt_switches:\t7\n"
    )
    (pdir / "cmdline").write_bytes(b"/usr/bin/worker\x00--flag\x00")
    (pdir / "cgroup").write_text("0::/user.slice/app.scope\n")
    (pdir / "wchan").write_text("ep_poll\n")
    (pdir / "smaps_rollup").write_text("Rss: 10240 kB\nPss: 8192 kB\nSwap: 64 kB\n")
    (pdir / "io").write_text("rchar: 5000\nwchar: 1200\nread_bytes: 4096\nwrite_bytes: 0\n")
    os.symlink("/usr/bin/worker", pdir / "exe")
    # Create 70 fd symlinks to verify count=70 and sample capped at 64
    for fd_num in range(70):
        os.symlink(f"/dev/null/{fd_num}", pdir / "fd" / str(fd_num))

    res = inspect_pid(4242, proc_root=proc)
    assert res["ok"] is True
    assert res["identity"]["pid"] == 4242
    assert res["identity"]["ppid"] == 100
    assert res["identity"]["uid"] == 1000
    assert res["identity"]["comm"] == "worker ) x"
    assert res["identity"]["exe"] == "/usr/bin/worker"
    assert res["identity"]["cmdline"] == "/usr/bin/worker --flag"
    assert res["identity"]["cgroup"] == "0::/user.slice/app.scope"
    assert res["identity"]["start_ticks"] == 123456
    assert res["identity"]["source"] == f"{pdir}/stat"

    assert res["scheduler"]["state"] == "R"
    assert res["scheduler"]["wchan"] == "ep_poll"
    assert res["scheduler"]["last_cpu"] == 3
    assert res["scheduler"]["num_threads"] == 2
    assert res["scheduler"]["nice"] == 0
    assert res["scheduler"]["voluntary_ctxt_switches"] == 55
    assert res["scheduler"]["nonvoluntary_ctxt_switches"] == 7

    assert res["memory"]["rss_kib"] == 10240
    assert res["memory"]["pss_kib"] == 8192
    assert res["memory"]["swap_kib"] == 64
    assert res["memory"]["vsize_kib"] == 4000
    assert res["memory"]["source"] == f"{pdir}/smaps_rollup"

    assert res["io"] == {
        "rchar": 5000,
        "wchar": 1200,
        "read_bytes": 4096,
        "write_bytes": 0,
        "source": f"{pdir}/io",
    }
    assert res["fds"]["count"] == 70
    assert len(res["fds"]["sample"]) == 64
    assert len(res["threads"]) == 2
    assert res["threads"][0] == {"tid": 4242, "comm": "worker ) x", "state": "R", "cpu_id": 3}

    # Missing PID
    missing = inspect_pid(999999, proc_root=proc)
    assert missing["ok"] is False
    assert "not found" in missing["error"]

    # Missing files + permission errors degrade gracefully without crashing
    (pdir / "smaps_rollup").unlink()
    (pdir / "io").unlink()
    for fd_num in range(70):
        (pdir / "fd" / str(fd_num)).unlink()
    (pdir / "fd").rmdir()

    with patch("lsg.collectors.system.os.readlink", side_effect=PermissionError("EACCES")):
        res_perm = inspect_pid(4242, proc_root=proc)
    assert res_perm["ok"] is True
    assert res_perm["identity"]["exe"] is None
    assert res_perm["identity"]["exe_reason"] == "permission denied"
    assert res_perm["memory"]["rss_kib"] == 10000
    assert res_perm["memory"]["pss_kib"] is None
    assert res_perm["io"]["read_bytes"] is None
    assert "reason" in res_perm["io"]
    assert res_perm["fds"]["count"] is None
    assert "reason" in res_perm["fds"]
