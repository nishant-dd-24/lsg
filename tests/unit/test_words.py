"""The dashboard's wording: numbers, times, problems and events as a person would say them."""
from __future__ import annotations

import subprocess
import sys
from datetime import date, datetime, timedelta

import pytest

from lsg.ui import words
from tests import samples

NOW = datetime(2026, 12, 23, 18, 0).astimezone()


def plain(text: str) -> str:
    return text.replace(words.THIN, " ")


def at(hour: int = 18, minute: int = 0, days_ago: int = 0) -> str:
    return (NOW.replace(hour=hour, minute=minute) - timedelta(days=days_ago)).isoformat()


def test_words_need_no_gtk():
    code = "import sys, lsg.ui.words; assert not any(m.split('.')[0] == 'gi' for m in sys.modules)"
    assert subprocess.run([sys.executable, "-W", "error", "-c", code], timeout=20).returncode == 0


@pytest.mark.parametrize(("say", "value", "expected"), [
    (words.temperature, 57.4, "57 °C"),
    (words.temperature, None, "—"),
    (words.temperature, "57", "—"),
    (words.temperature, True, "—"),
    (words.percent, 58.7, "59%"),
    (words.percent, 99.6, "99%"),  # not full yet
    (words.percent, 100, "100%"),
    (words.percent, None, "—"),
    (words.gib, 9.04, "9.0 GiB"),
    (words.gib, 271.9, "272 GiB"),
    (words.gib, 10_240.5, "10.0 TiB"),
    (words.kib, 0, "0 KiB"),
    (words.kib, 922_624, "901 MiB"),
    (words.kib, 1_884_160, "1.8 GiB"),
    (words.kib, 1_572_864_000, "1.5 TiB"),
    (words.kib, None, "—"),
    (words.data_size, 0, "0 B"),
    (words.data_size, 48_234_496, "46 MiB"),
    (words.frequency, 4500, "4.5 GHz"),
    (words.frequency, None, "—"),
])
def test_numbers(say, value, expected):
    assert plain(say(value)) == expected


def test_numbers_keep_their_unit_on_the_same_line():
    assert words.temperature(57) == "57\u202f°C"


def test_counts_lists_and_sentences():
    assert words.count(1, "thread") == "1 thread" and words.count(0, "thread") == "0 threads"
    assert words.count(14_210, "task switch", "task switches") == "14,210 task switches"
    assert words.listing([]) == "" and words.listing(["a"]) == "a" and words.listing(["a", "b", "c"]) == "a, b and c"
    assert words.listing(["a", "b", "c", "d"]) == "a, b and 2 more"
    assert words.sentence("permission denied") == "Permission denied." and words.sentence("Why?") == "Why?" and words.sentence(" ") == ""


@pytest.mark.parametrize(("seconds", "expected"), [
    (None, "—"), (-1, "—"), (0.2, "under 1 s"), (41, "41 s"), (59.7, "1 min"), (84, "1 min 24 s"), (600, "10 min"), (3599, "59 min"),
    (3600, "1 h"), (10_980, "3 h 3 min"), (276_840, "3 d 4 h"),
])
def test_durations(seconds, expected):
    assert plain(words.duration(seconds)) == expected


def test_points_in_time_say_the_day_only_when_it_is_not_today():
    assert words.stamp(at(14, 20), NOW) == "14:20"
    assert words.stamp(at(14, 20, 1), NOW) == "Yesterday 14:20"
    assert words.stamp(at(14, 20, 9), NOW) == "14 Dec 14:20"
    assert words.stamp(at(14, 20, 400), NOW) == "18 Nov 2025 14:20"
    assert words.stamp("no date", NOW) == "—"
    assert words.at_moment(at(14, 20), NOW) == "at 14:20"
    assert words.at_moment(at(14, 20, 1), NOW) == "yesterday at 14:20"
    assert words.at_moment(at(14, 20, 9), NOW) == "on 14 Dec at 14:20"


def test_stretches_of_time():
    assert words.stretch(at(12, 24), at(12, 30), NOW) == "Today, 12:24 to 12:30"
    assert words.stretch(at(22, 59, 3), at(6, 38, 2), NOW) == "20 Dec 22:59 to 21 Dec 06:38"
    assert words.stretch(at(9), None, NOW) == "From 09:00"
    assert words.stretch(at(17), at(12), NOW) == "Until 12:00"  # the clock was corrected in between
    assert words.stretch(None, None, NOW) == "—"


