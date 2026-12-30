"""Best-effort, content-free SQLite timings. Only successful sub-100 ms spans roll up."""

from collections import Counter
from contextlib import closing, contextmanager
import json
from threading import Lock
import time

STAGES = frozenset({"sqlite_wait", "sqlite_tx"})
SLOW_MS = 100
SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_timing_minutes (
    bot INTEGER NOT NULL, owner INTEGER NOT NULL, minute INTEGER NOT NULL,
    source TEXT NOT NULL, stage TEXT NOT NULL,
    samples INTEGER NOT NULL, bins TEXT NOT NULL,
    PRIMARY KEY (bot, owner, minute, source, stage)
) WITHOUT ROWID
"""
_MERGE = """
INSERT INTO agent_timing_minutes VALUES (?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(bot, owner, minute, source, stage) DO UPDATE SET
    samples = samples + excluded.samples,
    bins = merge_bins(bins, excluded.bins)
"""
# Keep recording bounded during a prolonged outage. At eight sources and two
# stages this holds at least 16 minutes, normally much longer.
_MAX_BUCKETS = 256
_MAX_DETAILS = 2048


def _encode(bins):
    return json.dumps(bins, separators=(",", ":"))


def _merge_bins(left, right):
    bins = Counter(json.loads(left))
    bins.update(json.loads(right))
    return _encode(bins)


@contextmanager
def _transaction(db, timeout):
    # Do not use the instrumented transaction: it waits up to 30s and would
    # measure the act of recording diagnostics in the enclosing turn.
    with closing(db.connect()) as c, c:
        c.execute(f"PRAGMA busy_timeout={timeout}")
        c.execute("BEGIN IMMEDIATE")
        yield c


class Buffer:
    """One bot/owner. Only background flushes ever wait for another writer."""

    def __init__(self, db, bot, owner):
        self.db = db
        self.scope = (bot, owner)
        self._lock = Lock()
        self._writer = Lock()
        self._pending = {}
        self._details = []
        self._detail_rows = 0
        self._cleanup_at = 0

    def _bucket(self, key):
        if key not in self._pending:
            if len(self._pending) >= _MAX_BUCKETS:
                del self._pending[min(self._pending)]
            self._pending[key] = Counter()
        return self._pending[key]

    def record(self, at, source, stage, ms):
        # Match the original round(ms, 1), including half-way values. Sparse
        # integer tenths need at most 1001 keys, including 99.99 -> 100.0.
        tick = round(round(ms, 1) * 10)
        with self._lock:
            self._bucket((int(at // 60) * 60, source, stage))[tick] += 1

    def write(self, *statements, retry=True):
        """Keep detail and its terminal upsert atomic, retry together on contention."""
        try:
            with _transaction(self.db, 0) as c:
                for sql, rows in statements:
                    c.executemany(sql, rows)
        except Exception:
            if not retry:  # Replaying a stale heartbeat could overwrite a newer snapshot.
                return
            n = sum(len(rows) for _, rows in statements)
            with self._lock:
                if self._detail_rows + n <= _MAX_DETAILS:
                    self._details.append(statements)
                    self._detail_rows += n

    def flush(self):
        # A cancelled asyncio.to_thread can still be running during shutdown.
        # Swap under the short lock and serialize snapshots, never recording.
        with self._writer:
            with self._lock:
                batch, self._pending = self._pending, {}
                details, self._details = self._details, []
                n, self._detail_rows = self._detail_rows, 0
            if details:
                try:
                    with _transaction(self.db, 100) as c:
                        for statements in details:
                            for sql, rows in statements:
                                c.executemany(sql, rows)
                except Exception:
                    with self._lock:
                        if self._detail_rows + n <= _MAX_DETAILS:
                            self._details[:0] = details
                            self._detail_rows += n
            now = time.time()
            cleanup = now >= self._cleanup_at
            if not batch and not cleanup:
                return
            try:
                with _transaction(self.db, 100) as c:
                    c.create_function("merge_bins", 2, _merge_bins)
                    c.executemany(
                        _MERGE,
                        (
                            (*self.scope, *key, sum(bins.values()), _encode(bins))
                            for key, bins in batch.items()
                        ),
                    )
                    if cleanup:
                        c.execute(
                            "DELETE FROM agent_timing_minutes WHERE bot=? AND owner=? AND minute<?",
                            (*self.scope, int(now // 60) * 60 - 30 * 86400),
                        )
                if cleanup:
                    self._cleanup_at = now + 3600
            except Exception:
                with self._lock:
                    for key, bins in batch.items():
                        self._bucket(key).update(bins)


def minutes(c, scope):
    bot, owner, since = scope
    # The bucket containing the boundary may overlap by less than 60 seconds.
    for source, stage, count, bins in c.execute(
        "SELECT source,stage,samples,bins FROM agent_timing_minutes WHERE bot=? AND owner=? AND minute>=?",
        (bot, owner, int(since // 60) * 60),
    ):
        yield source, stage, count, json.loads(bins)


class Percentiles:
    """Weighted nearest ranks. Spill high-cardinality legacy/detail data to SQLite."""

    _LIMIT = 16384

    def __init__(self, c):
        self._db = c
        self._ids = {}
        self._counts = Counter()
        self._bins = Counter()
        self._spilled = False

    def add(self, group, ms, weight=1):
        if ms is None:
            return
        series = self._ids.setdefault(group, len(self._ids))
        self._counts[series] += weight
        self._bins[series, round(ms, 1)] += weight
        if len(self._bins) >= self._LIMIT:
            self._spill()

    def _spill(self):
        if not self._spilled:
            self._db.execute("CREATE TEMP TABLE timing_ranks(series INTEGER, ms REAL, n INTEGER)")
            self._spilled = True
        self._db.executemany(
            "INSERT INTO timing_ranks VALUES (?,?,?)", ((*key, n) for key, n in self._bins.items())
        )
        self._bins.clear()

    def resolve(self):
        if self._spilled:
            self._spill()
            rows = self._db.execute("SELECT series,ms,n FROM timing_ranks ORDER BY series,ms")
        else:
            rows = ((*key, n) for key, n in sorted(self._bins.items()))
        results = [[] for _ in self._ids]
        last = None
        for series, ms, n in rows:
            if last != series:
                last, seen = series, 0
                ranks = [(self._counts[series] * q + 99) // 100 for q in (50, 95, 99)]
            seen += n
            values = results[series]
            while len(values) < 3 and seen >= ranks[len(values)]:
                values.append(ms)
        return {group: results[series] for group, series in self._ids.items()}
