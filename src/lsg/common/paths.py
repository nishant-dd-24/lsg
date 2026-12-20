from __future__ import annotations

import os
from pathlib import Path

APP_NAME = "lsg"


def config_dir() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / APP_NAME


def state_dir() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
    return base / APP_NAME


def user_config_file() -> Path:
    return config_dir() / "config.toml"


def user_css_file() -> Path:
    return config_dir() / "lsg.css"


def window_state_file() -> Path:
    return state_dir() / "window.json"


def default_config_file() -> Path:
    return Path(__file__).resolve().parents[1] / "data" / "lsg.default.toml"
