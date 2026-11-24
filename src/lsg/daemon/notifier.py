from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from lsg.common.runner import run_command


@dataclass(frozen=True)
class PendingNotice:
    title: str
    body: str
    urgency: str = "normal"


class Notifier:
    def __init__(self, enabled: bool = True, dry_run: bool = False) -> None:
        self.enabled = enabled
        self.dry_run = dry_run
        self._queue: deque[PendingNotice] = deque(maxlen=25)

    def send(self, title: str, body: str, urgency: str = "normal") -> bool:
        if not self.enabled or self.dry_run:
            return False
        res = run_command(
            ["notify-send", "-a", "Linux System Guard", "-u", urgency, title, body],
            timeout=2.0,
        )
        if not res.ok:
            self._queue.append(PendingNotice(title=title, body=body, urgency=urgency))
            return False
        return True

    def flush(self) -> int:
        sent = 0
        while self._queue:
            item = self._queue[0]
            res = run_command(
                ["notify-send", "-a", "Linux System Guard", "-u", item.urgency, item.title, item.body],
                timeout=2.0,
            )
            if not res.ok:
                break
            self._queue.popleft()
            sent += 1
        return sent

    @property
    def queued_count(self) -> int:
        return len(self._queue)
