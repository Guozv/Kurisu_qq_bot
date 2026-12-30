"""Offline replay. Run python -m scripts.bench_agent_timings from the project root.

270,000 synthetic observations in three days, two active sources per minute,
90% SQLite, deterministic failures and slow spans. Compare occupied SQLite
pages including indexes, excluding empty schemas, WAL traffic and free space.
"""

from contextlib import closing
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from unittest.mock import patch

from packages.core import agent_metrics
from packages.core.db import Database

SETTINGS = SimpleNamespace(bot_qq=800, owner_qq=900)
BUSINESS = ("qwen", "tool", "send", "queue", "turn")


def observations(seq):
    if seq % 10 == 9:
        return BUSINESS[seq // 10 % len(BUSINESS)], (seq % 2000) / 3, "ok"
    wait = (seq - seq // 10) % 2 == 0
    stage = "sqlite_wait" if wait else "sqlite_tx"
    ms = (seq * 37 % (250 if wait else 5800)) / 1000
    if seq % 503 == 0:
        ms += 100
    return stage, ms, "failed" if seq % 997 == 0 else "ok"


def storage(db):
    with closing(db.connect()) as c:
        pages = (
            c.execute("PRAGMA page_count").fetchone()[0] - c.execute("PRAGMA freelist_count").fetchone()[0]
        )
        return pages * c.execute("PRAGMA page_size").fetchone()[0]


def replay(folder, minutes=4320):
    raw = agent_metrics.Metrics(SETTINGS, Database(folder / "raw.db"))
    current = agent_metrics.Metrics(SETTINGS, Database(folder / "current.db"))
    old_empty, new_empty = storage(raw.db), storage(current.db)
    start = int(time.time() // 60 - minutes) * 60
    seq = 0
    # Freeze just the collector clock. Real file-backed databases and production
    # measure/track/flush paths exercise sparse bin encoding and per-turn detail.
    clock = SimpleNamespace(time=lambda: at)
    with raw.db.transaction() as c, patch.object(agent_metrics, "time", clock):
        for minute in range(minutes):
            at = start + 60 * minute + 0.1
            for source in ("maintenance", "direct" if minute % 2 else "agent"):
                turn = f"{seq:020x}"
                rows = []
                with current.track(source):
                    for _ in range(31 + int(seq % 125 == 0)):
                        stage, ms, outcome = observations(seq)
                        agent_metrics.measure(stage, ms, outcome=outcome)
                        rows.append((800, 900, at, turn, source, stage, ms, None, None, None, outcome))
                        seq += 1
                c.executemany("INSERT INTO agent_samples VALUES(?,?,?,?,?,?,?,?,?,?,?)", rows)
            current.timings.flush()

    with closing(current.db.connect()) as c:
        details = c.execute("SELECT COUNT(*) FROM agent_samples").fetchone()[0]
        buckets, rolled = c.execute("SELECT COUNT(*),SUM(samples) FROM agent_timing_minutes").fetchone()
    assert details + rolled == seq
    original = raw.summary(30)["samples"]
    result = current.summary(30)["samples"]
    assert result == original
    before, after = storage(raw.db) - old_empty, storage(current.db) - new_empty
    return dict(
        observations=seq,
        details=details,
        minute_rows=buckets,
        stored_rows=details + buckets,
        row_reduction_pct=round(100 * (1 - (details + buckets) / seq), 2),
        raw_bytes=before,
        compact_bytes=after,
        byte_reduction_pct=round(100 * (1 - after / before), 2),
        identical_summary=True,
    )


if __name__ == "__main__":
    with TemporaryDirectory() as temp:
        stats = replay(Path(temp))
        print(json.dumps(stats, indent=2))
        if (
            stats["stored_rows"] * 5 > stats["observations"]
            or stats["compact_bytes"] * 5 > stats["raw_bytes"]
        ):
            raise SystemExit("Storage reduction below 80%")
