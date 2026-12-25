"""Made-up snapshots of a computer in different states, for tests and screenshots of the dashboard."""
from __future__ import annotations

import math
import random
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

# "empty" is a service that has just started, "new" one that has never run
KINDS = ("normal", "awake", "trouble", "extreme", "empty", "offline", "paused", "new")

BOOT_ID = "3f0c5a1e-6d0b-4c55-9d0e-2b8f0f6a7c11"
EARLIER = (
    "9b6a7a52-0a53-4f0b-8d35-5d3b0d1c9e01",
    "c2f0e4b8-77f1-4f7c-a1a4-0f8a4f0f6e02",
    "5d1a9c3e-2b66-4a0a-9a9f-7c1e2d3b4a03",
    "e8b7d6c5-1a2b-4c3d-8e9f-0a1b2c3d4e04",
)
LONG_NAME = "nightly-aggregation-worker-for-the-regional-sales-forecast" + "-shard" * 60
RTL_NAME = "مراقب-النظام"

PROGRAMS = (
    (4210, 1, "firefox", 1_884_160, 214, "/usr/lib/firefox/firefox"),
    (5120, 4210, "Isolated Web Co", 922_624, 31, "/usr/lib/firefox/firefox -contentproc -childID 12 -isForBrowser -prefsLen 41872 -prefMapSize 269410 tab"),
    (3391, 1, "code", 811_008, 42, "/usr/share/code/code --type=renderer --user-data-dir=/home/meera/.config/Code --standard-schemes=vscode-webview"),
    (2411, 1, "gnome-shell", 402_432, 27, "/usr/bin/gnome-shell"),
    (7702, 3391, "node", 296_960, 11, "/usr/share/code/resources/app/extensions/node_modules/typescript/lib/tsserver.js --useInferredProjectPerProjectRoot"),
    (1890, 1, "postgres", 188_416, 1, "/usr/lib/postgresql/16/bin/postgres -D /var/lib/postgresql/16/main -c config_file=/etc/postgresql/16/main/postgresql.conf"),
    (9120, 3391, "python3", 164_864, 4, "/home/meera/projects/invoices/.venv/bin/python3 manage.py runserver 0.0.0.0:8000"),
    (2690, 1, "evolution-data-", 71_680, 16, "/usr/libexec/evolution-data-server"),
    (1204, 1, "systemd-journal", 48_128, 1, "/usr/lib/systemd/systemd-journald"),
    (8801, 3391, "bash", 6_144, 1, "/bin/bash --init-file /usr/share/code/resources/app/out/vs/workbench/contrib/terminal/common/scripts/shellIntegration-bash.sh"),
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ago(**delta: float) -> str:
    return (_now() - timedelta(**delta)).isoformat()


def reading(value: Any, status: str = "OK", reason: str = "", ts: str | None = None) -> dict[str, Any]:
    return {"value": value, "status": status, "unit": "", "source": "sample", "reason": reason, "ts": ts or _now().isoformat()}


def disk(mountpoint: str, used: float | None, free: float | None = 120.0, *, mode: str = "rw", mounted: bool = True, fstype: str = "ext4") -> dict[str, Any]:
    return reading({"mountpoint": mountpoint, "mounted": mounted, "fstype": fstype, "mode": mode, "used_pct": used, "free_gib": free})


def series(around: float, swing: float, *, seed: int = 1, points: int = 60, end: datetime | None = None, spike: float | None = None) -> list[dict[str, Any]]:
    """Five minutes of readings that wander around a value, with an optional spike near the end."""
    rng, last = random.Random(seed), end or _now()
    found = []
    for i in range(points):
        value = around + swing * math.sin(i / 5 + seed) + rng.uniform(-swing, swing) / 3
        if spike is not None and points - 14 <= i < points - 6:
            value = spike - abs(points - 10 - i)
        found.append({"ts": (last - timedelta(seconds=5 * (points - 1 - i))).isoformat(), "value": round(max(0.0, value), 1), "status": "OK"})
    return found


def _limit(at: str, state: str, value: float, metric: str = "cpu.temp_c") -> dict[str, Any]:
    return {"ts": at, "category": "threshold", "severity": state, "metric": metric, "message": f"{metric} -> {state}", "data": {"value": value}}


def _wake(started: str, lasted: float, *programs: str) -> list[dict[str, Any]]:
    ended = (datetime.fromisoformat(started) + timedelta(seconds=lasted)).isoformat()
    culprits = [{"pid": 4000 + i, "comm": name[:15], "cmdline": f"/usr/bin/{name}"} for i, name in enumerate(programs)]
    return [
        {"ts": started, "category": "gpu_wake", "severity": "INFO", "metric": "gpu.runtime_status", "message": "dGPU woke", "data": {"culprits": culprits, "started_at": started}},
        {"ts": ended, "category": "gpu_sleep", "severity": "INFO", "metric": "gpu.runtime_status", "message": "dGPU slept", "data": {"active_duration_sec": lasted, "started_at": started}},
    ]


def _service(at: str, message: str) -> dict[str, Any]:
    return {"ts": at, "category": "daemon", "severity": "INFO", "metric": "", "message": message, "data": {}}


def events(kind: str = "normal") -> list[dict[str, Any]]:
    """Stored events, newest first, as the daemon returns them."""
    if kind in ("empty", "new"):
        return []
    found = [
        _service(_ago(days=9, hours=2), "LSG daemon v0.1.0 started"),
        _limit(_ago(days=9, hours=1), "WARN", 87.2, "memory.used_pct"), _limit(_ago(days=9, minutes=52), "NORMAL", 61.0, "memory.used_pct"),
        _service(_ago(days=9), "LSG daemon stopped"),
        _service(_ago(days=1, hours=5), "LSG daemon v0.1.0 started"),
        *_wake(_ago(days=1, hours=4), 41.0, "gnome-shell", "firefox"),
        _limit(_ago(days=1, hours=3), "CRITICAL", 96.0), _limit(_ago(days=1, hours=2, minutes=59), "NORMAL", 71.0),
        _service(_ago(days=1, hours=1), "LSG daemon stopped"),
        _service(_ago(hours=3), "LSG daemon v0.1.0 started"),
    ]
    for minutes in (120, 104, 91, 80):
        found += _wake(_ago(minutes=minutes), 20.0 + minutes / 9, "firefox", "code", "gnome-shell", "xdg-desktop-portal-gnome")
    for minutes, peak in ((64, 83.0), (58, 88.0), (47, 91.0)):
        found += [_limit(_ago(minutes=minutes), "WARN", peak), _limit(_ago(minutes=minutes - 1), "NORMAL", 66.0)]
    if kind == "trouble":
        found += [
            {"ts": _ago(minutes=40), "category": "recovery", "severity": "WARN", "metric": "", "message": "Previous boot session ended without clean shutdown", "data": {}},
            _limit(_ago(minutes=6), "WARN", 91.0, "memory.used_pct"),
            _limit(_ago(minutes=2), "CRITICAL", 97.0),
        ]
    if kind == "extreme":
        found += _wake(_ago(minutes=30), 93784.0, LONG_NAME, RTL_NAME, *(f"worker-{i}" for i in range(40)))
        found.append({"ts": _ago(minutes=20), "category": "maintenance", "severity": "WARN", "metric": "", "message": f"Could not remove {LONG_NAME * 2}", "data": {}})
    return [{"id": i, **event} for i, event in enumerate(found, 1)][::-1]


def _deep(kind: str) -> dict[str, Any]:
    rng = random.Random(11)
    hot = 38 if kind == "trouble" else 0
    kinds = [("P", 2)] * 6 + [("E", 1)] * 4 if kind != "extreme" else [("", 2)] * 64
    cores, cpus = [], []
    for core_id, (core_kind, threads) in enumerate(kinds):
        cores.append({"core_id": core_id * 4, "label": f"Core {core_id * 4}", "kind": core_kind, "temp_c": 51.0 + hot + rng.randint(0, 8), "crit_alarm": False})
        for _ in range(threads):
            busy = rng.uniform(1, 30) if kind != "trouble" else rng.uniform(70, 100)
            rest = 100 - busy
            cpus.append({
                "cpu_id": len(cpus), "core_id": core_id * 4, "kind": core_kind, "util_pct": round(busy, 1), "freq_mhz": rng.choice((800.0, 2400.0, 4500.0)),
                "cstate_pct": {"C0": busy, "POLL": 0.0, "C1E": rest * 0.1, "C6": rest * 0.3, "C10": rest * 0.6},
            })
    programs = [
        {"pid": pid, "ppid": parent, "comm": name, "state": "R" if pid == 9120 else "S", "cpu_id": pid % 16, "threads": threads, "rss_kib": size, "cmdline": command}
        for pid, parent, name, size, threads, command in PROGRAMS
    ]
    if kind == "trouble":
        programs.append({"pid": 9544, "ppid": 9120, "comm": "convert", "state": "Z", "cpu_id": 3, "threads": 1, "rss_kib": 0, "cmdline": ""})
    if kind == "extreme":
        programs.append({"pid": 4_194_303, "ppid": 1, "comm": LONG_NAME[:15], "state": "D", "cpu_id": 127, "threads": 32_768, "rss_kib": 1_572_864_000, "cmdline": f"/opt/{LONG_NAME} --config={LONG_NAME * 2}"})
        programs.append({"pid": 77, "ppid": 1, "comm": RTL_NAME, "state": "S", "cpu_id": 1, "threads": 1, "rss_kib": 512, "cmdline": f"/opt/{RTL_NAME}/run"})
        programs += [{**programs[i % 10], "pid": 20_000 + i} for i in range(18)]
    return {
        "cores": cores, "cpus": cpus, "fans": {"cpu_rpm": 2680, "gpu_rpm": 2510}, "processes": programs,
        "scheduler": {"procs_running": 2, "ctxt_per_sec": 1_234_567.8 if kind == "extreme" else 14_210.4},
        "runnable_top": [{"pid": 9120, "tid": 9120, "comm": "python3", "cpu_id": 4}],
    }


def snapshot(kind: str = "normal") -> dict[str, Any]:
    """What the dashboard's reader hands to a page."""
    if kind not in KINDS:
        raise ValueError(kind)
    data: dict[str, Any] = {
        "daemon_up": kind not in ("offline", "new"), "paused": kind == "paused", "deep": None, "boot_id": BOOT_ID, "started_at": _ago(hours=3),
        "procmon_connected": kind != "trouble", "readings": {}, "events": events(kind), "all_events": events(kind), "recovery": None,
        "series": {}, "audit": {}, "workloads": {"ollama_models": [], "docker": {"available": False, "containers": []}, "vms": []},
        "action_refusals": {"signal": None, "unload": None},
    }
    if kind in ("empty", "new"):
        return {**data, "started_at": None, "procmon_connected": False}
    trouble, extreme = kind == "trouble", kind == "extreme"
    old = _ago(hours=2) if kind == "offline" else None
    asleep = kind not in ("awake", "trouble", "extreme")

    def ok(value: Any) -> dict[str, Any]:
        return reading(value, ts=old)

    readings = {
        "cpu.temp_c": ok(97.0 if trouble else 54.0), "cpu.package_temp_c": ok(99.0 if trouble else 61.0), "cpu.util_pct": ok(93.4 if trouble else 11.6),
        "memory.used_pct": ok(91.3 if trouble else 58.7), "memory.used_gib": ok(28.4 if trouble else 18.3), "memory.total_gib": ok(31.1),
        "swap.used_pct": ok(74.0 if trouble else 2.1), "swap.used_gib": ok(5.9 if trouble else 0.2), "swap.total_gib": ok(8.0),
        "swap.in_kib_s": ok(18_432.0 if trouble else 0.0), "swap.out_kib_s": ok(1_228.8 if trouble else 0.0), "nvme.temp_c": ok(44.0), "fan.cpu_rpm": ok(4870 if trouble else 2680), "fan.gpu_rpm": ok(2510),
        "system.load_1m": ok(18.42 if trouble else 1.31), "system.uptime_sec": ok(276_840.0 if extreme else 10_980.0),
        "fs.root.state": disk("/", 87.4 if trouble else 41.2, 58.3 if trouble else 271.9),
        "fs.home.state": disk("/home", 63.0, 344.7),
        "services.summary": ok({"docker": "active", "postgresql": "failed" if trouble else "active", "nginx": "active", "redis-server": "inactive", "ollama": "inactive" if asleep else "active"}),
    }
    if trouble:
        readings["fs.archive.state"] = disk("/mnt/archive", 95.2, 23.4, mode="ro", fstype="ntfs3")
        readings["fs.backup.state"] = disk("/mnt/backup", None, None, mounted=False)
    if extreme:
        readings |= {f"fs.d{i}.state": disk(f"/srv/{LONG_NAME[:80]}/{i}", 12.0 + i * 8, 10_240.5 - i * 900) for i in range(10)}
        readings["services.summary"] = ok({f"{LONG_NAME[:60]}-{i}": ("active", "inactive", "activating", "failed")[i % 4] for i in range(32)} | {RTL_NAME: "active"})
    names = ("gpu.temp_c", "gpu.util_pct", "gpu.vram_used_mib", "gpu.vram_total_mib", "gpu.vram_pct", "gpu.power_w", "gpu.power_limit_w")
    if asleep:
        readings |= {name: reading(None, "SUSPENDED", "dGPU runtime-suspended (D3cold)", old) for name in names}
        readings["gpu.processes"] = reading([], "SUSPENDED", "dGPU runtime-suspended (D3cold)", old)
    else:
        readings |= dict(zip(names, map(ok, (84.0 if trouble else 67.0, 96.0 if trouble else 42.0, 7830 if trouble else 5120, 8188, 95.6 if trouble else 62.5, 109.0 if trouble else 61.0, 115.0))))
        programs = [
            {"pid": 9120, "name": "/home/meera/projects/invoices/.venv/bin/python3", "type": "C", "mib": 3840, "cmdline": "python3 train.py --epochs 40"},
            {"pid": 2411, "name": "gnome-shell", "type": "G", "mib": 212, "cmdline": "/usr/bin/gnome-shell"},
            {"pid": 4210, "name": "firefox", "type": "G", "mib": 418, "cmdline": "/usr/lib/firefox/firefox"},
        ]
        if extreme:
            programs = [{"pid": 30_000 + i, "name": f"{LONG_NAME}-{i}", "type": "C", "mib": 100 + i, "cmdline": LONG_NAME} for i in range(12)]
        readings["gpu.processes"] = ok(programs)
        data["workloads"] = {
            "ollama_models": [{"name": "qwen2.5-coder:7b-instruct-q4_K_M", "vram_mib": 4710, "expires_at": ""}] if not extreme else [{"name": LONG_NAME, "vram_mib": 1_048_576, "expires_at": ""}],
            "docker": {"available": True, "containers": [
                {"id": "a1", "name": "invoices-db", "status": "Up 3 hours (healthy)", "image": "postgres:16-alpine"},
                {"id": "b2", "name": "invoices-queue", "status": "Up 3 hours (unhealthy)" if trouble else "Up 3 hours", "image": "rabbitmq:3.13-management"},
                *([{"id": "c3", "name": LONG_NAME, "status": "Restarting (137) 4 seconds ago", "image": f"registry.example.org/{LONG_NAME}:latest"}] if extreme else []),
            ]},
            "vms": [
                {"name": "gitbox-win", "kind": "KVM", "state": "running", "pid": 83275, "started_at": _ago(minutes=5), "memory_mib": 4096, "used_mib": 4153, "cpus": 6},
                *([{"name": LONG_NAME, "kind": "Android emulator", "state": "paused", "pid": 4_194_304, "started_at": _ago(hours=900),
                    "memory_mib": None, "used_mib": 1_048_576, "cpus": 256}] if extreme else []),
                {"name": "windows-11-test", "kind": "libvirt", "state": "off", "pid": None, "started_at": None, "memory_mib": None, "used_mib": None, "cpus": None},
            ],
        }
    if trouble:
        data["action_refusals"] = {"signal": "Refused: observe-only mode is on", "unload": "Refused: observe-only mode is on"}
        data["recovery"] = {
            "detected_at": _ago(hours=3), "current_boot_id": BOOT_ID, "previous_boot_id": EARLIER[0], "previous_last_seen": _ago(hours=4),
            "previous_services": {"docker": "active", "postgresql": "active", "nginx": "inactive"},
        }
    elif not extreme:
        data["recovery"] = {"current_boot_id": EARLIER[1], "previous_last_seen": _ago(days=17), "previous_services": {}}
    data["readings"] = readings
    end = datetime.fromisoformat(old) if old else _now()
    data["series"] = {
        "cpu.temp_c": series(88 if trouble else 54, 4, end=end, spike=97 if trouble else None), "cpu.util_pct": series(80 if trouble else 14, 9, seed=2, end=end),
        "memory.used_pct": series(90 if trouble else 58, 1.5, seed=3, end=end), "swap.used_pct": series(74 if trouble else 2, 0.3, seed=4, end=end),
        **({} if asleep else {"gpu.temp_c": series(82 if trouble else 66, 3, seed=5, end=end), "gpu.util_pct": series(50, 30, seed=6, end=end), "gpu.vram_pct": series(62, 2, seed=7, end=end)}),
    }
    names = [f"{LONG_NAME}-{i}" for i in range(12)] if extreme else ["chrome", "firefox", "gnome-shell"]
    data["swap"] = {
        "areas": [{"path": f"/{LONG_NAME}.img" if extreme else "/swap.img", "kind": "file", "size_kib": 8_388_604, "used_kib": 6_186_598 if trouble else 209_715}],
        "programs": [{"name": name, "processes": 26 if i == 0 else 1, "swap_kib": 102_400 // (i + 1)} for i, name in enumerate(names)],
        "in_kib": 441_848, "out_kib": 2_544_608,
    }
    data["deep"] = _deep(kind) if kind != "offline" else None
    data["audit"] = {
        "sysrq": {"value": 176 if trouble else 244, "flags": ["sync(S)", "remount-ro(U)", "reboot(B/O)"] if trouble else ["keyboard(R)", "sync(S)", "remount-ro(U)", "signal(E/I)", "reboot(B/O)"],
                  "persistent_source": "/usr/lib/sysctl.d/55-magic-sysrq.conf (kernel.sysrq = 176)" if trouble else "/etc/sysctl.d/99-sysrq.conf (kernel.sysrq = 244)",
                  "reisub_ready": not trouble, "target": 244, "target_met": not trouble},
        "writeback": {"dirty_expire_sec": 30.0, "dirty_writeback_sec": 5.0},
        "ntfs_shared": {"mountpoint": "/mnt/archive", "mounted": True, "fstype": "ntfs3", "mode": "ro" if trouble else "rw", "dirty_warning": trouble},
    }
    if kind == "offline":
        data |= {"started_at": None, "procmon_connected": False, "all_events": None}
    return data


def _instance(boot_id: str, pid: int, name: str, command: str, *, began: float, lasted: float | None, code: int | None = 0, peak: int = 182_272, parent: int = 3391) -> dict[str, Any]:
    """A recorded process that began so many minutes ago."""
    return {
        "boot_id": boot_id, "pid": pid, "start_ticks": pid * 100, "ppid": parent, "uid": 1000, "comm": name[:15], "exe": command.split(" ")[0], "cmdline": command,
        "cgroup_unit": "app-code.scope", "started_at": _ago(minutes=began), "ended_at": _ago(minutes=began - lasted) if lasted is not None else None,
        "exit_code": code if lasted is not None else None, "peak_rss_kib": peak, "cpu_user_ms": 1840, "cpu_sys_ms": 260, "io_read_bytes": 48_234_496,
        "io_write_bytes": 1_310_720, "thread_peak": 9,
    }


def history(kind: str = "normal") -> list[dict[str, Any]]:
    old = EARLIER[0]
    rows = [
        _instance(old, 9120, "python3", "/home/meera/projects/invoices/.venv/bin/python3 manage.py runserver 0.0.0.0:8000", began=58, lasted=None),
        _instance(old, 9301, "pytest", "/home/meera/projects/invoices/.venv/bin/pytest -q tests/unit", began=41, lasted=1.4, code=1),
        _instance(old, 9377, "ffmpeg", "/usr/bin/ffmpeg -i lecture-03.mkv -c:v libx264 -crf 22 lecture-03.mp4", began=36, lasted=17, code=139, peak=1_402_880),
        _instance(old, 9410, "node", "/usr/bin/node build/index.js", began=30, lasted=12, code=137, peak=6_291_456),
        _instance(old, 9466, "grep", "", began=22, lasted=0.004, code=1, peak=0),
        _instance(old, 9502, "evolution-data-", "/usr/libexec/evolution-data-server", began=20, lasted=3, code=143),
    ]
    if kind == "extreme":
        rows.append(_instance(old, 4_194_303, LONG_NAME, f"/opt/{LONG_NAME} {LONG_NAME}", began=50_000, lasted=48_000, code=255, peak=1_572_864_000))
        rows += [_instance(old, 10_000 + i, "sh", f"/bin/sh -c 'echo {i}'", began=19 - i / 10, lasted=0.02) for i in range(143)]
    return rows


def answer(kind: str = "normal") -> Callable[[str, dict[str, Any] | None], dict[str, Any] | None]:
    """Stand-in for the daemon's replies to a page's own questions."""

    def boots() -> list[dict[str, Any]]:
        def session(boot_id: str, began: float, lasted: float | None, clean: bool = True, programs: int = 2053) -> dict[str, Any]:
            return {"boot_id": boot_id, "started_at": _ago(hours=began), "ended_at": _ago(hours=began - lasted) if lasted is not None else None, "clean_shutdown": clean, "kernel": "6.14.0-37-generic", "process_count": programs}

        return [
            session(BOOT_ID, 3.05, None, False, 74_314), session(EARLIER[0], 29, 4.2, kind != "trouble"), session(EARLIER[1], 53, 7.6, programs=139_095),
            session(EARLIER[2], 60, -5.5), session(EARLIER[3], 420, None, False),
        ]

    def reply(cmd: str, extra: dict[str, Any] | None = None) -> dict[str, Any] | None:
        extra = extra or {}
        if kind in ("offline", "new"):
            return None
        if cmd == "boot_sessions":
            return {"ok": True, "boot_sessions": [] if kind == "empty" else boots()[: extra.get("limit", 60)]}
        if cmd == "process_history":
            if kind == "trouble":
                return {"ok": False, "error": "database disk image is malformed"}
            rows = [] if kind == "empty" else history(kind)
            if "comm" in extra:
                rows = [r for r in rows if extra["comm"].lower() in r["comm"].lower()]
            return {"ok": True, "processes": rows, "count": len(rows)}
        if cmd == "process_timeline":
            row = next((r for r in history(kind) if r["pid"] == extra["pid"]), None)
            if row is None:
                return {"ok": False, "error": "Process instance not found"}
            began = datetime.fromisoformat(row["started_at"])
            samples = [
                {"ts": (began + timedelta(seconds=5 * i)).isoformat(), "state": "S", "cpu_pct": 40 + 35 * math.sin(i / 6), "rss_kib": 90_000 + i * 2_100, "num_threads": 9}
                for i in range(60) if not 30 <= i < 38
            ]
            parent = _instance(row["boot_id"], 3391, "code", PROGRAMS[2][5], began=170, lasted=None)
            children = [_instance(row["boot_id"], 9600 + i, "sh", f"/bin/sh -c 'echo {i}'", began=20, lasted=0.1, code=i % 2) for i in range(26 if kind == "extreme" else 2)]
            seen = [{"id": 1, **_limit(row["started_at"], "WARN", 88.0)}, {"id": 2, **_limit(_ago(minutes=4), "NORMAL", 61.0)}]
            return {"ok": True, "instance": row, "parent": parent, "children": children, "samples": samples, "overlapping_events": seen}
        if cmd == "inspect_pid":
            program = next((p for p in _deep(kind)["processes"] if p["pid"] == extra["pid"]), None)
            if program is None:
                return {"ok": False, "error": f"Process {extra['pid']} not found"}
            private = program["pid"] == 1890
            return {
                "ok": True, "pid": program["pid"],
                "identity": {**program, "uid": 1000, "exe": program["cmdline"].split(" ")[0], "cgroup": "/user.slice/user-1000.slice/app-code.scope"},
                "scheduler": {"state": program["state"], "wchan": "do_epoll_wait", "last_cpu": program["cpu_id"], "nice": 0, "voluntary_ctxt_switches": 38_940, "nonvoluntary_ctxt_switches": 54},
                "memory": {"rss_kib": program["rss_kib"], "pss_kib": None if private else program["rss_kib"] // 2, "swap_kib": 0, "vsize_kib": program["rss_kib"] * 9},
                "io": {"reason": "Belongs to another user"} if private else {"rchar": 9_812_213, "wchar": 1_204, "read_bytes": 4_812_800, "write_bytes": 0},
                "fds": {"count": 96, "sample": [{"fd": i, "target": f"/home/meera/projects/invoices/static/bundle-{i}.js"} for i in range(64)]},
                "threads": [{"tid": program["pid"] + i, "comm": f"worker-{i}", "state": "S", "cpu_id": i} for i in range(min(program["threads"], 80))],
            }
        return {"ok": True}

    return reply
