"""Offline replay using the production SQLite queue and a deterministic fake provider.

Run from the chosen source tree with PYTHONPATH=.  No QQ adapter or model endpoint is created.
The provider returns the same indexed evidence errors across revisions, correcting only the
specific claims requested by the actual queue. Time is simulated; execution time is not scored.
"""

from __future__ import annotations

import asyncio
import json
import math
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.group_context_history import GroupContextArchive

START = 2_000_000_000.0
TOPICS = ("周五例会", "周六聚餐", "周日出游")


class Provider:
    configured = True

    def __init__(self, errors):
        self.errors = errors
        self.calls = 0
        self.clock = START

    async def complete(self, messages, **_):
        self.calls += 1
        body = json.loads(messages[-1]["content"])
        repair = body.get("repair_topics") or ([body["repair_topic"]] if "repair_topic" in body else [])
        result = {"kind": "repair"} if repair else {"kind": "segment", "segment_summary": "周末安排已确定。"}
        result["long_term_memories"] = [
            dict(
                topic=topic,
                category="event",
                summary=topic,
                evidence_seqs=[n if repair or n > self.errors else 99],
            )
            for n, topic in enumerate(TOPICS, 1)
            if not repair or topic in repair
        ]
        return json.dumps(result, ensure_ascii=False)


def setup(root, provider):
    config = Settings(
        _env_file=None,
        data_dir=root,
        bot_qq=800,
        owner_qq=900,
        allowed_groups="101,102,103",
        group_context_messages=40,
        group_context_short_ttl_hours=24,
    )
    return GroupContextArchive(config, Database(config.database_path), provider, clock=lambda: provider.clock)


def insert(archive, rows):
    with archive.db.transaction() as conn:
        conn.executemany("INSERT INTO group_context_buffer VALUES(800,?,?,201,'群友','user',?,?,0)", rows)


async def repair_case(root, errors):
    provider = Provider(errors)
    archive = setup(root, provider)
    insert(archive, [(101, str(n), TOPICS[n] if n < 3 else "收到", START - 150 + n) for n in range(50)])
    for _ in range(12):
        await archive.tick()
        with closing(archive.db.connect()) as conn:
            if not conn.execute("SELECT 1 FROM group_memory_candidates").fetchone():
                break
        provider.clock += max(15, archive.next_delay)
    with closing(archive.db.connect()) as conn:
        found = sorted(
            row[0] for row in conn.execute("SELECT topic FROM group_long_term_memories WHERE status='active'")
        )
        remaining = conn.execute("SELECT count(*) FROM group_context_buffer").fetchone()[0]
        assert found == sorted(TOPICS) and remaining == 40, (errors, found, remaining)
    return provider.calls


async def backlog_case(root):
    provider = Provider(0)
    archive = setup(root, provider)
    rows = [(101 + n % 3, str(n), "讨论课程", START - 130 + n / 10) for n in range(1000)]
    insert(archive, rows)
    waiting = {mid: at for _, mid, _, at in rows}
    delays = []

    async def clean(messages, **_):
        provider.calls += 1
        body = json.loads(messages[-1]["content"])
        if body.get("recent_segments"):
            result = {"kind": "merge", "rolling_summary": "课程讨论。"}
        else:
            result = {"kind": "segment", "segment_summary": "课程讨论。"}
        if body["extract_long_term"] and not body.get("segment_only"):
            result["long_term_memories"] = []
        return json.dumps(result, ensure_ascii=False)

    provider.complete = clean
    for turn in range(40):
        if turn == 2:
            archive = GroupContextArchive(
                archive.settings, archive.db, provider, clock=lambda: provider.clock
            )
        await archive.tick()
        with closing(archive.db.connect()) as conn:
            live = {m for (m,) in conn.execute("SELECT message_id FROM group_context_buffer")}
        for mid in waiting.keys() - live:
            delays.append(provider.clock - waiting.pop(mid))
        if len(live) == 120:
            break
        provider.clock += archive.next_delay
    # Every removed input must be accounted for by successful compression, not eviction.
    with closing(archive.db.connect()) as conn:
        done = conn.execute(
            "SELECT sum(n) FROM chat_events WHERE kind='compression' AND outcome='done'"
        ).fetchone()[0]
    assert done == len(delays) == 880
    assert live == {str(n) for n in range(880, 1000)}
    return {
        "compressed": done,
        "kept": len(live),
        "calls": provider.calls,
        "p95_simulated_seconds": round(sorted(delays)[math.ceil(0.95 * len(delays)) - 1], 1),
    }


async def main():
    with TemporaryDirectory(prefix="kurisu-memory-replay-") as tmp:
        root = Path(tmp)
        costs = [await repair_case(root / str(n), n) for n in range(4)]
        return {
            "calls_by_bad_claims": costs,
            "mixed_calls": sum(costs),
            "mixed_saved": 12,
            "backlog": await backlog_case(root / "backlog"),
        }


if __name__ == "__main__":
    print(json.dumps(asyncio.run(main()), ensure_ascii=False))
