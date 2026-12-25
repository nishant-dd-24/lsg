"""View 5: Filterable Events Log & On-Demand Active Workloads Summary."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import sqlite3
from typing import Any, Callable

from lsg.storage.db import Storage
from lsg.tui.theme import TuiPalette, severity_attr
from lsg.tui.widgets import (
    draw_section_rule,
    format_local_hhmmss,
    format_local_short_dt,
    safe_addstr,
    truncate_middle,
)

EVENT_CATEGORIES = ("ALL", "gpu_wake", "threshold", "daemon", "recovery")


@dataclass
class EventsState:
    loaded: bool = False
    loading_events: bool = False
    loading_workloads: bool = False
    workloads_loaded: bool = False
    source_mode: str = "daemon"
    error_msg: str = ""
    category_filter: str = "ALL"
    events: list[dict[str, Any]] = field(default_factory=list)
    selected_idx: int = 0
    scroll_offset: int = 0
    workloads: dict[str, Any] = field(default_factory=dict)


def cycle_event_category(current: str) -> str:
    """Cycle category filter: ALL -> gpu_wake -> threshold -> daemon -> recovery -> ALL."""
    cur = (current or "ALL").strip()
    for idx, cat in enumerate(EVENT_CATEGORIES):
        if cat.lower() == cur.lower():
            return EVENT_CATEGORIES[(idx + 1) % len(EVENT_CATEGORIES)]
    return EVENT_CATEGORIES[0]


def filter_events_by_category(events: list[dict[str, Any]], category: str) -> list[dict[str, Any]]:
    """Filter event dicts by category ('ALL' returns all events)."""
    cat = (category or "ALL").strip()
    if not cat or cat.upper() == "ALL":
        return list(events)
    low = cat.lower()
    return [ev for ev in events if str(ev.get("category") or "").strip().lower() == low]


def format_gpu_wake_culprits(
    event: dict[str, Any],
    all_events: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Build expanded culprit detail lines for a selected gpu_wake event."""
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    started_at = str(data.get("started_at") or "")
    sleep_dur: Any = None
    if started_at and all_events:
        for ev in all_events:
            if ev.get("category") == "gpu_sleep" and isinstance(ev.get("data"), dict):
                if str(ev["data"].get("started_at") or "") == started_at:
                    sleep_dur = ev["data"].get("active_duration_sec")
                    break

    dur_note = f"active {sleep_dur}s" if isinstance(sleep_dur, (int, float)) else "open/unclosed"
    culprits = data.get("culprits") if isinstance(data.get("culprits"), list) else []
    if not culprits:
        return [f"gpu_wake ({dur_note}): No culprit fd/process captured at wake time."]

    lines: list[str] = []
    for idx, c in enumerate(culprits):
        if not isinstance(c, dict):
            continue
        pid = c.get("pid", "?")
        name = c.get("comm") or c.get("name") or "unknown"
        parts = [f"PID {pid} {name}"]
        if c.get("type"):
            parts.append(f"type={c['type']}")
        if c.get("vram_mib") is not None:
            parts.append(f"VRAM={c['vram_mib']} MiB")
        if c.get("devices"):
            parts.append("dev=" + ",".join(str(d) for d in c["devices"]))
        if c.get("sources"):
            parts.append("src=" + ",".join(str(s) for s in c["sources"]))
        if c.get("cmdline"):
            parts.append(f"cmd={c['cmdline']}")
        prefix = f"Culprit ({dur_note}): " if idx == 0 else "         "
        lines.append(prefix + " | ".join(parts))
    return lines or [f"gpu_wake ({dur_note}): No culprit details recorded."]


def fetch_events_log(
    query_fn: Callable[[str, dict[str, Any] | None, float], dict[str, Any] | None] | None,
    limit: int = 100,
    offline: bool = False,
    db_path: Path | None = None,
) -> tuple[list[dict[str, Any]], str, str]:
    """Fetch recent events via daemon RPC or read-only Storage fallback."""
    clamped = max(1, min(int(limit), 1000))
    if not offline and query_fn is not None:
        try:
            resp = query_fn("events", {"limit": clamped}, 2.5)
        except Exception:
            resp = None
        if isinstance(resp, dict):
            if resp.get("ok"):
                return list(resp.get("events") or []), "daemon", ""
            return [], "daemon", str(resp.get("error") or "events query failed")

    try:
        st = Storage(db_path) if db_path is not None else Storage()
        with st:
            return st.recent_events(limit=clamped), "sqlite", ""
    except (sqlite3.Error, OSError) as exc:
        return [], "sqlite", str(exc)


