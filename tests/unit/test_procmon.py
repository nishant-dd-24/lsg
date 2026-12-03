"""Unit tests for Netlink Process Connector binary struct parsing and ProcmonService."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import stat
import struct

from lsg.procmon.netlink import (
    CN_IDX_PROC,
    CN_VAL_PROC,
    NLMSG_DONE,
    NLMSG_ERROR,
    NLMSG_NOOP,
    PROC_CN_MCAST_IGNORE,
    PROC_CN_MCAST_LISTEN,
    PROC_EVENT_EXEC,
    PROC_EVENT_EXIT,
    PROC_EVENT_FORK,
    PROC_EVENT_NONE,
    nlmsg_align,
    pack_proc_cn_mcast,
    pack_proc_event,
    parse_netlink_proc_events,
)
from lsg.procmon.service import ProcmonService, default_procmon_socket_path


def test_pack_proc_cn_mcast_control_frame():
    frame = pack_proc_cn_mcast(PROC_CN_MCAST_LISTEN, seq=7, pid=4242)
    assert len(frame) == 40  # 16 nlmsghdr + 20 cn_msg + 4 mcast_op
    nl_len, nl_type, nl_flags, nl_seq, nl_pid = struct.unpack_from("=IHHII", frame, 0)
    assert (nl_len, nl_type, nl_flags, nl_seq, nl_pid) == (40, NLMSG_DONE, 0, 7, 4242)

    idx, val, c_seq, c_ack, c_len, c_flags = struct.unpack_from("=IIIIHH", frame, 16)
    assert (idx, val, c_seq, c_ack, c_len, c_flags) == (CN_IDX_PROC, CN_VAL_PROC, 7, 0, 4, 0)
    (op,) = struct.unpack_from("=I", frame, 36)
    assert op == PROC_CN_MCAST_LISTEN

    frame_ign = pack_proc_cn_mcast(PROC_CN_MCAST_IGNORE, seq=8, pid=4242, event_mask=0x3)
    assert len(frame_ign) == 44
    op2, mask2 = struct.unpack_from("=II", frame_ign, 36)
    assert (op2, mask2) == (PROC_CN_MCAST_IGNORE, 0x3)


def test_parse_netlink_fork_exec_exit_and_alignment():
    fork_payload = struct.pack("=iiii", 100, 100, 201, 200)
    exec_payload = struct.pack("=ii", 200, 200)
    exit_payload = struct.pack("=iiIIii", 200, 200, 256, 17, 100, 100)
    ack_payload = struct.pack("=I", 0)

    f_fork = pack_proc_event(PROC_EVENT_FORK, fork_payload, cpu=3, timestamp_ns=123456789)
    f_exec = pack_proc_event(PROC_EVENT_EXEC, exec_payload, cpu=4, timestamp_ns=223456789)
    f_exit = pack_proc_event(PROC_EVENT_EXIT, exit_payload, cpu=5, timestamp_ns=323456789)
    f_ack = pack_proc_event(PROC_EVENT_NONE, ack_payload, cpu=0, timestamp_ns=1)

    assert len(f_fork) == 68
    assert len(f_exec) == 60
    assert len(f_exit) == 76

    # Also interleave an NLMSG_NOOP frame and unaligned trailing padding test
    noop = struct.pack("=IHHII", 16, NLMSG_NOOP, 0, 0, 0)
    combined = noop + f_ack + f_fork + f_exec + f_exit
    parsed = parse_netlink_proc_events(combined)
    assert len(parsed) == 3

    assert parsed[0] == {
        "kind": "fork",
        "what": PROC_EVENT_FORK,
        "cpu": 3,
        "timestamp_ns": 123456789,
        "parent_pid": 100,
        "parent_tgid": 100,
        "child_pid": 201,
        "child_tgid": 200,
    }
    assert parsed[1] == {
        "kind": "exec",
        "what": PROC_EVENT_EXEC,
        "cpu": 4,
        "timestamp_ns": 223456789,
        "process_pid": 200,
        "process_tgid": 200,
    }
    assert parsed[2] == {
        "kind": "exit",
        "what": PROC_EVENT_EXIT,
        "cpu": 5,
        "timestamp_ns": 323456789,
        "process_pid": 200,
        "process_tgid": 200,
        "exit_code": 256,
        "exit_signal": 17,
        "parent_pid": 100,
        "parent_tgid": 100,
    }


def test_parse_netlink_handles_errors_wrong_connector_and_truncation():
    # Wrong connector id should be skipped
    wrong_cn = (
        struct.pack("=IHHII", 52, NLMSG_DONE, 0, 1, 1)
        + struct.pack("=IIIIHH", 99, CN_VAL_PROC, 1, 0, 16, 0)
        + b"\x00" * 16
    )
    assert parse_netlink_proc_events(wrong_cn) == []

    # NLMSG_ERROR with errno=-1 (EPERM)
    err_pkt = struct.pack("=IHHII", 20, NLMSG_ERROR, 0, 1, 1) + struct.pack("=i", -1)
    assert parse_netlink_proc_events(err_pkt) == [{"kind": "error", "errno": 1}]

    # Truncated buffer does not raise
    assert parse_netlink_proc_events(b"\x10\x00") == []
    assert parse_netlink_proc_events(b"\xff\x00\x00\x00" + b"\x00" * 12) == []
    assert nlmsg_align(17) == 20


def _write_fake_proc(
    proc_root: Path,
    pid: int,
    comm: str,
    ppid: int,
    start_ticks: int,
    rss_kib: int,
    utime_ticks: int = 0,
    stime_ticks: int = 0,
    threads: int = 1,
    cmdline: bytes = b"",
    exe_target: str = "",
    cgroup: str = "0::/user.slice/app.scope\n",
) -> None:
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    fields = ["0"] * 40
    fields[0] = "S"
    fields[1] = str(ppid)
    fields[11] = str(utime_ticks)
    fields[12] = str(stime_ticks)
    fields[17] = str(threads)
    fields[19] = str(start_ticks)
    fields[20] = "10240000"
    fields[21] = str(rss_kib // 4)
    (pdir / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n")
    (pdir / "status").write_text(f"Uid:\t1000\t1000\t1000\t1000\nVmRSS:\t{rss_kib} kB\n")
    (pdir / "cmdline").write_bytes(cmdline)
    (pdir / "cgroup").write_text(cgroup)
    (pdir / "io").write_text("read_bytes: 4096\nwrite_bytes: 1024\n")
    exe_path = pdir / "exe"
    if exe_path.is_symlink() or exe_path.exists():
        exe_path.unlink()
    if exe_target:
        os.symlink(exe_target, exe_path)


def test_procmon_service_lifecycle_sparse_sampling_and_pid_reuse(tmp_path):
    proc = tmp_path / "proc"
    (proc / "sys/kernel/random").mkdir(parents=True)
    (proc / "sys/kernel/random/boot_id").write_text("boot-test-1\n")
    (proc / "stat").write_text("cpu 0 0 0 0 0 0 0 0\nbtime 1700000000\n")

    # Seed initial process PID 10
    _write_fake_proc(proc, 10, "init-shim", ppid=1, start_ticks=100, rss_kib=4096, cmdline=b"/sbin/init-shim\x00", exe_target="/sbin/init-shim")

    svc = ProcmonService(socket_path=tmp_path / "procmon.sock", proc_root=proc, sample_interval_sec=60.0)
    seeded = svc.seed_initial_processes(now_mono=100.0)
    assert [e["type"] for e in seeded] == ["boot_init", "proc_start"]
    assert seeded[1]["data"]["pid"] == 10
    assert seeded[1]["data"]["cgroup_unit"] == "app.scope"

    # FORK new process PID 200 (start_ticks=500)
    _write_fake_proc(proc, 200, "bash", ppid=10, start_ticks=500, rss_kib=4096, cmdline=b"bash\x00", exe_target="/bin/bash")
    ev_fork = svc.handle_netlink_event(
        {"kind": "fork", "parent_pid": 10, "parent_tgid": 10, "child_pid": 200, "child_tgid": 200},
        now_mono=105.0,
    )
    assert ev_fork is not None and ev_fork["type"] == "proc_start"
    assert ev_fork["data"]["start_ticks"] == 500

    # Thread spawn inside PID 200 bumps thread_peak without emitting separate proc_start
    ev_thr = svc.handle_netlink_event(
        {"kind": "fork", "parent_pid": 200, "parent_tgid": 200, "child_pid": 201, "child_tgid": 200},
        now_mono=106.0,
    )
    assert ev_thr is None

    # EXEC inside PID 200 refreshes comm/exe/cmdline/cgroup
    _write_fake_proc(
        proc, 200, "python3", ppid=10, start_ticks=500, rss_kib=16384, threads=2,
        cmdline=b"/usr/bin/python3\x00worker.py\x00", exe_target="/usr/bin/python3",
        cgroup="0::/system.slice/worker.service\n",
    )
    ev_exec = svc.handle_netlink_event({"kind": "exec", "process_pid": 200, "process_tgid": 200}, now_mono=107.0)
    assert ev_exec is not None and ev_exec["type"] == "proc_exec"
    assert ev_exec["data"]["comm"] == "python3"
    assert ev_exec["data"]["cmdline"] == "/usr/bin/python3 worker.py"
    assert ev_exec["data"]["cgroup_unit"] == "worker.service"
    assert ev_exec["data"]["thread_peak"] == 2

    # Sparse 60s sampling: < 8 MiB and < 2% CPU -> NO sample emitted
    _write_fake_proc(proc, 200, "python3", ppid=10, start_ticks=500, rss_kib=17000, utime_ticks=10, stime_ticks=0, threads=2)
    assert svc.sample_active_processes(now_mono=167.0) == []

    # RSS jump >= 8 MiB (16384 -> 30000 KiB) -> emits proc_sample
    _write_fake_proc(proc, 200, "python3", ppid=10, start_ticks=500, rss_kib=30000, utime_ticks=15, stime_ticks=0, threads=3)
    samples = svc.sample_active_processes(now_mono=227.0)
    assert len(samples) == 1
    assert samples[0]["type"] == "proc_sample"
    assert samples[0]["data"]["rss_kib"] == 30000

    # CPU burst >= 2% over 10s (300ms = 3.0% CPU) with 0 RSS delta -> emits proc_sample
    _write_fake_proc(proc, 200, "python3", ppid=10, start_ticks=500, rss_kib=30000, utime_ticks=45, stime_ticks=0, threads=3)
    samples_cpu = svc.sample_active_processes(now_mono=237.0)
    assert len(samples_cpu) == 1
    assert samples_cpu[0]["data"]["cpu_pct"] >= 2.0

    # Thread exit does NOT close process instance
    assert svc.handle_netlink_event({"kind": "exit", "process_pid": 201, "process_tgid": 200, "exit_code": 0, "exit_signal": 0}) is None

    # Leader exit closes instance with decoded exit_code and peak_rss_kib
    ev_exit = svc.handle_netlink_event(
        {"kind": "exit", "process_pid": 200, "process_tgid": 200, "exit_code": 256, "exit_signal": 17},
        now_iso="2026-12-03T12:00:00+00:00",
    )
    assert ev_exit is not None and ev_exit["type"] == "proc_exit"
    assert ev_exit["data"]["exit_code"] == 1
    assert ev_exit["data"]["peak_rss_kib"] == 30000
    assert ev_exit["data"]["ended_at"] == "2026-12-03T12:00:00+00:00"

    # PID reuse with new start_ticks=999 produces distinct instance
    _write_fake_proc(proc, 200, "curl", ppid=10, start_ticks=999, rss_kib=2048, cmdline=b"curl\x00")
    ev_reuse = svc.handle_netlink_event(
        {"kind": "fork", "parent_pid": 10, "parent_tgid": 10, "child_pid": 200, "child_tgid": 200},
    )
    assert ev_reuse is not None and ev_reuse["data"]["start_ticks"] == 999


def test_procmon_socket_stream_and_systemd_unit(tmp_path, monkeypatch):
    monkeypatch.setenv("LSG_PROCMON_SOCKET", "~/procmon-custom.sock")
    assert default_procmon_socket_path() == Path("~/procmon-custom.sock").expanduser()

    proc = tmp_path / "proc"
    (proc / "sys/kernel/random").mkdir(parents=True)
    (proc / "sys/kernel/random/boot_id").write_text("boot-stream-1\n")
    (proc / "stat").write_text("cpu 0 0 0 0 0 0 0 0\nbtime 1700000000\n")
    _write_fake_proc(proc, 55, "seeded", ppid=1, start_ticks=50, rss_kib=1024)

    class _FakeConnector:
        def __init__(self):
            self.opened = False
            self.closed = False
            self._once = False

        def open(self):
            self.opened = True

        def recv_events(self, timeout=0.5):
            if not self._once:
                self._once = True
                _write_fake_proc(proc, 77, "live-kid", ppid=55, start_ticks=88, rss_kib=2048)
                return [{"kind": "fork", "parent_pid": 55, "parent_tgid": 55, "child_pid": 77, "child_tgid": 77}]
            import time
            time.sleep(0.05)
            return []

        def close(self):
            self.closed = True

    sock = tmp_path / "run" / "procmon.sock"
    conn = _FakeConnector()
    svc = ProcmonService(socket_path=sock, proc_root=proc, sample_interval_sec=60.0, connector=conn)

    async def _run():
        task = asyncio.create_task(svc.serve())
        for _ in range(100):
            if sock.exists() and stat.S_ISSOCK(sock.stat().st_mode):
                break
            await asyncio.sleep(0.02)
        try:
            assert stat.S_IMODE(os.stat(sock).st_mode) == 0o666
            reader, writer = await asyncio.open_unix_connection(str(sock))
            received = []
            for _ in range(3):
                line = await asyncio.wait_for(reader.readline(), timeout=2.0)
                received.append(json.loads(line.decode()))
            writer.close()
            await writer.wait_closed()
            types = [m["type"] for m in received]
            assert "boot_init" in types
            assert "proc_start" in types
            pids = {m["data"]["pid"] for m in received if m["type"] == "proc_start"}
            assert 55 in pids and 77 in pids
        finally:
            svc._stop_event.set()
            svc._async_stop.set()
            await task
        assert conn.opened and conn.closed

    asyncio.run(_run())

    unit = Path("packaging/systemd/lsg-procmon.service").read_text()
    for required in (
        "CAP_NET_ADMIN",
        "CAP_DAC_READ_SEARCH",
        "NoNewPrivileges=yes",
        "ProtectSystem=strict",
        "RuntimeDirectory=lsg",
        "IOSchedulingClass=idle",
    ):
        assert required in unit


def test_procmon_never_imports_sqlite_or_storage():
    import subprocess
    import sys

    code = (
        "import sys\n"
        "import lsg.procmon.netlink, lsg.procmon.service\n"
        "assert 'sqlite3' not in sys.modules, list(sys.modules)\n"
        "assert 'lsg.storage' not in sys.modules\n"
        "assert 'lsg.storage.db' not in sys.modules\n"
    )
    proc = subprocess.run([sys.executable, "-W", "error", "-c", code], capture_output=True, text=True, timeout=10)
    assert proc.returncode == 0, proc.stderr
