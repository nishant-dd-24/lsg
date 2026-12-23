from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import signal
import sys
import threading
import time
import uuid
from typing import Any

from lsg import __version__
from lsg.collectors.system import inspect_pid
from lsg.common.client import query_daemon
from lsg.common.config import ConfigError, load_config
from lsg.daemon.service import LSGDaemon, default_socket_path
from lsg.procmon.service import ProcmonService, default_procmon_socket_path
from lsg.protection.audit import REISUB_MASK, run_protection_audit
from lsg.recovery.tracker import read_boot_id
from lsg.storage.db import Storage
from lsg.workloads.manager import snapshot_workloads

_REL_SINCE_RE = re.compile(r"^(\d+)\s*([smhd])$", re.IGNORECASE)


def _has_deep_scopes(live: dict[str, Any] | None, required_scopes: tuple[str, ...]) -> bool:
    if not isinstance(live, dict):
        return False
    deep = live.get("deep")
    if not isinstance(deep, dict):
        return False
    present = set(deep.get("scopes") or [])
    return set(required_scopes).issubset(present)


def _cmd_status(deep: bool = False) -> int:
    live = query_daemon("status")
    if not live:
        with Storage() as st:
            out: dict[str, Any] = {
                "daemon_running": False,
                "last_daemon_state": st.get_state("daemon"),
                "readings": st.latest_readings(),
            }
            if deep:
                out["deep"] = None
        print(json.dumps(out, indent=2))
        return 0

    if deep and not _has_deep_scopes(live, ("hardware", "tasks")):
        cid = f"cli-status-{uuid.uuid4().hex[:8]}"
        sub = query_daemon(
            "subscribe",
            {"client_id": cid, "tier": 2, "scopes": ["hardware", "tasks"], "ttl_sec": 5.0},
        )
        try:
            if sub and sub.get("ok"):
                deadline = time.monotonic() + 1.5
                while time.monotonic() < deadline:
                    polled = query_daemon("status")
                    if polled:
                        live = polled
                        if _has_deep_scopes(live, ("hardware", "tasks")):
                            break
                    time.sleep(0.05)
        finally:
            query_daemon("subscribe", {"client_id": cid, "tier": 0}, timeout=1.0)

    print(json.dumps({"daemon_running": True, **live}, indent=2))
    return 0


def _cmd_inspect(pid: int) -> int:
    resp = query_daemon("inspect_pid", {"pid": pid})
    if resp is None:
        resp = inspect_pid(pid)
    print(json.dumps(resp, indent=2))
    return 0 if resp.get("ok") else 1


def _cmd_events(category: str | None, limit: int) -> int:
    clamped = max(1, min(int(limit), 1000))
    cat_filter = category.strip() if category else None
    fetch_limit = max(clamped, 500) if cat_filter else clamped
    fetch_limit = min(fetch_limit, 1000)

    resp = query_daemon("events", {"limit": fetch_limit})
    if resp and resp.get("ok") and isinstance(resp.get("events"), list):
        events = list(resp["events"])
        daemon_running = True
    else:
        with Storage() as st:
            events = st.recent_events(limit=fetch_limit)
        daemon_running = False

    if cat_filter:
        cat_low = cat_filter.lower()
        events = [ev for ev in events if str(ev.get("category", "")).strip().lower() == cat_low]

    events = events[:clamped]
    out = {
        "daemon_running": daemon_running,
        "category": cat_filter,
        "count": len(events),
        "events": events,
    }
    print(json.dumps(out, indent=2))
    return 0


