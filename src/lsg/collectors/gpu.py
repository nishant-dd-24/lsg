from __future__ import annotations

import math
import os
import time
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


_SUSPEND_TRANSITION_REASONS = {
    "suspended": "dGPU runtime-suspended (D3cold); nvidia-smi skipped",
    "suspending": "dGPU runtime-suspending (D3cold); nvidia-smi skipped",
    "resuming": "dGPU runtime-resuming; nvidia-smi skipped",
}


def _read_sysfs_text(path: Path) -> str | None:
    try:
        return path.read_text().strip().lower()
    except OSError:
        return None


def _is_display_pci_device(dev: Path) -> bool | None:
    """Return True for PCI display class (0x03*), False for non-display, None if absent."""
    cls = _read_sysfs_text(dev / "class")
    if cls is None:
        return None
    return cls.startswith("0x03")


class GpuCollector:
    """Zero-wake GPU telemetry collector with RTD3 sleep-yield backoff."""

    def __init__(
        self,
        sys_root: Path = Path("/sys"),
        timeout: float = 3.0,
        idle_backoff_sec: float = 35.0,
        max_idle_backoff_sec: float = 120.0,
    ) -> None:
        self.sys_root = sys_root
        self.timeout = timeout
        self.idle_backoff_sec = max(0.0, float(idle_backoff_sec))
        self.max_idle_backoff_sec = max(self.idle_backoff_sec, float(max_idle_backoff_sec))
        self._idle_streak = 0
        self._idle_yield_until = 0.0
        self.last_runtime_status: str = "unknown"

    def _find_gpu_pci_device(self) -> Path | None:
        # Check nvidia driver PCI devices first
        drv_dir = self.sys_root / "bus/pci/drivers/nvidia"
        if drv_dir.is_dir():
            candidates = [
                dev for dev in sorted(drv_dir.iterdir())
                if (dev / "power/runtime_status").is_file()
            ]
            for dev in candidates:
                if _is_display_pci_device(dev) is True:
                    return dev
            for dev in candidates:
                if _is_display_pci_device(dev) is None:
                    return dev

        # Fallback to vendor 0x10de scan, preferring display class over audio/USB functions
        pci_dir = self.sys_root / "bus/pci/devices"
        if pci_dir.is_dir():
            unclassed: list[Path] = []
            for dev in sorted(pci_dir.iterdir()):
                if _read_sysfs_text(dev / "vendor") != "0x10de":
                    continue
                if not (dev / "power/runtime_status").is_file():
                    continue
                is_disp = _is_display_pci_device(dev)
                if is_disp is True:
                    return dev
                if is_disp is None:
                    unclassed.append(dev)
            if unclassed:
                return unclassed[0]
        return None

    def _read_pci_power(self) -> tuple[str, bool, int | None]:
        """Return (runtime_status, runtime_pm_auto, runtime_usage) from sysfs without waking."""
        dev = self._find_gpu_pci_device()
        if dev is None:
            return "unknown", False, None

        rstat = _read_sysfs_text(dev / "power/runtime_status")
        if not rstat:
            return "unknown", False, None

        control = _read_sysfs_text(dev / "power/control")
        runtime_enabled = _read_sysfs_text(dev / "power/runtime_enabled")
        usage_raw = _read_sysfs_text(dev / "power/runtime_usage")
        usage: int | None = None
        if usage_raw is not None:
            try:
                usage = int(usage_raw)
            except ValueError:
                usage = None

        pm_auto = (
            rstat != "unsupported"
            and (control is None or control == "auto")
            and (runtime_enabled is None or runtime_enabled == "enabled")
        )
        return rstat, pm_auto, usage

    def runtime_status(self) -> str:
        rstat, _, _ = self._read_pci_power()
        self.last_runtime_status = rstat
        return rstat

    def collect(self, now: float | None = None) -> list[Reading]:
        t = time.monotonic() if now is None else now
        rstat, pm_auto, usage = self._read_pci_power()
        self.last_runtime_status = rstat

        if rstat in _SUSPEND_TRANSITION_REASONS:
            if rstat == "suspended":
                self._idle_streak = 0
                self._idle_yield_until = 0.0
            return _gpu_placeholder_readings(
                ReadingStatus.SUSPENDED,
                "sysfs",
                _SUSPEND_TRANSITION_REASONS[rstat],
            )

        # If kernel PM refcount is already 0 under runtime PM, autosuspend is imminent;
        # invoking nvidia-smi would re-acquire a wake reference and abort sleep.
        if pm_auto and rstat == "active" and usage == 0:
            return []

        # Yield nvidia-smi polling while an idle active GPU cools down toward D3cold.
        if pm_auto and rstat == "active" and self.idle_backoff_sec > 0 and t < self._idle_yield_until:
            return []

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
            is_busy = bool(procs) or (util is not None and util > 0)
            if is_busy:
                self._idle_streak = 0
                self._idle_yield_until = 0.0
            elif pm_auto and self.idle_backoff_sec > 0:
                self._idle_streak += 1
                backoff = min(
                    self.max_idle_backoff_sec,
                    self.idle_backoff_sec * (2 ** (self._idle_streak - 1)),
                )
                self._idle_yield_until = t + backoff
            return out
        except ET.ParseError as exc:
            return _gpu_placeholder_readings(ReadingStatus.ERROR, "nvidia-smi", f"xml parse error: {exc}")
