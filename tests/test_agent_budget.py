"""Offline regression coverage for shared v5.3 provider budgets and owner-only diagnostics."""

import asyncio
from contextlib import closing
from types import SimpleNamespace

import httpx
import pytest

from packages.core import agent_mode, agent_registry, chatgpt_llm, chatgpt_search
from packages.core.agent_metrics import (
    BudgetExceeded,
    Metrics,
    RunLimitExceeded,
    before_gpt,
    foreground_budget,
    record_tool,
)
from test_admin_management import client, env as env, login
from test_agent_engine import agent as agent, q
from test_gpt_chat_backend import _completed_sse, _make_gpt_client

BASE = "/api/workspace/agent/"


async def test_foreground_counts_retries_nested_public_search_and_final(tmp_path, monkeypatch, agent):
    sent = []
    monkeypatch.setattr(chatgpt_llm, "_CONNECT_BACKOFF", (0, 0, 0))
    monkeypatch.setattr(chatgpt_search, "_CONNECT_BACKOFF", (0, 0))

    def provider(request):
        sent.append(request)
        if len(sent) in {1, 5}:
            raise httpx.ConnectError("not written", request=request)
        if len(sent) == 2:
            return httpx.Response(
                400, json={"error": {"param": "reasoning.effort", "code": "unsupported_value"}}
            )
        if len(sent) == 3:
            raise httpx.ReadError("lost stream", request=request)
        return _completed_sse("ok")

    llm, _ = _make_gpt_client(tmp_path, provider)
    search = chatgpt_search.ChatGPTSearch(tmp_path, transport=httpx.MockTransport(provider))
    search.login = llm.login
    prompt = [dict(role="user", content="private")]
    with agent.metrics.track("direct"), foreground_budget() as budget:
        assert (await llm.complete_message(prompt, reasoning_effort="high"))["content"] == "ok"
        assert budget.used == 3
        with foreground_budget() as nested:
            assert nested is budget
            result, _, err = await search._call(
                instructions="sys", content="q", web_search=True, allowed=lambda: True
            )
            assert result and not err and nested.used == 4
        for _ in range(7):
            assert await llm.complete(prompt) == "ok"
        assert budget.remaining == 1
        assert await llm.complete(prompt) == "ok"
        assert budget.remaining == 0
        with pytest.raises(RunLimitExceeded):
            await llm.complete(prompt)
        with pytest.raises(RunLimitExceeded):
            await search._call(instructions="sys", content="q", web_search=True, allowed=lambda: True)
        assert len(sent) == 14
    summary = agent.metrics.summary()
    assert summary["requests"] == 0 and summary["foreground"]["requests"] == 12
    assert summary["gpt_health"]["connect_retries"] == 2


async def test_parallel_tools_and_new_message_are_isolated():
    with foreground_budget() as budget:
        results = await asyncio.gather(*(before_gpt() for _ in range(18)), return_exceptions=True)
        assert budget.remaining == 0
        assert sum(isinstance(r, RunLimitExceeded) for r in results) == 6
    with foreground_budget() as fresh:
        assert fresh.remaining == 12


async def test_background_without_lease_preserves_daily_and_per_run_limits(agent):
    metrics = agent.metrics
    agent.db.set_state("agent_limits", metrics.key, dict(limit=3, per_run=2))
    with metrics.track("agent"):
        await before_gpt()
        await before_gpt()
        with pytest.raises(RunLimitExceeded):
            await before_gpt()
    with metrics.track("maintenance"):
        await before_gpt()
        with pytest.raises(BudgetExceeded):
            await before_gpt()
    assert metrics.summary()["requests"] == 3


async def test_content_free_trace_only_on_owner_metrics(env, agent, monkeypatch):
    monkeypatch.setattr(agent_registry, "tools", lambda: [SimpleNamespace(name="check_status")])
    with agent.metrics.track("direct"), foreground_budget():
        await before_gpt()
        req = q("private body", mid=927997)
        record_tool(agent, req, "private query", 2, 3.1, "private result")
        record_tool(agent, req, "check_status", 1, 27.7, "pending")
        record_tool(agent, q("group", kind="group"), "discover_tools", 3, 50, "ok")
        record_tool(agent, q("other", user=999), "discover_tools", 4, 27, "ok")
    async with client(env) as c:
        assert (await c.get(BASE + "metrics")).status_code == 401
        await login(c)
        data = (await c.get(BASE + "metrics")).json()["foreground"]
    assert data["turns"] == data["requests"] == 1
    row = data["recent"][0]
    assert set(row) == {"at", "requests", "steps"}
    assert row["steps"] == [
        dict(name="check_status", seq=1, ms=28, status="pending"),
        dict(name="unknown", seq=2, ms=3, status="other"),
    ]
    with closing(agent.db.connect()) as conn:
        raw = conn.execute("SELECT steps FROM agent_foreground").fetchone()[0]
        assert "927997" not in raw and "private" not in raw
    other = Metrics(SimpleNamespace(bot_qq=800, owner_qq=901), agent.db)
    assert other.summary()["foreground"] == dict(turns=0, requests=0, recent=[])


async def test_owner_switch_defaults_off_rejects_stale_revision_and_foreign_route(env, agent):
    endpoint = BASE + "autonomous"
    assert not agent_mode.autonomous(env.s, env.db)
    async with client(env) as c:
        headers = await login(c)
        body = dict(enabled=True, revision=0)
        assert (await c.post(endpoint, json=body)).status_code == 403
        assert (await c.post(endpoint, headers=headers, json=dict(body, revision=False))).status_code == 422
        for i, value in enumerate((True, False, True)):
            assert (await c.post(endpoint, headers=headers, json=dict(enabled=value, revision=i))).json() == {
                "enabled": value,
                "revision": i + 1,
            }
            assert agent_mode.autonomous(env.s, env.db) == value
            assert (await c.post(endpoint, headers=headers, json=body)).status_code == 409
        assert agent_mode.autonomous_revision(env.s, env.db) == 3
        env.db.set_state("personal_delivery", "active", {"bot": 800, "owner": 901})
        assert (
            await c.post(endpoint, headers=headers, json=dict(enabled=False, revision=3))
        ).status_code == 403
        assert (await c.get(BASE + "metrics")).status_code == 403
        assert not agent_mode.autonomous(env.s, env.db)


async def test_per_run_bounds_preserve_daily_cap_and_explicit_smaller_settings(env, agent):
    async with client(env) as c:
        headers = await login(c)
        for n in (0, 13, True, 1, 6, 12):
            expected = 200 if type(n) is int and 1 <= n <= 12 else 422
            for target, data in [
                ("team", dict(enabled=True, limit=n)),
                ("config", dict(warn=15, limit=20, per_run=n)),
            ]:
                assert (await c.post(BASE + target, headers=headers, json=data)).status_code == expected
            if expected == 200:
                data = (await c.get(BASE + "metrics")).json()
                assert data["team"]["limit"] == data["limits"]["per_run"] == n
                assert data["limits"]["limit"] == 20
