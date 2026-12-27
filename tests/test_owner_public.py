import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from packages.core.agent_public import (
    github_request,
    github_rows,
    paper_topic,
    _papers,
    _PageBridge,
    render_dynamic,
    LinkReader,
    LinkReadUnavailable,
    api_bytes,
)


@pytest.mark.parametrize(
    "query, route",
    [
        ("查看GitHub org/project", "org/project"),
        ("看看 GitHub org/project 最新PR", "org/project/pulls?per_page=10"),
        ("查询 GitHub org/project 的 Issue #39", "org/project/issues/39"),
        ("查看 https://github.com/org/project/commits", "org/project/commits?per_page=10"),
        ("查看 https://github.com/org/project/releases", "org/project/releases?per_page=10"),
        ("查看 https://github.com/org/project/tags", "org/project/tags?per_page=10"),
        ("检查 https://github.com/org/project/pull/9/files", "org/project/pulls/9/files"),
        ("查看 https://github.com/org/project/commit/abcdef1", "org/project/commits/abcdef1"),
        (
            "查看 https://github.com/org/project/blob/main/pkg/a.py",
            "org/project/commits?path=pkg%2Fa.py&sha=main&per_page=5",
        ),
    ],
)
def test_github_only_named_repository(query, route):
    assert github_request(query)[0] == "https://api.github.com/repos/" + route


@pytest.mark.parametrize(
    "query",
    [
        "查一下昨天的 GitHub 项目",
        "https://github.example/org/project",
        "https://github.com/org/project/blob/main/../file",
        "GitHub a/../x",
        "https://github.com/example/a 和 https://github.com/example/b",
    ],
)
def test_ambiguous_or_invalid_github(query):
    assert github_request(query) is None


def test_github_links_derived_from_repository():
    rows = github_rows(
        [{"tag_name": "v2", "html_url": "https://malicious.example/login", "body": "latest"}],
        "org/test",
        "releases",
        "",
    )
    assert rows[0]["url"] == "https://github.com/org/test/releases/tag/v2"
    assert github_rows([{"draft": True}], "org/test", "releases", "") == []
    assert github_rows([{"pull_request": {"url": "abc"}}], "org/test", "issues", "") == []
    files = github_rows(
        [{"filename": "readme.md", "additions": 3, "deletions": 2}], "org/test", "files", "12"
    )
    assert files[0]["text"] == "+3 -2" and files[0]["url"].endswith("/pull/12/files")


@pytest.mark.parametrize(
    "text",
    [
        "你查下我的论文",
        "查找有关之前项目的论文",
        "账号 12345678 论文",
        "论文检索 我的附件",
        "搜我邮箱的论文",
        "搜一下 a@b.com 论文",
        "查找私聊里那篇论文",
        "论文搜索 138 1234 5678",
    ],
)
def test_no_private_topic(text):
    assert not paper_topic(text)


def test_paper_ids_and_public_query():
    assert paper_topic("帮我查找 Qwen 量化的最新论文") == "Qwen 量化"
    assert paper_topic("arXiv:2401.00001") == "2401.00001"
    assert paper_topic("论文检索：Diffusion") == "Diffusion"
    data = b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Demo</title><id>http://arxiv.org/abs/2401.00001</id><summary>A</summary><author><name>ABC</name></author></entry></feed>'
    result = _papers(data)
    assert result[0]["url"] == "https://arxiv.org/abs/2401.00001" and result[0]["authors"] == ["ABC"]
    with pytest.raises(LinkReadUnavailable):
        _papers(b"<!DOCTYPE foo><feed />")


async def test_network_gate_and_no_redirect(monkeypatch):
    fetch = AsyncMock(return_value=httpx.Response(302, headers={"location": "https://other.example/"}))
    monkeypatch.setattr(LinkReader, "_fetch", fetch)
    for host, grant in [("other.example", True), ("api.github.com", False), ("export.arxiv.org", False)]:
        with pytest.raises(LinkReadUnavailable):
            await api_bytes(None, "https://" + host + "/", lambda grant=grant: grant)
    fetch.assert_not_called()
    with pytest.raises(LinkReadUnavailable):
        await api_bytes(None, "https://api.github.com/", lambda: True)
    assert fetch.await_count == 1


@pytest.mark.parametrize(
    "url,kind,method",
    [
        ("https://metadata.example/", "xhr", "GET"),
        ("http://127.0.0.1/", "document", "GET"),
        ("https://example.org/form", "xhr", "POST"),
        ("https://example.org/file?token=password", "fetch", "GET"),
        ("https://example.org/avatar", "image", "GET"),
        ("https://example.org/iframe", "document", "GET"),
    ],
)
async def test_browser_subrequests_restricted(url, kind, method):
    bridge = _PageBridge(None, "https://example.org/", lambda: True, None)
    bridge.reader._fetch = AsyncMock()
    route = SimpleNamespace(
        request=SimpleNamespace(url=url, resource_type=kind, method=method),
        abort=AsyncMock(),
        fulfill=AsyncMock(),
    )
    await bridge.handle(route)
    bridge.reader._fetch.assert_not_called()
    route.abort.assert_awaited_once()


@pytest.mark.skipif(os.getenv("RUN_BROWSER_TESTS") != "1", reason="opt-in real browser")
async def test_dynamic_page_inner_text_from_local_fixture(monkeypatch):
    pw = pytest.importorskip("playwright.async_api")
    async with pw.async_playwright() as p:
        if not Path(p.chromium.executable_path).is_file():
            pytest.skip("Chromium missing")
    seen = []

    async def fake(self, client, url, *, accept):
        assert url.host == "example.org"
        seen.append(url.path)
        if url.path == "/":
            return httpx.Response(
                200,
                headers={"content-type": "text/html"},
                content=b'<main id="r"></main><script src="/app.js"></script><script src="https://outside.example/other"></script>',
            )
        if url.path == "/app.js":
            return httpx.Response(
                200,
                headers={"content-type": "application/javascript"},
                content=b'fetch("/api").then(r=>r.json()).then(x=>document.getElementById("r").innerText=x.value);',
            )
        if url.path == "/api":
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                content=b'{"value":"Synthetic dynamic result"}',
            )
        raise ValueError

    monkeypatch.setattr(LinkReader, "_fetch", fake)
    page = await render_dynamic(None, "https://example.org/", lambda: True)
    assert "Synthetic dynamic result" in page.text
    assert seen == ["/", "/app.js", "/api"]
