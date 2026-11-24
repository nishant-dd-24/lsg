from __future__ import annotations

import re
import time
from pathlib import Path

from lsg.common.models import Reading, ReadingStatus

_TEMP_INPUT_RE = re.compile(r"^temp(\d+)_input$")
_CPU_HWMON_PRIORITY = ("coretemp", "k10temp", "zenpower", "acpitz")


def _read_cpu_stat(proc_root: Path) -> tuple[int, int] | None:
    try:
        line = (proc_root / "stat").read_text().splitlines()[0]
        parts = [int(x) for x in line.split()[1:9]]
        idle = parts[3] + parts[4]
        total = sum(parts)
        return idle, total
    except Exception:
        return None


def _hwmon_temp_channels(dev: Path) -> list[tuple[int, float, str, bool]]:
    channels: list[tuple[int, float, str, bool]] = []
    entries: list[tuple[int, Path]] = []
    try:
        for child in dev.iterdir():
            m = _TEMP_INPUT_RE.match(child.name)
            if m and child.is_file():
                entries.append((int(m.group(1)), child))
    except OSError:
        return channels

    for idx, tf in sorted(entries, key=lambda x: x[0]):
        try:
            val_c = int(tf.read_text().strip()) / 1000.0
        except (OSError, ValueError):
            continue
        if not (-40.0 <= val_c <= 150.0):
            continue
        lbl = ""
        lbl_path = dev / f"temp{idx}_label"
        if lbl_path.is_file():
            try:
                lbl = lbl_path.read_text().strip().lower()
            except OSError:
                pass
        alarm = False
        alarm_path = dev / f"temp{idx}_crit_alarm"
        if alarm_path.is_file():
            try:
                alarm = alarm_path.read_text().strip() == "1"
            except OSError:
                pass
        channels.append((idx, val_c, lbl, alarm))
    return channels


def _find_cpu_hwmon_temp(sys_root: Path) -> tuple[float | None, float | None, str]:
    """Read effective CPU temperature and raw package peak temperature.

    On multi-core Intel `coretemp` CPUs, `Package id 0` (`temp1_input`) tracks
    the hottest instantaneous per-core DTS reading, which routinely spikes to
    95-99C during brief single-core Turbo Boost bursts while most cores and the
    heatsink remain cool. When per-core sensors (>= 4) are present and no
    hardware critical alarm is asserted, cap the reported effective CPU temp at
    `(mean of hottest 50% of cores) + 10C` so sustained multi-core heat triggers
    normally without false alarms on single-core boost spikes.
    """
    hwmon_dir = sys_root / "class/hwmon"
    if not hwmon_dir.is_dir():
        return None, None, ""

    by_name: dict[str, list[Path]] = {}
    for dev in sorted(hwmon_dir.iterdir()):
        try:
            name = (dev / "name").read_text().strip().lower()
        except OSError:
            continue
        if name in _CPU_HWMON_PRIORITY:
            by_name.setdefault(name, []).append(dev)

    for target in _CPU_HWMON_PRIORITY:
        for dev in by_name.get(target, ()):
            channels = _hwmon_temp_channels(dev)
            if not channels:
                continue

            pkg_temp: float | None = None
            for _, val_c, lbl, _ in channels:
                if lbl in {"package id 0", "tctl", "tdie"}:
                    pkg_temp = val_c
                    break
            if pkg_temp is None:
                for idx, val_c, _, _ in channels:
                    if idx == 1:
                        pkg_temp = val_c
                        break
            if pkg_temp is None:
                pkg_temp = channels[0][1]

            crit_alarm = any(alarm for _, _, _, alarm in channels)
            core_temps = [val_c for _, val_c, lbl, _ in channels if lbl.startswith("core ")]
            if not core_temps and target == "coretemp":
                # Fallback if labels are absent in a synthetic fixture with multiple channels
                core_temps = [val_c for idx, val_c, lbl, _ in channels if idx > 1 and not lbl]

            if not crit_alarm and len(core_temps) >= 4:
                sorted_cores = sorted(core_temps, reverse=True)
                top_k = max(2, len(sorted_cores) // 2)
                top_half_avg = sum(sorted_cores[:top_k]) / top_k
                effective = min(pkg_temp, top_half_avg + 10.0)
            else:
                effective = pkg_temp

            return round(effective, 1), round(pkg_temp, 1), f"hwmon:{target}"

    return None, None, ""


def _find_hwmon_temp(sys_root: Path, target_names: set[str]) -> tuple[float | None, str]:
    hwmon_dir = sys_root / "class/hwmon"
    if not hwmon_dir.is_dir():
        return None, ""
    for dev in sorted(hwmon_dir.iterdir()):
        try:
            name = (dev / "name").read_text().strip().lower()
        except OSError:
            continue
        if name in target_names:
            for cand in ("temp1_input", "temp2_input"):
                tf = dev / cand
                if tf.is_file():
                    try:
                        val = int(tf.read_text().strip()) / 1000.0
                        return round(val, 1), f"hwmon:{name}"
                    except (OSError, ValueError):
                        pass
    return None, ""


class SystemCollector:
    def __init__(self, proc_root: Path = Path("/proc"), sys_root: Path = Path("/sys")) -> None:
        self.proc_root = proc_root
        self.sys_root = sys_root
        self._prev_cpu: tuple[int, int] | None = None

    def collect(self) -> list[Reading]:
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

        # 2. CPU Temp (Intel coretemp / k10temp / acpitz)
        cpu_t, pkg_t, cpu_src = _find_cpu_hwmon_temp(self.sys_root)
        if cpu_t is not None:
            readings.append(Reading("cpu.temp_c", cpu_t, ReadingStatus.OK, cpu_src, unit="°C"))
            if pkg_t is not None and pkg_t != cpu_t:
                readings.append(Reading("cpu.package_temp_c", pkg_t, ReadingStatus.OK, cpu_src, unit="°C"))
        else:
            readings.append(Reading("cpu.temp_c", None, ReadingStatus.UNAVAILABLE, "hwmon", reason="no cpu thermal sensor"))

        # 3. NVMe Temp (unprivileged hwmon)
        nvme_t, nvme_src = _find_hwmon_temp(self.sys_root, {"nvme"})
        if nvme_t is not None:
            readings.append(Reading("nvme.temp_c", nvme_t, ReadingStatus.OK, nvme_src, unit="°C"))
        else:
            readings.append(Reading("nvme.temp_c", None, ReadingStatus.UNAVAILABLE, "hwmon", reason="no nvme thermal sensor"))

        # 4. RAM & Swap (/proc/meminfo)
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
        except Exception as exc:
            readings.append(Reading("memory.used_pct", None, ReadingStatus.ERROR, "/proc/meminfo", reason=str(exc)))

        # 5. Load & Uptime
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
