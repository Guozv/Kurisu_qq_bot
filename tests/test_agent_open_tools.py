"""Owner-only model choice from a capability catalog, with zero live network or QQ calls."""

from datetime import datetime
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from packages.core import agent_registry, reasoning_policy, reasoning_turn
from packages.core.agent_metrics import ZONE
from packages.core.agent_registry import Tool, Turn
from packages.core.agent_runtime import batch
from packages.core.chatgpt_llm import _rate_limits

from test_admin_management import env as env
from test_agent_engine import agent as agent, q
from test_agent_runtime import call, fake, live as live, names, reply
from test_gpt_chat_backend import _completed_sse, _make_gpt_client
from test_hub_tool import hub as hub


def reader_call(func, idx, **args):
    item = call(func, idx)
    item["function"]["arguments"] = json.dumps(args, ensure_ascii=False)
    return item


async def test_identical_tool_schemas_across_unrelated_topics_and_no_mandatory_plan(live, monkeypatch):
    reasoning_policy.enable_tiering(live.settings, live.db)
    shortcut = Mock(side_effect=AssertionError("keyword shortcut"))
    monkeypatch.setattr(reasoning_turn, "shortcut", shortcut)
    texts = [
        "gpt下次重置什么时候",
        "今天天气",
        "深入分析这个例子",
        "聊聊天",
        "查一下我的课表和邮箱",
        "帮我翻译这段话",
        "查一下错别字",
        "翻译「不要联网」",
    ]
    answer = "例句里的「具备参赛资格」只是一种说法。"
    client = fake(live, *({"content": answer} for _ in texts))
    for i, text in enumerate(texts):
        assert answer in await live.router.handle(q(text, 300 + i))
    assert client.await_count == len(texts)
    first = client.await_args_list[0]
    assert {"read_gpt_usage", "read_tool", "discover_tools", reasoning_turn.DEEP_NAME} <= names(first)
    assert all(c.kwargs["tools"] == first.kwargs["tools"] for c in client.await_args_list)
    assert all(c.kwargs["tool_choice"] == "auto" for c in client.await_args_list)
    shortcut.assert_not_called()


async def test_new_read_is_directly_callable_and_traced_once(live, monkeypatch):
    run = AsyncMock(return_value=dict(ok=True, data="数据来自临时插件"))
    demo = Tool("plugin", "probe_a", "观测临时服务。", {"n": {"type": "integer"}}, ["n"], run)
    monkeypatch.setattr(agent_registry, "tools", lambda: [demo])
    selected = reader_call("read_tool", 1, name="probe_a", args={"n": 2})
    client = fake(live, reply(selected), {"content": "查到了。"})
    req = q("看看现在的情况")
    assert "查到了" in await live.router.handle(req)
    assert run.await_count == 1 and run.await_args.args[1] == {"n": 2}
    first, second = client.await_args_list
    assert "probe_a" not in names(first) and "probe_a(n)" in str(first.kwargs["tools"])
    assert "probe_a" in names(second)
    payload = second.args[0]
    assert payload[-2]["tool_calls"] == [selected] and selected["function"]["name"] == "read_tool"
    assert payload[-1]["tool_call_id"] == "call_1" and "临时插件" in payload[-1]["content"]
    (turn, _) = run.await_args.args
    assert turn.calls == 1 and turn.evidence["E1"][0] == "probe_a"
    assert turn.refs["traces"][0]["tool"] == "probe_a"
    # Loading the full schema does not invalidate the model’s earlier call form.
    repeated, offered = turn.resolve_calls([selected], second.kwargs["tools"])
    assert repeated[0]["function"]["name"] == "probe_a" and "probe_a" in offered


async def test_bad_arguments_load_schema_then_model_can_correct(live, monkeypatch):
    run = AsyncMock(return_value=dict(ok=True, data="查到"))
    tool = Tool("demo", "probe_b", "查数据", {"n": {"type": "integer"}}, ["n"], run)
    monkeypatch.setattr(agent_registry, "tools", lambda: [tool])
    client = fake(
        live,
        reply(reader_call("read_tool", 1, name="probe_b", args={"n": "错误"})),
        reply(call("probe_b", 2, n=7)),
        {"content": "查询成功"},
    )
    assert "查询成功" in await live.router.handle(q("随便看看"))
    followup = client.await_args_list[1]
    assert "probe_b" in names(followup) and not json.loads(followup.args[0][-1]["content"])["ok"]
    assert run.await_count == 1 and run.await_args.args[1] == {"n": 7}


async def test_indirect_read_cannot_bypass_permissions_or_execute_invalid_batch(live):
    run = AsyncMock(return_value=dict(ok=True))
    tools = [
        Tool("test", "allowed", "读取", {}, [], run),
        Tool("test", "private_write", "写入", {}, [], run, write=True),
        Tool("test", "emit", "返回文件", {}, [], run, exclusive=True),
        Tool("test", "external", "上网", {}, [], run, public=True),
    ]
    turn = Turn(live, q("别联网"), None, catalog=tools)
    specs = turn.specs()
    reader = next(s["function"] for s in specs if s["function"]["name"] == "read_tool")
    assert reader["parameters"]["properties"]["name"]["enum"] == ["allowed"]
    for bad in ["private_write", "emit", "read_tool", "external", "unknown", "discover_tools", "read_mail"]:
        raw = [reader_call("read_tool", 1, name="allowed"), reader_call("read_tool", 2, name=bad)]
        calls, offered = turn.resolve_calls(raw, specs)
        assert not any(r["ok"] for r in await batch(turn, None, calls, offered))
    for raw in ('{"name":"allowed","name":"allowed"}', '{"name":"allowed","args":[]}', "{}"):
        broken = reader_call("read_tool", 1)
        broken["function"]["arguments"] = raw
        calls, offered = turn.resolve_calls([broken], specs)
        assert not (await batch(turn, None, calls, offered))[0]["ok"]
    calls, offered = turn.resolve_calls([reader_call("read_tool", 1, name="allowed")], specs)
    turn.authorize = lambda: False
    assert not (await batch(turn, None, calls, offered))[0]["ok"]
    assert not turn.written
    run.assert_not_awaited()