def _cmd_watch(
    interval: float,
    tier: int | None,
    scopes_raw: str,
    jsonl: bool,
    count: int | None,
) -> int:
    step = max(0.2, float(interval))
    scopes = [s.strip() for s in (scopes_raw or "").split(",") if s.strip()]
    eff_tier = tier if tier is not None else (2 if scopes else 1)
    if eff_tier < 2:
        scopes = []
    ttl_sec = max(10.0, step * 3.0)
    cid = f"cli-watch-{uuid.uuid4().hex[:8]}"

    sub = query_daemon(
        "subscribe",
        {"client_id": cid, "tier": eff_tier, "scopes": scopes, "ttl_sec": ttl_sec},
    )
    if not sub or not sub.get("ok"):
        print(f"LSG daemon offline or unreachable at {default_socket_path()}", file=sys.stderr)
        return 1

    stop_event = threading.Event()
    prev_handlers: dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, lambda *_args: stop_event.set())
            except (OSError, ValueError):
                pass

    last_sub = time.monotonic()
    emitted = 0
    try:
        while not stop_event.is_set():
            if count is not None and emitted >= count:
                break

            now_t = time.monotonic()
            if (now_t - last_sub) >= min(5.0, ttl_sec * 0.5):
                query_daemon(
                    "subscribe",
                    {"client_id": cid, "tier": eff_tier, "scopes": scopes, "ttl_sec": ttl_sec},
                )
                last_sub = now_t

            live = query_daemon("status")
            needs_deep_wait = (
                emitted == 0
                and live is not None
                and (
                    live.get("deep") is None
                    or (eff_tier >= 2 and scopes and not _has_deep_scopes(live, tuple(scopes)))
                )
            )
            if needs_deep_wait:
                deadline = time.monotonic() + 0.8
                while time.monotonic() < deadline and not stop_event.is_set():
                    time.sleep(0.05)
                    polled = query_daemon("status")
                    if polled:
                        live = polled
                        if live.get("deep") is not None and (
                            eff_tier < 2 or not scopes or _has_deep_scopes(live, tuple(scopes))
                        ):
                            break

            if not live:
                if emitted == 0:
                    print(f"LSG daemon offline or unreachable at {default_socket_path()}", file=sys.stderr)
                    return 1
                break

            tick_obj = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "tier": live.get("tier"),
                "scopes": live.get("scopes", []),
                "paused": bool(live.get("paused", False)),
                "poll_interval_sec": live.get("poll_interval_sec"),
                "readings": live.get("readings", {}),
                "deep": live.get("deep"),
            }
            line = (
                json.dumps(tick_obj, separators=(",", ":"))
                if jsonl
                else json.dumps(tick_obj, indent=2)
            )
            try:
                print(line, flush=True)
            except BrokenPipeError:
                break

            emitted += 1
            if count is not None and emitted >= count:
                break
            stop_event.wait(timeout=step)
    except KeyboardInterrupt:
        pass
    finally:
        query_daemon("subscribe", {"client_id": cid, "tier": 0}, timeout=1.0)
        for sig, handler in prev_handlers.items():
            try:
                signal.signal(sig, handler)
            except (OSError, ValueError):
                pass
    return 0


def _parse_since_arg(raw: str | None) -> str | None:
    if not raw:
        return None
    val = raw.strip()
    if not val:
        return None
    m = _REL_SINCE_RE.match(val)
    if m:
        num = int(m.group(1))
        unit = m.group(2).lower()
        delta_map = {
            "s": timedelta(seconds=num),
            "m": timedelta(minutes=num),
            "h": timedelta(hours=num),
            "d": timedelta(days=num),
        }
        return (datetime.now(timezone.utc) - delta_map[unit]).isoformat()
    try:
        dt = datetime.fromisoformat(val)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt.isoformat()
    except ValueError:
        return val


def _cmd_history_boots(limit: int) -> int:
    clamped = max(1, min(int(limit), 500))
    resp = query_daemon("boot_sessions", {"limit": clamped})
    if resp and resp.get("ok") and isinstance(resp.get("boot_sessions"), list):
        sessions = list(resp["boot_sessions"])
        daemon_running = True
    else:
        with Storage() as st:
            sessions = st.list_boot_sessions(limit=clamped)
        daemon_running = False
    print(json.dumps({"daemon_running": daemon_running, "count": len(sessions), "boot_sessions": sessions}, indent=2))
    return 0


