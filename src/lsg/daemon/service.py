from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import threading
import time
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
            dwell_checks=max(dwell, 3),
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
    gpu_c = GpuCollector(idle_backoff_sec=float(cfg["polling"].get("gpu_idle_backoff_sec", 35)))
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
        self._wake_event = asyncio.Event()
        self._cycle_count = 0
        self._cycle_lock = threading.Lock()
        self._ui_lease_until: float = 0.0
        self._ui_lease_duration_sec: float = 10.0
        self._ui_fast_interval_sec: float = 1.5

    def touch_ui_lease(self, now: float | None = None) -> None:
        """Activate or extend the temporary 1.5s fast-poll lease for an open dashboard."""
        now_t = time.monotonic() if now is None else now
        was_active = now_t < self._ui_lease_until
        self._ui_lease_until = now_t + self._ui_lease_duration_sec
        if not was_active:
            self._wake_event.set()

    def has_active_ui_lease(self, now: float | None = None) -> bool:
        now_t = time.monotonic() if now is None else now
        return now_t < self._ui_lease_until

    def effective_interval_sec(self, now: float | None = None) -> float:
        base = float(self.cfg["polling"]["system_interval_sec"])
        if self.has_active_ui_lease(now=now):
            return min(base, self._ui_fast_interval_sec)
        return base

    def _should_run_tier(self, tier_key: str) -> bool:
        """Return True when a polling tier is due this cycle."""
        fast = self.effective_interval_sec()
        slow = float(self.cfg["polling"].get(tier_key, fast))
        if slow <= fast:
            return True
        interval_cycles = max(1, round(slow / fast))
        # Bootstrap on cycle 1, then run every interval_cycles cycles
        return (self._cycle_count - 1) % interval_cycles == 0

    def run_cycle(self) -> list[Reading]:
        with self._cycle_lock:
            if self.paused:
                return []
            self._cycle_count += 1
            collected: list[Reading] = []

            for fn in self.collectors:
                obj = fn.__self__ if hasattr(fn, "__self__") else None
                skip = False
                if obj is not None:
                    if isinstance(obj, GpuCollector) and not self._should_run_tier("gpu_interval_sec"):
                        skip = True
                    elif isinstance(obj, FilesystemCollector) and not self._should_run_tier("filesystem_interval_sec"):
                        skip = True
                    elif isinstance(obj, ServiceCollector) and not self._should_run_tier("service_interval_sec"):
                        skip = True
                if skip:
                    continue
                try:
                    readings = fn()
                except Exception as exc:
                    self.logger.error("collector_failed", extra={"lsg_extra": {"error": str(exc)}})
                    continue
                if readings:
                    self.storage.record_readings(readings)
                for r in readings:
                    collected.append(r)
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

            # Periodic retention pruning (roughly hourly)
            fast = self.effective_interval_sec()
            prune_interval = max(1, round(3600.0 / fast))
            if self._cycle_count > 0 and self._cycle_count % prune_interval == 0:
                try:
                    raw_pruned, evt_pruned = self.storage.prune(
                        raw_retention_hours=self.cfg["storage"]["raw_retention_hours"],
                        event_retention_days=self.cfg["storage"]["event_retention_days"],
                    )
                    if raw_pruned or evt_pruned:
                        self.logger.info("prune_completed", extra={"lsg_extra": {"raw": raw_pruned, "events": evt_pruned}})
                except Exception as exc:
                    self.logger.error("prune_failed", extra={"lsg_extra": {"error": str(exc)}})

            return collected

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw = await asyncio.wait_for(reader.readline(), timeout=2.0)
            decoded = raw.decode().strip()
            if not decoded:
                req: dict[str, Any] = {}
            else:
                parsed = json.loads(decoded)
                if not isinstance(parsed, dict):
                    raise ValueError("request must be a JSON object")
                req = parsed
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
                limit = max(1, min(int(req.get("limit", 30)), 1000))
                resp = {"ok": True, "events": self.storage.recent_events(limit=limit)}
            elif cmd == "series":
                if req.get("ui_active") is True:
                    self.touch_ui_lease()
                limit = max(1, min(int(req.get("limit", 60)), 1000))
                metrics = req.get("metrics")
                metric = req.get("metric")
                if isinstance(metrics, list):
                    clean_metrics = [str(m) for m in metrics[:20]]
                    resp = {"ok": True, "series": self.storage.recent_series_batch(clean_metrics, limit=limit)}
                elif isinstance(metric, str) and metric:
                    resp = {"ok": True, "metric": metric, "series": self.storage.recent_series(metric, limit=limit)}
                else:
                    raise ValueError("series requires 'metric' or 'metrics'")
            else:
                if req.get("ui_active") is True:
                    self.touch_ui_lease()
                resp = {
                    "ok": True,
                    "version": __version__,
                    "paused": self.paused,
                    "started_at": self.started_at,
                    "observe_only": self.cfg["protection"]["observe_only"],
                    "poll_interval_sec": self.effective_interval_sec(),
                    "readings": self.storage.latest_readings(),
                    "recovery_report": self.storage.get_state("last_recovery_report"),
                }
            writer.write((json.dumps(resp) + "\n").encode())
            await writer.drain()
        except Exception as exc:
            try:
                writer.write((json.dumps({"ok": False, "error": str(exc)}) + "\n").encode())
                await writer.drain()
            except OSError:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except OSError:
                pass

    async def serve(self) -> None:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.socket_path.parent, 0o700)
        if self.socket_path.exists() or os.path.lexists(self.socket_path):
            alive = False
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                    probe.settimeout(0.5)
                    probe.connect(str(self.socket_path))
                    alive = True
            except OSError:
                alive = False
            if alive:
                raise RuntimeError(f"LSG daemon is already running on {self.socket_path}")
            self.socket_path.unlink(missing_ok=True)
        server = await asyncio.start_unix_server(
            self._handle_client,
            path=str(self.socket_path),
            start_serving=False,
        )
        os.chmod(self.socket_path, 0o600)
        await server.start_serving()

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self._stop_event.set)
            except NotImplementedError:
                pass

        rec = check_and_update_boot_session(self.storage)
        if rec["unclean_shutdown"]:
            await asyncio.to_thread(
                self.notifier.send,
                "LSG Recovery Notice",
                "Previous session ended uncleanly. Open LSG Recovery tab for details.",
                "normal",
            )
        self.storage.record_event("daemon", "INFO", f"LSG daemon v{__version__} started")
        self.logger.info("daemon_started", extra={"lsg_extra": {"socket": str(self.socket_path)}})
        try:
            while not self._stop_event.is_set():
                await asyncio.to_thread(self.run_cycle)
                await asyncio.to_thread(self.notifier.flush)
                self._wake_event.clear()
                wait_timeout = self.effective_interval_sec()
                stop_task = asyncio.create_task(self._stop_event.wait())
                wake_task = asyncio.create_task(self._wake_event.wait())
                try:
                    done, pending = await asyncio.wait(
                        (stop_task, wake_task),
                        timeout=wait_timeout,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for t in pending:
                        t.cancel()
                except asyncio.CancelledError:
                    stop_task.cancel()
                    wake_task.cancel()
                    raise
        finally:
            try:
                server.close()
                await server.wait_closed()
            except OSError:
                pass
            finally:
                self.socket_path.unlink(missing_ok=True)
                try:
                    mark_clean_shutdown(self.storage)
                    self.storage.record_event("daemon", "INFO", "LSG daemon stopped cleanly")
                finally:
                    self.storage.close()
