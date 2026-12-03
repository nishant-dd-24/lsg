"""Privileged Netlink process lifecycle broadcaster (`lsg-procmon`).

Captures kernel FORK/EXEC/EXIT events via AF_NETLINK + cn_proc and streams
newline-delimited JSON envelopes over a local UNIX socket to `lsgd`.
Never touches SQLite directly (single-writer discipline).
"""
from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import signal
import socket
import threading
import time
from typing import Any

from lsg.collectors.system import (
    _PAGE_SIZE_KIB,
    _parse_kib_field,
    _parse_proc_stat_line,
    _parse_status_file,
    _read_cmdline,
    _safe_int,
)
from lsg.common.logging import configure_logging
from lsg.procmon.netlink import NetlinkProcConnector


def _read_boot_id(proc_root: Path = Path("/proc")) -> str:
    try:
        return (proc_root / "sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return "unknown"

try:
    _CLK_TCK = max(1, int(os.sysconf("SC_CLK_TCK")))
except (AttributeError, ValueError, OSError):
    _CLK_TCK = 100

RSS_SAMPLE_DELTA_KIB = 8 * 1024  # 8 MiB
CPU_SAMPLE_MIN_PCT = 2.0


def default_procmon_socket_path() -> Path:
    env_val = os.environ.get("LSG_PROCMON_SOCKET", "").strip()
    if env_val:
        return Path(env_val).expanduser()
    return Path("/run/lsg/procmon.sock")


def _read_boot_time_sec(proc_root: Path) -> float | None:
    try:
        for line in (proc_root / "stat").read_text(errors="replace").splitlines():
            if line.startswith("btime "):
                parts = line.split()
                if len(parts) >= 2:
                    return float(parts[1])
    except (OSError, ValueError):
        return None
    return None


def _parse_cgroup_unit(proc_dir: Path) -> str:
    try:
        raw = (proc_dir / "cgroup").read_text(errors="replace")
    except OSError:
        return ""
    chosen = ""
    for line in raw.splitlines():
        parts = line.split(":", 2)
        if len(parts) == 3:
            if parts[0] == "0":
                chosen = parts[2].strip()
                break
            if not chosen:
                chosen = parts[2].strip()
    if not chosen:
        return ""
    stripped = chosen.rstrip("/")
    if not stripped:
        return "/"
    return stripped.rsplit("/", 1)[-1]


def _read_proc_io(proc_dir: Path) -> tuple[int | None, int | None]:
    try:
        raw = (proc_dir / "io").read_text(errors="replace")
    except OSError:
        return None, None
    read_b: int | None = None
    write_b: int | None = None
    for line in raw.splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        ks = k.strip()
        if ks == "read_bytes":
            read_b = _parse_kib_field(v)
        elif ks == "write_bytes":
            write_b = _parse_kib_field(v)
    return read_b, write_b


def _normalize_exit_code(raw_code: int) -> int:
    code = int(raw_code)
    if code >= 256 and (code & 0xFF) == 0:
        return (code >> 8) & 0xFF
    return code


def read_proc_snapshot(
    pid: int,
    proc_root: Path = Path("/proc"),
    boot_id: str = "",
    btime_sec: float | None = None,
) -> dict[str, Any] | None:
    """Read process metadata and resource counters from /proc/<pid>."""
    pdir = proc_root / str(int(pid))
    try:
        raw_stat = (pdir / "stat").read_text(errors="replace")
    except OSError:
        return None
    parsed = _parse_proc_stat_line(raw_stat)
    if parsed is None:
        return None
    _, comm, fields = parsed
    start_ticks = _safe_int(fields, 19)
    if start_ticks is None:
        return None

    state = fields[0] if fields else "?"
    ppid = _safe_int(fields, 1)
    utime_ticks = _safe_int(fields, 11) or 0
    stime_ticks = _safe_int(fields, 12) or 0
    num_threads = max(1, _safe_int(fields, 17) or 1)
    rss_pages = _safe_int(fields, 21) or 0

    status_map = _parse_status_file(pdir / "status")
    uid = _parse_kib_field(status_map.get("Uid")) if "Uid" in status_map else None
    vm_rss = _parse_kib_field(status_map.get("VmRSS"))
    rss_kib = vm_rss if vm_rss is not None else (rss_pages * _PAGE_SIZE_KIB)

    try:
        exe = os.readlink(pdir / "exe")
    except OSError:
        exe = ""

    cmdline = _read_cmdline(pdir)
    if len(cmdline) > 1024:
        cmdline = cmdline[:1024]
    cgroup_unit = _parse_cgroup_unit(pdir)
    io_read, io_write = _read_proc_io(pdir)

    if btime_sec is not None:
        started_at = datetime.fromtimestamp(
            btime_sec + (start_ticks / _CLK_TCK), tz=timezone.utc
        ).isoformat()
    else:
        started_at = datetime.now(timezone.utc).isoformat()

    cpu_user_ms = int(utime_ticks * 1000 / _CLK_TCK)
    cpu_sys_ms = int(stime_ticks * 1000 / _CLK_TCK)

    return {
        "boot_id": boot_id,
        "pid": int(pid),
        "start_ticks": int(start_ticks),
        "ppid": ppid,
        "uid": uid,
        "comm": comm,
        "exe": exe,
        "cmdline": cmdline,
        "cgroup_unit": cgroup_unit,
        "started_at": started_at,
        "state": state,
        "rss_kib": rss_kib,
        "peak_rss_kib": rss_kib,
        "cpu_user_ms": cpu_user_ms,
        "cpu_sys_ms": cpu_sys_ms,
        "io_read_bytes": io_read,
        "io_write_bytes": io_write,
        "num_threads": num_threads,
        "thread_peak": num_threads,
    }


def _instance_payload(entry: dict[str, Any], ended_at: str | None = None, exit_code: int | None = None) -> dict[str, Any]:
    return {
        "boot_id": entry["boot_id"],
        "pid": entry["pid"],
        "start_ticks": entry["start_ticks"],
        "ppid": entry.get("ppid"),
        "uid": entry.get("uid"),
        "comm": entry.get("comm", ""),
        "exe": entry.get("exe", ""),
        "cmdline": entry.get("cmdline", ""),
        "cgroup_unit": entry.get("cgroup_unit", ""),
        "started_at": entry["started_at"],
        "ended_at": ended_at,
        "exit_code": exit_code,
        "peak_rss_kib": entry.get("peak_rss_kib"),
        "cpu_user_ms": entry.get("cpu_user_ms"),
        "cpu_sys_ms": entry.get("cpu_sys_ms"),
        "io_read_bytes": entry.get("io_read_bytes"),
        "io_write_bytes": entry.get("io_write_bytes"),
        "thread_peak": entry.get("thread_peak"),
    }


class ProcmonService:
    """Tracks live process lifecycles and broadcasts JSONL events over procmon.sock."""

    def __init__(
        self,
        socket_path: Path | None = None,
        proc_root: Path = Path("/proc"),
        sample_interval_sec: float = 60.0,
        ring_maxlen: int = 2000,
        socket_mode: int = 0o666,
        connector: NetlinkProcConnector | None = None,
    ) -> None:
        self.logger = configure_logging("INFO")
        self.socket_path = socket_path or default_procmon_socket_path()
        self.proc_root = proc_root
        self.sample_interval_sec = max(1.0, float(sample_interval_sec))
        self.socket_mode = socket_mode
        self.connector = connector or NetlinkProcConnector()

        self.boot_id = _read_boot_id(self.proc_root)
        self.kernel = platform.release()
        self.started_at = datetime.now(timezone.utc).isoformat()
        self._btime_sec = _read_boot_time_sec(self.proc_root)

        self._state_lock = threading.Lock()
        self._active: dict[tuple[int, int], dict[str, Any]] = {}
        self._by_pid: dict[int, tuple[int, int]] = {}
        self._ring: deque[dict[str, Any]] = deque(maxlen=max(100, int(ring_maxlen)))

        self._subscribers_lock = threading.Lock()
        self._subscribers: set[asyncio.Queue[str]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_event = threading.Event()
        self._async_stop: asyncio.Event | None = None

    def _emit_envelope(self, ev_type: str, data: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
        env: dict[str, Any] = {"type": ev_type}
        if data is not None:
            env["data"] = data
        env.update(extra)
        with self._state_lock:
            self._ring.append(env)
        self._broadcast_envelope(env)
        return env

    def _broadcast_envelope(self, env: dict[str, Any]) -> None:
        line = json.dumps(env, separators=(",", ":")) + "\n"
        loop = self._loop
        if loop is None or loop.is_closed():
            return

        def _enqueue() -> None:
            with self._subscribers_lock:
                subs = list(self._subscribers)
            for q in subs:
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    q.put_nowait(line)
                except asyncio.QueueFull:
                    pass

        try:
            loop.call_soon_threadsafe(_enqueue)
        except RuntimeError:
            pass

    def seed_initial_processes(self, now_mono: float | None = None) -> list[dict[str, Any]]:
        """Emit boot_init and seed already-running /proc/<pid> entries."""
        t_now = time.monotonic() if now_mono is None else now_mono
        emitted: list[dict[str, Any]] = []
        emitted.append(
            self._emit_envelope(
                "boot_init",
                boot_id=self.boot_id,
                started_at=self.started_at,
                kernel=self.kernel,
            )
        )
        try:
            pid_dirs = sorted(
                (p for p in self.proc_root.iterdir() if p.name.isdigit() and p.is_dir()),
                key=lambda p: int(p.name),
            )
        except OSError:
            pid_dirs = []

        for pdir in pid_dirs:
            pid = int(pdir.name)
            snap = read_proc_snapshot(pid, self.proc_root, self.boot_id, self._btime_sec)
            if snap is None:
                continue
            key = (snap["pid"], snap["start_ticks"])
            snap["_last_sample_rss_kib"] = snap["rss_kib"]
            snap["_last_sample_cpu_ms"] = snap["cpu_user_ms"] + snap["cpu_sys_ms"]
            snap["_last_sample_mono"] = t_now
            snap["_cur_threads"] = snap["num_threads"]
            with self._state_lock:
                self._active[key] = snap
                self._by_pid[pid] = key
            emitted.append(self._emit_envelope("proc_start", _instance_payload(snap)))
        return emitted

    def handle_netlink_event(
        self,
        ev: dict[str, Any],
        now_mono: float | None = None,
        now_iso: str | None = None,
    ) -> dict[str, Any] | None:
        """Process a parsed Netlink event and emit a lifecycle envelope if applicable."""
        kind = ev.get("kind")
        t_now = time.monotonic() if now_mono is None else now_mono
        stamp = now_iso or datetime.now(timezone.utc).isoformat()

        if kind == "fork":
            child_pid = int(ev["child_pid"])
            child_tgid = int(ev["child_tgid"])
            parent_tgid = int(ev["parent_tgid"])

            if child_pid != child_tgid:
                # Thread spawn inside existing thread group
                with self._state_lock:
                    leader_key = self._by_pid.get(child_tgid)
                    leader = self._active.get(leader_key) if leader_key else None
                    if leader is not None:
                        leader["_cur_threads"] = int(leader.get("_cur_threads", 1)) + 1
                        leader["thread_peak"] = max(int(leader.get("thread_peak") or 1), leader["_cur_threads"])
                return None

            snap = read_proc_snapshot(child_tgid, self.proc_root, self.boot_id, self._btime_sec)
            if snap is None:
                return None
            if snap.get("ppid") is None:
                snap["ppid"] = parent_tgid
            key = (snap["pid"], snap["start_ticks"])
            snap["_last_sample_rss_kib"] = snap["rss_kib"]
            snap["_last_sample_cpu_ms"] = snap["cpu_user_ms"] + snap["cpu_sys_ms"]
            snap["_last_sample_mono"] = t_now
            snap["_cur_threads"] = snap["num_threads"]
            with self._state_lock:
                self._active[key] = snap
                self._by_pid[child_tgid] = key
            return self._emit_envelope("proc_start", _instance_payload(snap))

        if kind == "exec":
            tgid = int(ev["process_tgid"])
            snap = read_proc_snapshot(tgid, self.proc_root, self.boot_id, self._btime_sec)
            if snap is None:
                return None
            key = (snap["pid"], snap["start_ticks"])
            with self._state_lock:
                existing = self._active.get(key)
                if existing is None:
                    snap["_last_sample_rss_kib"] = snap["rss_kib"]
                    snap["_last_sample_cpu_ms"] = snap["cpu_user_ms"] + snap["cpu_sys_ms"]
                    snap["_last_sample_mono"] = t_now
                    snap["_cur_threads"] = snap["num_threads"]
                    self._active[key] = snap
                    self._by_pid[tgid] = key
                    ev_type = "proc_start"
                    payload = _instance_payload(snap)
                else:
                    existing["comm"] = snap["comm"]
                    existing["exe"] = snap["exe"]
                    existing["cmdline"] = snap["cmdline"]
                    existing["cgroup_unit"] = snap["cgroup_unit"]
                    existing["uid"] = snap["uid"] if snap["uid"] is not None else existing.get("uid")
                    existing["peak_rss_kib"] = max(int(existing.get("peak_rss_kib") or 0), snap["rss_kib"])
                    existing["thread_peak"] = max(int(existing.get("thread_peak") or 1), snap["num_threads"])
                    existing["cpu_user_ms"] = snap["cpu_user_ms"]
                    existing["cpu_sys_ms"] = snap["cpu_sys_ms"]
                    existing["_last_sample_rss_kib"] = snap["rss_kib"]
                    existing["_last_sample_cpu_ms"] = snap["cpu_user_ms"] + snap["cpu_sys_ms"]
                    existing["_last_sample_mono"] = t_now
                    if snap["io_read_bytes"] is not None:
                        existing["io_read_bytes"] = snap["io_read_bytes"]
                    if snap["io_write_bytes"] is not None:
                        existing["io_write_bytes"] = snap["io_write_bytes"]
                    ev_type = "proc_exec"
                    payload = _instance_payload(existing)
            return self._emit_envelope(ev_type, payload)

        if kind == "exit":
            pid = int(ev["process_pid"])
            tgid = int(ev["process_tgid"])
            if pid != tgid:
                with self._state_lock:
                    leader_key = self._by_pid.get(tgid)
                    leader = self._active.get(leader_key) if leader_key else None
                    if leader is not None:
                        leader["_cur_threads"] = max(1, int(leader.get("_cur_threads", 1)) - 1)
                return None

            exit_code = _normalize_exit_code(int(ev.get("exit_code", 0)))
            with self._state_lock:
                key = self._by_pid.pop(tgid, None)
                entry = self._active.pop(key, None) if key is not None else None
            if entry is None:
                return None
            return self._emit_envelope(
                "proc_exit",
                _instance_payload(entry, ended_at=stamp, exit_code=exit_code),
            )

        return None

    def sample_active_processes(
        self,
        now_mono: float | None = None,
        now_iso: str | None = None,
    ) -> list[dict[str, Any]]:
        """Refresh active process peaks and emit sparse proc_sample checkpoints."""
        t_now = time.monotonic() if now_mono is None else now_mono
        stamp = now_iso or datetime.now(timezone.utc).isoformat()
        with self._state_lock:
            keys = list(self._active.keys())

        emitted: list[dict[str, Any]] = []
        for key in keys:
            pid, start_ticks = key
            snap = read_proc_snapshot(pid, self.proc_root, self.boot_id, self._btime_sec)
            if snap is None or snap["start_ticks"] != start_ticks:
                continue

            sample_row: dict[str, Any] | None = None
            with self._state_lock:
                entry = self._active.get(key)
                if entry is None:
                    continue

                entry["peak_rss_kib"] = max(int(entry.get("peak_rss_kib") or 0), snap["rss_kib"])
                entry["thread_peak"] = max(int(entry.get("thread_peak") or 1), snap["num_threads"])
                entry["_cur_threads"] = snap["num_threads"]
                entry["cpu_user_ms"] = snap["cpu_user_ms"]
                entry["cpu_sys_ms"] = snap["cpu_sys_ms"]
                if snap["io_read_bytes"] is not None:
                    entry["io_read_bytes"] = snap["io_read_bytes"]
                if snap["io_write_bytes"] is not None:
                    entry["io_write_bytes"] = snap["io_write_bytes"]

                prev_rss = int(entry.get("_last_sample_rss_kib") or 0)
                prev_cpu_ms = int(entry.get("_last_sample_cpu_ms") or 0)
                prev_mono = float(entry.get("_last_sample_mono") or t_now)
                cur_cpu_ms = snap["cpu_user_ms"] + snap["cpu_sys_ms"]

                elapsed_sec = max(0.0, t_now - prev_mono)
                cpu_pct = 0.0
                if elapsed_sec > 0.0 and cur_cpu_ms >= prev_cpu_ms:
                    cpu_pct = round(((cur_cpu_ms - prev_cpu_ms) / (elapsed_sec * 1000.0)) * 100.0, 2)

                rss_delta = abs(snap["rss_kib"] - prev_rss)
                entry["_last_sample_cpu_ms"] = cur_cpu_ms
                entry["_last_sample_mono"] = t_now

                if rss_delta >= RSS_SAMPLE_DELTA_KIB or cpu_pct >= CPU_SAMPLE_MIN_PCT:
                    entry["_last_sample_rss_kib"] = snap["rss_kib"]
                    sample_row = {
                        "boot_id": self.boot_id,
                        "pid": pid,
                        "start_ticks": start_ticks,
                        "ts": stamp,
                        "state": snap["state"],
                        "cpu_pct": cpu_pct,
                        "rss_kib": snap["rss_kib"],
                        "num_threads": snap["num_threads"],
                        "io_read_bytes": snap["io_read_bytes"],
                        "io_write_bytes": snap["io_write_bytes"],
                    }

            if sample_row is not None:
                emitted.append(self._emit_envelope("proc_sample", sample_row))

        return emitted

    async def _handle_subscriber(self, _reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=4096)
        with self._state_lock:
            backlog = list(self._ring)
        with self._subscribers_lock:
            self._subscribers.add(q)

        try:
            has_boot_init = any(item.get("type") == "boot_init" for item in backlog)
            if not has_boot_init:
                boot_line = json.dumps(
                    {
                        "type": "boot_init",
                        "boot_id": self.boot_id,
                        "started_at": self.started_at,
                        "kernel": self.kernel,
                    },
                    separators=(",", ":"),
                ) + "\n"
                writer.write(boot_line.encode())

            for item in backlog:
                writer.write((json.dumps(item, separators=(",", ":")) + "\n").encode())
            await writer.drain()

            while not self._stop_event.is_set():
                try:
                    line = await asyncio.wait_for(q.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                writer.write(line.encode())
                await writer.drain()
        except (OSError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            with self._subscribers_lock:
                self._subscribers.discard(q)
            try:
                writer.close()
                await writer.wait_closed()
            except OSError:
                pass

    def _netlink_worker(self) -> None:
        while not self._stop_event.is_set():
            try:
                events = self.connector.recv_events(timeout=0.5)
            except OSError as exc:
                self.logger.error("procmon_netlink_recv_error", extra={"lsg_extra": {"error": str(exc)}})
                time.sleep(0.5)
                continue
            for ev in events:
                if ev.get("kind") == "error":
                    self.logger.warning(
                        "procmon_netlink_error",
                        extra={"lsg_extra": {"errno": ev.get("errno")}},
                    )
                    continue
                self.handle_netlink_event(ev)

    async def _sample_loop(self) -> None:
        assert self._async_stop is not None
        while not self._async_stop.is_set():
            try:
                await asyncio.wait_for(self._async_stop.wait(), timeout=self.sample_interval_sec)
                break
            except asyncio.TimeoutError:
                await asyncio.to_thread(self.sample_active_processes)

    async def serve(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._async_stop = asyncio.Event()
        self._stop_event.clear()

        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.socket_path.parent, 0o755)
        except OSError:
            pass

        if self.socket_path.exists() or os.path.lexists(self.socket_path):
            alive = False
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                    probe.settimeout(0.5)
                    probe.connect(str(self.socket_path))
                    alive = True
            except OSError:
                alive = False
            if alive:
                raise RuntimeError(f"LSG procmon helper already running on {self.socket_path}")
            self.socket_path.unlink(missing_ok=True)

        self.connector.open()
        self.seed_initial_processes()

        server = await asyncio.start_unix_server(
            self._handle_subscriber,
            path=str(self.socket_path),
            start_serving=False,
        )
        os.chmod(self.socket_path, self.socket_mode)
        await server.start_serving()

        def _request_stop() -> None:
            self._stop_event.set()
            if self._async_stop is not None:
                self._async_stop.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                self._loop.add_signal_handler(sig, _request_stop)
            except NotImplementedError:
                pass

        nl_thread = threading.Thread(target=self._netlink_worker, daemon=True)
        nl_thread.start()
        sample_task = asyncio.create_task(self._sample_loop())
        self.logger.info("procmon_started", extra={"lsg_extra": {"socket": str(self.socket_path), "boot_id": self.boot_id}})

        try:
            await self._async_stop.wait()
        finally:
            self._stop_event.set()
            sample_task.cancel()
            try:
                await sample_task
            except asyncio.CancelledError:
                pass
            try:
                server.close()
                await server.wait_closed()
            except OSError:
                pass
            self.connector.close()
            nl_thread.join(timeout=1.5)
            self.socket_path.unlink(missing_ok=True)
            self.logger.info("procmon_stopped")
