"""SQLite persistence. Credit and totaliser changes are written in one transaction,
and top-up references are unique so a retried payment callback cannot credit twice."""
from __future__ import annotations

import json
import sqlite3
import threading
from typing import List, Optional, Tuple


class Storage:
    def __init__(self, path: str):
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=FULL")  # credit must survive power loss
            self._db.executescript(
                """
                CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS readings(ts REAL, total_l REAL, flow_lpm REAL);
                CREATE INDEX IF NOT EXISTS readings_ts ON readings(ts);
                CREATE TABLE IF NOT EXISTS events(ts REAL, kind TEXT, detail TEXT);
                CREATE TABLE IF NOT EXISTS topups(ref TEXT PRIMARY KEY, amount TEXT, ts REAL);
                """
            )

    def load_state(self) -> dict:
        with self._lock:
            rows = self._db.execute("SELECT key, value FROM state").fetchall()
        return {k: json.loads(v) for k, v in rows}

    def apply(self, state: dict, topup: Optional[Tuple[str, str, float]] = None) -> bool:
        """Atomically save state (and optionally a top-up record). False = duplicate top-up ref."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                if topup is not None:
                    ref, amount, ts = topup
                    if self._db.execute("SELECT 1 FROM topups WHERE ref=?", (ref,)).fetchone():
                        self._db.execute("ROLLBACK")
                        return False
                    self._db.execute("INSERT INTO topups VALUES (?,?,?)", (ref, amount, ts))
                self._db.executemany(
                    "INSERT INTO state(key,value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    [(k, json.dumps(v)) for k, v in state.items()],
                )
                self._db.execute("COMMIT")
                return True
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def log_event(self, ts: float, kind: str, detail: str = "") -> None:
        with self._lock:
            self._db.execute("INSERT INTO events VALUES (?,?,?)", (ts, kind, detail))

    def log_reading(self, ts: float, total_l: float, flow_lpm: float) -> None:
        with self._lock:
            self._db.execute("INSERT INTO readings VALUES (?,?,?)", (ts, total_l, flow_lpm))

    def prune(self, older_than_ts: float) -> None:
        with self._lock:
            self._db.execute("DELETE FROM readings WHERE ts < ?", (older_than_ts,))

    def events(self, limit: int = 100) -> List[tuple]:
        with self._lock:
            rows = self._db.execute(
                "SELECT ts, kind, detail FROM events ORDER BY rowid DESC LIMIT ?", (limit,)
            ).fetchall()
        return list(reversed(rows))

    def close(self) -> None:
        with self._lock:
            self._db.close()
