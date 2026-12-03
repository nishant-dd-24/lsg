from __future__ import annotations

import os
import shutil
import threading
from collections import deque
from dataclasses import dataclass

from lsg.common.runner import run_command

VALID_URGENCIES = {"low", "normal", "critical"}


def _desktop_notifications_available() -> bool:
    """Return True only when notify-send and a D-Bus user session bus exist."""
    return shutil.which("notify-send") is not None and bool(os.environ.get("DBUS_SESSION_BUS_ADDRESS"))


@dataclass(frozen=True)
class PendingNotice:
    title: str
    body: str
    urgency: str = "normal"


class Notifier:
    def __init__(self, enabled: bool = True, dry_run: bool = False) -> None:
        self.enabled = enabled
        self.dry_run = dry_run
        self._lock = threading.Lock()
        self._queue: deque[PendingNotice] = deque(maxlen=25)

    def send(self, title: str, body: str, urgency: str = "normal") -> bool:
        if not self.enabled or self.dry_run or not _desktop_notifications_available():
            return False
        urg = urgency if urgency in VALID_URGENCIES else "normal"
        res = run_command(
            ["notify-send", "-a", "Linux System Guard", "-u", urg, "--", title, body],
            timeout=2.0,
        )
        if not res.ok:
            with self._lock:
                self._queue.append(PendingNotice(title=title, body=body, urgency=urg))
            return False
        return True

    def flush(self) -> int:
        if not self.enabled or self.dry_run or not _desktop_notifications_available():
            return 0
        sent = 0
        while True:
            with self._lock:
                if not self._queue:
                    break
                item = self._queue[0]
            res = run_command(
                ["notify-send", "-a", "Linux System Guard", "-u", item.urgency, "--", item.title, item.body],
                timeout=2.0,
            )
            if not res.ok:
                break
            with self._lock:
                if self._queue and self._queue[0] == item:
                    self._queue.popleft()
            sent += 1
        return sent

    @property
    def queued_count(self) -> int:
        with self._lock:
            return len(self._queue)
