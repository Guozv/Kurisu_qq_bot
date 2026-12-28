"""Owner patrol acceptance against the real router, scheduler, SQLite and delivery fences."""

import json
import re
import time
from contextlib import closing
from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from test_admin_management import env as env
from test_agent_engine import agent as agent, q
from packages.core import patrol, patrol_run, patrol_dialogue, patrol_schedule as schedule
from packages.core.agent_metrics import ZONE
from packages.core.personal_delivery import lookup

T0 = datetime(2026, 12, 28, 13, tzinfo=ZONE).timestamp()
SITE = "https://example.org/news"


@pytest.mark.parametrize(
    "text,expected",
    [
        ("每天 9 点和 17 点巡查", ["12-28 17:00", "12-29 09:00"]),
        ("明天下午三点查询", ["12-29 15:00"]),
        ("两小时后检查", ["12-28 15:00"]),
        ("每个工作日晚上十点", ["12-28 22:00", "12-29 22:00"]),
        ("每周二、周四早上八点", ["12-29 08:00", "12-31 08:00"]),
        ("每月31号下午两点", ["12-31 14:00", "01-31 14:00", "03-31 14:00"]),
        ("每隔两小时汇总，持续到今天17:00", ["12-28 13:00", "12-28 15:00", "12-28 17:00"]),
        ("每半小时", ["12-28 13:00", "12-28 13:30"]),
        ("每周五晚上八点持续到下周五", ["01-01 20:00", "01-08 20:00"]),
    ],
)
def test_slots(text, expected):
    slots = schedule.upcoming(schedule.parse(text, T0), T0)
    assert [schedule.stamp(t)[5:] for t in slots][: len(expected)] == expected


def job(agent, title="教学公告", kind="web", mode="watch", target=SITE, rule=None):
    a = agent.store
    spec = dict(
        title=title, mode=mode, sources=[dict(kind=kind, target=target)], schedule=rule or dict(minutes=30)
    )
    text = patrol.save(a, spec, "test-job")
    key = text.split("#")[1][:10]
    assert patrol.save(a, spec, "test-job") == text
    if not rule or not rule.get("once"):
        assert a.claim() is None
        a.control(key, "approve", 1)
    return key


def notices(agent):
    with closing(agent.db.connect()) as c:
        return list(
            c.execute(
                "SELECT o.*,p.brief FROM personal_packages p JOIN outbox o ON o.body=p.token WHERE p.kind='patrol'"
            )
        )


@pytest.mark.parametrize(
    "txt,mode",
    [
        ("每天九点巡查 https://example.org/news ，有新公告才告诉我", "watch"),
        ("每隔两小时汇总 https://example.org/news", "report"),
        ("每半小时监控 https://example.org/a 和 https://example.org/b", "watch"),
        ("帮我盯着学校教务网，有选课通知就告诉我", "watch"),
        ("每周二和周四早上七点提醒我吃早饭", "remind"),
        ("每小时检查一下机器人运行状态，异常时提醒我", "watch"),
        ("明天上午九点查看 https://example.org/news", "report"),
    ],
)
async def test_route(agent, txt, mode):
    result = await agent.execute(q(txt))
    assert result and "任务 #" in result, result
    key = re.search(r"#(\w{10})", result)[1]
    row = agent.store.get(key)
    spec = json.loads(row["spec"])
    assert spec["mode"] == mode
    assert len(spec["sources"]) == (2 if "和 https" in txt else 0 if mode == "remind" else 1)
    assert row["state"] == ("queued" if "明天" in txt else "awaiting")
    assert not agent.router.chat.gpt_llm.complete_message.called
    assert not await agent.execute(q(txt, kind="group"))


async def test_watch_lifecycle(agent, monkeypatch):
    clock = [time.time()]
    agent.store.clock = lambda: clock[0]
    key = job(agent)
    row = dict(key="article", title="通知", text="内容", url=SITE, date="")
    read = AsyncMock(return_value=[row])
    monkeypatch.setattr(patrol_run, "read", read)

    async def tick():
        await agent.run(agent.store.claim())
        clock[0] += 1800

    for _ in range(11):
        await tick()
    assert not notices(agent)
    llm = agent.router.chat.gpt_llm.complete_message
    llm.assert_not_called()
    before = json.loads(agent.store.get(key)["baseline"])["records"]
    read.side_effect = TimeoutError
    for _ in range(4):
        await tick()
    assert len(notices(agent)) == 1
    assert json.loads(agent.store.get(key)["baseline"])["records"] == before
    read.side_effect = None
    row["text"] = "新内容"
    llm.return_value = {"content": '{"answer":"最新公告[1]","matched":true}'}
    await tick()
    await tick()
    llm.assert_awaited_once()
    messages = notices(agent)
    assert len(messages) == 2 and SITE in messages[-1]["brief"]
    with closing(agent.db.connect()) as c:
        assert lookup(c, agent.settings, messages[-1])
        agent.store.control(key, "cancel", 2)
        assert not lookup(c, agent.settings, messages[-1])


