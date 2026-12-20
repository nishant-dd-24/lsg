"""Persistent zero-flicker page controllers for the LSG GTK4 dashboard."""
from __future__ import annotations

import copy
import re
import threading
from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("GLib", "2.0")
from gi.repository import GLib, Gtk, Pango

from lsg.common.config import ConfigError, load_config, save_user_config
from lsg.common.paths import user_config_file, user_css_file
from lsg.protection.audit import REISUB_MASK, decode_sysrq_mask
from lsg.recovery.tracker import read_boot_id
from lsg.ui.charts import (
    ChartSeries,
    MultiSeriesChart,
    SparklineChart,
)
from lsg.ui.layouts import Columns, EventRow, MaxWidthBox, SettingRow, WrapRow
from lsg.ui.palette import rgb
from lsg.ui.widgets import (
    AnimatedNumberLabel,
    LegendItem,
    ProcessContextMenu,
    SegmentedControl,
    TelemetryRow,
    clear_box,
    format_event_category,
    format_local_time,
    format_reading,
    format_uptime,
    make_card,
    make_col_head,
    make_count_label,
    make_dot,
    make_progress_bar,
    make_section,
    make_section_label,
    make_severity_tag,
    make_status_pill,
    metric_status,
    normalize_telemetry_value,
    reading_num,
    set_reading,
    update_dot,
    update_progress_bar,
    update_status_pill,
)


def _series_values(series_map: dict[str, list[dict[str, Any]]], metric: str) -> list[float]:
    rows = series_map.get(metric) or []
    return [float(pt["value"]) for pt in rows if pt.get("status") == "OK" and isinstance(pt.get("value"), (int, float))]


def _extract_fan_rpm(readings: dict[str, Any], deep: dict[str, Any] | None, fan_key: str) -> int | None:
    val = reading_num(readings, f"fan.{fan_key}_rpm")
    if val is None and isinstance(deep, dict):
        fans = deep.get("fans")
        if isinstance(fans, dict):
            raw = fans.get(f"{fan_key}_rpm")
            if isinstance(raw, (int, float)):
                val = float(raw)
    return int(round(val)) if val is not None else None


def _group_cores_by_kind(cores: list[dict[str, Any]]) -> list[tuple[str, list[dict[str, Any]]]]:
    p_cores = [c for c in cores if str(c.get("kind", "")).upper() == "P"]
    e_cores = [c for c in cores if str(c.get("kind", "")).upper() == "E"]
    other = [c for c in cores if str(c.get("kind", "")).upper() not in ("P", "E")]
    groups: list[tuple[str, list[dict[str, Any]]]] = []
    if p_cores:
        groups.append(("P-cores", p_cores))
    if e_cores:
        groups.append(("E-cores", e_cores))
    if other:
        groups.append(("Other cores", other))
    return groups


def _classify_cstate_bucket(name: str) -> str:
    up = name.strip().upper()
    if up == "C0":
        return "C0 Active"
    if up.startswith("C8") or up.startswith("C10") or up.startswith("C9"):
        return "C8/C10"
    if up == "POLL" or up.startswith("C1"):
        return "C1"
    return "C6"


_CORE_GROUP_TITLES = {
    "P-cores": "Performance cores",
    "E-cores": "Efficiency cores",
    "Other cores": "Other cores",
}


def _aggregate_cstate_residency(
    cpus: list[dict[str, Any]],
) -> tuple[dict[str, float], dict[str, float]] | None:
    raw_sums: dict[str, float] = {}
    samples = 0
    for cpu in cpus:
        cs = cpu.get("cstate_pct")
        if not isinstance(cs, dict) or not cs:
            continue
        samples += 1
        for k, v in cs.items():
            if isinstance(v, (int, float)):
                raw_sums[str(k)] = raw_sums.get(str(k), 0.0) + float(v)
    if samples == 0 or not raw_sums:
        return None

    raw_avg = {k: round(v / samples, 1) for k, v in raw_sums.items()}
    buckets = {"C0 Active": 0.0, "C1": 0.0, "C6": 0.0, "C8/C10": 0.0}
    for k, pct in raw_avg.items():
        b = _classify_cstate_bucket(k)
        buckets[b] += pct

    total = sum(buckets.values())
    if total > 0:
        buckets = {k: round(v / total * 100.0, 1) for k, v in buckets.items()}
    return buckets, raw_avg


class _CStateResidencyBar(Gtk.DrawingArea):
    """Lightweight static stacked Cairo bar showing aggregated C-state residency."""

    _SEGMENTS = (
        ("C0 Active", "idle_0"),
        ("C1", "idle_1"),
        ("C6", "idle_2"),
        ("C8/C10", "idle_3"),
    )

    def __init__(self) -> None:
        super().__init__()
        self.add_css_class("lsg-cstate-bar")
        self.set_content_height(16)
        self.set_hexpand(True)
        self._buckets: dict[str, float] | None = None
        self.set_draw_func(self._on_draw)

    def set_buckets(self, buckets: dict[str, float] | None) -> None:
        self._buckets = dict(buckets) if buckets is not None else None
        self.queue_draw()

    def _on_draw(self, _area: Gtk.DrawingArea, cr: Any, width: int, height: int) -> None:
        if width <= 2 or height <= 2:
            return
        cr.set_source_rgb(*rgb("surface"))
        cr.rectangle(0, 0, width, height)
        cr.fill()
        if not self._buckets:
            return

        total = sum(max(0.0, self._buckets.get(k, 0.0)) for k, _ in self._SEGMENTS)
        if total <= 0:
            return

        x = 0.0
        for idx, (key, role) in enumerate(self._SEGMENTS):
            val = max(0.0, self._buckets.get(key, 0.0))
            if val <= 0:
                continue
            seg_w = (width - x) if idx == len(self._SEGMENTS) - 1 else (val / total) * width
            if seg_w <= 0.5:
                continue
            cr.set_source_rgb(*rgb(role))
            cr.rectangle(x, 0, seg_w, height)
            cr.fill()
            x += seg_w


def sysrq_status(sr: dict[str, Any]) -> tuple[str, str]:
    """Pill text and severity for the SysRq audit measured against the configured target."""
    if not sr.get("target_met", sr.get("reisub_ready", False)):
        return f"SysRq {sr.get('value')} (target {sr.get('target', 244)})", "WARN"
    if sr.get("reisub_ready"):
        return "REISUB Ready", "OK"
    return f"SysRq {sr.get('value')} (target met)", "OK"


def overview_alert(readings: dict[str, Any], cfg: dict[str, Any]) -> tuple[str, str] | None:
    """Headline and severity naming what is past its limit, or None when nothing is."""
    thr = cfg["thresholds"]
    found: list[tuple[str, str]] = []
    for name, key, section, warn, crit in (
        ("CPU", "cpu.temp_c", "cpu", "warn_temp_c", "crit_temp_c"),
        ("GPU", "gpu.temp_c", "gpu", "warn_temp_c", "crit_temp_c"),
        ("VRAM", "gpu.vram_pct", "gpu", "warn_vram_pct", "crit_vram_pct"),
        ("RAM", "memory.used_pct", "memory", "warn_used_pct", "crit_used_pct"),
    ):
        found.append((name, metric_status(reading_num(readings, key), "OK", thr[section][warn], thr[section][crit])))
    for key, reading in sorted(readings.items()):
        fs = reading.get("value")
        if not key.startswith("fs.") or not isinstance(fs, dict) or not fs.get("mounted", False):
            continue
        used = float(fs.get("used_pct", 0.0) or 0.0)
        st = metric_status(used, "OK", thr["filesystem"]["warn_used_pct"], thr["filesystem"]["crit_used_pct"])
        found.append((f"disk {fs.get('mountpoint', key)}", "CRIT" if fs.get("mode") == "ro" else st))

    for status, word in (("CRIT", "critical"), ("WARN", "high")):
        names = [name for name, st in found if st == status]
        if names:
            text = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
            return f"{text[0].upper()}{text[1:]} {word}", status
    return None


def _tag_label_for_status(status: str) -> str:
    if status == "CRIT":
        return "Critical"
    if status == "WARN":
        return "Warning"
    return ""


def _format_sensor_reading(readings: dict[str, Any], key: str) -> tuple[str, str]:
    text, status = format_reading(readings, key)
    if status == "SUSPENDED":
        return "Asleep", "SUSPENDED"
    if status == "OK":
        r = readings.get(key) or {}
        unit = str(r.get("unit") or "")
        if unit and unit not in ("°C", "%", "s"):
            return normalize_telemetry_value(f"{r['value']} {unit}", "OK")
    return text, status


def _sensor_threshold_pct(readings: dict[str, Any], pct_key: str, used_key: str, total_key: str) -> float | None:
    pct = reading_num(readings, pct_key)
    if pct is not None:
        return pct
    used = reading_num(readings, used_key)
    total = reading_num(readings, total_key)
    if used is not None and total is not None and total > 0:
        return (used / total) * 100.0
    return None