async def test_quota_question_uses_only_current_response_headers_when_model_requests(live, tmp_path):
    reset = int(time.time()) + 7200
    expected = datetime.fromtimestamp(reset, ZONE).isoformat(timespec="seconds")
    requests = []

    def post(req):
        requests.append(json.loads(req.content))
        if len(requests) == 1:
            response = _completed_sse(tool_calls=[("quota_1", "read_gpt_usage", {})])
            response.headers.update(
                {
                    "x-codex-primary-window-minutes": "300",
                    "x-codex-primary-reset-at": str(reset),
                    "x-codex-primary-used-percent": "62.5",
                    "x-codex-secondary-reset-at": str(reset + 86400),
                    "x-secret": "excluded-header",
                }
            )
            return response
        return _completed_sse("已核对当前账号窗口。")

    client, _ = _make_gpt_client(tmp_path, post)
    live.router.chat.gpt_llm = client
    try:
        assert "已核对" in await live.router.handle(q("gpt下次重置什么时候"))
    finally:
        await client.close()
    assert len(requests) == 2
    assert "excluded-header" not in str(requests)
    output = next(i["output"] for i in requests[1]["input"] if i["type"] == "function_call_output")
    result = json.loads(output)["data"]
    assert len(result["windows"]) == 2
    assert result["windows"][0] == dict(
        window="primary", minutes=300, used_percent=62.5, reset_beijing=expected
    )
    assert result["local_background"]["requests"] == 0


async def test_notice_and_no_provider_deadline_are_distinct(live):
    latest = Mock(return_value="新功能公开上线")
    live.router.tibo = SimpleNamespace(latest=latest)
    live.db.set_state("features", "tibo", True)
    client = fake(
        live,
        reply(reader_call("read_tool", 1, name="read_tibo_notice"), call("read_gpt_usage", 2)),
        {"content": "公告提到新功能，没有可核实的重置时间。"},
    )
    assert "没有可核实" in await live.router.handle(q("看一下最近情况"))
    latest.assert_called_once_with()
    results = [json.loads(m["content"])["data"] for m in client.await_args.args[0] if m["role"] == "tool"]
    assert results[0]["notice"] == "新功能公开上线"
    assert results[1]["windows"] == [] and "不能推算" in results[1]["note"]


@pytest.mark.parametrize("bad", ["", "0", "-1", "nan", "999999999999999", "123.4", "secret", "2026-10-01"])
def test_invalid_reset_is_never_used(bad):
    assert _rate_limits({"x-codex-primary-reset-at": bad, "x-codex-secondary-reset-at": "1"}) == []


async def test_no_previous_request_windows_reused(live):
    client = fake(
        live,
        dict(
            reply(call("read_gpt_usage", 1)),
            rate_limits=[dict(window="primary", reset_at=int(time.time()) + 120)],
        ),
        reply(call("read_gpt_usage", 2)),
        {"content": "本次没有新的重置时间。"},
    )
    await live.router.handle(q("再核实一遍"))
    calls = [json.loads(m["content"])["data"] for m in client.await_args.args[0] if m["role"] == "tool"]
    assert len(calls[0]["windows"]) == 1 and not calls[1]["windows"]


async def test_explicit_plan_review_uses_source_not_topic_terms(live):
    from packages.agent import acceptance

    turn = Turn(live, q("核对申请条件"), None)
    turn.work = dict(title="核对申请条件", checks=["是否达标"])
    acceptance.observe(turn, "read_hub", dict(ok=True, data={"rows": ["数学分析，地点东九"]}))
    assert (await acceptance.verify(turn, dict(matches=[dict(step=1, ref="E1", quote="东九")])))["ok"]
    assert acceptance.level(turn) == 3
    review = acceptance.review_input(turn, "符合条件")
    assert "数学分析，地点东九" in str(review)
    assert acceptance.review_result(turn, {"content": '{"unsupported":[1]}'}) == [1]
    turn.work["checks"] = ["地点东九"]
    turn.verified = {1: ("E1", "地点东九")}
    assert acceptance.level(turn) == 2
    turn.work["risk"] = "independent"
    assert acceptance.level(turn) == 3


@pytest.mark.parametrize("text", ["先别联网", "禁止访问外网", "不要联网，帮我本地处理", "without web search"])
async def test_explicit_offline_only_blocks_network_capabilities(live, text):
    turn = Turn(live, q(text), None)
    offered = str(turn.specs())
    for name in ["read_hub", "read_mail", "run_mail_workflow", "search_public", "start_research"]:
        assert name not in offered and not turn.enabled(turn.catalog[name])
    for name in ["read_file", "list_ddl", "read_gpt_usage", "calculate"]:
        assert name in offered and turn.enabled(turn.catalog[name])
