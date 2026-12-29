"""Synthetic owner workflow acceptance. No real credentials, documents, network or QQ."""

from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock
import json
import sqlite3

import pytest

from apps.qqbot.personal import PersonalAgent
from apps.qqbot.router import Request
from packages.core import agent_mode, agent_public, owner_tools, workflow, personal_delivery
from packages.core.gpt_recovery import GPTFailure
from packages.core.agent_metrics import before_gpt
from packages.core.agent_store import definition
from packages.core.maintenance import backup
from packages.core.private_hybrid import private_scope
from test_admin_management import env as env, client, login


@pytest.fixture
def agent(env):
    env.s.chatgpt_chat_enabled = True
    env.s.linkreader_enabled = True
    env.s.websearch_enabled = True
    app = PersonalAgent(env.router)
    env.router.personal = env.router.chat.personal = app
    env.router.chat.gpt_llm = SimpleNamespace(configured=True, complete_message=AsyncMock())
    return app


def q(text, **kw):
    return Request(800, 900, "private", 900, text, message_id=33, **kw)


MATRIX = [
    ("今天心情不好", ()),
    ("你对人工智能有什么看法", ()),
    ("我喜欢比较清淡的口味", ()),
    ("这个梗是什么意思", ()),
    ("你好，能帮忙吗", ()),
    ("记住我的习惯", ()),
    ("#help", ()),
    ("#memory reset", ()),
    ("恢复任务 abcdef1234", ()),
    ("帮我查所有待办", ()),
    ("明天提醒我检查服务器健康并分析", ()),
    ("定时检查服务状态然后分析", ()),
    ("订阅 GitHub demo/repo 并总结", ()),
    ("每天调研芯片并给出建议", ()),
    ("别查 GitHub demo/repo 并总结", ()),
    ("不要打开 https://example.org/a 并总结", ()),
    ("禁止联网，搜索开源模型并总结", ()),
    ("先不要检查服务健康并分析", ()),
    ("能不能查看 https://example.org/a 并分析", ()),
    ("示例，查询 GitHub demo/repo 并分析", ()),
    ("查看 GitHub demo/repo 最新提交", ()),
    ("查询论文 自然语言", ()),
    ("检查机器人健康状态", ()),
    ("阅读论文 https://example.org/a.pdf", ()),
    ("检查机器人健康状态并分析", ("health", "health")),
    ("检查机器人最近为什么回复慢", ("health", "health")),
    ("诊断 GPT 服务异常", ("health", "health")),
    ("分析 Qwen 调用失败原因", ("health", "health")),
    ("检查机器人队列积压并给出建议", ("health", "health")),
    ("查看 https://example.org/a 并分析", ("read",)),
    ("比较 https://example.org/a 和 https://example.org/b", ("read", "read")),
    ("阅读 https://example.org/p.pdf 并总结", ("read",)),
    ("查看 https://github.com/a/c/releases 并归纳", ("github",)),
    ("对比 GitHub octo/demo 与 GitHub cat/repo", ("github", "github")),
    ("查看 GitHub octo/demo 并给出建议", ("github",)),
    ("搜索 Qwen 量化相关论文并总结", ("papers",)),
    ("查找 arxiv:2401.00001 并总结", ("papers",)),
    ("搜索开源大模型并分析", ("search",)),
    ("查询深度学习最新动态并总结", ("search",)),
    ("帮我查一下新版本，比较差异", ()),
    ("帮我查一下 Python 新版本，比较差异", ("search",)),
    ("搜索我的邮件并分析", ()),
    ("分析 https://example.org/a 和我的私聊信息", ()),
]


@pytest.mark.parametrize("text,expected", MATRIX)
def test_intent_matrix(text, expected):
    req = q(text)
    verdict = (
        workflow.public_steps(text, SimpleNamespace(bot_qq=800, owner_qq=900))
        if workflow.eligible(req)
        else []
    )
    assert tuple(g.key for g in verdict) == expected


def select(*names):
    return {
        "tool_calls": [
            dict(id="1", type="function", function={"name": name, "arguments": "{}"}) for name in names
        ]
    }


def reply(**kw):
    return {"content": json.dumps(kw, ensure_ascii=False)}


def claim(i=1, text="公开项目已发布新版本", quote="合成资料中出现了新的版本发布记录"):
    return {"source": i, "text": text, "kind": "事实", "quote": quote}


def scripted(agent, rows):
    replies = iter(rows)

    async def ask(*a, **kw):
        await before_gpt()
        item = next(replies)
        if isinstance(item, Exception):
            raise item
        return item

    mock = agent.router.chat.gpt_llm.complete_message
    mock.side_effect = ask
    return mock


def fake_gh(monkeypatch):
    fake = AsyncMock(
        return_value=dict(records=[dict(title="发布", text=claim()["quote"], url="https://example.org/r")])
    )
    monkeypatch.setattr(agent_public, "github", fake)
    return fake


GITHUB = "查询 GitHub octo/demo 并分析"


async def start(a, text=GITHUB):
    msg = q(text)
    out = await a.execute(msg)
    assert "后台队列" in out and await a.execute(msg) == out
    job = a.store.claim()
    assert job["kind"] == "workflow" and not a.store.claim()
    return job


