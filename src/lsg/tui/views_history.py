"""View 4: 90-Day Boot-to-Shutdown Process History & Start-to-End Lifecycle Explorer."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from typing import Any, Callable

from lsg.recovery.tracker import read_boot_id
from lsg.storage.db import Storage
from lsg.tui.theme import TuiPalette, severity_attr
from lsg.tui.widgets import (
    build_sparkline,
    draw_section_rule,
    format_bytes,
    format_bytes_compact,
    format_cpu_ms,
    format_exit_status,
    format_kib,
    format_local_hhmmss,
    format_local_short_dt,
    format_proc_duration,
    render_scrollable_lines,
    safe_addstr,
    supports_utf8,
    truncate_middle,
)

TIME_WINDOWS = ("1h", "24h", "7d", "30d", "90d")
PROCMON_INACTIVE_HINT = (
    "lsg-procmon inactive (run sudo make install-procmon for full fork/exec/exit capture)"
)


@dataclass
class HistoryState:
    loaded: bool = False
    loading_boots: bool = False
    loading_procs: bool = False
    source_mode: str = "daemon"
    error_msg: str = ""
    boots: list[dict[str, Any]] = field(default_factory=list)
    selected_boot_id: str | None = None
    boot_modal_open: bool = False
    boot_modal_idx: int = 0
    time_window: str = "90d"
    search_text: str = ""
    filtering: bool = False
    processes: list[dict[str, Any]] = field(default_factory=list)
    selected_idx: int = 0
    scroll_offset: int = 0
    detail_open: bool = False
    detail_loading: bool = False
    detail_target: tuple[str, int, int | None] | None = None
    detail_payload: dict[str, Any] | None = None
    detail_scroll: int = 0
    detail_child_idx: int = 0
    nav_stack: list[tuple[str, int, int | None]] = field(default_factory=list)


def since_window_to_iso(window_key: str | None, now: datetime | None = None) -> str | None:
    """Convert quick time-window key (1h/24h/7d/30d/90d) into a UTC ISO-8601 string."""
    if not window_key:
        return None
    ref = now or datetime.now(timezone.utc)
    deltas = {
        "1h": timedelta(hours=1),
        "24h": timedelta(hours=24),
        "7d": timedelta(days=7),
        "30d": timedelta(days=30),
        "90d": timedelta(days=90),
    }
    delta = deltas.get(window_key.strip().lower())
    if delta is None:
        return None
    return (ref - delta).isoformat()


def build_history_query_params(
    boot_id: str | None = None,
    search_text: str = "",
    time_window: str | None = "90d",
    limit: int = 200,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build parameters for process_history RPC / Storage.query_process_history."""
    params: dict[str, Any] = {"limit": max(1, min(int(limit), 2000))}
    if boot_id and boot_id != "ALL":
        params["boot_id"] = str(boot_id)
    since_iso = since_window_to_iso(time_window, now=now)
    if since_iso:
        params["since"] = since_iso
    q = (search_text or "").strip()
    if q:
        low = q.lower()
        if low.startswith("pid:") and q[4:].strip().isdigit():
            params["pid"] = int(q[4:].strip())
        elif low.startswith("cgroup:") and q[7:].strip():
            params["cgroup"] = q[7:].strip()
        elif low.startswith("comm:") and q[5:].strip():
            params["comm"] = q[5:].strip()
        elif low.startswith("cmdline:") and q[8:].strip():
            params["cmdline"] = q[8:].strip()
        elif q.isdigit():
            params["pid"] = int(q)
        elif q.endswith((".service", ".scope", ".slice")):
            params["cgroup"] = q
        elif "/" in q or " " in q or "." in q:
            params["cmdline"] = q
        else:
            params["comm"] = q
    return params


