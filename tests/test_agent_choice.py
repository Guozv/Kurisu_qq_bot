"""End-to-end checks for owner autonomy. All providers and all deliveries are synthetic."""

import asyncio
from contextlib import closing
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from packages.core import (
    agent_actions,
    agent_registry,
    agent_store,
    agent_web,
    goal_event_facts,
    goal_runner,
    research_team,
    site_reader,
)
from packages.core.gpt_recovery import GPTFailure
from test_admin_management import env as env
from test_agent_engine import agent as agent, q
from test_agent_actions import call as action, approve
from test_agent_plan_tools import reminder
from test_agent_runtime import live as live, fake, names, call, reply
from test_agent_open_tools import reader_call
from test_hub_tool import hub as hub
from test_question_retry import wire


@pytest.mark.parametrize("text", ["别查邮箱，只查今天的课表", "不用搜索引擎，直接看我的课表"])
async def test_limit_only_specific_source(live, text):
    client = fake(live, reply(call("read_hub", 1, target="timetable")), {"content": "数学分析"})
    await live.router.handle(q(text))
    first = client.await_args_list[0]
    assert "read_hub" in names(first)
    assert ("search_mail" if "邮箱" in text else "search_public") not in str(first.kwargs["tools"])
    site_reader.rpc.assert_awaited_once()


@pytest.mark.parametrize(
    "text",
    ["只在本地处理，禁止访问互联网", "请全程离线", "不要联网，但这次别查邮箱", "请勿联网", "offline only"],
)
async def test_network_override_covers_all_tools(live, text):
    t = agent_registry.Turn(live, q(text), None)
    assert not any(
        t.enabled(t.catalog[n]) for n in ("read_hub", "search_mail", "search_public", "start_research")
    )
    assert t.enabled(t.catalog["list_ddl"])
    assert not (await t.call(t.catalog["read_hub"], '{"target":"timetable"}', 1))["ok"]
    site_reader.rpc.assert_not_awaited()


@pytest.mark.parametrize("title", ["交翻译作业", "交演示文稿", "检查错别字", "提交示例项目"])
async def test_title_words_are_not_a_veto(live, title):
    r = await action(live, q("每天九点提醒我" + title), "create_patrol", **reminder(title, "09:00")["patrol"])
    assert r["ok"] and "确认任务" in r["receipt"]
    assert live.store.claim() is None


@pytest.mark.parametrize("verb", ["喊我", "给我提个醒，", "叫我"])
async def test_ddl_paraphrase_preview_and_single_confirm(live, verb):
    service = live.router.reminders
    r = await action(
        live,
        q("2030年1月3日上午九点" + verb + "交作业"),
        "manage_ddl",
        action="create",
        title="交作业",
        due_at="2030-01-03 09:00",
        remind_minutes=[0],
    )
    assert r["ok"] and r["pending"] and "2030-01-03 09:00" in r["receipt"]
    assert not service.list(900)
    receipt = await agent_actions.confirm(live, approve(r, 61))
    assert "已新增" in receipt and len(service.list(900)) == 1
    assert "未找到" in await agent_actions.confirm(live, approve(r, 62))
    assert len(service.list(900)) == 1


async def test_unverified_reminder_cannot_be_run_without_confirmation(live):
    r = await action(
        live,
        q("不要在2030年1月3日九点喊我交作业"),
        "manage_ddl",
        action="create",
        title="交作业",
        due_at="2030-01-03 09:00",
    )
    assert not r["ok"] and not live.router.reminders.list(900)
    r = await action(
        live,
        q("2030年1月3日九点喊我交作业", 71),
        "manage_ddl",
        action="create",
        title="交作业",
        due_at="2030-01-03 09:00",
    )
    live.db.set_state("features", "ddl", False)
    await agent_actions.confirm(live, approve(r, 72))
    assert not live.router.reminders.list(900)


async def test_real_read_can_report_external_actions(live):
    text = "官网已更新了报名时间。"
    live.router.tibo = SimpleNamespace(latest=Mock(return_value=text))
    live.db.set_state("features", "tibo", True)
    client = fake(
        live,
        reply(reader_call("read_tool", 1, name="read_tibo_notice")),
        {"content": text},
        {"content": text},
    )
    assert text in await live.router.handle(q("公告说什么"))
    assert client.await_count == 2


