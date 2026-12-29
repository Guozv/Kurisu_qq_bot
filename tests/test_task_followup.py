"""Owner task list, multi-topic reconciliation and receipt-bound approvals. No external I/O."""

import json
from contextlib import closing
from unittest.mock import AsyncMock

import pytest

from packages.core import goal_dialogue, goal_intent, task_inventory, transfer_watch
from test_admin_management import env as env
from test_agent_engine import agent as agent, q

QUERY = "检查一下我现在有哪些长期任务"
FILL = "把这两个补上"
STATE = "比赛和强基转段都在追踪吗"
OLD_REPLY = "① 华科强基转段政策追踪。② 有现金奖金的算法比赛追踪。未收到回执，无法确认启动。"


def existing(a):
    g = a.goals.create(
        dict(goal_intent.contest_params(), normal_minutes=360, fast_minutes=360), "owner-prior"
    )
    return a.goals.control(g["id"], 1, "approve")


def seed(a):
    messages = [
        dict(role="user", message_id=1, content=FILL, ddl_source_text=FILL),
        dict(role="assistant", message_id=51, message_ids=[51], content=OLD_REPLY),
    ]
    with a.db.transaction() as c:
        c.execute(
            "INSERT INTO conversations(scope,messages,updated_at) VALUES(?,?,?)",
            (a.memory.scope, json.dumps(messages), a.store.clock()),
        )
        c.execute(
            """INSERT INTO chat_deliveries(id,scope,sender,incoming,created_at,state,body_total,receipts)
          VALUES('prior',?,900,'1',?,'sent',1,'[51]')""",
            (a.memory.scope, a.store.clock()),
        )


async def say(a, msg, mid, reply=None, receipt=None):
    request = q(msg, mid)
    request.reply_message_id = reply
    result = await a.route(request, AsyncMock(return_value={"message_id": receipt or mid + 1000}))
    return result.text


@pytest.mark.parametrize("model", ["gpt", "deepseek"])
async def test_previous_real_wording_and_repeated_refresh_only_creates_one_awaiting_job(agent, model):
    a = agent
    a.router.chat.backends.set_default(model)
    seed(a)
    g = existing(a)
    response = await say(a, FILL, 11)
    assert all(t in response for t in (g["id"], "待确认", "09:00", "2028-10-31", "现金奖金", "引用", "强基"))
    assert all(t in response for t in transfer_watch.COLUMNS)
    assert not a.store.claim()
    repeat = await say(a, FILL, 12)
    assert g["id"] in repeat
    tasks = task_inventory.items(a, recurring=True)
    assert len(tasks) == 2
    draft = next(t for t in tasks if t["kind"] == "patrol")
    assert draft["state"] == "awaiting" and draft["id"] in response and draft["id"] in repeat
    inventory = await say(a, QUERY, 13)
    assert draft["id"] in inventory and g["id"] in inventory and "待确认" in inventory
    result = await say(a, "确认", 14, 1011)
    assert draft["id"] in result and "09:00" in result
    assert a.store.get(draft["id"])["state"] == "queued"
    assert "未重复启动" in await say(a, "确认", 15, 1011)
    assert a.goals.detail(g["id"])["spec"] == g["spec"] and a.goals.detail(g["id"])["version"] == 1
    a.router.chat.gpt_llm.complete_message.assert_not_awaited()


async def test_status_and_named_requests_are_distinct_from_activation(agent):
    a = agent
    g = existing(a)
    result = await say(a, STATE, 20)
    assert g["id"] in result and "强基转段" in result and "未找到" in result
    assert len(task_inventory.items(a)) == 1
    response = await say(a, "把这两项都补上", 21)
    assert g["id"] in response and "待确认" in response
    with closing(a.db.connect()) as c:
        row = c.execute("select * from agent_jobs where kind='patrol'").fetchone()
    assert row["state"] == "awaiting"
    answer = await say(a, f"确认任务 {row['id']} 1", 22)
    assert row["id"] in answer and a.store.get(row["id"])["state"] == "queued"
    assert not a.store.claim()
    assert len(task_inventory.items(a)) == 2


