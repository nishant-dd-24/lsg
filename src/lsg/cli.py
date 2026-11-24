from __future__ import annotations

import argparse
import asyncio
import json
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path

from lsg import __version__
from lsg.common.config import ConfigError, load_config
from lsg.daemon.service import LSGDaemon, default_socket_path
from lsg.protection.audit import run_protection_audit
from lsg.storage.db import Storage
from lsg.workloads.manager import snapshot_workloads


def _query_socket(cmd: str, extra: dict | None = None) -> dict | None:
    sock_path = default_socket_path()
    if not sock_path.exists():
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(2.0)
            s.connect(str(sock_path))
            payload = {"cmd": cmd, **(extra or {})}
            s.sendall((json.dumps(payload) + "\n").encode())
            chunks = []
            while True:
                buf = s.recv(65536)
                if not buf:
                    break
                chunks.append(buf)
                if b"\n" in buf:
                    break
            raw = b"".join(chunks).decode().strip()
            return json.loads(raw) if raw else None
    except OSError:
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="lsg", description="Linux System Guard CLI")
    parser.add_argument("--version", action="version", version=f"lsg {__version__}")

    sub = parser.add_subparsers(dest="command")

    cfg_parser = sub.add_parser("config", help="Inspect or validate LSG configuration")
    cfg_sub = cfg_parser.add_subparsers(dest="cfg_action")
    check_p = cfg_sub.add_parser("check", help="Validate configuration")
    check_p.add_argument("--config", type=Path, default=None)
    show_p = cfg_sub.add_parser("show", help="Print effective merged configuration as JSON")
    show_p.add_argument("--config", type=Path, default=None)

    daemon_p = sub.add_parser("daemon", help="Run the LSG background service")
    daemon_p.add_argument("--once", action="store_true", help="Run a single collection cycle and exit")
    daemon_p.add_argument("--config", type=Path, default=None)

    sub.add_parser("status", help="Show LSG daemon status and latest readings")
    sub.add_parser("doctor", help="Run Protection Center and Workload audit")
    sub.add_parser("dashboard", help="Open the Crimson Nocturne GTK4 dashboard")
    sub.add_parser("tray", help="Run the lightweight GNOME AppIndicator tray")

    exp_p = sub.add_parser("export", help="Export diagnostic bundle as JSON")
    exp_p.add_argument("--out", type=Path, default=None, help="Output file path (stdout if omitted)")

    args = parser.parse_args(argv)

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
        cfg = load_config(user_path=args.config)
        daemon = LSGDaemon(cfg)
        if args.once:
            daemon.run_cycle()
            daemon.storage.close()
            print("Cycle complete.")
            return 0
        asyncio.run(daemon.serve())
        return 0

    if args.command == "status":
        live = _query_socket("status")
        if live:
            print(json.dumps({"daemon_running": True, **live}, indent=2))
            return 0
        st = Storage()
        out = {
            "daemon_running": False,
            "last_daemon_state": st.get_state("daemon"),
            "readings": st.latest_readings(),
        }
        st.close()
        print(json.dumps(out, indent=2))
        return 0

    if args.command == "dashboard":
        from lsg.ui.dashboard import run_dashboard
        return run_dashboard()

    if args.command == "tray":
        from lsg.ui.tray import run_tray
        return run_tray()

    if args.command == "doctor":
        audit = run_protection_audit()
        wl = snapshot_workloads()
        print(json.dumps({"protection": audit, "workloads": wl}, indent=2))
        return 0

    if args.command == "export":
        st = Storage()
        bundle = {
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "version": __version__,
            "readings": st.latest_readings(),
            "events": st.recent_events(limit=100),
            "last_recovery_report": st.get_state("last_recovery_report"),
            "protection": run_protection_audit(),
            "workloads": snapshot_workloads(),
        }
        st.close()
        text = json.dumps(bundle, indent=2)
        if args.out:
            args.out.write_text(text + "\n")
            print(f"Exported diagnostic report to {args.out}")
        else:
            print(text)
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
