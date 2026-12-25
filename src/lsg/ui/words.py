"""Plain words for the dashboard: readings, times and events the way a person would say them."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import PurePath
from typing import Any, Callable, Iterable, Sequence

from lsg.protection.audit import REISUB_MASK

THIN = "\u202f"  # narrow no-break space between a number and its unit
MISSING = "—"

_twelve_hour = False


def use_twelve_hour_clock(on: bool) -> None:
    """Follow the desktop's clock format."""
    global _twelve_hour
    _twelve_hour = on


# ---------------------------------------------------------------- numbers


def is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def quantity(value: Any, unit: str, decimals: int = 0) -> str:
    return f"{value:,.{decimals}f}{THIN}{unit}" if is_number(value) else MISSING


def temperature(value: Any) -> str:
    return quantity(value, "°C")


def percent(value: Any) -> str:
    if not is_number(value):
        return MISSING
    shown = round(value)
    # Rounding must not claim that something is full while room is left
    return f"{99 if shown == 100 and value < 100 else shown}%"


def gib(value: Any) -> str:
    if is_number(value) and value >= 1024:
        return quantity(value / 1024, "TiB", 1)
    return quantity(value, "GiB", 0 if is_number(value) and value >= 100 else 1)


def part_of(used: float, total: float) -> str:
    """An amount in GiB out of all there is."""
    return f"{gib(used)} of {gib(total)}" if total >= 1024 else f"{used:,.1f} of {gib(total)}"


def _scaled(value: float, units: Sequence[str]) -> str:
    step = 0
    while value >= 1024 and step < len(units) - 1:
        value /= 1024
        step += 1
    return quantity(value, units[step], 1 if value < 10 and units[step] in ("GiB", "TiB") else 0)


def kib(value: Any) -> str:
    return _scaled(float(value), ("KiB", "MiB", "GiB", "TiB")) if is_number(value) else MISSING


def data_size(value: Any) -> str:
    return _scaled(float(value), ("B", "KiB", "MiB", "GiB", "TiB")) if is_number(value) else MISSING


def frequency(mhz: Any) -> str:
    return quantity(mhz / 1000, "GHz", 1) if is_number(mhz) else MISSING


def count(number: int, one: str, many: str | None = None) -> str:
    return f"{number:,} {one if number == 1 else many or one + 's'}"


def listing(items: Sequence[str], limit: int = 3) -> str:
    """Join names as prose, shortening long lists to 'a, b and 4 more'."""
    if len(items) > limit:
        shown = items[: max(1, limit - 1)]
        return f"{', '.join(shown)} and {len(items) - len(shown)} more"
    if len(items) < 2:
        return "".join(items)
    return f"{', '.join(items[:-1])} and {items[-1]}"


def capitalised(text: str) -> str:
    return text[:1].upper() + text[1:]


def sentence(text: str) -> str:
    """A reason given by a program, written like the rest of the page."""
    text = capitalised(text.strip())
    return text if not text or text.endswith((".", "!", "?")) else f"{text}."


# ---------------------------------------------------------------- times


def parse_time(raw: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(raw)).astimezone()
    except ValueError:
        return None


def seconds_between(start: Any, end: Any) -> float | None:
    a, b = parse_time(start), parse_time(end)
    return (b - a).total_seconds() if a and b and b >= a else None


def duration(seconds: Any) -> str:
    if not is_number(seconds) or seconds < 0:
        return MISSING
    if seconds < 1:
        return f"under 1{THIN}s"
    total = round(seconds)
    if 600 <= total < 3600:
        return f"{total // 60}{THIN}min"
    for size, big, small_size, small in ((86400, "d", 3600, "h"), (3600, "h", 60, "min"), (60, "min", 1, "s")):
        if total >= size:
            rest = total % size // small_size
            return f"{total // size}{THIN}{big}" + (f" {rest}{THIN}{small}" if rest else "")
    return f"{total}{THIN}s"


def clock(at: datetime, *, seconds: bool = False) -> str:
    if _twelve_hour:
        return at.strftime("%I:%M:%S %p" if seconds else "%I:%M %p").lstrip("0")
    return at.strftime("%H:%M:%S" if seconds else "%H:%M")


def day(when: date, today: date) -> str:
    """Name a day for a heading."""
    gap = (today - when).days
    if gap in (0, 1):
        return ("Today", "Yesterday")[gap]
    if when.year != today.year:
        return f"{when.day} {when.strftime('%B %Y')}"
    return f"{when.strftime('%A')}, {when.day} {when.strftime('%B')}"


