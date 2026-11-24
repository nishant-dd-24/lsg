from lsg.common.models import Reading, ReadingStatus
from lsg.daemon.policy import PolicyEngine, Severity, ThresholdRule


def test_hysteresis_dwell_and_cooldown():
    rule = ThresholdRule(metric="gpu.temp_c", warn_enter=80, crit_enter=86, hysteresis=4, dwell_checks=2, cooldown_sec=300)
    eng = PolicyEngine([rule])

    # 1st check above warn -> dwells (stays NORMAL)
    d1 = eng.evaluate(Reading("gpu.temp_c", 81, ReadingStatus.OK, "test"), now=100)
    assert d1.new_state == Severity.NORMAL and not d1.changed

    # 2nd check above warn -> enters WARN + notifies
    d2 = eng.evaluate(Reading("gpu.temp_c", 82, ReadingStatus.OK, "test"), now=110)
    assert d2.new_state == Severity.WARN and d2.changed and d2.should_notify

    # Drops to 78 (still above 80-4=76 exit) -> stays WARN (hysteresis!)
    d3 = eng.evaluate(Reading("gpu.temp_c", 78, ReadingStatus.OK, "test"), now=120)
    assert d3.new_state == Severity.WARN and not d3.changed

    # Drops to 75 (<= 76) -> returns to NORMAL
    d4 = eng.evaluate(Reading("gpu.temp_c", 75, ReadingStatus.OK, "test"), now=130)
    assert d4.new_state == Severity.NORMAL and d4.changed

    # Re-entering WARN inside 300s cooldown -> transitions but suppresses duplicate notification
    eng.evaluate(Reading("gpu.temp_c", 81, ReadingStatus.OK, "test"), now=140)
    d5 = eng.evaluate(Reading("gpu.temp_c", 82, ReadingStatus.OK, "test"), now=150)
    assert d5.new_state == Severity.WARN and d5.changed and not d5.should_notify


def test_suspended_does_not_alert():
    rule = ThresholdRule(metric="gpu.temp_c", warn_enter=80, crit_enter=86, dwell_checks=1)
    eng = PolicyEngine([rule])
    d = eng.evaluate(Reading("gpu.temp_c", None, ReadingStatus.SUSPENDED, "sysfs"), now=100)
    assert d.new_state == Severity.NORMAL and not d.should_notify


def test_mixed_warn_and_crit_dwell_escalates_to_warn():
    """Oscillating above warn_enter must not reset WARN dwell count."""
    rule = ThresholdRule(metric="cpu.temp_c", warn_enter=82, crit_enter=92, hysteresis=4, dwell_checks=3, cooldown_sec=300)
    eng = PolicyEngine([rule])

    d1 = eng.evaluate(Reading("cpu.temp_c", 84, ReadingStatus.OK, "test"), now=10)
    assert d1.new_state == Severity.NORMAL and not d1.changed

    d2 = eng.evaluate(Reading("cpu.temp_c", 95, ReadingStatus.OK, "test"), now=15)
    assert d2.new_state == Severity.NORMAL and not d2.changed

    d3 = eng.evaluate(Reading("cpu.temp_c", 85, ReadingStatus.OK, "test"), now=20)
    assert d3.new_state == Severity.WARN and d3.changed and d3.should_notify


def test_transient_critical_spike_suppressed_by_dwell():
    rule = ThresholdRule(metric="cpu.temp_c", warn_enter=82, crit_enter=92, hysteresis=4, dwell_checks=3, cooldown_sec=300)
    eng = PolicyEngine([rule])

    assert eng.evaluate(Reading("cpu.temp_c", 99, ReadingStatus.OK, "test"), now=10).new_state == Severity.NORMAL
    assert eng.evaluate(Reading("cpu.temp_c", 99, ReadingStatus.OK, "test"), now=15).new_state == Severity.NORMAL
    assert eng.evaluate(Reading("cpu.temp_c", 60, ReadingStatus.OK, "test"), now=20).new_state == Severity.NORMAL
    assert eng.state_of("cpu.temp_c") == Severity.NORMAL