async def test_remind_no_llm(agent):
    clock = [T0]
    agent.store.clock = lambda: clock[0]
    receipt = await agent.execute(q("每天 9 点和 17 点提醒我喝水"))
    key = receipt.split("#")[1].split()[0]
    agent.store.control(key, "approve", 1)
    assert not agent.store.claim()
    clock[0] += 4 * 3600
    await agent.run(agent.store.claim())
    assert "喝水" in notices(agent)[0]["brief"]
    assert schedule.stamp(agent.store.get(key)["next_at"]).endswith("09:00")
    agent.router.chat.gpt_llm.complete_message.assert_not_called()


async def test_mix_fail_retry(agent, monkeypatch):
    spec = patrol.validate(
        agent.settings,
        agent.db,
        dict(
            mode="watch",
            title="混合",
            schedule=dict(minutes=10),
            sources=[dict(kind="web", target=SITE), dict(kind="web", target=SITE + "/2")],
        ),
    )

    async def inspect(previous=None):
        return await patrol_run.inspect_sources(
            agent, spec, allowed=lambda: True, ask=AsyncMock(), nonce="id", previous=previous
        )

    row = dict(key="k", title="a", text="x", url=SITE, date="")
    monkeypatch.setattr(patrol_run, "read", AsyncMock(side_effect=[[row], TimeoutError(), [row], [row]]))
    first = await inspect()
    second = await inspect(first["snapshot"])
    assert first["failed"] and list(first["snapshot"]) == ["0"]
    assert len(second["snapshot"]) == 2 and not second["answer"]


async def test_preview_no_commit(agent, monkeypatch):
    spec = patrol.validate(
        agent.settings,
        agent.db,
        dict(mode="watch", title="混合", schedule=dict(minutes=10), sources=[dict(kind="web", target=SITE)]),
    )
    monkeypatch.setattr(
        patrol_run, "read", AsyncMock(return_value=[dict(key="a", title="x", text="y", url=SITE, date="")])
    )
    result = await patrol_run.trial(agent, spec, lambda: True, "aa")
    assert result["sources"][0]["url"] == SITE and not notices(agent)
    assert agent.store.claim() is None


async def test_public_quote_index(agent, monkeypatch):
    query = AsyncMock(
        return_value=dict(
            answer="结论[1]", sources=[dict(title="a", url=SITE), dict(title="b", url=SITE + "/2")]
        )
    )
    monkeypatch.setattr(patrol_dialogue, "query", query)
    send = AsyncMock(return_value={"message_id": 889})
    res = await agent.route(q("帮我查网页，最近有什么新消息"), send)
    assert res.state == "sent"
    assert SITE in res.text
    await agent.execute(q("打开第二个看看", 34))
    assert query.await_args.args[2] == [SITE + "/2"]


@pytest.mark.parametrize(
    "text",
    [
        "我明天九点要去医院复查",
        "明天八点之前交报告",
        "我最近比较关注 Claude",
        "查看监控任务",
        "不要巡查这个网址",
        "假如每小时检查一次会怎样",
        "明天三点提醒我开会",
    ],
)
def test_no_implicit_delegation(text):
    assert not patrol_dialogue.explicit(text)


async def test_expired_schedule_stops_before_access(agent, monkeypatch):
    now = [T0]
    agent.store.clock = lambda: now[0]
    key = job(agent, rule={"until": T0 + 60, "minutes": 10})
    now[0] += 600
    read = AsyncMock()
    monkeypatch.setattr(patrol_run, "read", read)
    await agent.run(agent.store.claim())
    read.assert_not_called()
    assert agent.store.get(key)["state"] == "done" and not notices(agent)


async def test_duplicate_notifications_silent_and_quiet_hours(agent, monkeypatch):
    now = [datetime(2026, 12, 28, 23, 10, tzinfo=ZONE).timestamp()]
    agent.store.clock = lambda: now[0]
    key = job(agent, kind="ddl", target="")
    read = AsyncMock(
        side_effect=[
            [],
            [dict(title="已提醒", text="1", key="1", notified=True)],
            [dict(title="已提醒", text="1", key="1", notified=True), dict(title="新活动", text="2", key="2")],
        ]
    )
    monkeypatch.setattr(patrol_run, "read", read)
    for _ in range(3):
        await agent.run(agent.store.claim())
        now[0] += 1800
    assert len(notices(agent)) == 1
    m = notices(agent)[0]
    assert "已提醒" not in m["brief"] and "新活动" in m["brief"]
    assert schedule.stamp(m["next_attempt"]) == "2026-12-29 08:00"
    agent.store.control(key, "pause", 2)
    with closing(agent.db.connect()) as c:
        assert not lookup(c, agent.settings, m)