def _cmd_history_procs(
    boot_id: str | None,
    comm: str | None,
    cmdline: str | None,
    cgroup: str | None,
    pid: int | None,
    since: str | None,
    limit: int,
) -> int:
    clamped = max(1, min(int(limit), 2000))
    since_iso = _parse_since_arg(since)
    params: dict[str, Any] = {"limit": clamped}
    if boot_id:
        params["boot_id"] = boot_id
    if comm:
        params["comm"] = comm
    if cmdline:
        params["cmdline"] = cmdline
    if cgroup:
        params["cgroup"] = cgroup
    if pid is not None:
        params["pid"] = pid
    if since_iso:
        params["since"] = since_iso

    resp = query_daemon("process_history", params)
    if resp and resp.get("ok") and isinstance(resp.get("processes"), list):
        procs = list(resp["processes"])
        daemon_running = True
    else:
        with Storage() as st:
            procs = st.query_process_history(
                boot_id=boot_id,
                comm=comm,
                cmdline=cmdline,
                cgroup=cgroup,
                pid=pid,
                since=since_iso,
                limit=clamped,
            )
        daemon_running = False
    print(json.dumps({"daemon_running": daemon_running, "count": len(procs), "processes": procs}, indent=2))
    return 0


def _cmd_history_trace(pid: int, boot_id: str | None, start_ticks: int | None) -> int:
    payload: dict[str, Any] = {"pid": pid}
    if boot_id:
        payload["boot_id"] = boot_id
    if start_ticks is not None:
        payload["start_ticks"] = start_ticks

    resp = query_daemon("process_timeline", payload)
    if resp is not None:
        daemon_running = True
    else:
        daemon_running = False
        eff_boot = boot_id or read_boot_id()
        with Storage() as st:
            tl = st.get_process_timeline(eff_boot, pid, start_ticks)
        if tl is None:
            resp = {"ok": False, "error": "process instance not found", "boot_id": eff_boot, "pid": pid}
        else:
            resp = {"ok": True, "boot_id": eff_boot, "pid": pid, **tl}

    print(json.dumps({"daemon_running": daemon_running, **resp}, indent=2))
    return 0 if resp.get("ok") else 1


def _target_sysrq() -> int:
    """Configured SysRq target; diagnostics must still run when the config is broken."""
    try:
        return load_config()["protection"]["target_sysrq"]
    except ConfigError as exc:
        print(f"Config error: {exc}; using default SysRq target {REISUB_MASK}", file=sys.stderr)
        return REISUB_MASK


