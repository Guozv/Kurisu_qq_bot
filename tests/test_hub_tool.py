"""Owner routing with a mock HUB socket and a capturing chat provider."""

from copy import deepcopy
from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from packages.core import hub_tool, site_reader
from packages.core.message_images import plain_quote_text
from packages.core.personal_tools import PersonalTools
from test_admin_management import env as env
from test_agent_engine import agent as agent, q

DAY = "2026-12-30"
ACCOUNT = "e" * 32
COURSE = dict(column="timetable", date=DAY, title="数学分析", text="节次 1-2 · 地点 东九", complete=True)


@pytest.fixture
def hub(agent, tmp_path, monkeypatch):
    agent.router.chat.backends.set_private("gpt")
    agent.store.clock = lambda: datetime.fromisoformat(DAY + "T00:05:00+08:00").timestamp()
    agent.settings.chatgpt_search_dir = tmp_path
    (tmp_path / ".site-reader-client").write_text("synthetic")
    agent.db.set_state(
        site_reader.NS,
        agent.memory.scope,
        {
            ACCOUNT: dict(
                account=ACCOUNT, targets=["timetable", "grade", "credit", "exam", "notice"], status="active"
            )
        },
    )
    monkeypatch.setattr(site_reader, "rpc", AsyncMock(return_value={"rows": [COURSE]}))
    return agent


@pytest.mark.parametrize(
    "text",
    [
        "我今天什么课",
        "我今天的课程表",
        "今天第一节什么课",
        "今天上什么课，在哪上",
        "我今天的课都在哪上",
        "今天我几点下课",
        "能不能查一下我今天的课表",
        "可不可以查一下我的课表",
        "今天有课吗？",
        "查一下今天的课表",
        "我今天上什么课",
        "今天几节课",
        "我今天有哪些课",
        "我今天下午上啥课",
        "帮我看看我今天的课表",
        "今天我几点上课？",
        "今天有早八吗",
        "查询我的课表",
        "下一节是什么课",
    ],
)
async def test_owner_direct_uses_live_hub_without_model(hub, text):
    answer = await hub.router.handle(q(text))
    assert "数学分析" in answer and "东九" in answer and DAY in answer
    site_reader.rpc.assert_awaited_once()
    payload = site_reader.rpc.await_args.args[1]
    assert payload["target"] == "timetable" and not payload["local"]
    hub.router.chat.gpt_llm.complete_message.assert_not_awaited()


async def test_receipt_anchors_followup_and_does_not_replay_rows(hub):
    reply = await hub.route(q("我今天什么课"), AsyncMock(return_value={"message_id": 77}))
    assert reply.state == "sent" and "数学分析" in reply.text
    assert not plain_quote_text(reply.text)
    saved = hub.db.get_state("agent_working_turns", hub.memory.scope)
    assert "我今天什么课" in str(saved) and "数学分析" not in str(saved)
    result = await hub.router.handle(q("那明天呢", 35))
    assert "核实" in result and "数学分析" not in result
    assert site_reader.rpc.await_count == 2
    hub.router.chat.gpt_llm.complete_message.return_value = {"content": "另一话题"}
    await hub.route(q("给我讲个冷笑话", 36), AsyncMock(return_value={"message_id": 78}))
    assert "数学分析" not in str(hub.router.chat.gpt_llm.complete_message.await_args)
    assert not hub_tool.bind(hub, q("那明天呢", 37))


@pytest.mark.parametrize(
    "text",
    [
        "帮我翻译「我今天什么课」",
        "不要查我的课表",
        "别联网，今天有什么课",
        "每周三查看我的课表",
        "提醒我今天上课",
        "这份 PDF 里的课表",
        "怎么导出我的课表",
        "张三今天上什么课",
        "群里有人问我今天什么课",
        "查一下我的邮件",
        "如果今天有课，帮我规划时间",
        "我今天有什么课程推荐",
        "我没有课",
        "我要上课了",
        "你有课吗",
        "我需要一个课表规划模板",
        "我在写一个课表安排程序",
        "帮我查一下他今天的课表安排",
        "根据学校的公开课表安排复习",
        "帮我查一下这周的课表安排",
    ],
)
async def test_no_implicit_hub_access(hub, text):
    assert not hub_tool.bind(hub, q(text))
    assert not hub_tool.bind(hub, q("我今天什么课", kind="group"))
    assert not hub_tool.bind(hub, q("查课表", user=901))
    site_reader.rpc.assert_not_awaited()


@pytest.mark.parametrize(
    "text,target",
    [
        ("查我的成绩", "grade"),
        ("帮我看看这学期的学分", "credit"),
        ("查考试安排", "exam"),
        ("查看教务通知", "notice"),
    ],
)
async def test_other_columns_local_only_where_required(hub, text, target):
    local = target in {"grade", "credit"}
    site_reader.rpc.return_value = {"rows": ["纯本地条目"] if local else [{"title": "标题", "text": "概要"}]}
    answer = await hub.router.handle(q(text))
    assert ("纯本地条目" if local else "概要") in answer
    assert site_reader.rpc.await_args.args[1]["target"] == target
    assert site_reader.rpc.await_args.args[1]["local"] is local
    hub.router.chat.gpt_llm.complete_message.assert_not_awaited()
    assert not PersonalTools(hub, q(text), None).specs


async def test_expired_distinguished_from_empty_and_unavailable(hub):
    site_reader.rpc.side_effect = site_reader.SiteExpired("expired")
    for i in [34, 35]:
        answer = await hub.router.handle(q("我今天什么课", i))
        assert "重新扫码" in answer and "截图" not in answer and "无课" not in answer
    site_reader.rpc.assert_awaited_once()
    hub.router.chat.gpt_llm.complete_message.assert_not_awaited()