def _date(at: datetime, today: date) -> str:
    gap = (today - at.date()).days
    if gap in (0, 1):
        return ("today", "yesterday")[gap]
    return f"{at.day} {at.strftime('%b')}" + (f" {at.year}" if at.year != today.year else "")


def stamp(raw: Any, now: datetime | None = None) -> str:
    """The shortest clear form of a point in time, for a column of them."""
    at = raw if isinstance(raw, datetime) else parse_time(raw)
    if at is None:
        return MISSING
    today = (now or datetime.now()).astimezone().date()
    return clock(at) if at.date() == today else f"{capitalised(_date(at, today))} {clock(at)}"


def moment(raw: Any, now: datetime | None = None) -> str:
    """Name a point in time inside a sentence."""
    at = raw if isinstance(raw, datetime) else parse_time(raw)
    if at is None:
        return MISSING
    today = (now or datetime.now()).astimezone().date()
    return clock(at) if at.date() == today else f"{_date(at, today)} at {clock(at)}"


def stretch(start: Any, end: Any, now: datetime | None = None) -> str:
    """Name a stretch of time by when it began and ended, as far as that is known."""
    a, b = parse_time(start), parse_time(end)
    if a is None or b is None or b < a:
        # A clock that was wrong at the start and corrected later puts the start after the end
        return f"Until {moment(b, now)}" if b is not None else f"From {moment(a, now)}" if a is not None else MISSING
    today = (now or datetime.now()).astimezone().date()
    if a.date() == b.date():
        return capitalised(f"{_date(a, today)}, {clock(a)} to {clock(b)}")
    return capitalised(f"{_date(a, today)} {clock(a)} to {_date(b, today)} {clock(b)}")


def at_moment(raw: Any, now: datetime | None = None) -> str:
    """The same point in time with the word a sentence needs before it."""
    text = moment(raw, now)
    if " at " not in text:
        return f"at {text}"
    return text if text.startswith("yesterday") else f"on {text}"


# ---------------------------------------------------------------- readings


def value_of(readings: dict[str, Any], key: str) -> float | None:
    reading = readings.get(key) or {}
    value = reading.get("value")
    return float(value) if reading.get("status") == "OK" and is_number(value) else None


def gpu_state(readings: dict[str, Any]) -> str:
    """'awake', 'asleep', 'unreadable', or 'absent' when no supported GPU has been found."""
    seen = {(readings.get(key) or {}).get("status") for key in ("gpu.temp_c", "gpu.util_pct", "gpu.processes")}
    return next((state for status, state in (("SUSPENDED", "asleep"), ("OK", "awake"), ("ERROR", "unreadable")) if status in seen), "absent")


def unreadable(readings: dict[str, Any], key: str) -> str | None:
    """Why a reading failed, or None when it did not fail."""
    reading = readings.get(key) or {}
    return sentence(str(reading.get("reason") or "No reason was given")) if reading.get("status") == "ERROR" else None


def level(value: float | None, warn: float | None, crit: float | None) -> str:
    """Compare a reading with its limits: 'ok', 'warning' or 'critical'."""
    if value is None:
        return "ok"
    if crit is not None and value >= crit:
        return "critical"
    return "warning" if warn is not None and value >= warn else "ok"


def disks(readings: dict[str, Any]) -> list[dict[str, Any]]:
    """Watched filesystems, the system disk first."""
    found = [r["value"] for key, r in readings.items() if key.startswith("fs.") and isinstance(r.get("value"), dict)]
    return sorted(found, key=lambda fs: (fs.get("mountpoint") != "/", str(fs.get("mountpoint"))))


def disk_name(mountpoint: str) -> str:
    if mountpoint == "/":
        return "System disk"
    return f"{capitalised(PurePath(mountpoint).name or mountpoint)} disk"


# ---------------------------------------------------------------- problems


@dataclass(frozen=True)
class Problem:
    """Something the owner should look at, and the page that shows it."""

    level: str
    text: str
    page: str


def session_ended_badly(report: Any, boot_id: Any) -> bool:
    """Whether a stored crash report is about the session just before this one.

    The daemon keeps the last report for good, so one from weeks ago is still there.
    """
    return isinstance(report, dict) and bool(boot_id) and report.get("current_boot_id") == boot_id


def sysrq_problem(sysrq: dict[str, Any]) -> str | None:
    value = sysrq.get("value")
    if value is None:
        return "The emergency keys setting could not be read" if sysrq.get("error") else None
    if sysrq.get("target_met", sysrq.get("reisub_ready", False)):
        return None
    if sysrq.get("target", REISUB_MASK) == 0:
        return "Emergency keys are on, but your settings want them off"
    return "Emergency keys are turned off" if value == 0 else "Some emergency keys are turned off"


