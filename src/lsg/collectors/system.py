from __future__ import annotations

from dataclasses import dataclass
import os
import re
import time
from pathlib import Path
from typing import Any, Sequence

from lsg.collectors.swap import PAGE_KIB, read_moved_pages
from lsg.common.models import Reading, ReadingStatus

_TEMP_INPUT_RE = re.compile(r"^temp(\d+)_input$")
_CPU_LINE_RE = re.compile(r"^cpu(\d+)$")
_CPU_DIR_RE = re.compile(r"^cpu(\d+)$")
_CPU_HWMON_PRIORITY = ("coretemp", "k10temp", "zenpower", "acpitz")

try:
    _PAGE_SIZE_KIB = max(1, os.sysconf("SC_PAGESIZE") // 1024)
except (AttributeError, ValueError, OSError):
    _PAGE_SIZE_KIB = 4


@dataclass(frozen=True)
class _TempChannelMeta:
    idx: int
    input_path: Path
    label: str
    label_lower: str
    crit_alarm_path: Path | None


def _read_text_safe(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError:
        return None


def _read_cpu_stat(proc_root: Path) -> tuple[int, int] | None:
    try:
        line = (proc_root / "stat").read_text().splitlines()[0]
        parts = [int(x) for x in line.split()[1:9]]
        idle = parts[3] + parts[4]
        total = sum(parts)
        return idle, total
    except Exception:
        return None


def _parse_proc_stat_full(proc_root: Path) -> tuple[dict[int, tuple[int, int]], int | None, int | None]:
    """Read per-CPU jiffies, total context switches, and procs_running from /proc/stat."""
    per_cpu: dict[int, tuple[int, int]] = {}
    ctxt: int | None = None
    procs_running: int | None = None
    try:
        lines = (proc_root / "stat").read_text().splitlines()
    except OSError:
        return per_cpu, ctxt, procs_running

    for line in lines:
        tokens = line.split()
        if not tokens:
            continue
        key = tokens[0]
        m = _CPU_LINE_RE.match(key)
        if m:
            try:
                parts = [int(x) for x in tokens[1:9]]
                idle = (parts[3] if len(parts) > 3 else 0) + (parts[4] if len(parts) > 4 else 0)
                per_cpu[int(m.group(1))] = (idle, sum(parts))
            except ValueError:
                continue
        elif key == "ctxt" and len(tokens) >= 2:
            try:
                ctxt = int(tokens[1])
            except ValueError:
                pass
        elif key == "procs_running" and len(tokens) >= 2:
            try:
                procs_running = int(tokens[1])
            except ValueError:
                pass
    return per_cpu, ctxt, procs_running


def _parse_cpu_list(text: str) -> list[int]:
    """Parse Linux sysfs CPU list syntax such as '0-1' or '0,2,4-5'."""
    cpus: list[int] = []
    for part in text.strip().split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo_s, hi_s = part.split("-", 1)
            try:
                lo, hi = int(lo_s), int(hi_s)
            except ValueError:
                continue
            if lo <= hi:
                cpus.extend(range(lo, hi + 1))
        else:
            try:
                cpus.append(int(part))
            except ValueError:
                continue
    return cpus


def _parse_proc_stat_line(raw: str) -> tuple[int, str, list[str]] | None:
    """Parse a /proc/<pid>/stat or /proc/<pid>/task/<tid>/stat line safely.

    Thread comm inside `(...)` may contain spaces or `)`, so always split on
    the rightmost `)` before indexing trailing fields.
    """
    lp = raw.find("(")
    rp = raw.rfind(")")
    if lp < 0 or rp <= lp:
        return None
    try:
        pid = int(raw[:lp].strip())
    except ValueError:
        return None
    comm = raw[lp + 1 : rp]
    fields = raw[rp + 1 :].split()
    return pid, comm, fields


def _safe_int(fields: list[str], idx: int) -> int | None:
    if idx < 0 or idx >= len(fields):
        return None
    try:
        return int(fields[idx])
    except ValueError:
        return None


def _read_cmdline(proc_dir: Path) -> str:
    try:
        raw = (proc_dir / "cmdline").read_bytes()
    except OSError:
        return ""
    if not raw:
        return ""
    parts = [p.decode("utf-8", errors="replace") for p in raw.split(b"\x00") if p]
    return " ".join(parts).strip()


def _parse_status_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return out
    for line in lines:
        if ":" in line:
            k, v = line.split(":", 1)
            out[k.strip()] = v.strip()
    return out


def _parse_kib_field(raw: str | None) -> int | None:
    if not raw:
        return None
    parts = raw.split()
    if not parts:
        return None
    try:
        return int(parts[0])
    except ValueError:
        return None


def inspect_pid(pid: int, proc_root: Path = Path("/proc")) -> dict[str, Any]:
    """Read detailed process internals directly from /proc/<pid> without subprocesses."""
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return {"ok": False, "error": "invalid pid"}
    if pid_int <= 0:
        return {"ok": False, "error": "invalid pid", "pid": pid_int}

    proc_dir = proc_root / str(pid_int)
    stat_path = proc_dir / "stat"
    try:
        raw_stat = stat_path.read_text(errors="replace")
    except (FileNotFoundError, ProcessLookupError):
        return {"ok": False, "error": "process not found", "pid": pid_int}
    except PermissionError as exc:
        return {"ok": False, "error": f"permission denied: {exc}", "pid": pid_int}
    except OSError as exc:
        return {"ok": False, "error": str(exc), "pid": pid_int}

    parsed = _parse_proc_stat_line(raw_stat)
    if parsed is None:
        return {"ok": False, "error": "malformed /proc/<pid>/stat", "pid": pid_int}
    _, comm, fields = parsed

    state = fields[0] if fields else None
    ppid = _safe_int(fields, 1)
    nice = _safe_int(fields, 16)
    num_threads = _safe_int(fields, 17)
    start_ticks = _safe_int(fields, 19)
    vsize_bytes = _safe_int(fields, 20)
    rss_pages = _safe_int(fields, 21)
    last_cpu = _safe_int(fields, 36)

    status_map = _parse_status_file(proc_dir / "status")
    uid: int | None = None
    if "Uid" in status_map:
        uid = _parse_kib_field(status_map["Uid"])

    exe: str | None = None
    exe_reason: str | None = None
    try:
        exe = os.readlink(proc_dir / "exe")
    except PermissionError:
        exe_reason = "permission denied"
    except FileNotFoundError:
        exe_reason = "unavailable"
    except OSError as exc:
        exe_reason = str(exc)

    cmdline = _read_cmdline(proc_dir)
    cgroup = _read_text_safe(proc_dir / "cgroup")
    wchan = _read_text_safe(proc_dir / "wchan")

    identity: dict[str, Any] = {
        "pid": pid_int,
        "ppid": ppid,
        "uid": uid,
        "comm": comm,
        "exe": exe,
        "cmdline": cmdline,
        "cgroup": cgroup,
        "start_ticks": start_ticks,
        "source": f"{proc_dir}/stat",
    }
    if exe_reason is not None:
        identity["exe_reason"] = exe_reason

    scheduler: dict[str, Any] = {
        "state": state,
        "wchan": wchan,
        "last_cpu": last_cpu,
        "num_threads": num_threads,
        "nice": nice,
        "voluntary_ctxt_switches": _parse_kib_field(status_map.get("voluntary_ctxt_switches")),
        "nonvoluntary_ctxt_switches": _parse_kib_field(status_map.get("nonvoluntary_ctxt_switches")),
        "source": f"{proc_dir}/stat",
    }

    # Memory: prefer smaps_rollup for PSS, fall back cleanly to status/stat on EACCES
    rss_kib = _parse_kib_field(status_map.get("VmRSS"))
    if rss_kib is None and rss_pages is not None:
        rss_kib = rss_pages * _PAGE_SIZE_KIB
    vsize_kib = _parse_kib_field(status_map.get("VmSize"))
    if vsize_kib is None and vsize_bytes is not None:
        vsize_kib = vsize_bytes // 1024
    swap_kib = _parse_kib_field(status_map.get("VmSwap"))
    pss_kib: int | None = None
    mem_source = f"{proc_dir}/status"
    mem_reason: str | None = None
    try:
        rollup_text = (proc_dir / "smaps_rollup").read_text(errors="replace")
        mem_source = f"{proc_dir}/smaps_rollup"
        for line in rollup_text.splitlines():
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            kl = k.strip()
            if kl == "Rss":
                parsed_rss = _parse_kib_field(v)
                if parsed_rss is not None:
                    rss_kib = parsed_rss
            elif kl == "Pss":
                pss_kib = _parse_kib_field(v)
            elif kl == "Swap":
                parsed_swap = _parse_kib_field(v)
                if parsed_swap is not None:
                    swap_kib = parsed_swap
    except PermissionError:
        mem_reason = "permission denied (smaps_rollup)"
    except FileNotFoundError:
        mem_reason = "smaps_rollup unavailable"
    except OSError as exc:
        mem_reason = str(exc)

    memory: dict[str, Any] = {
        "rss_kib": rss_kib,
        "pss_kib": pss_kib,
        "swap_kib": swap_kib,
        "vsize_kib": vsize_kib,
        "source": mem_source,
    }
    if mem_reason is not None:
        memory["reason"] = mem_reason

    # I/O counters
    io_data: dict[str, Any] = {
        "rchar": None,
        "wchar": None,
        "read_bytes": None,
        "write_bytes": None,
        "source": f"{proc_dir}/io",
    }
    try:
        io_text = (proc_dir / "io").read_text(errors="replace")
        for line in io_text.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                ks = k.strip()
                if ks in ("rchar", "wchar", "read_bytes", "write_bytes"):
                    io_data[ks] = _parse_kib_field(v)
    except PermissionError:
        io_data["reason"] = "permission denied"
    except FileNotFoundError:
        io_data["reason"] = "unavailable"
    except OSError as exc:
        io_data["reason"] = str(exc)

    # Open FDs (count + sample of up to 64 resolved targets)
    fds_data: dict[str, Any] = {
        "count": None,
        "sample": [],
        "source": f"{proc_dir}/fd",
    }
    try:
        fd_entries = list((proc_dir / "fd").iterdir())
        fd_entries.sort(key=lambda p: (0, int(p.name)) if p.name.isdigit() else (1, p.name))
        fds_data["count"] = len(fd_entries)
        sample: list[dict[str, str]] = []
        for fd_path in fd_entries[:64]:
            try:
                target = os.readlink(fd_path)
            except OSError as exc:
                target = f"<unreadable: {exc}>"
            sample.append({"fd": fd_path.name, "target": target})
        fds_data["sample"] = sample
    except PermissionError:
        fds_data["reason"] = "permission denied"
    except FileNotFoundError:
        fds_data["reason"] = "unavailable"
    except OSError as exc:
        fds_data["reason"] = str(exc)

    # Threads from /proc/<pid>/task/*/stat
    threads: list[dict[str, Any]] = []
    task_dir = proc_dir / "task"
    try:
        t_entries = list(task_dir.iterdir())
        t_entries.sort(key=lambda p: (0, int(p.name)) if p.name.isdigit() else (1, p.name))
        for td in t_entries:
            try:
                raw_t = (td / "stat").read_text(errors="replace")
            except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
                continue
            tp = _parse_proc_stat_line(raw_t)
            if tp is None:
                continue
            tid, t_comm, t_fields = tp
            threads.append(
                {
                    "tid": tid,
                    "comm": t_comm,
                    "state": t_fields[0] if t_fields else None,
                    "cpu_id": _safe_int(t_fields, 36),
                }
            )
    except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
        pass

    return {
        "ok": True,
        "pid": pid_int,
        "source": str(proc_dir),
        "identity": identity,
        "scheduler": scheduler,
        "memory": memory,
        "io": io_data,
        "fds": fds_data,
        "threads": threads,
        "sources": {
            "identity": f"{proc_dir}/stat",
            "scheduler": f"{proc_dir}/stat",
            "memory": mem_source,
            "io": f"{proc_dir}/io",
            "fds": f"{proc_dir}/fd",
            "threads": f"{proc_dir}/task",
        },
    }


class SystemCollector:
    """Collects Tier 0 scalar system telemetry and Tier 1/2 deep snapshots."""

    def __init__(
        self,
        proc_root: Path = Path("/proc"),
        sys_root: Path = Path("/sys"),
        tasks_interval_sec: float = 4.0,
    ) -> None:
        self.proc_root = proc_root
        self.sys_root = sys_root
        self._prev_cpu: tuple[int, int] | None = None
        self._prev_swap: tuple[float, tuple[int, int]] | None = None

        # Cached hwmon paths discovered once at startup
        self._cpu_hwmon_name: str = ""
        self._cpu_hwmon_dir: Path | None = None
        self._cpu_channels: list[_TempChannelMeta] = []
        self._dell_smm_dir: Path | None = None
        self._fan_cpu_path: Path | None = None
        self._fan_gpu_path: Path | None = None
        self._nvme_temp_paths: list[tuple[str, list[Path]]] = []
        self._refresh_hwmon_cache()

        # Lazy state for Tier 1 / Tier 2 (untouched at Tier 0)
        self._prev_per_cpu: dict[int, tuple[int, int]] = {}
        self._prev_ctxt: tuple[int, float] | None = None
        self._prev_cpuidle: dict[int, tuple[float, dict[str, int]]] = {}
        self._topo_cache: tuple[dict[int, tuple[int | None, str]], dict[int, str], dict[int, str], dict[int, str]] | None = None
        self._tasks_interval_sec = max(1.0, float(tasks_interval_sec))
        self._last_tasks_scan_ts: float = -1e9
        self._cached_tasks_snapshot: dict[str, Any] | None = None

    def _refresh_hwmon_cache(self) -> None:
        """Scan /sys/class/hwmon/hwmon*/name once and cache sensor paths."""
        self._cpu_hwmon_name = ""
        self._cpu_hwmon_dir = None
        self._cpu_channels = []
        self._dell_smm_dir = None
        self._fan_cpu_path = None
        self._fan_gpu_path = None
        self._nvme_temp_paths = []

        hwmon_dir = self.sys_root / "class/hwmon"
        if not hwmon_dir.is_dir():
            return

        by_name: dict[str, list[Path]] = {}
        try:
            devs = sorted(hwmon_dir.iterdir())
        except OSError:
            return

        for dev in devs:
            try:
                name = (dev / "name").read_text().strip().lower()
            except OSError:
                continue
            by_name.setdefault(name, []).append(dev)

        # 1. CPU hwmon per priority list
        for target in _CPU_HWMON_PRIORITY:
            for dev in by_name.get(target, ()):
                channels = self._discover_temp_channels(dev)
                if channels:
                    self._cpu_hwmon_name = target
                    self._cpu_hwmon_dir = dev
                    self._cpu_channels = channels
                    break
            if self._cpu_channels:
                break

        # 2. dell_smm fan hwmon
        for dev in by_name.get("dell_smm", ()):
            f1 = dev / "fan1_input"
            f2 = dev / "fan2_input"
            if f1.is_file() or f2.is_file():
                self._dell_smm_dir = dev
                self._fan_cpu_path = f1 if f1.is_file() else None
                self._fan_gpu_path = f2 if f2.is_file() else None
                break

        # 3. nvme temp hwmon
        for dev in by_name.get("nvme", ()):
            cands = [dev / cand for cand in ("temp1_input", "temp2_input") if (dev / cand).is_file()]
            if cands:
                self._nvme_temp_paths.append(("hwmon:nvme", cands))

    @staticmethod
    def _discover_temp_channels(dev: Path) -> list[_TempChannelMeta]:
        entries: list[tuple[int, Path]] = []
        try:
            for child in dev.iterdir():
                m = _TEMP_INPUT_RE.match(child.name)
                if m and child.is_file():
                    entries.append((int(m.group(1)), child))
        except OSError:
            return []

        channels: list[_TempChannelMeta] = []
        for idx, tf in sorted(entries, key=lambda x: x[0]):
            raw_lbl = ""
            lbl_path = dev / f"temp{idx}_label"
            if lbl_path.is_file():
                try:
                    raw_lbl = lbl_path.read_text().strip()
                except OSError:
                    pass
            alarm_path = dev / f"temp{idx}_crit_alarm"
            channels.append(
                _TempChannelMeta(
                    idx=idx,
                    input_path=tf,
                    label=raw_lbl,
                    label_lower=raw_lbl.lower(),
                    crit_alarm_path=alarm_path if alarm_path.is_file() else None,
                )
            )
        return channels

    def _read_cpu_channels(self, allow_rescan: bool = True) -> list[tuple[_TempChannelMeta, float, bool]]:
        out: list[tuple[_TempChannelMeta, float, bool]] = []
        for ch in self._cpu_channels:
            try:
                val_c = int(ch.input_path.read_text().strip()) / 1000.0
            except FileNotFoundError:
                if allow_rescan:
                    self._refresh_hwmon_cache()
                    return self._read_cpu_channels(allow_rescan=False)
                continue
            except (OSError, ValueError):
                continue
            if not (-40.0 <= val_c <= 150.0):
                continue
            alarm = False
            if ch.crit_alarm_path is not None:
                try:
                    alarm = ch.crit_alarm_path.read_text().strip() == "1"
                except OSError:
                    pass
            out.append((ch, val_c, alarm))
        return out

    def _compute_cpu_temps(self) -> tuple[float | None, float | None, str]:
        if not self._cpu_channels:
            return None, None, ""
        channels = self._read_cpu_channels(allow_rescan=True)
        if not channels:
            return None, None, ""

        pkg_temp: float | None = None
        for ch, val_c, _ in channels:
            if ch.label_lower in {"package id 0", "tctl", "tdie"}:
                pkg_temp = val_c
                break
        if pkg_temp is None:
            for ch, val_c, _ in channels:
                if ch.idx == 1:
                    pkg_temp = val_c
                    break
        if pkg_temp is None:
            pkg_temp = channels[0][1]

        crit_alarm = any(alarm for _, _, alarm in channels)
        core_temps = [val_c for ch, val_c, _ in channels if ch.label_lower.startswith("core ")]
        if not core_temps and self._cpu_hwmon_name == "coretemp":
            core_temps = [val_c for ch, val_c, _ in channels if ch.idx > 1 and not ch.label_lower]

        if not crit_alarm and len(core_temps) >= 4:
            sorted_cores = sorted(core_temps, reverse=True)
            top_k = max(2, len(sorted_cores) // 2)
            top_half_avg = sum(sorted_cores[:top_k]) / top_k
            effective = min(pkg_temp, top_half_avg + 10.0)
        else:
            effective = pkg_temp

        return round(effective, 1), round(pkg_temp, 1), f"hwmon:{self._cpu_hwmon_name}"

    def _read_nvme_temp(self, allow_rescan: bool = True) -> tuple[float | None, str]:
        for src, cands in self._nvme_temp_paths:
            for tf in cands:
                try:
                    val = int(tf.read_text().strip()) / 1000.0
                    return round(val, 1), src
                except FileNotFoundError:
                    if allow_rescan:
                        self._refresh_hwmon_cache()
                        return self._read_nvme_temp(allow_rescan=False)
                except (OSError, ValueError):
                    continue
        return None, ""

    def _read_fan_rpm(self, is_gpu: bool, allow_rescan: bool = True) -> tuple[int | None, str | None]:
        path = self._fan_gpu_path if is_gpu else self._fan_cpu_path
        if path is None:
            return None, "no dell_smm fan sensor"
        try:
            return int(path.read_text().strip()), None
        except FileNotFoundError:
            if allow_rescan:
                self._refresh_hwmon_cache()
                return self._read_fan_rpm(is_gpu=is_gpu, allow_rescan=False)
            return None, "fan sensor disappeared"
        except (OSError, ValueError) as exc:
            return None, str(exc)

    def _read_swap_traffic(self) -> list[Reading]:
        """How fast memory moves to and from swap, from the kernel's counts since the last collection."""
        names = ("swap.in_kib_s", "swap.out_kib_s")
        moved, now = read_moved_pages(self.proc_root), time.monotonic()
        before, self._prev_swap = self._prev_swap, (now, moved) if moved else None
        if moved is None or before is None or now <= before[0]:
            reason = "insufficient samples" if moved else "no swap counters"
            return [Reading(name, None, ReadingStatus.UNAVAILABLE, "/proc/vmstat", reason=reason) for name in names]
        rates = (max(count - last, 0) * PAGE_KIB / (now - before[0]) for count, last in zip(moved, before[1]))
        return [Reading(name, round(rate, 1), ReadingStatus.OK, "/proc/vmstat", unit="KiB/s") for name, rate in zip(names, rates)]

    def collect(self, tier: int = 0, scopes: Sequence[str] | frozenset[str] = ()) -> list[Reading]:
        """Collect Tier 0 scalar readings with near-zero overhead."""
        del tier, scopes  # Deep Tier 1/2 data is collected via collect_deep()
        readings: list[Reading] = []

        # 1. CPU Utilization
        s1 = self._prev_cpu or _read_cpu_stat(self.proc_root)
        if self._prev_cpu is None and s1 is not None:
            time.sleep(0.08)
        s2 = _read_cpu_stat(self.proc_root)
        self._prev_cpu = s2
        if s1 and s2 and (s2[1] - s1[1]) > 0:
            d_idle = s2[0] - s1[0]
            d_total = s2[1] - s1[1]
            pct = max(0.0, min(100.0, round((1.0 - d_idle / d_total) * 100.0, 1)))
            readings.append(Reading("cpu.util_pct", pct, ReadingStatus.OK, "/proc/stat", unit="%"))
        else:
            readings.append(Reading("cpu.util_pct", None, ReadingStatus.UNAVAILABLE, "/proc/stat", reason="insufficient samples"))

        # 2. CPU Temp (cached hwmon)
        cpu_t, pkg_t, cpu_src = self._compute_cpu_temps()
        if cpu_t is not None:
            readings.append(Reading("cpu.temp_c", cpu_t, ReadingStatus.OK, cpu_src, unit="°C"))
            if pkg_t is not None and pkg_t != cpu_t:
                readings.append(Reading("cpu.package_temp_c", pkg_t, ReadingStatus.OK, cpu_src, unit="°C"))
        else:
            readings.append(Reading("cpu.temp_c", None, ReadingStatus.UNAVAILABLE, "hwmon", reason="no cpu thermal sensor"))

        # 3. NVMe Temp (cached hwmon)
        nvme_t, nvme_src = self._read_nvme_temp()
        if nvme_t is not None:
            readings.append(Reading("nvme.temp_c", nvme_t, ReadingStatus.OK, nvme_src, unit="°C"))
        else:
            readings.append(Reading("nvme.temp_c", None, ReadingStatus.UNAVAILABLE, "hwmon", reason="no nvme thermal sensor"))

        # 4. Dell SMM Fans (cached hwmon)
        cpu_rpm, cpu_fan_reason = self._read_fan_rpm(is_gpu=False)
        if cpu_rpm is not None:
            readings.append(Reading("fan.cpu_rpm", cpu_rpm, ReadingStatus.OK, "hwmon:dell_smm", unit="RPM"))
        else:
            readings.append(Reading("fan.cpu_rpm", None, ReadingStatus.UNAVAILABLE, "hwmon:dell_smm", unit="RPM", reason=cpu_fan_reason or "unavailable"))

        gpu_rpm, gpu_fan_reason = self._read_fan_rpm(is_gpu=True)
        if gpu_rpm is not None:
            readings.append(Reading("fan.gpu_rpm", gpu_rpm, ReadingStatus.OK, "hwmon:dell_smm", unit="RPM"))
        else:
            readings.append(Reading("fan.gpu_rpm", None, ReadingStatus.UNAVAILABLE, "hwmon:dell_smm", unit="RPM", reason=gpu_fan_reason or "unavailable"))

        # 5. RAM & Swap (/proc/meminfo)
        try:
            mem: dict[str, int] = {}
            for line in (self.proc_root / "meminfo").read_text().splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    mem[k.strip()] = int(v.strip().split()[0])  # KiB
            total_k = mem.get("MemTotal", 0)
            avail_k = mem.get("MemAvailable", 0)
            if total_k > 0:
                used_k = max(total_k - avail_k, 0)
                readings.append(Reading("memory.used_pct", round(used_k / total_k * 100.0, 1), ReadingStatus.OK, "/proc/meminfo", unit="%"))
                readings.append(Reading("memory.used_gib", round(used_k / (1024 * 1024), 2), ReadingStatus.OK, "/proc/meminfo", unit="GiB"))
                readings.append(Reading("memory.total_gib", round(total_k / (1024 * 1024), 2), ReadingStatus.OK, "/proc/meminfo", unit="GiB"))
            swap_t = mem.get("SwapTotal", 0)
            swap_f = mem.get("SwapFree", 0)
            if swap_t > 0:
                readings.append(Reading("swap.used_pct", round((swap_t - swap_f) / swap_t * 100.0, 1), ReadingStatus.OK, "/proc/meminfo", unit="%"))
            else:
                readings.append(Reading("swap.used_pct", 0.0, ReadingStatus.OK, "/proc/meminfo", unit="%"))
            readings.append(Reading("swap.used_gib", round((swap_t - swap_f) / (1024 * 1024), 2), ReadingStatus.OK, "/proc/meminfo", unit="GiB"))
            readings.append(Reading("swap.total_gib", round(swap_t / (1024 * 1024), 2), ReadingStatus.OK, "/proc/meminfo", unit="GiB"))
        except Exception as exc:
            readings.append(Reading("memory.used_pct", None, ReadingStatus.ERROR, "/proc/meminfo", reason=str(exc)))

        readings += self._read_swap_traffic()

        # 6. Load & Uptime
        try:
            load1 = float((self.proc_root / "loadavg").read_text().split()[0])
            readings.append(Reading("system.load_1m", round(load1, 2), ReadingStatus.OK, "/proc/loadavg"))
        except Exception as exc:
            readings.append(Reading("system.load_1m", None, ReadingStatus.ERROR, "/proc/loadavg", reason=str(exc)))

        try:
            up_s = int(float((self.proc_root / "uptime").read_text().split()[0]))
            readings.append(Reading("system.uptime_sec", up_s, ReadingStatus.OK, "/proc/uptime", unit="s"))
        except Exception as exc:
            readings.append(Reading("system.uptime_sec", None, ReadingStatus.ERROR, "/proc/uptime", reason=str(exc)))

        return readings

    def _get_cpu_topology(
        self,
    ) -> tuple[dict[int, tuple[int | None, str]], dict[int, str], dict[int, str], dict[int, str]]:
        """Lazily read P-core vs E-core topology from sysfs cpu*/topology/core_cpus_list."""
        if self._topo_cache is not None:
            return self._topo_cache

        per_cpu: dict[int, tuple[int | None, str]] = {}
        core_kind_by_id: dict[int, str] = {}
        core_kind_by_first_cpu: dict[int, str] = {}
        core_kind_by_seq: dict[int, str] = {}

        cpu_base = self.sys_root / "devices/system/cpu"
        cpu_entries: list[tuple[int, Path]] = []
        if cpu_base.is_dir():
            try:
                for child in cpu_base.iterdir():
                    m = _CPU_DIR_RE.match(child.name)
                    if m and child.is_dir():
                        cpu_entries.append((int(m.group(1)), child))
            except OSError:
                pass
        cpu_entries.sort(key=lambda x: x[0])

        seen_first_cpus: list[int] = []
        for cpu_id, cdir in cpu_entries:
            topo = cdir / "topology"
            ccl_raw = _read_text_safe(topo / "core_cpus_list")
            siblings = _parse_cpu_list(ccl_raw) if ccl_raw is not None else []
            if len(siblings) >= 2:
                kind = "P"
            elif len(siblings) == 1:
                kind = "E"
            else:
                kind = "unknown"

            cid_raw = _read_text_safe(topo / "core_id")
            core_id: int | None = None
            if cid_raw is not None:
                try:
                    core_id = int(cid_raw)
                except ValueError:
                    core_id = None
            if core_id is None and siblings:
                core_id = siblings[0]

            per_cpu[cpu_id] = (core_id, kind)
            if cid_raw is not None and core_id is not None:
                core_kind_by_id[core_id] = kind
            if siblings:
                first_cpu = siblings[0]
                if first_cpu not in core_kind_by_first_cpu:
                    core_kind_by_first_cpu[first_cpu] = kind
                    seen_first_cpus.append(first_cpu)

        for seq_idx, first_cpu in enumerate(sorted(seen_first_cpus)):
            core_kind_by_seq[seq_idx] = core_kind_by_first_cpu[first_cpu]

        self._topo_cache = (per_cpu, core_kind_by_id, core_kind_by_first_cpu, core_kind_by_seq)
        return self._topo_cache

    def _collect_cores(self) -> list[dict[str, Any]]:
        if not self._cpu_channels:
            return []
        channels = self._read_cpu_channels(allow_rescan=True)
        if not channels:
            return []

        _, core_kind_by_id, core_kind_by_first_cpu, core_kind_by_seq = self._get_cpu_topology()
        has_named_cores = any(ch.label_lower.startswith("core ") for ch, _, _ in channels)

        parsed_channels: list[tuple[_TempChannelMeta, int, str, float, bool]] = []
        for ch, val_c, alarm in channels:
            if ch.label_lower.startswith("core "):
                parts = ch.label_lower.split()
                try:
                    core_id = int(parts[1])
                except (IndexError, ValueError):
                    core_id = ch.idx
                label = ch.label or f"Core {core_id}"
            elif not has_named_cores and self._cpu_hwmon_name == "coretemp" and ch.idx > 1 and not ch.label_lower:
                core_id = ch.idx - 2
                label = f"Core {core_id}"
            else:
                continue
            parsed_channels.append((ch, core_id, label, val_c, alarm))

        core_ids_set = {cid for _, cid, _, _, _ in parsed_channels}
        use_first_cpu_map = bool(core_ids_set) and core_ids_set.issubset(core_kind_by_first_cpu)

        cores: list[dict[str, Any]] = []
        for ch, core_id, label, val_c, alarm in parsed_channels:
            if core_id in core_kind_by_id:
                kind = core_kind_by_id[core_id]
            elif use_first_cpu_map:
                kind = core_kind_by_first_cpu.get(core_id, "unknown")
            else:
                kind = core_kind_by_seq.get(core_id, "unknown")

            cores.append(
                {
                    "core_id": core_id,
                    "label": label,
                    "kind": kind,
                    "temp_c": round(val_c, 1),
                    "crit_alarm": alarm,
                    "source": str(ch.input_path),
                }
            )
        return cores

    def _read_cpu_freq_mhz(self, cpu_id: int) -> float | None:
        raw = _read_text_safe(self.sys_root / f"devices/system/cpu/cpu{cpu_id}/cpufreq/scaling_cur_freq")
        if raw is None:
            return None
        try:
            return round(int(raw) / 1000.0, 1)
        except ValueError:
            return None

    def _read_cpu_cstate_pct(self, cpu_id: int, now_mono: float) -> dict[str, float] | None:
        idle_dir = self.sys_root / f"devices/system/cpu/cpu{cpu_id}/cpuidle"
        if not idle_dir.is_dir():
            return None

        cur_states: dict[str, int] = {}
        try:
            state_dirs = sorted(
                (p for p in idle_dir.iterdir() if p.is_dir() and p.name.startswith("state")),
                key=lambda p: (0, int(p.name[5:])) if p.name[5:].isdigit() else (1, p.name),
            )
        except OSError:
            return None

        for sdir in state_dirs:
            name = _read_text_safe(sdir / "name")
            time_raw = _read_text_safe(sdir / "time")
            if not name or time_raw is None:
                continue
            try:
                cur_states[name] = int(time_raw)
            except ValueError:
                continue

        if not cur_states:
            return None

        prev = self._prev_cpuidle.get(cpu_id)
        self._prev_cpuidle[cpu_id] = (now_mono, cur_states)
        if prev is None:
            return None

        prev_t, prev_states = prev
        elapsed_us = (now_mono - prev_t) * 1_000_000.0
        if elapsed_us <= 0:
            return None

        idle_pcts: dict[str, float] = {}
        for name, cur_us in cur_states.items():
            prev_us = prev_states.get(name)
            if prev_us is None or cur_us < prev_us:
                continue
            pct = max(0.0, min(100.0, (cur_us - prev_us) / elapsed_us * 100.0))
            idle_pcts[name] = round(pct, 1)

        if not idle_pcts:
            return None

        c0_pct = max(0.0, round(100.0 - sum(idle_pcts.values()), 1))
        return {"C0": c0_pct, **idle_pcts}

    def _scan_tasks(self, now_mono: float) -> dict[str, Any]:
        """Scan /proc/[pid]/task/[tid]/stat directly in Python, throttled to every 3-5s."""
        if (
            self._cached_tasks_snapshot is not None
            and (now_mono - self._last_tasks_scan_ts) < self._tasks_interval_sec
        ):
            return self._cached_tasks_snapshot

        runnable_by_cpu: dict[int, int] = {}
        runnable_top: list[dict[str, Any]] = []
        proc_summaries: list[tuple[bool, int, int, dict[str, Any], Path]] = []

        try:
            pid_dirs = [p for p in self.proc_root.iterdir() if p.name.isdigit() and p.is_dir()]
        except OSError:
            pid_dirs = []

        for pdir in pid_dirs:
            try:
                raw_p = (pdir / "stat").read_text(errors="replace")
            except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
                continue

            parsed_p = _parse_proc_stat_line(raw_p)
            if parsed_p is not None:
                pid, p_comm, p_fields = parsed_p
                p_state = p_fields[0] if p_fields else "?"
                p_ppid = _safe_int(p_fields, 1)
                p_threads = _safe_int(p_fields, 17) or 1
                rss_pages = _safe_int(p_fields, 21) or 0
                p_rss_kib = rss_pages * _PAGE_SIZE_KIB
                p_cpu = _safe_int(p_fields, 36)
                proc_summaries.append(
                    (
                        p_state == "R",
                        p_rss_kib,
                        p_threads,
                        {
                            "pid": pid,
                            "ppid": p_ppid,
                            "comm": p_comm,
                            "state": p_state,
                            "cpu_id": p_cpu,
                            "threads": p_threads,
                            "rss_kib": p_rss_kib,
                            "cmdline": "",
                        },
                        pdir,
                    )
                )
            else:
                try:
                    pid = int(pdir.name)
                except ValueError:
                    continue

            task_dir = pdir / "task"
            try:
                tid_dirs = list(task_dir.iterdir())
            except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
                continue

            for tdir in tid_dirs:
                try:
                    raw_t = (tdir / "stat").read_text(errors="replace")
                except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
                    continue
                parsed_t = _parse_proc_stat_line(raw_t)
                if parsed_t is None:
                    continue
                tid, t_comm, t_fields = parsed_t
                if not t_fields or t_fields[0] != "R":
                    continue
                cpu_id = _safe_int(t_fields, 36)
                if cpu_id is not None:
                    runnable_by_cpu[cpu_id] = runnable_by_cpu.get(cpu_id, 0) + 1
                runnable_top.append(
                    {
                        "pid": pid,
                        "tid": tid,
                        "comm": t_comm,
                        "cpu_id": cpu_id,
                    }
                )

        proc_summaries.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
        top_processes: list[dict[str, Any]] = []
        for _, _, _, entry, pdir in proc_summaries[:30]:
            cmd = _read_cmdline(pdir)
            entry["cmdline"] = cmd[:512] if len(cmd) > 512 else cmd
            top_processes.append(entry)

        result = {
            "runnable_by_cpu": runnable_by_cpu,
            "runnable_top": runnable_top[:32],
            "processes": top_processes,
        }
        self._last_tasks_scan_ts = now_mono
        self._cached_tasks_snapshot = result
        return result

    def collect_deep(
        self,
        tier: int,
        scopes: Sequence[str] | frozenset[str] = (),
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """Collect Tier 1/2 deep snapshot in RAM; returns None in Tier 0."""
        if tier < 1:
            return None

        now_mono = time.monotonic() if now is None else now
        active_scopes = frozenset(scopes) if tier >= 2 else frozenset()
        hw_scope = tier >= 2 and "hardware" in active_scopes
        tasks_scope = tier >= 2 and "tasks" in active_scopes

        cpu_rpm, _ = self._read_fan_rpm(is_gpu=False)
        gpu_rpm, _ = self._read_fan_rpm(is_gpu=True)
        fans_info = {
            "cpu_rpm": cpu_rpm,
            "gpu_rpm": gpu_rpm,
            "source": str(self._dell_smm_dir) if self._dell_smm_dir is not None else "hwmon:dell_smm",
        }

        cores_info = self._collect_cores()

        per_cpu_stat, ctxt, procs_running = _parse_proc_stat_full(self.proc_root)
        topo_per_cpu, _, _, _ = self._get_cpu_topology()

        tasks_data = self._scan_tasks(now_mono) if tasks_scope else None
        runnable_by_cpu = tasks_data["runnable_by_cpu"] if tasks_data is not None else {}

        cpus_info: list[dict[str, Any]] = []
        for cpu_id in sorted(per_cpu_stat):
            idle, total = per_cpu_stat[cpu_id]
            prev_pair = self._prev_per_cpu.get(cpu_id)
            self._prev_per_cpu[cpu_id] = (idle, total)
            util_pct: float | None = None
            if prev_pair is not None:
                d_total = total - prev_pair[1]
                if d_total > 0:
                    d_idle = idle - prev_pair[0]
                    util_pct = max(0.0, min(100.0, round((1.0 - d_idle / d_total) * 100.0, 1)))

            core_id, kind = topo_per_cpu.get(cpu_id, (None, "unknown"))
            cpu_entry: dict[str, Any] = {
                "cpu_id": cpu_id,
                "core_id": core_id,
                "kind": kind,
                "util_pct": util_pct,
            }
            if hw_scope:
                cpu_entry["freq_mhz"] = self._read_cpu_freq_mhz(cpu_id)
                cpu_entry["cstate_pct"] = self._read_cpu_cstate_pct(cpu_id, now_mono)
            if tasks_scope:
                cpu_entry["runnable_threads"] = runnable_by_cpu.get(cpu_id, 0)
            cpus_info.append(cpu_entry)

        snapshot: dict[str, Any] = {
            "tier": tier,
            "scopes": sorted(active_scopes),
            "fans": fans_info,
            "cores": cores_info,
            "cpus": cpus_info,
        }

        if hw_scope:
            ctxt_per_sec: float | None = None
            if ctxt is not None:
                if self._prev_ctxt is not None:
                    prev_ctxt, prev_t = self._prev_ctxt
                    elapsed = now_mono - prev_t
                    if elapsed > 0 and ctxt >= prev_ctxt:
                        ctxt_per_sec = round((ctxt - prev_ctxt) / elapsed, 1)
                    else:
                        ctxt_per_sec = 0.0
                else:
                    ctxt_per_sec = 0.0
                self._prev_ctxt = (ctxt, now_mono)
            snapshot["scheduler"] = {
                "procs_running": procs_running if procs_running is not None else 0,
                "ctxt_per_sec": ctxt_per_sec,
                "source": "/proc/stat",
            }

        if tasks_data is not None:
            snapshot["runnable_top"] = tasks_data["runnable_top"]
            snapshot["processes"] = tasks_data["processes"]

        return snapshot
