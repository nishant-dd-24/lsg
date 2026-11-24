from __future__ import annotations

from lsg.common.models import Reading, ReadingStatus
from lsg.common.runner import run_command

DEFAULT_UNITS = [
    ("postgresql@16-main", "postgres-16"),
    ("docker", "docker"),
    ("php8.4-fpm", "php8.4-fpm"),
    ("ollama", "ollama"),
    ("redis-server", "redis"),
    ("mysql", "mysql"),
    ("nginx", "nginx"),
    ("apache2", "apache2"),
]


class ServiceCollector:
    def __init__(self, units: list[tuple[str, str]] | None = None, timeout: float = 3.0) -> None:
        self.units = units or DEFAULT_UNITS
        self.timeout = timeout

    def collect(self) -> list[Reading]:
        names = [u for u, _ in self.units]
        labels = {f"{u.removesuffix('.service')}.service": label for u, label in self.units}
        res = run_command(["systemctl", "show", *names, "-p", "Id,LoadState,ActiveState"], timeout=self.timeout)
        if not res.ok:
            return [Reading("services.summary", {}, ReadingStatus.ERROR, "systemctl", reason=res.error or res.stderr.strip())]

        summary: dict[str, str] = {}
        for block in res.stdout.strip().split("\n\n"):
            kv = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
            if kv.get("LoadState") == "loaded":
                uid = kv.get("Id", "")
                label = labels.get(uid, uid.removesuffix(".service"))
                summary[label] = kv.get("ActiveState", "unknown")

        return [Reading("services.summary", summary, ReadingStatus.OK, "systemctl")]