def failed_services(readings: dict[str, Any]) -> list[str]:
    services = (readings.get("services.summary") or {}).get("value")
    if not isinstance(services, dict):
        return []
    return sorted(str(name) for name, state in services.items() if str(state).lower() in ("failed", "error"))


def find_problems(data: dict[str, Any], cfg: dict[str, Any]) -> list[Problem]:
    """Everything that is past a limit or broken, worst first."""
    # Without the daemon, or while it is paused, the readings are old ones that say nothing about now
    readings, limits = (data.get("readings") or {}) if data["daemon_up"] and not data["paused"] else {}, cfg["thresholds"]
    found: list[Problem] = []

    def check(value: float | None, warn: float, crit: float, text: str, fmt: Callable[[Any], str], page: str) -> None:
        state = level(value, warn, crit)
        if state != "ok":
            limit = crit if state == "critical" else warn
            found.append(Problem(state, f"{text.replace('#', fmt(value))}, past its {state} limit of {fmt(limit)}", page))

    cpu, gpu, memory, disk = (limits[k] for k in ("cpu", "gpu", "memory", "filesystem"))
    check(value_of(readings, "cpu.temp_c"), cpu["warn_temp_c"], cpu["crit_temp_c"], "The CPU is at #", temperature, "hardware")
    check(value_of(readings, "gpu.temp_c"), gpu["warn_temp_c"], gpu["crit_temp_c"], "The GPU is at #", temperature, "hardware")
    check(value_of(readings, "memory.used_pct"), memory["warn_used_pct"], memory["crit_used_pct"], "Memory is # full", percent, "processes")
    check(value_of(readings, "gpu.vram_pct"), gpu["warn_vram_pct"], gpu["crit_vram_pct"], "GPU memory is # full", percent, "workloads")
    for fs in disks(readings):
        if not fs.get("mounted"):
            continue
        where, used = str(fs.get("mountpoint")), fs.get("used_pct")
        if fs.get("mode") == "ro":
            found.append(Problem("critical", f"The disk at {where} is read-only, so nothing can be saved to it", "protection"))
        check(float(used) if is_number(used) else None, disk["warn_used_pct"], disk["crit_used_pct"], f"The disk at {where} is # full", percent, "hardware")

    audit = data.get("audit") or {}
    shared = audit.get("ntfs_shared") or {}
    if shared.get("mounted") and shared.get("dirty_warning"):
        found.append(Problem("warning", f"The disk at {shared.get('mountpoint')} was not unmounted cleanly and may have errors", "protection"))
    failed = failed_services(readings)
    if failed:
        text = f"The {failed[0]} service has failed" if len(failed) == 1 else f"{len(failed)} services have failed: {listing(failed)}"
        found.append(Problem("critical", text, "protection"))
    keys = sysrq_problem(audit.get("sysrq") or {})
    if keys:
        found.append(Problem("warning", keys, "protection"))
    if session_ended_badly(data.get("recovery"), data.get("boot_id")):
        found.append(Problem("warning", "The last session ended without a clean shutdown", "recovery"))
    return sorted(found, key=lambda p: p.level != "critical")


# ---------------------------------------------------------------- events


@dataclass(frozen=True)
class Entry:
    """One line of the event history. A run of similar lines is one entry with parts."""

    at: datetime
    text: str
    level: str = "ok"
    kind: str = "other"
    detail: str = ""
    peak: float | None = None
    seconds: float | None = None
    programs: tuple[str, ...] = ()
    parts: tuple[Entry, ...] = ()


_METRICS: dict[str, tuple[str, Callable[[Any], str]]] = {
    "cpu.temp_c": ("CPU", temperature),
    "gpu.temp_c": ("GPU", temperature),
    "gpu.vram_pct": ("GPU memory", percent),
    "memory.used_pct": ("Memory", percent),
}
_LEVELS = {"WARN": "warning", "WARNING": "warning", "CRITICAL": "critical", "CRIT": "critical", "ERROR": "critical"}
_RANK = {"ok": 0, "warning": 1, "critical": 2}
RUN_LENGTH = 3  # shorter runs stay as separate lines


def program_name(proc: dict[str, Any]) -> str:
    """A program's full name; the kernel cuts names at 15 characters but the command line does not."""
    name = str(proc.get("comm") or proc.get("name") or "").strip()
    full = PurePath(str(proc.get("cmdline") or "").split(" ")[0]).name
    return full if len(name) == 15 and full.startswith(name) else name or full or "an unknown program"