async def test_two_new_subjects_require_independent_approval(agent):
    a = agent
    response = await say(a, "把强基转段和有奖金的比赛追踪都补上", 31)
    assert "分别" in response and "确认任务" in response and "确认目标" in response
    assert "唯一" in await say(a, "确认", 32, 1031)
    assert len(task_inventory.items(a)) == 2
    assert {r["state"] for r in task_inventory.items(a)} == {"awaiting"}
    assert not a.goals.claim() and not a.store.claim()


@pytest.mark.parametrize(
    "breakage", ["missing", "newer", "unknown", "reset", "mismatch", "expired", "other-owner", "fake-quote"]
)
async def test_no_guessed_pair(agent, breakage):
    a = agent
    if breakage != "missing":
        seed(a)
    with a.db.transaction() as c:
        if breakage == "newer":
            c.execute(
                """INSERT INTO chat_deliveries(id,scope,sender,incoming,created_at,state,body_total,receipts)
                VALUES('other',?,900,'2',?,'sent',1,'[52]')""",
                (a.memory.scope, a.store.clock()),
            )
        if breakage == "unknown":
            c.execute("UPDATE chat_deliveries SET state='uncertain'")
        if breakage == "reset":
            c.execute("DELETE FROM conversations")
        if breakage == "mismatch":
            c.execute("UPDATE chat_deliveries SET receipts='[52]'")
        if breakage == "expired":
            c.execute("UPDATE chat_deliveries SET created_at=created_at-86401")
        if breakage == "other-owner":
            c.execute("UPDATE chat_deliveries SET sender=901")
    req = q(FILL, 3)
    if breakage == "fake-quote":
        req.reply_message_id = 92
        req.quoted_text = OLD_REPLY
    reply = await goal_dialogue.handle(a, req)
    assert "引用" in reply and not task_inventory.items(a)
    a.router.chat.gpt_llm.complete_message.assert_not_awaited()


@pytest.mark.parametrize("message", ["我是要你帮我盯一下转段事宜", "帮我补上强基转段追踪", "补上强基转段"])
async def test_transfer_named_intent(agent, message):
    result = await say(agent, message, 99)
    assert "待确认" in result and "09:00" in result
    assert not agent.store.claim()


@pytest.mark.parametrize(
    "message",
    [
        "先别补上这两个",
        "帮我解释转段政策",
        "转段申请材料怎么补上",
        "把这两个补上并发到群里",
        "把这两个补上，顺便查 Gmail",
        "看看有奖金的比赛",
        "比赛什么时候报名",
    ],
)
async def test_unrelated_or_mixed_requests_cannot_grant(agent, message):
    seed(agent)
    await goal_dialogue.handle(agent, q(message))
    assert not task_inventory.items(agent)


async def test_non_owner_or_group(agent):
    for request in (q(QUERY, 33, user=902), q(FILL, 34, kind="group")):
        assert await goal_dialogue.handle(agent, request) is None
    assert not task_inventory.items(agent)


@pytest.mark.parametrize(
    "message",
    [
        "帮我追踪清华大学强基转段",
        "我不想追踪强基转段",
        "帮我把转段政策里的条款补上",
        "请勿联网，帮我追踪华科强基转段",
        "请补上强基转段每6小时",
        "强基转段每日8点巡查",
    ],
)
async def test_refuse_unrequested_substitution(agent, message):
    await goal_dialogue.handle(agent, q(message))
    assert not task_inventory.items(agent)


async def test_exact_user_schedule(agent):
    result = await say(
        agent, "帮我补上强基转段，北京时间每天9点，持续到2028年转段季结束，只私聊新增或变化", 42
    )
    assert "09:00" in result and "2028-10-31" in result and "待确认" in result
    assert not agent.store.claim()


async def test_colliding_receipt_cannot_start_different_goal(agent):
    g = existing(agent)
    await say(agent, "补上强基转段", 67)
    with agent.db.transaction() as c:
        c.execute(
            "INSERT INTO agent_goal_replies VALUES(?,?,?,?,?,?)",
            (800, 900, "1067", g["id"], 1, agent.store.clock() + 300),
        )
    assert "不唯一" in await say(agent, "确认", 68, 1067)
    assert not agent.store.claim()
