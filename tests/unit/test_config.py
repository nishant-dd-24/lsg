import copy
import pytest
from lsg.common.config import ConfigError, load_config, save_user_config, serialize_toml


def test_defaults_load_cleanly(tmp_path):
    cfg = load_config(user_path=tmp_path / "missing.toml")
    assert cfg["protection"]["observe_only"] is True
    assert cfg["thresholds"]["gpu"]["crit_temp_c"] == 86
    assert cfg["polling"]["gpu_idle_backoff_sec"] == 35


def test_gpu_idle_backoff_range_validated(tmp_path):
    p = tmp_path / "bad_backoff.toml"
    p.write_text("[polling]\ngpu_idle_backoff_sec = -1\n")
    with pytest.raises(ConfigError, match="polling.gpu_idle_backoff_sec"):
        load_config(user_path=p)


def test_valid_override(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text("[logging]\nlevel = 'DEBUG'\n[thresholds.gpu]\nwarn_temp_c = 78\n")
    cfg = load_config(user_path=p)
    assert cfg["logging"]["level"] == "DEBUG"
    assert cfg["thresholds"]["gpu"]["warn_temp_c"] == 78


def test_unknown_key_rejected(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text("[thresholds.gpu]\nmade_up_key = 123\n")
    with pytest.raises(ConfigError, match="thresholds.gpu.made_up_key"):
        load_config(user_path=p)


def test_out_of_range_rejected(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text("[thresholds.gpu]\ncrit_temp_c = 999\n")
    with pytest.raises(ConfigError, match="thresholds.gpu.crit_temp_c"):
        load_config(user_path=p)


def test_memory_and_fs_warn_ge_crit_rejected(tmp_path):
    p1 = tmp_path / "mem.toml"
    p1.write_text("[thresholds.memory]\nwarn_used_pct = 90\ncrit_used_pct = 85\n")
    with pytest.raises(ConfigError, match="thresholds.memory"):
        load_config(user_path=p1)

    p2 = tmp_path / "fs.toml"
    p2.write_text("[thresholds.filesystem]\nwarn_used_pct = 90\ncrit_used_pct = 85\n")
    with pytest.raises(ConfigError, match="thresholds.filesystem"):
        load_config(user_path=p2)


def test_invalid_toml_rejected(tmp_path):
    p = tmp_path / "bad.toml"
    p.write_text("[logging\nlevel = 'INFO'\n")
    with pytest.raises(ConfigError, match="Invalid TOML"):
        load_config(user_path=p)


def test_save_user_config_roundtrip_and_atomic_validation(tmp_path):
    target = tmp_path / "nested" / "config.toml"
    cfg = load_config(user_path=target)
    cfg["thresholds"]["cpu"]["warn_temp_c"] = 84
    cfg["thresholds"]["cpu"]["crit_temp_c"] = 95
    cfg["protection"]["observe_only"] = True

    saved = save_user_config(cfg, user_path=target)
    assert saved == target
    assert target.is_file()

    reloaded = load_config(user_path=target)
    assert reloaded["thresholds"]["cpu"]["warn_temp_c"] == 84
    assert reloaded["thresholds"]["cpu"]["crit_temp_c"] == 95

    # Attempting to save invalid config must fail and NOT corrupt existing file
    bad = copy.deepcopy(reloaded)
    bad["thresholds"]["cpu"]["warn_temp_c"] = 99
    bad["thresholds"]["cpu"]["crit_temp_c"] = 90
    with pytest.raises(ConfigError, match="thresholds.cpu.warn_temp_c"):
        save_user_config(bad, user_path=target)

    still_valid = load_config(user_path=target)
    assert still_valid["thresholds"]["cpu"]["warn_temp_c"] == 84

    # Unknown key rejected before touching file
    unknown = copy.deepcopy(reloaded)
    unknown["extra_bad_key"] = 1
    with pytest.raises(ConfigError, match="extra_bad_key"):
        save_user_config(unknown, user_path=target)

    # Check serialize_toml output is valid TOML
    assert "[thresholds.cpu]" in serialize_toml(reloaded)


def test_phase1_retention_flush_and_systemd_service_hardening(tmp_path):
    from pathlib import Path

    cfg = load_config(user_path=tmp_path / "missing.toml")
    assert cfg["polling"]["db_flush_interval_sec"] == 30
    assert cfg["storage"]["raw_retention_hours"] == 24
    assert cfg["storage"]["rollup_1m_retention_days"] == 7
    assert cfg["storage"]["rollup_5m_retention_days"] == 90
    assert cfg["storage"]["process_retention_days"] == 90
    assert cfg["storage"]["event_retention_days"] == 90

    # Backward-compatible user TOML with legacy rollup_retention_days works seamlessly
    legacy = tmp_path / "legacy.toml"
    legacy.write_text("[storage]\nrollup_retention_days = 21\n")
    merged = load_config(user_path=legacy)
    assert merged["storage"]["rollup_retention_days"] == 21
    assert merged["storage"]["rollup_5m_retention_days"] == 90

    # Invalid db_flush_interval_sec rejected
    bad_flush = tmp_path / "bad_flush.toml"
    bad_flush.write_text("[polling]\ndb_flush_interval_sec = 0\n")
    with pytest.raises(ConfigError, match="polling.db_flush_interval_sec"):
        load_config(user_path=bad_flush)

    # Check systemd unit Nice=10 and IOSchedulingClass=idle
    svc_text = Path("packaging/systemd/lsg.service").read_text()
    assert "Nice=10" in svc_text
    assert "IOSchedulingClass=idle" in svc_text