class OverviewPage:
    """Overview page showing system health headline, key metric columns, and recent history."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self.root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)
        self.root.set_vexpand(True)

        # Headline block on the page background (no box)
        hero = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        hero_status = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.hero_dot = make_dot("UNAVAILABLE")
        self.hero_title = Gtk.Label(label="Checking system status...")
        self.hero_title.add_css_class("lsg-title")
        self.hero_title.set_xalign(0.0)
        self.hero_title.set_hexpand(True)
        self.hero_title.set_wrap(True)
        self.hero_title.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        hero_status.append(self.hero_dot)
        hero_status.append(self.hero_title)

        self.hero_sub = Gtk.Label(label="")
        self.hero_sub.add_css_class("lsg-muted")
        self.hero_sub.set_xalign(0.0)
        self.hero_sub.set_wrap(True)
        self.hero_sub.set_wrap_mode(Pango.WrapMode.WORD_CHAR)

        self.hero_sysrq_warn = Gtk.Label(label="")
        self.hero_sysrq_warn.set_xalign(0.0)
        self.hero_sysrq_warn.set_wrap(True)
        self.hero_sysrq_warn.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.hero_sysrq_warn.set_visible(False)

        self.hero_disk_warn = Gtk.Label(label="")
        self.hero_disk_warn.set_xalign(0.0)
        self.hero_disk_warn.set_wrap(True)
        self.hero_disk_warn.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.hero_disk_warn.set_visible(False)

        hero.append(hero_status)
        hero.append(self.hero_sub)
        hero.append(self.hero_sysrq_warn)
        hero.append(self.hero_disk_warn)
        self.root.append(hero)

        # 3-column metrics on the page background
        grid = Columns((3, 1), 17, spacing=20)
        grid.set_vexpand(False)

        cpu_t = cfg["thresholds"]["cpu"]
        gpu_t = cfg["thresholds"]["gpu"]
        mem_t = cfg["thresholds"]["memory"]

        self.cpu_col, self.cpu_val, self.cpu_pill, self.cpu_detail, self.cpu_chart, self.cpu_fan_badge = self._make_kpi_column(
            "CPU",
            SparklineChart(min_val=25.0, max_val=105.0, warn_threshold=cpu_t["warn_temp_c"], crit_threshold=cpu_t["crit_temp_c"], height=78, base_color="series_cpu"),
            fan_placeholder="Fan —",
        )
        self.gpu_col, self.gpu_val, self.gpu_pill, self.gpu_detail, self.gpu_chart, self.gpu_fan_badge = self._make_kpi_column(
            "GPU",
            SparklineChart(min_val=25.0, max_val=95.0, warn_threshold=gpu_t["warn_temp_c"], crit_threshold=gpu_t["crit_temp_c"], height=78, base_color="series_gpu"),
            fan_placeholder="Fan —",
        )
        self.mem_col, self.mem_val, self.mem_pill, self.mem_detail, self.mem_chart, _ = self._make_kpi_column(
            "Memory & storage",
            SparklineChart(min_val=0.0, max_val=100.0, warn_threshold=mem_t["warn_used_pct"], crit_threshold=mem_t["crit_used_pct"], height=78, base_color="series_memory"),
        )
        grid.append(self.cpu_col)
        grid.append(self.gpu_col)
        grid.append(self.mem_col)
        self.root.append(grid)

        # Combined history section on the page background (only the chart plot area is a box)
        hist_sec = make_section("Recent history", spacing=10)
        hist_sec.box.set_vexpand(True)

        legend_row = WrapRow(12)
        self.leg_cpu_t = LegendItem("CPU temp (°C)", "series_cpu")
        self.leg_cpu_u = LegendItem("CPU load (%)", "series_cpu", dashed=True)
        self.leg_gpu_t = LegendItem("GPU temp (°C)", "series_gpu")
        self.leg_ram_u = LegendItem("RAM (%)", "series_memory")
        for leg in (self.leg_cpu_t, self.leg_cpu_u, self.leg_gpu_t, self.leg_ram_u):
            legend_row.append(leg)
        hist_sec.header.append(legend_row)

        self.history_chart = MultiSeriesChart(height=210, unit="")
        self.history_chart.set_vexpand(True)
        self.history_chart.set_series_list([], empty_text="No readings yet")
        hist_sec.box.append(self.history_chart)
        self.root.append(hist_sec.box)

    def _make_kpi_column(
        self,
        title: str,
        chart: SparklineChart,
        fan_placeholder: str | None = None,
    ) -> tuple[Gtk.Box, AnimatedNumberLabel, Gtk.Label, Gtk.Label, SparklineChart, Gtk.Label | None]:
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        top = WrapRow(8)
        tl = make_section_label(title)
        tl.set_hexpand(True)
        tl.set_valign(Gtk.Align.CENTER)
        pill = make_status_pill("", "UNAVAILABLE")
        top.append(tl)
        top.append(pill)

        val_row = WrapRow(8)
        val = AnimatedNumberLabel("—")
        val.add_css_class("lsg-big")
        val.set_xalign(0.0)
        val.set_hexpand(True)
        set_reading(val, "—", "UNAVAILABLE")
        val_row.append(val)

        fan_badge: Gtk.Label | None = None
        if fan_placeholder is not None:
            fan_badge = Gtk.Label()
            fan_badge.add_css_class("lsg-num")
            fan_badge.set_valign(Gtk.Align.CENTER)
            fan_badge.set_tooltip_text("hwmon:dell_smm")
            set_reading(fan_badge, fan_placeholder, "UNAVAILABLE")
            val_row.append(fan_badge)

        detail = Gtk.Label(label="—")
        detail.add_css_class("lsg-muted")
        detail.set_xalign(0.0)
        detail.set_wrap(True)
        detail.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        detail.set_vexpand(True)
        detail.set_valign(Gtk.Align.START)

        chart.set_series([], empty_text="No readings yet")

        col.append(top)
        col.append(val_row)
        col.append(detail)
        col.append(chart)
        return col, val, pill, detail, chart, fan_badge

    def _update_headline(self, data: dict[str, Any], cfg: dict[str, Any]) -> None:
        readings = data["readings"]
        audit = data["audit"]
        daemon_up = data["daemon_up"]
        paused = data["paused"]

        if not daemon_up:
            update_dot(self.hero_dot, "WARN")
            self.hero_title.set_text("Monitoring is offline")
        elif paused:
            update_dot(self.hero_dot, "WARN")
            self.hero_title.set_text("Monitoring is paused")
        else:
            title, status = overview_alert(readings, cfg) or ("Everything is within limits", "OK")
            update_dot(self.hero_dot, status)
            self.hero_title.set_text(title)

        self.hero_sub.set_text(
            "Actions are blocked by observe-only mode"
            if cfg["protection"]["observe_only"]
            else "Actions are allowed"
        )

        sr = audit.get("sysrq", {})
        if sr.get("value") is not None and not sr.get("target_met", sr.get("reisub_ready", False)):
            set_reading(
                self.hero_sysrq_warn,
                f"Emergency keys (SysRq) target is not met: current value {sr.get('value')}, wanted {sr.get('target', 244)}",
                "WARN",
            )
            self.hero_sysrq_warn.set_visible(True)
        elif "error" in sr:
            set_reading(self.hero_sysrq_warn, "Emergency keys (SysRq) status could not be read", "WARN")
            self.hero_sysrq_warn.set_visible(True)
        else:
            self.hero_sysrq_warn.set_visible(False)

        ntfs = audit.get("ntfs_shared", {})
        if ntfs.get("mounted"):
            mode = str(ntfs.get("mode", ""))
            dirty = bool(ntfs.get("dirty_warning", False))
            mp = str(ntfs.get("mountpoint") or "/mnt/shared")
            if mode == "ro" and dirty:
                set_reading(self.hero_disk_warn, f"Shared disk ({mp}) is mounted read-only and marked dirty", "CRIT")
                self.hero_disk_warn.set_visible(True)
            elif mode == "ro":
                set_reading(self.hero_disk_warn, f"Shared disk ({mp}) is mounted read-only", "CRIT")
                self.hero_disk_warn.set_visible(True)
            elif dirty:
                set_reading(self.hero_disk_warn, f"Shared disk ({mp}) is marked dirty", "WARN")
                self.hero_disk_warn.set_visible(True)
            else:
                self.hero_disk_warn.set_visible(False)
        else:
            self.hero_disk_warn.set_visible(False)

    @staticmethod
    def _format_gpu_detail(readings: dict[str, Any]) -> str:
        vram_used = reading_num(readings, "gpu.vram_used_mib")
        vram_tot = reading_num(readings, "gpu.vram_total_mib")
        if vram_used is not None and vram_tot is not None:
            vram_txt = f"VRAM {int(round(vram_used))} / {int(round(vram_tot))} MiB"
        elif vram_used is not None:
            vram_txt = f"VRAM {int(round(vram_used))} MiB"
        else:
            vram_txt = "VRAM —"
        pwr = reading_num(readings, "gpu.power_w")
        pwr_txt = f"power {pwr:.1f} W" if pwr is not None else "power —"
        return f"{vram_txt}, {pwr_txt}"

    @staticmethod
    def _format_mem_detail(readings: dict[str, Any]) -> str:
        mem_used = reading_num(readings, "memory.used_gib")
        mem_tot = reading_num(readings, "memory.total_gib")
        if mem_used is not None and mem_tot is not None:
            mem_part = f"Used {mem_used:.1f} / {mem_tot:.1f} GiB"
        elif mem_used is not None:
            mem_part = f"Used {mem_used:.1f} GiB"
        else:
            mem_part = "Used —"

        root_fs = (readings.get("fs.root.state") or {}).get("value")
        if isinstance(root_fs, dict) and root_fs.get("mounted") and root_fs.get("used_pct") is not None:
            ro_suffix = " (read-only)" if root_fs.get("mode") == "ro" else ""
            root_part = f"root disk {root_fs.get('used_pct')}%{ro_suffix}"
        else:
            root_part = "root disk —"

        nvme_txt, _ = format_reading(readings, "nvme.temp_c")
        return f"{mem_part}, {root_part}, NVMe {nvme_txt}"

    def update(self, data: dict[str, Any], cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        readings = data["readings"]
        deep = data.get("deep")
        series = data.get("series", {})

        self._update_headline(data, cfg)

        # CPU
        cpu_txt, cpu_raw_st = format_reading(readings, "cpu.temp_c")
        cpu_num = reading_num(readings, "cpu.temp_c")
        cpu_st = metric_status(cpu_num, cpu_raw_st, cfg["thresholds"]["cpu"]["warn_temp_c"], cfg["thresholds"]["cpu"]["crit_temp_c"])
        set_reading(self.cpu_val, cpu_txt, cpu_st)
        update_status_pill(self.cpu_pill, _tag_label_for_status(cpu_st), cpu_st)
        cpu_rpm = _extract_fan_rpm(readings, deep, "cpu")
        if self.cpu_fan_badge is not None:
            set_reading(
                self.cpu_fan_badge,
                f"Fan {cpu_rpm} RPM" if cpu_rpm is not None else "Fan —",
                "OK" if cpu_rpm is not None else "UNAVAILABLE",
            )
        cpu_util_txt, _ = format_reading(readings, "cpu.util_pct")
        load_1m_txt, _ = format_reading(readings, "system.load_1m")
        self.cpu_detail.set_text(f"Load {cpu_util_txt}, 1-minute average {load_1m_txt}")
        self.cpu_chart.set_series(
            _series_values(series, "cpu.temp_c"),
            empty_text="No readings yet",
            warn_threshold=cfg["thresholds"]["cpu"]["warn_temp_c"],
            crit_threshold=cfg["thresholds"]["cpu"]["crit_temp_c"],
        )

        # GPU
        gpu_txt, gpu_raw_st = format_reading(readings, "gpu.temp_c")
        gpu_num = reading_num(readings, "gpu.temp_c")
        gpu_st = metric_status(gpu_num, gpu_raw_st, cfg["thresholds"]["gpu"]["warn_temp_c"], cfg["thresholds"]["gpu"]["crit_temp_c"])
        update_status_pill(self.gpu_pill, _tag_label_for_status(gpu_st), gpu_st)
        gpu_rpm = _extract_fan_rpm(readings, deep, "gpu")
        if self.gpu_fan_badge is not None:
            set_reading(
                self.gpu_fan_badge,
                f"Fan {gpu_rpm} RPM" if gpu_rpm is not None else "Fan —",
                "OK" if gpu_rpm is not None else "UNAVAILABLE",
            )
        if gpu_raw_st == "SUSPENDED":
            set_reading(self.gpu_val, "Asleep", "SUSPENDED")
            self.gpu_detail.set_text("Powered down to save energy")
            self.gpu_chart.set_series([], empty_text="GPU is asleep")
        else:
            set_reading(self.gpu_val, gpu_txt, gpu_st)
            self.gpu_detail.set_text(self._format_gpu_detail(readings))
            self.gpu_chart.set_series(
                _series_values(series, "gpu.temp_c"),
                empty_text="No readings yet",
                warn_threshold=cfg["thresholds"]["gpu"]["warn_temp_c"],
                crit_threshold=cfg["thresholds"]["gpu"]["crit_temp_c"],
            )

        # Memory & storage
        mem_txt, mem_raw_st = format_reading(readings, "memory.used_pct")
        mem_num = reading_num(readings, "memory.used_pct")
        mem_st = metric_status(mem_num, mem_raw_st, cfg["thresholds"]["memory"]["warn_used_pct"], cfg["thresholds"]["memory"]["crit_used_pct"])
        set_reading(self.mem_val, mem_txt, mem_st)
        update_status_pill(self.mem_pill, _tag_label_for_status(mem_st), mem_st)
        self.mem_detail.set_text(self._format_mem_detail(readings))
        self.mem_chart.set_series(
            _series_values(series, "memory.used_pct"),
            empty_text="No readings yet",
            warn_threshold=cfg["thresholds"]["memory"]["warn_used_pct"],
            crit_threshold=cfg["thresholds"]["memory"]["crit_used_pct"],
        )

        # Combined history
        self.leg_cpu_t.set_value(cpu_txt)
        self.leg_gpu_t.set_value("Asleep" if gpu_raw_st == "SUSPENDED" else gpu_txt)
        self.leg_cpu_u.set_value(cpu_util_txt)
        self.leg_ram_u.set_value(mem_txt)

        self.history_chart.set_series_list(
            [
                ChartSeries("CPU temp (°C)", _series_values(series, "cpu.temp_c"), "series_cpu", unit="°C", fill=True),
                ChartSeries("CPU load (%)", _series_values(series, "cpu.util_pct"), "series_cpu", unit="%", fill=False, dashed=True),
                ChartSeries("GPU temp (°C)", _series_values(series, "gpu.temp_c"), "series_gpu", unit="°C", fill=False),
                ChartSeries("RAM (%)", _series_values(series, "memory.used_pct"), "series_memory", unit="%", fill=False),
            ],
            empty_text="No readings yet",
        )


class HardwarePage:
    """Hardware telemetry charts, core/CPU matrix, sensors, and filesystem capacity."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self.root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)

        # Top Charts (plain sections without cards; plot area is the box)
        charts_grid = Columns((2, 1), 24, spacing=20)

        sec_cpu = make_section("CPU temperature and load", spacing=10)
        cpu_leg = WrapRow(12)
        self.leg_cpu_t = LegendItem("Temp (°C)", "series_cpu")
        self.leg_cpu_u = LegendItem("Load (%)", "series_cpu", dashed=True)
        cpu_leg.append(self.leg_cpu_t)
        cpu_leg.append(self.leg_cpu_u)
        self.chart_cpu = MultiSeriesChart(height=155, unit="")
        self.chart_cpu.set_series_list([], empty_text="No readings yet")
        sec_cpu.box.append(cpu_leg)
        sec_cpu.box.append(self.chart_cpu)
        charts_grid.append(sec_cpu.box)

        sec_gpu = make_section("GPU temperature, load and memory", spacing=10)
        gpu_leg = WrapRow(12)
        self.leg_gpu_t = LegendItem("Temp (°C)", "series_gpu")
        self.leg_gpu_u = LegendItem("Load (%)", "series_gpu", dashed=True)
        self.leg_gpu_v = LegendItem("VRAM (%)", "series_memory")
        gpu_leg.append(self.leg_gpu_t)
        gpu_leg.append(self.leg_gpu_u)
        gpu_leg.append(self.leg_gpu_v)
        self.chart_gpu = MultiSeriesChart(height=155, unit="")
        self.chart_gpu.set_series_list([], empty_text="No readings yet")
        sec_gpu.box.append(gpu_leg)
        sec_gpu.box.append(self.chart_gpu)
        charts_grid.append(sec_gpu.box)
        self.root.append(charts_grid)

        sec_mem = make_section("Memory and swap", spacing=10)
        mem_leg = WrapRow(12)
        self.leg_mem_u = LegendItem("RAM", "series_memory")
        self.leg_swap_u = LegendItem("Swap", "series_memory", dashed=True)
        mem_leg.append(self.leg_mem_u)
        mem_leg.append(self.leg_swap_u)
        sec_mem.header.append(mem_leg)
        self.chart_mem = MultiSeriesChart(height=140, unit="%")
        self.chart_mem.set_series_list([], empty_text="No readings yet")
        sec_mem.box.append(self.chart_mem)
        self.root.append(sec_mem.box)

        # Core temperatures
        sec_cores = make_section("Core temperatures", count="", spacing=10)
        self.cores_sec_box = sec_cores.box
        self.cores_sec_box.set_tooltip_text("/sys/class/hwmon/*/temp*_input")
        assert sec_cores.count is not None
        self.cores_pill = sec_cores.count
        self.cores_pill.set_visible(False)
        self.cores_kind_hint = Gtk.Label(label="P = performance core, E = efficiency core")
        self.cores_kind_hint.add_css_class("lsg-muted")
        self.cores_kind_hint.set_xalign(0.0)
        self.cores_kind_hint.set_wrap(True)
        self.cores_kind_hint.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.cores_kind_hint.set_visible(False)
        sec_cores.header.append(self.cores_kind_hint)
        self.cores_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        sec_cores.box.append(self.cores_box)
        self.root.append(sec_cores.box)

        self._cores_sig: Any = None
        self._core_group_boxes: dict[str, Gtk.Box] = {}
        self._core_widgets: dict[tuple[Any, str], tuple[Gtk.Box, Gtk.Label, Gtk.ProgressBar]] = {}

        # Processor load and speed
        sec_cpus = make_section("Processor load and speed", count="", spacing=10)
        self.cpus_sec_box = sec_cpus.box
        self.cpus_sec_box.set_tooltip_text("/proc/stat + /sys/devices/system/cpu/cpu*/cpufreq/scaling_cur_freq")
        assert sec_cpus.count is not None
        self.cpus_pill = sec_cpus.count
        self.cpus_pill.set_visible(False)
        self.cpus_kind_hint = Gtk.Label(label="P = performance core, E = efficiency core")
        self.cpus_kind_hint.add_css_class("lsg-muted")
        self.cpus_kind_hint.set_xalign(0.0)
        self.cpus_kind_hint.set_wrap(True)
        self.cpus_kind_hint.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.cpus_kind_hint.set_visible(False)
        sec_cpus.header.append(self.cpus_kind_hint)
        self.cpus_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        sec_cpus.box.append(self.cpus_box)
        self.root.append(sec_cpus.box)

        self._cpus_sig: Any = None
        self._cpu_widgets: dict[int, tuple[Gtk.Box, Gtk.Label, Gtk.ProgressBar, Gtk.Label]] = {}

        # Time spent idle
        sec_idle = make_section("Time spent idle", spacing=10)
        self.idle_sec_box = sec_idle.box
        self.idle_sec_box.set_tooltip_text("/sys/devices/system/cpu/cpu*/cpuidle/state*/time")
        self.cstate_summary_lbl = Gtk.Label(label="")
        self.cstate_summary_lbl.add_css_class("lsg-num")
        self.cstate_summary_lbl.add_css_class("lsg-muted")
        self.cstate_summary_lbl.set_visible(False)
        sec_idle.header.append(self.cstate_summary_lbl)

        self.cstate_bar = _CStateResidencyBar()
        self.cstate_bar.set_tooltip_text("/sys/devices/system/cpu/cpu*/cpuidle/state*/time")
        self.cstate_bar.set_visible(False)

        self.cstate_leg_row = WrapRow(12)
        self.leg_c0 = LegendItem("Active (C0)", "idle_0", square=True)
        self.leg_c1 = LegendItem("Light idle (C1)", "idle_1", square=True)
        self.leg_c6 = LegendItem("Deep idle (C6)", "idle_2", square=True)
        self.leg_c8 = LegendItem("Deepest idle (C8\u2013C10)", "idle_3", square=True)
        for leg in (self.leg_c0, self.leg_c1, self.leg_c6, self.leg_c8):
            self.cstate_leg_row.append(leg)
        self.cstate_leg_row.set_visible(False)

        self.cstate_empty_lbl = Gtk.Label(label="Waiting for the first detailed readings")
        self.cstate_empty_lbl.add_css_class("lsg-muted")
        self.cstate_empty_lbl.set_xalign(0.0)
        self.cstate_empty_lbl.set_wrap(True)
        self.cstate_empty_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)

        sec_idle.box.append(self.cstate_bar)
        sec_idle.box.append(self.cstate_leg_row)
        sec_idle.box.append(self.cstate_empty_lbl)
        self.root.append(sec_idle.box)

        # Bottom 2-column grid: Sensors & Filesystems
        bottom = Columns((2, 1), 21, spacing=20)

        sensor_sec = make_section("Live hardware sensors", spacing=10)
        sensor_list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.sensor_rows: dict[str, TelemetryRow] = {}
        sensor_specs = [
            ("CPU load", "cpu.util_pct"),
            ("CPU temperature", "cpu.temp_c"),
            ("CPU package temperature", "cpu.package_temp_c"),
            ("CPU fan speed", "fan.cpu_rpm"),
            ("GPU fan speed", "fan.gpu_rpm"),
            ("GPU temperature", "gpu.temp_c"),
            ("GPU load", "gpu.util_pct"),
            ("GPU VRAM used", "gpu.vram_used_mib"),
            ("GPU power draw", "gpu.power_w"),
            ("GPU power limit", "gpu.power_limit_w"),
            ("Memory used", "memory.used_gib"),
            ("Swap used", "swap.used_pct"),
            ("NVMe temperature", "nvme.temp_c"),
            ("1-minute load average", "system.load_1m"),
            ("System uptime", "system.uptime_sec"),
        ]
        for idx, (lbl, key) in enumerate(sensor_specs):
            row = TelemetryRow(lbl)
            if idx < len(sensor_specs) - 1:
                row.add_css_class("lsg-row-sep")
            self.sensor_rows[key] = row
            sensor_list.append(row)
        sensor_sec.box.append(sensor_list)
        bottom.append(sensor_sec.box)

        fs_sec = make_section("Filesystem capacity", spacing=10)
        self.fs_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        fs_sec.box.append(self.fs_box)
        self._fs_sig: Any = None
        self._fs_widgets: dict[str, tuple[Gtk.Label, Gtk.Label, Gtk.Label, Gtk.ProgressBar, Gtk.Label]] = {}
        bottom.append(fs_sec.box)

        self.root.append(bottom)

    def cancel_animations(self) -> None:
        for ch in (self.chart_cpu, self.chart_gpu, self.chart_mem):
            ch.cancel_animation()
        for _, _, _, bar, _ in self._fs_widgets.values():
            if hasattr(bar, "cancel_animation"):
                bar.cancel_animation()
        for _, _, bar in self._core_widgets.values():
            if hasattr(bar, "cancel_animation"):
                bar.cancel_animation()
        for _, _, bar, _ in self._cpu_widgets.values():
            if hasattr(bar, "cancel_animation"):
                bar.cancel_animation()

    def update(self, data: dict[str, Any], cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        readings = data["readings"]
        deep = data.get("deep")
        series = data.get("series", {})
        daemon_up = bool(data.get("daemon_up", False))

        self.leg_cpu_t.set_value(_format_sensor_reading(readings, "cpu.temp_c")[0])
        self.leg_cpu_u.set_value(_format_sensor_reading(readings, "cpu.util_pct")[0])
        self.chart_cpu.set_series_list(
            [
                ChartSeries("CPU temp (°C)", _series_values(series, "cpu.temp_c"), "series_cpu", unit="°C", fill=True),
                ChartSeries("CPU load (%)", _series_values(series, "cpu.util_pct"), "series_cpu", unit="%", fill=False, dashed=True),
            ],
            empty_text="No readings yet",
        )

        gpu_txt, gpu_st = _format_sensor_reading(readings, "gpu.temp_c")
        self.leg_gpu_t.set_value(gpu_txt)
        self.leg_gpu_v.set_value(_format_sensor_reading(readings, "gpu.vram_pct")[0])
        self.leg_gpu_u.set_value(_format_sensor_reading(readings, "gpu.util_pct")[0])
        if gpu_st == "SUSPENDED":
            self.chart_gpu.set_series_list([], empty_text="GPU is asleep")
        else:
            self.chart_gpu.set_series_list(
                [
                    ChartSeries("GPU temp (°C)", _series_values(series, "gpu.temp_c"), "series_gpu", unit="°C", fill=True),
                    ChartSeries("GPU load (%)", _series_values(series, "gpu.util_pct"), "series_gpu", unit="%", fill=False, dashed=True),
                    ChartSeries("GPU VRAM (%)", _series_values(series, "gpu.vram_pct"), "series_memory", unit="%", fill=False),
                ],
                empty_text="No readings yet",
            )

        self.leg_mem_u.set_value(_format_sensor_reading(readings, "memory.used_pct")[0])
        self.leg_swap_u.set_value(_format_sensor_reading(readings, "swap.used_pct")[0])
        self.chart_mem.set_series_list(
            [
                ChartSeries("RAM (%)", _series_values(series, "memory.used_pct"), "series_memory", unit="%", fill=True),
                ChartSeries("Swap (%)", _series_values(series, "swap.used_pct"), "series_memory", unit="%", fill=False, dashed=True),
            ],
            empty_text="No readings yet",
        )

        self._update_silicon_matrix(deep, cfg, daemon_up=daemon_up)

        cpu_t = cfg["thresholds"]["cpu"]
        gpu_t = cfg["thresholds"]["gpu"]
        mem_t = cfg["thresholds"]["memory"]

        for key, row in self.sensor_rows.items():
            if key in ("fan.cpu_rpm", "fan.gpu_rpm"):
                rpm = _extract_fan_rpm(readings, deep, "cpu" if key == "fan.cpu_rpm" else "gpu")
                if rpm is not None:
                    row.update(f"{rpm} RPM", "OK")
                elif (readings.get(key) or {}).get("status") == "SUSPENDED":
                    row.update("Asleep", "SUSPENDED")
                else:
                    row.update("—", "UNAVAILABLE")
            elif key == "system.uptime_sec":
                r = readings.get(key)
                if r and r.get("status") == "OK":
                    row.update(format_uptime(r.get("value")), "OK")
                elif r and r.get("status") == "SUSPENDED":
                    row.update("Asleep", "SUSPENDED")
                else:
                    row.update("—", "UNAVAILABLE")
            else:
                src_key = "cpu.temp_c" if (key == "cpu.package_temp_c" and key not in readings) else key
                val, raw_st = _format_sensor_reading(readings, src_key)
                if src_key in ("cpu.temp_c", "cpu.package_temp_c"):
                    st = metric_status(reading_num(readings, src_key), raw_st, cpu_t["warn_temp_c"], cpu_t["crit_temp_c"])
                elif src_key == "gpu.temp_c":
                    st = metric_status(reading_num(readings, src_key), raw_st, gpu_t["warn_temp_c"], gpu_t["crit_temp_c"])
                elif src_key == "gpu.vram_used_mib":
                    vram_pct = _sensor_threshold_pct(readings, "gpu.vram_pct", "gpu.vram_used_mib", "gpu.vram_total_mib")
                    st = metric_status(vram_pct, raw_st, gpu_t["warn_vram_pct"], gpu_t["crit_vram_pct"])
                elif src_key == "memory.used_gib":
                    mem_pct = _sensor_threshold_pct(readings, "memory.used_pct", "memory.used_gib", "memory.total_gib")
                    st = metric_status(mem_pct, raw_st, mem_t["warn_used_pct"], mem_t["crit_used_pct"])
                else:
                    st = raw_st
                row.update(val, st)

        # In-place / diffed filesystem rows
        fs_keys = sorted(k for k, r in readings.items() if k.startswith("fs.") and isinstance(r.get("value"), dict))
        if not fs_keys:
            empty_sig = ("empty",)
            if self._fs_sig != empty_sig:
                clear_box(self.fs_box)
                self._fs_widgets.clear()
                lbl = Gtk.Label(label="No disks reported yet")
                lbl.add_css_class("lsg-muted")
                lbl.set_xalign(0.0)
                lbl.set_wrap(True)
                lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
                self.fs_box.append(lbl)
                self._fs_sig = empty_sig
            return

        fs_sig = tuple(fs_keys)
        if fs_sig != self._fs_sig:
            clear_box(self.fs_box)
            self._fs_widgets.clear()
            for idx, k in enumerate(fs_keys):
                block = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
                if idx < len(fs_keys) - 1:
                    block.add_css_class("lsg-row-sep")
                top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                name_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                name_box.set_hexpand(True)
                mp_lbl = Gtk.Label(label=k)
                mp_lbl.add_css_class("lsg-mono")
                mp_lbl.set_xalign(0.0)
                mp_lbl.set_valign(Gtk.Align.CENTER)
                mp_lbl.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
                type_lbl = Gtk.Label(label="")
                type_lbl.add_css_class("lsg-muted")
                type_lbl.set_xalign(0.0)
                type_lbl.set_valign(Gtk.Align.CENTER)
                type_lbl.set_visible(False)
                name_box.append(mp_lbl)
                name_box.append(type_lbl)

                mode_pill = make_status_pill("", "OK")
                top.append(name_box)
                top.append(mode_pill)

                bar = make_progress_bar("OK")
                sub = Gtk.Label(label="—")
                sub.add_css_class("lsg-num")
                sub.add_css_class("lsg-muted")
                sub.set_xalign(0.0)
                sub.set_wrap(True)
                sub.set_wrap_mode(Pango.WrapMode.WORD_CHAR)

                block.append(top)
                block.append(bar)
                block.append(sub)
                self.fs_box.append(block)
                self._fs_widgets[k] = (mp_lbl, type_lbl, mode_pill, bar, sub)
            self._fs_sig = fs_sig

        warn_fs = cfg["thresholds"]["filesystem"]["warn_used_pct"]
        crit_fs = cfg["thresholds"]["filesystem"]["crit_used_pct"]
        for k in fs_keys:
            reading = readings[k]
            v = reading["value"]
            mp_lbl, type_lbl, mode_pill, bar, sub = self._fs_widgets[k]
            mp = str(v.get("mountpoint") or k)
            fstype = str(v.get("fstype") or "").strip()
            mp_lbl.set_text(mp)
            mp_lbl.set_tooltip_text(mp)
            if fstype and fstype != "?":
                type_lbl.set_text(fstype)
                type_lbl.set_visible(True)
            else:
                type_lbl.set_visible(False)

            mounted = bool(v.get("mounted", False))
            if not mounted:
                update_status_pill(mode_pill, "", "UNAVAILABLE")
                bar.set_visible(False)
                update_progress_bar(bar, 0.0, "OK")
                sub.remove_css_class("lsg-status-warn")
                sub.remove_css_class("lsg-status-crit")
                sub.add_css_class("lsg-muted")
                if reading.get("status") == "ERROR":
                    sub.set_text(str(reading.get("reason") or "Error reading disk usage"))
                else:
                    sub.set_text("Not mounted")
            else:
                mode = str(v.get("mode", "rw"))
                if mode == "ro":
                    update_status_pill(mode_pill, "Read-only", "CRIT")
                else:
                    update_status_pill(mode_pill, "", "OK")
                raw_used = v.get("used_pct")
                sub.remove_css_class("lsg-status-warn")
                sub.remove_css_class("lsg-status-crit")
                if not isinstance(raw_used, (int, float)):
                    bar.set_visible(False)
                    update_progress_bar(bar, 0.0, "OK")
                    sub.add_css_class("lsg-muted")
                    sub.set_text("Usage unavailable")
                    continue
                used_pct = float(raw_used)
                free_raw = v.get("free_gib")
                bar_st = metric_status(used_pct, "OK", warn_fs, crit_fs)
                bar.set_visible(True)
                update_progress_bar(bar, used_pct / 100.0, bar_st)
                sub_text = (
                    f"{used_pct:.1f}% used, {free_raw} GiB free"
                    if isinstance(free_raw, (int, float))
                    else f"{used_pct:.1f}% used"
                )
                sub.set_text(sub_text)
                if bar_st == "CRIT":
                    sub.remove_css_class("lsg-muted")
                    sub.add_css_class("lsg-status-crit")
                elif bar_st == "WARN":
                    sub.remove_css_class("lsg-muted")
                    sub.add_css_class("lsg-status-warn")
                else:
                    sub.add_css_class("lsg-muted")

    def _update_silicon_matrix(
        self,
        deep: dict[str, Any] | None,
        cfg: dict[str, Any],
        daemon_up: bool = True,
    ) -> None:
        cores = (deep.get("cores") or []) if isinstance(deep, dict) else []
        cpus = (deep.get("cpus") or []) if isinstance(deep, dict) else []
        deep_missing = not isinstance(deep, dict)
        has_core_pe = any(str(c.get("kind", "")).upper() in ("P", "E") for c in cores)
        has_cpu_pe = any(str(c.get("kind", "")).upper() in ("P", "E") for c in cpus)
        self.cores_kind_hint.set_visible(has_core_pe)
        self.cpus_kind_hint.set_visible(has_cpu_pe and not has_core_pe)
        self._update_core_thermals(cores, deep_missing, cfg, daemon_up=daemon_up)
        self._update_logical_cpus(cpus, deep_missing, daemon_up=daemon_up)
        self._update_cstates(cpus, deep_missing, daemon_up=daemon_up)

    def _update_core_thermals(
        self,
        cores: list[dict[str, Any]],
        deep_missing: bool,
        cfg: dict[str, Any],
        daemon_up: bool = True,
    ) -> None:
        if not cores:
            empty_sig = ("empty", daemon_up, deep_missing)
            if self._cores_sig != empty_sig:
                clear_box(self.cores_box)
                self._core_widgets.clear()
                self._core_group_boxes.clear()
                if not daemon_up:
                    msg = "No core temperatures yet"
                elif deep_missing:
                    msg = "Waiting for the first detailed readings"
                else:
                    msg = "This machine reports no per-core temperatures"
                lbl = Gtk.Label(label=msg)
                lbl.add_css_class("lsg-muted")
                lbl.set_xalign(0.0)
                lbl.set_wrap(True)
                lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
                self.cores_box.append(lbl)
                self._cores_sig = empty_sig
            if daemon_up and not deep_missing:
                self.cores_pill.set_text("0 cores")
                self.cores_pill.set_visible(True)
            else:
                self.cores_pill.set_text("")
                self.cores_pill.set_visible(False)
            self.cores_sec_box.set_tooltip_text("/sys/class/hwmon/*/temp*_input")
            return

        sig = tuple((c.get("core_id"), str(c.get("kind", "unknown")), str(c.get("label", ""))) for c in cores)
        if sig != self._cores_sig:
            clear_box(self.cores_box)
            self._core_widgets.clear()
            self._core_group_boxes.clear()
            for group_name, group_cores in _group_cores_by_kind(cores):
                grp_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
                group_title = _CORE_GROUP_TITLES.get(group_name, group_name)
                grp_lbl = Gtk.Label(label=f"{group_title} ({len(group_cores)})")
                grp_lbl.add_css_class("lsg-card-title")
                grp_lbl.set_xalign(0.0)
                grp_lbl.set_wrap(True)
                grp_box.append(grp_lbl)
                grid = Columns((4, 2, 1), 11, spacing=18)
                for idx, core in enumerate(group_cores):
                    kind = str(core.get("kind", "unknown")).upper()
                    lbl_text = str(core.get("label") or f"Core {core.get('core_id', idx)}")
                    tile = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)

                    top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                    name_lbl = Gtk.Label(label=lbl_text)
                    name_lbl.add_css_class("lsg-num")
                    name_lbl.set_xalign(0.0)
                    name_lbl.set_ellipsize(Pango.EllipsizeMode.END)
                    top.append(name_lbl)

                    if kind in ("P", "E"):
                        k_lbl = Gtk.Label(label=kind)
                        k_lbl.add_css_class("lsg-muted")
                        top.append(k_lbl)

                    temp_lbl = Gtk.Label()
                    temp_lbl.add_css_class("lsg-num")
                    temp_lbl.set_valign(Gtk.Align.CENTER)
                    temp_lbl.set_xalign(1.0)
                    temp_lbl.set_hexpand(True)
                    set_reading(temp_lbl, "—", "UNAVAILABLE")
                    top.append(temp_lbl)
                    bar = make_progress_bar("OK")

                    tile.append(top)
                    tile.append(bar)
                    grid.append(tile)
                    self._core_widgets[(core.get("core_id"), lbl_text)] = (tile, temp_lbl, bar)
                grp_box.append(grid)
                self._core_group_boxes[group_name] = grp_box
                self.cores_box.append(grp_box)
            self._cores_sig = sig

        warn_c = cfg["thresholds"]["cpu"]["warn_temp_c"]
        crit_c = cfg["thresholds"]["cpu"]["crit_temp_c"]
        for core in cores:
            lbl_text = str(core.get("label") or f"Core {core.get('core_id', '')}")
            tile, temp_lbl, bar = self._core_widgets[(core.get("core_id"), lbl_text)]
            temp_c = core.get("temp_c")
            alarm = bool(core.get("crit_alarm", False))
            num = float(temp_c) if isinstance(temp_c, (int, float)) else None
            st = "CRIT" if alarm else metric_status(num, "OK" if num is not None else "UNAVAILABLE", warn_c, crit_c)

            set_reading(temp_lbl, f"{num:.1f}°C" if num is not None else "—", st)
            frac = max(0.0, min(1.0, (num - 20.0) / max(30.0, float(crit_c) - 10.0))) if num is not None else 0.0
            update_progress_bar(bar, frac, st)
            tile.set_tooltip_text(str(core.get("source") or "/sys/class/hwmon/.../temp*_input"))

        self.cores_pill.set_text("1 core" if len(cores) == 1 else f"{len(cores)} cores")
        self.cores_pill.set_visible(True)
        first_src = cores[0].get("source")
        if isinstance(first_src, str) and first_src:
            self.cores_sec_box.set_tooltip_text(f"{Path(first_src).parent}/temp*_input")

    def _update_logical_cpus(
        self,
        cpus: list[dict[str, Any]],
        deep_missing: bool,
        daemon_up: bool = True,
    ) -> None:
        if not cpus:
            empty_sig = ("empty", daemon_up, deep_missing)
            if self._cpus_sig != empty_sig:
                clear_box(self.cpus_box)
                self._cpu_widgets.clear()
                if not daemon_up:
                    msg = "No CPU readings yet"
                elif deep_missing:
                    msg = "Waiting for the first detailed readings"
                else:
                    msg = "This machine reports no logical CPU readings"
                lbl = Gtk.Label(label=msg)
                lbl.add_css_class("lsg-muted")
                lbl.set_xalign(0.0)
                lbl.set_wrap(True)
                lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
                self.cpus_box.append(lbl)
                self._cpus_sig = empty_sig
            if daemon_up and not deep_missing:
                self.cpus_pill.set_text("0 logical CPUs")
                self.cpus_pill.set_visible(True)
            else:
                self.cpus_pill.set_text("")
                self.cpus_pill.set_visible(False)
            return

        sig = tuple((int(c["cpu_id"]), str(c.get("kind", "unknown"))) for c in cpus)
        if sig != self._cpus_sig:
            clear_box(self.cpus_box)
            self._cpu_widgets.clear()
            grid = Columns((4, 2, 1), 11, spacing=18)
            for cpu in cpus:
                cpu_id = int(cpu["cpu_id"])
                kind = str(cpu.get("kind", "unknown")).upper()
                cell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
                cell.set_tooltip_text(
                    f"/proc/stat (cpu{cpu_id}) + /sys/devices/system/cpu/cpu{cpu_id}/cpufreq/scaling_cur_freq"
                )

                top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                id_lbl = Gtk.Label(label=f"cpu{cpu_id}")
                id_lbl.add_css_class("lsg-num")
                id_lbl.set_xalign(0.0)
                top.append(id_lbl)

                if kind in ("P", "E"):
                    k_lbl = Gtk.Label(label=kind)
                    k_lbl.add_css_class("lsg-muted")
                    top.append(k_lbl)

                freq_lbl = Gtk.Label()
                freq_lbl.add_css_class("lsg-num")
                freq_lbl.set_xalign(1.0)
                freq_lbl.set_hexpand(True)
                set_reading(freq_lbl, "—", "UNAVAILABLE")
                top.append(freq_lbl)

                bot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                bar = make_progress_bar("OK")
                pct_lbl = Gtk.Label()
                pct_lbl.add_css_class("lsg-num")
                pct_lbl.set_width_chars(4)
                pct_lbl.set_xalign(1.0)
                set_reading(pct_lbl, "—", "UNAVAILABLE")
                bot.append(bar)
                bot.append(pct_lbl)

                cell.append(top)
                cell.append(bot)
                grid.append(cell)
                self._cpu_widgets[cpu_id] = (cell, freq_lbl, bar, pct_lbl)
            self.cpus_box.append(grid)
            self._cpus_sig = sig

        self.cpus_pill.set_text("1 logical CPU" if len(cpus) == 1 else f"{len(cpus)} logical CPUs")
        self.cpus_pill.set_visible(True)
        for cpu in cpus:
            cpu_id = int(cpu["cpu_id"])
            _, freq_lbl, bar, pct_lbl = self._cpu_widgets[cpu_id]
            freq = cpu.get("freq_mhz")
            if isinstance(freq, (int, float)):
                set_reading(freq_lbl, f"{int(round(freq))} MHz", "OK")
            else:
                set_reading(freq_lbl, "—", "UNAVAILABLE")
            util = cpu.get("util_pct")
            if isinstance(util, (int, float)):
                u = float(util)
                update_progress_bar(bar, u / 100.0, "OK")
                set_reading(pct_lbl, f"{u:.0f}%", "OK")
            else:
                update_progress_bar(bar, 0.0, "UNAVAILABLE")
                set_reading(pct_lbl, "—", "UNAVAILABLE")

    def _update_cstates(
        self,
        cpus: list[dict[str, Any]],
        deep_missing: bool,
        daemon_up: bool = True,
    ) -> None:
        agg = _aggregate_cstate_residency(cpus)
        if agg is None:
            self.cstate_bar.set_buckets(None)
            self.cstate_bar.set_visible(False)
            self.cstate_leg_row.set_visible(False)
            self.cstate_summary_lbl.set_text("")
            self.cstate_summary_lbl.set_visible(False)
            self.cstate_summary_lbl.set_tooltip_text(None)
            self.cstate_bar.set_tooltip_text("/sys/devices/system/cpu/cpu*/cpuidle/state*/time")
            for leg in (self.leg_c0, self.leg_c1, self.leg_c6, self.leg_c8):
                leg.set_value("—")
            if not daemon_up:
                self.cstate_empty_lbl.set_text("No idle-state readings yet")
            elif deep_missing or cpus:
                self.cstate_empty_lbl.set_text("Waiting for the first detailed readings")
            else:
                self.cstate_empty_lbl.set_text("This machine reports no idle-state readings")
            self.cstate_empty_lbl.set_visible(True)
            return

        self.cstate_empty_lbl.set_visible(False)
        self.cstate_bar.set_visible(True)
        self.cstate_leg_row.set_visible(True)
        self.cstate_summary_lbl.set_visible(True)

        buckets, raw_avg = agg
        self.cstate_bar.set_buckets(buckets)
        c0 = buckets["C0 Active"]
        idle = max(0.0, 100.0 - c0)
        self.cstate_summary_lbl.set_text(f"{c0:.1f}% active, {idle:.1f}% idle")
        self.leg_c0.set_value(f"{buckets['C0 Active']:.1f}%")
        self.leg_c1.set_value(f"{buckets['C1']:.1f}%")
        self.leg_c6.set_value(f"{buckets['C6']:.1f}%")
        self.leg_c8.set_value(f"{buckets['C8/C10']:.1f}%")
        raw_str = ", ".join(f"{k} {v:.1f}%" for k, v in raw_avg.items())
        self.cstate_summary_lbl.set_tooltip_text(f"Kernel states: {raw_str}")
        self.cstate_bar.set_tooltip_text(f"Kernel states: {raw_str}\n/sys/devices/system/cpu/cpu*/cpuidle/state*/time")


