"""Reusable curses drawing primitives and pure formatting helpers for LSG TUI."""
from __future__ import annotations

import curses
from datetime import datetime
import locale
import sys
from typing import Any, Sequence

from lsg.tui.theme import TuiPalette, severity_attr

VIEW_TABS = (
    ("1", "overview", "Overview"),
    ("2", "hardware", "Hardware"),
    ("3", "inspector", "Inspector"),
    ("4", "history", "History"),
    ("5", "events", "Events"),
)

UNICODE_SPARK_BARS = "▁▂▃▄▅▆▇█"
ASCII_SPARK_BARS = "_.-:=+*#"


def supports_utf8() -> bool:
    """Return True if the active terminal encoding supports UTF-8 block glyphs."""
    enc = getattr(sys.stdout, "encoding", None) or locale.getpreferredencoding(False) or ""
    return "UTF-8" in enc.upper() or "UTF8" in enc.upper()


def format_bytes(val: Any) -> str:
    if not isinstance(val, (int, float)) or val < 0:
        return "—"
    b = float(val)
    if b >= 1024.0 * 1024.0 * 1024.0:
        return f"{b / (1024.0 * 1024.0 * 1024.0):.2f} GiB"
    if b >= 1024.0 * 1024.0:
        return f"{b / (1024.0 * 1024.0):.1f} MiB"
    if b >= 1024.0:
        return f"{b / 1024.0:.1f} KiB"
    return f"{int(round(b))} B"


def format_kib(val: Any) -> str:
    if not isinstance(val, (int, float)) or val < 0:
        return "—"
    kib = float(val)
    if kib >= 1024.0 * 1024.0:
        return f"{kib / (1024.0 * 1024.0):.2f} GiB"
    if kib >= 1024.0:
        return f"{kib / 1024.0:.1f} MiB"
    return f"{int(round(kib))} KiB"


def format_bytes_compact(val: Any) -> str:
    if not isinstance(val, (int, float)) or val < 0:
        return "—"
    b = float(val)
    if b >= 1024.0 * 1024.0 * 1024.0:
        return f"{b / (1024.0 * 1024.0 * 1024.0):.1f}G"
    if b >= 1024.0 * 1024.0:
        return f"{b / (1024.0 * 1024.0):.1f}M"
    if b >= 1024.0:
        return f"{b / 1024.0:.0f}K"
    return f"{int(round(b))}B"


def format_duration(seconds: Any) -> str:
    if not isinstance(seconds, (int, float)) or seconds < 0:
        return "—"
    total = int(seconds)
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h {mins}m"
    if hours > 0:
        return f"{hours}h {mins}m"
    if mins > 0:
        return f"{mins}m {secs}s"
    return f"{secs}s"


def format_local_hhmmss(ts: str | None) -> str:
    if not ts:
        return "—"
    try:
        return datetime.fromisoformat(str(ts)).astimezone().strftime("%H:%M:%S")
    except ValueError:
        return str(ts)[:8]


def format_local_short_dt(ts: str | None) -> str:
    if not ts:
        return "—"
    try:
        return datetime.fromisoformat(str(ts)).astimezone().strftime("%m-%d %H:%M:%S")
    except ValueError:
        return str(ts)[:14]


def format_proc_duration(started_at: str | None, ended_at: str | None) -> str:
    """Format process lifetime duration cleanly, or 'Running' if still active."""
    if not ended_at:
        return "Running"
    if not started_at:
        return "—"
    try:
        dt_s = datetime.fromisoformat(str(started_at))
        dt_e = datetime.fromisoformat(str(ended_at))
        if (dt_s.tzinfo is None) != (dt_e.tzinfo is None):
            dt_s = dt_s.replace(tzinfo=None)
            dt_e = dt_e.replace(tzinfo=None)
        sec = max(0.0, (dt_e - dt_s).total_seconds())
    except ValueError:
        return "—"
    if sec < 1.0:
        return f"{sec:.2f}s"
    if sec < 60.0:
        return f"{int(round(sec))}s"
    mins, rem_s = divmod(int(sec), 60)
    if mins < 60:
        return f"{mins}m {rem_s}s"
    hours, rem_m = divmod(mins, 60)
    if hours < 24:
        return f"{hours}h {rem_m}m"
    days, rem_h = divmod(hours, 24)
    return f"{days}d {rem_h}h"


def format_exit_status(exit_code: Any, ended_at: Any) -> tuple[str, str]:
    """Return (display_text, semantic_status) for a process exit code."""
    if exit_code is None:
        return ("RUN", "OK") if not ended_at else ("—", "UNAVAILABLE")
    try:
        code = int(exit_code)
    except (TypeError, ValueError):
        return ("—", "UNAVAILABLE")
    if code == 0:
        return ("0", "OK")
    if code >= 128 or code < 0:
        return (str(code), "CRIT")
    return (str(code), "WARN")