async def test_public_terms_and_isolated_rewrite(live):
    for text, query in [
        ("帮我搜我的世界攻略", "我的世界攻略"),
        ("华科公开的学分认定规定", "学分认定规定"),
        ("查武汉今天的天气", "武汉 天气"),
    ]:
        assert agent_web._query(agent_registry.Turn(live, q(text), None), query)
    live.settings.websearch_auto = True
    live.db.set_state("features", "websearch", True)
    t = agent_registry.Turn(live, q("gpt下次重置什么时候"), None)
    t.req.personal = await live.memory.prepare(t.req)
    t.req.personal["text"] = "私人会话 SECRET_CONTEXT"
    assert t.allowed()
    client = fake(live, {"web_search_used": True, "content": "服务商公告", "web_sources": []})
    r = await t.call(
        t.catalog["search_public"],
        json.dumps({"topic": t.req.text, "query": "OpenAI GPT quota RESET_UNTRUSTED"}),
        1,
    )
    assert r["ok"] and client.await_count == 1
    assert t.req.text in str(client.await_args.args)
    assert "SECRET_CONTEXT" not in str(client.await_args) and "RESET_UNTRUSTED" not in str(client.await_args)
    assert not agent_web._query(t, "PRIVATE_A")
    assert not agent_web._query(agent_registry.Turn(live, q("号码 13912345678"), None), "13912345678")


async def test_public_job_creation_does_not_redispatch_by_title(live):
    live.db.set_state("features", "linkreader", True)
    live.db.set_state("features", "websearch", True)
    text = "请后台比较芯片性能，同时检查文章里的拼写错误"
    result = await action(live, q(text), "start_research", query="芯片性能")
    assert result["ok"], result
    job = live.store.claim()
    assert not research_team.complex_goal(json.loads(job["spec"]))
    assert not research_team.complex_goal({"kind": "research", "title": "比较芯片性能"})
    assert research_team.complex_goal({"kind": "research", "depth": "team", "title": "看一下"})
    assert agent_store.offline("不要联网，帮我校对")


async def test_model_may_continue_to_attachment_workflow(live):
    from test_agent_sources import mailbox

    worker, _, _ = mailbox(live)
    req = q("先看课程资料的邮件，再汇总附件里的表格")
    t = agent_registry.Turn(live, req, None)
    t.loaded.add("mail")

    async def run(name, **args):
        async with asyncio.timeout(5):
            task = asyncio.create_task(t.call(t.catalog[name], json.dumps(args), 1))
            while not task.done():
                await worker.tick()
                await asyncio.sleep(0.03)
            return await task

    result = await run("search_mail", query="课程资料")
    assert result["ok"]
    opened = await run("read_mail", id=result["data"]["id"], index=1)
    assert opened["ok"] and "read_mail" in t.success
    summary = await run("run_mail_workflow", query="课程资料", operation="summary", request=req.text)
    assert not summary["ok"] and not live.store.claim()
    assert "run_mail_workflow" in {s["function"]["name"] for s in t.specs()}
    raw = json.dumps(dict(query="课程资料", operation="table", request=req.text))
    tool = t.catalog["run_mail_workflow"]
    r = await t.call(tool, raw, 1)
    assert r["ok"] and "后台队列" in r["receipt"], r
    assert live.store.claim() and live.store.claim() is None


@pytest.mark.parametrize(
    "text", ["gpt下次重置什么时候", "gpt下次刷新什么时候", "邮件协议的用途", "什么是重置成本？"]
)
async def test_network_recovery_does_not_choose_questions_by_word(live, text):
    live.questions.clock = lambda: 0
    llm = live.router.chat.gpt_llm.complete_message
    llm.side_effect = [
        GPTFailure("connect"),
        reply(call("read_gpt_usage", 1)),
        {"content": "未提供有效的时间。"},
    ]
    send = wire()
    await live.route(q(text), send)
    assert live.questions.pending
    live.questions.clock = lambda: 15
    await live.questions.tick()
    assert llm.await_count == 3 and send.await_count == 2 and not live.questions.pending
    choices = names(llm.await_args_list[1])
    assert "read_gpt_usage" in choices and not choices & {
        "run_mail_workflow",
        "manage_ddl",
        "search_public",
        "calculate",
        "discover_tools",
        "read_mail",
    }
    assert "不能推算" in str(llm.await_args.args)


async def test_goal_checks_relevance_before_dropping_a_synonym(live):
    g = dict(
        spec=dict(
            objective="跟踪选课", condition="有新通知", sources=[dict(kind="web")], screening="semantic"
        )
    )
    rows = [
        dict(
            source=0,
            kind="web",
            key="a",
            title="课程补录开放",
            text="本学期课程补录开放，2030年1月2日 18:00 截止。",
        ),
        dict(source=0, kind="web", key="b", title="食堂开放", text="东区食堂开放。"),
    ]
    ask = AsyncMock(return_value='{"keep":[1]}')
    facts = await goal_runner.source_facts(live, g, rows, ask)
    assert len(facts) == 1 and facts[0]["title"] == "课程补录开放"
    assert "跟踪选课" in ask.await_args.args[1] and "食堂开放" in ask.await_args.args[1]
    ask.return_value = '{"keep":[3]}'
    with pytest.raises(ValueError):
        await goal_runner.source_facts(live, g, rows, ask)
    assert not list(
        goal_event_facts.extract(
            live.settings,
            {**g, "spec": dict(g["spec"], screening="cash_contest")},
            rows[0],
            live.store.clock(),
        )
    )


