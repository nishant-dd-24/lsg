from __future__ import annotations

import json
import math
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

from lsg.common.models import Reading
from lsg.common.paths import state_dir


def default_db_path() -> Path:
    return state_dir() / "lsg.db"


_EXPECTED_TABLES = {
    "metrics_raw",
    "events",
    "kv_state",
    "boot_sessions",
    "metrics_rollup",
    "process_instances",
    "process_samples",
}

_EXPECTED_INDEXES = {
    "idx_metrics_metric_ts",
    "idx_metrics_metric_id",
    "idx_events_ts",
    "idx_rollup_res_bucket",
    "idx_proc_inst_boot_start",
    "idx_proc_inst_comm_start",
    "idx_proc_inst_cgroup_start",
    "idx_proc_samples_ts",
}


class Storage:
    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or default_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(self.db_path, timeout=10.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def __enter__(self) -> "Storage":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA busy_timeout=5000;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            mode_row = cur.execute("PRAGMA journal_mode;").fetchone()
            if not mode_row or str(mode_row[0]).lower() != "wal":
                cur.execute("PRAGMA journal_mode=WAL;")
            existing_tables = {
                r[0]
                for r in cur.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            existing_indexes = {
                r[0]
                for r in cur.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                ).fetchall()
            }
            if not _EXPECTED_TABLES.issubset(existing_tables) or not _EXPECTED_INDEXES.issubset(existing_indexes):
                cur.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS metrics_raw (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts TEXT NOT NULL,
                        metric TEXT NOT NULL,
                        value_json TEXT,
                        status TEXT NOT NULL,
                        unit TEXT NOT NULL DEFAULT '',
                        source TEXT NOT NULL,
                        reason TEXT NOT NULL DEFAULT ''
                    );
                    CREATE INDEX IF NOT EXISTS idx_metrics_metric_ts ON metrics_raw(metric, ts);
                    CREATE INDEX IF NOT EXISTS idx_metrics_metric_id ON metrics_raw(metric, id);

                    CREATE TABLE IF NOT EXISTS events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts TEXT NOT NULL,
                        category TEXT NOT NULL,
                        severity TEXT NOT NULL,
                        metric TEXT NOT NULL DEFAULT '',
                        message TEXT NOT NULL,
                        data_json TEXT NOT NULL DEFAULT '{}'
                    );
                    CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);

                    CREATE TABLE IF NOT EXISTS kv_state (
                        key TEXT PRIMARY KEY,
                        value_json TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS boot_sessions (
                        boot_id TEXT PRIMARY KEY,
                        started_at TEXT NOT NULL,
                        ended_at TEXT,
                        clean_shutdown INTEGER NOT NULL DEFAULT 0,
                        kernel TEXT NOT NULL DEFAULT ''
                    );

                    CREATE TABLE IF NOT EXISTS metrics_rollup (
                        resolution_sec INTEGER NOT NULL,
                        metric TEXT NOT NULL,
                        bucket_ts TEXT NOT NULL,
                        min_val REAL,
                        avg_val REAL,
                        max_val REAL,
                        samples INTEGER NOT NULL,
                        PRIMARY KEY (resolution_sec, metric, bucket_ts)
                    );
                    CREATE INDEX IF NOT EXISTS idx_rollup_res_bucket
                        ON metrics_rollup(resolution_sec, bucket_ts);

                    CREATE TABLE IF NOT EXISTS process_instances (
                        boot_id TEXT NOT NULL,
                        pid INTEGER NOT NULL,
                        start_ticks INTEGER NOT NULL,
                        ppid INTEGER,
                        uid INTEGER,
                        comm TEXT NOT NULL,
                        exe TEXT DEFAULT '',
                        cmdline TEXT DEFAULT '',
                        cgroup_unit TEXT DEFAULT '',
                        started_at TEXT NOT NULL,
                        ended_at TEXT,
                        exit_code INTEGER,
                        peak_rss_kib INTEGER,
                        cpu_user_ms INTEGER,
                        cpu_sys_ms INTEGER,
                        io_read_bytes INTEGER,
                        io_write_bytes INTEGER,
                        thread_peak INTEGER,
                        PRIMARY KEY (boot_id, pid, start_ticks)
                    );
                    CREATE INDEX IF NOT EXISTS idx_proc_inst_boot_start
                        ON process_instances(boot_id, started_at);
                    CREATE INDEX IF NOT EXISTS idx_proc_inst_comm_start
                        ON process_instances(comm, started_at);
                    CREATE INDEX IF NOT EXISTS idx_proc_inst_cgroup_start
                        ON process_instances(cgroup_unit, started_at);

                    CREATE TABLE IF NOT EXISTS process_samples (
                        boot_id TEXT NOT NULL,
                        pid INTEGER NOT NULL,
                        start_ticks INTEGER NOT NULL,
                        ts TEXT NOT NULL,
                        state TEXT,
                        cpu_pct REAL,
                        rss_kib INTEGER,
                        num_threads INTEGER,
                        io_read_bytes INTEGER,
                        io_write_bytes INTEGER,
                        PRIMARY KEY (boot_id, pid, start_ticks, ts)
                    );
                    CREATE INDEX IF NOT EXISTS idx_proc_samples_ts
                        ON process_samples(ts);
                    """
                )
                self._conn.commit()

    def journal_mode(self) -> str:
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]) if row else ""

    def record_reading(self, reading: Reading) -> None:
        self.record_readings((reading,))

    def record_readings(self, readings: Sequence[Reading]) -> None:
        if not readings:
            return
        rows = [
            (
                r.ts,
                r.metric,
                json.dumps(r.value),
                r.status.value,
                r.unit,
                r.source,
                r.reason,
            )
            for r in readings
        ]
        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO metrics_raw (ts, metric, value_json, status, unit, source, reason)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            self._conn.commit()

    def record_event(
        self,
        category: str,
        severity: str,
        message: str,
        metric: str = "",
        data: dict[str, Any] | None = None,
        ts: str | None = None,
    ) -> None:
        stamp = ts or datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO events (ts, category, severity, metric, message, data_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (stamp, category, severity, metric, message, json.dumps(data or {})),
            )
            self._conn.commit()

    def latest_readings(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT m.*
                FROM metrics_raw m
                INNER JOIN (
                    SELECT metric, MAX(id) AS max_id
                    FROM metrics_raw
                    GROUP BY metric
                ) latest ON m.id = latest.max_id
                ORDER BY m.metric
                """
            ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            out[r["metric"]] = {
                "metric": r["metric"],
                "value": json.loads(r["value_json"]) if r["value_json"] is not None else None,
                "status": r["status"],
                "unit": r["unit"],
                "source": r["source"],
                "reason": r["reason"],
                "ts": r["ts"],
            }
        return out

    def recent_events(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            {
                "id": r["id"],
                "ts": r["ts"],
                "category": r["category"],
                "severity": r["severity"],
                "metric": r["metric"],
                "message": r["message"],
                "data": json.loads(r["data_json"]),
            }
            for r in rows
        ]

    def recent_series(self, metric: str, limit: int = 60) -> list[dict[str, Any]]:
        """Return recent chronological samples for a single metric."""
        clamped = max(1, min(int(limit), 1000))
        with self._lock:
            rows = self._conn.execute(
                "SELECT ts, value_json, status FROM metrics_raw "
                "WHERE metric = ? ORDER BY id DESC LIMIT ?",
                (metric, clamped),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in reversed(rows):
            out.append(
                {
                    "ts": r["ts"],
                    "value": json.loads(r["value_json"]) if r["value_json"] is not None else None,
                    "status": r["status"],
                }
            )
        return out

    def recent_series_batch(self, metrics: Sequence[str], limit: int = 60) -> dict[str, list[dict[str, Any]]]:
        """Return recent chronological samples for multiple metrics under one lock."""
        clamped = max(1, min(int(limit), 1000))
        with self._lock:
            return {m: self.recent_series(m, limit=clamped) for m in metrics}

    def set_state(self, key: str, value: Any) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO kv_state (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
                """,
                (key, json.dumps(value), now),
            )
            self._conn.commit()

    def get_state(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute("SELECT value_json FROM kv_state WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value_json"]) if row else default

    def record_rollups(self, rows: Sequence[tuple[int, str, str, float | None, float | None, float | None, int]] | Sequence[dict[str, Any]]) -> int:
        if not rows:
            return 0
        normalized: list[tuple[int, str, str, float | None, float | None, float | None, int]] = []
        for item in rows:
            if isinstance(item, dict):
                normalized.append(
                    (
                        int(item["resolution_sec"]),
                        str(item["metric"]),
                        str(item["bucket_ts"]),
                        item.get("min_val"),
                        item.get("avg_val"),
                        item.get("max_val"),
                        int(item["samples"]),
                    )
                )
            else:
                normalized.append(item)
        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO metrics_rollup (resolution_sec, metric, bucket_ts, min_val, avg_val, max_val, samples)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(resolution_sec, metric, bucket_ts) DO UPDATE SET
                    min_val=excluded.min_val,
                    avg_val=excluded.avg_val,
                    max_val=excluded.max_val,
                    samples=excluded.samples
                """,
                normalized,
            )
            self._conn.commit()
        return len(normalized)

    def rollup_metrics(
        self,
        resolution_sec: int = 60,
        since_ts: str | None = None,
        until_ts: str | None = None,
    ) -> int:
        """Aggregate numeric metrics_raw rows into metrics_rollup buckets."""
        res_sec = max(1, int(resolution_sec))
        clauses: list[str] = []
        params: list[Any] = []
        if since_ts is not None:
            clauses.append("ts >= ?")
            params.append(since_ts)
        if until_ts is not None:
            clauses.append("ts < ?")
            params.append(until_ts)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT ts, metric, value_json FROM metrics_raw {where} ORDER BY id"

        with self._lock:
            raw_rows = self._conn.execute(sql, params).fetchall()

        # bucket_key = (metric, bucket_ts) -> [min_v, sum_v, max_v, count]
        agg: dict[tuple[str, str], list[float | int]] = {}
        for r in raw_rows:
            val_json = r["value_json"]
            if val_json is None:
                continue
            try:
                val = json.loads(val_json)
            except (TypeError, ValueError):
                continue
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                continue
            fval = float(val)
            if not math.isfinite(fval):
                continue
            try:
                dt = datetime.fromisoformat(r["ts"])
            except ValueError:
                continue
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            else:
                dt = dt.astimezone(timezone.utc)
            bucket_epoch = (int(dt.timestamp()) // res_sec) * res_sec
            bucket_ts = datetime.fromtimestamp(bucket_epoch, tz=timezone.utc).isoformat()
            key = (str(r["metric"]), bucket_ts)
            cur = agg.get(key)
            if cur is None:
                agg[key] = [fval, fval, fval, 1]
            else:
                if fval < float(cur[0]):
                    cur[0] = fval
                cur[1] = float(cur[1]) + fval
                if fval > float(cur[2]):
                    cur[2] = fval
                cur[3] = int(cur[3]) + 1

        rollup_rows = [
            (
                res_sec,
                metric,
                bucket_ts,
                float(stats[0]),
                float(stats[1]) / int(stats[3]),
                float(stats[2]),
                int(stats[3]),
            )
            for (metric, bucket_ts), stats in sorted(agg.items())
        ]
        return self.record_rollups(rollup_rows)

    def recent_rollups(self, metric: str, resolution_sec: int = 60, limit: int = 120) -> list[dict[str, Any]]:
        clamped = max(1, min(int(limit), 5000))
        with self._lock:
            rows = self._conn.execute(
                "SELECT resolution_sec, metric, bucket_ts, min_val, avg_val, max_val, samples "
                "FROM metrics_rollup WHERE resolution_sec = ? AND metric = ? "
                "ORDER BY bucket_ts DESC LIMIT ?",
                (int(resolution_sec), metric, clamped),
            ).fetchall()
        return [
            {
                "resolution_sec": r["resolution_sec"],
                "metric": r["metric"],
                "bucket_ts": r["bucket_ts"],
                "min_val": r["min_val"],
                "avg_val": r["avg_val"],
                "max_val": r["max_val"],
                "samples": r["samples"],
            }
            for r in reversed(rows)
        ]

    def record_boot_session(
        self,
        boot_id: str,
        started_at: str | None = None,
        kernel: str = "",
    ) -> None:
        stamp = started_at or datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO boot_sessions (boot_id, started_at, kernel)
                VALUES (?, ?, ?)
                ON CONFLICT(boot_id) DO UPDATE SET
                    kernel=CASE WHEN excluded.kernel != '' THEN excluded.kernel ELSE boot_sessions.kernel END
                """,
                (boot_id, stamp, kernel),
            )
            self._conn.commit()

    def end_boot_session(
        self,
        boot_id: str,
        ended_at: str | None = None,
        clean_shutdown: bool = True,
    ) -> None:
        stamp = ended_at or datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._conn.execute(
                """
                UPDATE boot_sessions
                SET ended_at = ?, clean_shutdown = ?
                WHERE boot_id = ?
                """,
                (stamp, 1 if clean_shutdown else 0, boot_id),
            )
            self._conn.commit()

    def prune_all(
        self,
        raw_retention_hours: int = 24,
        event_retention_days: int = 90,
        rollup_1m_retention_days: int = 7,
        rollup_5m_retention_days: int = 90,
        process_retention_days: int = 90,
    ) -> dict[str, int]:
        now = datetime.now(timezone.utc)
        raw_cutoff = (now - timedelta(hours=raw_retention_hours)).isoformat()
        evt_cutoff = (now - timedelta(days=event_retention_days)).isoformat()
        r1m_cutoff = (now - timedelta(days=rollup_1m_retention_days)).isoformat()
        r5m_cutoff = (now - timedelta(days=rollup_5m_retention_days)).isoformat()
        proc_cutoff = (now - timedelta(days=process_retention_days)).isoformat()
        with self._lock:
            c_raw = self._conn.execute("DELETE FROM metrics_raw WHERE ts < ?", (raw_cutoff,)).rowcount
            c_evt = self._conn.execute("DELETE FROM events WHERE ts < ?", (evt_cutoff,)).rowcount
            c_r1m = self._conn.execute(
                "DELETE FROM metrics_rollup WHERE resolution_sec <= 60 AND bucket_ts < ?",
                (r1m_cutoff,),
            ).rowcount
            c_r5m = self._conn.execute(
                "DELETE FROM metrics_rollup WHERE resolution_sec > 60 AND bucket_ts < ?",
                (r5m_cutoff,),
            ).rowcount
            c_ps = self._conn.execute("DELETE FROM process_samples WHERE ts < ?", (proc_cutoff,)).rowcount
            c_pi = self._conn.execute(
                "DELETE FROM process_instances WHERE COALESCE(ended_at, started_at) < ?",
                (proc_cutoff,),
            ).rowcount
            self._conn.commit()
        return {
            "raw": c_raw,
            "events": c_evt,
            "rollup_1m": c_r1m,
            "rollup_5m": c_r5m,
            "process_samples": c_ps,
            "process_instances": c_pi,
        }

    def prune(
        self,
        raw_retention_hours: int = 24,
        event_retention_days: int = 90,
        rollup_1m_retention_days: int = 7,
        rollup_5m_retention_days: int = 90,
        process_retention_days: int = 90,
    ) -> tuple[int, int]:
        counts = self.prune_all(
            raw_retention_hours=raw_retention_hours,
            event_retention_days=event_retention_days,
            rollup_1m_retention_days=rollup_1m_retention_days,
            rollup_5m_retention_days=rollup_5m_retention_days,
            process_retention_days=process_retention_days,
        )
        return counts["raw"], counts["events"]

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True
