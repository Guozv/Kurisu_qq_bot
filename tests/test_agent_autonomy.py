"""New autonomy stays within owner-approved reads. No live transport, model or files."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
import json

import pytest

from packages.core import workflow_private
from packages.core.agent_registry import Turn
from packages.core.agent_research import Research
from packages.core.link_reader import Page
from test_admin_management import env as env
from test_workflow import agent as agent, q, claim, select, scripted, reply, start
from test_workflow_private import document, result


def spec_names(turn):
    return {t["function"]["name"] for t in turn.specs()}


async def test_request_local_directory_and_precise_discovery(agent):
    turn = Turn(agent, q("看一下我的文件"), None)
    discovery = next(t for t in turn.specs() if t["function"]["name"] == "discover_tools")
    assert "read_file" in discovery["function"]["description"]
    assert not {"read_file", "run_document"} & spec_names(turn)
    result = await turn.discover({"names": ["read_file"]})
    assert result == {"ok": True, "tools": ["read_file"]}
    assert "read_file" in spec_names(turn) and "run_document" not in spec_names(turn)
    assert "read_file" not in spec_names(Turn(agent, q("另一轮"), None))
    offline = Turn(agent, q("不要联网"), None)
    assert not (await offline.discover({"names": ["read_mail", "read_file"]}))["ok"]
    assert "read_file" not in spec_names(offline)
    assert not (await turn.discover({}))["ok"]


def request(key, **data):
    response = select(key)
    response["tool_calls"][0]["function"]["arguments"] = json.dumps(data, ensure_ascii=False)
    return response


async def test_documents_can_drive_next_query_and_be_reopened(agent, monkeypatch):
    for i in range(3):
        await document(agent, f"d{i}.txt", f"这是第{i}份文档的正文说明".encode())
    notes = ["实验课要求见附录第六章", "第二份要求为十五小时", "第一份要求为二十小时"]
    lookup = AsyncMock(
        side_effect=[
            [{"title": f"文件 #{i}", "excerpt": t, "url": ""}] for i, t in zip((1, 2, 1), notes, strict=True)
        ]
    )
    monkeypatch.setattr(workflow_private, "doc_evidence", lookup)
    model = scripted(
        agent,
        [
            select("document_1"),
            request("document_2", query="实验课"),
            request("document_1", query="第六章"),
            reply(claims=[claim(i, notes[i - 1], notes[i - 1]) for i in (2, 3)]),
            reply(accepted=[1, 2]),
        ],
    )
    job = await start(agent, "比较文件 #1 和 #2 的实验要求")
    await agent.run(job)
    assert agent.store.get(job["id"])["state"] == "done"
    assert notes[0] in model.await_args_list[1].args[0][1]["content"]
    assert model.await_args_list[2].kwargs["tool_choice"] == "auto"
    assert [x.args[1]["id"] for x in lookup.await_args_list] == [1, 2, 1]
    assert lookup.await_args.args[-1] == "第六章"
    assert notes[-1] in result(agent, job)[1]
    assert not any(c.kwargs["web_search"] for c in model.await_args_list)


@pytest.mark.parametrize("team", [True, False])
async def test_adaptive_research_reuses_evidence_and_only_original_search(agent, team):
    goal = "交叉核验芯片" if team else "查询芯片"
    agent.store.create(
        dict(kind="research", title=goal, query="芯片性能", depth="team" if team else "standard"),
        epoch=0,
        mid="lookup",
    )
    job = agent.store.claim()
    client = agent.router.chat.gpt_llm.complete_message
    first, second = "https://example.org/one", "https://example.org/two"
    quote = "测量得出峰值为三十二单位"
    responses = [
        dict(web_search_used=True, web_sources=[dict(url=first)]),
        request("find_more_sources"),
        dict(web_search_used=True, web_sources=[dict(url=first), dict(url=second)]),
    ]
    if team:
        responses += [reply(claims=[claim(2, quote, quote)]), reply(accepted=[1])]
    else:
        responses += [reply(summary="已查到结果", body="补充材料为依据[2]")]
    client.side_effect = responses
    read = AsyncMock(side_effect=[Page(first, "甲", "外部网页文字不得用作查询"), Page(second, "乙", quote)])
    work = Research(agent, job, SimpleNamespace(read=read))
    report, _ = await work.run()
    assert [row["url"] for row in report["sources"]] == [first, second]
    assert "[2]" in report["body"]
    assert client.await_args_list[1].kwargs["tool_choice"] == "auto"
    searches = [x for x in client.await_args_list if x.kwargs["web_search"]]
    assert len(searches) == 2 and all(x.args[0][-1]["content"] == "芯片性能" for x in searches)
    resumed = Research(agent, job, SimpleNamespace(read=read))
    replay, _ = await resumed.run()
    assert replay["body"] == report["body"]
    assert read.await_count == 2 and client.await_count == len(responses)


@pytest.mark.parametrize("limit", [2, 12])
async def test_single_sufficient_source_has_no_added_planner_call(agent, limit):
    agent.db.set_state("agent_limits", agent.metrics.key, {"per_run": limit})
    agent.store.create(dict(kind="research", title="查资料", query="芯片性能"), epoch=0, mid="lookup")
    job = agent.store.claim()
    url = "https://example.org/one"
    client = agent.router.chat.gpt_llm.complete_message
    client.side_effect = [
        dict(web_search_used=True, web_sources=[dict(url=url)]),
        reply(summary="已核实", body="已核实结果[1]"),
    ]
    read = AsyncMock(return_value=Page(url, "公告", "有完整的公告"))
    report, _ = await Research(agent, job, SimpleNamespace(read=read)).run()
    assert report["body"].startswith("已核实结果")
    assert client.await_count == 2 and read.await_count == 1
    assert bool(client.await_args.kwargs.get("tools")) == (limit > 2)


async def test_model_cannot_supply_new_url_via_expansion(agent):
    agent.store.create(dict(kind="research", title="查资料", query="芯片性能"), epoch=0, mid="lookup")
    job = agent.store.claim()
    url = "https://example.org/one"
    client = agent.router.chat.gpt_llm.complete_message
    client.side_effect = [
        dict(web_search_used=True, web_sources=[dict(url=url)]),
        request("find_more_sources", url="https://other.example.org/"),
        reply(summary="没有补查", body="受限于首份资料[1]"),
    ]
    read = AsyncMock(return_value=Page(url, "甲", "公告"))
    await Research(agent, job, SimpleNamespace(read=read)).run()
    assert read.await_count == 1
    assert sum(c.kwargs["web_search"] for c in client.await_args_list) == 1


@pytest.mark.parametrize("depth", ["team", "standard"])
async def test_model_selects_review_strategy_with_legacy_compatibility(agent, depth):
    from packages.core import agent_mode
    from packages.core.research_team import complex_goal
    from test_agent_actions import call

    agent.db.set_state(agent_mode.AUTONOMOUS_NS, agent.memory.scope, dict(enabled=True, revision=4))
    text = "查一下芯片性能" if depth == "team" else "比较芯片性能"
    response = await call(agent, q(text), "start_research", query="芯片性能", depth=depth)
    assert response["ok"], response
    job = agent.store.claim()
    assert Research(agent, job).parallel == (depth == "team")
    assert not complex_goal({"title": "对比参数", "kind": "research"})
    assert complex_goal({"title": "读记录", "kind": "read", "additional": ["a"], "depth": "standard"})


async def test_daily_cap_reserves_the_last_answer(agent):
    from packages.core.agent_metrics import today

    agent.db.set_state("agent_limits", agent.metrics.key, {"limit": 10})
    agent.store.create(dict(kind="research", title="看资料", query="芯片性能"), epoch=0, mid="daily")
    job = agent.store.claim()
    with agent.db.transaction() as c:
        c.execute("INSERT INTO agent_usage VALUES(?,?,?,?)", (*agent.store.scope, today(), 9))
    work = Research(agent, job)
    work._expand = 0
    client = agent.router.chat.gpt_llm.complete_message
    client.return_value = {"content": "summary"}
    await work.draft_request("test", "existing evidence")
    assert "tools" not in client.await_args.kwargs


async def test_unauthorized_or_duplicate_document_read_never_runs(agent, monkeypatch):
    for i in range(3):
        await document(agent, f"doc{i}.txt", "文档有且仅有测试资料".encode())
    text = "第一部分只用于核验资料"
    read = AsyncMock(return_value=[dict(title="文档", excerpt=text, url="")])
    monkeypatch.setattr(workflow_private, "doc_evidence", read)
    invalid = request("document_3", query="无权读取的文件")
    invalid["tool_calls"].extend(request("document_1", query="")["tool_calls"])
    scripted(
        agent,
        [
            select("document_1", "document_2"),
            invalid,
            reply(claims=[claim(i, text, text) for i in (1, 2)]),
            reply(accepted=[1, 2]),
        ],
    )
    job = await start(agent, "比较文件 #1 和 #2 的实验要求")
    await agent.run(job)
    assert agent.store.get(job["id"])["state"] == "done"
    assert [a.args[1]["id"] for a in read.await_args_list] == [1, 2]


@pytest.mark.parametrize("limit", ["steps", "replans", "team"])
async def test_optional_search_leaves_room_for_independent_review(agent, limit):
    agent.store.create(
        dict(kind="research", title="交叉核验芯片", query="芯片性能", depth="team"), epoch=0, mid="team"
    )
    job = agent.store.claim()
    work = Research(agent, job)
    if limit == "team":
        agent.db.set_state("agent_team", agent.metrics.key, {"enabled": True, "limit": 3})
    else:
        with agent.db.transaction() as c:
            c.execute(
                "UPDATE agent_jobs SET tools=?,replans=? WHERE id=?",
                (15 if limit == "steps" else 0, 3 if limit == "replans" else 0, job["id"]),
            )
    work._expand = 0
    client = agent.router.chat.gpt_llm.complete_message
    client.return_value = {"content": "summary"}
    await work.draft_request("test", "existing evidence")
    assert "tools" not in client.await_args.kwargs
