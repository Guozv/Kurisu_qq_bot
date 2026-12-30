"""Command ownership and free-text routing at the QQ boundary."""
import re
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from apps.qqbot.registry import load_plugins
from apps.qqbot.router import Request, Router
from packages.core.chat import ConversationScope
from packages.core.cs_memory import CsCoverage
from packages.core.knowledge import KnowledgeTurn
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.notifications import _notice_text
from packages.core.pixiv import ERRORS


DIRECT = {"竞猜", "steam", "bili", "pixiv", "pid", "表情", "sticker", "搜图", "imagesearch", "读链接", "read", "cs", "hltv", "gpt", "gptlang", "龙语"}


def incoming(text, *, group=False, addressed=False, user=9, target=None):
    return Request(8, user, "group" if group else "private", target or (10 if group else user),
                   text, addressed=addressed)


@pytest.fixture
def router(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=8, owner_qq=9, allowed_groups="10")
    service = Router(settings, Database(settings.database_path))
    service.chat.reply = AsyncMock(return_value="聊天正文")
    service.group_history = SimpleNamespace(configured=False)
    service.image_search.reply = AsyncMock(side_effect=AssertionError("unexpected image search"))
    service.reminders.handle = AsyncMock(side_effect=AssertionError("unexpected reminder"))
    return service


@pytest.mark.parametrize("command", sorted(c for p in load_plugins() for c in p.commands))
async def test_hash_dispatches_each_registered_alias_with_existing_permissions(router, command):
    plugin = next(p for p in router.plugins if command in p.commands)
    handler = AsyncMock(return_value="分派成功")
    router.plugins = [replace(p, handler=handler) if p is plugin else p for p in router.plugins]
    router.db.set_state("features", plugin.name, True)
    text = f"#{command} 测试参数"
    assert await router.handle(incoming(text)) == "分派成功"
    assert handler.await_args.args[1:] == (command, "测试参数")
    handler.reset_mock()
    result = await router.handle(incoming(text, group=True, user=7))
    assert result == ("分派成功" if command in DIRECT else None)
    assert handler.await_count == int(command in DIRECT)
    handler.reset_mock()
    result = await router.handle(incoming(text, group=True, addressed=True, user=7))
    if plugin.owner_only or plugin.private_only:
        assert "仅供主人在私聊" in result
        handler.assert_not_awaited()
    else:
        assert result == "分派成功"
        handler.assert_awaited_once()
    assert await router.handle(incoming(text, group=True, addressed=True, target=11)) is None
    router.chat.reply.assert_not_awaited()


@pytest.mark.parametrize("text", ["/ping", "/steam", "/微笑", "/wx", "/cy", "/etc/hosts", "/ddl list",
                                  "/read https://example.org", "ping", "status", "#123", "#话题#", "#include",
                                  "#steamx", "##ping", "# ping", "#include <stdio.h>"])
async def test_noncommands_reach_chat_verbatim(router, text):
    for req in (incoming(text), incoming(text, group=True, addressed=True)):
        assert await router.handle(req) == "聊天正文"
        assert router.chat.reply.await_args.args[3] == text
    assert await router.handle(incoming(text, group=True)) is None
    router.image_search.reply.assert_not_awaited()
    router.reminders.handle.assert_not_awaited()


@pytest.mark.parametrize("prefix", ["#", "/"])
@pytest.mark.parametrize("name", ["search", "搜", "websearch", "SEARCH", "web", "WEB"])
async def test_retired_tokens_are_silent_before_chat_or_external_tools(router, prefix, name):
    router.autoreply.set_enabled(10, True)
    router.url_auto_summary.update(10, {"enabled": True})
    router.llm = SimpleNamespace(configured=True, complete=AsyncMock())
    router.link_reader.read = AsyncMock()
    assert router._url_auto_eligible(incoming("https://example.org", group=True))
    text = f"{prefix}{name} 查今天的赛果 https://example.org"
    for req in (incoming(text), incoming(text, group=True, addressed=True), incoming(text, group=True)):
        assert await router.handle(req) is None
    router.chat.reply.assert_not_awaited()
    router.image_search.reply.assert_not_awaited()
    router.reminders.handle.assert_not_awaited()
    router.link_reader.read.assert_not_awaited()
    router.llm.complete.assert_not_awaited()


async def test_retired_commands_cannot_acquire_evidence_from_the_chat_api(router):
    router.chat.search = AsyncMock(configured=True)
    for text in ("#搜 近况", "/websearch now", "#web bind https://example.org/private-thread"):
        turn = KnowledgeTurn(router.chat, ConversationScope(8, "private", 9), text, CsCoverage())
        assert await turn.schemas() == []
        assert await turn.dispatch("web_search", {"query": "Example"}) == {"status": "denied"}
    router.chat.search.search.assert_not_awaited()


async def test_help_builtins_and_nonowner_boundaries(router):
    for alias in ("#help", "#帮助", "-help", "-HELP"):
        assert "Kurisu" in await router.handle(incoming(alias, group=True, user=7))
        assert await router.handle(incoming(alias, group=True, target=11)) is None
    for cmd in ("#status", "#状态", "#group list", "#feature chat on"):
        assert await router.handle(incoming(cmd))
        assert "主人在私聊" in await router.handle(incoming(cmd, group=True, addressed=True))
        assert await router.handle(incoming(cmd, user=7)) is None
    for cmd in ("#reset", "#memory reset", "#清空记忆"):
        assert "已清空" in await router.handle(incoming(cmd))
    assert "#memory reset" in await router.handle(incoming("#memory"))
    assert "pong" in await router.handle(incoming("#ping", group=True, addressed=True))
    for cmd in ("#hustrun", "#校园跑"):
        assert await router.handle(incoming(cmd, user=7))
    assert await router.handle(incoming("/hustrun", user=7)) is None
    router.blacklist.add(7, 10)
    assert await router.handle(incoming("#help", group=True, user=7)) is None


async def test_help_for_all_plugins_and_chat_uses_current_examples(router):
    names = {name for p in router.plugins for name in p.commands}
    legacy = re.compile(r"(?<![\w./])/(" + "|".join(map(re.escape, names | {"search", "help", "reset"}))
                        + r")(?=\s|[，。；、]|$)")
    assert "web" not in names
    assert "用法" in await router.handle(incoming("#feature web on"))
    assert router.db.get_state("features", "web") is None
    root = await router.handle(incoming("#help"))
    assert all(f"#{name}" in root for name in names)
    for topic in ["", "chat", "admin", *(p.name for p in router.plugins)]:
        guide = await router.handle(incoming("#help " + topic))
        assert not legacy.search(guide)
        assert "#search" not in guide and "#web" not in guide


def test_old_queued_notices_only_rewrite_bot_authored_commands():
    text = "DDL 提醒 #7：用户写的 /ddl done 7\nhttps://example.org/ddl\n完成后发送 /ddl done 7"
    assert _notice_text("ddl:7:1:3", text) == text.removesuffix("/ddl done 7") + "#ddl done 7"
    assert _notice_text("gmail:fixture", text) == text
    assert _notice_text("ddl:8:1:3", text) == text
    err = ERRORS["many_pages"]
    legacy = "Pixiv 任务 #7 结束。" + err.replace("#pixiv ", "/pixiv ")
    assert _notice_text("pixiv:7:error:one", legacy) == "Pixiv 任务 #7 结束。" + err
    assert _notice_text("pixiv:8:error:one", legacy) == legacy
