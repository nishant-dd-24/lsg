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