def build_parser() -> argparse.ArgumentParser:
    sock_parent = argparse.ArgumentParser(add_help=False)
    sock_parent.add_argument(
        "--socket",
        type=Path,
        default=argparse.SUPPRESS,
        help="Override daemon UNIX socket path (or set LSG_SOCKET)",
    )

    parser = argparse.ArgumentParser(prog="lsg", description="Linux System Guard CLI")
    parser.add_argument("--version", action="version", version=f"lsg {__version__}")
    parser.add_argument(
        "--socket",
        type=Path,
        default=None,
        help="Override daemon UNIX socket path (or set LSG_SOCKET)",
    )

    sub = parser.add_subparsers(dest="command")

    cfg_parser = sub.add_parser("config", parents=[sock_parent], help="Inspect or validate LSG configuration")
    cfg_sub = cfg_parser.add_subparsers(dest="cfg_action")
    check_p = cfg_sub.add_parser("check", parents=[sock_parent], help="Validate configuration")
    check_p.add_argument("--config", type=Path, default=None)
    show_p = cfg_sub.add_parser("show", parents=[sock_parent], help="Print effective merged configuration as JSON")
    show_p.add_argument("--config", type=Path, default=None)

    daemon_p = sub.add_parser("daemon", parents=[sock_parent], help="Run the LSG background service")
    daemon_p.add_argument("--once", action="store_true", help="Run a single collection cycle and exit")
    daemon_p.add_argument("--config", type=Path, default=None)

    status_p = sub.add_parser("status", parents=[sock_parent], help="Show LSG daemon status and latest readings")
    status_p.add_argument("--deep", action="store_true", help="Include Tier 2 hardware/tasks deep telemetry")

    insp_p = sub.add_parser("inspect", parents=[sock_parent], help="Inspect kernel/proc internals for a PID as JSON")
    insp_p.add_argument("pid", type=int, help="Target process ID")

    ev_p = sub.add_parser("events", parents=[sock_parent], help="Print recent LSG events as JSON")
    ev_p.add_argument("--category", type=str, default=None, help="Filter events by category (e.g. gpu_wake)")
    ev_p.add_argument("--limit", type=int, default=30, help="Maximum number of events to return")

    watch_p = sub.add_parser("watch", parents=[sock_parent], help="Stream live telemetry from lsgd as JSONL")
    watch_p.add_argument("--interval", type=float, default=1.0, help="Polling interval in seconds")
    watch_p.add_argument("--tier", type=int, choices=(1, 2), default=None, help="Subscription tier (1 or 2)")
    watch_p.add_argument("--scopes", type=str, default="", help="Comma-separated Tier 2 scopes (e.g. hardware,tasks)")
    watch_p.add_argument("--jsonl", action="store_true", default=True, help="Emit compact JSON Lines (default)")
    watch_p.add_argument("--count", type=int, default=None, help="Stop after N samples")

    sub.add_parser("doctor", parents=[sock_parent], help="Check the protection settings and the running workloads")
    sub.add_parser("dashboard", parents=[sock_parent], help="Open the dashboard window")
    sub.add_parser("tray", parents=[sock_parent], help="Run the lightweight GNOME AppIndicator tray")

    tui_p = sub.add_parser("tui", parents=[sock_parent], help="Open the dashboard in the terminal")
    tui_p.add_argument(
        "--view",
        choices=("overview", "hardware", "inspector", "history", "events"),
        default=None,
        help="Initial TUI view (default: overview, or history with --offline)",
    )
    tui_p.add_argument("--interval", type=float, default=None, help="Override refresh interval in seconds")
    tui_p.add_argument(
        "--offline",
        action="store_true",
        help="Run TUI without daemon socket using local SQLite Storage read-only",
    )

    exp_p = sub.add_parser("export", parents=[sock_parent], help="Export diagnostic bundle as JSON")
    exp_p.add_argument("--out", type=Path, default=None, help="Output file path (stdout if omitted)")

    pm_p = sub.add_parser("procmon", parents=[sock_parent], help="Run the Netlink process lifecycle helper")
    pm_p.add_argument(
        "--procmon-socket",
        type=Path,
        default=None,
        help="Override procmon broadcast UNIX socket path (default /run/lsg/procmon.sock)",
    )
    pm_p.add_argument("--sample-interval", type=float, default=60.0, help="Sparse sample checkpoint interval in seconds")

    hist_p = sub.add_parser("history", parents=[sock_parent], help="Query 90-day boot and process history")
    hist_sub = hist_p.add_subparsers(dest="history_action")

    hb_p = hist_sub.add_parser("boots", parents=[sock_parent], help="List recorded boot sessions")
    hb_p.add_argument("--limit", type=int, default=30, help="Maximum boot sessions to return")

    hp_p = hist_sub.add_parser("procs", parents=[sock_parent], help="Search recorded process instances")
    hp_p.add_argument("--boot", type=str, default=None, help="Filter by boot_id")
    hp_p.add_argument("--comm", type=str, default=None, help="Filter by comm substring")
    hp_p.add_argument("--cmdline", type=str, default=None, help="Filter by cmdline substring")
    hp_p.add_argument("--cgroup", type=str, default=None, help="Filter by cgroup unit substring")
    hp_p.add_argument("--pid", type=int, default=None, help="Filter by PID")
    hp_p.add_argument("--since", type=str, default=None, help="Start window (ISO timestamp or 24h/7d/90d)")
    hp_p.add_argument("--limit", type=int, default=100, help="Maximum rows to return")

    ht_p = hist_sub.add_parser("trace", parents=[sock_parent], help="Inspect process lifecycle timeline")
    ht_p.add_argument("pid", type=int, help="Target PID")
    ht_p.add_argument("--boot", type=str, default=None, help="Target boot_id (defaults to current boot)")
    ht_p.add_argument("--start-ticks", type=int, default=None, help="Exact start_ticks to disambiguate PID reuse")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    sock_override = getattr(args, "socket", None)
    had_prev_sock = "LSG_SOCKET" in os.environ
    prev_sock = os.environ.get("LSG_SOCKET")
    set_lsg_socket = sock_override is not None and args.command != "procmon"
    if set_lsg_socket:
        os.environ["LSG_SOCKET"] = str(sock_override)

    try:
        if args.command == "config" and args.cfg_action in ("check", "show"):
            try:
                cfg = load_config(user_path=args.config)
            except ConfigError as exc:
                print(f"Config error: {exc}", file=sys.stderr)
                return 2
            if args.cfg_action == "check":
                print("Configuration OK.")
                return 0
            print(json.dumps(cfg, indent=2))
            return 0

        if args.command == "daemon":
            try:
                cfg = load_config(user_path=args.config)
            except ConfigError as exc:
                print(f"Config error: {exc}", file=sys.stderr)
                return 2
            daemon = LSGDaemon(cfg)
            if args.once:
                daemon.run_cycle()
                daemon.storage.close()
                print("Cycle complete.")
                return 0
            asyncio.run(daemon.serve())
            return 0

        if args.command == "procmon":
            pm_sock = args.procmon_socket or sock_override or default_procmon_socket_path()
            svc = ProcmonService(socket_path=pm_sock, sample_interval_sec=args.sample_interval)
            try:
                asyncio.run(svc.serve())
            except PermissionError as exc:
                print(f"Permission error starting procmon (requires CAP_NET_ADMIN / root): {exc}", file=sys.stderr)
                return 1
            return 0

        if args.command == "history":
            if args.history_action == "boots":
                return _cmd_history_boots(limit=args.limit)
            if args.history_action == "procs":
                return _cmd_history_procs(
                    boot_id=args.boot,
                    comm=args.comm,
                    cmdline=args.cmdline,
                    cgroup=args.cgroup,
                    pid=args.pid,
                    since=args.since,
                    limit=args.limit,
                )
            if args.history_action == "trace":
                return _cmd_history_trace(
                    pid=args.pid,
                    boot_id=args.boot,
                    start_ticks=args.start_ticks,
                )
            parser.parse_args(["history", "--help"])
            return 0

        if args.command == "status":
            return _cmd_status(deep=bool(args.deep))

        if args.command == "inspect":
            return _cmd_inspect(args.pid)

        if args.command == "events":
            return _cmd_events(category=args.category, limit=args.limit)

        if args.command == "watch":
            return _cmd_watch(
                interval=args.interval,
                tier=args.tier,
                scopes_raw=args.scopes,
                jsonl=bool(args.jsonl),
                count=args.count,
            )

        if args.command == "dashboard":
            try:
                from lsg.ui.dashboard import run_dashboard
            except (ImportError, ValueError) as exc:  # PyGObject raises ValueError for a library that is not installed
                print(f"The dashboard needs GTK 4, libadwaita 1.5 or newer and PyGObject: {exc}", file=sys.stderr)
                print("On Ubuntu or Debian: sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1", file=sys.stderr)
                return 1
            return run_dashboard()

        if args.command == "tui":
            from lsg.tui.app import run_tui
            initial_view = args.view if args.view is not None else ("history" if args.offline else "overview")
            if args.offline:
                return run_tui(initial_view=initial_view, interval=args.interval, offline=True)
            return run_tui(initial_view=initial_view, interval=args.interval)

        if args.command == "tray":
            from lsg.ui.tray import run_tray
            return run_tray()

        if args.command == "doctor":
            audit = run_protection_audit(target_sysrq=_target_sysrq())
            wl = snapshot_workloads()
            print(json.dumps({"protection": audit, "workloads": wl}, indent=2))
            return 0

        if args.command == "export":
            with Storage() as st:
                bundle = {
                    "exported_at": datetime.now(timezone.utc).isoformat(),
                    "version": __version__,
                    "readings": st.latest_readings(),
                    "events": st.recent_events(limit=100),
                    "last_recovery_report": st.get_state("last_recovery_report"),
                    "protection": run_protection_audit(target_sysrq=_target_sysrq()),
                    "workloads": snapshot_workloads(),
                }
            text = json.dumps(bundle, indent=2)
            if args.out:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(text + "\n")
                print(f"Exported diagnostic report to {args.out}")
            else:
                print(text)
            return 0

        parser.print_help()
        return 0
    finally:
        if set_lsg_socket:
            if had_prev_sock and prev_sock is not None:
                os.environ["LSG_SOCKET"] = prev_sock
            else:
                os.environ.pop("LSG_SOCKET", None)


if __name__ == "__main__":
    raise SystemExit(main())
