from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from lsg import __version__
from lsg.common.config import ConfigError, load_config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="lsg", description="Linux System Guard CLI")
    parser.add_argument("--version", action="version", version=f"lsg {__version__}")

    sub = parser.add_subparsers(dest="command")
    cfg_parser = sub.add_parser("config", help="Inspect or validate LSG configuration")
    cfg_sub = cfg_parser.add_subparsers(dest="cfg_action")

    check_p = cfg_sub.add_parser("check", help="Validate configuration")
    check_p.add_argument("--config", type=Path, default=None, help="Path to user config.toml")

    show_p = cfg_sub.add_parser("show", help="Print effective merged configuration as JSON")
    show_p.add_argument("--config", type=Path, default=None, help="Path to user config.toml")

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

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
