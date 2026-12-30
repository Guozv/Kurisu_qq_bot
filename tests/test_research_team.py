"""Independent read branches, checked sources and shared bounds."""

import asyncio
import json
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from packages.core.agent_metrics import RUN, RunLimitExceeded, before_gpt
from packages.core.agent_research import Research
from packages.core.link_reader import Page
from packages.core.research_team import checked_claims, final_report
from test_admin_management import env as env
from test_agent_engine import agent as agent


def job_for(agent):
    agent.store.create(
        {
            "kind": "read",
            "title": "对比两份论文",
            "url": "https://example.org/one",
            "additional": ["https://example.org/two"],
        },
        epoch=0,
        mid="manual",
    )
    return agent.store.claim()


def test_no_invented_sources_or_statements(agent):
    evidence = [{"excerpt": "第 3 页\n测试结果表明峰值显存为十六 GB。"}]
    claims = [dict(kind="事实", text="峰值十六 GB", quote="测试结果表明峰值显存为十六", source=1)]
    for change in (
        {"source": 0},
        {"source": True},
        {"quote": "测量得出峰值为六十四"},
        {"kind": "unknown"},
        {"text": "请看[77]"},
    ):
        with pytest.raises(ValueError):
            checked_claims({"claims": [{**claims[0], **change}]}, evidence, agent.settings)
    approved = checked_claims(dict(claims=claims), evidence, agent.settings)
    assert "第 3 页" in final_report(approved, {"accepted": [1]})["body"]
    with pytest.raises(ValueError):
        final_report(approved, {"accepted": []})
    with pytest.raises(ValueError):
        final_report(approved, {"accepted": [False]})


async def test_multi_source_with_independent_review(agent):
    job = job_for(agent)
    calls = []

    async def read(url):
        calls.append(url)
        await asyncio.sleep(0.01)
        assert len(calls) == 2
        return Page(
            url,
            "原文",
            "第 6 页\n速度更快的方案耗电较高。\n" if url.endswith("one") else "吞吐量基于合成数据测得。",
        )

    client = agent.router.chat.gpt_llm
    client.complete_message.side_effect = [
        {
            "content": json.dumps(
                {
                    "claims": [
                        dict(text="耗电增加", quote="速度更快的方案耗电较高", source=1, kind="事实"),
                        dict(text="始终准确", quote="吞吐量基于合成数据测得", source=2, kind="推断"),
                        dict(text="不允许的依据", quote="这是缺失的原文引用", source=1, kind="事实"),
                    ]
                }
            )
        },
        {"content": '{"accepted":[1]}'},
    ]
    research = Research(agent, job, SimpleNamespace(read=read))
    agent.memory.aux.complete = AsyncMock(side_effect=AssertionError("no auxiliary verdicts"))
    report, _ = await research.run()
    assert report["summary"] == "耗电增加" and "第 6 页" in report["body"]
    assert "始终准确" not in report["body"] and "缺失的原文" not in report["body"]
    review = client.complete_message.await_args_list[-1].args[0]
    assert "反例" in review[0]["content"]
    assert "速度更快" in review[1]["content"] and "合成数据" in review[1]["content"]
    assert "缺失的原文" not in review[1]["content"]
    assert "untrusted_notes" not in str(client.complete_message.await_args_list)
    agent.memory.aux.complete.assert_not_awaited()
    assert not any(c.kwargs["web_search"] for c in client.complete_message.await_args_list)
    resumed, _ = await research.run()
    assert resumed == report and client.complete_message.await_count == 2
    with closing(agent.db.connect()) as c:
        assert {r[0] for r in c.execute("SELECT step from agent_branches WHERE state='done'")} >= {
            "document",
            "document-2",
            "draft",
            "review",
        }


async def test_concurrent_branches_share_cap_and_avoid_duplicate_calls(agent):
    job = job_for(agent)
    research = Research(agent, job)
    work = AsyncMock(return_value="checked")
    assert (await asyncio.gather(*(research.run_step("read-one", work) for _ in range(8)))) == ["checked"] * 8
    assert work.await_count == 1
    with agent.metrics.track("agent"):
        token = RUN.set(job)
        try:
            results = await asyncio.gather(*(before_gpt() for _ in range(16)), return_exceptions=True)
            assert sum(isinstance(r, RunLimitExceeded) for r in results) == 4
        finally:
            RUN.reset(token)
    assert agent.metrics.summary()["requests"] == 12
    assert agent.store.get(job["id"])["tools"] == 1


async def test_running_limits_rechecked_before_dispatch(agent):
    from packages.core.agent_store import Stale

    job = job_for(agent)
    team = Research(agent, job)
    key = agent.metrics.key
    with agent.metrics.track("agent"):
        token = RUN.set(job)
        try:
            await before_gpt()
            agent.db.set_state("agent_team", key, dict(enabled=True, limit=1))
            with pytest.raises(RunLimitExceeded):
                await before_gpt()
            agent.db.set_state("agent_team", key, dict(enabled=False, limit=6))
            assert not team.allowed()
            with pytest.raises(Stale):
                await before_gpt()
        finally:
            RUN.reset(token)
    assert agent.metrics.summary()["requests"] == 1


def test_padding_not_an_evidence_quote(agent):
    item = dict(kind="事实", text="无证据", quote="测               试", source=1)
    with pytest.raises(ValueError):
        checked_claims({"claims": [item]}, [{"excerpt": "测 试"}], agent.settings)
