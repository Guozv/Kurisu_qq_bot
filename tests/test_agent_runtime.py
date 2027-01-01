"""End-to-end owner turns. The only external actors are fake model and QQ endpoints."""

import asyncio
from contextlib import closing
import json
from unittest.mock import AsyncMock

import pytest

from packages.core import agent_mode, agent_registry, agent_metrics, site_reader
from packages.core.agent_registry import Tool, Turn
from packages.core.chatgpt_llm import _to_responses_tools
from test_admin_management import env as env
from test_agent_engine import agent as agent, q
from test_hub_tool import hub as hub, DAY


@pytest.fixture
def live(hub):
    hub.db.set_state(agent_mode.AUTONOMOUS_NS, hub.memory.scope, {"enabled": True, "revision": 1})
    return hub


def call(name, idx, **args):
    return {
        "id": f"call_{idx}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
    }


def reply(*calls):
    return {"tool_calls": list(calls), "content": "不要把未完成的草稿发出来"}


def fake(app, *messages):
    client = app.router.chat.gpt_llm.complete_message
    queue = iter(messages)

    async def provider(*a, **kwargs):
        await agent_metrics.before_gpt()
        return next(queue)

    client.side_effect = provider
    return client


def names(req):
    return {s["function"]["name"] for s in req.kwargs["tools"]}


@pytest.mark.parametrize("text", ["我今天什么课", "能不能查一下我今天有哪些课", "看看今天出门有没有必要"])
async def test_natural_text_before_business_rules(live, text, monkeypatch):
    from packages.core import goal_dialogue, workflow_dialogue, hub_tool

    def forbidden(*a, **kw):
        raise AssertionError("ran legacy classifier")

    for obj, name in [
        (goal_dialogue, "handle"),
        (workflow_dialogue, "route"),
        (hub_tool, "bind"),
        (live, "execute"),
    ]:
        monkeypatch.setattr(obj, name, forbidden)
    client = fake(
        live, reply(call("read_hub", 1, target="timetable", date=DAY)), {"content": "东九上数学分析"}
    )
    send = AsyncMock(return_value={"message_id": 42})
    delivered = await live.route(q(text), send)
    assert delivered.state == "sent" and "数学分析" in delivered.text and "草稿" not in delivered.text
    assert client.await_count == 2 and site_reader.rpc.await_count == 1
    first, second = client.await_args_list
    assert {
        "read_hub",
        "list_files",
        "list_ddl",
        "list_agent_tasks",
        "search_memory",
        "discover_tools",
        "search_public",
    } <= names(first)
    assert "read_mail" not in names(first) and "数学分析" not in str(first.args)
    payload = second.args[0]
    assert (
        payload[-1]["role"] == "tool"
        and payload[-1]["tool_call_id"] == "call_1"
        and "数学分析" in payload[-1]["content"]
    )
    schema, choice = _to_responses_tools(first.kwargs["tools"], "auto")
    hub = next(t for t in schema if t["name"] == "read_hub")
    assert hub["strict"] is False and hub["parameters"]["required"] == ["target"]
    assert choice == "auto"


async def test_discovery_and_combinations(live):
    client = fake(
        live,
        reply(call("discover_tools", 1, categories=["management", "mail"])),
        reply(call("list_ddl", 2), call("read_hub", 3, target="timetable")),
        reply(call("read_hub", 4, target="timetable")),
        {"content": "已查到东九的课。"},
    )
    assert "东九" in await live.router.handle(q("比较今天的课表与 DDL"))
    a, b, c, d = client.await_args_list
    assert "search_mail" not in names(a) and {"search_mail", "query_bot"} <= names(b)
    assert "read_hub" in names(c)
    assert [m["tool_call_id"] for m in d.args[0] if m["role"] == "tool"] == [f"call_{i}" for i in range(1, 5)]
    assert site_reader.rpc.await_count == 1
    assert all(not c.kwargs["web_search"] for c in client.await_args_list)


async def test_history_only_after_sent_and_no_private_rows(live):
    client = fake(
        live,
        reply(call("read_hub", 1, target="grade")),
        {"content": "成绩为 87。"},
        {"content": "继续核对。"},
    )
    site_reader.rpc.return_value = {"rows": ["分析课 87"]}
    await live.route(q("帮我核对成绩"), AsyncMock(return_value={"message_id": 901}))
    await live.router.handle(q("那第二学期呢", 37))
    third = str(client.await_args_list[2].args[0])
    assert "帮我核对成绩" in third and "分析课 87" not in third and "成绩为 87" not in third


