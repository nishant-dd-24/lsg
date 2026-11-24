"""Unit tests for Notifier queuing, flushing, dry_run, and argument hygiene."""
from __future__ import annotations

from unittest.mock import patch

from lsg.common.runner import CommandResult
from lsg.daemon.notifier import Notifier


def test_notifier_disabled_or_dry_run_skips():
    with patch("lsg.daemon.notifier.run_command") as mock_cmd:
        assert Notifier(enabled=False).send("t", "b") is False
        assert Notifier(enabled=True, dry_run=True).send("t", "b") is False
        mock_cmd.assert_not_called()


def test_notifier_uses_double_dash_and_sanitizes_urgency():
    ok_res = CommandResult(("notify-send",), 0, "", "", False, 5)
    n = Notifier(enabled=True, dry_run=False)
    with patch("lsg.daemon.notifier.run_command", return_value=ok_res) as mock_cmd:
        assert n.send("--bad-title", "body", urgency="bogus") is True
    mock_cmd.assert_called_once_with(
        ["notify-send", "-a", "Linux System Guard", "-u", "normal", "--", "--bad-title", "body"],
        timeout=2.0,
    )


def test_notifier_queues_and_flushes():
    fail_res = CommandResult(("notify-send",), 1, "", "no bus", False, 5)
    ok_res = CommandResult(("notify-send",), 0, "", "", False, 5)
    n = Notifier(enabled=True, dry_run=False)

    with patch("lsg.daemon.notifier.run_command", return_value=fail_res):
        assert n.send("Alert", "High temp", urgency="critical") is False
        assert n.queued_count == 1

    with patch("lsg.daemon.notifier.run_command", return_value=ok_res):
        assert n.flush() == 1
        assert n.queued_count == 0
