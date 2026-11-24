from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

from lsg.common.models import Reading
from lsg.common.paths import state_dir


def default_db_path() -> Path:
    return state_dir() / "lsg.db"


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
            existing = {
                r[0]
                for r in cur.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name IN ('metrics_raw', 'events', 'kv_state')"
                ).fetchall()
            }
            has_idx = cur.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_metrics_metric_id'"
            ).fetchone() is not None
            if existing != {"metrics_raw", "events", "kv_state"} or not has_idx:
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

    def prune(self, raw_retention_hours: int = 24, event_retention_days: int = 30) -> tuple[int, int]:
        now = datetime.now(timezone.utc)
        raw_cutoff = (now - timedelta(hours=raw_retention_hours)).isoformat()
        evt_cutoff = (now - timedelta(days=event_retention_days)).isoformat()
        with self._lock:
            c1 = self._conn.execute("DELETE FROM metrics_raw WHERE ts < ?", (raw_cutoff,)).rowcount
            c2 = self._conn.execute("DELETE FROM events WHERE ts < ?", (evt_cutoff,)).rowcount
            self._conn.commit()
        return c1, c2

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True