_SYSRQ_FLAG_WORDS = {
    "keyboard(r)": "take the keyboard back (R)",
    "keyboard": "take the keyboard back (R)",
    "sync(s)": "save disks (S)",
    "sync": "save disks (S)",
    "remount-ro(u)": "make disks read-only (U)",
    "remount-ro": "make disks read-only (U)",
    "signal(e/i)": "ask or force programs to quit (E, I)",
    "signal": "ask or force programs to quit (E, I)",
    "reboot(b/o)": "restart or power off (B, O)",
    "reboot": "restart or power off (B, O)",
    "all-enabled": "all emergency keys",
    "disabled": "none (all disabled)",
}


def _format_sysrq_actions(sr: dict[str, Any]) -> str:
    val = sr.get("value")
    raw_flags = sr.get("flags")
    flags = [str(f).strip() for f in raw_flags if str(f).strip()] if isinstance(raw_flags, list) else []
    if not flags and isinstance(val, int) and not isinstance(val, bool):
        flags = decode_sysrq_mask(val)
    if not flags:
        if val is None:
            return "—"
        return "None of the emergency restart actions"
    words: list[str] = []
    for flag in flags:
        mapped = _SYSRQ_FLAG_WORDS.get(flag.lower()) or flag.replace("-", " ").replace("_", " ")
        if mapped not in words:
            words.append(mapped)
    joined = ", ".join(words)
    return f"{joined[0].upper()}{joined[1:]}" if joined else "—"


