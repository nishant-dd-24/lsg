from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime, timedelta, timezone
import inspect
import json
import os
from pathlib import Path
import signal
import socket
import threading
import time
from typing import Any, Callable, Sequence

from lsg import __version__
from lsg.collectors.filesystems import FilesystemCollector
from lsg.collectors.gpu import GpuCollector
from lsg.collectors.services import ServiceCollector
from lsg.collectors.system import SystemCollector, _parse_proc_stat_line, _read_cmdline, inspect_pid
from lsg.common.logging import configure_logging
from lsg.common.models import Reading
from lsg.daemon.notifier import Notifier
from lsg.daemon.policy import PolicyEngine, Severity, ThresholdRule
from lsg.procmon.service import _read_boot_time_sec, default_procmon_socket_path
from lsg.recovery import tracker as _recovery_tracker
from lsg.recovery.tracker import check_and_update_boot_session, mark_clean_shutdown
from lsg.storage.db import Storage, start_from_ticks

_GPU_DEV_PREFIXES = ("/dev/nvidia", "/dev/dri/renderD")
_LEGACY_UI_CLIENT_ID = "__legacy_ui__"


def default_socket_path() -> Path:
    env_val = os.environ.get("LSG_SOCKET", "").strip()
    if env_val:
        return Path(env_val).expanduser()
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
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


def _reading_to_dict(reading: Reading) -> dict[str, Any]:
    return {
        "metric": reading.metric,
        "value": reading.value,
        "status": reading.status.value,
        "unit": reading.unit,
        "source": reading.source,
        "reason": reading.reason,
        "ts": reading.ts,
    }


def _find_gpu_fd_culprits(proc_root: Path = Path("/proc")) -> list[dict[str, Any]]:
    """Scan /proc/[pid]/fd/* in pure Python for processes holding NVIDIA/render device FDs."""
    culprits: list[dict[str, Any]] = []
    try:
        pid_dirs = [p for p in proc_root.iterdir() if p.name.isdigit() and p.is_dir()]
    except OSError:
        return culprits

    for pdir in pid_dirs:
        fd_dir = pdir / "fd"
        try:
            fd_entries = list(fd_dir.iterdir())
        except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
            continue

        devices: set[str] = set()
        for fd_path in fd_entries:
            try:
                target = os.readlink(fd_path)
            except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
                continue
            if target.startswith(_GPU_DEV_PREFIXES):
                devices.add(target)

        if not devices:
            continue

        try:
            pid = int(pdir.name)
        except ValueError:
            continue

        comm = ""
        try:
            comm = (pdir / "comm").read_text(errors="replace").strip()
        except OSError:
            pass
        if not comm:
            try:
                raw_stat = (pdir / "stat").read_text(errors="replace")
                parsed = _parse_proc_stat_line(raw_stat)
                if parsed is not None:
                    comm = parsed[1]
            except OSError:
                pass

        cmdline = _read_cmdline(pdir)
        culprits.append(
            {
                "pid": pid,
                "comm": comm or "unknown",
                "cmdline": cmdline[:512] if len(cmdline) > 512 else cmdline,
                "devices": sorted(devices),
                "sources": ["proc_fd"],
            }
        )

    culprits.sort(key=lambda item: item["pid"])
    return culprits