async def test_no_call_no_effect_and_real_receipts_only(live):
    client = fake(live, {"content": "已帮你创建任务。"}, {"content": "我已设置好了。"})
    assert "未取得" in await live.router.handle(q("每天查看最新公告"))
    assert client.await_count == 2 and live.store.claim() is None


async def test_disabled_network_and_untrusted_no_calls(live):
    client = fake(live, reply(call("read_hub", 1, target="timetable")), {"content": "本轮没有联网。"})
    assert "没有联网" in await live.router.handle(q("别联网，演示怎样看个人课表"))
    assert not names(client.await_args_list[0]) & {"read_hub", "search_public"}
    site_reader.rpc.assert_not_awaited()


async def test_isolated_public_search_after_private_turn(live):
    live.settings.websearch_auto = True
    live.db.set_state("features", "websearch", True)
    client = fake(
        live,
        reply(call("read_hub", 1, target="timetable")),
        {"content": "数学分析"},
        reply(call("search_public", 2, query="武汉天气")),
        {"web_search_used": True, "content": "多云", "web_sources": []},
        {"content": "多云"},
    )
    await live.route(q("今天我什么课"), AsyncMock(return_value={"message_id": 99}))
    assert "多云" in await live.router.handle(q("查武汉天气", 43))
    public = [c.args[0] for c in client.await_args_list if c.kwargs.get("web_search")]
    assert len(public) == 1 and public[0][-1]["content"] == "武汉天气" and "课" not in str(public)


async def test_budget_includes_final_and_history_commit(live):
    s = live.memory.scope
    prior = [dict(role="user" if i % 2 == 0 else "assistant", content=f"旧消息-{i:02d}") for i in range(42)]
    with live.db.transaction() as c:
        c.execute("INSERT OR REPLACE INTO conversations VALUES(?,?,?,?)", (s, "", json.dumps(prior), 1))
    live.router.chat.llm.configured = False
    live.router.chat.gpt_llm.complete = AsyncMock(return_value="多余摘要")
    client = fake(
        live,
        *[reply(call("discover_tools", i, categories=["document"])) for i in range(11)],
        {"content": "好"},
    )
    assert "好" in await live.router.handle(q("接着说"))
    assert client.await_count == 12 and not client.await_args.kwargs["tools"]
    actual = [m for m in client.await_args_list[0].args[0] if m["role"] != "system"]
    assert len(actual) == 41 and actual[0]["content"] == "旧消息-02" and actual[-1]["content"] == "接着说"
    live.router.chat.gpt_llm.complete.assert_not_awaited()
    with closing(live.db.connect()) as c:
        assert (
            len(json.loads(c.execute("SELECT messages FROM conversations WHERE scope=?", (s,)).fetchone()[0]))
            == 40
        )


async def test_long_background_paged_and_malformed_args(live, monkeypatch):
    ctx = await live.memory.prepare(q("test"))
    ctx["text"] = "第一段" * 900 + "这是最后一段"
    monkeypatch.setattr(live.memory, "prepare", AsyncMock(return_value=ctx))
    client = fake(
        live,
        reply(call("read_private_context", 1, ref="R1", page=True)),
        reply(call("read_private_context", 2, ref="R1", page=2)),
        {"content": "阅读完成"},
    )
    assert "阅读完成" in await live.router.handle(q("继续前面那份分析"))
    a, b, c = client.await_args_list
    assert "这是最后一段" not in str(a.args)
    assert not json.loads(b.args[0][-1]["content"])["ok"]
    assert "这是最后一段" in c.args[0][-1]["content"]


async def test_parallel_reads_and_invalid_batch(live, monkeypatch):
    gate = asyncio.Event()
    hit = []

    async def operation(turn, args):
        hit.append(args["key"])
        if len(hit) == 2:
            gate.set()
        await asyncio.wait_for(gate.wait(), 1)
        return {"ok": True, "data": args["key"]}

    demo = Tool(
        "new",
        "demo",
        "测试",
        {"key": {"type": "string"}},
        ["key"],
        operation,
        common=True,
        public=True,
        parallel=True,
    )
    monkeypatch.setattr(agent_registry, "tools", lambda: [demo])
    client = fake(
        live,
        reply(call("demo", 1, key="wrong"), call("unknown", 2)),
        reply(call("demo", 3, key="one"), call("demo", 4, key="two")),
        {"content": "完成"},
    )
    assert "完成" in await live.router.handle(q("模型自己挑"))
    assert hit == ["one", "two"] and "demo" in names(client.await_args_list[0])