def _format_workloads_lines(
    workloads: dict[str, Any],
    readings: dict[str, Any],
    loading: bool = False,
    loaded: bool = False,
) -> list[tuple[str, str]]:
    if loading and not loaded:
        return [("muted", "Loading on-demand workloads (Ollama, GPU processes, Docker, VMs)...")]

    lines: list[tuple[str, str]] = []

    # 1. Ollama models
    models = workloads.get("ollama_models") if isinstance(workloads, dict) else None
    models = models if isinstance(models, list) else []
    if models:
        m_txt = ", ".join(f"{m.get('name', '?')} ({m.get('vram_mib', 0)} MiB)" for m in models)
        lines.append(("crimson", f"Ollama    : {len(models)} loaded — {m_txt}"))
    else:
        lines.append(("muted", "Ollama    : No models loaded in VRAM"))

    # 2. Active GPU processes
    gpu_proc_r = readings.get("gpu.processes") if isinstance(readings, dict) else None
    gpu_temp_r = readings.get("gpu.temp_c") if isinstance(readings, dict) else None
    gpu_procs = (gpu_proc_r.get("value") if isinstance(gpu_proc_r, dict) else None) or []
    gpu_st = str(gpu_temp_r.get("status") or "").upper() if isinstance(gpu_temp_r, dict) else ""
    if gpu_procs:
        gp_txt = ", ".join(
            f"{p.get('name', '?')}(PID {p.get('pid', '?')}, {p.get('type', '?')}, {p.get('mib', 0)} MiB)"
            for p in gpu_procs
        )
        lines.append(("warn", f"GPU Procs : {len(gpu_procs)} active — {gp_txt}"))
    elif gpu_st == "SUSPENDED":
        lines.append(("steel", "GPU Procs : None (dGPU suspended in D3cold)"))
    else:
        lines.append(("muted", "GPU Procs : None active"))

    # 3. Docker containers
    dk = workloads.get("docker") if isinstance(workloads, dict) else None
    dk = dk if isinstance(dk, dict) else {}
    if not dk.get("available"):
        lines.append(("muted", "Docker    : Inactive / unavailable"))
    else:
        containers = dk.get("containers") or []
        if containers:
            c_txt = ", ".join(f"{c.get('name', '?')} [{c.get('status', '?')}]" for c in containers)
            lines.append(("ok", f"Docker    : {len(containers)} running — {c_txt}"))
        else:
            lines.append(("muted", "Docker    : Active (0 running containers)"))

    # 4. Virtual machines
    vms = workloads.get("vms") if isinstance(workloads, dict) else None
    vms = vms if isinstance(vms, list) else []
    if vms:
        v_txt = ", ".join(
            f"{v['name']} ({v['kind']}, PID {v['pid']})" if v.get("pid") else f"{v['name']} ({v['kind']}, {v['state']})"
            for v in vms
        )
        active = sum(v["state"] != "off" for v in vms)
        lines.append(("ok" if active else "muted", f"VMs       : {active} running, {len(vms) - active} off — {v_txt}"))
    else:
        lines.append(("muted", "VMs       : None running"))

    return lines


