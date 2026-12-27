"""Local owner continuity, cadence, permission and consent regressions."""

import re
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.core.agent_metrics import ZONE
from packages.core.agent_schedule import cadence, next_time
from packages.core.agent_store import definition
from packages.core.agent_dialogue import private_search
from packages.core.personal_tools import proposal, PersonalTools
from packages.core.reasoning_turn import track
from packages.core.chat import ConversationScope
from packages.core.reasoning_policy import enable_tiering
from test_admin_management import env as env
from test_agent_engine import agent as agent, q


@pytest.mark.parametrize(
    "text,when,days,minutes",
    [
        ("每天早上八点", "08:00", [], 0),
        ("每周一下午三点半", "15:30", [0], 0),
        ("每周一、周三 14:05", "14:05", [0, 2], 0),
        ("每周日", "08:00", [6], 0),
        ("工作日晚上十点十五分", "22:15", [0, 1, 2, 3, 4], 0),
        ("每隔三十分钟", "", [], 30),
        ("每两小时", "", [], 120),
        ("每小时", "", [], 60),
        ("每半小时", "", [], 30),
    ],
)
def test_schedule(text, when, days, minutes):
    assert cadence(text) == dict(daily=when, weekdays=days, minutes=minutes)


def test_weekly_after_weekend():
    now = datetime(2026, 12, 25, 8, 0, tzinfo=ZONE).timestamp()
    assert next_time(cadence("每个工作日上午八点"), now) == datetime(2026, 12, 28, 8, tzinfo=ZONE).timestamp()


def test_task_parser(agent):
    assert proposal("帮我深入调研如何部署 Qwen")["query"] == "如何部署 Qwen"
    assert proposal("监控 https://github.com/octocat/hello-world，有更新提醒我")["kind"] == "github"
    assert not proposal("每天早上八点提醒我喝水")
    assert not proposal("每天上班好累")
    assert not proposal("工作日真难熬")
    assert not proposal("帮我研究一下你上次说的方案")
    assert cadence("每周一至周五上午九点")["weekdays"] == list(range(5))
    with pytest.raises(ValueError):
        cadence("每周一次")
    with pytest.raises(ValueError):
        cadence("每天八点和十二点")
    assert not proposal("不要监控这个仓库")
    assert not proposal("如果每天监控会怎么样")
    with pytest.raises(ValueError):
        definition(
            agent.settings, dict(kind="watch", query="公开测试", title="检查", daily="09:00", weekdays=[True])
        )


@pytest.mark.parametrize("verb", ["暂停", "取消", "恢复", "查看", "调整"])
@pytest.mark.parametrize("context", ["刚才的", "上个", "之前的", "这个"])
async def test_references_use_confirmed_receipt_and_not_similar_task(agent, verb, context):
    s = agent.store
    for title in ("alpha", "beta"):
        s.create(dict(title=title, kind="watch", query=title), epoch=0, mid="mock" + title)
    send = AsyncMock(return_value={"message_id": 999})
    result = await agent.route(q("每天早上八点监控 https://github.com/owner/project"), send)
    task = re.search("#([a-f0-9]{10})", result.text)[1]
    req = q("确认", 34)
    req.reply_message_id = 999
    assert "已排队" in await agent.execute(req)
    if verb == "恢复":
        s.control(task, "pause", 2)
    job = s.get(task)
    agent.dialogue.confirm(q("OK", 77), SimpleNamespace(receipts=["56"], text="test"))
    req = q("查看任务 " + task, 51)
    assert task in await agent.execute(req)
    req = q("确认", 53)
    req.reply_message_id = 999
    assert "版本" in await agent.execute(req)
    with agent.db.transaction() as c:
        from packages.core.profile_memory import packed

        c.execute(
            "UPDATE state SET value=? WHERE namespace='agent_working_turns' AND key=?",
            (
                packed([dict(task=task, version=job["version"], mids=["101"], at=job["updated"])]),
                agent.memory.scope,
            ),
        )
    if verb == "查看":
        assert task in await agent.execute(q("查看" + context + "任务进度", 54))
    elif verb == "调整":
        answer = await agent.execute(q("把" + context + "任务改成每周五晚上八点", 55))
        assert "每周五 20:00" in answer and s.get(task)["state"] == "awaiting"
    else:
        await agent.execute(q(verb + context + "任务", 54))
        assert s.get(task)["state"] == {"取消": "cancelled", "暂停": "paused", "恢复": "queued"}[verb]