async def test_turn_ids_and_credential_rejection(live):
    live.store.create(dict(kind="research", query="代数", title="代数"), epoch=live.memory.epoch(), mid="m")
    with live.db.transaction() as c:
        c.execute("UPDATE agent_jobs SET id='aa123456ab'")
    t = Turn(live, q("看看任务 aa123456ab"), None)
    assert t.safe(t.req.text) and t.safe("https://example.org/abc")
    assert not t.safe("https://example.org/abc?token=secret")
    assert not t.safe("验证码 123456")
    assert not t.safe("未知 bb123456ab")
    result = await t.call(t.catalog["list_agent_tasks"], "{}", 1)
    assert json.loads(t.output(result))["ok"]


async def test_network_credentials_never_enter_model(live):
    client = fake(live, {"content": "收到"})
    assert "凭据" in await live.router.handle(q("链接:https://example.org/?token=for-test"))
    client.assert_not_awaited()
    assert "收到" in await live.router.handle(q("https://example.org/", 42))
    assert "https://example.org/" in str(client.await_args.args)


async def test_pure_message_and_explicit_commands(live):
    client = fake(live, {"content": "你好"})
    assert "你好" in await live.router.handle(q("早安"))
    assert "已清空" in await live.router.handle(q("#reset", 43))
    assert client.await_count == 1
    site_reader.rpc.assert_not_awaited()
    assert await live.router.handle(q("今天有课吗", 51, user=201)) is None


async def test_partial_recovery_keeps_evidence_and_no_writes(live):
    from packages.core.llm import LLMUnavailable

    client = live.router.chat.gpt_llm.complete_message
    client.side_effect = [reply(call("read_hub", 1, target="timetable")), LLMUnavailable("synthetic")]
    result = await live.router.handle(q("今天哪上课"))
    assert "东九" in result and "暂未完成" in result
    assert site_reader.rpc.await_count == 1


async def test_unnecessary_background_email_fallback_blocked(live):
    t = Turn(live, q("看看邮箱里有什么资料"), None)
    t.loaded.add("mail")
    assert "run_mail_workflow" in {f["function"]["name"] for f in t.specs()}
    t.success.add("read_mail")
    t.refs["opened_mail"] = {"资料"}
    assert "run_mail_workflow" in {f["function"]["name"] for f in t.specs()}
    result = await t.call(
        t.catalog["run_mail_workflow"],
        json.dumps(dict(operation="summary", query="资料", request=t.req.text)),
        1,
    )
    assert not result["ok"] and "正文" in result["error"] and live.store.claim() is None
    assert "read_attachment" in {f["function"]["name"] for f in t.specs()}


async def test_owner_history_is_not_rewritten_by_current_question(live):
    prior = [
        dict(role="user", content="上次的记录", message_id="21"),
        dict(role="assistant", content="当时版本 2.7", evidence_meta={"as_of": "旧记录"}),
        dict(role="user", content="隐藏的私人提醒标题", ddl_private=True, message_id="22"),
        dict(role="assistant", content="隐藏的提醒回执", ddl_private=True),
    ]
    with live.db.transaction() as c:
        c.execute("INSERT INTO conversations VALUES(?,?,?,?)", (live.memory.scope, "", json.dumps(prior), 1))
    client = fake(live, {"content": "答复甲"}, {"content": "答复乙"})
    texts = ["最新版本是多少", "#话题# 复述上次说的版本"]
    for mid, text in enumerate(texts, 41):
        await live.router.handle(q(text, mid))
    first, second = client.await_args_list
    for request, text in zip([first, second], texts, strict=True):
        assert "当时版本 2.7" in str(request.args)
        assert "隐藏的私人提醒标题" not in str(request.args) and "隐藏的提醒回执" not in str(request.args)
        assert request.args[0][-1]["content"] == text
        assert request.kwargs["tool_choice"] == "auto" and "discover_tools" in names(request)
    assert first.kwargs["tools"] == second.kwargs["tools"]