def test_headings_for_days():
    today = date(2026, 12, 23)
    assert words.day(today, today) == "Today" and words.day(date(2026, 12, 22), today) == "Yesterday"
    assert words.day(date(2026, 12, 14), today) == "Monday, 14 December"
    assert words.day(date(2025, 11, 18), today) == "18 November 2025"


def test_times_follow_the_desktops_clock():
    try:
        words.use_twelve_hour_clock(True)
        assert words.stamp(at(14, 5), NOW) == "2:05 PM" and words.stamp(at(0, 5), NOW) == "12:05 AM"
    finally:
        words.use_twelve_hour_clock(False)


def test_only_good_readings_count():
    readings = {"a": samples.reading(5), "b": samples.reading(5, "ERROR", "no sensor"), "c": samples.reading(None), "d": samples.reading(True)}
    assert [words.value_of(readings, key) for key in "abcde"] == [5.0, None, None, None, None]
    assert words.unreadable(readings, "b") == "No sensor." and words.unreadable(readings, "a") is None


@pytest.mark.parametrize(("status", "state"), [("OK", "awake"), ("SUSPENDED", "asleep"), ("ERROR", "unreadable"), ("UNAVAILABLE", "absent")])
def test_gpu_state(status, state):
    assert words.gpu_state({"gpu.temp_c": samples.reading(None, status)}) == state
    assert words.gpu_state({}) == "absent"


def test_levels_start_at_the_limit():
    assert [words.level(v, 80, 90) for v in (None, 79.9, 80, 89.9, 90)] == ["ok", "ok", "warning", "warning", "critical"]
    assert words.level(500, None, None) == "ok"


def test_disks_are_named_and_the_system_disk_comes_first():
    readings = {"fs.a": samples.disk("/home", 10), "fs.b": samples.disk("/", 10), "fs.c": samples.reading(None), "cpu.temp_c": samples.reading(1)}
    assert [d["mountpoint"] for d in words.disks(readings)] == ["/", "/home"]
    assert [words.disk_name(m) for m in ("/", "/home", "/mnt/big archive")] == ["System disk", "Home disk", "Big archive disk"]


# ---------------------------------------------------------------- problems


def problems(cfg, readings=None, **data):
    snapshot = {"daemon_up": True, "paused": False, "readings": readings or {}, "audit": {}, "recovery": None, "boot_id": "now", **data}
    return [(p.level, plain(p.text), p.page) for p in words.find_problems(snapshot, cfg)]


def test_nothing_wrong_is_no_problem(cfg):
    assert problems(cfg) == []
    assert problems(cfg, {"cpu.temp_c": samples.reading(50.0), "gpu.temp_c": samples.reading(None), "fs.root": samples.disk("/", 40.0)}) == []
    assert problems(cfg, {"fs.shared": samples.disk("/mnt/shared", 99.9, mounted=False)}) == []
    for kind in ("normal", "awake", "empty", "new"):
        assert words.find_problems(samples.snapshot(kind), cfg) == [], kind


def test_problems_name_the_value_the_limit_and_the_page(cfg):
    assert problems(cfg, {"cpu.temp_c": samples.reading(82.0)}) == [("warning", "The CPU is at 82 °C, past its warning limit of 82 °C", "hardware")]
    assert problems(cfg, {"gpu.temp_c": samples.reading(91.0)}) == [("critical", "The GPU is at 91 °C, past its critical limit of 86 °C", "hardware")]
    assert problems(cfg, {"gpu.vram_pct": samples.reading(96.0)}) == [("critical", "GPU memory is 96% full, past its critical limit of 95%", "workloads")]
    assert problems(cfg, {"fs.home": samples.disk("/home", 88.0)}) == [("warning", "The disk at /home is 88% full, past its warning limit of 85%", "hardware")]


def test_the_worst_problems_come_first(cfg):
    found = problems(cfg, {"cpu.temp_c": samples.reading(83.0), "memory.used_pct": samples.reading(99.9)})
    assert [level for level, _, _ in found] == ["critical", "warning"]


