import asyncio
import time

import pytest

from packages.core import solver_budget as budget


async def test_shared_slot_coalesces_and_rejects_overlap(tmp_path):
    start, release = asyncio.Event(), asyncio.Event()
    count = 0

    async def work():
        nonlocal count
        count += 1
        start.set()
        await release.wait()
        return "ok"

    first = asyncio.create_task(budget.limited(tmp_path, "one", 30, 0, work))
    await start.wait()
    second = asyncio.create_task(budget.limited(tmp_path, "one", 30, 0, work))
    with pytest.raises(budget.Busy):
        await budget.limited(tmp_path, "other", 30, 0, work)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    with pytest.raises(budget.Busy), budget.locked(tmp_path):
        pass
    release.set()
    assert await second == "ok" and count == 1


def test_housekeeping_only_reaps_idle_owned_session(tmp_path):
    destroyed = []
    sessions = lambda: ["unrelated", budget.WARM_SESSION]  # noqa: E731
    now = time.time()
    with budget.locked(tmp_path) as (path, _):
        budget.record(path, now - 1, now - 1)
        budget.reap(tmp_path, sessions, destroyed.append)
        assert not destroyed
    budget.reap(tmp_path, sessions, destroyed.append)
    assert destroyed == [budget.WARM_SESSION]
    with budget.locked(tmp_path) as (path, _):
        budget.record(path, now + 60, now - 1)
    budget.reap(tmp_path, sessions, destroyed.append)
    assert len(destroyed) == 1