def format_cpu_ms(user_ms: Any, sys_ms: Any) -> str:
    if user_ms is None and sys_ms is None:
        return "—"
    try:
        total_ms = max(0, int(user_ms or 0) + int(sys_ms or 0))
    except (TypeError, ValueError):
        return "—"
    if total_ms < 1000:
        return f"{total_ms}ms"
    if total_ms < 60000:
        return f"{total_ms / 1000.0:.2f}s"
    return format_duration(total_ms / 1000.0)


def build_sparkline(
    values: Sequence[float | int],
    min_val: float | None = 0.0,
    max_val: float | None = None,
    width: int | None = None,
    utf8: bool | None = None,
) -> str:
    """Render a compact Unicode (▁▂▃▄▅▆▇█) or ASCII (_.-:=+*#) sparkline."""
    pts = [float(v) for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if not pts:
        return ""
    if width is not None and width > 0 and len(pts) > width:
        bucketed: list[float] = []
        n = len(pts)
        for i in range(width):
            start = (i * n) // width
            end = max(start + 1, ((i + 1) * n) // width)
            bucketed.append(max(pts[start:end]))
        pts = bucketed

    lo = min(pts) if min_val is None else float(min_val)
    hi = max(pts) if max_val is None else max(float(max_val), max(pts))
    use_utf8 = supports_utf8() if utf8 is None else utf8
    glyphs = UNICODE_SPARK_BARS if use_utf8 else ASCII_SPARK_BARS
    levels = len(glyphs) - 1
    span = hi - lo
    out: list[str] = []
    for val in pts:
        if span <= 0:
            idx = levels if val > lo else 0
        else:
            norm = max(0.0, min(1.0, (val - lo) / span))
            idx = int(round(norm * levels))
            idx = max(0, min(levels, idx))
        out.append(glyphs[idx])
    return "".join(out)


def truncate_middle(text: str, max_len: int) -> str:
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    if max_len <= 3:
        return text[:max_len]
    keep = max_len - 1
    head = keep // 2 + (keep % 2)
    tail = keep // 2
    ell = "…" if supports_utf8() else "."
    return f"{text[:head]}{ell}{text[-tail:]}" if tail > 0 else text[:max_len]


def group_cores_by_kind(
    cores: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    p_cores = [c for c in cores if str(c.get("kind", "")).upper() == "P"]
    e_cores = [c for c in cores if str(c.get("kind", "")).upper() == "E"]
    other = [c for c in cores if str(c.get("kind", "")).upper() not in ("P", "E")]
    return p_cores, e_cores, other


def _classify_cstate_bucket(name: str) -> str:
    up = name.strip().upper()
    if up == "C0":
        return "C0"
    if up == "POLL" or up.startswith("C1"):
        return "C1"
    if up.startswith("C8") or up.startswith("C10") or up.startswith("C9"):
        return "C10"
    return "C6"


def aggregate_cstates(cpus: list[dict[str, Any]]) -> tuple[dict[str, float], dict[str, float]] | None:
    """Aggregate per-CPU cpuidle percentages into C0/C1/C6/C10 buckets and raw averages."""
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
    buckets = {"C0": 0.0, "C1": 0.0, "C6": 0.0, "C10": 0.0}
    for k, val in raw_avg.items():
        buckets[_classify_cstate_bucket(k)] += val
    total = sum(buckets.values())
    if total > 0:
        buckets = {k: round(v / total * 100.0, 1) for k, v in buckets.items()}
    return buckets, raw_avg


def safe_addstr(win: Any, y: int, x: int, text: str, attr: int = 0) -> None:
    """Clip text strictly to window bounds and avoid bottom-right cell curses errors."""
    try:
        max_y, max_x = win.getmaxyx()
    except Exception:
        return
    if y < 0 or y >= max_y or x >= max_x or max_y <= 0 or max_x <= 0:
        return
    clean = str(text).replace("\r", " ").replace("\n", " ").replace("\t", " ")
    if x < 0:
        clean = clean[-x:]
        x = 0
    avail = max_x - x
    if y == max_y - 1:
        avail -= 1
    if avail <= 0 or not clean:
        return
    clipped = clean[:avail]
    try:
        win.addnstr(y, x, clipped, len(clipped), attr)
    except curses.error:
        pass


def draw_bar(
    win: Any,
    y: int,
    x: int,
    width: int,
    pct: float | None,
    attr_fill: int,
    attr_bg: int,
    utf8: bool | None = None,
) -> None:
    """Draw a compact horizontal utilization/thermal progress bar."""
    if width <= 0:
        return
    use_utf8 = supports_utf8() if utf8 is None else utf8
    fill_ch = "█" if use_utf8 else "#"
    bg_ch = "░" if use_utf8 else "-"
    clamped = 0.0 if pct is None else max(0.0, min(100.0, float(pct)))
    filled = int(round((clamped / 100.0) * width))
    filled = max(0, min(width, filled))
    if filled > 0:
        safe_addstr(win, y, x, fill_ch * filled, attr_fill)
    if filled < width:
        safe_addstr(win, y, x + filled, bg_ch * (width - filled), attr_bg)


def draw_section_rule(
    win: Any,
    y: int,
    x: int,
    width: int,
    title: str,
    palette: TuiPalette,
    subtitle: str = "",
) -> None:
    if width <= 2:
        return
    line_ch = "─" if supports_utf8() else "-"
    prefix = f"{line_ch * 2} {title.upper()} "
    safe_addstr(win, y, x, prefix, palette.crimson)
    rem_x = x + len(prefix)
    rem_w = width - len(prefix)
    if rem_w <= 0:
        return
    if subtitle:
        sub_txt = f" {subtitle}"
        if len(sub_txt) < rem_w:
            fill_len = rem_w - len(sub_txt)
            safe_addstr(win, y, rem_x, line_ch * fill_len, palette.muted)
            safe_addstr(win, y, rem_x + fill_len, sub_txt, palette.muted)
            return
    safe_addstr(win, y, rem_x, line_ch * rem_w, palette.muted)


def draw_header(
    win: Any,
    active_view: str,
    status_meta: dict[str, Any],
    palette: TuiPalette,
) -> None:
    """Draw the 2-line LSG TUI header with tabs, active lease tier, socket, and dGPU state."""
    max_y, max_x = win.getmaxyx()
    if max_y < 2 or max_x < 10:
        return

    # Row 0: Brand + view tabs
    safe_addstr(win, 0, 0, " " * max_x, palette.header)
    safe_addstr(win, 0, 1, "LSG TUI", palette.header)
    cx = 10
    for num, key, title in VIEW_TABS:
        tab = f" [{num}] {title} "
        if cx + len(tab) > max_x:
            tab = f"[{num}]{title[:3]} "
        if cx >= max_x:
            break
        attr = palette.selected if key == active_view else palette.header
        safe_addstr(win, 0, cx, tab, attr)
        cx += len(tab) + 1

    # Row 1: Daemon status, lease tier/scopes, socket target, dGPU pill
    safe_addstr(win, 1, 0, " " * max_x, palette.normal)
    daemon_up = bool(status_meta.get("daemon_up", False))
    paused = bool(status_meta.get("paused", False))
    tier = int(status_meta.get("tier") or 0)
    scopes = status_meta.get("scopes") or []
    sock_label = str(status_meta.get("socket_label") or "local")

    mode_txt = "PAUSED" if paused else ("LIVE" if daemon_up else "OFFLINE")
    mode_attr = palette.warn if (paused or not daemon_up) else palette.ok
    safe_addstr(win, 1, 1, f"● {mode_txt}" if supports_utf8() else f"* {mode_txt}", mode_attr)

    scope_str = ",".join(str(s) for s in scopes) if scopes else "—"
    lease_txt = f"  Lease: T{tier} ({scope_str})  Sock: {truncate_middle(sock_label, 24)}"
    safe_addstr(win, 1, 10, lease_txt, palette.muted)

    gpu_state = str(status_meta.get("gpu_pill_text") or "dGPU —")
    gpu_status = str(status_meta.get("gpu_pill_status") or "UNAVAILABLE")
    gx = max(12, max_x - len(gpu_state) - 2)
    if gx > 10 + len(lease_txt):
        safe_addstr(win, 1, gx, f"[{gpu_state}]", severity_attr(palette, gpu_status))


def draw_footer(
    win: Any,
    hints: str,
    palette: TuiPalette,
    status_msg: str = "",
) -> None:
    """Draw bottom context keybinding footer bar."""
    max_y, max_x = win.getmaxyx()
    if max_y <= 0 or max_x <= 2:
        return
    y = max_y - 1
    safe_addstr(win, y, 0, " " * max(0, max_x - 1), palette.footer)
    left = f" {hints}"
    safe_addstr(win, y, 0, left, palette.footer)
    if status_msg and max_x > len(left) + 8:
        avail = max_x - len(left) - 3
        msg = truncate_middle(status_msg, avail)
        safe_addstr(win, y, max_x - len(msg) - 2, msg, palette.warn)


def render_scrollable_lines(
    win: Any,
    lines: Sequence[tuple[str, str]],
    scroll_offset: int,
    palette: TuiPalette,
    y_start: int,
    y_end: int,
    width: int,
    x: int = 1,
) -> int:
    """Render styled (style_key, text) rows with clamped scroll; returns clamped offset."""
    body_h = max(1, y_end - y_start)
    max_scroll = max(0, len(lines) - body_h)
    clamped = max(0, min(scroll_offset, max_scroll))
    style_map = {
        "section": palette.crimson,
        "ok": palette.ok,
        "warn": palette.warn,
        "crit": palette.crit,
        "muted": palette.muted,
        "normal": palette.normal,
        "accent": palette.accent,
        "steel": palette.steel,
        "selected": palette.selected,
    }
    y = y_start
    for s_key, text in lines[clamped : clamped + body_h]:
        if y >= y_end:
            break
        attr = style_map.get(s_key, palette.normal)
        if s_key == "selected":
            safe_addstr(win, y, x, " " * max(1, width - x - 1), palette.selected)
        safe_addstr(win, y, x, truncate_middle(text, max(10, width - x - 1)), attr)
        y += 1
    return clamped
