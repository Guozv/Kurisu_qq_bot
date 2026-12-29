"""No live websites, account lookups or models during goal planning tests."""

from contextlib import closing
import json
from unittest.mock import AsyncMock

import pytest

from packages.core import goal_planner, goal_tools, patrol_public
from packages.core.agent_store import Stale
from packages.core.private_memory import PrivateMemory
from test_admin_management import env as env
from test_agent_engine import agent as agent
from test_goal_tools import app as app, goal_for, read, GMAIL, DDL, SITE


async def test_selection_keeps_filters_and_account_handles_local(app):
    goal = goal_for(app, SITE, GMAIL, DDL)
    goal["spec"].update(objective="持续跟进选课", condition="核对截止时间")
    ask = AsyncMock(return_value='{"indexes":[2,0]}')
    chosen = await goal_planner.choose(
        goal, [0, 1, 2], {"changes": 2, "issues": ["时间冲突"], "body": "私有正文"}, ask
    )
    assert chosen == [2, 0] and ask.await_count == 1 and ask.await_args.kwargs == {"web": False}
    prompt = ask.await_args.args[1]
    assert "私有正文" not in prompt and "alice" not in prompt and SITE["account"] not in prompt
    assert json.loads(prompt)["tools"][1] == {"index": 1, "kind": "gmail"}
    assert await goal_planner.choose(goal, [0], {}, ask) == [0] and ask.await_count == 1
    for payload in (
        {"indexes": [True]},
        {"indexes": [0, 0]},
        {"indexes": [0], "target": "evil"},
        {"indexes": [2]},
    ):
        ask.return_value = json.dumps(payload)
        with pytest.raises(PermissionError):
            await goal_planner.choose(goal, [0, 1], {}, ask)


async def test_selected_project_excludes_other_docs_and_protected_academics(app):
    app.memory = PrivateMemory(app.settings, app.db)
    first, second = [app.memory.project("create", name=t) for t in ["项目甲", "项目乙"]]
    for pid, name, text in (
        (first, "进展.md", "选课目标按期完成"),
        (first, "成绩单.md", "选课目标成绩为 90"),
        (second, "项目乙.md", "选课目标来自项目乙"),
    ):
        app.memory.library.add(name, text.encode(), project=pid)
        assert await app.memory.library.tick()
    goal = goal_for(app, dict(kind="project", target=str(first), keyword="选课目标"))
    rows, progress = await read(app, goal)
    assert len(rows) == 1 and "按期完成" in rows[0]["text"] and "选课目标" not in str(progress)
    app.memory.configure({"documents": False})
    app.memory.configure({"documents": True})
    with pytest.raises(Stale):
        await read(app, goal)


@pytest.mark.parametrize(
    "invalid",
    [
        dict(kind="project", target="0", keyword="全部"),
        dict(kind="web", target="http://127.0.0.1/"),
        dict(kind="search", target="我的学号"),
        dict(kind="papers", target="private credentials"),
        dict(kind="github", target="a/b", event="file", path="../unbound"),
    ],
)
def test_reject_unsafe_public_queries_and_unscoped_docs(app, invalid):
    with pytest.raises(ValueError):
        goal_for(app, invalid)


@pytest.mark.parametrize(
    "src",
    [
        dict(kind="papers", target="quantization"),
        dict(kind="github", target="org/model", event="commit"),
        dict(kind="search", target="quantization"),
    ],
)
async def test_public_queries_are_bound_and_rechecked(app, monkeypatch, src):
    goal = goal_for(app, src)

    async def fake(instance, source, *, allowed, ask):
        assert src == source and allowed()
        return [
            dict(
                key="key",
                title="v2",
                text="quantization progress",
                date="2026-12-11T00:00:00Z",
                url="https://example.org/",
            )
        ]

    monkeypatch.setattr(patrol_public, "collect", fake)
    rows, cp = await read(app, goal)
    assert rows[0]["date"] == "2026-12-11 08:00" and not (await read(app, goal, cp))[0]
    for value in (False, True):
        app.db.set_state("features", "websearch", value)
    with closing(app.db.connect()) as c:
        assert not goal_tools.allowed(c, app.settings, goal["spec"]["sources"][0])
    with pytest.raises(Stale):
        await read(app, goal)


async def test_public_web_refuses_cross_origin_and_revocation(app, monkeypatch):
    from packages.core.link_reader import Page

    async def fetch(self, url, *, query, url_policy):
        url_policy(url)
        return Page("https://other.example/about", "标题", "正文")

    monkeypatch.setattr(patrol_public.LinkReader, "read", fetch)
    goal = goal_for(app, dict(kind="web", target="https://news.example/"))
    with pytest.raises(ValueError):
        await read(app, goal)


async def test_order_reuses_live_grants_and_metered_provider(agent, monkeypatch):
    from test_agent_engine import q
    from packages.core import goal_tools

    source = dict(kind="web", target="https://example.org/article")
    agent.router.chat.gpt_llm.complete_message.return_value = {"content": '{"indexes":[1]}'}
    goal = agent.goals.create(dict(objective="跟踪近期进展", sources=[source, DDL]), "priority")
    agent.goals.control(goal["id"], 1, "approve")
    fetch = AsyncMock(return_value=([], {}))
    monkeypatch.setattr(goal_tools, "read", fetch)
    await agent.goal_once()
    assert [call.args[2] for call in fetch.await_args_list] == [1, 0]
    with closing(agent.db.connect()) as c:
        assert tuple(
            c.execute("SELECT requests FROM agent_run_usage WHERE job=?", (goal["id"],)).fetchone()
        ) == (1,)
        assert tuple(
            c.execute("SELECT tools,replans FROM agent_goal_runs WHERE goal=?", (goal["id"],)).fetchone()
        ) == (2, 1)
    agent.goals.control(goal["id"], 1, "check")
    await agent.goal_once()
    assert agent.router.chat.gpt_llm.complete_message.await_count == 1
    assert goal["id"] in await agent.execute(q("查看长期目标"))
