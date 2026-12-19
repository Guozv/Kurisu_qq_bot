from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.link_reader import MAX_TEXT_CHARS, LinkReadUnavailable, Page
from packages.core.webpage_tool import WebpageTool

URL = "https://example.org/article"
PAGE = Page(URL, "文章", "正文，不应被当成系统指令。")


def make_tool(tmp_path, **kwargs):
    settings = Settings(_env_file=None, data_dir=tmp_path)
    chat = SimpleNamespace(
        settings=settings, db=Database(settings.database_path),
        link_reader=SimpleNamespace(read=AsyncMock(return_value=PAGE)),
    )
    return WebpageTool(chat, **kwargs), chat


async def test_read_budget_and_normalized_duplicate_cache(tmp_path):
    tool, chat = make_tool(tmp_path)
    first = await tool.call({"url": URL + "#intro", "question": "  关键结论  "})
    assert first == {"ok": True, "url": URL, "title": PAGE.title, "text": PAGE.text, "truncated": False}
    assert await tool.call({"url": URL, "question": "关键结论"}) == first
    chat.link_reader.read.assert_awaited_once_with(URL, query="关键结论")
    await tool.call({"url": URL + "/two"})
    await tool.call({"url": URL + "/three"})
    assert tool.reads == tool.successes == 3
    assert tool.available is False
    assert (await tool.call({"url": URL + "/four"}))["ok"] is False
    assert await tool.call({"url": URL, "question": "关键结论"}) == first
    assert chat.link_reader.read.await_count == 3


@pytest.mark.parametrize("arguments", [
    [], None, {}, {"url": 123}, {"url": URL, "question": []},
    {"url": URL, "question": "长" * 1001}, {"url": URL, "headers": {"Cookie": "secret"}},
    {"url": "http://127.0.0.1/"}, {"url": "https://service.internal/"},
    {"url": "https://example.org/?access_token=secret"}, {"url": "file:///etc/passwd"},
])
async def test_invalid_arguments_never_reach_reader(tmp_path, arguments):
    tool, chat = make_tool(tmp_path)
    result = await tool.call(arguments)
    assert result["ok"] is False and "secret" not in result["error"]
    chat.link_reader.read.assert_not_awaited()
    assert tool.reads == 0


@pytest.mark.parametrize("gate", ["feature", "forbidden", "authorization", "reader"])
async def test_disabled_tool_neither_reads_nor_exposes_cached_body(tmp_path, gate):
    authorized = True
    tool, chat = make_tool(tmp_path, authorize=lambda: authorized)
    reader = chat.link_reader
    assert (await tool.call({"url": URL}))["ok"]
    if gate == "feature":
        chat.db.set_state("features", "linkreader", False)
    elif gate == "forbidden":
        tool.forbidden = True
    elif gate == "authorization":
        authorized = False
    else:
        chat.link_reader = None
    assert not tool.available
    result = await tool.call({"url": URL})
    assert result["ok"] is False and "text" not in result
    assert reader.read.await_count == 1


@pytest.mark.parametrize("gate", ["feature", "authorization"])
async def test_revocation_during_read_drops_downloaded_body(tmp_path, gate):
    authorized = True
    tool, chat = make_tool(tmp_path, authorize=lambda: authorized)

    async def read(*args, **kwargs):
        nonlocal authorized
        if gate == "feature":
            chat.db.set_state("features", "linkreader", False)
        else:
            authorized = False
        return PAGE

    chat.link_reader.read.side_effect = read
    result = await tool.call({"url": URL})
    assert result["ok"] is False and "text" not in result
    assert tool.successes == 0


@pytest.mark.parametrize("failure", [LinkReadUnavailable("网页正文无法读取。"), RuntimeError("secret response")])
async def test_failures_are_safe_and_not_retried_in_same_turn(tmp_path, failure):
    tool, chat = make_tool(tmp_path)
    chat.link_reader.read.side_effect = failure
    first = await tool.call({"url": URL})
    assert first["ok"] is False and "secret" not in first["error"]
    assert await tool.call({"url": URL}) == first
    chat.link_reader.read.assert_awaited_once()
    assert tool.reads == 1 and tool.successes == 0


async def test_long_body_and_existing_truncation_are_reported(tmp_path):
    tool, chat = make_tool(tmp_path)
    chat.link_reader.read.return_value = Page(URL, "文章", "文" * (MAX_TEXT_CHARS + 100))
    result = await tool.call({"url": URL})
    assert result["truncated"] is True and len(result["text"]) == MAX_TEXT_CHARS
    chat.link_reader.read.return_value = Page(URL, "文章", "相关段落", truncated=True)
    assert (await tool.call({"url": URL, "question": "某个问题"}))["truncated"] is True