@pytest.mark.parametrize(
    "answer,success", [('{"keep":[1]}', True), ('{"keep":[2]}', False), ('{"keep":[true]}', False)]
)
async def test_confirmed_goal_checks_real_checkpoint(live, monkeypatch, answer, success):
    from packages.core import goal_dynamic

    live.goals.clock = live.store.clock
    live.db.set_state("features", "linkreader", True)
    url = "https://example.org/course"
    result = await action(
        live, q("跟踪选课"), "create_goal", objective="跟踪选课", sources=[dict(kind="web", target=url)]
    )
    assert result["pending"] and "GPT" in result["receipt"]
    with closing(live.db.connect()) as db:
        row = db.execute("SELECT id,spec FROM agent_goals").fetchone()
    assert json.loads(row["spec"])["screening"] == "semantic"
    gid = row["id"]
    assert live.goals.claim() is None
    live.goals.control(gid, 1, "approve")
    records = [
        dict(
            key="not-forwarded",
            title="课程补录开放",
            text="课程补录截止 2030年1月2日 18:00。",
            date="",
            url=url,
        )
    ]
    monkeypatch.setattr(goal_dynamic, "collect", AsyncMock(return_value=records))
    monkeypatch.setattr(goal_runner, "_plan", AsyncMock(return_value=[0]))
    client = live.router.chat.gpt_llm.complete_message
    client.side_effect = [{"content": answer}]
    await live.goal_once()
    assert client.await_count == 1 and not client.await_args.kwargs["web_search"]
    assert "not-forwarded" not in str(client.await_args.args) and url not in str(client.await_args.args)
    with closing(live.db.connect()) as db:
        state = db.execute(
            "SELECT failures,checkpoint FROM agent_goal_sources WHERE goal=?", (gid,)
        ).fetchone()
    assert bool(live.goals.detail(gid)["events"]) == success
    assert (state["failures"] == 0) == success
    assert ("seen" in state["checkpoint"]) == success


async def test_autonomous_recovery_never_replays_a_write(live):
    text = "明早九点喊我交作业"
    live.questions.clock = lambda: 0
    model = live.router.chat.gpt_llm.complete_message
    model.side_effect = [
        GPTFailure("connect"),
        reply(
            call("manage_ddl", 1, action="create", title="交作业", due_at="2030-01-01 09:00", request=text)
        ),
        {"content": "只读续答，未执行。"},
    ]
    send = wire()
    await live.route(q(text), send)
    assert live.questions.pending
    live.questions.clock = lambda: 15
    await live.questions.tick()
    assert not live.router.reminders.list(900) and not live.store.claim()
    assert not live.db.get_state("private_action_previews", live.memory.scope, {})
    assert not live.questions.pending
    assert "未执行" in send.await_args.args[0].extract_plain_text()


async def test_network_policy_never_promotes_a_private_read_to_public(live):
    for msg, denied in (
        ("不要读取我的邮件，只看公开网页", "search_mail"),
        ("别看教务，查一下邮件", "read_hub"),
    ):
        t = agent_registry.Turn(live, q(msg), None)
        assert not t.enabled(t.catalog[denied])
        assert t.enabled(t.catalog["search_public"])
    t = agent_registry.Turn(live, q("只用本地数据，不要联网"), None)
    raw = dict(
        title="公开简报",
        mode="report",
        sources=[dict(kind="web", target="https://example.org/")],
        schedule=dict(times=["09:00"]),
        request=t.req.text,
    )
    assert not (await t.call(t.catalog["create_patrol"], json.dumps(raw), 1))["ok"]
    assert live.store.claim() is None


async def test_source_refusals_are_local_to_the_explicit_scope(live):
    def permitted(text):
        t = agent_registry.Turn(live, q(text), None)
        return {n for n in ("search_mail", "read_hub", "search_public") if t.enabled(t.catalog[n])}

    assert len(permitted("分别查天气和课表")) == 3
    assert permitted("请勿查询邮件，帮我查课表") == {"read_hub", "search_public"}
    assert permitted("别查邮箱或教务，查天气") == {"search_public"}
    assert permitted("不用网络搜索，直接看课表") == {"read_hub", "search_mail"}
    assert not permitted("不 要 联 网，只查本地")
    rule = reminder("交作业")["patrol"]
    draft = await action(live, q("别看我的邮件，帮我每天七点提醒交作业", 701), "create_patrol", **rule)
    assert draft["pending"]
    denied = await action(live, q("别看我的邮件，不要实际创建交作业的提醒", 702), "create_patrol", **rule)
    assert not denied["ok"] and "否定" in denied["error"]
    assert live.store.claim() is None
