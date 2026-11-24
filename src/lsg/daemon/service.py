from __future__ import annotations

import asyncio
import json
import os
import signal
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from lsg import __version__
from lsg.collectors.filesystems import FilesystemCollector
from lsg.collectors.gpu import GpuCollector
from lsg.collectors.services import ServiceCollector
from lsg.collectors.system import SystemCollector
from lsg.common.logging import configure_logging
from lsg.common.models import Reading
from lsg.daemon.notifier import Notifier
from lsg.daemon.policy import PolicyEngine, Severity, ThresholdRule
from lsg.recovery.tracker import check_and_update_boot_session, mark_clean_shutdown
from lsg.storage.db import Storage


def default_socket_path() -> Path:
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    return runtime / "lsg" / "lsgd.sock"


def build_rules_from_config(cfg: dict[str, Any]) -> list[ThresholdRule]:
    dwell = cfg["notifications"]["dwell_checks"]
    cooldown = cfg["notifications"]["cooldown_sec"]
    return [
        ThresholdRule(
            metric="cpu.temp_c",
            warn_enter=cfg["thresholds"]["cpu"]["warn_temp_c"],
            crit_enter=cfg["thresholds"]["cpu"]["crit_temp_c"],
            hysteresis=cfg["thresholds"]["cpu"]["hysteresis_c"],
            dwell_checks=dwell,
            cooldown_sec=cooldown,
        ),
        ThresholdRule(
            metric="gpu.temp_c",
            warn_enter=cfg["thresholds"]["gpu"]["warn_temp_c"],
            crit_enter=cfg["thresholds"]["gpu"]["crit_temp_c"],
            hysteresis=cfg["thresholds"]["gpu"]["hysteresis_c"],
            dwell_checks=dwell,
            cooldown_sec=cooldown,
        ),
        ThresholdRule(
            metric="gpu.vram_pct",
            warn_enter=cfg["thresholds"]["gpu"]["warn_vram_pct"],
            crit_enter=cfg["thresholds"]["gpu"]["crit_vram_pct"],
            hysteresis=3.0,
            dwell_checks=dwell,
            cooldown_sec=cooldown,
        ),
        ThresholdRule(
            metric="memory.used_pct",
            warn_enter=cfg["thresholds"]["memory"]["warn_used_pct"],
            crit_enter=cfg["thresholds"]["memory"]["crit_used_pct"],
            hysteresis=3.0,
            dwell_checks=dwell,
            cooldown_sec=cooldown,
        ),
    ]


def build_default_collectors(cfg: dict[str, Any]) -> list[Callable[[], list[Reading]]]:
    sys_c = SystemCollector()
    gpu_c = GpuCollector()
    fs_c = FilesystemCollector(cfg["protection"]["watch_mounts"])
    svc_c = ServiceCollector()
    return [sys_c.collect, gpu_c.collect, fs_c.collect, svc_c.collect]


class LSGDaemon:
    def __init__(
        self,
        cfg: dict[str, Any],
        storage: Storage | None = None,
        socket_path: Path | None = None,
        collectors: list[Callable[[], list[Reading]]] | None = None,
    ) -> None:
        self.cfg = cfg
        self.logger = configure_logging(cfg["logging"]["level"])
        self.storage = storage or Storage()
        self.socket_path = socket_path or default_socket_path()
        self.policy = PolicyEngine(build_rules_from_config(cfg))
        self.notifier = Notifier(
            enabled=cfg["notifications"]["enabled"],
            dry_run=cfg["protection"]["dry_run"],
        )
        self.collectors = collectors if collectors is not None else build_default_collectors(cfg)
        self.paused = False
        self.started_at = datetime.now(timezone.utc).isoformat()
        self._stop_event = asyncio.Event()

    def run_cycle(self) -> list[Reading]:
        if self.paused:
            return []
        collected: list[Reading] = []
        for fn in self.collectors:
            try:
                readings = fn()
            except Exception as exc:
                self.logger.error("collector_failed", extra={"lsg_extra": {"error": str(exc)}})
                continue
            for r in readings:
                collected.append(r)
                self.storage.record_reading(r)
                dec = self.policy.evaluate(r)
                if dec and dec.changed:
                    self.storage.record_event(
                        category="threshold",
                        severity=dec.new_state.value,
                        metric=r.metric,
                        message=f"{r.metric} transitioned {dec.prev_state.value} -> {dec.new_state.value} ({r.value}{r.unit})",
                        data={"value": r.value, "unit": r.unit},
                    )
                    if dec.should_notify:
                        urg = "critical" if dec.new_state == Severity.CRITICAL else "normal"
                        self.notifier.send(
                            f"LSG {dec.new_state.value}: {r.metric}",
                            f"Current reading: {r.value}{r.unit}",
                            urgency=urg,
                        )
        self.storage.set_state(
            "daemon",
            {
                "version": __version__,
                "paused": self.paused,
                "started_at": self.started_at,
                "last_cycle": datetime.now(timezone.utc).isoformat(),
            },
        )
        return collected

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw = await asyncio.wait_for(reader.readline(), timeout=2.0)
            req = json.loads(raw.decode() or "{}")
            cmd = req.get("cmd", "status")
            if cmd == "ping":
                resp: dict[str, Any] = {"ok": True, "pong": True}
            elif cmd == "pause":
                self.paused = True
                self.storage.record_event("daemon", "INFO", "Monitoring paused via control socket")
                resp = {"ok": True, "paused": True}
            elif cmd == "resume":
                self.paused = False
                self.storage.record_event("daemon", "INFO", "Monitoring resumed via control socket")
                resp = {"ok": True, "paused": False}
            elif cmd == "events":
                limit = int(req.get("limit", 30))
                resp = {"ok": True, "events": self.storage.recent_events(limit=limit)}
            else:
                resp = {
                    "ok": True,
                    "version": __version__,
                    "paused": self.paused,
                    "started_at": self.started_at,
                    "observe_only": self.cfg["protection"]["observe_only"],
                    "readings": self.storage.latest_readings(),
                }
            writer.write((json.dumps(resp) + "\n").encode())
            await writer.drain()
        except Exception as exc:
            writer.write((json.dumps({"ok": False, "error": str(exc)}) + "\n").encode())
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def serve(self) -> None:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self.socket_path.exists():
            self.socket_path.unlink()
        server = await asyncio.start_unix_server(self._handle_client, path=str(self.socket_path))
        os.chmod(self.socket_path, 0o600)

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self._stop_event.set)
            except NotImplementedError:
                pass

        rec = check_and_update_boot_session(self.storage)
        if rec["unclean_shutdown"]:
            self.notifier.send("LSG Recovery Notice", "Previous session ended uncleanly. Open LSG Recovery tab for details.", urgency="normal")
        self.storage.record_event("daemon", "INFO", f"LSG daemon v{__version__} started")
        self.logger.info("daemon_started", extra={"lsg_extra": {"socket": str(self.socket_path)}})
        interval = self.cfg["polling"]["system_interval_sec"]
        try:
            while not self._stop_event.is_set():
                self.run_cycle()
                self.notifier.flush()
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
                except asyncio.TimeoutError:
                    pass
        finally:
            server.close()
            await server.wait_closed()
            self.socket_path.unlink(missing_ok=True)
            mark_clean_shutdown(self.storage)
            self.storage.record_event("daemon", "INFO", "LSG daemon stopped cleanly")
            self.storage.close()
