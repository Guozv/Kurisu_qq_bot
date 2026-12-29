"""Owner-only goal notifications with synthetic QQ receipts, no live transport."""

from __future__ import annotations

import json
import time
from datetime import datetime

import pytest

from packages.core import agent_store, goal_delivery, goal_events, goal_store, goal_tools, personal_delivery
from packages.core.agent_metrics import ZONE
from packages.core.notifications import Dispatcher
from packages.core.private_hybrid import private_scope
from services.ddl_reminder import ReminderService
from test_goal_tools import SITE, DDL
from test_personal_delivery import env as env, rows


def timestamp(hour, minute=0, day=1):
    return datetime(2030, 1, day, hour, minute, tzinfo=ZONE).timestamp()


@pytest.fixture
def plan(env, monkeypatch):
    env.settings = env.s
    env.now = timestamp(10)
    monkeypatch.setattr(time, "time", lambda: env.now)
    env.db.execute_script(
        agent_store.SCHEMA + goal_store.SCHEMA + goal_tools.SCHEMA + goal_events.SCHEMA + goal_delivery.SCHEMA
    )
    from packages.core import site_reader

    env.db.set_state(
        site_reader.NS,
        private_scope(env.s),
        {SITE["account"]: dict(targets=["notice"], status="active", credential="test")},
    )
    ReminderService(env.s, env.db)
    sources = goal_tools.validate(env.s, env.db, [SITE, DDL], env.now)
    spec = dict(sources=sources, objective="关注选课", links=[])
    with env.db.transaction() as c:
        c.execute(
            """INSERT INTO agent_jobs(id,bot,owner,kind,title,spec,project_id,memory_epoch,state,created,updated,next_at)
            VALUES('g1',800,900,'goal','目标','{}',0,0,'goal',?,?,0)""",
            (env.now, env.now),
        )
        c.execute(
            """INSERT INTO agent_goals(id,bot,owner,state,spec,starts,ends,updated,next_at)
            VALUES('g1',800,900,'queued',?,?,?,1,1)""",
            (json.dumps(spec), env.now - 1, timestamp(12, day=7)),
        )
        env.goal = goal_store.decode(c.execute("SELECT * FROM agent_goals").fetchone())
    return env


def publish(plan, text="选课截止时间为1月4日17:00。"):
    item = dict(
        source=0,
        kind="site",
        title="选课通知",
        key="notice",
        text=text,
        at=plan.now,
        url="https://hubs.hust.edu.cn/",
    )
    with plan.db.transaction() as c:
        (notice,) = goal_events.process(c, plan.s, plan.goal, [item], plan.now)
        goal_delivery.enqueue(c, plan, plan.goal, [notice], plan.now)
        goal_delivery.enqueue(c, plan, plan.goal, [notice], plan.now)
    return notice


async def test_receipt_and_quote_intent_are_version_bound(plan):
    env = plan
    note = publish(env)
    (row,) = rows(env)
    assert row["target_kind"] == "private" and row["target_id"] == env.s.owner_qq
    assert "截止" not in row["body"]
    with env.db.transaction() as c:
        assert not goal_delivery.quoted(c, env.s, "89")
        assert "引用" in personal_delivery.lookup(c, env.s, row)["brief"]
    await env.dispatcher.tick()
    env.qq.send.assert_awaited_once()
    assert rows(env)[0]["status"] == "sent"
    with env.db.transaction() as c:
        assert goal_delivery.quoted(c, env.s, "89") == ("g1", 1, note["draft"])
        assert not goal_delivery.quoted(c, env.s, 88)
        assert not goal_delivery.quoted(c, env.s.model_copy(update={"owner_qq": 777}), 89)
        assert not personal_delivery.lookup(c, env.s, row)
    publish(env, "选课截止时间延至1月5日17:00。")
    with env.db.transaction() as c:
        assert not goal_delivery.quoted(c, env.s, 89)
        assert not c.execute("SELECT 1 FROM ddl_reminders").fetchone()


async def test_missing_receipt_no_retry_on_restart(plan):
    env = plan
    publish(env)
    env.qq.send.return_value = {}
    await env.dispatcher.tick()
    assert rows(env)[0]["status"] == "uncertain"
    await Dispatcher(env.s, env.db, env.qq).tick()
    env.qq.send.assert_awaited_once()
    with env.db.transaction() as c:
        assert not goal_delivery.quoted(c, env.s, 89)
        assert not c.execute("SELECT 1 FROM personal_receipts").fetchone()


@pytest.mark.parametrize(
    "change", ["epoch=epoch+1", "version=version+1", "state='paused'", "state='cancelled'", "ends=100"]
)
async def test_no_old_scope_delivery(plan, change):
    env = plan
    publish(env)
    with env.db.transaction() as c:
        c.execute(f"UPDATE agent_goals SET {change}")
    await env.dispatcher.tick()
    env.qq.send.assert_not_awaited()
    assert rows(env)[0]["status"] == "cancelled"


async def test_revoked_source_blocks_even_after_reenabled(plan):
    env = plan
    publish(env)
    env.db.set_state("features", "ddl", False)
    env.db.set_state("features", "ddl", True)
    await env.dispatcher.tick()
    env.qq.send.assert_not_awaited()
    assert rows(env)[0]["status"] == "cancelled"


@pytest.mark.parametrize("entry", ["night", "before", "claimed"])
async def test_quiet_window_defers_retries_including_claimed(plan, entry):
    env = plan
    env.now = timestamp(23) if entry == "night" else timestamp(22, 59)
    publish(env)
    if entry == "claimed":

        async def delay():
            env.now = timestamp(23)

        env.dispatcher._reserve_send = delay
    else:
        env.now = timestamp(23, 10)
    await env.dispatcher.tick()
    env.qq.send.assert_not_awaited()
    (row,) = rows(env)
    assert row["status"] == "pending" and row["next_attempt"] == timestamp(8, day=2)
    assert row["attempts"] == 0
    env.now = timestamp(8, day=2)
    await Dispatcher(env.s, env.db, env.qq).tick()
    env.qq.send.assert_awaited_once()


async def test_urgent_only_inside_last_hour_and_with_proof(plan):
    env = plan
    env.now = timestamp(23)
    publish(env, "选课截止时间为1月2日00:00。")
    await env.dispatcher.tick()
    env.qq.send.assert_not_awaited()
    assert rows(env)[0]["next_attempt"] == env.now + 1
    env.now += 1
    await env.dispatcher.tick()
    env.qq.send.assert_awaited_once()
    assert "截止" in env.qq.send.await_args.args[-1]


async def test_unverified_and_fault_never_break_quiet_hours(plan):
    env = plan
    env.now = timestamp(23, 15)
    publish(env, "选课暂定1月2日00:00截止。")
    fault = dict(event="fault", version=1, text="登录异常，隐私资料", draft="", due=env.now + 10)
    with env.db.transaction() as c:
        goal_delivery.enqueue(c, env, env.goal, [fault, fault], env.now)
        assert "隐私资料" not in str([r[0] for r in c.execute("SELECT brief FROM personal_packages")])
    await env.dispatcher.tick()
    env.qq.send.assert_not_awaited()
    notices = rows(env)
    assert len(notices) == 2 and all(r["next_attempt"] == timestamp(8, day=2) for r in notices)
