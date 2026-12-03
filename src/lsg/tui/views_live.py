"""Overview, Hardware, Live Inspector, and placeholder TUI views."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from lsg.tui.theme import TuiPalette, severity_attr
from lsg.tui.widgets import (
    aggregate_cstates,
    draw_bar,
    draw_section_rule,
    format_bytes,
    format_duration,
    format_kib,
    format_local_hhmmss,
    group_cores_by_kind,
    safe_addstr,
    truncate_middle,
)

SORT_KEYS = ("runnable", "rss", "threads", "pid")
SORT_LABELS = {
    "runnable": "Runnable",
    "rss": "RSS",
    "threads": "Threads",
    "pid": "PID",
}


@dataclass
class TuiState:
    client_id: str = ""
    active_view: str = "overview"
    socket_label: str = "local"
    daemon_up: bool = False
    paused: bool = False
    last_error: str = ""
    status_data: dict[str, Any] = field(default_factory=dict)
    events: list[dict[str, Any]] = field(default_factory=list)
    scroll_offset: int = 0
    inspector_filter: str = ""
    inspector_filtering: bool = False
    inspector_sort: str = "runnable"
    inspector_selected_idx: int = 0
    inspector_selected_pid: int | None = None
    inspect_modal_open: bool = False
    inspect_loading: bool = False
    inspect_payload: dict[str, Any] | None = None
    inspect_scroll: int = 0


def filter_and_sort_tui_processes(
    processes: list[dict[str, Any]],
    query: str = "",
    sort_mode: str = "runnable",
) -> list[dict[str, Any]]:
    """Filter live processes by comm/pid/cmdline and sort for the Inspector table."""
    q = (query or "").strip().lower()
    if q:
        filtered = [
            p
            for p in processes
            if q in str(p.get("comm", "")).lower()
            or q in str(p.get("pid", "")).lower()
            or q in str(p.get("cmdline", "")).lower()
        ]
    else:
        filtered = list(processes)

    mode = (sort_mode or "runnable").lower()
    if mode == "rss":
        filtered.sort(key=lambda p: (-(p.get("rss_kib") or 0), int(p.get("pid") or 0)))
    elif mode == "threads":
        filtered.sort(key=lambda p: (-(p.get("threads") or 0), -(p.get("rss_kib") or 0), int(p.get("pid") or 0)))
    elif mode == "pid":
        filtered.sort(key=lambda p: int(p.get("pid") or 0))
    else:
        filtered.sort(
            key=lambda p: (
                0 if str(p.get("state", "")).upper() == "R" else 1,
                -(p.get("rss_kib") or 0),
                -(p.get("threads") or 0),
                int(p.get("pid") or 0),
            )
        )
    return filtered


def _reading_val_status(readings: dict[str, Any], key: str) -> tuple[Any, str]:
    r = readings.get(key)
    if not isinstance(r, dict):
        return None, "UNAVAILABLE"
    return r.get("value"), str(r.get("status") or "UNAVAILABLE")


def _fmt_temp(readings: dict[str, Any], key: str) -> tuple[str, str]:
    val, st = _reading_val_status(readings, key)
    if st == "SUSPENDED":
        return "D3cold", "SUSPENDED"
    if st == "OK" and isinstance(val, (int, float)):
        return f"{val:.1f}°C", "OK"
    return "—", st


def _fmt_fan(readings: dict[str, Any], deep: dict[str, Any] | None, fan_key: str) -> str:
    val, st = _reading_val_status(readings, f"fan.{fan_key}_rpm")
    if st == "OK" and isinstance(val, (int, float)):
        return f"{int(round(val))} RPM"
    if isinstance(deep, dict):
        fans = deep.get("fans")
        if isinstance(fans, dict) and isinstance(fans.get(f"{fan_key}_rpm"), (int, float)):
            return f"{int(round(fans[f'{fan_key}_rpm']))} RPM"
    return "—"


def extract_dgpu_pill(readings: dict[str, Any]) -> tuple[str, str]:
    val, st = _reading_val_status(readings, "gpu.temp_c")
    if st == "SUSPENDED":
        return "dGPU D3cold", "SUSPENDED"
    if st == "OK" and isinstance(val, (int, float)):
        sev = "CRIT" if val >= 86 else ("WARN" if val >= 80 else "OK")
        return f"dGPU {val:.0f}°C", sev
    return "dGPU —", st


def build_inspect_lines(
    resp: dict[str, Any] | None,
    pid: int | None = None,
    loading: bool = False,
) -> list[tuple[str, str]]:
    """Build scrollable (style_key, line_text) rows for the /proc/<pid> modal."""
    if loading and resp is None:
        return [("muted", f"Inspecting /proc/{pid if pid is not None else '?'}...")]
    if resp is None:
        return [
            ("warn", f"PID {pid if pid is not None else '?'}: Daemon offline or unreachable."),
            ("muted", "Press Esc to close or r to retry."),
        ]
    if not resp.get("ok"):
        err = str(resp.get("error") or "process not found")
        target = resp.get("pid", pid if pid is not None else "?")
        return [
            ("crit", f"PID {target}: {err}"),
            ("muted", "Process may have exited or is no longer visible in /proc."),
        ]

    p_id = resp.get("pid", pid or "?")
    ident = resp.get("identity") or {}
    sched = resp.get("scheduler") or {}
    mem = resp.get("memory") or {}
    io_data = resp.get("io") or {}
    fds = resp.get("fds") or {}
    threads = resp.get("threads") or []

    def _v(x: Any) -> str:
        return "—" if x is None or x == "" else str(x)

    lines: list[tuple[str, str]] = [
        ("section", f"IDENTITY ({ident.get('source', f'/proc/{p_id}/stat')} · cmdline · exe · cgroup)"),
        ("normal", f"  PID: {_v(ident.get('pid'))}   PPID: {_v(ident.get('ppid'))}   UID: {_v(ident.get('uid'))}   Comm: {_v(ident.get('comm'))}"),
        ("normal" if ident.get("exe") else "warn", f"  Exe: {_v(ident.get('exe') or ident.get('exe_reason'))}"),
        ("normal", f"  Cmdline: {_v(ident.get('cmdline'))}"),
        ("muted", f"  CGroup: {_v(ident.get('cgroup'))}"),
        ("section", f"SCHEDULER ({sched.get('source', f'/proc/{p_id}/stat')} · status · wchan)"),
        (
            "ok" if sched.get("state") == "R" else "normal",
            f"  State: {_v(sched.get('state'))}   Wchan: {_v(sched.get('wchan'))}   CPU: {_v(sched.get('last_cpu'))}   Threads: {_v(sched.get('num_threads'))}   Nice: {_v(sched.get('nice'))}",
        ),
        (
            "muted",
            f"  Context Switches — Voluntary: {_v(sched.get('voluntary_ctxt_switches'))}   Nonvoluntary: {_v(sched.get('nonvoluntary_ctxt_switches'))}",
        ),
        ("section", f"MEMORY ({mem.get('source', f'/proc/{p_id}/smaps_rollup')})"),
        (
            "normal",
            f"  RSS: {format_kib(mem.get('rss_kib'))}   PSS: {format_kib(mem.get('pss_kib'))}   Swap: {format_kib(mem.get('swap_kib'))}   VSize: {format_kib(mem.get('vsize_kib'))}",
        ),
    ]
    if mem.get("reason"):
        lines.append(("warn", f"  Note: {mem['reason']}"))

    lines.append(("section", f"I/O ({io_data.get('source', f'/proc/{p_id}/io')})"))
    lines.append(
        (
            "normal",
            f"  rchar: {format_bytes(io_data.get('rchar'))}   wchar: {format_bytes(io_data.get('wchar'))}   "
            f"read_bytes: {format_bytes(io_data.get('read_bytes'))}   write_bytes: {format_bytes(io_data.get('write_bytes'))}",
        )
    )
    if io_data.get("reason"):
        lines.append(("warn", f"  Note: {io_data['reason']}"))

    fd_count = fds.get("count")
    lines.append(("section", f"OPEN FDS ({fds.get('source', f'/proc/{p_id}/fd')}) · count={_v(fd_count)}"))
    if fds.get("reason") and fd_count is None:
        lines.append(("warn", f"  {fds['reason']}"))
    else:
        for entry in fds.get("sample") or []:
            lines.append(("muted", f"  fd {entry.get('fd', '?'):>3} -> {entry.get('target', '?')}"))
        if not (fds.get("sample") or []):
            lines.append(("muted", "  No visible open file descriptors."))

    lines.append(("section", f"THREADS (/proc/{p_id}/task/*/stat) · count={len(threads)}"))
    for th in threads:
        st_k = "ok" if th.get("state") == "R" else "muted"
        lines.append(
            (st_k, f"  tid {th.get('tid', '?'):<7} {str(th.get('comm', '?')):<18} state={th.get('state', '?')}  cpu{th.get('cpu_id', '?')}")
        )
    if not threads:
        lines.append(("muted", "  No thread entries visible."))
    return lines


def render_overview_view(
    win: Any,
    state: TuiState,
    palette: TuiPalette,
    y_start: int,
    y_end: int,
    width: int,
) -> None:
    """View 1: Overview KPI strip + recent alerts / gpu_wake summary."""
    y = y_start
    if y >= y_end:
        return

    if not state.daemon_up:
        msg = f"Daemon unreachable ({state.last_error or 'waiting for lsgd.sock'}) — retrying every 3s..."
        safe_addstr(win, y, 1, msg, palette.warn)
        y += 2

    readings = state.status_data.get("readings") or {}
    deep = state.status_data.get("deep")

    # CPU & Fans section
    draw_section_rule(win, y, 1, max(1, width - 2), "CPU, Thermals & Fans", palette, "/proc/stat · hwmon")
    y += 1
    if y < y_end:
        cpu_t_val, cpu_t_st = _reading_val_status(readings, "cpu.temp_c")
        cpu_t_str, _ = _fmt_temp(readings, "cpu.temp_c")
        pkg_t_str, _ = _fmt_temp(readings, "cpu.package_temp_c")
        cpu_u, cpu_u_st = _reading_val_status(readings, "cpu.util_pct")
        cpu_u_val = float(cpu_u) if cpu_u_st == "OK" and isinstance(cpu_u, (int, float)) else None
        cpu_u_txt = f"{cpu_u_val:5.1f}%" if cpu_u_val is not None else "   —%"
        if cpu_t_st == "OK" and isinstance(cpu_t_val, (int, float)):
            t_sev = "CRIT" if cpu_t_val >= 92 else ("WARN" if cpu_t_val >= 82 else "OK")
        else:
            t_sev = cpu_t_st
        safe_addstr(win, y, 2, f"CPU Temp: {cpu_t_str:<7} (Pkg {pkg_t_str})   Util: {cpu_u_txt} ", severity_attr(palette, t_sev))
        bar_x = 56
        if width > bar_x + 12:
            draw_bar(win, y, bar_x, min(20, width - bar_x - 2), cpu_u_val, palette.ok, palette.muted)
        y += 1
    if y < y_end:
        cpu_rpm = _fmt_fan(readings, deep, "cpu")
        gpu_rpm = _fmt_fan(readings, deep, "gpu")
        load1, load_st = _reading_val_status(readings, "system.load_1m")
        up_s, up_st = _reading_val_status(readings, "system.uptime_sec")
        load_txt = f"{load1}" if load_st == "OK" and load1 is not None else "—"
        up_txt = format_duration(up_s) if up_st == "OK" else "—"
        safe_addstr(
            win, y, 2,
            f"CPU Fan: {cpu_rpm:<10} GPU Fan: {gpu_rpm:<10} Load 1m: {load_txt:<6} Uptime: {up_txt}",
            palette.normal,
        )
        y += 2

    # RTX 3050 dGPU section
    if y < y_end:
        draw_section_rule(win, y, 1, max(1, width - 2), "RTX 3050 dGPU", palette, "sysfs runtime_pm")
        y += 1
    if y < y_end:
        gpu_t_str, gpu_t_st = _fmt_temp(readings, "gpu.temp_c")
        if gpu_t_st == "SUSPENDED":
            safe_addstr(win, y, 2, "State: D3cold (runtime-suspended · zero-wake)", palette.steel)
        else:
            gu, _ = _reading_val_status(readings, "gpu.util_pct")
            vu, _ = _reading_val_status(readings, "gpu.vram_used_mib")
            vt, _ = _reading_val_status(readings, "gpu.vram_total_mib")
            pw, _ = _reading_val_status(readings, "gpu.power_w")
            gu_s = f"{gu}%" if isinstance(gu, (int, float)) else "—"
            vram_s = f"{int(vu)}/{int(vt)} MiB" if isinstance(vu, (int, float)) and isinstance(vt, (int, float)) else "—"
            pw_s = f"{pw}W" if isinstance(pw, (int, float)) else "—"
            safe_addstr(
                win, y, 2,
                f"State: ACTIVE   Temp: {gpu_t_str}   Util: {gu_s}   VRAM: {vram_s}   Power: {pw_s}",
                severity_attr(palette, gpu_t_st),
            )
        y += 2

    # Memory, Swap & Storage section
    if y < y_end:
        draw_section_rule(win, y, 1, max(1, width - 2), "Memory, Swap & Storage", palette, "/proc/meminfo · nvme")
        y += 1
    if y < y_end:
        mpct, mst = _reading_val_status(readings, "memory.used_pct")
        mgib, _ = _reading_val_status(readings, "memory.used_gib")
        mtot, _ = _reading_val_status(readings, "memory.total_gib")
        spct, _ = _reading_val_status(readings, "swap.used_pct")
        nvme_s, nvme_st = _fmt_temp(readings, "nvme.temp_c")
        mpct_val = float(mpct) if mst == "OK" and isinstance(mpct, (int, float)) else None
        ram_txt = f"{mpct_val:5.1f}% ({mgib}/{mtot} GiB)" if mpct_val is not None else "—"
        swap_txt = f"{spct}%" if isinstance(spct, (int, float)) else "—"
        safe_addstr(win, y, 2, f"RAM: {ram_txt:<22} Swap: {swap_txt:<7} NVMe: {nvme_s}", severity_attr(palette, nvme_st if mst != "OK" else mst))
        if width > 72 and mpct_val is not None:
            draw_bar(win, y, 60, min(18, width - 62), mpct_val, palette.crimson, palette.muted)
        y += 1
    if y < y_end:
        root_fs, _ = _reading_val_status(readings, "fs.root.state")
        if isinstance(root_fs, dict):
            fs_txt = f"Root (/): {root_fs.get('used_pct', '?')}% used · {root_fs.get('free_gib', '?')} GiB free · mode={root_fs.get('mode', '?')}"
        else:
            fs_txt = "Root (/): —"
        safe_addstr(win, y, 2, fs_txt, palette.muted)
        y += 2

    # Recent Alerts & gpu_wake summary
    if y < y_end:
        draw_section_rule(win, y, 1, max(1, width - 2), "Recent Alerts & gpu_wake Attribution", palette)
        y += 1
    events = state.events or []
    wakes = [ev for ev in events if ev.get("category") == "gpu_wake"]
    if y < y_end:
        if wakes:
            w0 = wakes[0]
            culprits = (w0.get("data") or {}).get("culprits") or []
            c_desc = ", ".join(f"{c.get('comm') or c.get('name') or '?'}(PID {c.get('pid')})" for c in culprits[:3])
            safe_addstr(
                win, y, 2,
                f"Latest gpu_wake @ {format_local_hhmmss(w0.get('ts'))}: {c_desc or w0.get('message', '')}",
                palette.warn,
            )
        else:
            safe_addstr(win, y, 2, "Latest gpu_wake: None recorded (dGPU calm in D3cold)", palette.ok)
        y += 1

    for ev in events:
        if y >= y_end:
            break
        sev = str(ev.get("severity") or "INFO").upper()
        ts_txt = format_local_hhmmss(ev.get("ts"))
        cat = str(ev.get("category") or "")
        msg = str(ev.get("message") or "")
        line = f"{ts_txt} [{sev:<5}] {cat:<10} {msg}"
        safe_addstr(win, y, 2, truncate_middle(line, max(10, width - 4)), severity_attr(palette, sev))
        y += 1


def render_hardware_view(
    win: Any,
    state: TuiState,
    palette: TuiPalette,
    y_start: int,
    y_end: int,
    width: int,
) -> None:
    """View 2: P/E-core thermal matrix, logical CPU grid, C-states & fans."""
    y = y_start
    if y >= y_end:
        return

    readings = state.status_data.get("readings") or {}
    deep = state.status_data.get("deep")
    if not isinstance(deep, dict):
        safe_addstr(win, y, 2, "Waiting for Tier 2 hardware telemetry (deep snapshot not yet populated)...", palette.muted)
        y += 2
        if y < y_end:
            safe_addstr(
                win, y, 2,
                f"CPU Fan: {_fmt_fan(readings, None, 'cpu')}   GPU Fan: {_fmt_fan(readings, None, 'gpu')}",
                palette.normal,
            )
        return

    cores = deep.get("cores") or []
    cpus = deep.get("cpus") or []
    p_cores, e_cores, other_cores = group_cores_by_kind(cores)
    src_sub = "/sys/class/hwmon/*/temp*_input"
    if cores and isinstance(cores[0].get("source"), str):
        src_sub = f"{Path(cores[0]['source']).parent}/temp*_input"

    # Physical Core Thermals
    draw_section_rule(win, y, 1, max(1, width - 2), "Physical Core Thermals (coretemp)", palette, src_sub)
    y += 1

    for grp_title, grp_cores, badge_attr in (
        ("P-Cores", p_cores, palette.badge_p),
        ("E-Cores", e_cores, palette.badge_e),
        ("Cores", other_cores, palette.normal),
    ):
        if not grp_cores or y >= y_end:
            continue
        safe_addstr(win, y, 2, f"{grp_title} ({len(grp_cores)}):", badge_attr)
        y += 1
        cols = max(1, min(4, (width - 4) // 20))
        col_w = max(18, (width - 4) // cols)
        for idx, c in enumerate(grp_cores):
            row_y = y + (idx // cols)
            if row_y >= y_end:
                break
            col_x = 2 + (idx % cols) * col_w
            temp_c = c.get("temp_c")
            alarm = bool(c.get("crit_alarm", False))
            if alarm or (isinstance(temp_c, (int, float)) and temp_c >= 92):
                attr = palette.crit
            elif isinstance(temp_c, (int, float)) and temp_c >= 82:
                attr = palette.warn
            else:
                attr = palette.ok
            lbl = str(c.get("label") or f"Core {c.get('core_id', '?')}")
            t_txt = f"{float(temp_c):.1f}°C" if isinstance(temp_c, (int, float)) else "—"
            safe_addstr(win, row_y, col_x, f"{lbl:<9} {t_txt:<7}"[: col_w - 1], attr)
        rows_used = (len(grp_cores) + cols - 1) // cols
        y += min(rows_used, max(0, y_end - y))

    if y < y_end:
        y += 1

    # Logical CPU Load & Frequency Grid
    if y < y_end:
        draw_section_rule(win, y, 1, max(1, width - 2), f"Logical CPUs ({len(cpus)})", palette, "/proc/stat + scaling_cur_freq")
        y += 1
    if cpus and y < y_end:
        cols = max(1, min(4, (width - 4) // 28))
        col_w = max(24, (width - 4) // cols)
        bar_w = max(4, min(10, col_w - 20))
        for idx, cpu in enumerate(cpus):
            row_y = y + (idx // cols)
            if row_y >= y_end:
                break
            cx = 2 + (idx % cols) * col_w
            cid = cpu.get("cpu_id", idx)
            kind = str(cpu.get("kind") or "?").upper()
            k_tag = kind[0] if kind in ("P", "E") else " "
            util = cpu.get("util_pct")
            freq = cpu.get("freq_mhz")
            u_val = float(util) if isinstance(util, (int, float)) else None
            u_txt = f"{u_val:3.0f}%" if u_val is not None else " —%"
            f_txt = f"{int(round(freq)):>4}M" if isinstance(freq, (int, float)) else "   —M"
            prefix = f"c{cid:<2}[{k_tag}] "
            safe_addstr(win, row_y, cx, prefix, palette.badge_p if k_tag == "P" else (palette.badge_e if k_tag == "E" else palette.muted))
            u_attr = palette.crit if (u_val or 0) >= 90 else (palette.warn if (u_val or 0) >= 70 else palette.ok)
            draw_bar(win, row_y, cx + len(prefix), bar_w, u_val, u_attr, palette.muted)
            safe_addstr(win, row_y, cx + len(prefix) + bar_w + 1, f"{u_txt} {f_txt}", palette.normal)
        rows_used = (len(cpus) + cols - 1) // cols
        y += min(rows_used, max(0, y_end - y)) + 1

    # C-State Residency Strip + Fans
    if y < y_end:
        draw_section_rule(win, y, 1, max(1, width - 2), "C-State Residency & Fans", palette, "cpuidle + dell_smm")
        y += 1
    if y < y_end:
        agg = aggregate_cstates(cpus)
        if agg is not None:
            buckets, raw_avg = agg
            c_txt = f"C0:{buckets['C0']:4.1f}%  C1:{buckets['C1']:4.1f}%  C6:{buckets['C6']:4.1f}%  C10:{buckets['C10']:4.1f}%"
            safe_addstr(win, y, 2, c_txt, palette.normal)
            y += 1
            if y < y_end:
                raw_s = "  ".join(f"{k}:{v:.1f}%" for k, v in raw_avg.items())
                safe_addstr(win, y, 2, truncate_middle(f"Kernel states: {raw_s}", max(10, width - 4)), palette.muted)
                y += 1
        else:
            safe_addstr(win, y, 2, "C-State Residency: Sampling cpuidle deltas...", palette.muted)
            y += 1
    if y < y_end:
        safe_addstr(
            win, y, 2,
            f"CPU Fan: {_fmt_fan(readings, deep, 'cpu')}   GPU Fan: {_fmt_fan(readings, deep, 'gpu')}",
            palette.ok,
        )


def render_inspector_view(
    win: Any,
    state: TuiState,
    palette: TuiPalette,
    y_start: int,
    y_end: int,
    width: int,
) -> None:
    """View 3: Live Inspector (scheduler queue, gpu_wake, process table, /proc/<pid> modal)."""
    y = y_start
    if y >= y_end:
        return

    if state.inspect_modal_open:
        pid = state.inspector_selected_pid
        draw_section_rule(
            win, y, 1, max(1, width - 2),
            f"Kernel Inspector · PID {pid if pid is not None else '?'}",
            palette,
            "Esc:Close  r:Refresh  j/k:Scroll",
        )
        y += 1
        lines = build_inspect_lines(state.inspect_payload, pid=pid, loading=state.inspect_loading)
        body_h = max(1, y_end - y)
        max_scroll = max(0, len(lines) - body_h)
        state.inspect_scroll = max(0, min(state.inspect_scroll, max_scroll))
        visible = lines[state.inspect_scroll : state.inspect_scroll + body_h]
        style_map = {
            "section": palette.crimson,
            "ok": palette.ok,
            "warn": palette.warn,
            "crit": palette.crit,
            "muted": palette.muted,
            "normal": palette.normal,
        }
        for s_key, text in visible:
            if y >= y_end:
                break
            safe_addstr(win, y, 1, truncate_middle(text, max(10, width - 2)), style_map.get(s_key, palette.normal))
            y += 1
        return

    deep = state.status_data.get("deep")
    sched = deep.get("scheduler") if isinstance(deep, dict) else None
    cpus = (deep.get("cpus") or []) if isinstance(deep, dict) else []
    procs_raw = (deep.get("processes") or []) if isinstance(deep, dict) else []

    # Header: procs_running, ctxt/s, latest gpu_wake culprit
    pr = sched.get("procs_running") if isinstance(sched, dict) else None
    ctxt = sched.get("ctxt_per_sec") if isinstance(sched, dict) else None
    ctxt_s = f"{ctxt:.1f}" if isinstance(ctxt, (int, float)) else "—"
    sort_lbl = SORT_LABELS.get(state.inspector_sort, state.inspector_sort)
    safe_addstr(
        win, y, 2,
        f"procs_running: {pr if pr is not None else '—'}   ctxt/s: {ctxt_s}   Sort: {sort_lbl}",
        palette.normal,
    )
    wakes = [ev for ev in (state.events or []) if ev.get("category") == "gpu_wake"]
    if width > 65:
        if wakes:
            culp = ((wakes[0].get("data") or {}).get("culprits") or [])
            c_txt = f"{culp[0].get('comm', '?')}({culp[0].get('pid', '?')})" if culp else "unknown"
            safe_addstr(win, y, 52, truncate_middle(f"Last gpu_wake: {c_txt}", width - 54), palette.warn)
        else:
            safe_addstr(win, y, 52, "dGPU: D3cold calm", palette.ok)
    y += 1

    # 16-CPU runnable-thread strip
    if y < y_end:
        safe_addstr(win, y, 2, "RunQ:", palette.muted)
        cx = 8
        show_cpus = cpus if cpus else [{"cpu_id": i, "runnable_threads": None} for i in range(16)]
        for c in show_cpus:
            cid = c.get("cpu_id", 0)
            rt = c.get("runnable_threads")
            if rt is None:
                tok = f"c{cid}:-"
                attr = palette.muted
            elif int(rt) > 1:
                tok = f"c{cid}:{rt}*"
                attr = palette.contended
            elif int(rt) == 1:
                tok = f"c{cid}:1"
                attr = palette.ok
            else:
                tok = f"c{cid}:0"
                attr = palette.muted
            if cx + len(tok) + 1 >= width:
                y += 1
                cx = 8
                if y >= y_end:
                    break
            safe_addstr(win, y, cx, tok, attr)
            cx += len(tok) + 1
        y += 1

    # Filter bar
    if (state.inspector_filtering or state.inspector_filter) and y < y_end:
        cursor = "_" if state.inspector_filtering else ""
        safe_addstr(
            win, y, 2,
            f"Filter (/): {state.inspector_filter}{cursor}   (Enter:Apply  Esc:Clear)",
            palette.accent,
        )
        y += 1

    # Process table header
    if y < y_end:
        draw_section_rule(win, y, 1, max(1, width - 2), "Live Process Table", palette, "/proc/[pid]/stat")
        y += 1
    if y < y_end:
        hdr_line = f"{'PID':>7}  {'COMM':<18} {'ST':<2} {'CPU':>3} {'THR':>4} {'RSS':>9}  CMDLINE"
        safe_addstr(win, y, 1, hdr_line, palette.muted)
        y += 1

    rows = filter_and_sort_tui_processes(procs_raw, state.inspector_filter, state.inspector_sort)
    if not rows:
        state.inspector_selected_idx = 0
        state.inspector_selected_pid = None
        state.scroll_offset = 0
        if y < y_end:
            msg = "No processes match filter." if procs_raw else "Waiting for Tier 2 tasks process snapshot..."
            safe_addstr(win, y, 2, msg, palette.muted)
        return

    body_h = max(1, y_end - y)
    state.inspector_selected_idx = max(0, min(state.inspector_selected_idx, len(rows) - 1))
    if state.inspector_selected_idx < state.scroll_offset:
        state.scroll_offset = state.inspector_selected_idx
    elif state.inspector_selected_idx >= state.scroll_offset + body_h:
        state.scroll_offset = state.inspector_selected_idx - body_h + 1
    state.scroll_offset = max(0, min(state.scroll_offset, max(0, len(rows) - body_h)))

    state.inspector_selected_pid = int(rows[state.inspector_selected_idx]["pid"])
    visible = rows[state.scroll_offset : state.scroll_offset + body_h]
    cmd_w = max(8, width - 52)
    for idx_off, p in enumerate(visible):
        if y >= y_end:
            break
        real_idx = state.scroll_offset + idx_off
        is_sel = real_idx == state.inspector_selected_idx
        pid = int(p.get("pid") or 0)
        comm = str(p.get("comm") or "?")[:18]
        st_c = str(p.get("state") or "?")[:1]
        cpu_id = p.get("cpu_id")
        cpu_s = f"{cpu_id}" if cpu_id is not None else "-"
        thr = int(p.get("threads") or 1)
        rss_s = format_kib(p.get("rss_kib"))
        cmd = truncate_middle(str(p.get("cmdline") or ""), cmd_w)
        line = f"{pid:>7}  {comm:<18} {st_c:<2} {cpu_s:>3} {thr:>4} {rss_s:>9}  {cmd}"
        attr = palette.selected if is_sel else (palette.ok if st_c == "R" else palette.normal)
        if is_sel:
            safe_addstr(win, y, 1, " " * max(1, width - 2), palette.selected)
        safe_addstr(win, y, 1, line, attr)
        y += 1


def render_history_stub_view(
    win: Any,
    _state: TuiState,
    palette: TuiPalette,
    y_start: int,
    y_end: int,
    width: int,
) -> None:
    """View 4 placeholder stub (to be implemented in Phase 3 Run 2)."""
    if y_start < y_end:
        draw_section_rule(win, y_start, 1, max(1, width - 2), "Boot & Process History (90d)", palette, "Phase 3 Run 2")
    if y_start + 2 < y_end:
        safe_addstr(win, y_start + 2, 2, "History browser view coming in Phase 3 Run 2.", palette.muted)
    if y_start + 3 < y_end:
        safe_addstr(win, y_start + 3, 2, "Tip: Use `lsg history boots|procs|trace` CLI for JSON output now.", palette.normal)


def render_events_stub_view(
    win: Any,
    state: TuiState,
    palette: TuiPalette,
    y_start: int,
    y_end: int,
    width: int,
) -> None:
    """View 5 placeholder stub displaying latest event preview."""
    y = y_start
    if y < y_end:
        draw_section_rule(win, y, 1, max(1, width - 2), "Event History Stream", palette, "Phase 3 Run 2")
        y += 2
    if y < y_end and not state.events:
        safe_addstr(win, y, 2, "Full event stream filters coming in Phase 3 Run 2 (no events cached yet).", palette.muted)
        return
    for ev in (state.events or [])[: max(1, y_end - y)]:
        sev = str(ev.get("severity") or "INFO").upper()
        line = f"{format_local_hhmmss(ev.get('ts'))} [{sev:<5}] {str(ev.get('category') or ''):<10} {ev.get('message', '')}"
        safe_addstr(win, y, 2, truncate_middle(line, max(10, width - 4)), severity_attr(palette, sev))
        y += 1