def test_only_new_article_appears_in_evidence():
    row = dict(title="新闻", text="不相关\n" * 150 + "旧新闻", url=SITE, key=SITE)
    _, base = patrol_run.compare(None, [row], "web")
    assert "旧新闻" not in json.dumps(base, ensure_ascii=False)
    row["text"] = "旧新闻\n" + "不相关\n" * 150
    assert not patrol_run.compare(base, [row], "web")[0]
    row["text"] += "本科生选课名单调整"
    row["links"] = {SITE + "/1": "本科生选课名单调整"}
    changed = patrol_run.compare(base, [row], "web")[0][0]
    assert "旧新闻" not in changed["text"] and changed["url"] == SITE + "/1"


async def test_prior_web_reference_never_overrides_new_link(agent, monkeypatch):
    query = AsyncMock(return_value=dict(answer="结论[1]", sources=[dict(title="a", url=SITE)]))
    monkeypatch.setattr(patrol_dialogue, "query", query)
    await agent.route(q("帮我查查最近 OpenAI 有什么新功能"), AsyncMock(return_value={"message_id": 777}))
    await agent.execute(q("帮我查看这个网页 https://example.org/b", 34))
    assert query.await_args.args[2] == ["https://example.org/b"]
    assert not patrol_dialogue.FOLLOW.search("第二个文件")


async def test_edit_requires_new_receipt(agent):
    response = await agent.route(
        q("帮我盯着学校教务网，有选课通知就告诉我"), AsyncMock(return_value={"message_id": 8001})
    )
    assert "确认任务" in response.text
    key = response.text.split("#")[1][:10]
    msg = q("把刚才的巡查改成每天两次", 34)
    msg.reply_message_id = 8001
    assert "具体" in await agent.execute(msg)
    msg = q("把刚才的巡查改成每天9点和17点", 35)
    msg.reply_message_id = 8001
    assert "17:00" in await agent.execute(msg)
    assert agent.store.get(key)["state"] == "awaiting"
    with pytest.raises(ValueError):
        agent.store.control(key, "approve", 1)


async def test_grade_not_sent_through_gpt(agent):
    ask = AsyncMock()
    reply, refs = await patrol_run.summarize(
        agent,
        dict(mode="watch", condition=""),
        [({"kind": "site", "target": "grade"}, dict(title="数学分析", text="93", key="x"))],
        ask,
        False,
    )
    assert "数学分析" in reply and "93" not in reply and not refs
    ask.assert_not_called()


@pytest.mark.parametrize("text,slot", [("每周一9点提醒我看书", "09:00"), ("每周二、周四八点汇总", "08:00")])
def test_weekday_adjacent_clock(text, slot):
    assert schedule.parse(text, T0)["times"] == [slot]


async def test_grade_watch_not_regular_report(agent, monkeypatch):
    from packages.core import site_reader

    fake = {"account": "b" * 32, "status": "active", "targets": ["grade"]}
    agent.db.set_state(site_reader.NS, agent.memory.scope, {fake["account"]: fake})
    reply = await agent.execute(q("每半小时看看我的成绩有没有更新"))
    assert "变化巡查" in reply and "确认任务" in reply
    assert not agent.store.claim()
    agent.router.chat.gpt_llm.complete_message.assert_not_called()


async def test_schedule_health_works_while_offline(agent):
    response = await agent.execute(q("每小时检查一下机器人运行状态，异常时提醒我"))
    assert "变化巡查" in response
    key = response.split("#")[1][:10]
    agent.store.control(key, "approve", 1)
    agent.db.set_state("features", "gpt", False)
    await agent.run(agent.store.claim())
    assert json.loads(agent.store.get(key)["baseline"])["records"]
    agent.router.chat.gpt_llm.complete_message.assert_not_called()


async def test_schedule_query_sends_topic_only(agent):
    llm = agent.router.chat.gpt_llm.complete_message
    llm.return_value = {"content": json.dumps({"target": "Qwen", "kind": "papers", "condition": "量化"})}
    result = await agent.execute(q("每隔两小时汇总 arXiv 上的 Qwen 量化论文"))
    key = result.split("#")[1][:10]
    spec = json.loads(agent.store.get(key)["spec"])
    assert spec["sources"] == [{"kind": "papers", "target": "Qwen"}]
    assert spec["mode"] == "report" and spec["schedule"]["minutes"] == 120
    assert not llm.await_args.kwargs["web_search"]
    assert agent.store.claim() is None