async def test_approval_requires_exact_quoted_receipt(agent):
    send = AsyncMock(return_value={"message_id": 510})
    receipt = await agent.route(q("监控 https://github.com/org/project，有更新提醒我"), send)
    key = re.search("#([a-f0-9]{10})", receipt.text)[1]
    assert await agent.execute(q("确认", 50)) is None
    bad = q("确认", 51)
    bad.reply_message_id = 101
    assert "引用" in await agent.execute(bad)
    assert agent.store.get(key)["state"] == "awaiting"
    valid = q("确认", 52)
    valid.reply_message_id = 510
    assert "已排队" in await agent.execute(valid)
    assert "已排队" in await agent.execute(valid)
    assert agent.store.get(key)["version"] == 2


async def test_working_answer_fenced_and_cleared(agent):
    req = q("帮我选两套方案")
    req.personal = await agent.memory.prepare(req)
    req.personal["text"] = "背景"
    agent.dialogue.confirm(req, SimpleNamespace(receipts=["566"], text="第一套是 A，第二套是 B"))
    later = q("第二套呢", 57)
    await agent.handle(later)
    assert "第二套是 B" in later.personal["text"]
    await agent.router.chat.clear(ConversationScope(800, "private", 900))
    later = q("第二套呢", 58)
    await agent.handle(later)
    assert "第二套是 B" not in later.personal["text"]


async def test_public_lookup_never_sees_private_context(agent):
    agent.settings.websearch_auto = True
    agent.db.set_state("features", "websearch", True)
    req = q("帮我查一下 Qwen 最新版本")
    req.personal = await agent.memory.prepare(req)
    req.personal["text"] = "private sentinel"
    tool = PersonalTools(agent, req, lambda: True)
    llm = SimpleNamespace(
        complete_message=AsyncMock(return_value=dict(content="release notes", web_search_used=True))
    )
    assert "release notes" in await tool.public_context(llm)
    assert "sentinel" not in str(llm.complete_message.await_args)
    for query in (
        "不要联网查一下 Qwen",
        "帮我查一下我的项目",
        "查一下 13800000000",
        "查一下邮箱",
        "查一下最新版本",
        "今天我生病了，心情不好",
        "现在我在武汉读书，刚拿到offer",
        "我不想现在变动设置",
    ):
        assert not private_search(query, agent.settings)


def test_task_and_depth_are_independent(agent):
    enable_tiering(agent.settings, agent.db)
    with track(agent.settings, agent.db, ConversationScope(800, "private", 900)) as t:
        t.choose(
            agent.settings,
            agent.db,
            "请优化代码的内存占用",
            images=False,
            previous=False,
            replying_to_bot=False,
            reminder=False,
        )
        assert (t.intent, t.effort) == ("operation", "max")


async def test_quote_bound_report_continuation_and_weekly_watch(agent):
    store = agent.store
    store.create(dict(kind="research", query="Qwen", title="量化方案"), mid="a", epoch=0)
    job = store.claim()
    store.finish(job, dict(body="第一套 A。第二套 B。", summary="两套方案", sources=[]))
    send = AsyncMock(return_value={"message_id": 88})
    result = await agent.route(q("查看最近一次研究报告", 88), send)
    assert "第二套" in result.text
    answer = await agent.execute(q("那就跟踪第二套方案，每周一告诉我", 89))
    assert "每周一 08:00" in answer and "确认任务" in answer
    req = q("继续研究", 90)
    req.reply_message_id = 88
    assert "后台队列" in await agent.execute(req)
    assert json.loads(store.claim()["spec"])["parent_report"]
    assert await agent.execute(q("帮我分析一下刚才的邮件", 91)) is None


def test_internal_report_id_is_not_a_verification_code(agent):
    spec = dict(kind="watch", title="更新", query="公开模型", parent_report="aa123456bbacddeeff00")
    assert definition(agent.settings, spec)["parent_report"] == spec["parent_report"]
    with pytest.raises(ValueError):
        definition(agent.settings, {**spec, "parent_report": "123456"})
    with pytest.raises(ValueError):
        agent.store.create(spec, epoch=0, mid="unowned-report")
