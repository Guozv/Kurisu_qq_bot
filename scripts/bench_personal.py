"""Offline paired benchmark. No live services or existing database are used."""

import asyncio
import json
import resource
import tempfile
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from packages.core.db import Database
from packages.core.group_memory_store import GroupMemoryStore
from packages.core.semantic_memory import SemanticMemory, MODEL


def pct(values, p=0.95):
    return round(sorted(values)[max(0, int(len(values) * p + 0.9999) - 1)] * 1000, 2) if values else None


def timed(fn, *args):
    start = time.perf_counter()
    result = fn(*args)
    return result, time.perf_counter() - start


async def run(root):
    import numpy as np

    db = Database(root / "synthetic.db")
    settings = SimpleNamespace(bot_qq=800, owner_qq=900, group_ids=list(range(101, 201)))
    mem = SemanticMemory(GroupMemoryStore(settings, db))
    assert await mem.warmup(), "verified model required"
    rng = np.random.default_rng(9)
    q = "周末烧烤约定"
    stamp = time.time()
    query = await mem._encode([q], 2)
    assert query is not None
    scope = SimpleNamespace(key="800:group:101", bot_id=800, target_id=101, kind="group")
    for size in (500, 5000, 50000):
        with db.transaction() as c:
            start = c.execute("select count(*) from group_long_term_memories").fetchone()[0]
            for i in range(start, size):
                gid = 101 + i // 500
                text = q if i == 0 else "活动安排" + str(i)
                mid = c.execute(
                    "INSERT INTO group_long_term_memories(bot,gid,topic,category,summary,start_at,end_at,created_at,updated_at) VALUES(800,?,?,'event',?,?,?,?,?)",
                    (gid, text, "今天在操场参加活动" + str(i), stamp, stamp, stamp, stamp),
                ).lastrowid
                val = rng.normal(size=512).astype("<f4")
                c.execute(
                    "insert into group_memory_vectors values(800,?,?,?,?,?)",
                    (gid, mid, MODEL, 1, (query[0] if not i else val / np.linalg.norm(val)).tobytes()),
                )
        multi = []
        for _ in range(5):
            t = time.perf_counter()
            assert await mem.recall(scope, q)
            multi.append(time.perf_counter() - t)
        if size == 500:
            await load_test(db, mem, scope, q)
        with db.transaction() as c:
            # Remap only the synthetic DB, without involving production capacity/eviction rules.
            c.execute("DROP TRIGGER group_vector_change")
            c.execute("update group_long_term_memories set gid=101")
            c.execute("update group_memory_vectors set gid=101")
        loading, ranking = [], []
        for _ in range(6):
            rows, t = timed(mem._load, 101, q, "", [], [])
            assert len(rows) == size
            result, r = timed(mem._rank, 101, rows, query)
            assert result[1][0][0] == 1
            del rows
            loading.append(t)
            ranking.append(r)
        start = time.perf_counter()
        ok = bool(await mem.recall(scope, q))
        print(
            json.dumps(
                dict(
                    size=size,
                    group500_ms=pct(multi),
                    load_ms=pct(loading[1:]),
                    rank_ms=pct(ranking[1:]),
                    rss_mb=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024,
                    bounded_hit=ok,
                    bounded_ms=round(1000 * (time.perf_counter() - start), 1),
                )
            ),
            flush=True,
        )
        with db.transaction() as c:
            c.execute("update group_long_term_memories set gid=101+((id-1)/500)")
            c.execute("update group_memory_vectors set gid=101+((memory_id-1)/500)")
        from packages.core.semantic_memory import SCHEMA

        db.execute_script(SCHEMA)
    mem.close()


async def load_test(db, mem, scope, q):
    from packages.core.memory_privacy import redact_privacy

    # Independent scopes approximated by concurrent requests, one fixed network delay.
    for width in [1, 10, 50, 100]:
        for busy in [False, True]:
            lat, loop, locks, hits = [], [], [], []
            done = asyncio.Event()

            async def beat(done=done, loop=loop):
                while not done.is_set():
                    t = time.perf_counter()
                    await asyncio.sleep(0.01)
                    loop.append(max(0, time.perf_counter() - t - 0.01))

            def write():
                with closing(db.connect()) as c:
                    _, elapsed = timed(c.execute, "BEGIN IMMEDIATE")
                    c.execute("insert or replace into state values('sample','item','1')")
                    c.commit()
                    return elapsed

            async def agent(done=done, locks=locks):
                while not done.is_set():
                    locks.append(await asyncio.to_thread(write))
                    await mem._encode(["资料处理"] * 4, 0.2)
                    await asyncio.sleep(0.05)

            async def request(hits=hits, lat=lat):
                t = time.perf_counter()
                redact_privacy(q * 12)
                hits.append(bool(await mem.recall(scope, q)))
                await asyncio.sleep(0.05)
                lat.append(time.perf_counter() - t)

            jobs = [asyncio.create_task(beat())]
            if busy:
                jobs.extend(asyncio.create_task(agent()) for _ in range(2))
            start = time.perf_counter()
            cpu = time.process_time()
            for _ in range(5):
                await asyncio.gather(*(request() for i in range(width)))
            elapsed = time.perf_counter() - start
            done.set()
            await asyncio.gather(*jobs)
            print(
                json.dumps(
                    dict(
                        width=width,
                        busy=busy,
                        p50=pct(lat, 0.5),
                        p95=pct(lat),
                        loop99=pct(loop, 0.99),
                        lock95=pct(locks),
                        cpu_s=round(time.process_time() - cpu, 2),
                        qps=round(len(lat) / elapsed, 1),
                        hits=sum(hits),
                        total=len(hits),
                    )
                ),
                flush=True,
            )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as root:
        asyncio.run(run(Path(root)))
