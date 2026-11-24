from __future__ import annotations

import time
from pathlib import Path

from lsg.common.models import Reading, ReadingStatus


def _read_cpu_stat(proc_root: Path) -> tuple[int, int] | None:
    try:
        line = (proc_root / "stat").read_text().splitlines()[0]
        parts = [int(x) for x in line.split()[1:9]]
        idle = parts[3] + parts[4]
        total = sum(parts)
        return idle, total
    except Exception:
        return None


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
        cpu_t, cpu_src = _find_hwmon_temp(self.sys_root, {"coretemp", "k10temp", "zenpower", "acpitz"})
        if cpu_t is not None:
            readings.append(Reading("cpu.temp_c", cpu_t, ReadingStatus.OK, cpu_src, unit="°C"))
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
