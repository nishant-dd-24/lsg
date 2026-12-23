"""Protection: emergency keys, how soon changes reach the disk, and the watched services."""
from __future__ import annotations

import pytest

from tests import samples
from tests.ui.tools import icons, plain, texts

from lsg.common.paths import user_config_file  # noqa: E402
from lsg.ui.protection import ProtectionPage, allowed_keys, service_state  # noqa: E402


@pytest.fixture
def page():
    return ProtectionPage()


def show(page, cfg, **audit):
    page.update({"audit": audit, "readings": {}}, cfg)


def keys(page, cfg, **sysrq):
    show(page, cfg, sysrq=sysrq)
    return plain(page.keys_state.value.get_text()), page.keys_state.value.level


FULL = {"value": 244, "target": 244, "target_met": True, "reisub_ready": True, "persistent_source": "/etc/sysctl.d/99-sysrq.conf (kernel.sysrq = 244)"}


def test_all_keys_on(page, cfg):
    assert keys(page, cfg, **FULL) == ("All on", "ok")
    assert keys(page, cfg, **{**FULL, "value": 1}) == ("All on", "ok")
    assert texts(page.keys)[2:] == ["Restart keys", "All on", "Set by", "/etc/sysctl.d/99-sysrq.conf (kernel.sysrq = 244)"]


def test_some_keys_off_says_which_are_on_and_how_to_fix_it(page, cfg):
    assert keys(page, cfg, value=176, target=244, target_met=False, flags=["sync(S)", "remount-ro(U)", "reboot(B/O)"], persistent_source="kernel default") == ("Some are off", "warning")
    shown = texts(page.keys)
    assert "The kernel has 176, your settings want 244" in shown and "The kernel's default" in shown
    assert "Save disks (S), make disks read-only (U) and restart or power off (B, O)" in shown
    fix = shown[shown.index("How to fix it") + 1]
    assert "kernel.sysrq = 244" in fix and "/etc/sysctl.d" in fix and str(user_config_file()) in fix and "never changes" in fix


def test_fewer_keys_are_fine_when_the_settings_want_that(page, cfg):
    assert keys(page, cfg, value=176, target=176, target_met=True, reisub_ready=False) == ("Some are off", "ok")
    assert icons(page.keys) == [] and "How to fix it" not in texts(page.keys)


def test_keys_off_unknown_or_unreadable(page, cfg):
    assert keys(page, cfg, value=0, target=244, target_met=False) == ("Off", "warning")
    assert "Turned on" not in texts(page.keys)
    assert keys(page, cfg) == ("—", "muted") and texts(page.keys)[2:] == ["Restart keys", "—"]
    assert keys(page, cfg, error="permission denied") == ("Could not be read", "warning") and "Permission denied." in texts(page.keys)


def test_key_names():
    assert allowed_keys({"value": 16}) == "Save disks (S)"
    assert allowed_keys({"value": None}) == "None of the restart keys"
    assert allowed_keys({"flags": ["something-new"]}) == "Something-new"


def test_when_changes_reach_the_disk(page, cfg):
    show(page, cfg, writeback={"dirty_expire_sec": 30.0, "dirty_writeback_sec": 5.0})
    assert [plain(t) for t in texts(page.writes)][2:] == ["Changes are written after", "30 s", "The kernel looks for them every", "5 s"]
    show(page, cfg)
    assert [r.value.get_text() for r in (page.write_after, page.write_check)] == ["—", "—"] and not page.shared.get_visible()


@pytest.mark.parametrize(("disk", "expected", "level", "detail"), [
    ({"mounted": True, "fstype": "ntfs3", "mode": "rw"}, "Can be written to", "ok", "/mnt/shared (ntfs3)"),
    ({"mounted": True, "fstype": "?", "mode": "rw"}, "Can be written to", "ok", "/mnt/shared"),
    ({"mounted": False}, "Not mounted", "muted", "/mnt/shared"),
    ({"mounted": True, "fstype": "ntfs3", "mode": "ro"}, "Read-only", "critical", "/mnt/shared (ntfs3). Programs cannot save files to it."),
    ({"mounted": True, "mode": "rw", "dirty_warning": True}, "May have errors", "warning",
     "/mnt/shared. It was not unmounted cleanly, so check it for errors before writing to it."),
])
def test_the_shared_disk(page, cfg, disk, expected, level, detail):
    show(page, cfg, ntfs_shared={"mountpoint": "/mnt/shared", **disk})
    assert (page.shared.get_title(), page.shared.value.get_text(), page.shared.value.level, page.shared.get_subtitle()) == ("Shared disk", expected, level, detail)


def services(page, cfg, reading):
    page.update({"audit": {}, "readings": {"services.summary": reading}}, cfg)
    return texts(page.services)[1:]


def test_failed_services_come_first_and_stopped_ones_last(page, cfg):
    found = {"ollama": "inactive", "docker": "active", "Apache2": "active", "nginx": "failed", "backup": "activating"}
    assert services(page, cfg, samples.reading(found)) == [
        "nginx", "Failed", "Apache2", "Running", "backup", "Starting", "docker", "Running", "ollama", "Stopped"]
    assert icons(page.services) == ["dialog-error-symbolic"]
    row = page._states["docker"]
    services(page, cfg, samples.reading({**found, "docker": "inactive", "ollama": "active", "nginx": "active"}))
    assert page._states["docker"].get_text() == "Stopped"
    same = page._states["docker"]
    services(page, cfg, samples.reading({**found, "docker": "reloading", "ollama": "active", "nginx": "active"}))
    assert page._states["docker"].get_text() == "Reloading" and row.get_text() == "Running" and same is not None


def test_services_update_in_place(page, cfg):
    services(page, cfg, samples.reading({"docker": "active", "nginx": "active"}))
    shown = page._states["docker"]
    services(page, cfg, samples.reading({"docker": "deactivating", "nginx": "active"}))
    assert page._states["docker"] is shown and shown.get_text() == "Stopping"


def test_no_services(page, cfg):
    assert services(page, cfg, None or {}) == ["No services have been reported yet"]
    assert services(page, cfg, samples.reading({})) == ["No services have been reported yet"]
    assert services(page, cfg, samples.reading(None, "ERROR", "systemctl failed")) == ["Could not ask systemd about services", "Systemctl failed."]


def test_service_words():
    assert service_state("maintenance") == ("Maintenance", "muted") and service_state(None) == ("Unknown", "muted")