def _format_seconds(val: Any) -> str | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return f"{int(val)} s" if float(val).is_integer() else f"{float(val):.1f} s"
    return None


def _service_sort_key(item: tuple[str, str]) -> tuple[int, str, str]:
    name, state = item
    is_problem = state.strip().lower() in ("failed", "error")
    return (0 if is_problem else 1, name.lower(), name)


class ProtectionPage:
    """Emergency key, disk write safety, and monitored service status."""

    def __init__(self) -> None:
        self.root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)

        top_grid = Columns((2, 1), 22, spacing=20)

        # Emergency keys (SysRq)
        sec_sysrq = make_section("Emergency keys (SysRq)", spacing=10)
        self.sr_pill = make_status_pill("", "OK")
        sec_sysrq.header.append(self.sr_pill)

        self.sr_result_lbl = Gtk.Label(label="—")
        self.sr_result_lbl.set_xalign(0.0)
        self.sr_result_lbl.set_wrap(True)
        self.sr_result_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        sec_sysrq.box.append(self.sr_result_lbl)

        sr_rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.sr_val = TelemetryRow("Current value")
        self.sr_val.set_tooltip_text("/proc/sys/kernel/sysrq")
        self.sr_val.add_css_class("lsg-row-sep")
        self.sr_src = TelemetryRow("Set by", long=True)
        self.sr_src.set_tooltip_text("sysctl.d configuration providing kernel.sysrq")
        self.sr_src.add_css_class("lsg-row-sep")
        self.sr_actions = TelemetryRow("Allowed actions", long=True, mono=False)
        sr_rows.append(self.sr_val)
        sr_rows.append(self.sr_src)
        sr_rows.append(self.sr_actions)
        sec_sysrq.box.append(sr_rows)

        self.sr_fix_lbl = Gtk.Label(label="")
        self.sr_fix_lbl.add_css_class("lsg-muted")
        self.sr_fix_lbl.set_xalign(0.0)
        self.sr_fix_lbl.set_wrap(True)
        self.sr_fix_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.sr_fix_lbl.set_visible(False)
        sec_sysrq.box.append(self.sr_fix_lbl)

        top_grid.append(sec_sysrq.box)

        # Disk write safety
        sec_fs = make_section("Disk write safety", spacing=10)
        self.ntfs_pill = make_status_pill("", "OK")
        sec_fs.header.append(self.ntfs_pill)

        fs_rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.wb_exp = TelemetryRow("Unsaved data is written after")
        self.wb_exp.set_tooltip_text("/proc/sys/vm/dirty_expire_centisecs")
        self.wb_exp.add_css_class("lsg-row-sep")
        self.wb_fl = TelemetryRow("Checked every")
        self.wb_fl.set_tooltip_text("/proc/sys/vm/dirty_writeback_centisecs")
        self.wb_fl.add_css_class("lsg-row-sep")
        self.ntfs_disk = TelemetryRow("Shared disk", mono=True)
        self.ntfs_disk.set_tooltip_text("/proc/self/mountinfo")
        self.ntfs_disk.add_css_class("lsg-row-sep")
        self.ntfs_state = TelemetryRow("Shared disk state")
        self.ntfs_state.set_tooltip_text("Mount access mode and kernel NTFS dirty-volume check")

        fs_rows.append(self.wb_exp)
        fs_rows.append(self.wb_fl)
        fs_rows.append(self.ntfs_disk)
        fs_rows.append(self.ntfs_state)
        sec_fs.box.append(fs_rows)

        self.ntfs_warn_lbl = Gtk.Label(label="")
        self.ntfs_warn_lbl.set_xalign(0.0)
        self.ntfs_warn_lbl.set_wrap(True)
        self.ntfs_warn_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.ntfs_warn_lbl.set_visible(False)
        sec_fs.box.append(self.ntfs_warn_lbl)

        top_grid.append(sec_fs.box)
        self.root.append(top_grid)

        # Services
        sec_svc = make_section("Services", count="", spacing=10)
        assert sec_svc.count is not None
        self.svc_count = sec_svc.count
        self.svc_count.set_visible(False)
        self.svc_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        sec_svc.box.append(self.svc_box)
        self._svc_sig: Any = None
        self._svc_widgets: dict[str, tuple[Gtk.Box, Gtk.Label, Gtk.Box, Gtk.Label]] = {}
        self.root.append(sec_svc.box)

    def _update_sysrq(self, sr: dict[str, Any]) -> None:
        val = sr.get("value")
        target = sr.get("target", REISUB_MASK)
        if "target_met" in sr:
            target_met = bool(sr["target_met"])
        elif "reisub_ready" in sr:
            target_met = bool(sr["reisub_ready"])
        elif isinstance(val, int) and not isinstance(val, bool):
            target_met = val == 1 or (val & int(target)) == int(target) if int(target) not in (0, 1) else val == int(target)
        else:
            target_met = False

        reisub_ready = bool(sr.get("reisub_ready", False))
        if val is None:
            if "error" in sr:
                update_status_pill(self.sr_pill, "Unavailable", "WARN")
                self.sr_result_lbl.set_text("Emergency key status could not be read")
                self.sr_result_lbl.remove_css_class("lsg-muted")
                self.sr_val.update("—", "WARN")
                self.sr_val.set_tooltip_text(str(sr.get("error") or "/proc/sys/kernel/sysrq"))
            else:
                update_status_pill(self.sr_pill, "", "OK")
                self.sr_result_lbl.set_text("Emergency key status is not available yet")
                self.sr_result_lbl.add_css_class("lsg-muted")
                self.sr_val.update("—", "UNAVAILABLE")
                self.sr_val.set_tooltip_text("/proc/sys/kernel/sysrq")
            self.sr_src.update("—", "UNAVAILABLE")
            self.sr_actions.update("—", "UNAVAILABLE")
            self.sr_fix_lbl.set_visible(False)
            return

        raw_src = sr.get("persistent_source")
        src_text = str(raw_src).strip() if raw_src is not None else ""
        if not src_text or src_text.lower() == "kernel default":
            src_text = "Kernel default"

        if target_met:
            update_status_pill(self.sr_pill, "", "OK")
            if reisub_ready or val == 1 or (isinstance(val, int) and (val & REISUB_MASK) == REISUB_MASK):
                self.sr_result_lbl.set_text("Alt+PrtSc emergency keys are fully enabled")
            elif val == 0:
                self.sr_result_lbl.set_text(f"Alt+PrtSc emergency keys are disabled as configured (target {target})")
            else:
                self.sr_result_lbl.set_text(f"Alt+PrtSc emergency keys match the configured target ({target})")
            self.sr_result_lbl.remove_css_class("lsg-muted")
            self.sr_val.update(str(val), "OK")
            self.sr_val.set_tooltip_text(f"/proc/sys/kernel/sysrq (target {target})")
            self.sr_src.update(src_text, "OK")
            self.sr_actions.update(_format_sysrq_actions(sr), "OK")
            self.sr_fix_lbl.set_visible(False)
            return

        update_status_pill(self.sr_pill, "Target not met", "WARN")
        if val == 0:
            self.sr_result_lbl.set_text(f"Emergency keys are turned off: current value 0, wanted {target}")
        else:
            self.sr_result_lbl.set_text(f"Some emergency keys are turned off: current value {val}, wanted {target}")
        self.sr_result_lbl.remove_css_class("lsg-muted")
        self.sr_val.update(str(val), "WARN")
        self.sr_val.set_tooltip_text(f"/proc/sys/kernel/sysrq (wanted {target})")
        self.sr_src.update(src_text, "OK")
        self.sr_actions.update(_format_sysrq_actions(sr), "OK")
        self.sr_fix_lbl.set_text(
            f"LSG never changes kernel settings. Set kernel.sysrq = {target} in sysctl.d, "
            f"or change target_sysrq in {user_config_file()}."
        )
        self.sr_fix_lbl.set_visible(True)

    def _update_writeback_and_disk(self, wb: dict[str, Any], ntfs: dict[str, Any]) -> None:
        exp_txt = _format_seconds(wb.get("dirty_expire_sec"))
        if exp_txt is not None:
            self.wb_exp.update(exp_txt, "OK")
        else:
            self.wb_exp.update("—", "UNAVAILABLE")

        fl_txt = _format_seconds(wb.get("dirty_writeback_sec"))
        if fl_txt is not None:
            self.wb_fl.update(fl_txt, "OK")
        else:
            self.wb_fl.update("—", "UNAVAILABLE")

        if not ntfs:
            update_status_pill(self.ntfs_pill, "", "OK")
            self.ntfs_disk.update("—", "UNAVAILABLE")
            self.ntfs_state.update("—", "UNAVAILABLE")
            self.ntfs_warn_lbl.set_visible(False)
            return

        if not ntfs.get("mounted"):
            mp = str(ntfs.get("mountpoint") or "").strip()
            update_status_pill(self.ntfs_pill, "", "OK")
            self.ntfs_disk.update(mp or "—", "OK" if mp else "UNAVAILABLE")
            self.ntfs_state.update("Not mounted", "UNAVAILABLE")
            self.ntfs_warn_lbl.set_visible(False)
            return

        mp = str(ntfs.get("mountpoint") or "/mnt/shared")
        fstype = str(ntfs.get("fstype") or "").strip()
        disk_text = f"{mp} ({fstype})" if fstype and fstype != "?" else mp
        self.ntfs_disk.update(disk_text, "OK")

        mode = str(ntfs.get("mode") or "").strip()
        dirty = bool(ntfs.get("dirty_warning", False))
        if mode == "ro" and dirty:
            update_status_pill(self.ntfs_pill, "Read-only", "CRIT")
            self.ntfs_state.update("Read-only, dirty", "CRIT")
            set_reading(
                self.ntfs_warn_lbl,
                "The shared disk is mounted read-only and marked dirty, so programs cannot save files to it. "
                "Check the NTFS filesystem for errors before using it for writing.",
                "CRIT",
            )
            self.ntfs_warn_lbl.set_visible(True)
        elif mode == "ro":
            update_status_pill(self.ntfs_pill, "Read-only", "CRIT")
            self.ntfs_state.update("Read-only", "CRIT")
            set_reading(
                self.ntfs_warn_lbl,
                "The shared disk is mounted read-only, so programs cannot save files to it.",
                "CRIT",
            )
            self.ntfs_warn_lbl.set_visible(True)
        elif dirty:
            update_status_pill(self.ntfs_pill, "Dirty volume", "WARN")
            self.ntfs_state.update("Read-write, dirty" if mode == "rw" else "Dirty", "WARN")
            set_reading(
                self.ntfs_warn_lbl,
                "The kernel logged an NTFS dirty-volume warning, which usually means the disk was not unmounted cleanly. "
                "Check the filesystem for errors.",
                "WARN",
            )
            self.ntfs_warn_lbl.set_visible(True)
        elif mode == "rw":
            update_status_pill(self.ntfs_pill, "", "OK")
            self.ntfs_state.update("Read-write, clean", "OK")
            self.ntfs_warn_lbl.set_visible(False)
        elif mode in ("", "?", "unknown"):
            update_status_pill(self.ntfs_pill, "", "OK")
            self.ntfs_state.update("—", "UNAVAILABLE")
            self.ntfs_warn_lbl.set_visible(False)
        else:
            update_status_pill(self.ntfs_pill, "", "OK")
            self.ntfs_state.update(mode, "OK")
            self.ntfs_warn_lbl.set_visible(False)

    def _update_services(self, readings: dict[str, Any], daemon_up: bool) -> None:
        svc_reading = readings.get("services.summary")
        svcs = svc_reading.get("value") if isinstance(svc_reading, dict) and isinstance(svc_reading.get("value"), dict) else {}

        if not svcs:
            self.svc_count.set_text("")
            self.svc_count.set_visible(False)
            if isinstance(svc_reading, dict) and svc_reading.get("status") == "ERROR":
                reason = str(svc_reading.get("reason") or "").strip()
                msg = f"No services reported yet ({reason})." if reason else "No services reported yet. Could not query systemd."
            elif not daemon_up:
                msg = "No services reported yet"
            else:
                msg = "No services reported yet"
            empty_sig = ("empty", msg)
            if self._svc_sig != empty_sig:
                clear_box(self.svc_box)
                self._svc_widgets.clear()
                lbl = Gtk.Label(label=msg)
                lbl.add_css_class("lsg-muted")
                lbl.set_xalign(0.0)
                lbl.set_wrap(True)
                lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
                self.svc_box.append(lbl)
                self._svc_sig = empty_sig
            return

        ordered = sorted(((str(k), str(v)) for k, v in svcs.items()), key=_service_sort_key)
        sig = tuple(name for name, _ in ordered)
        if sig != self._svc_sig:
            clear_box(self.svc_box)
            self._svc_widgets.clear()
            grid = Columns((3, 2, 1), 18, spacing=16)
            for name, _ in ordered:
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
                row.add_css_class("lsg-row-sep")
                row.set_tooltip_text(name)

                name_lbl = Gtk.Label(label=name)
                name_lbl.set_xalign(0.0)
                name_lbl.set_hexpand(True)
                name_lbl.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
                name_lbl.set_tooltip_text(name)

                state_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                state_box.set_valign(Gtk.Align.CENTER)
                dot = make_dot("UNAVAILABLE")
                dot.set_visible(False)
                state_lbl = Gtk.Label(label="")
                state_lbl.set_xalign(1.0)
                state_box.append(dot)
                state_box.append(state_lbl)

                row.append(name_lbl)
                row.append(state_box)
                grid.append(row)
                self._svc_widgets[name] = (row, name_lbl, dot, state_lbl)
            self.svc_box.append(grid)
            self._svc_sig = sig

        self.svc_count.set_text("1 service" if len(ordered) == 1 else f"{len(ordered)} services")
        self.svc_count.set_visible(True)
        for name, raw_state in ordered:
            _, name_lbl, dot, state_lbl = self._svc_widgets[name]
            state_text = str(raw_state or "unknown").strip() or "unknown"
            low = state_text.lower()
            name_lbl.remove_css_class("lsg-muted")
            state_lbl.remove_css_class("lsg-muted")
            state_lbl.remove_css_class("lsg-status-crit")
            if low in ("failed", "error"):
                state_lbl.set_text(state_text)
                state_lbl.add_css_class("lsg-status-crit")
                update_dot(dot, "CRIT")
                dot.set_visible(True)
            elif low == "active":
                state_lbl.set_text(state_text)
                dot.set_visible(False)
            else:
                name_lbl.add_css_class("lsg-muted")
                state_lbl.set_text(state_text)
                state_lbl.add_css_class("lsg-muted")
                dot.set_visible(False)

    def update(self, data: dict[str, Any]) -> None:
        audit = data.get("audit") or {}
        readings = data.get("readings") or {}
        self._update_sysrq(audit.get("sysrq") or {})
        self._update_writeback_and_disk(audit.get("writeback") or {}, audit.get("ntfs_shared") or {})
        self._update_services(readings, daemon_up=data.get("daemon_up") is not False)


