"""Settings: limits, alerts and what the dashboard may do."""
from __future__ import annotations

import re

import pytest

from tests.ui.tools import Adw, least_width, rows, texts, wait_for

from lsg.common.config import ConfigError, load_config, save_user_config  # noqa: E402
from lsg.common.paths import user_config_file  # noqa: E402
from lsg.ui.settings import GROUPS, SETTINGS, SettingsPage, explain_config_error, get_key, with_values  # noqa: E402


@pytest.fixture
def saved():
    return []


@pytest.fixture
def said():
    return []


@pytest.fixture
def page(saved, said):
    return SettingsPage(load_config(), saved.append, said.append)


def state(page):
    return page.save_button.get_sensitive(), page.undo_button.get_sensitive()


def test_every_setting_shows_its_value(page):
    cfg = load_config()
    assert page.values() == {key: get_key(cfg, key) for key in SETTINGS}
    assert [title for title, _, _ in GROUPS] == ["Actions", "Notifications", "How Often to Check", "Temperature Limits", "Memory Limits"]
    assert all(isinstance(page.rows[key], Adw.SwitchRow if setting.is_switch else Adw.SpinRow) for key, setting in SETTINGS.items())
    assert state(page) == (False, False)


def test_ranges_are_what_the_config_accepts():
    """A value the page offers must save, and the next one beyond must not."""
    cfg = load_config()
    for key, setting in SETTINGS.items():
        if setting.is_switch:
            continue
        for value, fine in ((setting.low, True), (setting.high, True), (setting.low - 1, False), (setting.high + 1, False)):
            changed = with_values(cfg, {key: value})
            for this, that, away in (("warn", "crit", 5), ("crit", "warn", -5)):  # keep the pair in order, so that only the range decides
                partner = SETTINGS.get(key.replace(f".{this}_", f".{that}_"), setting)
                if partner is not setting:
                    changed = with_values(changed, {partner.key: min(max(value + away, partner.low), partner.high)})
            try:
                save_user_config(changed)
                named = ""
            except ConfigError as error:
                named = str(error)
            assert (key not in named) == fine, (key, value, named)


def test_saving_and_undoing(page, saved, said):
    page.rows["polling.system_interval_sec"].set_value(9)
    assert state(page) == (True, True)
    page.undo_button.emit("clicked")
    assert state(page) == (False, False) and page.rows["polling.system_interval_sec"].get_value() == 5
    page.rows["protection.observe_only"].set_active(False)
    page.rows["thresholds.cpu.warn_temp_c"].set_value(75)
    page.save_button.emit("clicked")
    assert load_config()["protection"]["observe_only"] is False and load_config()["thresholds"]["cpu"]["warn_temp_c"] == 75
    assert len(saved) == 1 and saved[0] == load_config() and said == ["Settings saved"] and state(page) == (False, False)
    page.rows["thresholds.cpu.warn_temp_c"].set_value(76)
    page.rows["thresholds.cpu.warn_temp_c"].set_value(75)
    assert state(page) == (False, False)  # back to what is saved


@pytest.mark.parametrize("low_key", [key for key, setting in SETTINGS.items() if setting.below])
def test_a_warning_must_come_before_the_critical_limit(page, low_key):
    high_key = SETTINGS[low_key].below
    row, limit = page.rows[low_key], page.rows[high_key].get_value()
    row.set_value(limit)
    assert state(page) == (False, True) and "error" in row.get_css_classes()
    assert row.get_subtitle() == f"Must be lower than {SETTINGS[high_key].title} ({int(limit)})"
    row.set_value(limit - 1)
    assert state(page)[0] and "error" not in row.get_css_classes() and row.get_subtitle() == ""


def test_a_refused_save_names_the_setting_and_goes_there(page, saved, show, monkeypatch):
    show(page.root, 800, 600)

    def refuse(_cfg):
        raise ConfigError("Key 'thresholds.cpu.warn_temp_c' must be less than 'thresholds.cpu.crit_temp_c'")

    monkeypatch.setattr("lsg.ui.settings.save_user_config", refuse)
    page.save()
    assert page.error.get_revealed() and page.error.get_title() == "CPU Warning must be lower than CPU Critical" and saved == []
    focus = page.root.get_root().get_focus()
    assert focus is not None and focus.is_ancestor(page.rows["thresholds.cpu.warn_temp_c"])
    page.error.emit("button-clicked")
    assert not page.error.get_revealed()


def test_a_file_that_cannot_be_written(page, monkeypatch):
    def refuse(_cfg):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr("lsg.ui.settings.save_user_config", refuse)
    page.save()
    assert page.error.get_title() == f"Settings were not saved to {user_config_file()}: Permission denied"


@pytest.mark.parametrize(("raw", "words", "key"), [
    ("Key 'polling.gpu_interval_sec' must be an integer between 1 and 300 (got 0)", "GPU must be a whole number from 1 to 300", "polling.gpu_interval_sec"),
    ("Key 'notifications.enabled' must be a boolean (got 3)", "Desktop Notifications has a value that cannot be used", "notifications.enabled"),
    ("Key 'storage.raw_retention_hours' is broken", "Settings were not saved: Key 'storage.raw_retention_hours' is broken", None),
])
def test_config_errors_in_the_words_of_the_page(raw, words, key):
    assert explain_config_error(ConfigError(raw)) == (words, key)


def test_the_running_service_needs_a_restart_to_notice(page, said):
    page.update({"started_at": "2026-12-23T10:00:00"}, {})
    page.rows["polling.system_interval_sec"].set_value(9)
    page.save()
    page.update({"started_at": "2026-12-23T10:00:00"}, {})
    assert page.restart.get_revealed()
    page.restart.emit("button-clicked")
    found = []
    page.root.get_clipboard().read_text_async(None, lambda board, result: found.append(board.read_text_finish(result)))
    assert wait_for(lambda: found) and found == ["systemctl --user restart lsg.service"] and said[-1] == "Copied the command. Paste it into a terminal."
    page.update({"started_at": None}, {})  # it is restarting
    assert page.restart.get_revealed()
    page.update({"started_at": "2026-12-23T11:00:00"}, {})
    assert not page.restart.get_revealed()


def test_capitals_and_files(page):
    small = {"a", "an", "and", "before", "of", "the", "to", "in", "is", "it", "or", "for"}
    for key, setting in SETTINGS.items():
        words = re.findall(r"[A-Za-z]+", setting.title)
        assert words[0][0].isupper() and all(w[0].isupper() or w in small for w in words), setting.title
        assert not setting.subtitle or setting.subtitle[0].isupper(), key
    assert texts(rows(page.files)["Settings"]) == ["Settings", str(user_config_file())]


def test_a_narrow_window_keeps_both_buttons(page, show):
    show(page.root, 360, 600)
    page.set_narrow(True)
    assert least_width(page.root) <= 360 and page.undo_button.get_icon_name() == "edit-undo-symbolic"
    assert page.undo_button.get_tooltip_text() == "Undo Changes"
    page.set_narrow(False)
    assert page.undo_button.get_label() == "Undo Changes"
    assert all(button.get_label() for button in page.header_buttons) and "Save" in {b.get_label() for b in page.header_buttons}
