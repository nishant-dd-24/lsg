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
    warn_dwell: int = 0
    crit_dwell: int = 0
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
            track.warn_dwell = 0
            track.crit_dwell = 0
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

        if desired == Severity.CRITICAL:
            track.crit_dwell += 1
            track.warn_dwell += 1
        elif desired == Severity.WARN:
            track.crit_dwell = 0
            track.warn_dwell += 1
        else:
            track.crit_dwell = 0
            track.warn_dwell = 0

        if desired == prev:
            return PolicyDecision(
                metric=reading.metric, prev_state=prev, new_state=prev,
                changed=False, should_notify=False, value=val,
            )

        required = max(1, rule.dwell_checks)
        next_state = prev
        if prev == Severity.NORMAL:
            if track.crit_dwell >= required:
                next_state = Severity.CRITICAL
            elif track.warn_dwell >= required:
                next_state = Severity.WARN
            else:
                count = track.crit_dwell if desired == Severity.CRITICAL else track.warn_dwell
                return PolicyDecision(
                    metric=reading.metric, prev_state=prev, new_state=prev,
                    changed=False, should_notify=False, value=val,
                    reason=f"dwell {count}/{required}",
                )
        elif prev == Severity.WARN:
            if desired == Severity.NORMAL:
                next_state = Severity.NORMAL
            elif track.crit_dwell >= required:
                next_state = Severity.CRITICAL
            else:
                return PolicyDecision(
                    metric=reading.metric, prev_state=prev, new_state=prev,
                    changed=False, should_notify=False, value=val,
                    reason=f"dwell {track.crit_dwell}/{required}",
                )
        else:
            # Recoveries transition immediately once below hysteresis exit threshold
            next_state = desired

        track.state = next_state

        should_notify = False
        if next_state in (Severity.WARN, Severity.CRITICAL):
            if track.last_notify_ts == 0.0 or (t - track.last_notify_ts) >= rule.cooldown_sec:
                should_notify = True
                track.last_notify_ts = t

        return PolicyDecision(
            metric=reading.metric,
            prev_state=prev,
            new_state=next_state,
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