def _muted_note(text: str, tooltip: str | None = None) -> Gtk.Label:
    lbl = Gtk.Label(label=text)
    lbl.add_css_class("lsg-muted")
    lbl.set_xalign(0.0)
    lbl.set_wrap(True)
    lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    if tooltip:
        lbl.set_tooltip_text(tooltip)
    return lbl


def _set_section_count(label: Gtk.Label, text: str | None) -> None:
    if text:
        label.set_text(text)
        label.set_visible(True)
    else:
        label.set_text("")
        label.set_visible(False)


class WorkloadsPage:
    """Ollama LLM models, GPU programs, containers, and virtual machines."""

    _PROTECTED_TOOLTIP = (
        "Protected display server, desktop session, or system process — "
        "cannot be stopped or killed from here."
    )

    def __init__(
        self,
        run_action: Callable[[Callable[[], tuple[bool, str]], str], None],
        on_unload: Callable[[str], tuple[bool, str]],
        on_signal: Callable[[int, bool], tuple[bool, str]],
        on_open_settings: Callable[[], None] | None = None,
        confirm_kill: Callable[[int, str, Callable[[], None]], None] | None = None,
        on_inspect_pid: Callable[[int], None] | None = None,
        on_toast: Callable[[str], None] | None = None,
    ) -> None:
        self._run_action = run_action
        self._on_unload = on_unload
        self._on_signal = on_signal
        self._confirm_kill = confirm_kill or self._ask_before_kill
        self._on_inspect_pid = on_inspect_pid
        self._proc_names: dict[int, str] = {}
        self._active_actions: set[tuple[str, Any]] = set()
        self._action_buttons: dict[tuple[str, Any], list[tuple[Gtk.Button, str]]] = {}
        self._refusals: dict[str, str | None] = {}

        self.root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)
        self._gpu_menu = ProcessContextMenu(
            self.root,
            show_inspect=True,
            on_inspect=self._on_inspect_pid,
            on_toast=on_toast,
        )

        # Shown only while the config forbids some action on this page
        self.notice = make_card(elevated=True, spacing=6)
        notice_row = WrapRow(10)
        notice_txt = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        notice_txt.set_hexpand(True)
        self.notice_title = Gtk.Label(label="")
        self.notice_title.add_css_class("lsg-card-title")
        self.notice_why = Gtk.Label(label="")
        self.notice_why.add_css_class("lsg-muted")
        for lbl in (self.notice_title, self.notice_why):
            lbl.set_xalign(0.0)
            lbl.set_wrap(True)
            lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            lbl.set_max_width_chars(44)
            notice_txt.append(lbl)
        notice_row.append(notice_txt)
        if on_open_settings is not None:
            btn_settings = Gtk.Button(label="Open Settings")
            btn_settings.add_css_class("lsg-btn")
            btn_settings.set_valign(Gtk.Align.CENTER)
            btn_settings.connect("clicked", lambda *_: on_open_settings())
            notice_row.append(btn_settings)
        self.notice.append(notice_row)
        self.notice.set_visible(False)
        self.root.append(self.notice)

        sec_ollama = make_section("Loaded AI models (Ollama)", count="", spacing=10)
        assert sec_ollama.count is not None
        self.ollama_count = sec_ollama.count
        self.ollama_count.set_visible(False)
        self.ollama_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        sec_ollama.box.append(self.ollama_box)
        self.root.append(sec_ollama.box)

        sec_gpu = make_section("Programs using the GPU", count="", spacing=10)
        assert sec_gpu.count is not None
        self.gpu_count = sec_gpu.count
        self.gpu_count.set_visible(False)
        self.gpu_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        sec_gpu.box.append(self.gpu_box)
        self.root.append(sec_gpu.box)

        self.infra_grid = Columns((2, 1), 21, spacing=20)
        sec_docker = make_section("Containers", count="", spacing=10)
        assert sec_docker.count is not None
        self.docker_count = sec_docker.count
        self.docker_count.set_visible(False)
        self.docker_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        sec_docker.box.append(self.docker_box)

        sec_vm = make_section("Virtual machines", count="", spacing=10)
        assert sec_vm.count is not None
        self.vm_count = sec_vm.count
        self.vm_count.set_visible(False)
        self.vm_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        sec_vm.box.append(self.vm_box)

        self.infra_grid.append(sec_docker.box)
        self.infra_grid.append(sec_vm.box)
        self.root.append(self.infra_grid)

        self._last_sig: Any = None

    def cleanup_menus(self) -> None:
        self._gpu_menu.cleanup()

    def _ask_before_kill(self, pid: int, name: str, proceed: Callable[[], None]) -> None:
        dialog = Gtk.AlertDialog()
        dialog.set_message(f"Kill PID {pid}?")
        dialog.set_detail(f"{name if len(name) <= 80 else name[:79] + '…'}\n\nIt ends at once and unsaved work in it is lost. Stop lets it close by itself.")
        dialog.set_buttons(["Cancel", "Kill process"])
        dialog.set_cancel_button(0)
        dialog.set_default_button(0)

        def answered(dlg: Gtk.AlertDialog, result: Any) -> None:
            try:
                choice = dlg.choose_finish(result)
            except GLib.Error:
                return
            if choice == 1:
                proceed()

        parent = self.root.get_root()
        dialog.choose(parent if isinstance(parent, Gtk.Window) else None, None, answered)

    def _run_guarded_action(
        self,
        key: tuple[str, Any],
        action_fn: Callable[[], tuple[bool, str]],
        label: str,
    ) -> None:
        if key in self._active_actions:
            return
        self._active_actions.add(key)
        for btn, _ in self._action_buttons.get(key, ()):
            btn.set_sensitive(False)

        caller_tid = threading.get_ident()
        done_sync = False

        def wrapped() -> tuple[bool, str]:
            nonlocal done_sync
            try:
                return action_fn()
            finally:
                if threading.get_ident() == caller_tid:
                    done_sync = True
                else:
                    GLib.idle_add(self._finish_action, key)

        self._run_action(wrapped, label)
        if done_sync:
            self._finish_action(key)

    def _finish_action(self, key: tuple[str, Any]) -> bool:
        self._active_actions.discard(key)
        for btn, refusal_key in self._action_buttons.get(key, ()):
            if not self._refusals.get(refusal_key):
                btn.set_sensitive(True)
        return False

    def _kill(self, pid: int, name: str) -> None:
        def proceed() -> None:
            # The list keeps refreshing behind the dialog and the kernel can reuse a PID
            if self._proc_names.get(pid) != name:
                self._run_guarded_action(
                    ("signal", pid),
                    lambda: (False, f"PID {pid} already ended; nothing was killed"),
                    f"Checking PID {pid}...",
                )
                return
            self._run_guarded_action(
                ("signal", pid),
                lambda: self._on_signal(pid, True),
                f"Killing PID {pid}...",
            )

        self._confirm_kill(pid, name, proceed)

    def _show_refusals(self, refusals: dict[str, str | None]) -> None:
        signal_why, unload_why = refusals.get("signal"), refusals.get("unload")
        if signal_why:
            self.notice_title.set_text("Stop, Kill and Unload are turned off")
        elif unload_why:
            self.notice_title.set_text("Unload is turned off")
        self.notice_why.set_text(signal_why or unload_why or "")
        self.notice.set_visible(bool(signal_why or unload_why))

    @staticmethod
    def _apply_refusal(button: Gtk.Button, reason: str | None, *, busy: bool = False) -> None:
        button.set_valign(Gtk.Align.CENTER)
        button.set_sensitive((not reason) and (not busy))
        if reason:
            # Set here, not only in CSS, because a user's lsg.css replaces the bundled theme
            button.remove_css_class("lsg-btn-danger")
            button.add_css_class("lsg-btn")
            button.set_opacity(0.5)
        button.set_tooltip_text(reason)

    @staticmethod
    def _gpu_is_asleep(readings: dict[str, Any]) -> bool:
        return any(
            (readings.get(k) or {}).get("status") == "SUSPENDED"
            for k in ("gpu.processes", "gpu.temp_c", "gpu.util_pct", "gpu.vram_used_mib")
        )

    def _render_ollama(
        self,
        models: list[dict[str, Any]],
        total_vram: float,
        refusals: dict[str, str | None],
    ) -> None:
        for key in [k for k in self._action_buttons if k[0] == "unload"]:
            del self._action_buttons[key]
        clear_box(self.ollama_box)
        if not models:
            _set_section_count(self.ollama_count, None)
            self.ollama_box.append(_muted_note("No models are loaded"))
            return

        _set_section_count(self.ollama_count, "1 model" if len(models) == 1 else f"{len(models)} models")
        for idx, item in enumerate(models):
            row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            if idx < len(models) - 1:
                row.add_css_class("lsg-row-sep")
            top = WrapRow(10)
            mname = str(item["name"])
            name_lbl = Gtk.Label(label=mname)
            name_lbl.add_css_class("lsg-card-title")
            name_lbl.set_tooltip_text(mname)
            name_lbl.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
            name_lbl.set_max_width_chars(32)
            name_lbl.set_xalign(0.0)
            name_lbl.set_valign(Gtk.Align.CENTER)
            name_lbl.set_hexpand(True)

            vram_mib = float(item.get("vram_mib", 0) or 0)
            vram_lbl = Gtk.Label(label=f"{int(vram_mib)} MiB VRAM")
            vram_lbl.add_css_class("lsg-num")
            vram_lbl.set_valign(Gtk.Align.CENTER)

            key = ("unload", mname)
            btn = Gtk.Button(label="Unload")
            btn.add_css_class("lsg-btn-danger")
            btn.connect(
                "clicked",
                lambda _, mn=mname, k=key: self._run_guarded_action(k, lambda: self._on_unload(mn), f"Unloading {mn}..."),
            )
            self._action_buttons.setdefault(key, []).append((btn, "unload"))
            self._apply_refusal(btn, refusals.get("unload"), busy=(key in self._active_actions))

            top.append(name_lbl)
            top.append(vram_lbl)
            top.append(btn)

            bar = make_progress_bar("OK")
            update_progress_bar(bar, vram_mib / max(1.0, total_vram), "OK")
            row.append(top)
            row.append(bar)
            self.ollama_box.append(row)

    def _render_gpu_procs(
        self,
        procs: list[dict[str, Any]],
        readings: dict[str, Any],
        total_vram: float,
        refusals: dict[str, str | None],
        classify_fn: Callable[[int, str, str], dict[str, Any]],
        daemon_up: bool,
    ) -> None:
        for key in [k for k in self._action_buttons if k[0] == "signal"]:
            del self._action_buttons[key]
        clear_box(self.gpu_box)
        if not procs:
            _set_section_count(self.gpu_count, None)
            gpu_proc_r = readings.get("gpu.processes")
            if self._gpu_is_asleep(readings):
                self.gpu_box.append(_muted_note("The GPU is asleep"))
            elif isinstance(gpu_proc_r, dict) and gpu_proc_r.get("status") == "ERROR":
                reason = str(gpu_proc_r.get("reason") or "").strip()
                msg = f"Could not read GPU processes ({reason})" if reason else "Could not read GPU processes"
                self.gpu_box.append(_muted_note(msg, tooltip=reason or None))
            elif not daemon_up and gpu_proc_r is None:
                self.gpu_box.append(_muted_note("No GPU process readings yet"))
            else:
                self.gpu_box.append(_muted_note("Nothing is using the GPU"))
            return

        _set_section_count(self.gpu_count, "1 program" if len(procs) == 1 else f"{len(procs)} programs")
        for idx, p in enumerate(procs):
            meta = classify_fn(p["pid"], p["name"], p.get("type", "?"))
            row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            row.add_css_class("lsg-gpu-row")
            if idx < len(procs) - 1:
                row.add_css_class("lsg-row-sep")
            top = WrapRow(10)

            pname = str(p["name"])
            pid = int(p["pid"])
            cmdline = str(p.get("cmdline") or "").strip()
            row.set_focusable(True)
            row.update_property([Gtk.AccessibleProperty.LABEL], [f"GPU program {pname}, PID {pid}"])
            target = (pid, pname, cmdline)
            self._gpu_menu.attach(row, lambda t=target: t)
            name_lbl = Gtk.Label(label=pname)
            name_lbl.add_css_class("lsg-mono")
            name_lbl.set_tooltip_text(pname)
            name_lbl.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
            name_lbl.set_max_width_chars(32)
            name_lbl.set_xalign(0.0)
            name_lbl.set_valign(Gtk.Align.CENTER)
            name_lbl.set_hexpand(True)

            pid_lbl = Gtk.Label(label=f"PID {pid}")
            pid_lbl.add_css_class("lsg-num")
            pid_lbl.add_css_class("lsg-muted")
            pid_lbl.set_valign(Gtk.Align.CENTER)

            mib = float(p.get("mib", 0) or 0)
            mem_lbl = Gtk.Label(label=f"{int(mib)} MiB")
            mem_lbl.add_css_class("lsg-num")
            mem_lbl.set_valign(Gtk.Align.CENTER)

            tag_lbl = Gtk.Label(label=str(meta["tag"]))
            tag_lbl.add_css_class("lsg-muted")
            tag_lbl.set_valign(Gtk.Align.CENTER)

            top.append(name_lbl)
            top.append(pid_lbl)
            top.append(mem_lbl)
            top.append(tag_lbl)

            if meta["protected"]:
                prot = Gtk.Label(label="Protected")
                prot.add_css_class("lsg-muted")
                prot.set_valign(Gtk.Align.CENTER)
                prot.set_tooltip_text(self._PROTECTED_TOOLTIP)
                top.append(prot)
            else:
                sig_key = ("signal", pid)
                b_stop = Gtk.Button(label="Stop")
                b_stop.add_css_class("lsg-btn")
                b_stop.connect(
                    "clicked",
                    lambda _, pid=pid, k=sig_key: self._run_guarded_action(
                        k, lambda: self._on_signal(pid, False), f"Stopping PID {pid}..."
                    ),
                )
                b_kill = Gtk.Button(label="Kill")
                b_kill.add_css_class("lsg-btn-danger")
                b_kill.connect("clicked", lambda _, pid=pid, name=pname: self._kill(pid, name))
                busy = sig_key in self._active_actions
                for btn in (b_stop, b_kill):
                    self._action_buttons.setdefault(sig_key, []).append((btn, "signal"))
                    self._apply_refusal(btn, refusals.get("signal"), busy=busy)
                # One group, so a narrow row never splits Kill from Stop
                actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
                actions.append(b_stop)
                actions.append(b_kill)
                top.append(actions)

            bar = make_progress_bar("OK")
            update_progress_bar(bar, mib / max(1.0, total_vram), "OK")
            row.append(top)
            row.append(bar)
            self.gpu_box.append(row)

    def _render_containers(self, dk: dict[str, Any]) -> None:
        clear_box(self.docker_box)
        if not dk.get("available"):
            _set_section_count(self.docker_count, None)
            reason = str(dk.get("reason") or "").strip()
            self.docker_box.append(_muted_note("Docker is not running", tooltip=reason or None))
            return

        containers = dk.get("containers", [])
        if not containers:
            _set_section_count(self.docker_count, None)
            self.docker_box.append(_muted_note("No containers are running"))
            return

        _set_section_count(self.docker_count, f"{len(containers)} running")
        for idx, c in enumerate(containers):
            row = WrapRow(8)
            if idx < len(containers) - 1:
                row.add_css_class("lsg-row-sep")
            cname = str(c.get("name") or "")
            cimg = str(c.get("image") or "").strip()
            name_lbl = Gtk.Label(label=cname)
            name_lbl.set_xalign(0.0)
            name_lbl.set_valign(Gtk.Align.CENTER)
            name_lbl.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
            name_lbl.set_max_width_chars(28)
            name_lbl.set_tooltip_text(f"{cname} ({cimg})" if cimg else cname)
            if not cimg:
                name_lbl.set_hexpand(True)
            row.append(name_lbl)

            if cimg:
                img_lbl = Gtk.Label(label=cimg)
                img_lbl.add_css_class("lsg-muted")
                img_lbl.set_xalign(0.0)
                img_lbl.set_valign(Gtk.Align.CENTER)
                img_lbl.set_hexpand(True)
                img_lbl.set_ellipsize(Pango.EllipsizeMode.END)
                img_lbl.set_max_width_chars(28)
                img_lbl.set_tooltip_text(cimg)
                row.append(img_lbl)

            c_st_text = str(c.get("status") or "—")
            c_low = c_st_text.lower()
            c_st = "CRIT" if "dead" in c_low else ("WARN" if ("unhealthy" in c_low or "restarting" in c_low) else "OK")
            c_st_lbl = Gtk.Label()
            c_st_lbl.set_valign(Gtk.Align.CENTER)
            c_st_lbl.set_xalign(0.0)
            c_st_lbl.set_wrap(True)
            c_st_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            set_reading(c_st_lbl, c_st_text, c_st)
            row.append(c_st_lbl)
            self.docker_box.append(row)

    def _render_vms(self, vms: dict[str, Any]) -> None:
        clear_box(self.vm_box)
        if not vms.get("available"):
            _set_section_count(self.vm_count, None)
            self.vm_box.append(_muted_note("libvirt is not running"))
            return

        vm_list = vms.get("vms", [])
        if not vm_list:
            _set_section_count(self.vm_count, None)
            self.vm_box.append(_muted_note("No virtual machines are defined"))
            return

        _set_section_count(self.vm_count, f"{len(vm_list)} defined")
        for idx, vm in enumerate(vm_list):
            vl = Gtk.Label(label=str(vm))
            if idx < len(vm_list) - 1:
                vl.add_css_class("lsg-row-sep")
            vl.set_xalign(0.0)
            vl.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
            vl.set_tooltip_text(str(vm))
            self.vm_box.append(vl)

    def update(self, data: dict[str, Any], classify_fn: Callable[[int, str, str], dict[str, Any]]) -> None:
        workloads = data["workloads"]
        readings = data["readings"]
        daemon_up = data.get("daemon_up") is not False
        models = workloads.get("ollama_models", [])
        gpu_proc_r = readings.get("gpu.processes")
        procs = (gpu_proc_r or {}).get("value") or []
        dk = workloads.get("docker", {})
        vms = workloads.get("vms", {})
        total_vram = reading_num(readings, "gpu.vram_total_mib") or 6144.0
        refusals = data.get("action_refusals") or {}
        self._refusals = dict(refusals)
        self._proc_names = {int(p["pid"]): str(p["name"]) for p in procs}

        gpu_asleep = not procs and self._gpu_is_asleep(readings)
        gpu_proc_meta = (
            (gpu_proc_r.get("status"), gpu_proc_r.get("reason"))
            if isinstance(gpu_proc_r, dict)
            else None
        )
        sig = (
            tuple((m.get("name"), m.get("vram_mib")) for m in models),
            tuple((p.get("pid"), p.get("name"), p.get("type"), p.get("mib")) for p in procs),
            daemon_up,
            gpu_asleep,
            gpu_proc_meta,
            bool(dk.get("available")),
            dk.get("reason"),
            tuple((c.get("id"), c.get("name"), c.get("status"), c.get("image")) for c in dk.get("containers", [])),
            bool(vms.get("available")),
            tuple(vms.get("vms", [])),
            total_vram,
            refusals.get("signal"),
            refusals.get("unload"),
        )
        if sig == self._last_sig:
            return
        self._last_sig = sig
        self._show_refusals(refusals)
        self._render_ollama(models, total_vram, refusals)
        self._render_gpu_procs(procs, readings, total_vram, refusals, classify_fn, daemon_up)
        self._render_containers(dk)
        self._render_vms(vms)