def cycle_time_window(current: str) -> str:
    cur = (current or "90d").strip().lower()
    idx = TIME_WINDOWS.index(cur) if cur in TIME_WINDOWS else len(TIME_WINDOWS) - 1
    return TIME_WINDOWS[(idx + 1) % len(TIME_WINDOWS)]


def boot_choice_ids(boots: list[dict[str, Any]]) -> list[str | None]:
    choices: list[str | None] = [None]
    for b in boots:
        bid = str(b.get("boot_id") or "").strip()
        if bid and bid not in choices:
            choices.append(bid)
    return choices


def cycle_boot_selection(current_boot_id: str | None, boots: list[dict[str, Any]]) -> str | None:
    choices = boot_choice_ids(boots)
    if len(choices) <= 1:
        return None
    if current_boot_id in choices:
        idx = (choices.index(current_boot_id) + 1) % len(choices)
    else:
        idx = 1
    return choices[idx]


def format_boot_subheader(
    selected_boot_id: str | None,
    boots: list[dict[str, Any]],
    current_boot_id: str | None = None,
    utf8: bool | None = None,
) -> str:
    """Format sub-header summary for the selected boot session or All Boots (90d)."""
    use_utf8 = supports_utf8() if utf8 is None else utf8
    arrow = "→" if use_utf8 else "->"
    if selected_boot_id is None:
        total_procs = sum(int(b.get("process_count") or 0) for b in boots)
        return f"Boot: All Boots (90d) | {len(boots)} boots | {total_procs} procs"

    boot_map = {str(b.get("boot_id") or ""): b for b in boots if b.get("boot_id")}
    b = boot_map.get(str(selected_boot_id))
    if b is None:
        return f"Boot: {str(selected_boot_id)[:12]} | — {arrow} — | unknown | 0 procs"

    bid = str(b.get("boot_id") or "")
    short_id = bid[:12] if bid else "unknown"
    start_s = format_local_short_dt(b.get("started_at"))
    ended_at = b.get("ended_at")
    end_s = format_local_short_dt(ended_at) if ended_at else "ACTIVE"
    clean = bool(b.get("clean_shutdown", False))
    if clean:
        clean_s = "clean"
    elif not ended_at and (not current_boot_id or bid == current_boot_id):
        clean_s = "active"
    else:
        clean_s = "unclean"
    n_procs = int(b.get("process_count") or 0)
    return f"Boot: {short_id} | {start_s} {arrow} {end_s} | {clean_s} | {n_procs} procs"


def _open_storage(db_path: Path | None = None) -> Storage:
    return Storage(db_path) if db_path is not None else Storage()


def fetch_boot_sessions(
    query_fn: Callable[[str, dict[str, Any] | None, float], dict[str, Any] | None] | None,
    limit: int = 30,
    offline: bool = False,
    db_path: Path | None = None,
) -> tuple[list[dict[str, Any]], str, str]:
    """Fetch boot_sessions from daemon RPC or read-only Storage fallback."""
    if not offline and query_fn is not None:
        try:
            resp = query_fn("boot_sessions", {"limit": int(limit)}, 2.5)
        except Exception as exc:
            resp = None
            err = str(exc)
        else:
            err = ""
        if isinstance(resp, dict):
            if resp.get("ok"):
                return list(resp.get("boot_sessions") or []), "daemon", ""
            return [], "daemon", str(resp.get("error") or "boot_sessions failed")
        if err:
            # Fall through to Storage if socket query failed
            pass

    try:
        with _open_storage(db_path) as st:
            return st.list_boot_sessions(limit=limit), "sqlite", ""
    except (sqlite3.Error, OSError) as exc:
        return [], "sqlite", str(exc)


