from __future__ import annotations

import copy
import os
import tempfile
import tomllib
from pathlib import Path
from typing import Any

from lsg.common.paths import default_config_file, user_config_file

VALID_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR"}


class ConfigError(ValueError):
    """Raised when LSG configuration contains unknown keys or invalid values."""


def _deep_merge_strict(defaults: dict[str, Any], override: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    merged = copy.deepcopy(defaults)
    for key, val in override.items():
        dotted = f"{prefix}.{key}" if prefix else key
        if key not in defaults:
            raise ConfigError(f"Unknown configuration key: '{dotted}'")
        default_val = defaults[key]
        if isinstance(default_val, dict):
            if not isinstance(val, dict):
                raise ConfigError(f"Key '{dotted}' must be a table/dict")
            merged[key] = _deep_merge_strict(default_val, val, prefix=dotted)
        else:
            merged[key] = val
    return merged


def _check_int_range(cfg: dict[str, Any], path: str, low: int, high: int) -> None:
    cur: Any = cfg
    for part in path.split("."):
        cur = cur[part]
    if isinstance(cur, bool) or not isinstance(cur, int) or not (low <= cur <= high):
        raise ConfigError(f"Key '{path}' must be an integer between {low} and {high} (got {cur!r})")


def _check_bool(cfg: dict[str, Any], path: str) -> None:
    cur: Any = cfg
    for part in path.split("."):
        cur = cur[part]
    if not isinstance(cur, bool):
        raise ConfigError(f"Key '{path}' must be a boolean (got {cur!r})")


def validate_config(cfg: dict[str, Any]) -> None:
    level = cfg["logging"]["level"]
    if not isinstance(level, str) or level.upper() not in VALID_LOG_LEVELS:
        raise ConfigError(f"Key 'logging.level' must be one of {sorted(VALID_LOG_LEVELS)} (got {level!r})")

    _check_int_range(cfg, "polling.system_interval_sec", 1, 300)
    _check_int_range(cfg, "polling.db_flush_interval_sec", 1, 600)
    _check_int_range(cfg, "polling.gpu_interval_sec", 1, 300)
    _check_int_range(cfg, "polling.gpu_idle_backoff_sec", 0, 600)
    _check_int_range(cfg, "polling.service_interval_sec", 5, 600)
    _check_int_range(cfg, "polling.filesystem_interval_sec", 10, 3600)
    _check_int_range(cfg, "polling.smart_interval_sec", 60, 86400)

    _check_int_range(cfg, "thresholds.cpu.warn_temp_c", 40, 105)
    _check_int_range(cfg, "thresholds.cpu.crit_temp_c", 45, 110)
    _check_int_range(cfg, "thresholds.cpu.hysteresis_c", 1, 20)
    if cfg["thresholds"]["cpu"]["warn_temp_c"] >= cfg["thresholds"]["cpu"]["crit_temp_c"]:
        raise ConfigError("Key 'thresholds.cpu.warn_temp_c' must be less than 'thresholds.cpu.crit_temp_c'")

    _check_int_range(cfg, "thresholds.gpu.warn_temp_c", 40, 100)
    _check_int_range(cfg, "thresholds.gpu.crit_temp_c", 45, 105)
    _check_int_range(cfg, "thresholds.gpu.hysteresis_c", 1, 20)
    if cfg["thresholds"]["gpu"]["warn_temp_c"] >= cfg["thresholds"]["gpu"]["crit_temp_c"]:
        raise ConfigError("Key 'thresholds.gpu.warn_temp_c' must be less than 'thresholds.gpu.crit_temp_c'")

    _check_int_range(cfg, "thresholds.gpu.warn_vram_pct", 50, 99)
    _check_int_range(cfg, "thresholds.gpu.crit_vram_pct", 55, 100)
    if cfg["thresholds"]["gpu"]["warn_vram_pct"] >= cfg["thresholds"]["gpu"]["crit_vram_pct"]:
        raise ConfigError("Key 'thresholds.gpu.warn_vram_pct' must be less than 'thresholds.gpu.crit_vram_pct'")

    _check_int_range(cfg, "thresholds.memory.warn_used_pct", 50, 98)
    _check_int_range(cfg, "thresholds.memory.crit_used_pct", 55, 99)
    if cfg["thresholds"]["memory"]["warn_used_pct"] >= cfg["thresholds"]["memory"]["crit_used_pct"]:
        raise ConfigError("Key 'thresholds.memory.warn_used_pct' must be less than 'thresholds.memory.crit_used_pct'")

    _check_int_range(cfg, "thresholds.filesystem.warn_used_pct", 50, 98)
    _check_int_range(cfg, "thresholds.filesystem.crit_used_pct", 55, 99)
    if cfg["thresholds"]["filesystem"]["warn_used_pct"] >= cfg["thresholds"]["filesystem"]["crit_used_pct"]:
        raise ConfigError("Key 'thresholds.filesystem.warn_used_pct' must be less than 'thresholds.filesystem.crit_used_pct'")

    _check_bool(cfg, "notifications.enabled")
    _check_int_range(cfg, "notifications.dwell_checks", 1, 20)
    _check_int_range(cfg, "notifications.cooldown_sec", 10, 86400)

    _check_bool(cfg, "protection.observe_only")
    _check_bool(cfg, "protection.dry_run")
    _check_int_range(cfg, "protection.target_sysrq", 0, 511)
    if not isinstance(cfg["protection"]["watch_mounts"], list) or not all(
        isinstance(m, str) for m in cfg["protection"]["watch_mounts"]
    ):
        raise ConfigError("Key 'protection.watch_mounts' must be a list of mount path strings")

    _check_bool(cfg, "workloads.allow_gpu_power_limit")
    _check_bool(cfg, "workloads.allow_ollama_unload")
    if not isinstance(cfg["workloads"]["docker_allowlist"], list) or not all(
        isinstance(c, str) for c in cfg["workloads"]["docker_allowlist"]
    ):
        raise ConfigError("Key 'workloads.docker_allowlist' must be a list of container name strings")

    _check_int_range(cfg, "storage.raw_retention_hours", 1, 720)
    if "rollup_retention_days" in cfg["storage"]:
        _check_int_range(cfg, "storage.rollup_retention_days", 1, 365)
    _check_int_range(cfg, "storage.rollup_1m_retention_days", 1, 365)
    _check_int_range(cfg, "storage.rollup_5m_retention_days", 1, 365)
    _check_int_range(cfg, "storage.process_retention_days", 1, 365)
    _check_int_range(cfg, "storage.event_retention_days", 1, 365)


def load_config(user_path: Path | None = None, default_path: Path | None = None) -> dict[str, Any]:
    dpath = default_path or default_config_file()
    with dpath.open("rb") as f:
        defaults = tomllib.load(f)

    upath = user_path if user_path is not None else user_config_file()
    if upath.exists():
        try:
            with upath.open("rb") as f:
                override = tomllib.load(f)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"Invalid TOML in {upath}: {exc}") from exc
        merged = _deep_merge_strict(defaults, override)
    else:
        merged = defaults

    validate_config(merged)
    return merged