def call(name, args="{}", cid="t1"):
    return {
        "content": "",
        "tool_calls": [
            {"id": cid, "type": "function", "function": {"name": name, "arguments": args}},
        ],
    }


async def test_analysis_exposes_only_bound_hub_result_on_demand(hub):
    msg = "根据我今天的课表帮我安排复习时间"
    client = hub.router.chat.gpt_llm.complete_message
    turns = []

    async def provider(messages, **kwargs):
        turns.append(deepcopy((messages, kwargs)))
        if len(turns) == 1:
            assert not site_reader.rpc.called
            return call("read_hub")
        return {"content": "东九上完课再复习。"}

    client.side_effect = provider
    result = await hub.route(q(msg), AsyncMock(return_value={"message_id": 87}))
    assert "东九上完课再复习。" in result.text
    assert not plain_quote_text(result.text)
    assert len(turns) == 2 and "数学分析" not in str(turns[0])
    assert "read_hub" in str(turns[0][1]["tools"]) and not turns[0][1]["web_search"]
    assert "数学分析" in str(turns[1]) and not turns[1][1]["web_search"]
    assert ACCOUNT not in str(turns)
    assert "东九" not in str(hub.db.get_state("agent_working_turns", hub.memory.scope))
    site_reader.rpc.assert_awaited_once()


async def test_model_cannot_substitute_calendar_or_change_target(hub):
    text = "按照我今天的课表规划复习"
    client = hub.router.chat.gpt_llm.complete_message
    client.return_value = {"content": "根据校历你今天没课。"}
    result = await hub.router.handle(q(text))
    assert "数学分析" in result and "根据校历" not in result
    site_reader.rpc.assert_awaited_once()
    site_reader.rpc.reset_mock()
    req = q(text, 34)
    req.personal = await hub.memory.prepare(req)
    tools = PersonalTools(hub, req, lambda: True)
    assert not (await tools.call("read_hub", {"target": "grade"}, "1"))["ok"]
    req.text = "换个话题"
    assert not (await tools.call("read_hub", {}, "2"))["ok"]
    site_reader.rpc.assert_not_awaited()


async def test_long_private_context_not_in_initial_call_and_pages_are_scoped(hub):
    req = q("继续分析刚刚的结论")
    req.personal = await hub.memory.prepare(req)
    req.personal["text"] = "甲" * 2400 + "第二页私有内容"
    tools = PersonalTools(hub, req, lambda: True)
    assert "甲" not in tools.prompt() and "read_private_context" in str(tools.specs)
    page = await tools.call("read_private_context", {"page": 2}, "p")
    assert page["data"] == "第二页私有内容"
    assert not (await tools.call("read_private_context", {"page": True}, "p2"))["ok"]
    assert not (await tools.call("read_private_context", {"page": 2}, "p3"))["ok"]
    hub.db.set_state("features", "personal_agent", False)
    assert not (await tools.call("read_private_context", {"page": 1}, "p4"))["ok"]


@pytest.mark.parametrize(
    "text", ["能不能查一下我今天的课表？", "可不可以看看我的课表", "按我今天的课表规划复习"]
)
async def test_polite_requests_and_alternative_backend_use_same_reader(hub, text):
    hub.router.chat.backends.set_private("deepseek")
    assert "数学分析" in await hub.router.handle(q(text))
    site_reader.rpc.assert_awaited_once()
    hub.router.chat.gpt_llm.complete_message.assert_not_awaited()


async def test_private_page_loop_never_echoes_unrequested_pages_or_exposes_web(hub):
    original = hub.memory.prepare

    async def background(req):
        ctx = await original(req)
        ctx["text"] = "甲" * 2400 + "乙" * 2400 + "未请求的第三页"
        return ctx

    hub.memory.prepare = background
    client = hub.router.chat.gpt_llm.complete_message
    calls = []

    async def model(messages, **kwargs):
        calls.append(deepcopy((messages, kwargs)))
        if len(calls) < 3:
            n = len(calls)
            return call("read_private_context", '{"page":%d}' % n, f"page{n}")
        return {"content": "看完前两页。"}

    client.side_effect = model
    assert "看完前两页" in await hub.router.handle(q("帮我对比这两个方案的优缺点"))
    assert "甲" not in str(calls[0]) and "乙" not in str(calls[1])
    assert "甲" * 2400 in str(calls[1]) and "乙" * 2400 in str(calls[2])
    assert "未请求的第三页" not in str(calls)
    assert all(not kwargs["web_search"] for _, kwargs in calls)


async def test_public_question_after_hub_lookup_uses_isolated_search(hub):
    hub.settings.websearch_auto = True
    hub.db.set_state("features", "websearch", True)
    await hub.route(q("我今天什么课"), AsyncMock(return_value={"message_id": 77}))
    client = hub.router.chat.gpt_llm.complete_message
    client.side_effect = [
        dict(content="天气资料", web_search_used=True),
        dict(content="合成回答"),
    ]
    assert await hub.router.handle(q("今天北京天气如何？", 36)) == "合成回答"
    search, chat = client.await_args_list
    assert search.kwargs["web_search"] and not chat.kwargs["web_search"]
    assert "今天北京天气" in str(search.args) and "我今天什么课" not in str(search.args)
    assert "天气资料" in str(chat.args) and "数学分析" not in str(chat.args)