async def test_personal_fact_is_retrieved_only_by_gpt_while_owner_style_is_visible(live):
    live.memory.record("create", text="我喜欢桂花乌龙茶，习惯不加糖。")
    live.memory.record("create", text="先给一句简短结论。", kind="procedure")
    client = fake(live, reply(call("search_memory", 1, query="桂花乌龙茶")), {"content": "不用加糖。"})
    assert "不用加糖" in await live.router.handle(q("桂花乌龙茶应该怎么点"))
    before, after = client.await_args_list
    assert "先给一句简短结论" in str(before.args) and "习惯不加糖" not in str(before.args)
    assert "习惯不加糖" in after.args[0][-1]["content"]


async def test_owner_project_scope_does_not_follow_a_prefix_or_short_time_gap(live):
    project = live.memory.project("create", name="合成计划", keywords=["双螺旋"])
    with live.db.transaction() as c:
        live.memory._activate(c, live.memory._options(c), project, False)
    live.memory.record("create", text="项目内先看图表。", kind="procedure", project=project)
    client = fake(live, *({"content": "收到"} for _ in range(4)))
    for mid, text in enumerate(["继续说", "换个说法", "双螺旋的进展"], 71):
        await live.router.handle(q(text, mid))
    live.memory.project("switch", project=project)
    await live.router.handle(q("继续说", 74))
    assert ["项目内先看图表" in str(c.args) for c in client.await_args_list] == [False, False, True, True]


async def test_autonomous_active_project_is_not_changed_by_words_in_a_question(live):
    project = live.memory.project("create", name="嘉木", keywords=[])
    live.memory.record("create", text="先给概略。", kind="procedure", project=project)
    live.memory.project("switch", project=project)
    model = fake(live, {"content": "可以。"}, {"content": "不要。"})
    for mid, text in enumerate(["新建项目按钮的字太小吗", "按钮的字太小吗"], 86):
        await live.router.handle(q(text, mid))
    assert model.await_count == 2
    assert all("先给概略" in str(a.args) for a in model.await_args_list)


async def test_autonomous_private_working_turn_uses_real_grants_not_ddl_words(live):
    live.memory.record("create", text="用中文答。", kind="procedure")
    model = fake(live, {"content": "四个音节。"}, {"content": "可以。"})
    sender = AsyncMock(return_value={"message_id": 554})
    result = await live.route(q("「日程提醒」有几个音节", 440), sender)
    assert result.state == "sent"
    await live.router.handle(q("转成拼音呢", 441))
    history = model.await_args_list[-1].args[0][:-1]
    assert any("「日程提醒」有几个音节" in str(row) for row in history)
    assert any("四个音节" in str(row) for row in history)


async def test_autonomous_disabled_agent_cannot_fall_through_to_legacy_actions(live, monkeypatch):
    from packages.agent import entry

    legacy = AsyncMock(return_value="不应执行")
    monkeypatch.setattr(entry, "controls", legacy)
    live.db.set_state(agent_mode.NS, live.memory.scope, {"enabled": False, "revision": 3})
    assert "已关闭" in await live.router.handle(q("打开这个群的自动接话", 333))
    legacy.assert_not_awaited()
    live.router.chat.gpt_llm.complete_message.assert_not_awaited()


@pytest.mark.parametrize("typed,spoken", [
    ("", "不要联网，只看本地资料"),
    ("读一下校历", "别联网"),
    ("别联网", "帮我看一下今天的课表"),
])
async def test_explicit_owner_network_denial_applies_to_typed_or_spoken_message(live, typed, spoken):
    from packages.core.media import MediaRef, PreparedMedia

    req = q(typed, 381)
    req.attachments = (MediaRef("record", "local-voice"),)
    live.router.chat.media.prepare = AsyncMock(return_value=PreparedMedia(transcript=spoken))
    client = fake(live, reply(call("read_hub", 1, target="timetable")), {"content": "本轮没有联网。"})
    await live.router.handle(req)
    first = client.await_args_list[0]
    assert spoken in str(first.args[0]) and "本轮禁止联网" in str(first.args[0])
    assert not names(first) & {"read_hub", "search_public", "read_webpage"}
    site_reader.rpc.assert_not_awaited()
