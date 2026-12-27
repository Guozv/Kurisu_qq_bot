"""Paired Python/Rust qualification. Use the same BGE model and fixture for both."""

import asyncio
import json
import os
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from packages.core import term_engine
from packages.core.db import Database
from packages.core.group_memory_store import GroupMemoryStore
from packages.core.semantic_memory import SemanticMemory
from scripts.bench_personal_mixed import fixture, quantile, SCOPE


async def run(path):
    db = Database(path / "native.db")
    settings = SimpleNamespace(bot_qq=800, owner_qq=900, group_ids=[101])
    mem = SemanticMemory(GroupMemoryStore(settings, db))
    try:
        assert await mem.warmup()
        data = await fixture(mem, db)
        for size in (500, 28):
            with db.transaction() as c:
                c.execute("DELETE FROM group_long_term_memories WHERE id>?", (size,))
            times = {"python": [], "rust": []}
            for i in range(104):
                query, mid = data[i % size]
                answers = []
                for mode in ("python", "rust") if i % 2 else ("rust", "python"):
                    os.environ["KURISU_TERMS"] = mode
                    hits, diag = [], {}
                    start = time.perf_counter()
                    result = await mem.recall(SCOPE, query, member_ids=(201,), hits=hits, diagnostics=diag)
                    elapsed = time.perf_counter() - start
                    assert term_engine.engine().lower() == mode, "install native wheel before comparing"
                    assert (mid, 1) in hits and diag["used_vectors"]
                    answers.append((result, hits))
                    if i >= 4:
                        times[mode].append(elapsed)
                assert answers[0] == answers[1]
            print(json.dumps(dict(size=size, pairs=100, p95_ms={k: quantile(v) for k, v in times.items()})))
    finally:
        mem.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(run(Path(tmp)))
