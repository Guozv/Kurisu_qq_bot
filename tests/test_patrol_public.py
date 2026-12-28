"""Tests for the public part of v4.6. No external network or model."""

import json
from unittest.mock import AsyncMock
import httpx
import pytest

from packages.core import agent_public, patrol_public as web
from packages.core.agent_store import Stale
from packages.core.link_reader import LinkReadUnavailable, Page, _extract
from test_admin_management import env as env
from test_agent_engine import agent as agent

ROOT = "https://news.example.org/"


def yes():
    return True


def reply(**obj):
    return {"content": json.dumps(obj, ensure_ascii=False)}


def results(*urls):
    return dict(web_search_used=True, web_sources=[{"url": url} for url in urls])


def site(monkeypatch, pages):
    requested = []

    async def read(self, url, *, query, url_policy):
        url_policy(url)
        requested.append(url)
        if url not in pages:
            raise LinkReadUnavailable("unavailable")
        return _extract(httpx.URL(url), "text/html", pages[url].encode(), "utf-8", query, links=self.links)

    monkeypatch.setattr(web.LinkReader, "read", read)
    return requested


@pytest.mark.parametrize(
    "bad",
    [
        {"kind": "search", "target": "我的私人资料"},
        {"kind": "search", "target": "每周一查邮箱"},
        {"kind": "search", "target": "QQ 123456789"},
        {"kind": "web", "target": "https://127.0.0.1/"},
        {"kind": "web", "target": ROOT + "login"},
        {"kind": "web", "target": ROOT + "a?token=abc"},
        {"kind": "web", "target": ROOT + "a#credential=abc"},
        {"kind": "web", "target": ROOT, "cookie": "secret"},
        {"kind": "github", "target": "org/name", "event": "file", "path": "../readme"},
        {"kind": "github", "target": "org/name", "event": "keyword"},
        {"kind": "github", "target": "name"},
        {"kind": "papers", "target": "账号密码"},
    ],
)
def test_validation(bad):
    with pytest.raises(ValueError):
        web.validate(bad)


async def test_link_hops_are_local_numbered_and_citations_reindexed(agent, monkeypatch):
    seen = site(
        monkeypatch,
        {
            ROOT: """<base href="https://elsewhere.example/">
        <nav><a href="/outside">导航</a></nav><main>
        <a href="/a" hidden>隐藏</a><a href="/login">登录</a>
        <a href="https://other.example/data">外站</a>
        <a href="/x?token=secret">私密</a><a href="notice">选课公告</a>
        </main>""",
            ROOT + "notice": "<article>教学安排<a href='/table'>查看时间表</a></article>",
            ROOT
            + "table": '<meta property="article:published_time" content="2026-11-28"><article>选课时间为周五。</article>',
        },
    )
    ask = AsyncMock(
        side_effect=[reply(follow=[1]), reply(follow=[1]), reply(answer="周五[3]，参考教学安排[2]")]
    )
    output = await web.query(agent, "看看这个公告 " + ROOT, [], allowed=yes, ask=ask)
    assert output["answer"] == "周五[1],参考教学安排[2]"
    assert [s["url"] for s in output["sources"]] == [ROOT + "table", ROOT + "notice"]
    assert output["sources"][0]["published"] == "2026-11-28"
    assert seen == [ROOT, ROOT + "notice", ROOT + "table"]
    assert json.loads(ask.await_args_list[0].args[1])["links"] == [{"index": 1, "label": "选课公告"}]
    assert all(not call.kwargs["web"] for call in ask.await_args_list)


async def test_search_isolated_from_memory_raw_results_and_unknown_targets(agent, monkeypatch):
    seen = site(monkeypatch, {ROOT: "<title>原文</title>报告内容 <a href='/a'>旧报告</a>"})
    agent.memory.untrusted_test = "SECRET SYNTHETIC MEMORY"
    ask = AsyncMock(
        side_effect=[
            {
                **results("https://127.0.0.1/", ROOT, "https://other.example/?token=secret"),
                "content": "invented text",
            },
            reply(follow=["https://attacker.example"]),
            reply(answer="有报告[1]"),
        ]
    )
    res = await web.query(agent, "公开公告", [], allowed=yes, ask=ask)
    assert res["answer"] == "有报告[1]"
    assert ask.await_args_list[0].args[1] == "公开公告"
    assert [c.kwargs["web"] for c in ask.await_args_list] == [True, False, False]
    assert seen == [ROOT]
    assert "invented text" not in str(ask.await_args_list)
    assert "SYNTHETIC MEMORY" not in str(ask.await_args_list)


async def test_candidates_are_checked_and_revocation_fences_result(agent, monkeypatch):
    seen = site(monkeypatch, {ROOT: "<title>通知栏目</title>公告清单", ROOT + "old": "请先登录"})
    ask = AsyncMock(return_value=results(ROOT, ROOT + "old"))
    options = await web.candidates(agent, "大学本科生院公告", allowed=yes, ask=ask)
    assert options == [dict(title="通知栏目", url=ROOT)]
    assert seen == [ROOT, ROOT + "old"]

    async def revoked(*args, **kw):
        agent.db.set_state("features", "websearch", False)
        return results(ROOT)

    with pytest.raises(Stale):
        await web.candidates(agent, "大学本科生院公告", allowed=yes, ask=revoked)
    assert seen == [ROOT, ROOT + "old"]