def render_events_view(
    win: Any,
    state: Any,
    palette: TuiPalette,
    y_start: int,
    y_end: int,
    width: int,
) -> None:
    """View 5: Top Pane Filterable Events Log + Bottom Pane Active Workloads Summary."""
    avail_h = max(0, y_end - y_start)
    if avail_h <= 0:
        return

    ev_state: EventsState = state.events_view
    # Prefer View 5's 100-limit events list once loaded; fallback to live state.events
    raw_events = ev_state.events if (ev_state.loaded or ev_state.events) else (state.events or [])
    filtered = filter_events_by_category(raw_events, ev_state.category_filter)

    # Split vertical space: Top Pane (Events) | Bottom Pane (Workloads)
    bottom_h = min(6, max(4, avail_h // 3)) if avail_h >= 10 else min(3, max(0, avail_h - 4))
    top_end = y_end - bottom_h
    y = y_start

    # Top Pane Header + Category Filter Strip
    if y < top_end:
        src_lbl = "SQLite RO" if (state.offline or ev_state.source_mode == "sqlite") else "Daemon RPC"
        draw_section_rule(
            win, y, 1, max(1, width - 2),
            "Events Log",
            palette,
            f"{len(filtered)}/{len(raw_events)}, {src_lbl}",
        )
        y += 1
    if y < top_end:
        flt_line = f"Filter [f]: {ev_state.category_filter}   (ALL -> gpu_wake -> threshold -> daemon -> recovery)"
        safe_addstr(win, y, 2, truncate_middle(flt_line, max(10, width - 4)), palette.accent)
        y += 1

    wide = width >= 96
    ts_w = 14 if wide else 8
    cat_w = 10
    met_w = 18 if wide else 12
    if y < top_end:
        hdr = f"{'TIME':<{ts_w}} {'SEV':<5} {'CATEGORY':<{cat_w}} {'METRIC':<{met_w}} MESSAGE"
        safe_addstr(win, y, 1, hdr, palette.muted)
        y += 1

    # Determine selected event & whether we reserve culprit detail lines
    if filtered:
        ev_state.selected_idx = max(0, min(ev_state.selected_idx, len(filtered) - 1))
        sel_ev = filtered[ev_state.selected_idx]
        culprit_lines = format_gpu_wake_culprits(sel_ev, raw_events) if sel_ev.get("category") == "gpu_wake" else []
    else:
        ev_state.selected_idx = 0
        ev_state.scroll_offset = 0
        culprit_lines = []

    culprit_h = min(len(culprit_lines), max(1, (top_end - y) // 3)) if (culprit_lines and top_end - y >= 3) else 0
    list_end = max(y, top_end - culprit_h)

    if ev_state.error_msg and not filtered:
        if y < list_end:
            safe_addstr(win, y, 2, truncate_middle(f"Events error: {ev_state.error_msg}", max(10, width - 4)), palette.warn)
    elif not filtered:
        if y < list_end:
            msg = "Loading events..." if ev_state.loading_events else f"No events matching category '{ev_state.category_filter}'."
            safe_addstr(win, y, 2, msg, palette.muted)
    else:
        body_h = max(1, list_end - y)
        if ev_state.selected_idx < ev_state.scroll_offset:
            ev_state.scroll_offset = ev_state.selected_idx
        elif ev_state.selected_idx >= ev_state.scroll_offset + body_h:
            ev_state.scroll_offset = ev_state.selected_idx - body_h + 1
        ev_state.scroll_offset = max(0, min(ev_state.scroll_offset, max(0, len(filtered) - body_h)))

        msg_w = max(8, width - (ts_w + 1 + 7 + 1 + cat_w + 1 + met_w + 4))
        for idx_off, ev in enumerate(filtered[ev_state.scroll_offset : ev_state.scroll_offset + body_h]):
            if y >= list_end:
                break
            real_idx = ev_state.scroll_offset + idx_off
            is_sel = real_idx == ev_state.selected_idx
            ts_raw = ev.get("ts")
            ts_s = format_local_short_dt(ts_raw) if wide else format_local_hhmmss(ts_raw)
            sev = str(ev.get("severity") or "INFO").upper()
            sev_tag = f"[{sev[:5]:<5}]"
            cat_s = truncate_middle(str(ev.get("category") or "—"), cat_w)
            met_s = truncate_middle(str(ev.get("metric") or "—"), met_w)
            msg_s = truncate_middle(str(ev.get("message") or ""), msg_w)

            prefix = f"{ts_s:<{ts_w}} "
            suffix = f" {cat_s:<{cat_w}} {met_s:<{met_w}} {msg_s}"
            if is_sel:
                safe_addstr(win, y, 1, " " * max(1, width - 2), palette.selected)
                safe_addstr(win, y, 1, prefix + sev_tag + suffix, palette.selected)
            else:
                safe_addstr(win, y, 1, prefix, palette.muted)
                sev_x = 1 + len(prefix)
                safe_addstr(win, y, sev_x, sev_tag, severity_attr(palette, sev))
                row_attr = palette.warn if str(ev.get("category") or "") == "gpu_wake" else palette.normal
                safe_addstr(win, y, sev_x + len(sev_tag), suffix, row_attr)
            y += 1

    # Expanded gpu_wake culprit details when a gpu_wake event is selected
    if culprit_h > 0:
        cy = list_end
        for cline in culprit_lines[:culprit_h]:
            if cy >= top_end:
                break
            safe_addstr(win, cy, 2, truncate_middle(cline, max(10, width - 4)), palette.warn)
            cy += 1

    # Bottom Pane: On-Demand Active Workloads Summary
    if bottom_h >= 2 and top_end < y_end:
        by = top_end
        sub_lbl = "refreshing..." if ev_state.loading_workloads else "on-demand (r:Refresh)"
        draw_section_rule(win, by, 1, max(1, width - 2), "Active Workloads Summary", palette, sub_lbl)
        by += 1
        readings = state.status_data.get("readings") if isinstance(state.status_data, dict) else {}
        w_lines = _format_workloads_lines(
            ev_state.workloads,
            readings or {},
            loading=ev_state.loading_workloads,
            loaded=ev_state.workloads_loaded,
        )
        style_map = {
            "crimson": palette.crimson,
            "warn": palette.warn,
            "ok": palette.ok,
            "steel": palette.steel,
            "muted": palette.muted,
            "normal": palette.normal,
        }
        for s_key, line in w_lines:
            if by >= y_end:
                break
            safe_addstr(win, by, 2, truncate_middle(line, max(10, width - 4)), style_map.get(s_key, palette.normal))
            by += 1