def _format_previous_services(svcs: dict[str, Any]) -> str:
    def _rank(item: tuple[str, Any]) -> tuple[int, str, str]:
        name, raw = item
        low = str(raw or "").strip().lower()
        rank = 0 if low in ("failed", "error") else (1 if low == "active" else 2)
        return (rank, name.lower(), name)

    items = sorted(((str(k), v) for k, v in svcs.items()), key=_rank)
    return ", ".join(f"{name} ({str(state or 'unknown').strip() or 'unknown'})" for name, state in items)


class RecoveryPage:
    """Last shutdown status, boot session IDs, and emergency restart key reference."""

    _RESTART_KEYS = (
        ("R", "Take the keyboard back"),
        ("E", "Ask programs to quit"),
        ("I", "Force programs to quit"),
        ("S", "Save disks"),
        ("U", "Make disks read-only"),
        ("B", "Restart"),
    )

    def __init__(self, on_inspect_boot: Callable[[str], None] | None = None) -> None:
        self._on_inspect_boot = on_inspect_boot
        self._current_boot_id: str | None = None
        self._previous_boot_id: str | None = None

        self.root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)

        sec_shutdown = make_section("Last shutdown", spacing=10)
        self.rec_pill = make_status_pill("", "OK")
        sec_shutdown.header.append(self.rec_pill)

        self.shutdown_lbl = Gtk.Label(label="The last session ended normally")
        self.shutdown_lbl.set_xalign(0.0)
        self.shutdown_lbl.set_wrap(True)
        self.shutdown_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        sec_shutdown.box.append(self.shutdown_lbl)

        rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.boot_row = TelemetryRow("This session's boot ID", long=True)
        self.boot_row.val_lbl.set_selectable(True)

        self.prev_boot_row = TelemetryRow("Previous boot ID", long=True)
        self.prev_boot_row.val_lbl.set_selectable(True)
        self.prev_boot_row.set_visible(False)

        self.prev_svcs_row = TelemetryRow("Services before the crash", long=True, mono=False)
        self.prev_svcs_row.set_visible(False)

        for row in (self.boot_row, self.prev_boot_row, self.prev_svcs_row):
            rows.append(row)
        sec_shutdown.box.append(rows)

        action_row = WrapRow(10)
        self.btn_inspect_boot = Gtk.Button(label="Show processes from this boot")
        self.btn_inspect_boot.add_css_class("lsg-btn")
        self.btn_inspect_boot.set_sensitive(self._on_inspect_boot is not None)
        self.btn_inspect_boot.connect(
            "clicked",
            lambda *_: self._on_inspect_boot(self._current_boot_id)
            if self._on_inspect_boot and self._current_boot_id
            else None,
        )
        self.btn_inspect_prev_boot = Gtk.Button(label="Show processes from the previous boot")
        self.btn_inspect_prev_boot.add_css_class("lsg-btn")
        self.btn_inspect_prev_boot.set_visible(False)
        self.btn_inspect_prev_boot.connect(
            "clicked",
            lambda *_: self._on_inspect_boot(self._previous_boot_id)
            if self._on_inspect_boot and self._previous_boot_id
            else None,
        )
        action_row.append(self.btn_inspect_boot)
        action_row.append(self.btn_inspect_prev_boot)
        sec_shutdown.box.append(action_row)
        self.root.append(sec_shutdown.box)

        sec_keys = make_section("Emergency restart keys", spacing=10)
        self.reisub_warn_lbl = Gtk.Label(label="")
        self.reisub_warn_lbl.set_xalign(0.0)
        self.reisub_warn_lbl.set_wrap(True)
        self.reisub_warn_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.reisub_warn_lbl.set_visible(False)
        sec_keys.box.append(self.reisub_warn_lbl)

        guide = _muted_note(
            "Hold Alt + PrtSc (or Fn + PrtSc) and press each key slowly in order, "
            "waiting 5 seconds between E and I."
        )
        sec_keys.box.append(guide)

        keys_grid = Columns((3, 2, 1), 16, spacing=12)
        key_group = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        for ch, desc in self._RESTART_KEYS:
            cell = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            k = Gtk.Label(label=ch)
            k.add_css_class("lsg-keycap")
            k.set_xalign(0.5)
            k.set_valign(Gtk.Align.CENTER)
            key_group.add_widget(k)

            d = Gtk.Label(label=desc)
            d.set_xalign(0.0)
            d.set_valign(Gtk.Align.CENTER)
            d.set_wrap(True)
            d.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            d.set_hexpand(True)

            cell.append(k)
            cell.append(d)
            keys_grid.append(cell)
        sec_keys.box.append(keys_grid)
        self.root.append(sec_keys.box)

    @staticmethod
    def _set_row_sep(row: Gtk.Widget, visible: bool) -> None:
        if visible:
            row.add_css_class("lsg-row-sep")
        else:
            row.remove_css_class("lsg-row-sep")

    def update(self, data: dict[str, Any]) -> None:
        report = data.get("recovery")
        sr = (data.get("audit") or {}).get("sysrq") or {}

        raw_boot = str(data.get("boot_id") or read_boot_id() or "").strip()
        if raw_boot and raw_boot != "unknown":
            self._current_boot_id = raw_boot
            self.boot_row.update(raw_boot, "OK")
        else:
            self._current_boot_id = None
            self.boot_row.update("—", "UNAVAILABLE")
        self.btn_inspect_boot.set_sensitive(self._on_inspect_boot is not None and bool(self._current_boot_id))

        if report:
            update_status_pill(self.rec_pill, "Unclean shutdown", "WARN")
            det = format_local_time(str(report.get("detected_at", "")))
            msg = (
                f"The last session ended without a clean shutdown, detected {det}"
                if det != "—"
                else "The last session ended without a clean shutdown"
            )
            set_reading(self.shutdown_lbl, msg, "WARN")

            prev_full = str(report.get("previous_boot_id", "") or "").strip()
            if prev_full:
                self._previous_boot_id = prev_full
                self.prev_boot_row.update(prev_full, "OK")
                self.prev_boot_row.set_visible(True)
            else:
                self._previous_boot_id = None
                self.prev_boot_row.update("—", "UNAVAILABLE")
                self.prev_boot_row.set_visible(False)
            self.btn_inspect_prev_boot.set_visible(self._on_inspect_boot is not None and bool(prev_full))

            ps = report.get("previous_services") or {}
            if ps:
                self.prev_svcs_row.update(_format_previous_services(ps), "OK")
                self.prev_svcs_row.set_visible(True)
            else:
                self.prev_svcs_row.update("—", "UNAVAILABLE")
                self.prev_svcs_row.set_visible(False)
        else:
            update_status_pill(self.rec_pill, "", "OK")
            set_reading(self.shutdown_lbl, "The last session ended normally", "OK")
            self._previous_boot_id = None
            self.prev_boot_row.update("—", "UNAVAILABLE")
            self.prev_boot_row.set_visible(False)
            self.prev_svcs_row.update("—", "UNAVAILABLE")
            self.prev_svcs_row.set_visible(False)
            self.btn_inspect_prev_boot.set_visible(False)

        show_prev = self.prev_boot_row.get_visible()
        show_svcs = self.prev_svcs_row.get_visible()
        self._set_row_sep(self.boot_row, show_prev or show_svcs)
        self._set_row_sep(self.prev_boot_row, show_prev and show_svcs)
        self._set_row_sep(self.prev_svcs_row, False)

        val = sr.get("value")
        if val is None:
            if "error" in sr:
                set_reading(
                    self.reisub_warn_lbl,
                    "Could not check whether emergency restart keys are enabled in the kernel.",
                    "WARN",
                )
                self.reisub_warn_lbl.set_visible(True)
            else:
                self.reisub_warn_lbl.set_visible(False)
            return

        if "reisub_ready" in sr:
            allowed = bool(sr["reisub_ready"])
        elif isinstance(val, int) and not isinstance(val, bool):
            allowed = val == 1 or (val & REISUB_MASK) == REISUB_MASK
        else:
            allowed = False

        if allowed:
            self.reisub_warn_lbl.set_visible(False)
        else:
            warn_msg = (
                "Emergency restart keys are turned off in the kernel (current value 0; 244 enables all six)."
                if val == 0
                else f"Some emergency restart keys are turned off in the kernel (current value {val}; 244 enables all six)."
            )
            set_reading(self.reisub_warn_lbl, warn_msg, "WARN")
            self.reisub_warn_lbl.set_visible(True)


