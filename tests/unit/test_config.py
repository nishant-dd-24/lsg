import pytest
from lsg.common.config import ConfigError, load_config


def test_defaults_load_cleanly(tmp_path):
    cfg = load_config(user_path=tmp_path / "missing.toml")
    assert cfg["protection"]["observe_only"] is True
    assert cfg["thresholds"]["gpu"]["crit_temp_c"] == 86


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