def _merge_gpu_culprits(
    fd_culprits: list[dict[str, Any]],
    gpu_processes: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    by_pid: dict[int, dict[str, Any]] = {}
    for item in fd_culprits:
        pid = int(item["pid"])
        by_pid[pid] = dict(item)

    for proc in gpu_processes:
        if not isinstance(proc, dict) or "pid" not in proc:
            continue
        try:
            pid = int(proc["pid"])
        except (TypeError, ValueError):
            continue
        name = str(proc.get("name") or "unknown")
        vram_mib = proc.get("mib")
        proc_type = proc.get("type")
        existing = by_pid.get(pid)
        if existing is None:
            by_pid[pid] = {
                "pid": pid,
                "comm": name,
                "name": name,
                "type": proc_type,
                "vram_mib": vram_mib,
                "devices": [],
                "sources": ["nvidia_smi"],
            }
        else:
            existing["name"] = name
            if proc_type is not None:
                existing["type"] = proc_type
            if vram_mib is not None:
                existing["vram_mib"] = vram_mib
            if "nvidia_smi" not in existing["sources"]:
                existing["sources"] = [*existing["sources"], "nvidia_smi"]

    merged = list(by_pid.values())
    merged.sort(key=lambda item: (-(item.get("vram_mib") or 0), item["pid"]))
    return merged


class LSGDaemon:
    def __init__(
        self,
        cfg: dict[str, Any],
        storage: Storage | None = None,
        socket_path: Path | None = None,
        collectors: list[Callable[[], list[Reading]]] | None = None,
        proc_root: Path = Path("/proc"),
        procmon_socket_path: Path | None = None,
    ) -> None:
        self.cfg = cfg
        self.logger = configure_logging(cfg["logging"]["level"])
        self.storage = storage or Storage()
        self.socket_path = socket_path or default_socket_path()
        self.procmon_socket_path = procmon_socket_path or default_procmon_socket_path()
        self.proc_root = proc_root
        self.boot_id = _recovery_tracker.read_boot_id(self.proc_root)
        self.procmon_connected = False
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
        self._cycle_lock = threading.RLock()
        self._snapshot_lock = threading.Lock()

        # 3-tier scoped lease state machine: client_id -> (tier, scopes, expires_at)
        self._leases: dict[str, tuple[int, frozenset[str], float]] = {}
        self._lease_ttl_sec: float = 10.0
        self._ui_lease_duration_sec: float = 10.0
        self._ui_fast_interval_sec: float = 1.5
        self._tier2_fast_interval_sec: float = 1.0

        # In-memory live snapshot + 60-sample ring buffer + batched SQLite flush
        self._latest_readings: dict[str, dict[str, Any]] = {}
        self._series_ring: dict[str, deque[dict[str, Any]]] = {}
        self._latest_deep: dict[str, Any] | None = None
        self._pending_db_readings: list[Reading] = []
        self._last_db_flush_ts: float = 0.0
        self._db_flush_interval_sec: float = float(cfg["polling"].get("db_flush_interval_sec", 30))
        self._last_rollup_ts: float = time.monotonic()

        # Buffered procmon lifecycle ingestion (single-writer batching into SQLite)
        self._procmon_lock = threading.Lock()
        self._procmon_boots_buf: list[dict[str, Any]] = []
        self._booted: float | None = None  # boot time that the stored processes were last checked against
        self._procmon_instances_buf: list[dict[str, Any]] = []
        self._procmon_samples_buf: list[dict[str, Any]] = []
        self._procmon_last_flush_ts: float = time.monotonic()
        self._procmon_flush_interval_sec: float = 15.0
        self._procmon_flush_batch_size: int = 200

        # GPU D3cold wake attribution state
        self._prev_gpu_runtime_status: str | None = None
        self._gpu_active_since_ts: float | None = None
        self._gpu_active_started_at: str | None = None

    @property
    def _ui_lease_until(self) -> float:
        """Backward-compatible expiry timestamp across active Tier >= 1 leases."""
        return max((exp for tier, _, exp in self._leases.values() if tier >= 1), default=0.0)

    def _prune_expired_leases(self, now_t: float) -> None:
        expired = [cid for cid, (_, _, exp) in self._leases.items() if now_t >= exp]
        for cid in expired:
            del self._leases[cid]

    def effective_tier(self, now: float | None = None) -> int:
        now_t = time.monotonic() if now is None else now
        return max((tier for tier, _, exp in self._leases.values() if now_t < exp), default=0)

    def effective_scopes(self, now: float | None = None) -> frozenset[str]:
        now_t = time.monotonic() if now is None else now
        scopes: set[str] = set()
        for tier, client_scopes, exp in self._leases.values():
            if now_t < exp and tier >= 2:
                scopes.update(client_scopes)
        return frozenset(scopes)

    def subscribe(
        self,
        client_id: str,
        tier: int = 1,
        scopes: Sequence[str] = (),
        ttl_sec: float | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Register or refresh a per-client scoped telemetry lease."""
        if isinstance(tier, bool) or not isinstance(tier, int) or tier not in (0, 1, 2):
            raise ValueError("tier must be 0, 1, or 2")
        cid = str(client_id).strip()
        if not cid:
            raise ValueError("client_id must be a non-empty string")

        ttl = self._lease_ttl_sec if ttl_sec is None else max(0.1, min(float(ttl_sec), 60.0))
        now_t = time.monotonic() if now is None else now

        prev_tier = self.effective_tier(now=now_t)
        prev_scopes = self.effective_scopes(now=now_t)
        self._prune_expired_leases(now_t)

        if tier == 0:
            self._leases.pop(cid, None)
        else:
            clean_scopes = frozenset(str(s) for s in scopes if str(s)) if tier >= 2 else frozenset()
            self._leases[cid] = (tier, clean_scopes, now_t + ttl)

        eff_tier = self.effective_tier(now=now_t)
        eff_scopes = self.effective_scopes(now=now_t)
        if eff_tier > prev_tier or (eff_tier >= 2 and not eff_scopes.issubset(prev_scopes)):
            self._wake_event.set()

        return {
            "ok": True,
            "tier": eff_tier,
            "scopes": sorted(eff_scopes),
            "ttl_sec": ttl,
            "poll_interval_sec": self.effective_interval_sec(now=now_t),
        }

    def touch_ui_lease(self, now: float | None = None) -> None:
        """Activate or extend the backward-compatible Tier 1 fast-poll lease."""
        self.subscribe(
            client_id=_LEGACY_UI_CLIENT_ID,
            tier=1,
            scopes=(),
            ttl_sec=self._ui_lease_duration_sec,
            now=now,
        )

    def has_active_ui_lease(self, now: float | None = None) -> bool:
        return self.effective_tier(now=now) >= 1

    def effective_interval_sec(self, now: float | None = None) -> float:
        base = float(self.cfg["polling"]["system_interval_sec"])
        tier = self.effective_tier(now=now)
        if tier >= 2:
            return min(base, self._tier2_fast_interval_sec)
        if tier == 1:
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

    def flush_storage(self, now: float | None = None) -> int:
        """Flush buffered readings and daemon state metadata to SQLite."""
        now_t = time.monotonic() if now is None else now
        with self._cycle_lock:
            pending = self._pending_db_readings
            self._pending_db_readings = []
            count = len(pending)
            if pending:
                self.storage.record_readings(pending)
            self.storage.set_state(
                "daemon",
                {
                    "version": __version__,
                    "paused": self.paused,
                    "started_at": self.started_at,
                    "last_cycle": datetime.now(timezone.utc).isoformat(),
                },
            )
            self._last_db_flush_ts = now_t
            return count

    def _get_series(self, metric: str, limit: int) -> list[dict[str, Any]]:
        with self._snapshot_lock:
            ring = self._series_ring.get(metric)
            ring_list = list(ring) if ring else []

        if ring_list:
            if limit <= len(ring_list):
                return ring_list[-limit:]
            db_rows = self.storage.recent_series(metric, limit=limit)
            if not db_rows:
                return ring_list[-limit:]
            first_ring_ts = ring_list[0]["ts"]
            older_db = [row for row in db_rows if row["ts"] < first_ring_ts]
            return (older_db + ring_list)[-limit:]

        return self.storage.recent_series(metric, limit=limit)

    def _get_series_batch(self, metrics: Sequence[str], limit: int) -> dict[str, list[dict[str, Any]]]:
        return {m: self._get_series(m, limit=limit) for m in metrics}

    def _track_gpu_power_transition(
        self,
        gpu_rstat: str | None,
        collected: list[Reading],
        now_mono: float,
    ) -> bool:
        """Record gpu_wake / gpu_sleep attribution events on D3cold transitions.

        Returns True if a wake or sleep transition occurred.
        """
        if gpu_rstat is None or gpu_rstat == "unknown":
            for r in collected:
                if r.metric == "gpu.runtime_status" and isinstance(r.value, str):
                    gpu_rstat = r.value.strip().lower()
                    break

        if gpu_rstat not in ("suspended", "active"):
            return False

        prev = self._prev_gpu_runtime_status
        now_iso = datetime.now(timezone.utc).isoformat()
        transitioned = False

        if prev is None:
            self._prev_gpu_runtime_status = gpu_rstat
            if gpu_rstat == "active":
                self._gpu_active_since_ts = now_mono
                self._gpu_active_started_at = now_iso
            return False

        if prev == "suspended" and gpu_rstat == "active":
            self._gpu_active_since_ts = now_mono
            self._gpu_active_started_at = now_iso
            fd_culprits = _find_gpu_fd_culprits(self.proc_root)
            gpu_procs: list[dict[str, Any]] = []
            for r in collected:
                if r.metric == "gpu.processes" and isinstance(r.value, list):
                    gpu_procs = r.value
                    break
            culprits = _merge_gpu_culprits(fd_culprits, gpu_procs)
            culprit_desc = ", ".join(
                f"{c.get('comm') or c.get('name') or '?'}({c['pid']})"
                for c in culprits[:5]
            )
            msg = (
                f"dGPU woke from D3cold (suspended -> active); culprits: {culprit_desc}"
                if culprit_desc
                else "dGPU woke from D3cold (suspended -> active); no culprit fd/process captured"
            )
            self.storage.record_event(
                category="gpu_wake",
                severity="INFO",
                metric="gpu.runtime_status",
                message=msg,
                data={"culprits": culprits, "started_at": now_iso},
            )
            self._prev_gpu_runtime_status = "active"
            transitioned = True

        elif prev == "active" and gpu_rstat == "suspended":
            active_duration_sec = (
                round(max(0.0, now_mono - self._gpu_active_since_ts), 2)
                if self._gpu_active_since_ts is not None
                else None
            )
            msg = (
                f"dGPU returned to D3cold (active -> suspended after {active_duration_sec}s)"
                if active_duration_sec is not None
                else "dGPU returned to D3cold (active -> suspended)"
            )
            self.storage.record_event(
                category="gpu_sleep",
                severity="INFO",
                metric="gpu.runtime_status",
                message=msg,
                data={
                    "active_duration_sec": active_duration_sec,
                    "started_at": self._gpu_active_started_at,
                    "ended_at": now_iso,
                },
            )
            self._gpu_active_since_ts = None
            self._gpu_active_started_at = None
            self._prev_gpu_runtime_status = "suspended"
            transitioned = True

        return transitioned

    def run_cycle(self, now: float | None = None) -> list[Reading]:
        with self._cycle_lock:
            if self.paused:
                return []
            now_t = time.monotonic() if now is None else now
            self._cycle_count += 1
            collected: list[Reading] = []
            cur_tier = self.effective_tier(now=now_t)
            cur_scopes = self.effective_scopes(now=now_t)
            deep_snapshot: dict[str, Any] | None = None
            force_flush = self._cycle_count == 1
            gpu_rstat: str | None = None

            for fn in self.collectors:
                obj = fn.__self__ if hasattr(fn, "__self__") else None
                skip = False
                if obj is not None:
                    if isinstance(obj, GpuCollector) and not self._should_run_tier("gpu_interval_sec"):
                        skip = True
                        gpu_rstat = obj.runtime_status()
                    elif isinstance(obj, FilesystemCollector) and not self._should_run_tier("filesystem_interval_sec"):
                        skip = True
                    elif isinstance(obj, ServiceCollector) and not self._should_run_tier("service_interval_sec"):
                        skip = True
                if skip:
                    continue

                try:
                    if isinstance(obj, SystemCollector):
                        params = inspect.signature(fn).parameters
                        if "tier" in params:
                            readings = fn(tier=cur_tier, scopes=cur_scopes)
                        else:
                            readings = fn()
                    else:
                        readings = fn()
                except Exception as exc:
                    self.logger.error("collector_failed", extra={"lsg_extra": {"error": str(exc)}})
                    continue

                if isinstance(obj, GpuCollector):
                    gpu_rstat = obj.last_runtime_status

                if isinstance(obj, SystemCollector) and cur_tier >= 1 and hasattr(obj, "collect_deep"):
                    try:
                        deep_snapshot = obj.collect_deep(tier=cur_tier, scopes=cur_scopes, now=now_t)
                    except Exception as exc:
                        self.logger.error("deep_collector_failed", extra={"lsg_extra": {"error": str(exc)}})

                for r in readings:
                    collected.append(r)
                    dec = self.policy.evaluate(r)
                    if dec and dec.changed:
                        force_flush = True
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

            if self._track_gpu_power_transition(gpu_rstat, collected, now_t):
                force_flush = True

            # Update in-memory RAM snapshot & 60-sample ring buffer
            with self._snapshot_lock:
                for r in collected:
                    self._latest_readings[r.metric] = _reading_to_dict(r)
                    ring = self._series_ring.get(r.metric)
                    if ring is None:
                        ring = deque(maxlen=60)
                        self._series_ring[r.metric] = ring
                    ring.append({"ts": r.ts, "value": r.value, "status": r.status.value})
                self._latest_deep = deep_snapshot if cur_tier >= 1 else None

            if collected:
                self._pending_db_readings.extend(collected)

            # Flush SQLite only on bootstrap, transitions, shutdown, or elapsed flush interval
            if force_flush or (now_t - self._last_db_flush_ts) >= self._db_flush_interval_sec:
                self.flush_storage(now=now_t)

            # Periodic 1m/5m rollups every 5 minutes
            if (now_t - self._last_rollup_ts) >= 300.0:
                try:
                    self.flush_storage(now=now_t)
                    since_iso = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
                    self.storage.rollup_metrics(resolution_sec=60, since_ts=since_iso)
                    self.storage.rollup_metrics(resolution_sec=300, since_ts=since_iso)
                    self._last_rollup_ts = now_t
                except Exception as exc:
                    self.logger.error("rollup_failed", extra={"lsg_extra": {"error": str(exc)}})

            # Periodic rollup & retention pruning (roughly hourly)
            fast = self.effective_interval_sec(now=now_t)
            prune_interval = max(1, round(3600.0 / fast))
            if self._cycle_count > 0 and self._cycle_count % prune_interval == 0:
                try:
                    self.flush_storage(now=now_t)
                    self.storage.rollup_metrics(resolution_sec=60)
                    self.storage.rollup_metrics(resolution_sec=300)
                    self._last_rollup_ts = now_t
                    st_cfg = self.cfg["storage"]
                    raw_pruned, evt_pruned = self.storage.prune(
                        raw_retention_hours=st_cfg["raw_retention_hours"],
                        event_retention_days=st_cfg["event_retention_days"],
                        rollup_1m_retention_days=st_cfg.get("rollup_1m_retention_days", 7),
                        rollup_5m_retention_days=st_cfg.get("rollup_5m_retention_days", 90),
                        process_retention_days=st_cfg.get("process_retention_days", 90),
                    )
                    if raw_pruned or evt_pruned:
                        self.logger.info("prune_completed", extra={"lsg_extra": {"raw": raw_pruned, "events": evt_pruned}})
                except Exception as exc:
                    self.logger.error("prune_failed", extra={"lsg_extra": {"error": str(exc)}})

            return collected

    def flush_procmon_buffer(self, now: float | None = None) -> tuple[int, int]:
        """Persist buffered procmon lifecycle events in batches to SQLite."""
        now_t = time.monotonic() if now is None else now
        with self._procmon_lock:
            boots = self._procmon_boots_buf
            instances = self._procmon_instances_buf
            samples = self._procmon_samples_buf
            self._procmon_boots_buf = []
            self._procmon_instances_buf = []
            self._procmon_samples_buf = []
            self._procmon_last_flush_ts = now_t

        for b in boots:
            bid = b.get("boot_id")
            if bid:
                self.storage.upsert_boot_session(
                    boot_id=str(bid),
                    started_at=b.get("started_at"),
                    kernel=str(b.get("kernel") or ""),
                )
        booted = _read_boot_time_sec(self.proc_root)
        if booted is not None:
            self._correct_clock(instances, booted)
        inst_n = self.storage.upsert_process_instances(instances) if instances else 0
        if booted is not None and (self._booted is None or abs(booted - self._booted) > 2):
            self._booted = booted
            self.storage.correct_process_times(self.boot_id, booted)
        samp_n = self.storage.record_process_samples(samples) if samples else 0
        return inst_n, samp_n

    def _correct_clock(self, instances: list[dict[str, Any]], booted: float) -> None:
        """Take start times from the current boot time.

        The recorder keeps the boot time it read when it started. Setting the clock right afterwards also moves
        the boot time, so everything it records until the next restart would be off by as much.
        """
        now = datetime.now(timezone.utc)
        for row in instances:
            if row.get("boot_id") != self.boot_id:
                continue
            start = start_from_ticks(booted, row["start_ticks"])
            if row.get("ended_at") and row.get("started_at"):
                ended = datetime.fromisoformat(row["ended_at"])
                if not start - timedelta(seconds=2) <= ended <= now + timedelta(seconds=2):  # it ended before the clock was set
                    row["ended_at"] = (ended + (start - datetime.fromisoformat(row["started_at"]))).isoformat()
            row["started_at"] = start.isoformat()

    def _ingest_procmon_line(self, raw_line: bytes) -> bool:
        """Buffer one JSONL procmon envelope; returns True if batch threshold reached."""
        text = raw_line.decode("utf-8", errors="replace").strip()
        if not text:
            return False
        try:
            msg = json.loads(text)
        except json.JSONDecodeError:
            return False
        if not isinstance(msg, dict):
            return False

        ev_type = msg.get("type")
        with self._procmon_lock:
            if ev_type == "boot_init":
                self._procmon_boots_buf.append(msg)
            elif ev_type in ("proc_start", "proc_exec", "proc_exit") and isinstance(msg.get("data"), dict):
                self._procmon_instances_buf.append(msg["data"])
            elif ev_type == "proc_sample" and isinstance(msg.get("data"), dict):
                self._procmon_samples_buf.append(msg["data"])
            total = len(self._procmon_boots_buf) + len(self._procmon_instances_buf) + len(self._procmon_samples_buf)
            return total >= self._procmon_flush_batch_size

    async def _procmon_listener_loop(self) -> None:
        backoff = 1.0
        while not self._stop_event.is_set():
            writer: asyncio.StreamWriter | None = None
            try:
                reader, writer = await asyncio.open_unix_connection(str(self.procmon_socket_path))
                self.procmon_connected = True
                backoff = 1.0
                self.logger.info(
                    "procmon_connected",
                    extra={"lsg_extra": {"socket": str(self.procmon_socket_path)}},
                )
                while not self._stop_event.is_set():
                    try:
                        line = await asyncio.wait_for(reader.readline(), timeout=2.0)
                    except asyncio.TimeoutError:
                        if (time.monotonic() - self._procmon_last_flush_ts) >= self._procmon_flush_interval_sec:
                            await asyncio.to_thread(self.flush_procmon_buffer)
                        continue

                    if not line:
                        break
                    hit_batch = self._ingest_procmon_line(line)
                    if hit_batch or (time.monotonic() - self._procmon_last_flush_ts) >= self._procmon_flush_interval_sec:
                        await asyncio.to_thread(self.flush_procmon_buffer)
            except asyncio.CancelledError:
                raise
            except (FileNotFoundError, ConnectionRefusedError, OSError):
                pass
            finally:
                if self.procmon_connected:
                    self.procmon_connected = False
                    self.logger.info("procmon_disconnected")
                if writer is not None:
                    try:
                        writer.close()
                        await writer.wait_closed()
                    except OSError:
                        pass
                try:
                    await asyncio.to_thread(self.flush_procmon_buffer)
                except Exception:
                    pass

            if self._stop_event.is_set():
                break
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                break
            except asyncio.TimeoutError:
                backoff = min(30.0, backoff * 2.0)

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
            elif cmd == "subscribe":
                client_id = req.get("client_id")
                if not isinstance(client_id, str) or not client_id.strip():
                    raise ValueError("subscribe requires non-empty 'client_id'")
                tier = req.get("tier", 1)
                scopes = req.get("scopes", [])
                if not isinstance(scopes, list):
                    raise ValueError("subscribe 'scopes' must be a list")
                ttl_raw = req.get("ttl_sec")
                resp = self.subscribe(
                    client_id=client_id,
                    tier=tier,
                    scopes=[str(s) for s in scopes],
                    ttl_sec=float(ttl_raw) if ttl_raw is not None else None,
                )
            elif cmd == "inspect_pid":
                raw_pid = req.get("pid")
                if isinstance(raw_pid, bool) or raw_pid is None:
                    raise ValueError("inspect_pid requires integer 'pid'")
                try:
                    pid = int(raw_pid)
                except (TypeError, ValueError) as exc:
                    raise ValueError("inspect_pid requires integer 'pid'") from exc
                resp = await asyncio.to_thread(inspect_pid, pid, self.proc_root)
            elif cmd == "events":
                limit = max(1, min(int(req.get("limit", 30)), 1000))
                resp = {"ok": True, "events": self.storage.recent_events(limit=limit)}
            elif cmd == "boot_sessions":
                limit = max(1, min(int(req.get("limit", 30)), 500))
                await asyncio.to_thread(self.flush_procmon_buffer)
                sessions = await asyncio.to_thread(self.storage.list_boot_sessions, limit)
                resp = {"ok": True, "boot_sessions": sessions}
            elif cmd == "process_history":
                await asyncio.to_thread(self.flush_procmon_buffer)
                raw_pid = req.get("pid")
                pid_filter: int | None = None
                if raw_pid is not None:
                    if isinstance(raw_pid, bool):
                        raise ValueError("process_history 'pid' must be an integer")
                    pid_filter = int(raw_pid)
                limit = max(1, min(int(req.get("limit", 200)), 2000))
                procs = await asyncio.to_thread(
                    self.storage.query_process_history,
                    boot_id=req.get("boot_id"),
                    comm=req.get("comm"),
                    cmdline=req.get("cmdline"),
                    cgroup=req.get("cgroup"),
                    pid=pid_filter,
                    since=req.get("since"),
                    until=req.get("until"),
                    limit=limit,
                )
                resp = {"ok": True, "processes": procs, "count": len(procs)}
            elif cmd == "process_timeline":
                raw_pid = req.get("pid")
                if isinstance(raw_pid, bool) or raw_pid is None:
                    raise ValueError("process_timeline requires integer 'pid'")
                try:
                    pid = int(raw_pid)
                except (TypeError, ValueError) as exc:
                    raise ValueError("process_timeline requires integer 'pid'") from exc
                raw_ticks = req.get("start_ticks")
                start_ticks: int | None = None
                if raw_ticks is not None:
                    if isinstance(raw_ticks, bool):
                        raise ValueError("process_timeline 'start_ticks' must be an integer")
                    start_ticks = int(raw_ticks)
                boot_id = str(req.get("boot_id") or self.boot_id)
                await asyncio.to_thread(self.flush_procmon_buffer)
                tl = await asyncio.to_thread(self.storage.get_process_timeline, boot_id, pid, start_ticks)
                if tl is None:
                    resp = {"ok": False, "error": "process instance not found", "boot_id": boot_id, "pid": pid}
                else:
                    resp = {"ok": True, "boot_id": boot_id, "pid": pid, **tl}
            elif cmd == "series":
                if req.get("ui_active") is True:
                    self.touch_ui_lease()
                limit = max(1, min(int(req.get("limit", 60)), 1000))
                metrics = req.get("metrics")
                metric = req.get("metric")
                if isinstance(metrics, list):
                    clean_metrics = [str(m) for m in metrics[:20]]
                    resp = {"ok": True, "series": self._get_series_batch(clean_metrics, limit=limit)}
                elif isinstance(metric, str) and metric:
                    resp = {"ok": True, "metric": metric, "series": self._get_series(metric, limit=limit)}
                else:
                    raise ValueError("series requires 'metric' or 'metrics'")
            else:
                if req.get("ui_active") is True:
                    self.touch_ui_lease()
                with self._snapshot_lock:
                    readings_snap = dict(self._latest_readings)
                    deep_snap = self._latest_deep
                if not readings_snap:
                    readings_snap = self.storage.latest_readings()
                resp = {
                    "ok": True,
                    "version": __version__,
                    "boot_id": self.boot_id,
                    "procmon_connected": self.procmon_connected,
                    "paused": self.paused,
                    "started_at": self.started_at,
                    "observe_only": self.cfg["protection"]["observe_only"],
                    "poll_interval_sec": self.effective_interval_sec(),
                    "tier": self.effective_tier(),
                    "scopes": sorted(self.effective_scopes()),
                    "readings": readings_snap,
                    "deep": deep_snap,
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

        rec = check_and_update_boot_session(
            self.storage,
            current_boot_id=None if self.proc_root == Path("/proc") else self.boot_id,
        )
        self.boot_id = rec["boot_id"]
        if rec["unclean_shutdown"]:
            await asyncio.to_thread(
                self.notifier.send,
                "LSG Recovery Notice",
                "Previous session ended uncleanly. Open LSG Recovery tab for details.",
                "normal",
            )
        self.storage.record_event("daemon", "INFO", f"LSG daemon v{__version__} started")
        self.logger.info("daemon_started", extra={"lsg_extra": {"socket": str(self.socket_path)}})
        procmon_task = asyncio.create_task(self._procmon_listener_loop())
        try:
            while not self._stop_event.is_set():
                self._wake_event.clear()
                await asyncio.to_thread(self.run_cycle)
                await asyncio.to_thread(self.notifier.flush)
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
            procmon_task.cancel()
            try:
                await procmon_task
            except asyncio.CancelledError:
                pass
            try:
                server.close()
                await server.wait_closed()
            except OSError:
                pass
            finally:
                self.socket_path.unlink(missing_ok=True)
                try:
                    self.flush_procmon_buffer()
                    self.flush_storage()
                    try:
                        since_iso = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
                        self.storage.rollup_metrics(resolution_sec=60, since_ts=since_iso)
                        self.storage.rollup_metrics(resolution_sec=300, since_ts=since_iso)
                    except Exception:
                        pass
                    mark_clean_shutdown(self.storage, current_boot_id=self.boot_id)
                    self.storage.record_event("daemon", "INFO", "LSG daemon stopped cleanly")
                finally:
                    self.storage.close()
