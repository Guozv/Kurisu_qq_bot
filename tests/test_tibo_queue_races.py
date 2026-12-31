"""Queue recovery with SQLite, both model stages stubbed and no external I/O."""

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.tibo import TiboService, delivery_allowed
from packages.core.tibo_editor import Deferred
from packages.core.tibo_feed import TiboPost, Timeline

START = datetime(2030, 1, 2, 15, 50, tzinfo=timezone.utc).timestamp()  # 23:50 Beijing


def post(offset):
    stamp = START + offset
    return TiboPost(str((int(stamp * 1000) - 1288834974657) << 22), "Reset landed.", stamp)


async def screen(messages, **kwargs):
    targets = json.loads(messages[-1]["content"])["targets"]
    return json.dumps(
        {"items": [dict(id=t["id"], verdict="review", urgent=True, reason="额度更新") for t in targets]}
    )


async def edit(messages, **kwargs):
    data = json.loads(messages[-1]["content"])
    event = dict(
        headline="使用额度已重置",
        phase="completed",
        event_type="usage_reset",
        evidence=[dict(source="target", quote="Reset landed.")],
    )
    return json.dumps(dict(id=data["id"], notify=True, events=[event]))


def service(env):
    return TiboService(
        env.settings, env.db, source=env.source, clock=lambda: env.now, llm_getter=env.ds, gpt_getter=env.gpt
    )


def outbox(env):
    with env.db.connect() as conn:
        return [
            dict(row)
            for row in conn.execute("SELECT * FROM outbox WHERE dedupe_key LIKE 'tibo:%' ORDER BY id")
        ]


@pytest.fixture
async def monitor(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900, allowed_groups="101,102")
    env = SimpleNamespace(
        settings=settings,
        db=Database(settings.database_path),
        now=START,
        source=SimpleNamespace(fetch=AsyncMock(return_value=Timeline((post(-5),), "mock"))),
        ds=SimpleNamespace(complete=AsyncMock(side_effect=screen)),
        gpt=SimpleNamespace(complete=AsyncMock(side_effect=edit)),
    )
    env.svc = service(env)
    env.svc.subscribe([101, 102])
    assert await env.svc.tick() == "ok"
    assert not outbox(env)
    env.ds.complete.assert_not_awaited()
    env.gpt.complete.assert_not_awaited()
    env.now += 60
    env.source.fetch.return_value = Timeline((post(1),), "mock")
    return env


async def test_v1_interrupted_post_recovers_but_never_replays_baseline_or_decided_rows(monitor):
    env = monitor
    with env.db.transaction() as conn:
        conn.execute("DROP TABLE tibo_reviews")
        for offset, decision in [(1, ""), (2, '{"notify":false}'), (3, '{"notify":true,"summary":"旧公告"}')]:
            item = post(offset)
            conn.execute(
                "INSERT INTO tibo_posts(post_id,published_at,text,observed_at,decision) VALUES(?,?,?,?,?)",
                (item.id, item.published_at, item.text, env.now, decision),
            )
    env.source.fetch.return_value = Timeline((post(-5), post(1), post(2), post(3)), "mock")
    await service(env).tick(force=True)
    assert [row["dedupe_key"] for row in outbox(env)] == [
        f"tibo:{post(1).id}:group:{gid}" for gid in (101, 102)
    ]
    assert env.gpt.complete.await_count == 1


async def test_failed_backfill_does_not_swallow_pending_automatic_delivery(monitor):
    env = monitor
    env.svc.editor.review = AsyncMock(side_effect=Deferred("临时超时"))
    assert (await env.svc.backfill_today(groups=[101]))["state"] == "model_error"
    assert not outbox(env)
    await service(env).tick(force=True)
    assert [row["target_id"] for row in outbox(env)] == [101, 102]


async def test_single_group_backfill_leaves_normal_delivery_for_other_eligible_subscriber(monitor):
    env = monitor
    result = await env.svc.backfill_today(groups=[101])
    assert result["queued"] == 1 and [row["target_id"] for row in outbox(env)] == [101]
    await service(env).tick(force=True)
    await service(env).tick(force=True)
    rows = outbox(env)
    assert [row["target_id"] for row in rows] == [101, 102]
    assert all(delivery_allowed(env.settings, env.db, row) for row in rows)
    assert env.gpt.complete.await_count == 1


@pytest.mark.parametrize("change", ["midnight", "resubscribe"])
async def test_waiting_backfill_does_not_gain_a_new_day_or_a_new_subscription(monitor, change):
    env = monitor
    async with env.svc.lock:
        task = asyncio.create_task(env.svc.backfill_today(groups=[101]))
        await asyncio.sleep(0)
        if change == "midnight":
            env.now = START + 700
            env.source.fetch.return_value = Timeline((post(650),), "mock")
        else:
            env.svc.unsubscribe_group(101)
            env.now += 1
            env.svc.subscribe([101])
    await task
    assert not outbox(env)


async def test_backfill_deduplicates_identical_events_across_batches(monitor):
    env = monitor
    env.source.fetch.return_value = Timeline(tuple(post(i) for i in range(1, 10)), "mock")
    result = await env.svc.backfill_today(groups=[101])
    assert result["queued"] == 1
    assert [r["dedupe_key"] for r in outbox(env)] == [f"tibo:{post(1).id}:group:101"]


async def test_rejected_and_uncertain_receipts_never_replay_after_restart(monitor):
    env = monitor
    assert await env.svc.tick(force=True) == "queued"
    with env.db.transaction() as conn:
        conn.execute(
            "UPDATE outbox SET status='failed',attempts=3,last_error='onebot_rejected' WHERE target_id=101"
        )
        conn.execute(
            "UPDATE outbox SET status='uncertain',attempts=1,last_error='send_result_unknown' WHERE target_id=102"
        )
    before = outbox(env)
    assert [row["status"] for row in before] == ["failed", "uncertain"]
    restarted = service(env)
    await restarted.tick(force=True)
    assert (await restarted.backfill_today())["queued"] == 0
    assert outbox(env) == before
    assert env.gpt.complete.await_count == 1


@pytest.mark.parametrize("operation", ["tick", "backfill"])
async def test_cancellation_during_edit_preserves_normal_subscriptions(monitor, operation):
    env = monitor
    started = asyncio.Event()

    async def suspended(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    env.gpt.complete.side_effect = suspended
    task = asyncio.create_task(
        env.svc.tick(force=True) if operation == "tick" else env.svc.backfill_today(groups=[101])
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not outbox(env)
    env.gpt.complete.side_effect = edit
    if operation == "tick":
        # A stored automatic review must survive even if it falls out of the feed.
        env.source.fetch.return_value = Timeline((post(-5),), "mock")
    await service(env).tick(force=True)
    assert [row["target_id"] for row in outbox(env)] == [101, 102]