class EventsPage:
    """Filterable system events list with local timestamps and diagnostic report export."""

    _MAX_ROWS = 60
    _EMPTY_MESSAGES = {
        "ALL": "No events yet",
        "INFO": "No info events",
        "WARN": "No warning events",
        "CRITICAL": "No critical events",
    }

    def __init__(self, on_export: Callable[[], None]) -> None:
        self.root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self._filter = "ALL"
        self._events: list[dict[str, Any]] = []
        self._rendered_sig: Any = None

        sec = make_section("Events", count="0 events", spacing=10)
        assert sec.count is not None
        self.count_lbl = sec.count

        self._filter_seg = SegmentedControl(
            [
                ("ALL", "All"),
                ("INFO", "Info"),
                ("WARN", "Warning"),
                ("CRITICAL", "Critical"),
            ],
            active_key=self._filter,
            on_change=self._set_filter,
            accessible_name="Filter events by severity",
        )
        self._filter_seg.set_valign(Gtk.Align.CENTER)
        self._filter_btns: dict[str, Gtk.ToggleButton] = self._filter_seg.buttons
        sec.header.append(self._filter_seg)

        btn_exp = Gtk.Button(label="Export report")
        btn_exp.add_css_class("lsg-btn")
        btn_exp.set_valign(Gtk.Align.CENTER)
        btn_exp.set_tooltip_text("Save a diagnostic report to ~/lsg-diagnostic-report.json")
        btn_exp.connect("clicked", lambda *_: on_export())
        self.btn_export = btn_exp
        sec.header.append(btn_exp)

        self.col_hdr = EventRow(spacing=12, row_spacing=4)
        self.col_hdr.add_css_class("lsg-row-sep")
        # One size group per fixed column keeps the header and every row aligned at any text size
        self._col_heads: list[tuple[Gtk.SizeGroup, Gtk.Widget]] = []
        for title in ("Local time", "Severity", "Category"):
            lbl = make_col_head(title)
            group = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
            group.add_widget(lbl)
            self._col_heads.append((group, lbl))
            self.col_hdr.append(lbl)
        self.col_hdr.append(make_col_head("Message"))
        self.col_hdr.set_visible(False)
        sec.box.append(self.col_hdr)

        self.rows_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        sec.box.append(self.rows_box)

        self.trunc_lbl = _muted_note("")
        self.trunc_lbl.set_visible(False)
        sec.box.append(self.trunc_lbl)

        self.root.append(sec.box)
        self._render_rows()

    def _set_filter(self, sev: str) -> None:
        if sev not in self._filter_btns:
            return
        self._filter = sev
        self._filter_seg.set_selected(sev)
        self._render_rows()

    def update(self, data: dict[str, Any]) -> None:
        self._events = data.get("events", [])
        self._render_rows()

    def _render_rows(self) -> None:
        filtered = [
            ev for ev in self._events
            if self._filter == "ALL" or str(ev.get("severity", "")).upper() == self._filter
        ]
        n = len(filtered)
        self.count_lbl.set_text("1 event" if n == 1 else f"{n} events")
        visible_events = filtered[:self._MAX_ROWS]
        sig = (
            self._filter,
            n,
            tuple(
                (ev.get("id"), ev.get("ts"), ev.get("severity"), ev.get("category"), ev.get("message"))
                for ev in visible_events
            ),
        )
        if sig == self._rendered_sig:
            return
        self._rendered_sig = sig

        for group, head in self._col_heads:
            for widget in group.get_widgets():
                if widget is not head:
                    group.remove_widget(widget)
        clear_box(self.rows_box)

        if not visible_events:
            self.col_hdr.set_visible(False)
            self.trunc_lbl.set_visible(False)
            self.rows_box.append(_muted_note(self._EMPTY_MESSAGES.get(self._filter, "No events yet")))
            return

        self.col_hdr.set_visible(True)
        for idx, ev in enumerate(visible_events):
            row = EventRow(spacing=12, row_spacing=4)
            if idx < len(visible_events) - 1:
                row.add_css_class("lsg-row-sep")

            ts_lbl = Gtk.Label(label=format_local_time(str(ev.get("ts", ""))))
            ts_lbl.add_css_class("lsg-num")
            ts_lbl.add_css_class("lsg-muted")
            ts_lbl.set_xalign(0.0)
            ts_lbl.set_valign(Gtk.Align.CENTER)

            sev = str(ev.get("severity", "INFO")).upper()
            sev_box = Gtk.Box()
            sev_box.set_halign(Gtk.Align.START)
            sev_box.set_valign(Gtk.Align.CENTER)
            sev_box.append(make_severity_tag(sev))

            cat_text = format_event_category(ev.get("category"))
            cat_lbl = Gtk.Label(label=cat_text)
            cat_lbl.set_xalign(0.0)
            cat_lbl.set_valign(Gtk.Align.CENTER)
            cat_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            cat_lbl.set_max_width_chars(24)
            cat_lbl.set_tooltip_text(cat_text)

            msg_lbl = Gtk.Label(label=str(ev.get("message", "")))
            msg_lbl.set_xalign(0.0)
            msg_lbl.set_valign(Gtk.Align.START)
            msg_lbl.set_hexpand(True)
            msg_lbl.set_wrap(True)
            msg_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            msg_lbl.set_max_width_chars(36)

            for (group, _), cell in zip(self._col_heads, (ts_lbl, sev_box, cat_lbl)):
                group.add_widget(cell)
            row.append(ts_lbl)
            row.append(sev_box)
            row.append(cat_lbl)
            row.append(msg_lbl)
            self.rows_box.append(row)

        if n > self._MAX_ROWS:
            self.trunc_lbl.set_text(f"Showing the latest {self._MAX_ROWS} of {n}")
            self.trunc_lbl.set_visible(True)
        else:
            self.trunc_lbl.set_visible(False)


