import time
from lsg.common.runner import run_command


def test_runner_success():
    res = run_command(["echo", "lsg-ok"], timeout=2.0)
    assert res.ok
    assert res.stdout.strip() == "lsg-ok"


def test_runner_missing_binary():
    res = run_command(["__lsg_nonexistent_cmd__"], timeout=1.0)
    assert not res.ok
    assert not res.timed_out
    assert res.error


def test_runner_timeout_kills_process_group():
    t0 = time.monotonic()
    res = run_command(["sleep", "5"], timeout=0.2)
    elapsed = time.monotonic() - t0
    assert res.timed_out
    assert not res.ok
    assert elapsed < 1.5
