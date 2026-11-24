from __future__ import annotations

import math
import os
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from lsg.common.models import Reading, ReadingStatus
from lsg.common.runner import run_command


def _parse_float(text: str | None) -> float | None:
    if not text:
        return None
    parts = text.strip().split()
    if not parts:
        return None
    try:
        val = float(parts[0])
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    return val


def _gpu_placeholder_readings(status: ReadingStatus, source: str, reason: str) -> list[Reading]:
    return [
        Reading("gpu.temp_c", None, status, source, unit="°C", reason=reason),
        Reading("gpu.util_pct", None, status, source, unit="%", reason=reason),
        Reading("gpu.vram_used_mib", None, status, source, unit="MiB", reason=reason),
        Reading("gpu.vram_total_mib", None, status, source, unit="MiB", reason=reason),
        Reading("gpu.vram_pct", None, status, source, unit="%", reason=reason),
        Reading("gpu.power_w", None, status, source, unit="W", reason=reason),
        Reading("gpu.power_limit_w", None, status, source, unit="W", reason=reason),
        Reading("gpu.processes", [], status, source, reason=reason),
    ]


class GpuCollector:
    def __init__(self, sys_root: Path = Path("/sys"), timeout: float = 3.0) -> None:
        self.sys_root = sys_root
        self.timeout = timeout

    def runtime_status(self) -> str:
        # Check nvidia driver PCI devices first, fallback to vendor 0x10de scan
        drv_dir = self.sys_root / "bus/pci/drivers/nvidia"
        if drv_dir.is_dir():
            for dev in sorted(drv_dir.iterdir()):
                rs = dev / "power/runtime_status"
                if rs.is_file():
                    try:
                        return rs.read_text().strip().lower()
                    except OSError:
                        pass
        pci_dir = self.sys_root / "bus/pci/devices"
        if pci_dir.is_dir():
            for dev in sorted(pci_dir.iterdir()):
                try:
                    if (dev / "vendor").read_text().strip().lower() == "0x10de":
                        return (dev / "power/runtime_status").read_text().strip().lower()
                except OSError:
                    continue
        return "unknown"

    def collect(self) -> list[Reading]:
        rstat = self.runtime_status()
        if rstat == "suspended":
            reason = "dGPU runtime-suspended (D3cold); nvidia-smi skipped"
            return _gpu_placeholder_readings(ReadingStatus.SUSPENDED, "sysfs", reason)

        res = run_command(["nvidia-smi", "-q", "-x"], timeout=self.timeout)
        if not res.ok:
            st = ReadingStatus.ERROR if res.timed_out or res.returncode else ReadingStatus.UNAVAILABLE
            reason = res.error or res.stderr.strip() or f"exit={res.returncode}"
            return _gpu_placeholder_readings(st, "nvidia-smi", reason)

        try:
            root = ET.fromstring(res.stdout)
            gpu = root.find("gpu")
            if gpu is None:
                return _gpu_placeholder_readings(ReadingStatus.UNAVAILABLE, "nvidia-smi", "no <gpu> node")

            temp = _parse_float(gpu.findtext("temperature/gpu_temp"))
            util = _parse_float(gpu.findtext("utilization/gpu_util"))
            v_used = _parse_float(gpu.findtext("fb_memory_usage/used"))
            v_total = _parse_float(gpu.findtext("fb_memory_usage/total"))
            v_pct = round(v_used / v_total * 100.0, 1) if (v_used is not None and v_total and v_total > 0) else None

            pwr_node = gpu.find("gpu_power_readings")
            if pwr_node is None:
                pwr_node = gpu.find("power_readings")
            pwr_draw: float | None = None
            pwr_lim: float | None = None
            if pwr_node is not None:
                for tag in ("instant_power_draw", "average_power_draw", "power_draw"):
                    pwr_draw = _parse_float(pwr_node.findtext(tag))
                    if pwr_draw is not None:
                        break
                for tag in ("current_power_limit", "power_limit"):
                    pwr_lim = _parse_float(pwr_node.findtext(tag))
                    if pwr_lim is not None:
                        break

            procs: list[dict[str, Any]] = []
            for p in gpu.findall("processes/process_info"):
                pid_s = (p.findtext("pid") or "").strip()
                if not pid_s.isdigit():
                    continue
                full = (p.findtext("process_name") or "").strip()
                proc_cmd = full.split()[0] if full else "unknown"
                proc_name = os.path.basename(proc_cmd) or "unknown"
                proc_type = (p.findtext("type") or "?").strip() or "?"
                mib = _parse_float(p.findtext("used_memory")) or 0.0
                procs.append({
                    "pid": int(pid_s),
                    "name": proc_name,
                    "type": proc_type,
                    "mib": int(round(mib)),
                })
            procs.sort(key=lambda x: x["mib"], reverse=True)

            out = [
                Reading("gpu.temp_c", int(round(temp)) if temp is not None else None, ReadingStatus.OK if temp is not None else ReadingStatus.UNAVAILABLE, "nvidia-smi", unit="°C"),
                Reading("gpu.util_pct", int(round(util)) if util is not None else None, ReadingStatus.OK if util is not None else ReadingStatus.UNAVAILABLE, "nvidia-smi", unit="%"),
                Reading("gpu.vram_used_mib", int(round(v_used)) if v_used is not None else None, ReadingStatus.OK if v_used is not None else ReadingStatus.UNAVAILABLE, "nvidia-smi", unit="MiB"),
                Reading("gpu.vram_total_mib", int(round(v_total)) if v_total is not None else None, ReadingStatus.OK if v_total is not None else ReadingStatus.UNAVAILABLE, "nvidia-smi", unit="MiB"),
                Reading("gpu.vram_pct", v_pct, ReadingStatus.OK if v_pct is not None else ReadingStatus.UNAVAILABLE, "nvidia-smi", unit="%"),
                Reading("gpu.power_w", round(pwr_draw, 1) if pwr_draw is not None else None, ReadingStatus.OK if pwr_draw is not None else ReadingStatus.UNAVAILABLE, "nvidia-smi", unit="W"),
                Reading("gpu.power_limit_w", round(pwr_lim, 1) if pwr_lim is not None else None, ReadingStatus.OK if pwr_lim is not None else ReadingStatus.UNAVAILABLE, "nvidia-smi", unit="W"),
                Reading("gpu.processes", procs, ReadingStatus.OK, "nvidia-smi"),
            ]
            return out
        except ET.ParseError as exc:
            return _gpu_placeholder_readings(ReadingStatus.ERROR, "nvidia-smi", f"xml parse error: {exc}")