def test_disks_services_and_sessions_can_be_problems(cfg):
    services = samples.reading({"nginx": "failed", "docker": "active", "ollama": "inactive"})
    two = samples.reading({"nginx": "failed", "docker": "ERROR"})
    assert problems(cfg, {"fs.x": samples.disk("/mnt/x", 10.0, mode="ro")}) == [("critical", "The disk at /mnt/x is read-only, so nothing can be saved to it", "protection")]
    assert problems(cfg, {"services.summary": services}) == [("critical", "The nginx service has failed", "protection")]
    assert problems(cfg, {"services.summary": two}) == [("critical", "2 services have failed: docker and nginx", "protection")]
    dirty = {"ntfs_shared": {"mounted": True, "mountpoint": "/mnt/shared", "dirty_warning": True}}
    assert problems(cfg, audit=dirty)[0][1] == "The disk at /mnt/shared was not unmounted cleanly and may have errors"
    assert problems(cfg, recovery={"current_boot_id": "now"}) == [("warning", "The last session ended without a clean shutdown", "recovery")]


@pytest.mark.parametrize("state", [{"daemon_up": False}, {"paused": True}])
def test_old_readings_say_nothing_about_now(cfg, state):
    readings = {"cpu.temp_c": samples.reading(120.0), "services.summary": samples.reading({"nginx": "failed"})}
    assert problems(cfg, readings) and problems(cfg, readings, **state) == []


def test_a_crash_report_only_counts_for_the_session_before_this_one():
    report = {"current_boot_id": "b"}
    assert words.session_ended_badly(report, "b")
    assert not words.session_ended_badly(report, "c")  # weeks ago
    assert not words.session_ended_badly({}, None) and not words.session_ended_badly(report, None) and not words.session_ended_badly(None, "b")


@pytest.mark.parametrize(("sysrq", "expected"), [
    ({}, None),
    ({"error": "permission denied"}, "The emergency keys setting could not be read"),
    ({"value": 244, "target": 244, "target_met": True}, None),
    ({"value": 176, "target": 176, "target_met": True, "reisub_ready": False}, None),
    ({"value": 176, "target": 244, "target_met": False}, "Some emergency keys are turned off"),
    ({"value": 0, "target": 244, "target_met": False}, "Emergency keys are turned off"),
    ({"value": 1, "target": 0, "target_met": False}, "Emergency keys are on, but your settings want them off"),
    ({"value": 176, "reisub_ready": False}, "Some emergency keys are turned off"),
])
def test_emergency_keys(sysrq, expected):
    assert words.sysrq_problem(sysrq) == expected


# ---------------------------------------------------------------- events


def stored(*events):
    """Events in the order they happened, as the daemon returns them: numbered, newest first."""
    return [{"id": i, **event} for i, event in enumerate(events, 1)][::-1]


def limit(when, state, value=None, metric="cpu.temp_c"):
    return {"ts": when, "category": "threshold", "severity": state, "metric": metric, "message": "raw", "data": {"value": value}}


def service(when, message):
    return {"ts": when, "category": "daemon", "severity": "INFO", "message": message}


def lines(*events, now=NOW):
    return [(words.clock(e.at), plain(e.text), e.level) for e in words.event_entries(stored(*events), now)]


def test_the_start_and_end_of_a_limit_become_one_line():
    assert lines(limit(at(17, 0), "WARN", 83), limit(at(17, 1), "CRITICAL", 99), limit(at(17, 2), "NORMAL", 70)) == [
        ("17:00", "CPU reached 99 °C (critical), past its limit for 2 min", "critical")]
    assert lines(limit(at(17, 0), "WARN", 83)) == [("17:00", "CPU reached 83 °C and is still past its limit", "warning")]
    assert lines(limit(at(17, 0), "NORMAL", 63)) == [("17:00", "CPU is back within its limits, at 63 °C", "ok")]


def test_nothing_is_still_going_on_after_the_service_restarted():
    assert lines(limit(at(16), "WARN", 83), service(at(17), "LSG daemon v0.1.0 started")) == [
        ("17:00", "Monitoring started (LSG 0.1.0)", "ok"), ("16:00", "CPU reached 83 °C, past its limit", "warning")]


def test_gpu_wake_ups_name_who_caused_them():
    started, info = at(17), {"started_at": at(17), "culprits": [{"comm": "gnome-shell"}, {"comm": "firefox"}, {"comm": "firefox"}]}
    wake = {"ts": started, "category": "gpu_wake", "severity": "INFO", "message": "woke from D3cold", "data": info}
    sleep = {"ts": at(17, 1), "category": "gpu_sleep", "severity": "INFO", "message": "x", "data": {"started_at": started, "active_duration_sec": 41}}
    [entry] = words.event_entries(stored(wake, sleep), NOW)
    assert (plain(entry.text), entry.detail, entry.level) == ("GPU woke for 41 s", "Opened by gnome-shell and firefox", "ok")
    assert [text for _, text, _ in lines(wake)] == ["GPU woke and is still awake"]
    assert [text for _, text, _ in lines(sleep)] == ["GPU went to sleep after being awake for 41 s"]


