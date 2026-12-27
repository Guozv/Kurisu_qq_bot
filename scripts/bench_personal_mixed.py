"""Measure mixed reads without putting real messages or production services under load.

Run from the snapshot being measured, with its root on PYTHONPATH and
KURISU_VECTOR_DIR pointing at the verified local weights. The script can
live outside the snapshot. Each JSON line reports a separate workload.

One authorized synthetic group has 500 indexed events with distinct project
codes. This tests exact lexical+vector lookup, not paraphrase quality.
Within each wave every request has a unique query, so single-flight collapsing
cannot improve the score. IDs must match the designated event in the top three.
Timeout means the actual per-recall asyncio deadline fired. A fallback to
keywords can still be a hit. An empty fast result is never counted as a hit.
The 50 ms simulated remote wait is included only in end-to-end latency/QPS.
Busy runs add two periodic writers competing for SQLite and the same BGE
encoder. drain_ms counts additional time to join detached workers after a
trial. Timings are wave loads, not forecasts of QQ traffic or GPT latency.
Use --readers only to probe reader contention in versions with a semaphore.
"""

from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import contextvars
import cProfile
import json
from pathlib import Path
import pstats
import resource
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace

from packages.core import semantic_memory as impl
from packages.core.db import Database
from packages.core.group_memory_store import GroupMemoryStore
from packages.core.memory_privacy import redact_privacy
from packages.core.semantic_memory import MODEL, SemanticMemory

SCOPE = SimpleNamespace(bot_id=800, kind="group", target_id=101, key="800:group:101")
WORKLOADS = (
    "烧烤集合",
    "预约球馆",
    "讨论部署",
    "更新驱动",
    "安排实验",
    "组队报名",
    "整理资料",
    "分配任务",
    "论文答辩",
    "预约教室",
)
DEADLINES = contextvars.ContextVar("bench_deadlines", default=None)


class ClockProbe:
    """Observe timeout status without changing deadlines or cancellation behavior."""

    def __init__(self, mem):
        self.mem = mem
        self.by_question = {}

    def __getattr__(self, name):
        return getattr(asyncio, name)

    def timeout_at(self, *args, **kwargs):
        timeout = asyncio.timeout_at(*args, **kwargs)
        # A single timeout may guard an entire wave. Each question in this
        # workload is unique within a wave, and waves run sequentially.
        task = asyncio.current_task()
        shared = getattr(self.mem, "_shared_reads", {})
        owners = [self.by_question[key[1]] for key, reader in shared.items() if reader is task]
        if not owners and DEADLINES.get() is not None:
            owners = [DEADLINES.get()]
        for deadlines in owners:
            deadlines.append(timeout)
        return timeout


def quantile(times, p=0.95):
    if not times:
        return None
    return round(sorted(times)[max(0, int(len(times) * p + 0.999999) - 1)] * 1000, 2)


async def fixture(mem, db):
    stamp = time.time()
    sample = []
    docs = []
    with db.transaction() as c:
        for i in range(500):
            key = f"P{1000 + i}"
            topic = f"{WORKLOADS[i % len(WORKLOADS)]} {key}"
            summary = f"{key} 小组约定周{i % 7 + 1}到第{i + 1}会议室商量{WORKLOADS[i % len(WORKLOADS)]}。"
            mid = c.execute(
                "INSERT INTO group_long_term_memories(bot,gid,topic,category,summary,keywords_json,"
                "start_at,end_at,created_at,updated_at) VALUES(800,101,?,'event',?,?,?,?,?,?)",
                (topic, summary, json.dumps([key]), stamp, stamp, stamp, stamp),
            ).lastrowid
            sample.append((f"{key} 这个项目是怎么定的？", mid))
            docs.append(f"{topic} {key} {summary}")
    for start in range(0, len(sample), 16):
        block = docs[start : start + 16]
        vectors = await mem._encode(block, 10)
        if vectors is None:
            raise RuntimeError("Local encoder unavailable")
        with db.transaction() as c:
            for offset, v in enumerate(vectors):
                c.execute(
                    "INSERT INTO group_memory_vectors(bot,gid,memory_id,model,version,vector) "
                    "VALUES(800,101,?,?,1,?)",
                    (sample[start + offset][1], MODEL, v.tobytes()),
                )
    for text, mid in sample[:3]:
        hits = []
        await mem.recall(SCOPE, text, member_ids=(201,), hits=hits)
        assert (mid, 1) in hits, ("Warmup expected a hit", mid)
    return sample


def profile(mem, sample, rounds):
    timer = cProfile.Profile()
    for question, _ in sample[:rounds]:
        timer.runcall(mem._load, 101, question, "", (201,), ())
    stats = pstats.Stats(timer)
    names = {
        "_load",
        "_public",
        "_public_row",
        "_terms",
        "redact_privacy",
        "_safe_names",
        "_clean_text",
        "_normalize_ids",
        "loads",
        "overlaps",
        "_matches_person",
        "decode",
        "terms",
    }
    detail = []
    for (file, _line, name), (_, nc, self_seconds, total, _) in stats.stats.items():
        if name in names or "sqlite3." in name:
            detail.append(
                (
                    Path(file).name,
                    name,
                    nc,
                    round(self_seconds * 1000 / rounds, 2),
                    round(total * 1000 / rounds, 2),
                )
            )
    print(
        json.dumps(
            {
                "profile_columns": ["file", "function", "calls", "self_ms_per_load", "inclusive_ms_per_load"],
                "profile": sorted(detail, key=lambda r: -r[-1])[:22],
            }
        ),
        flush=True,
    )