def _format_toml_value(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return repr(val)
    if isinstance(val, str):
        escaped = val.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        return f'"{escaped}"'
    if isinstance(val, list):
        return "[" + ", ".join(_format_toml_value(x) for x in val) + "]"
    raise ConfigError(f"Unsupported TOML value type: {type(val).__name__}")


def _write_toml_table(lines: list[str], table: dict[str, Any], prefix: str = "") -> None:
    scalars = [(k, v) for k, v in table.items() if not isinstance(v, dict)]
    subtables = [(k, v) for k, v in table.items() if isinstance(v, dict)]
    if prefix and scalars:
        lines.append(f"[{prefix}]")
    for k, v in scalars:
        lines.append(f"{k} = {_format_toml_value(v)}")
    if prefix and scalars:
        lines.append("")
    for k, v in subtables:
        child = f"{prefix}.{k}" if prefix else k
        _write_toml_table(lines, v, prefix=child)


def serialize_toml(cfg: dict[str, Any]) -> str:
    """Serialize a validated LSG configuration dict to clean TOML."""
    lines: list[str] = ["# Linux System Guard (LSG) — User Configuration", ""]
    _write_toml_table(lines, cfg)
    return "\n".join(lines).rstrip() + "\n"


def save_user_config(
    cfg: dict[str, Any],
    user_path: Path | None = None,
    default_path: Path | None = None,
) -> Path:
    """Validate and atomically write user configuration to config.toml."""
    dpath = default_path or default_config_file()
    with dpath.open("rb") as f:
        defaults = tomllib.load(f)

    merged = _deep_merge_strict(defaults, cfg)
    validate_config(merged)
    text = serialize_toml(merged)

    # Round-trip verify before touching disk target
    try:
        reparsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Serialized config failed TOML check: {exc}") from exc
    validate_config(_deep_merge_strict(defaults, reparsed))

    upath = user_path if user_path is not None else user_config_file()
    upath.parent.mkdir(parents=True, exist_ok=True)
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            dir=upath.parent,
            prefix=f".{upath.name}.",
            suffix=".tmp",
            delete=False,
            encoding="utf-8",
        ) as tf:
            tmp_name = tf.name
            tf.write(text)
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(tmp_name, upath)
        tmp_name = None
    finally:
        if tmp_name is not None:
            Path(tmp_name).unlink(missing_ok=True)
    return upath