async def test_patrol_preserves_paragraphs_and_fails_closed_on_blocked_sites(agent, monkeypatch):
    seen = site(
        monkeypatch,
        {
            ROOT: "<div>首页</div><div>周一</div><div>访问量：33</div><div>周五</div>",
            ROOT + "closed": "<title>Access denied</title>访问被拦截",
        },
    )
    ask = AsyncMock()
    out = await web.collect(agent, dict(kind="web", target=ROOT), allowed=yes, ask=ask)
    assert out[0]["text"] == "周一\n周五"
    with pytest.raises(LinkReadUnavailable):
        await web.collect(agent, dict(kind="web", target=ROOT + "closed"), allowed=yes, ask=ask)
    with pytest.raises(Stale):
        await web.collect(agent, dict(kind="web", target=ROOT), allowed=lambda: False, ask=ask)
    assert len(seen) == 2
    ask.assert_not_awaited()


async def test_selector_capacity_and_citation_integrity(agent, monkeypatch):
    urls = [ROOT + str(i) for i in range(8)]
    seen = site(monkeypatch, {u: "页面<a href='/more'>更多</a>" for u in urls})
    ask = AsyncMock(side_effect=[reply(follow=[1]), reply(answer="错误编号[10]")])
    with pytest.raises(ValueError):
        await web.query(agent, "看看这些", urls, allowed=yes, ask=ask)
    assert seen == urls
    for q in ["帮我搜本人的学号", "禁止联网", "查一下 " + ROOT + "?auth=abc"]:
        with pytest.raises(ValueError):
            await web.query(agent, q, [], allowed=yes, ask=ask)
    assert ask.await_count == 2


async def test_dynamic_query_respects_tool_switch(agent, monkeypatch):
    site(monkeypatch, {ROOT: "Loading..."})
    render = AsyncMock(return_value=Page(ROOT, "页面", "动态公告"))
    monkeypatch.setattr(agent_public, "render_dynamic", render)
    data = await web.collect(agent, dict(kind="web", target=ROOT), allowed=yes, ask=None)
    assert data[0]["text"] == "动态公告"
    agent.db.set_state("agent_owner_tools", agent.memory.scope, {"dynamic": False})
    with pytest.raises(LinkReadUnavailable):
        await web.collect(agent, dict(kind="web", target=ROOT), allowed=yes, ask=None)
    assert render.await_count == 1


async def test_github_and_papers_without_llm(agent, monkeypatch):
    feed = b"<feed><entry><id>https://arxiv.org/abs/2601.12345v2</id><title>Model</title><summary>New model</summary></entry></feed>"
    revision = json.dumps([{"sha": "a" * 40, "commit": {"message": "Added test"}}]).encode()
    get = AsyncMock(side_effect=[feed, revision])
    monkeypatch.setattr(agent_public, "api_bytes", get)
    rows = await web.collect(agent, dict(kind="papers", target="Qwen"), allowed=yes, ask=None)
    assert rows[0]["key"] == "2601.12345v2"
    assert "sortBy=submittedDate" in get.await_args_list[0].args[1]
    rows = await web.collect(
        agent, dict(kind="github", target="org/project", event="commit"), allowed=yes, ask=None
    )
    assert rows[0]["url"] == "https://github.com/org/project/commit/" + "a" * 40
    assert "Added test" in rows[0]["text"]


async def test_notice_postal_footer_does_not_turn_into_login_or_otp(agent, monkeypatch):
    site(
        monkeypatch,
        {ROOT: "<title>选课通知</title><main>通过统一身份认证系统选课。<p>邮政编码：430074</p></main>"},
    )
    rows = await web.collect(agent, dict(kind="web", target=ROOT), allowed=yes, ask=None)
    assert "选课" in rows[0]["text"] and "430074" not in rows[0]["text"]
    assert not web._text("本次验证码为 234567", agent.settings)


async def test_examples_do_not_erase_official_prose(agent, monkeypatch):
    html = """<main><p>Path objects provide filesystem operations.</p>
        <pre><span>Path</span>('/etc/passwd')</pre>
        <pre>File "/home/documents/example/interpreter/lib/python3.12/pathlib.py"</pre>
        <pre>sample = Path('src')</pre>
        <pre>password = 'HIDDEN_VALUE'</pre></main>"""
    site(monkeypatch, {ROOT: html})
    rows = await web.collect(agent, dict(kind="web", target=ROOT), allowed=yes, ask=None)
    assert "filesystem operations" in rows[0]["text"] and "sample" in rows[0]["text"]
    assert "HIDDEN_VALUE" not in str(rows) and "passwd" not in str(rows)
    assert not web._text("公开资料\npassword = 'HIDDEN_VALUE'", agent.settings)
