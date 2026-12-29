"""Route owner follow-ups, then verify a complete recurring search against controlled sources."""

import json
from unittest.mock import AsyncMock

import pytest

from packages.core import (
    goal_delivery,
    goal_dialogue,
    goal_intent,
    goal_reasoning,
    gpt_recovery,
    patrol_public,
)
from packages.core.link_reader import LinkReadUnavailable
from packages.core.private_hybrid import private_scope
from test_admin_management import env as env
from test_agent_engine import agent as agent, q
from test_goal_contests import TEXT as CONTEST_RULES
from test_goal_runner import owner as owner, rows

QUESTION = "最近有啥有奖金的比赛可以打"
FOLLOWUP = "如果有新的类似比赛也发给我"
QUOTE = "我让你追踪这个你听不懂吗"
ANSWER = "有算法竞赛、AI 挑战赛和运筹优化比赛，有现金奖金。"
NOTE = "好，以后你发「查比赛」就帮你筛一轮新赛事。" + ANSWER


def add_history(app, question=FOLLOWUP, answer=NOTE):
    key = private_scope(app.settings)
    with app.db.transaction() as c:
        msgs = [
            dict(role="user", message_id=110, content=question, ddl_source_text=question),
            dict(role="assistant", message_ids=[501, 502], message_id=501, content=answer),
        ]
        c.execute(
            "INSERT OR REPLACE INTO conversations(scope,messages,updated_at) VALUES(?,?,?)",
            (key, json.dumps(msgs), app.goals.clock()),
        )
        c.execute(
            """INSERT INTO chat_deliveries(id,scope,sender,incoming,created_at,state,body_total,receipts)
                VALUES('delivered',?,?,110,?,'sent',2,'[501,502]')""",
            (key, app.settings.owner_qq, app.goals.clock()),
        )


@pytest.mark.parametrize("explicit", [False, True])
async def test_followup_goes_to_plan_not_generic_model(owner, explicit):
    add_history(owner, FOLLOWUP if explicit else QUESTION, NOTE if explicit else ANSWER)
    ask = q(QUOTE if explicit else FOLLOWUP)
    if explicit:
        ask.reply_message_id = 502
        ask.quoted_text = "请查看我的 Gmail 和个人课表。https://example.org/private"
    result = await owner.route(ask, AsyncMock(return_value={"message_id": 3001}))
    assert all(
        x in result.text
        for x in ("长期目标 #", "待确认", "现金奖金", "国内本科生", "个人线上参赛", "360 分钟")
    )
    assert "Gmail" not in result.text and "example.org" not in result.text
    (goal,) = owner.goals.overview()["goals"]
    assert goal["state"] == "awaiting" and goal["spec"]["ends"] - goal["spec"]["starts"] == 30 * 86400
    assert [s["kind"] for s in goal["spec"]["sources"]] == ["search"] * 3
    assert not owner.goals.claim()
    owner.router.chat.gpt_llm.complete_message.assert_not_awaited()
    approve = q("确认", mid=112)
    approve.reply_message_id = 3001
    receipt = await owner.route(approve, AsyncMock(return_value={"message_id": 3002}))
    assert "已排队" in receipt.text
    again = q("请追踪这个", mid=114)
    again.reply_message_id = 501
    assert goal["id"] in await goal_dialogue.handle(owner, again)
    assert len(owner.goals.overview()["goals"]) == 1


@pytest.mark.parametrize(
    "mode", ["stale", "wrong_mid", "mismatch", "reset", "incomplete", "new_topic", "unauthorized"]
)
async def test_unsafe_or_unclear_context_never_schedules(owner, mode):
    add_history(owner)
    ask = q(QUOTE)
    ask.reply_message_id = 501
    ask.quoted_text = NOTE + " 还要访问邮箱"
    with owner.db.transaction() as c:
        if mode == "stale":
            owner.now += 86401
        if mode == "wrong_mid":
            ask.reply_message_id = 503
        if mode == "mismatch":
            c.execute("UPDATE chat_deliveries SET receipts='[111,222]'")
        if mode == "reset":
            c.execute("DELETE FROM conversations")
        if mode == "incomplete":
            c.execute("UPDATE chat_deliveries SET state='uncertain'")
        if mode == "unauthorized":
            c.execute("UPDATE chat_deliveries SET sender=12345")
        if mode == "new_topic":
            ask = q(FOLLOWUP)
            c.execute(
                "INSERT INTO chat_deliveries(id,scope,sender,incoming,created_at,state,body_total) SELECT 'other',scope,sender,111,created_at+1,'sent',1 FROM chat_deliveries"
            )
    msg = await goal_dialogue.handle(owner, ask)
    assert msg and ("请" in msg or "哪" in msg) and not owner.goals.overview()["goals"]