def _metric(metric: str) -> tuple[str, Callable[[Any], str]]:
    fallback = capitalised(metric.replace("_", " ").replace(".", " ")) or "A reading"
    return _METRICS.get(metric, (fallback, str))


@dataclass
class _Episode:
    """A metric that is past its limit until it reports normal again."""

    at: datetime
    metric: str
    level: str
    peak: float | None

    def entry(self, ending: str, seconds: float | None = None) -> Entry:
        name, say = _metric(self.metric)
        reached = say(self.peak) if self.peak is not None else "a level"
        return Entry(self.at, f"{name} reached {reached}{_critical(self.level)}{ending}", self.level, self.metric, "", self.peak, seconds)


def _critical(state: str) -> str:
    return " (critical)" if state == "critical" else ""


def _service_text(message: str) -> str:
    low = message.lower()
    if "paused" in low:
        return "Monitoring was paused"
    if "resumed" in low:
        return "Monitoring resumed"
    if "stopped" in low:
        return "Monitoring stopped"
    if "started" in low:
        version = next((w[1:] for w in message.split() if w.startswith("v") and w[1:2].isdigit()), "")
        return f"Monitoring started (LSG {version})" if version else "Monitoring started"
    return message


def _gpu_entry(at: datetime, info: dict[str, Any], text: str, seconds: float | None = None) -> Entry:
    names = tuple(dict.fromkeys(program_name(c) for c in info.get("culprits") or [] if isinstance(c, dict)))
    detail = f"Opened by {listing(names, 4)}" if names else ""
    return Entry(at, text, "ok", "gpu", detail, seconds=seconds, programs=names)


class _Pairing:
    """Joins the start and end records of an episode while walking through events in time order."""

    def __init__(self) -> None:
        self.entries: list[Entry] = []
        self.episodes: dict[str, _Episode] = {}
        self.wakes: dict[str, tuple[datetime, dict[str, Any]]] = {}

    def limit(self, at: datetime, metric: str, state: str | None, value: float | None) -> None:
        episode = self.episodes.get(metric)
        if state is not None:
            if episode is None:
                self.episodes[metric] = _Episode(at, metric, state, value)
                return
            episode.level = max(episode.level, state, key=_RANK.__getitem__)
            episode.peak = max((v for v in (episode.peak, value) if v is not None), default=None)
        elif episode is not None:
            del self.episodes[metric]
            lasted = (at - episode.at).total_seconds()
            self.entries.append(episode.entry(f", past its limit for {duration(lasted)}", lasted))
        else:
            name, say = _metric(metric)
            back = f", at {say(value)}" if value is not None else ""
            self.entries.append(Entry(at, f"{name} is back within its limits{back}", "ok", metric))

    def gpu_slept(self, at: datetime, info: dict[str, Any]) -> None:
        woke, lasted = self.wakes.pop(str(info.get("started_at")), None), info.get("active_duration_sec")
        spent = f" for {duration(lasted)}" if is_number(lasted) else ""
        if woke is not None:
            self.entries.append(_gpu_entry(*woke, f"GPU woke{spent}", lasted))
        else:
            text = f"GPU went to sleep after being awake{spent}" if spent else "GPU went to sleep"
            self.entries.append(Entry(at, text, "ok", "gpu", seconds=lasted))

    def close(self, *, still_going: bool) -> None:
        """Write out starts whose end was never seen."""
        self.entries += [e.entry(" and is still past its limit" if still_going else ", past its limit") for e in self.episodes.values()]
        text = "GPU woke and is still awake" if still_going else "GPU woke"
        self.entries += [_gpu_entry(at, info, text) for at, info in self.wakes.values()]
        self.episodes.clear()
        self.wakes.clear()


def _in_order(events: Iterable[dict[str, Any]], now: datetime) -> list[tuple[datetime, dict[str, Any]]]:
    """Events oldest first with believable times.

    A clock that is wrong at boot and corrected later stamps early events hours ahead. The order
    they were stored in is still right, so no event may be later than the one that follows it.
    """
    timed = [(at, e) for e in events if (at := parse_time(e.get("ts"))) is not None]
    timed.sort(key=lambda pair: (pair[1].get("id") or 0, pair[0]), reverse=True)
    latest, ordered = now, []
    for at, event in timed:
        latest = min(at, latest)
        ordered.append((latest, event))
    return ordered[::-1]