class SettingsPage:
    """Interactive validated Settings editor writing atomically to ~/.config/lsg/config.toml."""

    def __init__(self, cfg: dict[str, Any], on_saved: Callable[[dict[str, Any], str], None]) -> None:
        self._cfg = copy.deepcopy(cfg)
        self._on_saved = on_saved
        self._loading = False
        self._has_error = False
        self._spin_controls: list[Gtk.SpinButton] = []
        self._key_meta: dict[str, tuple[str, Gtk.Widget, str]] = {}
        self._conflict_pairs: list[tuple[Gtk.SpinButton, Gtk.SpinButton, str, str, Gtk.Label]] = []

        self.root = MaxWidthBox(max_rem=54.0)
        self.root.set_hexpand(True)
        self.content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)
        self.root.append(self.content)

        c_safety, _ = self._add_group("Safety")
        self.sw_observe = self._add_switch_row(
            c_safety,
            "Observe-only mode",
            "Block Stop, Kill, and Unload actions on the Workloads page",
            "protection.observe_only",
        )
        self.sw_ollama_unload = self._add_switch_row(
            c_safety,
            "Let Workloads unload AI models",
            "Requires observe-only mode to be turned off",
            "workloads.allow_ollama_unload",
        )
        self._mark_row_separators(c_safety)

        c_notify, notify_units = self._add_group("Notifications")
        self.sw_notify = self._add_switch_row(
            c_notify,
            "Desktop notifications",
            "Send desktop alerts when a reading crosses a limit",
            "notifications.enabled",
        )
        self.sw_dry_run = self._add_switch_row(
            c_notify,
            "Test mode (log alerts, do not show them)",
            "Record alert transitions in Events without showing desktop popups",
            "protection.dry_run",
        )
        self.sp_dwell, _ = self._add_spin_row(
            c_notify,
            "Checks before an alert",
            1, 20, 1,
            "notifications.dwell_checks",
            subtitle="Consecutive checks over a limit before alerting (at least 3 for CPU temperature)",
            unit_group=notify_units,
        )
        self.sp_cooldown, _ = self._add_spin_row(
            c_notify,
            "Wait between repeated alerts",
            10, 86400, 10,
            "notifications.cooldown_sec",
            subtitle="Minimum time before sending the same alert again",
            unit="seconds",
            unit_group=notify_units,
        )
        self._mark_row_separators(c_notify)

        c_poll, poll_units = self._add_group("How often to check")
        self.sp_sys_int, _ = self._add_spin_row(
            c_poll,
            "Check the system every",
            1, 300, 1,
            "polling.system_interval_sec",
            subtitle="How often to collect CPU, memory, and general system readings",
            unit="seconds",
            unit_group=poll_units,
        )
        self.sp_gpu_int, _ = self._add_spin_row(
            c_poll,
            "Check the GPU every",
            1, 300, 1,
            "polling.gpu_interval_sec",
            subtitle="How often to collect GPU readings while the GPU is awake",
            unit="seconds",
            unit_group=poll_units,
        )
        self._mark_row_separators(c_poll)

        c_temp, temp_units = self._add_group("Temperature limits")
        self.sp_cpu_warn, cpu_warn_err = self._add_spin_row(
            c_temp, "CPU warning", 40, 105, 1, "thresholds.cpu.warn_temp_c",
            unit="°C", unit_group=temp_units, has_conflict=True,
        )
        self.sp_cpu_crit, _ = self._add_spin_row(
            c_temp, "CPU critical", 45, 110, 1, "thresholds.cpu.crit_temp_c",
            unit="°C", unit_group=temp_units,
        )
        self.sp_gpu_warn, gpu_warn_err = self._add_spin_row(
            c_temp, "GPU warning", 40, 100, 1, "thresholds.gpu.warn_temp_c",
            unit="°C", unit_group=temp_units, has_conflict=True,
        )
        self.sp_gpu_crit, _ = self._add_spin_row(
            c_temp, "GPU critical", 45, 105, 1, "thresholds.gpu.crit_temp_c",
            unit="°C", unit_group=temp_units,
        )
        self._mark_row_separators(c_temp)

        c_mem, mem_units = self._add_group("Memory limits")
        self.sp_vram_warn, vram_warn_err = self._add_spin_row(
            c_mem, "GPU VRAM warning", 50, 99, 1, "thresholds.gpu.warn_vram_pct",
            unit="%", unit_group=mem_units, has_conflict=True,
        )
        self.sp_vram_crit, _ = self._add_spin_row(
            c_mem, "GPU VRAM critical", 55, 100, 1, "thresholds.gpu.crit_vram_pct",
            unit="%", unit_group=mem_units,
        )
        self.sp_mem_warn, mem_warn_err = self._add_spin_row(
            c_mem, "Memory warning", 50, 98, 1, "thresholds.memory.warn_used_pct",
            unit="%", unit_group=mem_units, has_conflict=True,
        )
        self.sp_mem_crit, _ = self._add_spin_row(
            c_mem, "Memory critical", 55, 99, 1, "thresholds.memory.crit_used_pct",
            unit="%", unit_group=mem_units,
        )
        self._mark_row_separators(c_mem)

        assert cpu_warn_err is not None and gpu_warn_err is not None
        assert vram_warn_err is not None and mem_warn_err is not None
        self._conflict_pairs = [
            (self.sp_cpu_warn, self.sp_cpu_crit, "CPU critical", "°C", cpu_warn_err),
            (self.sp_gpu_warn, self.sp_gpu_crit, "GPU critical", "°C", gpu_warn_err),
            (self.sp_vram_warn, self.sp_vram_crit, "GPU VRAM critical", "%", vram_warn_err),
            (self.sp_mem_warn, self.sp_mem_crit, "Memory critical", "%", mem_warn_err),
        ]

        footer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        btn_row = WrapRow(10)

        self.btn_save = Gtk.Button(label="Save settings")
        self.btn_save.add_css_class("lsg-btn-primary")
        self.btn_save.set_sensitive(False)
        self.btn_save.connect("clicked", lambda *_: self._handle_save())

        self.btn_undo = Gtk.Button(label="Undo changes")
        self.btn_undo.add_css_class("lsg-btn")
        self.btn_undo.set_sensitive(False)
        self.btn_undo.connect("clicked", lambda *_: self._undo_changes())

        btn_row.append(self.btn_save)
        btn_row.append(self.btn_undo)
        footer.append(btn_row)

        self.feedback_lbl = Gtk.Label(label="")
        self.feedback_lbl.set_xalign(0.0)
        self.feedback_lbl.set_wrap(True)
        self.feedback_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.feedback_lbl.set_selectable(True)
        self.feedback_lbl.set_visible(False)
        footer.append(self.feedback_lbl)

        self.paths_lbl = Gtk.Label(label=f"Settings file: {user_config_file()}, Custom theme: {user_css_file()}")
        self.paths_lbl.add_css_class("lsg-mono-muted")
        self.paths_lbl.set_xalign(0.0)
        self.paths_lbl.set_wrap(True)
        self.paths_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.paths_lbl.set_selectable(True)
        footer.append(self.paths_lbl)

        self.content.append(footer)
        self.load_from_config(cfg)

    def _add_group(self, title: str) -> tuple[Gtk.Box, Gtk.SizeGroup]:
        sec = make_section(title, spacing=10)
        card = make_card(spacing=8)
        sec.box.append(card)
        self.content.append(sec.box)
        return card, Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)

    @staticmethod
    def _mark_row_separators(card: Gtk.Box) -> None:
        child = card.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            if nxt is not None:
                child.add_css_class("lsg-row-sep")
            child = nxt

    def _on_label_clicked(
        self,
        _gesture: Gtk.GestureClick,
        _n_press: int,
        _x: float,
        _y: float,
        control: Gtk.Widget,
    ) -> None:
        if not control.get_sensitive():
            return
        control.grab_focus()
        if isinstance(control, Gtk.Switch):
            control.set_active(not control.get_active())

    def _bind_row_accessibility(
        self,
        left: Gtk.Box,
        title_lbl: Gtk.Label,
        desc_lbl: Gtk.Label | None,
        control: Gtk.Widget,
        unit_lbl: Gtk.Label | None = None,
    ) -> None:
        title_lbl.set_mnemonic_widget(control)
        if hasattr(Gtk, "AccessibleList"):
            labelled: list[Gtk.Widget] = [title_lbl]
            if unit_lbl is not None and unit_lbl.get_text():
                labelled.append(unit_lbl)
            rels = [Gtk.AccessibleRelation.LABELLED_BY]
            vals = [Gtk.AccessibleList.new_from_list(labelled)]
            if desc_lbl is not None:
                rels.append(Gtk.AccessibleRelation.DESCRIBED_BY)
                vals.append(Gtk.AccessibleList.new_from_list([desc_lbl]))
            control.update_relation(rels, vals)
        click = Gtk.GestureClick()
        click.connect("released", self._on_label_clicked, control)
        left.add_controller(click)

    def _add_switch_row(self, parent: Gtk.Box, title: str, subtitle: str, key: str) -> Gtk.Switch:
        row = SettingRow(spacing=12, row_spacing=6)
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        t = Gtk.Label(label=title)
        t.set_xalign(0.0)
        t.set_wrap(True)
        t.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        s = Gtk.Label(label=subtitle)
        s.add_css_class("lsg-muted")
        s.set_xalign(0.0)
        s.set_wrap(True)
        s.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        left.append(t)
        left.append(s)

        sw = Gtk.Switch()
        sw.add_css_class("lsg-switch")
        sw.set_valign(Gtk.Align.CENTER)
        sw.connect("notify::active", self._on_control_changed)
        self._bind_row_accessibility(left, t, s, sw)
        self._key_meta[key] = (title, sw, "")

        row.append(left)
        row.append(sw)
        parent.append(row)
        return sw

    def _add_spin_row(
        self,
        parent: Gtk.Box,
        title: str,
        lo: int,
        hi: int,
        step: int,
        key: str,
        *,
        subtitle: str | None = None,
        unit: str = "",
        unit_group: Gtk.SizeGroup | None = None,
        has_conflict: bool = False,
    ) -> tuple[Gtk.SpinButton, Gtk.Label | None]:
        row = SettingRow(spacing=12, row_spacing=6)
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        lbl = Gtk.Label(label=title)
        lbl.set_xalign(0.0)
        lbl.set_wrap(True)
        lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        left.append(lbl)

        desc_lbl: Gtk.Label | None = None
        if subtitle:
            desc_lbl = Gtk.Label(label=subtitle)
            desc_lbl.add_css_class("lsg-muted")
            desc_lbl.set_xalign(0.0)
            desc_lbl.set_wrap(True)
            desc_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            left.append(desc_lbl)

        conflict_lbl: Gtk.Label | None = None
        if has_conflict:
            conflict_lbl = Gtk.Label(label="")
            conflict_lbl.add_css_class("lsg-muted")
            conflict_lbl.add_css_class("lsg-status-crit")
            conflict_lbl.set_xalign(0.0)
            conflict_lbl.set_wrap(True)
            conflict_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            conflict_lbl.set_visible(False)
            left.append(conflict_lbl)

        adj = Gtk.Adjustment(value=lo, lower=lo, upper=hi, step_increment=step, page_increment=step * 5)
        spin = Gtk.SpinButton(adjustment=adj, climb_rate=1.0, digits=0)
        spin.add_css_class("lsg-spin")
        spin.set_numeric(True)
        spin.set_width_chars(5)
        spin.connect("value-changed", self._on_control_changed)
        spin.connect("changed", self._on_control_changed)

        ctrl_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        ctrl_box.set_valign(Gtk.Align.CENTER)
        ctrl_box.append(spin)

        unit_lbl: Gtk.Label | None = None
        if unit or unit_group is not None:
            unit_lbl = Gtk.Label(label=unit)
            unit_lbl.add_css_class("lsg-muted")
            unit_lbl.set_xalign(0.0)
            if unit_group is not None:
                unit_group.add_widget(unit_lbl)
            ctrl_box.append(unit_lbl)

        self._bind_row_accessibility(left, lbl, desc_lbl, spin, unit_lbl=unit_lbl)
        self._spin_controls.append(spin)
        self._key_meta[key] = (title, spin, unit)

        row.append(left)
        row.append(ctrl_box)
        parent.append(row)
        return spin, conflict_lbl

    def _spin_int(self, spin: Gtk.SpinButton) -> int:
        txt = spin.get_text().strip()
        if re.fullmatch(r"-?\d+", txt):
            adj = spin.get_adjustment()
            val = int(txt)
            if int(adj.get_lower()) <= val <= int(adj.get_upper()):
                return val
        return spin.get_value_as_int()

    def _on_control_changed(self, *_args: Any) -> None:
        if self._loading:
            return
        self._sync_form_state(clear_saved_feedback=True)

    def _clear_feedback(self) -> None:
        self.feedback_lbl.remove_css_class("lsg-status-crit")
        self.feedback_lbl.set_text("")
        self.feedback_lbl.set_visible(False)

    def _sync_form_state(self, clear_saved_feedback: bool = False) -> None:
        for warn_sp, crit_sp, crit_name, unit, conflict_lbl in self._conflict_pairs:
            w_val = self._spin_int(warn_sp)
            c_val = self._spin_int(crit_sp)
            if w_val >= c_val:
                unit_txt = f" {unit}" if unit == "seconds" else unit
                conflict_lbl.set_text(f"Must be lower than {crit_name} ({c_val}{unit_txt})")
                conflict_lbl.set_visible(True)
                warn_sp.update_relation([Gtk.AccessibleRelation.ERROR_MESSAGE], [conflict_lbl])
            else:
                conflict_lbl.set_text("")
                conflict_lbl.set_visible(False)
                warn_sp.reset_relation(Gtk.AccessibleRelation.ERROR_MESSAGE)

        dirty = self._candidate(use_text=True) != self._cfg
        self.btn_save.set_sensitive(dirty)
        self.btn_undo.set_sensitive(dirty)
        if clear_saved_feedback and not self._has_error:
            self._clear_feedback()

    def _undo_changes(self) -> None:
        self._has_error = False
        self.load_from_config(self._cfg)

    def _candidate(self, *, use_text: bool = False) -> dict[str, Any]:
        read_int = self._spin_int if use_text else (lambda sp: sp.get_value_as_int())
        candidate = copy.deepcopy(self._cfg)
        candidate["protection"]["observe_only"] = bool(self.sw_observe.get_active())
        candidate["workloads"]["allow_ollama_unload"] = bool(self.sw_ollama_unload.get_active())
        candidate["protection"]["dry_run"] = bool(self.sw_dry_run.get_active())
        candidate["notifications"]["enabled"] = bool(self.sw_notify.get_active())
        candidate["polling"]["system_interval_sec"] = read_int(self.sp_sys_int)
        candidate["polling"]["gpu_interval_sec"] = read_int(self.sp_gpu_int)
        candidate["notifications"]["dwell_checks"] = read_int(self.sp_dwell)
        candidate["notifications"]["cooldown_sec"] = read_int(self.sp_cooldown)
        candidate["thresholds"]["cpu"]["warn_temp_c"] = read_int(self.sp_cpu_warn)
        candidate["thresholds"]["cpu"]["crit_temp_c"] = read_int(self.sp_cpu_crit)
        candidate["thresholds"]["gpu"]["warn_temp_c"] = read_int(self.sp_gpu_warn)
        candidate["thresholds"]["gpu"]["crit_temp_c"] = read_int(self.sp_gpu_crit)
        candidate["thresholds"]["gpu"]["warn_vram_pct"] = read_int(self.sp_vram_warn)
        candidate["thresholds"]["gpu"]["crit_vram_pct"] = read_int(self.sp_vram_crit)
        candidate["thresholds"]["memory"]["warn_used_pct"] = read_int(self.sp_mem_warn)
        candidate["thresholds"]["memory"]["crit_used_pct"] = read_int(self.sp_mem_crit)
        return candidate

    def load_from_config(self, cfg: dict[str, Any]) -> None:
        self._loading = True
        try:
            self._cfg = copy.deepcopy(cfg)
            self._has_error = False
            self.sw_observe.set_active(bool(cfg["protection"]["observe_only"]))
            self.sw_ollama_unload.set_active(bool(cfg["workloads"]["allow_ollama_unload"]))
            self.sw_dry_run.set_active(bool(cfg["protection"]["dry_run"]))
            self.sw_notify.set_active(bool(cfg["notifications"]["enabled"]))
            self.sp_sys_int.set_value(cfg["polling"]["system_interval_sec"])
            self.sp_gpu_int.set_value(cfg["polling"]["gpu_interval_sec"])
            self.sp_dwell.set_value(cfg["notifications"]["dwell_checks"])
            self.sp_cooldown.set_value(cfg["notifications"]["cooldown_sec"])
            self.sp_cpu_warn.set_value(cfg["thresholds"]["cpu"]["warn_temp_c"])
            self.sp_cpu_crit.set_value(cfg["thresholds"]["cpu"]["crit_temp_c"])
            self.sp_gpu_warn.set_value(cfg["thresholds"]["gpu"]["warn_temp_c"])
            self.sp_gpu_crit.set_value(cfg["thresholds"]["gpu"]["crit_temp_c"])
            self.sp_vram_warn.set_value(cfg["thresholds"]["gpu"]["warn_vram_pct"])
            self.sp_vram_crit.set_value(cfg["thresholds"]["gpu"]["crit_vram_pct"])
            self.sp_mem_warn.set_value(cfg["thresholds"]["memory"]["warn_used_pct"])
            self.sp_mem_crit.set_value(cfg["thresholds"]["memory"]["crit_used_pct"])
        finally:
            self._loading = False
        self._sync_form_state(clear_saved_feedback=True)

    def collect_config(self) -> dict[str, Any]:
        return self._candidate(use_text=False)

    def _format_config_error(self, exc: ConfigError) -> tuple[str, Gtk.Widget | None]:
        raw = str(exc)
        keys = re.findall(r"'([^']+)'", raw)
        if "must be less than" in raw and len(keys) >= 2:
            m1 = self._key_meta.get(keys[0])
            m2 = self._key_meta.get(keys[1])
            if m1 and m2:
                return f"{m1[0]} must be lower than {m2[0]}.", m1[1]
            if keys[0] == "thresholds.filesystem.warn_used_pct":
                return "Filesystem warning limit must be lower than filesystem critical limit.", None
        if keys and keys[0] in self._key_meta:
            name, widget, unit = self._key_meta[keys[0]]
            bounds = re.search(r"between (-?\d+) and (-?\d+)", raw)
            if bounds:
                unit_txt = f" {unit}" if unit else ""
                return f"{name} must be a whole number from {bounds.group(1)} to {bounds.group(2)}{unit_txt}.", widget
            if "boolean" in raw:
                return f"{name} must be turned on or off.", widget
            return f"{name} has an invalid value.", widget
        return f"Could not save settings: {raw}", None

    def _handle_save(self) -> None:
        for spin in self._spin_controls:
            spin.update()
        candidate = self.collect_config()
        try:
            saved_path = save_user_config(candidate)
            reloaded = load_config(user_path=saved_path)
            self.load_from_config(reloaded)
            self.feedback_lbl.remove_css_class("lsg-status-crit")
            self.feedback_lbl.set_markup(
                "Settings saved. Restart the background service to apply new limits: "
                "<tt>systemctl --user restart lsg.service</tt>"
            )
            self.feedback_lbl.set_visible(True)
            self._on_saved(reloaded, "Settings saved")
        except ConfigError as exc:
            self._has_error = True
            msg, focus_target = self._format_config_error(exc)
            self.feedback_lbl.add_css_class("lsg-status-crit")
            self.feedback_lbl.set_text(msg)
            self.feedback_lbl.set_visible(True)
            if focus_target is not None:
                focus_target.grab_focus()
        except OSError as exc:
            self._has_error = True
            self.feedback_lbl.add_css_class("lsg-status-crit")
            self.feedback_lbl.set_text(f"Could not save settings to {user_config_file()}: {exc.strerror or exc}")
            self.feedback_lbl.set_visible(True)
