"""Routing at real owner and group call sites, using only synthetic data and stub transports."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.chat import history
from packages.core import agent_runtime, agent_web, group_context, private_hybrid, profile_dialogue
from packages.core.hybrid import UnsafePayload
from test_admin_management import env as env
from test_agent_engine import agent as agent, q
from test_agent_runtime import call, fake, live as live, reply
from test_group_summaries import app as app, save, SECOND
from test_hub_tool import hub as hub
from test_private_memory import pm as pm


async def test_agent_binds_public_search_separately_from_private_turn(live, monkeypatch):
    calls = []

    def bind(client, task, *, scope):
        calls.append((task, scope))
        return client

    monkeypatch.setattr(agent_runtime, "bind", bind)
    monkeypatch.setattr(agent_web, "bind", bind)
    live.settings.websearch_auto = True
    live.db.set_state("features", "websearch", True)
    provider = fake(
        live,
        reply(call("search_public", 1, query="武汉天气")),
        {"web_search_used": True, "content": "多云", "web_sources": []},
        {"content": "多云"},
    )
    assert "多云" in await live.router.handle(q("查武汉天气"))
    assert [("private.agent", "private"), ("private.web", "private"), ("private.agent", "private")] == calls
    public = provider.await_args_list[1]
    assert public.kwargs["web_search"] and public.args[0][-1]["content"] == "武汉天气"


async def test_member_summary_uses_actual_group_for_both_delivery_paths(app, monkeypatch):
    calls = []

    def bind(client, task, *, gid):
        calls.append((task, gid))
        return client

    monkeypatch.setattr(group_context, "bind", bind)
    for i in range(5):
        await save(app, f"旧消息{i}")
    await app.chat.group_summaries.tick()
    app.chat.group_summaries = None
    await save(app, "第二群旧消息", scope=SECOND)
    await save(app, "第二群新消息", scope=SECOND)
    assert calls == [("memory.member_summary", 101), ("memory.member_summary", 102)]
    for sent in app.llm.complete.await_args_list:
        assert "同名同学" not in str(sent)
        assert sent.kwargs["model"] == "summary-only"


async def test_private_summary_routes_only_owner_after_filtering(pm, monkeypatch):
    original = SimpleNamespace(complete=AsyncMock(return_value="other"))
    selected = SimpleNamespace(complete=AsyncMock(return_value="owner"))
    calls = []

    def bind(client, task, *, scope):
        calls.append((task, scope))
        return selected

    monkeypatch.setattr(history, "bind", bind)
    app = SimpleNamespace(settings=pm.s, db=pm.db, _owner_agent=lambda *args: False)
    older = [
        {"role": "user", "content": "普通内容"},
        {"role": "assistant", "content": "私人工具记录", "agent_private": True},
        {"role": "user", "content": "待办详情", "ddl_private": True},
    ]
    for user, expected in ((900, "owner"), (901, "other")):
        scope = SimpleNamespace(target_id=user, key=f"800:private:{user}")
        assert await history._private_summary(app, scope, user, older, [], original, "") == expected
    assert calls == [("memory.private_summary", "private")]
    sent = selected.complete.await_args.args[0][-1]["content"]
    assert "普通内容" in sent and "私人工具记录" not in sent and "待办详情" not in sent


async def test_group_profile_binding_cannot_capture_owners_private_query(env, monkeypatch):
    original = SimpleNamespace(configured=True, complete=AsyncMock(return_value='{"action":"none"}'))
    group = SimpleNamespace(complete=AsyncMock(return_value='{"action":"none"}'))
    calls = []

    def bind(client, task, *, gid):
        calls.append((task, gid))
        return group

    monkeypatch.setattr(profile_dialogue, "bind", bind)
    env.router.llm = original
    await profile_dialogue.handle_profile_request(env.router, q("私下核对 101 群的登记信息"))
    await profile_dialogue.handle_profile_request(env.router, q("核对本群登记信息", 45, kind="group"))
    assert calls == [("memory.profile", 101)]
    assert "私下核对" in str(original.complete.await_args)
    assert "私下核对" not in str(group.complete.await_args)
    assert "本群登记信息" in str(group.complete.await_args)


async def test_no_aux_binding_without_ticket_and_no_cross_route_fallback(pm, monkeypatch):
    aux = pm.m.aux
    calls = []
    received = []
    active = [True]

    async def request(key, call, messages, *, trace):
        received.append((key, messages, trace["allowed"]()))
        answer = call.decode(json.dumps({"items": [{"index": 0, "text": "原文"}]}))
        active[0] = False
        return answer, "", 0.01, (8, 2)

    def bind(client, task, *, scope):
        calls.append((task, scope))
        return SimpleNamespace(_request=request)

    monkeypatch.setattr(private_hybrid, "bind", bind)
    assert aux.offer("memory", ["原文"], allowed=lambda: True) is None
    pm.m.configure({"private_qwen": True})
    assert aux.offer("memory", ["原文"], allowed=lambda: False) is None
    assert aux.offer("memory", ["密钥=secret"], allowed=lambda: True) is None
    assert not calls
    try:
        held = aux.offer("memory", ["原文 owner@example.test"], allowed=lambda: active[0])
        assert await held.wait() == []
        assert calls == [("private.aux.memory", "private")]
        assert len(received) == 1
        key, messages, authorized = received[0]
        assert key == "private_memory" and authorized
        sent = messages[-1]["content"]
        assert "原文" in sent and "example.test" not in sent
        assert not pm.requests and not pm.llm.complete.called
    finally:
        await pm.hybrid.close()


@pytest.mark.parametrize("task, expected", [("memory", "private.memory_item"), ("file", "private.aux.file")])
async def test_compatibility_requests_never_take_the_batch_route(pm, monkeypatch, task, expected):
    calls = []
    selected = SimpleNamespace(complete=AsyncMock(return_value="摘要"))

    def bind(client, name, *, scope):
        calls.append((name, scope))
        return selected

    monkeypatch.setattr(private_hybrid, "bind", bind)
    pm.m.configure({"private_qwen": True})
    try:
        with pytest.raises(UnsafePayload):
            await pm.m.aux.complete(task, "整理", "密码=secret", use_qwen=False)
        assert not calls
        assert await pm.m.aux.complete(task, "整理", "正文 owner@example.test", use_qwen=False) == "摘要"
        assert calls == [(expected, "private")]
        assert "example.test" not in str(selected.complete.await_args)
        assert not pm.requests and not pm.llm.complete.called
    finally:
        await pm.hybrid.close()
