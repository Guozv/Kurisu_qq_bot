"""Purely synthetic routing and evidence tests, no remote lookups."""

from types import SimpleNamespace
import pytest
from packages.core import workflow
from packages.core.private_hybrid import clean
from test_admin_management import env as env
from test_workflow import agent as agent, q

SETTINGS = SimpleNamespace(bot_qq=800, owner_qq=900)


@pytest.mark.parametrize(
    "request_text,expected",
    [
        ("对比 GitHub Foo/bar 和 GitHub baz/qux 的最新发布", "releases"),
        ("对比 https://github.com/Foo/bar 和 https://github.com/baz/qux 的最新发布", "releases"),
        ("查询 GitHub Foo/bar 提交和 https://github.com/baz/qux 的提交并分析", "commits"),
        ("比较 https://github.com/Foo/bar 与 GitHub baz/qux 的最新 tag", "tags"),
        ("对比 GitHub Foo/bar 和 GitHub baz/qux 的 issue", "issues"),
    ],
)
def test_all_repositories_honor_shared_intent(request_text, expected):
    grants = workflow.public_steps(request_text, SETTINGS)
    assert [g.target[1] for g in grants] == ["Foo/bar", "baz/qux"]
    assert all(g.target[2] == expected and "/" + expected + "?" in g.target[0] for g in grants)


def test_mixed_unresolved_actions_need_clarification():
    with pytest.raises(ValueError, match="分别指定"):
        workflow.public_steps("对比 GitHub demo/foo 的提交和 GitHub org/bar 的发布", SETTINGS)
    with pytest.raises(ValueError, match="分别指定"):
        workflow.public_steps("对比 GitHub demo/foo 的 PR #7 和 GitHub org/bar 的 PR #8", SETTINGS)
    with pytest.raises(ValueError, match="五个"):
        workflow.public_steps(
            "对比 GitHub demo/foo 和 " + " ".join(f"https://example.org/a{i}" for i in range(5)), SETTINGS
        )
    grants = workflow.public_steps(
        "对比 https://github.com/demo/foo/releases 和 https://github.com/org/bar/commits", SETTINGS
    )
    assert [g.target[2] for g in grants] == ["releases", "commits"]


@pytest.mark.parametrize(
    "text", ["看看最近机器人回复怎么这么慢", "最近为什么我的机器人回复很慢？", "帮我看下 bot 回答咋这么慢"]
)
async def test_explicit_health_questions_and_safe_metrics(agent, text, monkeypatch):
    assert "已加入后台队列" in await agent.execute(q(text))
    job = agent.store.claim()
    w = workflow.Workflow(agent, job)
    assert set(w.tools) == {"health_1", "health_2"}
    monkeypatch.setattr(
        agent.metrics,
        "summary",
        lambda n: dict(
            samples=[
                dict(
                    source="direct",
                    stage="gpt",
                    p50=120000.12,
                    p95=121000,
                    p99=180000,
                    count=123456,
                    failures=1,
                    input=999999,
                    note="private-note",
                )
            ]
        ),
    )

    async def status(*_):
        return dict(
            containers={"qqbot": "healthy"},
            last_24h={"gpt": dict(ok=False, ms=121000, at=1234567890, body="private-note")},
        )

    monkeypatch.setattr(workflow.owner_tools, "status", status)
    for key in w.tools:
        info = (await w.execute_tool(key, {}, 0))[0]["excerpt"]
        assert "121.00 秒" in info
        assert "private-note" not in info and "1234567890" not in info and "999999" not in info
    assert clean("验证码123456", agent.settings) == ""


@pytest.mark.parametrize(
    "text", ["机器人回复慢", "最近心情低落", "别查机器人为什么慢", "提醒我排查机器人为什么慢"]
)
async def test_requests_without_diagnostic_intent_ignored(agent, text):
    assert not workflow.create(agent, q(text), "x")