def event_entries(events: Iterable[dict[str, Any]], now: datetime | None = None) -> list[Entry]:
    """Turn stored events into readable lines, newest first, joining each start with its end."""
    pairing = _Pairing()
    for at, event in _in_order(events, (now or datetime.now()).astimezone()):
        info = event["data"] if isinstance(event.get("data"), dict) else {}
        category, message = str(event.get("category")), str(event.get("message") or "")
        state = _LEVELS.get(str(event.get("severity") or "").upper())
        if category == "threshold":
            value = info.get("value")
            pairing.limit(at, str(event.get("metric") or ""), state, float(value) if is_number(value) else None)
        elif category == "gpu_wake":
            pairing.wakes[str(info.get("started_at") or event.get("ts"))] = (at, info)
        elif category == "gpu_sleep":
            pairing.gpu_slept(at, info)
        elif category == "daemon":
            text = _service_text(message)
            if text.startswith("Monitoring started"):
                pairing.close(still_going=False)
            pairing.entries.append(Entry(at, text, state or "ok", "service"))
        elif category == "recovery":
            pairing.entries.append(Entry(at, "The session before this one ended without a clean shutdown", state or "warning", "recovery"))
        else:
            pairing.entries.append(Entry(at, message or capitalised(category.replace("_", " ")), state or "ok"))
    pairing.close(still_going=True)
    return sorted(reversed(pairing.entries), key=lambda e: e.at, reverse=True)  # of two at the same time, the later one first


def _run_entry(run: Sequence[Entry]) -> Entry:
    newest = run[0]
    if newest.kind == "gpu":
        awake = sum(e.seconds or 0 for e in run)
        used = Counter(name for e in run for name in e.programs)
        text = f"GPU woke {len(run)} times" + (f", awake for {duration(awake)} in total" if awake else "")
        detail = f"Opened mostly by {listing([n for n, _ in used.most_common(3)])}" if used else ""
        return Entry(newest.at, text, "ok", "gpu", detail, seconds=awake, parts=tuple(run))
    name, say = _metric(newest.kind)
    worst = max((e.level for e in run), key=_RANK.__getitem__)
    peak = max((e.peak for e in run if e.peak is not None), default=None)
    text = f"{name} passed its limit {len(run)} times" + (f", reaching {say(peak)}{_critical(worst)}" if peak is not None else "")
    return Entry(newest.at, text, worst, newest.kind, peak=peak, parts=tuple(run))


def group_runs(entries: Sequence[Entry]) -> list[Entry]:
    """Fold neighbouring lines about the same thing on the same day into one."""
    grouped: list[Entry] = []
    start = 0
    while start < len(entries):
        first, end = entries[start], start + 1
        repeats = first.kind == "gpu" or first.kind in _METRICS
        while repeats and end < len(entries) and entries[end].kind == first.kind and entries[end].at.date() == first.at.date():
            end += 1
        run = entries[start:end]
        grouped += [_run_entry(run)] if len(run) >= RUN_LENGTH else run
        start = end
    return grouped


# ---------------------------------------------------------------- processes

PROCESS_STATES = {
    "R": "Running", "S": "Sleeping", "I": "Idle", "D": "Waiting for a disk", "T": "Stopped",
    "t": "Being traced", "Z": "Zombie", "X": "Ended", "x": "Ended",
}
_CRASH_SIGNALS = frozenset({3, 4, 5, 6, 7, 8, 11, 31})
_POLITE_SIGNALS = frozenset({1, 2, 13, 15})
_LAST_SIGNAL = 64


def process_state(raw: Any) -> tuple[str, str]:
    """Words and level for a kernel process state letter."""
    code = str(raw or "").strip()
    if not code or code == "?":
        return MISSING, "ok"
    return PROCESS_STATES.get(code, code), "warning" if code == "Z" else "ok"


def exit_result(exit_code: Any, ended_at: Any) -> tuple[str, str]:
    """How a recorded process ended, in words, and its level."""
    if not ended_at and exit_code is None:
        return "Still running", "ok"
    if not isinstance(exit_code, int) or isinstance(exit_code, bool) or exit_code < 0:
        return "Ended", "ok"
    if exit_code == 0:
        return "Finished", "ok"
    signal = exit_code - 128
    if not 1 <= signal <= _LAST_SIGNAL:
        return f"Exit code {exit_code}", "ok"  # many programs report "no" or "not found" this way
    if signal in _CRASH_SIGNALS:
        return f"Crashed (signal {signal})", "critical"
    if signal in _POLITE_SIGNALS:
        return f"Stopped (signal {signal})", "ok"
    return f"Killed (signal {signal})", "warning"