def fetch_process_history(
    query_fn: Callable[[str, dict[str, Any] | None, float], dict[str, Any] | None] | None,
    params: dict[str, Any],
    offline: bool = False,
    db_path: Path | None = None,
) -> tuple[list[dict[str, Any]], str, str]:
    """Fetch process_history from daemon RPC or read-only Storage fallback."""
    if not offline and query_fn is not None:
        try:
            resp = query_fn("process_history", params, 3.0)
        except Exception:
            resp = None
        if isinstance(resp, dict):
            if resp.get("ok"):
                return list(resp.get("processes") or []), "daemon", ""
            return [], "daemon", str(resp.get("error") or "process_history failed")

    try:
        with _open_storage(db_path) as st:
            procs = st.query_process_history(
                boot_id=params.get("boot_id"),
                comm=params.get("comm"),
                cmdline=params.get("cmdline"),
                cgroup=params.get("cgroup"),
                pid=params.get("pid"),
                since=params.get("since"),
                until=params.get("until"),
                limit=int(params.get("limit", 200)),
            )
            return procs, "sqlite", ""
    except (sqlite3.Error, OSError) as exc:
        return [], "sqlite", str(exc)


def fetch_process_timeline(
    query_fn: Callable[[str, dict[str, Any] | None, float], dict[str, Any] | None] | None,
    boot_id: str | None,
    pid: int,
    start_ticks: int | None = None,
    offline: bool = False,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Fetch process_timeline from daemon RPC or read-only Storage fallback."""
    payload: dict[str, Any] = {"pid": int(pid)}
    if boot_id:
        payload["boot_id"] = str(boot_id)
    if start_ticks is not None:
        payload["start_ticks"] = int(start_ticks)

    if not offline and query_fn is not None:
        try:
            resp = query_fn("process_timeline", payload, 3.0)
        except Exception:
            resp = None
        if isinstance(resp, dict):
            return resp

    eff_boot = str(boot_id) if boot_id else read_boot_id()
    try:
        with _open_storage(db_path) as st:
            tl = st.get_process_timeline(eff_boot, int(pid), start_ticks)
    except (sqlite3.Error, OSError) as exc:
        return {"ok": False, "pid": int(pid), "boot_id": eff_boot, "error": str(exc)}

    if tl is None:
        return {
            "ok": False,
            "error": "process instance not found",
            "boot_id": eff_boot,
            "pid": int(pid),
        }
    return {"ok": True, "boot_id": eff_boot, "pid": int(pid), **tl}


def build_timeline_lines(
    resp: dict[str, Any] | None,
    pid: int | None = None,
    loading: bool = False,
    selected_child_idx: int = 0,
    width: int = 80,
    utf8: bool | None = None,
) -> list[tuple[str, str]]:
    """Build scrollable (style_key, text) rows for the Start-to-End Lifecycle Detail View."""
    if loading and resp is None:
        return [("muted", f"Loading process_timeline for PID {pid if pid is not None else '?'}...")]
    if resp is None:
        return [
            ("warn", f"PID {pid if pid is not None else '?'}: Timeline unavailable."),
            ("muted", "Press Esc to return or r to retry."),
        ]
    if not resp.get("ok") or not isinstance(resp.get("instance"), dict):
        err = str(resp.get("error") or "process instance not found")
        target = resp.get("pid", pid if pid is not None else "?")
        return [
            ("crit", f"PID {target}: {err}"),
            ("muted", "Press Esc to return to Process History or Backspace to go back."),
        ]

    use_utf8 = supports_utf8() if utf8 is None else utf8
    arrow = "→" if use_utf8 else "->"
    inst = resp["instance"]
    p_id = inst.get("pid", pid or "?")
    s_ticks = inst.get("start_ticks", "?")
    b_id = str(inst.get("boot_id") or resp.get("boot_id") or "—")
    comm = str(inst.get("comm") or "?")
    ex_txt, ex_st = format_exit_status(inst.get("exit_code"), inst.get("ended_at"))
    ex_label = "Running" if ex_txt == "RUN" else f"exit_code={ex_txt}"
    ex_style = "ok" if ex_st == "OK" else ("warn" if ex_st == "WARN" else ("crit" if ex_st == "CRIT" else "muted"))
    start_s = format_local_short_dt(inst.get("started_at"))
    end_s = format_local_short_dt(inst.get("ended_at")) if inst.get("ended_at") else "Running"
    dur_s = format_proc_duration(inst.get("started_at"), inst.get("ended_at"))

    def _v(x: Any) -> str:
        return "—" if x is None or x == "" else str(x)

    lines: list[tuple[str, str]] = [
        ("section", "IDENTITY & EXIT (boot_id · pid · start_ticks)"),
        ("normal", f"  Comm: {comm}   PID: {p_id}   PPID: {_v(inst.get('ppid'))}   UID: {_v(inst.get('uid'))}   Ticks: {s_ticks}"),
        ("muted", f"  Boot ID: {b_id}"),
        ("normal", f"  Exe: {_v(inst.get('exe'))}"),
        ("normal", f"  Cmdline: {_v(inst.get('cmdline'))}"),
        ("muted", f"  CGroup Unit: {_v(inst.get('cgroup_unit'))}"),
        ("normal", f"  Lifetime: {start_s} {arrow} {end_s}   Duration: {dur_s}"),
        (ex_style, f"  Exit: {ex_label}"),
        (
            "normal",
            f"  Counters: Peak RSS {format_kib(inst.get('peak_rss_kib'))}   "
            f"Threads {_v(inst.get('thread_peak'))}   "
            f"CPU {format_cpu_ms(inst.get('cpu_user_ms'), inst.get('cpu_sys_ms'))}   "
            f"I/O {format_bytes(inst.get('io_read_bytes'))}/{format_bytes(inst.get('io_write_bytes'))}",
        ),
    ]

    # Lineage Jump section
    lines.append(("section", "LINEAGE JUMP ([p] Parent · [1..9] / Tab+Enter Child · Backspace Back)"))
    parent = resp.get("parent")
    if isinstance(parent, dict):
        p_ex, _ = format_exit_status(parent.get("exit_code"), parent.get("ended_at"))
        lines.append(
            (
                "accent",
                f"  [p] Parent: {parent.get('comm', '?')} (PID {parent.get('pid', '?')} · ticks {parent.get('start_ticks', '?')} · {p_ex})",
            )
        )
    else:
        ppid = inst.get("ppid")
        lines.append(("muted", f"  Parent: PID {ppid} (not in ledger)" if ppid else "  Parent: —"))

    children = resp.get("children") or []
    if not children:
        lines.append(("muted", "  Children: No child processes spawned during this lifetime."))
    else:
        clamped_c = max(0, min(selected_child_idx, len(children) - 1))
        for idx, ch in enumerate(children):
            cex, cex_st = format_exit_status(ch.get("exit_code"), ch.get("ended_at"))
            cdur = format_proc_duration(ch.get("started_at"), ch.get("ended_at"))
            tag = f"[{idx + 1}]" if idx < 9 else f"({idx + 1})"
            marker = ">" if idx == clamped_c else " "
            row_txt = f" {marker}{tag} {ch.get('comm', '?')} (PID {ch.get('pid', '?')} · exit {cex} · {cdur})"
            if idx == clamped_c:
                style = "selected"
            elif cex_st == "CRIT":
                style = "crit"
            elif cex_st == "WARN":
                style = "warn"
            else:
                style = "steel"
            lines.append((style, row_txt))

    # Resource Sparkline section
    samples = resp.get("samples") or []
    lines.append(("section", f"RESOURCE SPARKLINE (process_samples · {len(samples)} checkpoint(s))"))
    if not samples:
        lines.append(("muted", "  No 60s checkpoint samples recorded (sub-second lifetime or below delta threshold)."))
    else:
        spark_w = max(8, min(36, width - 50))
        rss_vals = [float(s["rss_kib"]) for s in samples if isinstance(s.get("rss_kib"), (int, float))]
        cpu_vals = [float(s["cpu_pct"]) for s in samples if isinstance(s.get("cpu_pct"), (int, float))]
        if rss_vals:
            rss_spark = build_sparkline(
                rss_vals,
                min_val=0.0,
                max_val=max(1.0, max(rss_vals)),
                width=spark_w,
                utf8=use_utf8,
            )
            lines.append(
                (
                    "steel",
                    f"  RSS : {rss_spark}  min {format_kib(min(rss_vals))} · last {format_kib(rss_vals[-1])} · peak {format_kib(max(rss_vals))}",
                )
            )
        else:
            lines.append(("muted", "  RSS : — (no RSS checkpoint samples)"))
        if cpu_vals:
            cpu_spark = build_sparkline(
                cpu_vals,
                min_val=0.0,
                max_val=max(100.0, max(cpu_vals)),
                width=spark_w,
                utf8=use_utf8,
            )
            lines.append(
                (
                    "crimson",
                    f"  CPU%: {cpu_spark}  min {min(cpu_vals):.1f}% · last {cpu_vals[-1]:.1f}% · peak {max(cpu_vals):.1f}%",
                )
            )
        else:
            lines.append(("muted", "  CPU%: — (no CPU% checkpoint samples)"))
        if len(samples) == 1:
            lines.append(("muted", f"  Single 60s checkpoint at {format_local_short_dt(samples[0].get('ts'))}."))

    # Overlapping System Events section
    ov_events = resp.get("overlapping_events") or []
    lines.append(("section", f"OVERLAPPING SYSTEM EVENTS ({len(ov_events)})"))
    if not ov_events:
        lines.append(("muted", "  No overlapping system events occurred during this process lifetime."))
    else:
        for ev in ov_events:
            cat = str(ev.get("category") or "")
            sev = str(ev.get("severity") or "INFO").upper()
            if cat == "gpu_wake":
                ev_style = "warn"
            elif sev in ("CRIT", "CRITICAL", "ERROR"):
                ev_style = "crit"
            elif sev in ("WARN", "WARNING") or cat == "threshold":
                ev_style = "warn"
            else:
                ev_style = "normal"
            ts_s = format_local_short_dt(ev.get("ts"))
            msg = str(ev.get("message") or "")
            lines.append((ev_style, f"  {ts_s} [{sev:<5}] {cat:<10} {msg}"))
            if cat == "gpu_wake":
                culprits = (ev.get("data") or {}).get("culprits") or []
                if culprits:
                    c_str = ", ".join(
                        f"{c.get('comm') or c.get('name') or '?'}(PID {c.get('pid', '?')})"
                        for c in culprits[:4]
                    )
                    lines.append(("warn", f"    gpu_wake culprits: {c_str}"))

    return lines


def _render_boot_modal(
    win: Any,
    hist: HistoryState,
    current_boot_id: str | None,
    palette: TuiPalette,
    y_start: int,
    y_end: int,
    width: int,
) -> None:
    y = y_start
    if y < y_end:
        draw_section_rule(
            win, y, 1, max(1, width - 2),
            "Select Boot Session (90d)",
            palette,
            "j/k:Move  Enter:Select  Esc:Close",
        )
        y += 1
    choices = boot_choice_ids(hist.boots)
    hist.boot_modal_idx = max(0, min(hist.boot_modal_idx, len(choices) - 1))
    boot_map = {str(b.get("boot_id") or ""): b for b in hist.boots if b.get("boot_id")}
    arrow = "→" if supports_utf8() else "->"

    rows: list[tuple[str, str]] = []
    for idx, bid in enumerate(choices):
        marker = ">" if idx == hist.boot_modal_idx else " "
        if bid is None:
            total = sum(int(b.get("process_count") or 0) for b in hist.boots)
            txt = f" {marker} All Boots (90d)  |  {len(hist.boots)} boots  |  {total} procs"
        else:
            b = boot_map.get(bid, {})
            start_s = format_local_short_dt(b.get("started_at"))
            end_s = format_local_short_dt(b.get("ended_at")) if b.get("ended_at") else "ACTIVE"
            clean = bool(b.get("clean_shutdown", False))
            if clean:
                st_s = "clean"
            elif not b.get("ended_at") and (not current_boot_id or bid == current_boot_id):
                st_s = "active"
            else:
                st_s = "unclean"
            n_p = int(b.get("process_count") or 0)
            kern = str(b.get("kernel") or "")
            tag = " [CUR]" if current_boot_id and bid == current_boot_id else ""
            txt = f" {marker} {bid[:12]}{tag}  |  {start_s} {arrow} {end_s}  |  {st_s:<7}  |  {n_p:>4} procs  {kern}"
        style = "selected" if idx == hist.boot_modal_idx else ("accent" if bid == hist.selected_boot_id else "normal")
        rows.append((style, txt))

    body_h = max(1, y_end - y)
    scroll = max(0, hist.boot_modal_idx - body_h + 1)
    render_scrollable_lines(win, rows, scroll, palette, y, y_end, width)


def render_history_view(
    win: Any,
    state: Any,
    palette: TuiPalette,
    y_start: int,
    y_end: int,
    width: int,
) -> None:
    """View 4: 90-Day Boot-to-Shutdown Process History & Lifecycle Detail View."""
    y = y_start
    if y >= y_end:
        return

    hist: HistoryState = state.history
    current_boot_id = state.status_data.get("boot_id") if isinstance(state.status_data, dict) else None
    procmon_connected = bool(state.status_data.get("procmon_connected", False)) if isinstance(state.status_data, dict) else False

    # Start-to-End Lifecycle Detail View
    if hist.detail_open:
        pid = hist.detail_target[1] if hist.detail_target else "?"
        stack_note = f"  Back({len(hist.nav_stack)})" if hist.nav_stack else ""
        draw_section_rule(
            win, y, 1, max(1, width - 2),
            f"Process Lifecycle · PID {pid}{stack_note}",
            palette,
            "Esc:Back to List  p:Parent  1-9:Child  Bksp:Pop",
        )
        y += 1
        lines = build_timeline_lines(
            hist.detail_payload,
            pid=pid if isinstance(pid, int) else None,
            loading=hist.detail_loading,
            selected_child_idx=hist.detail_child_idx,
            width=width,
        )
        hist.detail_scroll = render_scrollable_lines(
            win, lines, hist.detail_scroll, palette, y, y_end, width
        )
        return

    # Boot Session Picker Modal (Shift+B)
    if hist.boot_modal_open:
        _render_boot_modal(win, hist, current_boot_id, palette, y, y_end, width)
        return

    # Compact procmon hint (only when procmon_connected is False and not offline)
    if not state.offline and not procmon_connected and y < y_end:
        safe_addstr(win, y, 2, PROCMON_INACTIVE_HINT, palette.warn)
        y += 1

    # Sub-header: Boot selection + source tag
    if y < y_end:
        boot_txt = format_boot_subheader(hist.selected_boot_id, hist.boots, current_boot_id=current_boot_id)
        src_tag = "SQLite RO" if (state.offline or hist.source_mode == "sqlite") else "Daemon RPC"
        safe_addstr(win, y, 2, truncate_middle(boot_txt, max(16, width - 16)), palette.normal)
        if width >= 30:
            safe_addstr(win, y, max(2, width - len(src_tag) - 2), src_tag, palette.steel if "SQLite" in src_tag else palette.muted)
        y += 1

    # Filter & Time-Window controls line
    if y < y_end:
        cursor = "_" if hist.filtering else ""
        filt_txt = f"{hist.search_text}{cursor}" if (hist.filtering or hist.search_text) else "(press / to filter)"
        ctrl_txt = f"Window [t]: {hist.time_window}   Filter [/]: {filt_txt}   Boot [b/B]"
        attr = palette.accent if hist.filtering else palette.muted
        safe_addstr(win, y, 2, truncate_middle(ctrl_txt, max(10, width - 4)), attr)
        y += 1

    # Process History Table header
    if y < y_end:
        cnt_lbl = f"{len(hist.processes)} procs" + (" (loading...)" if hist.loading_procs else "")
        draw_section_rule(win, y, 1, max(1, width - 2), "Process History Ledger (90d)", palette, cnt_lbl)
        y += 1

    wide = width >= 96
    comm_w = 18 if wide else 12
    start_w = 14 if wide else 8
    if y < y_end:
        hdr = (
            f"{'PID':>7} {'COMM':<{comm_w}} {'STARTED':<{start_w}} "
            f"{'DUR':>7} {'EXIT':>4} {'PEAK RSS':>9} {'CPU':>6} I/O"
        )
        safe_addstr(win, y, 1, hdr, palette.muted)
        y += 1

    if hist.error_msg and not hist.processes:
        if y < y_end:
            safe_addstr(win, y, 2, truncate_middle(f"History error: {hist.error_msg}", max(10, width - 4)), palette.warn)
        return

    rows = hist.processes
    if not rows:
        hist.selected_idx = 0
        hist.scroll_offset = 0
        if y < y_end:
            msg = "Loading process history..." if hist.loading_procs else "No process instances match current boot/time/search filters."
            safe_addstr(win, y, 2, msg, palette.muted)
        return

    body_h = max(1, y_end - y)
    hist.selected_idx = max(0, min(hist.selected_idx, len(rows) - 1))
    if hist.selected_idx < hist.scroll_offset:
        hist.scroll_offset = hist.selected_idx
    elif hist.selected_idx >= hist.scroll_offset + body_h:
        hist.scroll_offset = hist.selected_idx - body_h + 1
    hist.scroll_offset = max(0, min(hist.scroll_offset, max(0, len(rows) - body_h)))

    for idx_off, proc in enumerate(rows[hist.scroll_offset : hist.scroll_offset + body_h]):
        if y >= y_end:
            break
        real_idx = hist.scroll_offset + idx_off
        is_sel = real_idx == hist.selected_idx
        pid = int(proc.get("pid") or 0)
        comm = truncate_middle(str(proc.get("comm") or "?"), comm_w)
        st_raw = proc.get("started_at")
        st_s = format_local_short_dt(st_raw) if wide else format_local_hhmmss(st_raw)
        dur_s = truncate_middle(format_proc_duration(proc.get("started_at"), proc.get("ended_at")), 7)
        ex_txt, ex_st = format_exit_status(proc.get("exit_code"), proc.get("ended_at"))
        rss_s = format_kib(proc.get("peak_rss_kib"))
        cpu_s = format_cpu_ms(proc.get("cpu_user_ms"), proc.get("cpu_sys_ms"))
        r_b = proc.get("io_read_bytes")
        w_b = proc.get("io_write_bytes")
        io_s = "—" if (r_b is None and w_b is None) else f"{format_bytes_compact(r_b)}/{format_bytes_compact(w_b)}"

        left_part = f"{pid:>7} {comm:<{comm_w}} {st_s:<{start_w}} {dur_s:>7} "
        exit_part = f"{ex_txt:>4}"
        right_part = f" {rss_s:>9} {cpu_s:>6} {io_s}"

        if is_sel:
            safe_addstr(win, y, 1, " " * max(1, width - 2), palette.selected)
            safe_addstr(win, y, 1, left_part + exit_part + right_part, palette.selected)
        else:
            safe_addstr(win, y, 1, left_part, palette.normal)
            ex_x = 1 + len(left_part)
            safe_addstr(win, y, ex_x, exit_part, severity_attr(palette, ex_st))
            safe_addstr(win, y, ex_x + len(exit_part), right_part, palette.normal)
        y += 1