async def test_workflow_dynamic_correction_and_approval(agent, env, monkeypatch):
    tool = fake_gh(monkeypatch)
    gpt = scripted(
        agent,
        [
            select("cancel_job"),
            select("github_1"),
            reply(claims=[claim(1, quote="任意编造的虚假引文内容")]),
            reply(claims=[claim()]),
            reply(accepted=[1]),
        ],
    )
    job = await start(agent)
    await agent.run(job)
    assert agent.store.get(job["id"])["state"] == "done"
    assert tool.await_count == 1 and gpt.await_count == 5
    assert all(not a.kwargs["web_search"] for a in gpt.await_args_list)
    assert agent.metrics.summary()["requests"] == 5
    assert "octo/demo" in tool.await_args.args[1][0]
    async with client(env) as web:
        url = "/api/workspace/agent/jobs/" + job["id"]
        assert (await web.get(url)).status_code == 401
        await login(web)
        view = (await web.get(url)).json()
        assert view["workflow"]["outcome"] == "done"
        assert "新的版本发布" in view["workflow"]["result"]
        assert len(view["workflow"]["steps"]) == 6
    with closing(agent.db.connect()) as c:
        row = c.execute("select * from outbox where dedupe_key like 'personal:%'").fetchone()
        assert claim()["quote"] in personal_delivery.lookup(c, env.s, row)["brief"]
        assert not c.execute("select * from agent_reports").fetchone()
        assert not c.execute("select result from agent_steps where result like '%版本发布%'").fetchone()
        assert claim()["quote"] not in row["body"]
    agent.db.set_state(agent_mode.NS, private_scope(env.s), dict(enabled=False, revision=1))
    assert not personal_delivery.allowed(env.s, agent.db, row)


async def test_planner_does_not_expand_grants(agent, monkeypatch):
    tool = fake_gh(monkeypatch)
    attack = select("github_1")
    attack["tool_calls"][0]["function"]["arguments"] = '{"url":"https://example.net/b"}'
    scripted(agent, [attack] * 4)
    job = await start(agent)
    await agent.run(job)
    assert agent.store.get(job["id"])["reason"] == "insufficient"
    tool.assert_not_awaited()
    with pytest.raises(ValueError):
        definition(agent.settings, {"kind": "workflow", "title": "伪造", "url": "https://example.org/"})
    with pytest.raises(ValueError):
        agent.store.control(job["id"], "edit", job["version"], changes={"title": "绕过权限"})


@pytest.mark.parametrize("unknown", [False, True])
async def test_pause_resume_does_not_repeat_successful_tool(agent, monkeypatch, unknown):
    tool = fake_gh(monkeypatch)
    scripted(agent, [select("github_1"), TimeoutError() if unknown else GPTFailure("provider")])
    job = await start(agent)
    await agent.run(job)
    paused = agent.store.get(job["id"])
    assert paused["state"] == "paused" and paused["reason"] == ("uncertain" if unknown else "gpt_offline")
    if unknown:
        with pytest.raises(ValueError):
            agent.store.control(job["id"], "resume", paused["version"])
        agent.store.control(job["id"], "resume", paused["version"], confirmed_unknown=True)
    else:
        agent.store.control(job["id"], "resume", paused["version"])
    scripted(agent, [reply(claims=[claim()]), reply(accepted=[1])])
    await agent.run(agent.store.claim())
    assert agent.store.get(job["id"])["state"] == "done" and tool.await_count == 1
    assert agent.metrics.summary()["requests"] == 4


async def test_concurrent_revocation_before_result(agent, monkeypatch):
    async def changed(*_):
        agent.db.set_state(
            owner_tools.POLICY, private_scope(agent.settings), {"revision": 1, "github": False}
        )
        return dict(records=[dict(title="撤销", text=claim()["quote"], url="https://example.org/")])

    monkeypatch.setattr(agent_public, "github", changed)
    scripted(agent, [select("github_1")])
    job = await start(agent)
    await agent.run(job)
    assert agent.store.get(job["id"])["state"] == "paused"
    with closing(agent.db.connect()) as c:
        assert "撤销" not in c.execute("select cache from workflow_inputs").fetchone()[0]


async def test_workflow_no_spurious_success_after_review(agent, monkeypatch):
    fake_gh(monkeypatch)
    scripted(
        agent,
        [
            select("github_1"),
            reply(claims=[claim(text="已删除所有文件")]),
            reply(claims=[claim()]),
            reply(accepted=[]),
            reply(claims=[claim()]),
            reply(accepted=[]),
        ],
    )
    job = await start(agent)
    await agent.run(job)
    assert agent.store.get(job["id"])["state"] == "failed"
    with closing(agent.db.connect()) as c:
        assert not c.execute("select * from personal_packages").fetchone()


async def test_run_limit_and_off_mode(agent, monkeypatch):
    fake_gh(monkeypatch)
    agent.db.set_state("agent_limits", agent.metrics.key, {"per_run": 1})
    scripted(agent, [select("github_1")])
    job = await start(agent)
    await agent.run(job)
    assert agent.store.get(job["id"])["reason"] == "run_limit"
    other = q(GITHUB)
    for key, value in [("kind", "group"), ("user_id", 500), ("target_id", 701), ("bot_id", 803)]:
        setattr(other, key, value)
        assert not workflow.create(agent, other, "x")
        other = q(GITHUB)
    agent.db.set_state(agent_mode.NS, private_scope(agent.settings), dict(enabled=False, revision=1))
    assert not workflow.create(agent, q(GITHUB), "new")


async def test_backup_excludes_workflow_payload(agent, tmp_path):
    job = await start(agent)
    backup(agent.db, tmp_path, "test")
    with sqlite3.connect(tmp_path / "bot-test.sqlite3") as c:
        assert c.execute("select count(*) from workflow_inputs").fetchone()[0] == 0
    agent.store.control(job["id"], "cancel", job["version"])
    with closing(agent.db.connect()) as c:
        assert not c.execute("select * from workflow_inputs").fetchone()
