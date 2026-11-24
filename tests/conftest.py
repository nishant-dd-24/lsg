"""Shared fixtures for LSG tests."""
from __future__ import annotations

import pytest

from lsg.common.config import load_config
from lsg.storage.db import Storage


@pytest.fixture
def cfg(tmp_path):
    """Load default config isolated from user overrides and desktop notifications."""
    c = load_config(user_path=tmp_path / "missing.toml")
    c["notifications"]["enabled"] = False
    return c


@pytest.fixture
def storage(tmp_path):
    """Provide an isolated Storage instance backed by tmp_path."""
    st = Storage(db_path=tmp_path / "lsg-test.db")
    yield st
    st.close()