async def trial(mem, db, sample, width, busy, waves):
    stop = asyncio.Event()
    delays, locks, local, end_to_end = [], [], [], []
    observed = []

    async def beat():
        while not stop.is_set():
            start = time.perf_counter()
            await asyncio.sleep(0.01)
            delays.append(max(0, time.perf_counter() - start - 0.01))

    def write():
        with closing(db.connect()) as c:
            start = time.perf_counter()
            c.execute("BEGIN IMMEDIATE")
            latency = time.perf_counter() - start
            c.execute("INSERT OR REPLACE INTO state VALUES('benchmark','tick','1')")
            c.commit()
        return latency

    async def competing_worker():
        while not stop.is_set():
            locks.append(await asyncio.to_thread(write))
            await mem._encode(["收集公开项目的更新信息"] * 4, 0.2)
            await asyncio.sleep(0.05)

    async def fetch(question, mid):
        recorded = []
        impl.asyncio.by_question[question] = recorded
        token = DEADLINES.set(recorded)
        hits, details = [], {}
        start = time.perf_counter()
        try:
            redact_privacy(question * 12)
            await mem.recall(SCOPE, question, member_ids=(201,), hits=hits, diagnostics=details)
        finally:
            DEADLINES.reset(token)
            del impl.asyncio.by_question[question]
        if not recorded:
            raise AssertionError("Deadline probe did not see a recall timeout context")
        local.append(time.perf_counter() - start)
        observed.append(
            ((mid, 1) in hits, any(t.expired() for t in recorded), bool(details.get("used_vectors")))
        )
        await asyncio.sleep(0.05)
        end_to_end.append(time.perf_counter() - start)

    started = time.perf_counter()
    cpu = time.process_time()
    jobs = [asyncio.create_task(beat())]
    if busy:
        jobs.extend(asyncio.create_task(competing_worker()) for _ in range(2))
    try:
        for wave in range(waves):
            # The multiplier is coprime to 500 and spreads topics across the database.
            await asyncio.gather(
                *(fetch(*sample[((wave * width + i) * 137) % len(sample)]) for i in range(width))
            )
        elapsed = time.perf_counter() - started
    finally:
        stop.set()
        await asyncio.gather(*jobs)
    hits, timeouts, vectors = map(sum, zip(*observed, strict=True))
    return {
        "width": width,
        "busy": busy,
        "waves": waves,
        "total": len(observed),
        "hits": hits,
        "timeouts": timeouts,
        "vector_uses": vectors,
        "miss_without_timeout": sum(not h and not t for h, t, _ in observed),
        "p50": quantile(end_to_end, 0.50),
        "p95": quantile(end_to_end),
        "local95": quantile(local),
        "loop99": quantile(delays, 0.99),
        "sqlite_writer_wait95": quantile(locks),
        "writes": len(locks),
        "qps": round(len(observed) / elapsed, 1),
        "hit_qps": round(hits / elapsed, 1),
        "cpu_s": round(time.process_time() - cpu, 3),
        "rss_peak_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
    }


async def run(root, args):
    db = Database(root / "mixed.db")
    settings = SimpleNamespace(bot_qq=800, owner_qq=900, group_ids=[101])
    mem = SemanticMemory(GroupMemoryStore(settings, db))
    if args.readers:
        if not hasattr(mem, "_reading"):
            raise RuntimeError("This version of SemanticMemory has no reader semaphore")
        mem._reading = asyncio.Semaphore(args.readers)
    print(
        json.dumps(
            {
                "mem_module": str(Path(impl.__file__).resolve()),
                "reader_override": args.readers,
                "budget_ms": 1000 * impl.TIMEOUT,
                "size": 500,
            }
        ),
        flush=True,
    )
    original = impl.asyncio
    try:
        if not await mem.warmup():
            raise RuntimeError("The verified local BGE model must be available")
        sample = await fixture(mem, db)
        if args.profile:
            profile(mem, sample, 10)
        impl.asyncio = ClockProbe(mem)
        for width in args.width:
            for busy in (False, True):
                # A cancelled to_thread task may still be finishing. Wait for
                # workers between trials so they cannot bias the next width.
                loop = asyncio.get_running_loop()
                pool = ThreadPoolExecutor(thread_name_prefix="mixed")
                loop.set_default_executor(pool)
                try:
                    result = await trial(mem, db, sample, width, busy, args.waves)
                finally:
                    draining = time.perf_counter()
                    pool.shutdown(wait=True, cancel_futures=True)
                    # Newer revisions use a distinct bounded recall pool.
                    readers = getattr(mem, "_readers", None)
                    if isinstance(readers, ThreadPoolExecutor):
                        readers.shutdown(wait=True, cancel_futures=True)
                        mem._readers = ThreadPoolExecutor(
                            max_workers=readers._max_workers, thread_name_prefix="kurisu-recall"
                        )
                    # The BGE worker is dedicated to the lifetime of its session.
                    mem._worker.submit(lambda: None).result(timeout=10)
                result["drain_ms"] = round(1000 * (time.perf_counter() - draining), 1)
                print(json.dumps(result), flush=True)
    finally:
        impl.asyncio = original
        mem.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--width", nargs="+", type=int, choices=[1, 10, 50, 100], default=[10, 50, 100])
    parser.add_argument("--waves", type=int, choices=range(1, 21), default=5)
    parser.add_argument("--profile", action="store_true")
    parser.add_argument(
        "--readers", type=int, choices=range(1, 9), help="Override the reader semaphore in this process only"
    )
    with TemporaryDirectory() as tmp:
        asyncio.run(run(Path(tmp), parser.parse_args()))
