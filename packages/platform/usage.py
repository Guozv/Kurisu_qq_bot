"""Best-effort daily counters. Callers supply registered names only, never request data."""

from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from threading import Lock
import time

BEIJING = timezone(timedelta(hours=8))
SCHEMA = """
CREATE TABLE IF NOT EXISTS feature_usage_daily (
    day TEXT NOT NULL,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    calls INTEGER NOT NULL,
    successes INTEGER NOT NULL,
    failures INTEGER NOT NULL,
    elapsed_ms INTEGER NOT NULL,
    PRIMARY KEY (day, kind, name)
) WITHOUT ROWID
"""
_MERGE = """
INSERT INTO feature_usage_daily(day, kind, name, calls, successes, failures, elapsed_ms)
VALUES (?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(day, kind, name) DO UPDATE SET
    calls = calls + excluded.calls,
    successes = successes + excluded.successes,
    failures = failures + excluded.failures,
    elapsed_ms = elapsed_ms + excluded.elapsed_ms
"""


def _today():
    return datetime.now(BEIJING).date()


class _Buffer:
    def __init__(self):
        self.pending = {}
        self.lock = Lock()
        self.writer = Lock()

    def add(self, key, counts):
        with self.lock:
            current = self.pending.setdefault(key, [0, 0, 0, 0])
            for i, count in enumerate(counts):
                current[i] += count

    def flush(self, db):
        # Shutdown may race a cancelled asyncio.to_thread task. Serialize writes,
        # but keep recording independent of SQLite waits.
        with self.writer:
            with self.lock:
                if not self.pending:
                    return
                batch, self.pending = self.pending, {}
            try:
                with closing(db.connect()) as conn, conn:
                    conn.execute("PRAGMA busy_timeout=250")
                    conn.execute("BEGIN IMMEDIATE")
                    conn.executemany(_MERGE, ((*key, *values) for key, values in batch.items()))
            except Exception:
                for key, counts in batch.items():
                    self.add(key, counts)


def record(db, kind, name, started, success):
    """Count a completed execution, including failures and cancellations."""
    try:
        elapsed = max(0, round(1000 * (time.monotonic() - started)))
        buffer = getattr(db, "_feature_usage", None)
        if buffer is None:
            buffer = vars(db).setdefault("_feature_usage", _Buffer())
        buffer.add((_today().isoformat(), kind, name), (1, int(success), int(not success), elapsed))
    except Exception:
        pass


@dataclass
class Outcome:
    success: bool = True


@contextmanager
def measure(db, kind, name):
    started = time.monotonic()
    outcome = Outcome()
    completed = False
    try:
        yield outcome
        completed = True
    finally:
        record(db, kind, name, started, completed and outcome.success)


def flush(db):
    buffer = getattr(db, "_feature_usage", None)
    if buffer is not None:
        buffer.flush(db)


def summary(db, days):
    """Read committed totals only. The admin process never flushes bot state."""
    if days not in (7, 30):
        raise ValueError("Unsupported usage window")
    end = _today()
    start = end - timedelta(days=days - 1)
    with closing(db.connect()) as conn:
        rows = conn.execute(
            """SELECT kind, name, SUM(calls) AS calls, SUM(successes) AS successes,
                      SUM(failures) AS failures, SUM(elapsed_ms) AS elapsed_ms
               FROM feature_usage_daily WHERE day BETWEEN ? AND ?
               GROUP BY kind, name ORDER BY calls DESC, kind, name""",
            (start.isoformat(), end.isoformat()),
        )
        return dict(days=days, start=start.isoformat(), end=end.isoformat(), items=[dict(r) for r in rows])
