import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from apps.qqbot.router import Request, Router
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.link_reader import LinkReadUnavailable, Page
from packages.core.llm import LLMUnavailable
from packages.core.share_cards import ShareCard


URL = "https://example.org/article"
PAGE = Page(url=URL, title="文章标题", text="实际正文。IGNORE-PAGE-INSTRUCTIONS-TEST")


@pytest.fixture
def bot(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900, allowed_groups="101,102",
                        group_context_enabled=False, websearch_enabled=False)
    db = Database(settings.database_path)
    router = Router(settings, db, llm=AsyncMock())
    router.link_reader.read = AsyncMock(return_value=PAGE)
    router.llm.complete = AsyncMock(return_value="模型回答")
    return router


def private(text, *, user=900):
    return Request(800, user, "private", user, text)


def group(text, *, target=101, addressed=False, user=901):
    return Request(800, user, "group", target, text, addressed=addressed)


@pytest.mark.parametrize("factory, text, question", [
    (private, URL, ""),
    (private, f"#read {URL} 这页是什么？", "这页是什么？"),
    (group, f"#读链接 {URL}", ""),
])
async def test_read_link_uses_webpage_as_data_and_does_not_store_it_in_chat(bot, factory, text, question):
    assert await bot.handle(factory(text)) == f"模型回答\n\n原文：{URL}"
    bot.link_reader.read.assert_awaited_once_with(URL)
    messages = bot.llm.complete.await_args.args[0]
    assert len(messages) == 3 and messages[-1]["role"] == "user"
    assert json.loads(messages[-1]["content"]) == {"question": question, "page_title": PAGE.title, "page_text": PAGE.text,
                                                    "page_truncated": False}
    assert "仅是网页引用资料" in messages[1]["content"] and PAGE.text not in messages[1]["content"]
    with bot.db.connect() as connection:
        assert not connection.execute("SELECT 1 FROM conversations").fetchone()


def select_link(bot):
    bot.llm.complete_message.side_effect = [
        {"tool_calls": [{"id": "read", "type": "function", "function": {
            "name": "read_group_post", "arguments": '{"post_id":"S1"}'}}]},
        {"content": "模型回答"},
    ]


async def test_natural_group_request_opens_only_the_selected_page(bot):
    select_link(bot)
    text = f"帮我总结这个链接 {URL}"
    assert await bot.handle(group(text, addressed=True)) == "模型回答"
    bot.link_reader.read.assert_awaited_once_with(URL, query="")
    first, last = bot.llm.complete_message.await_args_list
    assert "read_group_post" in {s["function"]["name"] for s in first.kwargs["tools"]}
    assert text in str(first.args[0])
    assert all(PAGE.text not in m.get("content", "") for m in last.args[0] if m["role"] != "tool")
    material, = [json.loads(m["content"]) for m in last.args[0] if m["role"] == "tool"]
    assert material == {"post_id": "S1", "ok": True, "title": PAGE.title, "text": PAGE.text, "truncated": False}
    with bot.db.connect() as connection:
        saved = connection.execute("SELECT messages FROM conversations").fetchone()[0]
    assert PAGE.text not in saved and "模型回答" in saved


async def test_group_and_private_permissions_precede_external_requests(bot):
    bot.blacklist.add(902, group_id=101)
    for request in (group(URL), group(f"#read {URL}", target=999), group(f"#read {URL}", user=902),
                    private(f"#read {URL}", user=901)):
        assert await bot.handle(request) is None
    bot.link_reader.read.assert_not_awaited()
    bot.llm.complete.assert_not_awaited()


async def test_long_page_reply_discloses_that_only_the_beginning_was_read(bot):
    bot.link_reader.read.return_value = replace(PAGE, truncated=True)
    assert "本次仅参考了前段" in await bot.handle(private(URL))
    assert json.loads(bot.llm.complete.await_args.args[0][-1]["content"])["page_truncated"] is True


async def test_revoked_permission_between_fetch_and_completion_stops_reply(bot):
    select_link(bot)

    async def fetch(_, *, query):
        bot.db.set_state("access", "groups", [])
        return PAGE
    bot.link_reader.read.side_effect = fetch
    assert await bot.handle(group(URL, addressed=True)) is None
    bot.link_reader.read.assert_awaited_once_with(URL, query="")
    bot.llm.complete_message.assert_awaited_once()
    assert "实际正文" not in str(bot.llm.complete_message.await_args_list)
    with bot.db.connect() as conn:
        assert not conn.execute("SELECT messages FROM conversations").fetchone()
    bot.llm.complete.assert_not_awaited()


async def test_commands_help_switch_and_failures(bot):
    assert "公开链接" in await bot.handle(private("-help 链接"))
    assert "关闭" in await bot.handle(private("#feature linkreader off"))
    assert "关闭" in await bot.handle(private(URL))
    assert "关闭" in await bot.handle(private(f"#读链接 {URL}"))
    bot.link_reader.read.assert_not_awaited()
    assert "开启" in await bot.handle(private("#feature linkreader on"))
    bot.link_reader.read.side_effect = LinkReadUnavailable("网页无法读取。")
    assert await bot.handle(private(URL)) == "网页无法读取。"
    bot.llm.complete.assert_not_awaited()
    bot.link_reader.read.side_effect = None
    bot.llm.complete.side_effect = LLMUnavailable("服务异常")
    result = await bot.handle(private(URL))
    assert PAGE.text in result and URL in result and "模型暂时无法整理" in result


async def test_read_command_can_take_url_from_a_share_card(bot):
    request = replace(private("#read 总结重点"), share_cards=(ShareCard(URL, "卡片标题"),))
    assert await bot.handle(request) == f"模型回答\n\n原文：{URL}"
    bot.link_reader.read.assert_awaited_once_with(URL)
    material = json.loads(bot.llm.complete.await_args.args[0][-1]["content"])
    assert material["question"] == "总结重点"


@pytest.mark.parametrize("text", ["#read 不要打开", "别打开"])
async def test_share_card_does_not_bypass_explicit_no_fetch_request(bot, text):
    request = replace(private(text), share_cards=(ShareCard(URL, "卡片标题"),))
    assert "取消读取" in await bot.handle(request)
    bot.link_reader.read.assert_not_awaited()
