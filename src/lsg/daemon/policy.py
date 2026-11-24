from __future__ import annotations

import time
from dataclasses import dataclass
from enum import Enum

from lsg.common.models import Reading, ReadingStatus


class Severity(str, Enum):
    NORMAL = "NORMAL"
    WARN = "WARN"
    CRITICAL = "CRITICAL"


@dataclass(frozen=True)
class ThresholdRule:
    metric: str
    warn_enter: float
    crit_enter: float
    hysteresis: float = 4.0
    dwell_checks: int = 2
    cooldown_sec: int = 300


@dataclass
class _MetricTrack:
    state: Severity = Severity.NORMAL
    pending_state: Severity | None = None
    pending_count: int = 0
    last_notify_ts: float = 0.0


@dataclass(frozen=True)
class PolicyDecision:
    metric: str
    prev_state: Severity
    new_state: Severity
    changed: bool
    should_notify: bool
    value: float | None
    reason: str = ""


class PolicyEngine:
    def __init__(self, rules: list[ThresholdRule]) -> None:
        self._rules = {r.metric: r for r in rules}
        self._tracks: dict[str, _MetricTrack] = {r.metric: _MetricTrack() for r in rules}

    def state_of(self, metric: str) -> Severity:
        return self._tracks[metric].state if metric in self._tracks else Severity.NORMAL

    def evaluate(self, reading: Reading, now: float | None = None) -> PolicyDecision | None:
        rule = self._rules.get(reading.metric)
        if rule is None:
            return None
        track = self._tracks[reading.metric]
        t = time.monotonic() if now is None else now
        prev = track.state

        if reading.status != ReadingStatus.OK or not isinstance(reading.value, (int, float)):
            track.pending_state = None
            track.pending_count = 0
            return PolicyDecision(
                metric=reading.metric,
                prev_state=prev,
                new_state=prev,
                changed=False,
                should_notify=False,
                value=None,
                reason=f"status={reading.status.value}",
            )

        val = float(reading.value)
        desired = self._compute_desired(val, prev, rule)

        if desired == prev:
            track.pending_state = None
            track.pending_count = 0
            return PolicyDecision(
                metric=reading.metric, prev_state=prev, new_state=prev,
                changed=False, should_notify=False, value=val,
            )

        # Escalations require dwell_checks; recoveries transition once below exit threshold
        is_escalation = (prev == Severity.NORMAL and desired in (Severity.WARN, Severity.CRITICAL)) or (
            prev == Severity.WARN and desired == Severity.CRITICAL
        )
        required = rule.dwell_checks if is_escalation else 1

        if track.pending_state == desired:
            track.pending_count += 1
        else:
            track.pending_state = desired
            track.pending_count = 1

        if track.pending_count < required:
            return PolicyDecision(
                metric=reading.metric, prev_state=prev, new_state=prev,
                changed=False, should_notify=False, value=val,
                reason=f"dwell {track.pending_count}/{required}",
            )

        track.state = desired
        track.pending_state = None
        track.pending_count = 0

        should_notify = False
        if desired in (Severity.WARN, Severity.CRITICAL):
            if track.last_notify_ts == 0.0 or (t - track.last_notify_ts) >= rule.cooldown_sec:
                should_notify = True
                track.last_notify_ts = t

        return PolicyDecision(
            metric=reading.metric,
            prev_state=prev,
            new_state=desired,
            changed=True,
            should_notify=should_notify,
            value=val,
        )

    @staticmethod
    def _compute_desired(val: float, cur: Severity, rule: ThresholdRule) -> Severity:
        if cur == Severity.CRITICAL:
            if val >= rule.crit_enter - rule.hysteresis:
                return Severity.CRITICAL
            if val >= rule.warn_enter - rule.hysteresis:
                return Severity.WARN
            return Severity.NORMAL
        if cur == Severity.WARN:
            if val >= rule.crit_enter:
                return Severity.CRITICAL
            if val >= rule.warn_enter - rule.hysteresis:
                return Severity.WARN
            return Severity.NORMAL
        # NORMAL
        if val >= rule.crit_enter:
            return Severity.CRITICAL
        if val >= rule.warn_enter:
            return Severity.WARN
        return Severity.NORMAL