@pytest.mark.parametrize(
    "message",
    [
        "不要再追踪这个",
        "我想知道如何追踪这个",
        "如果我想追踪类似比赛呢",
        "有人叫你追踪这个",
        "有比赛帮我自动报名",
        "以后有新比赛发到群里",
        "有新比赛自动报名后通知我",
        "比赛怎么追踪？",
        "查比赛",
        "最近有啥有奖金的比赛可以打",
    ],
)
async def test_quiet_on_descriptions_or_unsafe_intent(owner, message):
    add_history(owner)
    await goal_dialogue.handle(owner, q(message))
    assert not owner.goals.overview()["goals"]


async def test_capability_and_disabled(owner):
    ans = await goal_dialogue.handle(owner, q("你有没有定时追踪和主动推送接口？"))
    assert "可以持续追踪" in ans and not owner.goals.overview()["goals"]
    owner.db.set_state("features", "chat", False)
    assert "关闭" in await goal_dialogue.handle(owner, q("帮我持续追踪有奖金的AI比赛"))
    assert not owner.goals.overview()["goals"]


async def test_initial_results_silent_and_only_qualified_new_contests_alert(owner, monkeypatch):
    spec = dict(goal_intent.contest_params(), fast_minutes=360, normal_minutes=360)
    g = owner.goals.create(spec, "test-baseline")
    gid = g["id"]
    owner.goals.control(gid, 1, "approve")
    owner.router.chat.gpt_llm.complete_message.return_value = dict(content='{"indexes":[0,1,2]}')
    count = 0

    def page(title, slug, rules=CONTEST_RULES):
        return dict(key=slug, url="https://example.org/" + slug, title=title, text=rules, date="2030-01-01")

    async def fixture(app, src, *, allowed, ask):
        assert allowed()
        if src["target"] == spec["sources"][2]["target"] and count == 0:
            raise LinkReadUnavailable("短时不可用")
        items = [page("首届星舟算法挑战赛", "initial")]
        if count:
            items.append(page("第二届北辰AI挑战赛", "new"))
            items.append(dict(page("远山AI挑战赛", "short"), truncated=True))
            items.append(page("北桥算法挑战赛", "bad", "总奖金2万元，限研究生，必须线下，报名中。"))
            if src["target"] == spec["sources"][2]["target"]:
                items.append(page("第一届中南运筹优化竞赛", "late"))
        return items

    monkeypatch.setattr(patrol_public, "collect", fixture)
    await owner.goal_once()
    assert not rows(owner, "SELECT * FROM outbox")
    assert "基线" in owner.goals.detail(gid)["progress"]
    count = 1
    for _ in range(2):
        owner.now += 21600
        await owner.goal_once()
        selected = rows(owner, "SELECT * FROM personal_packages WHERE kind='goal'")
        assert len(selected) == 1 and "北辰" in selected[0]["brief"]
        assert "北桥" not in selected[0]["brief"] and "10万元" in selected[0]["brief"]
        (outbox,) = rows(owner, "SELECT target_kind,target_id FROM outbox")
        assert outbox == {"target_kind": "private", "target_id": owner.settings.owner_qq}
        assert owner.goals.detail(gid)["next_at"] == owner.now + 21600


async def test_correction_and_frequency(owner):
    ask = q("我刚才叫你追踪有现金奖金的 AI 比赛，限国内本科生能个人线上参赛，持续 15 天，每 4 小时查一次")
    result = await goal_dialogue.handle(owner, ask)
    assert "待确认" in result and result.count("240 分钟") == 1
    spec = owner.goals.overview()["goals"][0]["spec"]
    assert len(spec["sources"]) == 1 and spec["fast_minutes"] == spec["normal_minutes"] == 240
    assert spec["ends"] - spec["starts"] == 15 * 86400
    assert not goal_intent.capability_question("#gpt 你有没有定时追踪和主动推送接口？")


async def test_followup_missing_subject_asks_instead_of_claiming_no_interface(owner):
    result = await owner.route(q("我说的是让你追踪这个啊"), AsyncMock(return_value={"message_id": 3001}))
    assert "请告诉我" in result.text and "尚未创建" in result.text
    assert not owner.goals.overview()["goals"]
    owner.router.chat.gpt_llm.complete_message.assert_not_awaited()