def test_other_events():
    assert [text for _, text, _ in lines(service(at(14), "LSG daemon paused"), service(at(15), "Monitoring resumed"), service(at(16), "LSG daemon stopped"))] == [
        "Monitoring stopped", "Monitoring resumed", "Monitoring was paused"]
    assert lines({"ts": at(15), "category": "recovery", "severity": "WARN", "message": "raw"}) == [
        ("15:00", "The session before this one ended without a clean shutdown", "warning")]
    assert lines({"ts": at(15), "category": "disk_check", "severity": "ERROR", "message": ""}) == [("15:00", "Disk check", "critical")]
    assert lines({"ts": "?", "category": "daemon", "message": "started"}, {"category": None}) == []


def test_early_events_with_a_wrong_clock_stay_in_order():
    """The clock runs ahead at boot until it is corrected, so an early event can be stamped in the future."""
    assert [(when, text) for when, text, _ in lines(service(at(23, 30), "LSG daemon started"), service(at(17, 58), "LSG daemon paused"))] == [
        ("17:58", "Monitoring was paused"), ("17:58", "Monitoring started")]


def test_runs_of_similar_events_fold_into_one_line():
    heat = [e for m in (0, 10, 20, 30) for e in (limit(at(17, m), "WARN", 83 + m / 10), limit(at(17, m + 1), "NORMAL", 60))]
    [run] = words.group_runs(words.event_entries(stored(*heat), NOW))
    assert (plain(run.text), run.level, len(run.parts)) == ("CPU passed its limit 4 times, reaching 86 °C", "warning", 4)
    few = words.group_runs(words.event_entries(stored(*heat[:4]), NOW))
    assert len(few) == 2 and not few[0].parts


def test_a_run_stays_within_one_day():
    heat = [e for day in (2, 1, 0) for e in (limit(at(17, 0, day), "WARN", 83), limit(at(17, 1, day), "NORMAL", 60))]
    assert len(words.group_runs(words.event_entries(stored(*heat), NOW))) == 3


def test_gpu_runs_add_up_the_time_awake():
    entries = [e for e in words.group_runs(words.event_entries(samples.events("normal"))) if e.parts and e.kind == "gpu"]
    assert plain(entries[0].text) == "GPU woke 4 times, awake for 2 min 4 s in total"
    assert entries[0].detail == "Opened mostly by firefox, code and gnome-shell"


def test_no_raw_log_words_reach_the_reader():
    for kind in samples.KINDS:
        for entry in words.event_entries(samples.events(kind)):
            assert not any(raw in f"{entry.text} {entry.detail}" for raw in ("D3cold", "dGPU", "temp_c", "->", "daemon", "{")), entry


# ---------------------------------------------------------------- processes


def test_programs_get_the_name_the_kernel_cut_short():
    assert words.program_name({"comm": "evolution-data-", "cmdline": "/usr/libexec/evolution-data-server --x"}) == "evolution-data-server"
    assert words.program_name({"comm": "node", "cmdline": "/usr/lib/other"}) == "node"
    assert words.program_name({"comm": "", "cmdline": "/usr/bin/worker -v"}) == "worker"
    assert words.program_name({}) == "an unknown program"


def test_process_states():
    assert words.process_state("S") == ("Sleeping", "ok") and words.process_state("Z") == ("Zombie", "warning")
    assert words.process_state("?") == ("—", "ok") and words.process_state(None) == ("—", "ok") and words.process_state("W") == ("W", "ok")


@pytest.mark.parametrize(("code", "ended", "expected"), [
    (None, None, ("Still running", "ok")),
    (0, "t", ("Finished", "ok")),
    (1, "t", ("Exit code 1", "ok")),  # grep and test answer "no" this way
    (255, "t", ("Exit code 255", "ok")),
    (134, "t", ("Crashed (signal 6)", "critical")),
    (139, "t", ("Crashed (signal 11)", "critical")),
    (137, "t", ("Killed (signal 9)", "warning")),
    (143, "t", ("Stopped (signal 15)", "ok")),
    (None, "t", ("Ended", "ok")),
    ("?", "t", ("Ended", "ok")),
    (-1, "t", ("Ended", "ok")),
    (True, "t", ("Ended", "ok")),
])
def test_how_a_process_ended(code, ended, expected):
    assert words.exit_result(code, ended) == expected
