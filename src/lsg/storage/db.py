from __future__ import annotations

import json
import math
import os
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
    "idx_proc_inst_start",
    "idx_proc_inst_boot_start",
    "idx_proc_inst_comm_start",
    "idx_proc_inst_cgroup_start",
    "idx_proc_samples_ts",
}


_CLOCK_SLACK = timedelta(seconds=2)  # the kernel gives the boot time in whole seconds


def start_from_ticks(booted: float, start_ticks: int) -> datetime:
    """When a process started, from the current boot time and the kernel's count since then."""
    return datetime.fromtimestamp(booted + int(start_ticks) / os.sysconf("SC_CLK_TCK"), timezone.utc)


def _normalize_iso_utc(ts: str | None) -> str | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts))
    except ValueError:
        return str(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat()


def _row_to_process_instance(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "boot_id": r["boot_id"],
        "pid": r["pid"],
        "start_ticks": r["start_ticks"],
        "ppid": r["ppid"],
        "uid": r["uid"],
        "comm": r["comm"],
        "exe": r["exe"],
        "cmdline": r["cmdline"],
        "cgroup_unit": r["cgroup_unit"],
        "started_at": r["started_at"],
        "ended_at": r["ended_at"],
        "exit_code": r["exit_code"],
        "peak_rss_kib": r["peak_rss_kib"],
        "cpu_user_ms": r["cpu_user_ms"],
        "cpu_sys_ms": r["cpu_sys_ms"],
        "io_read_bytes": r["io_read_bytes"],
        "io_write_bytes": r["io_write_bytes"],
        "thread_peak": r["thread_peak"],
    }


def _row_to_process_sample(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "boot_id": r["boot_id"],
        "pid": r["pid"],
        "start_ticks": r["start_ticks"],
        "ts": r["ts"],
        "state": r["state"],
        "cpu_pct": r["cpu_pct"],
        "rss_kib": r["rss_kib"],
        "num_threads": r["num_threads"],
        "io_read_bytes": r["io_read_bytes"],
        "io_write_bytes": r["io_write_bytes"],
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
                    CREATE INDEX IF NOT EXISTS idx_proc_inst_start
                        ON process_instances(started_at DESC, pid);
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
        stamp = _normalize_iso_utc(ended_at) or datetime.now(timezone.utc).isoformat()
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

    def upsert_boot_session(
        self,
        boot_id: str,
        started_at: str | None = None,
        ended_at: str | None = None,
        clean_shutdown: bool = False,
        kernel: str = "",
    ) -> None:
        start_stamp = _normalize_iso_utc(started_at) or datetime.now(timezone.utc).isoformat()
        end_stamp = _normalize_iso_utc(ended_at)
        clean_int = 1 if clean_shutdown else 0
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO boot_sessions (boot_id, started_at, ended_at, clean_shutdown, kernel)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(boot_id) DO UPDATE SET
                    started_at = MIN(boot_sessions.started_at, excluded.started_at),
                    ended_at = COALESCE(excluded.ended_at, boot_sessions.ended_at),
                    clean_shutdown = CASE
                        WHEN excluded.clean_shutdown = 1 THEN 1
                        ELSE boot_sessions.clean_shutdown
                    END,
                    kernel = CASE
                        WHEN excluded.kernel != '' THEN excluded.kernel
                        ELSE boot_sessions.kernel
                    END
                """,
                (str(boot_id), start_stamp, end_stamp, clean_int, str(kernel or "")),
            )
            self._conn.commit()

    def correct_process_times(self, boot_id: str, booted: float) -> int:
        """Move what this boot recorded before the clock was set right. Returns how many processes were moved."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT pid, start_ticks, started_at, ended_at FROM process_instances WHERE boot_id = ?", (boot_id,)
            ).fetchall()
            moved = []
            for pid, ticks, started_at, ended_at in rows:
                start, stored = start_from_ticks(booted, ticks), datetime.fromisoformat(started_at)
                if abs(start - stored) <= _CLOCK_SLACK:
                    continue
                # An end before the stored start was already taken from the right clock
                if ended_at and ended_at >= started_at:
                    ended_at = (datetime.fromisoformat(ended_at) + (start - stored)).isoformat()
                moved.append((start.isoformat(), ended_at, boot_id, pid, ticks))
            self._conn.executemany(
                "UPDATE process_instances SET started_at = ?, ended_at = ? WHERE boot_id = ? AND pid = ? AND start_ticks = ?", moved
            )
            if moved:
                self._conn.execute(
                    "UPDATE boot_sessions SET started_at = ? WHERE boot_id = ?", (start_from_ticks(booted, 0).isoformat(), boot_id)
                )
            self._conn.commit()
        return len(moved)

    def upsert_process_instances(self, rows: Sequence[dict[str, Any]]) -> int:
        if not rows:
            return 0
        now_iso = datetime.now(timezone.utc).isoformat()
        params: list[tuple[Any, ...]] = []
        for row in rows:
            params.append(
                (
                    str(row["boot_id"]),
                    int(row["pid"]),
                    int(row["start_ticks"]),
                    int(row["ppid"]) if row.get("ppid") is not None else None,
                    int(row["uid"]) if row.get("uid") is not None else None,
                    str(row.get("comm") or ""),
                    str(row.get("exe") or ""),
                    str(row.get("cmdline") or ""),
                    str(row.get("cgroup_unit") or ""),
                    _normalize_iso_utc(row.get("started_at")) or now_iso,
                    _normalize_iso_utc(row.get("ended_at")),
                    int(row["exit_code"]) if row.get("exit_code") is not None else None,
                    int(row["peak_rss_kib"]) if row.get("peak_rss_kib") is not None else None,
                    int(row["cpu_user_ms"]) if row.get("cpu_user_ms") is not None else None,
                    int(row["cpu_sys_ms"]) if row.get("cpu_sys_ms") is not None else None,
                    int(row["io_read_bytes"]) if row.get("io_read_bytes") is not None else None,
                    int(row["io_write_bytes"]) if row.get("io_write_bytes") is not None else None,
                    int(row["thread_peak"]) if row.get("thread_peak") is not None else None,
                )
            )

        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO process_instances (
                    boot_id, pid, start_ticks, ppid, uid, comm, exe, cmdline, cgroup_unit,
                    started_at, ended_at, exit_code, peak_rss_kib, cpu_user_ms, cpu_sys_ms,
                    io_read_bytes, io_write_bytes, thread_peak
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(boot_id, pid, start_ticks) DO UPDATE SET
                    ppid = COALESCE(excluded.ppid, process_instances.ppid),
                    uid = COALESCE(excluded.uid, process_instances.uid),
                    comm = CASE WHEN excluded.comm != '' THEN excluded.comm ELSE process_instances.comm END,
                    exe = CASE WHEN excluded.exe != '' THEN excluded.exe ELSE process_instances.exe END,
                    cmdline = CASE WHEN excluded.cmdline != '' THEN excluded.cmdline ELSE process_instances.cmdline END,
                    cgroup_unit = CASE WHEN excluded.cgroup_unit != '' THEN excluded.cgroup_unit ELSE process_instances.cgroup_unit END,
                    ended_at = COALESCE(excluded.ended_at, process_instances.ended_at),
                    exit_code = COALESCE(excluded.exit_code, process_instances.exit_code),
                    peak_rss_kib = CASE
                        WHEN excluded.peak_rss_kib IS NULL THEN process_instances.peak_rss_kib
                        WHEN process_instances.peak_rss_kib IS NULL THEN excluded.peak_rss_kib
                        ELSE MAX(process_instances.peak_rss_kib, excluded.peak_rss_kib)
                    END,
                    cpu_user_ms = CASE
                        WHEN excluded.cpu_user_ms IS NULL THEN process_instances.cpu_user_ms
                        WHEN process_instances.cpu_user_ms IS NULL THEN excluded.cpu_user_ms
                        ELSE MAX(process_instances.cpu_user_ms, excluded.cpu_user_ms)
                    END,
                    cpu_sys_ms = CASE
                        WHEN excluded.cpu_sys_ms IS NULL THEN process_instances.cpu_sys_ms
                        WHEN process_instances.cpu_sys_ms IS NULL THEN excluded.cpu_sys_ms
                        ELSE MAX(process_instances.cpu_sys_ms, excluded.cpu_sys_ms)
                    END,
                    io_read_bytes = CASE
                        WHEN excluded.io_read_bytes IS NULL THEN process_instances.io_read_bytes
                        WHEN process_instances.io_read_bytes IS NULL THEN excluded.io_read_bytes
                        ELSE MAX(process_instances.io_read_bytes, excluded.io_read_bytes)
                    END,
                    io_write_bytes = CASE
                        WHEN excluded.io_write_bytes IS NULL THEN process_instances.io_write_bytes
                        WHEN process_instances.io_write_bytes IS NULL THEN excluded.io_write_bytes
                        ELSE MAX(process_instances.io_write_bytes, excluded.io_write_bytes)
                    END,
                    thread_peak = CASE
                        WHEN excluded.thread_peak IS NULL THEN process_instances.thread_peak
                        WHEN process_instances.thread_peak IS NULL THEN excluded.thread_peak
                        ELSE MAX(process_instances.thread_peak, excluded.thread_peak)
                    END
                """,
                params,
            )
            self._conn.commit()
        return len(params)

    def record_process_samples(self, rows: Sequence[dict[str, Any]]) -> int:
        if not rows:
            return 0
        now_iso = datetime.now(timezone.utc).isoformat()
        params: list[tuple[Any, ...]] = []
        for row in rows:
            params.append(
                (
                    str(row["boot_id"]),
                    int(row["pid"]),
                    int(row["start_ticks"]),
                    _normalize_iso_utc(row.get("ts")) or now_iso,
                    str(row.get("state") or ""),
                    float(row["cpu_pct"]) if row.get("cpu_pct") is not None else None,
                    int(row["rss_kib"]) if row.get("rss_kib") is not None else None,
                    int(row["num_threads"]) if row.get("num_threads") is not None else None,
                    int(row["io_read_bytes"]) if row.get("io_read_bytes") is not None else None,
                    int(row["io_write_bytes"]) if row.get("io_write_bytes") is not None else None,
                )
            )
        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO process_samples (
                    boot_id, pid, start_ticks, ts, state, cpu_pct, rss_kib, num_threads, io_read_bytes, io_write_bytes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(boot_id, pid, start_ticks, ts) DO UPDATE SET
                    state = excluded.state,
                    cpu_pct = excluded.cpu_pct,
                    rss_kib = excluded.rss_kib,
                    num_threads = excluded.num_threads,
                    io_read_bytes = COALESCE(excluded.io_read_bytes, process_samples.io_read_bytes),
                    io_write_bytes = COALESCE(excluded.io_write_bytes, process_samples.io_write_bytes)
                """,
                params,
            )
            self._conn.commit()
        return len(params)

    def list_boot_sessions(self, limit: int = 30) -> list[dict[str, Any]]:
        clamped = max(1, min(int(limit), 500))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT b.boot_id, b.started_at, b.ended_at, b.clean_shutdown, b.kernel,
                       COUNT(p.pid) AS process_count
                FROM boot_sessions b
                LEFT JOIN process_instances p ON p.boot_id = b.boot_id
                GROUP BY b.boot_id
                ORDER BY b.started_at DESC
                LIMIT ?
                """,
                (clamped,),
            ).fetchall()
        return [
            {
                "boot_id": r["boot_id"],
                "started_at": r["started_at"],
                "ended_at": r["ended_at"],
                "clean_shutdown": bool(r["clean_shutdown"]),
                "kernel": r["kernel"],
                "process_count": int(r["process_count"] or 0),
            }
            for r in rows
        ]

    def query_process_history(
        self,
        boot_id: str | None = None,
        comm: str | None = None,
        cmdline: str | None = None,
        cgroup: str | None = None,
        pid: int | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if boot_id:
            clauses.append("boot_id = ?")
            params.append(str(boot_id))
        if pid is not None:
            clauses.append("pid = ?")
            params.append(int(pid))
        if comm:
            clauses.append("LOWER(comm) LIKE ?")
            params.append(f"%{str(comm).lower()}%")
        if cmdline:
            clauses.append("LOWER(cmdline) LIKE ?")
            params.append(f"%{str(cmdline).lower()}%")
        if cgroup:
            clauses.append("LOWER(cgroup_unit) LIKE ?")
            params.append(f"%{str(cgroup).lower()}%")
        since_iso = _normalize_iso_utc(since)
        if since_iso:
            clauses.append("(started_at >= ? OR (ended_at IS NOT NULL AND ended_at >= ?))")
            params.extend((since_iso, since_iso))
        until_iso = _normalize_iso_utc(until)
        if until_iso:
            clauses.append("started_at <= ?")
            params.append(until_iso)

        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        clamped = max(1, min(int(limit), 2000))
        sql = f"SELECT * FROM process_instances {where} ORDER BY started_at DESC, pid ASC LIMIT ?"
        params.append(clamped)

        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [_row_to_process_instance(r) for r in rows]

    def get_process_timeline(
        self,
        boot_id: str,
        pid: int,
        start_ticks: int | None = None,
    ) -> dict[str, Any] | None:
        b_id = str(boot_id)
        p_id = int(pid)
        with self._lock:
            if start_ticks is not None:
                inst_row = self._conn.execute(
                    "SELECT * FROM process_instances WHERE boot_id = ? AND pid = ? AND start_ticks = ?",
                    (b_id, p_id, int(start_ticks)),
                ).fetchone()
            else:
                inst_row = self._conn.execute(
                    "SELECT * FROM process_instances WHERE boot_id = ? AND pid = ? ORDER BY start_ticks DESC LIMIT 1",
                    (b_id, p_id),
                ).fetchone()
            if inst_row is None:
                return None

            instance = _row_to_process_instance(inst_row)
            s_ticks = int(instance["start_ticks"])
            started_at = str(instance["started_at"])
            ended_at = instance["ended_at"]
            end_bound = str(ended_at) if ended_at else datetime.now(timezone.utc).isoformat()

            parent_row = None
            ppid = instance.get("ppid")
            if ppid is not None and int(ppid) > 0:
                parent_row = self._conn.execute(
                    """
                    SELECT * FROM process_instances
                    WHERE boot_id = ? AND pid = ? AND started_at <= ?
                      AND (ended_at IS NULL OR ended_at >= ?)
                    ORDER BY start_ticks DESC LIMIT 1
                    """,
                    (b_id, int(ppid), started_at, started_at),
                ).fetchone()
                if parent_row is None:
                    parent_row = self._conn.execute(
                        """
                        SELECT * FROM process_instances
                        WHERE boot_id = ? AND pid = ? AND started_at <= ?
                        ORDER BY start_ticks DESC LIMIT 1
                        """,
                        (b_id, int(ppid), started_at),
                    ).fetchone()

            if ended_at:
                child_rows = self._conn.execute(
                    """
                    SELECT * FROM process_instances
                    WHERE boot_id = ? AND ppid = ? AND started_at >= ? AND started_at <= ?
                    ORDER BY started_at ASC, pid ASC
                    """,
                    (b_id, p_id, started_at, str(ended_at)),
                ).fetchall()
            else:
                child_rows = self._conn.execute(
                    """
                    SELECT * FROM process_instances
                    WHERE boot_id = ? AND ppid = ? AND started_at >= ?
                    ORDER BY started_at ASC, pid ASC
                    """,
                    (b_id, p_id, started_at),
                ).fetchall()

            sample_rows = self._conn.execute(
                """
                SELECT * FROM process_samples
                WHERE boot_id = ? AND pid = ? AND start_ticks = ?
                ORDER BY ts ASC
                """,
                (b_id, p_id, s_ticks),
            ).fetchall()

            event_rows = self._conn.execute(
                """
                SELECT * FROM events
                WHERE ts >= ? AND ts <= ?
                ORDER BY ts ASC, id ASC
                """,
                (started_at, end_bound),
            ).fetchall()

        return {
            "instance": instance,
            "parent": _row_to_process_instance(parent_row) if parent_row is not None else None,
            "children": [_row_to_process_instance(r) for r in child_rows],
            "samples": [_row_to_process_sample(r) for r in sample_rows],
            "overlapping_events": [
                {
                    "id": r["id"],
                    "ts": r["ts"],
                    "category": r["category"],
                    "severity": r["severity"],
                    "metric": r["metric"],
                    "message": r["message"],
                    "data": json.loads(r["data_json"]),
                }
                for r in event_rows
            ],
        }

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