@pytest.mark.parametrize("attempted", [False, True])
async def test_overnight_revision_of_new_contest(owner, monkeypatch, attempted):
    owner.now += 8 * 3600  # 17:00 baseline, 23:00 new contest, 05:00 correction
    spec = dict(goal_intent.contest_params(["算法"]), fast_minutes=360, normal_minutes=360)
    goal = owner.goals.create(spec, "night")
    owner.goals.control(goal["id"], 1, "approve")
    owner.router.chat.gpt_llm.complete_message.return_value = dict(content='{"indexes":[0]}')
    prize = 0

    async def fixture(app, src, *, allowed, ask):
        return [
            dict(
                key="cup",
                url="https://example.org/cup",
                title="星舟算法挑战赛",
                text=CONTEST_RULES.replace("10万元", f"{prize}万元").replace("01-09", "01-02"),
                date="2030-01-01",
            )
        ]

    monkeypatch.setattr(patrol_public, "collect", fixture)
    await owner.goal_once()
    prize = 10
    owner.now += 21600
    await owner.goal_once()
    (first,) = rows(owner, "SELECT * FROM outbox")
    assert first["next_attempt"] == owner.now + 9 * 3600
    if attempted:
        with owner.db.transaction() as c:
            c.execute("UPDATE outbox SET attempts=1")
    prize = 15
    owner.now += 21600
    await owner.goal_once()
    with owner.db.transaction() as c:
        packages = [dict(p) for p in c.execute("SELECT * FROM personal_packages WHERE kind='goal'")]
        assert len(packages) == (1 if attempted else 2)
        rendered = [
            pkg for pkg in packages if goal_delivery.render(c, owner.settings, pkg, owner.now + 3 * 3600)
        ]
        if attempted:
            assert not rendered
        else:
            assert len(rendered) == 1 and "15万元" in rendered[0]["brief"]
            assert not goal_delivery.render(c, owner.settings, rendered[0], owner.now + 14 * 3600)


@pytest.mark.parametrize("timeout", [TimeoutError(), gpt_recovery.GPTFailure("timeout")])
async def test_web_search_timeout_costs_one_call_but_never_replays_or_blocks_other_topics(
    owner, monkeypatch, timeout
):
    spec = dict(goal_intent.contest_params(), fast_minutes=360, normal_minutes=360)
    g = owner.goals.create(spec, "isolated-search")
    owner.goals.control(g["id"], 1, "approve")
    terms = [src["target"] for src in spec["sources"]]
    actions = []

    async def complete(messages, **opts):
        if not opts["web_search"]:
            return dict(content='{"indexes":[0,1,2]}')
        assert opts["include_web_sources"] and opts["timeout_seconds"] == 210
        assert opts["reasoning_effort"] == "low"
        actions.append(messages[-1]["content"])
        if len(actions) == 1:
            raise timeout
        if len(actions) == 2:
            (stage,) = rows(owner, "SELECT * FROM agent_goal_stage")
            assert stage["idx"] == 0 and stage["facts"] is None
            assert json.loads(stage["checkpoint"]) == goal_reasoning.SEARCH_SKIPPED
        return {"web_search_used": True, "web_sources": [{"url": "https://example.org/official"}]}

    async def read_page(self, url, topic, follow):
        from packages.core.link_reader import Page

        return Page(url, "星舟算法挑战赛", CONTEST_RULES)

    owner.router.chat.gpt_llm.complete_message.side_effect = complete
    monkeypatch.setattr(patrol_public._Pages, "_read", read_page)
    await owner.goal_once()
    result = owner.goals.detail(g["id"])
    assert actions == terms and result["state"] == "queued" and not result["unknown"]
    assert result["history"][0]["status"] == "partial" and result["next_at"] == owner.now + 21600
    assert rows(owner, "SELECT requests FROM agent_run_usage") == [{"requests": 4}]
    assert rows(owner, "SELECT failures FROM agent_goal_sources ORDER BY idx") == [
        {"failures": 1},
        {"failures": 0},
        {"failures": 0},
    ]
    assert not rows(owner, "SELECT * FROM outbox")
    await owner.goal_once()
    assert actions == terms
    owner.now += 21600
    await owner.goal_once()
    assert sorted(actions[3:]) == sorted(terms)
    assert owner.goals.detail(g["id"])["history"][0]["status"] == "ok"
    assert not rows(owner, "SELECT * FROM outbox")


def test_skip_policy_excludes_mixed_tasks_and_other_searches():
    spec = goal_intent.contest_params()
    query = spec["sources"][0]["target"]
    assert goal_reasoning.contest_index(spec, query) == 0
    for variant in [
        dict(spec, links=["private"]),
        dict(spec, condition="另一个任务"),
        dict(spec, sources=spec["sources"] + [dict(kind="gmail", target="inbox")]),
    ]:
        assert goal_reasoning.contest_index(variant, query) is None
    assert goal_reasoning.contest_index(spec, "unapproved") is None
