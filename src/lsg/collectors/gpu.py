from __future__ import annotations

import os
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from lsg.common.models import Reading, ReadingStatus
from lsg.common.runner import run_command


def _parse_float(text: str | None) -> float | None:
    if not text:
        return None
    tok = text.strip().split()[0]
    try:
        return float(tok)
    except ValueError:
        return None


class GpuCollector:
    def __init__(self, sys_root: Path = Path("/sys"), timeout: float = 3.0) -> None:
        self.sys_root = sys_root
        self.timeout = timeout

    def runtime_status(self) -> str:
        # Check nvidia driver PCI devices first, fallback to vendor 0x10de scan
        drv_dir = self.sys_root / "bus/pci/drivers/nvidia"
        if drv_dir.is_dir():
            for dev in drv_dir.iterdir():
                rs = dev / "power/runtime_status"
                if rs.is_file():
                    try:
                        return rs.read_text().strip().lower()
                    except OSError:
                        pass
        pci_dir = self.sys_root / "bus/pci/devices"
        if pci_dir.is_dir():
            for dev in pci_dir.iterdir():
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
            return [
                Reading("gpu.temp_c", None, ReadingStatus.SUSPENDED, "sysfs", unit="°C", reason=reason),
                Reading("gpu.util_pct", None, ReadingStatus.SUSPENDED, "sysfs", unit="%", reason=reason),
                Reading("gpu.vram_used_mib", None, ReadingStatus.SUSPENDED, "sysfs", unit="MiB", reason=reason),
                Reading("gpu.vram_total_mib", None, ReadingStatus.SUSPENDED, "sysfs", unit="MiB", reason=reason),
                Reading("gpu.vram_pct", None, ReadingStatus.SUSPENDED, "sysfs", unit="%", reason=reason),
                Reading("gpu.power_w", None, ReadingStatus.SUSPENDED, "sysfs", unit="W", reason=reason),
                Reading("gpu.processes", [], ReadingStatus.SUSPENDED, "sysfs", reason=reason),
            ]

        res = run_command(["nvidia-smi", "-q", "-x"], timeout=self.timeout)
        if not res.ok:
            st = ReadingStatus.ERROR if res.timed_out or res.returncode else ReadingStatus.UNAVAILABLE
            reason = res.error or res.stderr.strip() or f"exit={res.returncode}"
            return [
                Reading("gpu.temp_c", None, st, "nvidia-smi", unit="°C", reason=reason),
                Reading("gpu.util_pct", None, st, "nvidia-smi", unit="%", reason=reason),
                Reading("gpu.vram_pct", None, st, "nvidia-smi", unit="%", reason=reason),
                Reading("gpu.processes", [], st, "nvidia-smi", reason=reason),
            ]

        try:
            root = ET.fromstring(res.stdout)
            gpu = root.find("gpu")
            if gpu is None:
                return [Reading("gpu.temp_c", None, ReadingStatus.UNAVAILABLE, "nvidia-smi", reason="no <gpu> node")]

            temp = _parse_float(gpu.findtext("temperature/gpu_temp"))
            util = _parse_float(gpu.findtext("utilization/gpu_util"))
            v_used = _parse_float(gpu.findtext("fb_memory_usage/used"))
            v_total = _parse_float(gpu.findtext("fb_memory_usage/total"))
            v_pct = round(v_used / v_total * 100.0, 1) if (v_used is not None and v_total and v_total > 0) else None

            pwr_node = gpu.find("gpu_power_readings") or gpu.find("power_readings")
            pwr_draw = _parse_float((pwr_node.findtext("instant_power_draw") or pwr_node.findtext("average_power_draw") or pwr_node.findtext("power_draw"))) if pwr_node is not None else None
            pwr_lim = _parse_float(pwr_node.findtext("current_power_limit") or (pwr_node.findtext("power_limit") if pwr_node is not None else None)) if pwr_node is not None else None

            procs: list[dict[str, Any]] = []
            for p in gpu.findall("processes/process_info"):
                pid_s = p.findtext("pid", "")
                if not pid_s.isdigit():
                    continue
                full = p.findtext("process_name", "unknown")
                mib = _parse_float(p.findtext("used_memory")) or 0.0
                procs.append({
                    "pid": int(pid_s),
                    "name": os.path.basename(full.split()[0]),
                    "type": p.findtext("type", "?"),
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
            return [Reading("gpu.temp_c", None, ReadingStatus.ERROR, "nvidia-smi", reason=f"xml parse error: {exc}")]
