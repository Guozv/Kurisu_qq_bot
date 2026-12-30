"""Exercise autonomous observations with synthetic sources and no external services."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from packages.agent.evidence import consult
from packages.core import chatgpt_llm, goal_tools, patrol_run
from packages.core.agent_store import Stale
from test_admin_management import env as env
from test_agent_engine import agent as agent
from test_goal_runner import notice, owner as owner, rows, start
from test_goal_tools import DDL, GMAIL, SITE
from test_patrol_reliability import page


def request(item=1, **other):
    return {
        "id": "ctx",
        "type": "function",
        "function": {"name": "read_evidence", "arguments": json.dumps(dict(item=item, **other))},
    }


def reply(**data):
    return {"content": json.dumps(data, ensure_ascii=False)}


def client(app):
    return app.router.chat.gpt_llm.complete_message


def staged_read(monkeypatch):
    calls = []

    async def read(app, g, i, source, previous, allowed, ask):
        assert allowed()
        calls.append(i)
        return ([dict(notice(), source=0, kind="site")] if i == 0 else []), {}

    monkeypatch.setattr(goal_tools, "read", read)
    return calls


async def test_goal_replans_from_verified_counts_once_without_exposing_selectors(owner, monkeypatch):
    calls = staged_read(monkeypatch)
    start(owner, SITE, GMAIL, DDL)
    gpt = client(owner)
    gpt.return_value = reply(indexes=[2])
    await owner.goal_once()
    assert calls == [0, 2, 1]
    gpt.assert_awaited_once()
    payload = json.loads(gpt.await_args.args[0][1]["content"])
    assert payload["observed"][0]["index"] == 0
    assert payload["observed"][0]["deadlines"] == 1
    assert [s["index"] for s in payload["tools"]] == [1, 2]
    assert all(token not in str(payload) for token in ("私有正文", SITE["account"], "alice@example.com"))
    assert not gpt.await_args.kwargs["web_search"]
    steps = rows(owner, "SELECT result FROM agent_steps WHERE step='adjust'")
    assert json.loads(steps[0]["result"])["indexes"] == [2]
    assert rows(owner, "SELECT replans FROM agent_goal_runs") == [{"replans": 1}]
    assert not rows(owner, "SELECT * FROM ddl_reminders")


async def test_goal_ignores_echoed_reads_then_skips_replanning_on_identical_evidence(owner, monkeypatch):
    calls = staged_read(monkeypatch)
    gid = start(owner, SITE, GMAIL, DDL)
    gpt = client(owner)
    gpt.return_value = reply(indexes=[0, 2, 1])
    await owner.goal_once()
    assert calls == [0, 2, 1]
    owner.goals.control(gid, 1, "check")
    await owner.goal_once()
    assert sorted(calls[3:]) == [0, 1, 2]
    gpt.assert_awaited_once()


async def test_goal_carries_forward_priority_without_repeating_the_call(owner, monkeypatch):
    reads = AsyncMock(return_value=([], {}))
    monkeypatch.setattr(goal_tools, "read", reads)
    gid = start(owner, dict(kind="web", target="https://example.org/a"), DDL)
    client(owner).return_value = reply(indexes=[1])
    await owner.goal_once()
    owner.goals.control(gid, 1, "check")
    await owner.goal_once()
    assert [call.args[2] for call in reads.await_args_list] == [1, 0, 1, 0]
    client(owner).assert_awaited_once()


async def test_goal_reuses_adjustment_after_interruption(owner, monkeypatch):
    start(owner, SITE, GMAIL, DDL)
    client(owner).return_value = reply(indexes=[2])
    read = AsyncMock(
        side_effect=[
            ([dict(notice(), source=0, kind="site")], {}),
            asyncio.CancelledError(),
            ([], {}),
            ([], {}),
        ]
    )
    monkeypatch.setattr(goal_tools, "read", read)
    with pytest.raises(asyncio.CancelledError):
        await owner.goal_once()
    owner.now += 100
    await owner.goal_once()
    assert [call.args[2] for call in read.await_args_list] == [0, 2, 2, 1]
    client(owner).assert_awaited_once()
    assert not rows(owner, "SELECT * FROM agent_goal_stage")


async def test_goal_preserves_remaining_search_budget(owner, monkeypatch):
    source = dict(kind="search", target="open source news")
    start(owner, SITE, source, DDL)
    owner.db.set_state("agent_limits", owner.metrics.key, {"per_run": 1})
    calls = staged_read(monkeypatch)
    await owner.goal_once()
    assert calls == [0, 1, 2]
    client(owner).assert_not_awaited()


async def test_goal_rejects_unknown_source(owner, monkeypatch):
    calls = staged_read(monkeypatch)
    gid = start(owner, SITE, GMAIL, DDL)
    client(owner).return_value = reply(indexes=[0, 99])
    await owner.goal_once()
    assert calls == [0]
    assert owner.goals.detail(gid)["state"] == "paused"


def web_changes(agent, monkeypatch):
    old = dict(page(1), text="读书会专场\n旧会场")
    new = dict(old, text="读书会专场\n新会场")
    spec = dict(mode="watch", title="检查场地变化", sources=[dict(kind="web", target=old["url"])])
    before = {"0": patrol_run.compare(None, [old], "web")[1]}
    monkeypatch.setattr(patrol_run, "read", AsyncMock(return_value=[new]))

    def allowed():
        return True

    return patrol_run.inspect_sources(
        agent, spec, allowed=allowed, ask=patrol_run.model(agent, allowed), nonce="test", previous=before
    )


async def test_patrol_reads_surrounding_text_only_when_needed(agent, monkeypatch):
    gpt = client(agent)
    gpt.side_effect = [
        {"tool_calls": [request(query="新会场")]},
        reply(matched=True, answer="场地变更 [1]", ignored=[]),
    ]
    result = await web_changes(agent, monkeypatch)
    assert "场地变更" in result["answer"] and not result["pending"]
    first, second = gpt.await_args_list
    assert "读书会专场" not in first.args[0][1]["content"]
    assert "新会场" in first.args[0][1]["content"] and first.kwargs["tool_choice"] == "auto"
    assert "tools" not in second.kwargs
    assert not first.kwargs["web_search"] and not second.kwargs["web_search"]
    assert second.args[0][-1]["role"] == "tool" and second.args[0][-1]["tool_call_id"] == "ctx"
    extra = json.loads(second.args[0][-1]["content"])["text"]
    assert "读书会专场" in extra and "旧会场" not in extra
    assert "读书会专场" not in str(result)


async def test_patrol_rejects_new_url_and_keeps_change_pending(agent, monkeypatch):
    gpt = client(agent)
    gpt.return_value = {"tool_calls": [request(query="会场", url="https://example.org/elsewhere")]}
    result = await web_changes(agent, monkeypatch)
    assert not result["answer"] and result["pending"] == 1 and result["failed"]
    assert "读书会专场" not in str(result)
    gpt.assert_awaited_once()


async def test_mail_without_action_words_is_analyzed(agent):
    gpt = client(agent)
    gpt.return_value = reply(summary="作品已被接收", drafts=[])
    result = await agent.process_mail("收件时间 2030-01-01\n主题 结果\n本组已接收你的作品。", False)
    assert result == dict(summary="作品已被接收", drafts=[])
    gpt.assert_awaited_once()
    assert not gpt.await_args.kwargs["web_search"] and "tools" not in gpt.await_args.kwargs


async def test_mail_can_find_a_date_outside_the_initial_excerpts_but_not_invent_one(agent):
    gpt = client(agent)
    quote = "论坛签到截止 2030年04月12日 10:00"
    hidden = "研讨会截止 2030年04月11日 11:00"
    text = (
        "收到 2030-01-01\n主题 论坛\n"
        + "前文" * 2000
        + "\n"
        + hidden
        + "\n"
        + "中段" * 1800
        + "\n"
        + quote
        + "\n"
        + ("次要信息" * 250 + "\n改期后请在周四前提交材料\n") * 24
    )
    gpt.side_effect = [
        {"tool_calls": [request(query="论坛")]},
        reply(
            summary="查看论坛时间",
            drafts=[
                dict(title="签到", evidence=quote, due="2030-04-12 10:00"),
                dict(title="未看到的内容", evidence=hidden, due="2030-04-11 11:00"),
                dict(title="虚构", evidence="论坛签到改为明天上午", due="2030-04-13 10:00"),
            ],
        ),
    ]
    result = await agent.process_mail(text, False)
    first, second = gpt.await_args_list
    assert "论坛签到" not in first.args[0][1]["content"]
    assert "论坛签到" in second.args[0][-1]["content"]
    assert "研讨会" not in str(second.args)
    assert [d["evidence"] for d in result["drafts"]] == [quote]


async def test_read_evidence_round_trips_calls_by_id_in_gpt_adapter(agent):
    calls = [request(offset=7), dict(request(query="末尾"), id="end"), dict(request(query="没有"), id="miss")]
    gpt = client(agent)
    gpt.side_effect = [{"tool_calls": calls}, reply(summary="已核实", drafts=[])]
    result = await agent.process_mail("时间\n主题\n" + "正文" * 3000 + "末尾", False)
    assert result["summary"] == "已核实"
    first, second = gpt.await_args_list
    tools, mode = chatgpt_llm._to_responses_tools(first.kwargs["tools"], first.kwargs["tool_choice"])
    assert mode == "auto" and [tool["name"] for tool in tools] == ["read_evidence"]
    _, items = chatgpt_llm._to_responses_input(second.args[0])
    outputs = [entry for entry in items if entry["type"] == "function_call_output"]
    assert [entry["call_id"] for entry in outputs] == ["ctx", "end", "miss"]
    excerpts = [json.loads(entry["output"]) for entry in outputs]
    assert excerpts[0]["offset"] == 7 and len(excerpts[0]["text"]) == 2200
    assert excerpts[1]["text"].endswith("末尾") and not excerpts[2]["found"]


async def test_mail_cannot_continue_after_revocation(agent, monkeypatch):
    enabled = True

    async def revoke(*args, **kwargs):
        nonlocal enabled
        enabled = False
        return {"tool_calls": [request(offset=0)]}

    monkeypatch.setattr("apps.qqbot.personal.can_process", lambda: enabled)
    client(agent).side_effect = revoke
    assert await agent.process_mail("时间\n标题\n" + "邮件正文" * 1400, False) == {}
    client(agent).assert_awaited_once()


@pytest.mark.parametrize(
    "args",
    [
        [request(item=True, query="文本")],
        [request(item=2, query="文本")],
        [request(offset=-1)],
        [request(offset=1, query="文本")],
        [request(offset=0), request(offset=1)],
        [dict(request(offset=0), id=str(i)) for i in range(4)],
    ],
)
async def test_invalid_lookups_do_not_submit_a_second_request(agent, args):
    ask = AsyncMock(return_value={"tool_calls": args})
    with pytest.raises(ValueError):
        await consult(agent, ask, lambda: True, "任务", {}, {1: "文本"})
    ask.assert_awaited_once()


@pytest.mark.parametrize("cap", ["per_run", "limit"])
async def test_last_budget_slot_is_reserved_for_a_direct_result(agent, cap):
    agent.db.set_state("agent_limits", agent.metrics.key, {cap: 1})
    ask = AsyncMock(return_value=reply(summary="可直接判断"))
    final, extra = await consult(agent, ask, lambda: True, "任务", {}, {1: "文本"})
    assert not extra and not ask.await_args.kwargs
    assert final == reply(summary="可直接判断")
    with pytest.raises(Stale):
        await consult(agent, ask, lambda: False, "任务", {}, {1: "文本"})
    ask.assert_awaited_once()
