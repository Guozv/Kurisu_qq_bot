"""Context and privacy contracts after retiring the separate query planner."""

import json
from types import SimpleNamespace

import pytest

from apps.qqbot.registry import load_plugins
from apps.qqbot.router import Request, Router
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.group_history import GroupContext
from packages.core.knowledge import clean_source_footer, show_sources
from packages.core.media import PreparedMedia
from packages.core.websearch import SearchBundle, SearchResult


class Model:
    def __init__(self):
        self.inputs = []
        self.external = False

    async def complete_message(self, messages, **kw):
        self.inputs.append(messages)
        if self.external:
            return {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "a",
                        "type": "function",
                        "function": {
                            "name": "web_search",
                            "arguments": json.dumps({"query": "无畏契约 教学"}),
                        },
                    }
                ],
            }
        return {"role": "assistant", "content": "那波我没看到画面，最后一个在哪个点？"}

    async def complete(self, messages, **kw):
        self.inputs.append(messages)
        return "那波我没看到画面。" if not self.external else "有基础教学资料。"


class Search:
    configured = True

    def __init__(self):
        self.calls = []

    async def search(self, scope, query):
        self.calls.append((scope.key, query))
        return SearchBundle(
            query, (SearchResult("无畏契约 教学", "https://example.org/guide", "基础教学资料。"),)
        )


def setup(tmp_path):
    cfg = Settings(
        _env_file=None,
        data_dir=tmp_path,
        bot_qq=8,
        owner_qq=9,
        allowed_groups="10,11",
        group_chat_persona="kurisu",
        refine_enabled=False,
    )
    db = Database(cfg.database_path)
    model = Model()
    search = Search()
    router = Router(cfg, db, llm=model)
    router.chat.search = search
    return router, model, search


@pytest.mark.asyncio
async def test_private_and_group_history_do_not_cross_during_native_search(tmp_path):
    router, m, s = setup(tmp_path)
    for kind, target, user, marker in [
        ("private", 9, 9, "私聊背景"),
        ("group", 11, 5, "另一群背景"),
        ("group", 10, 4, "当前群背景"),
    ]:
        await router.handle(Request(8, user, kind, target, marker, nickname="成员甲"))
    m.external = True
    await router.handle(Request(8, 5, "group", 10, "查无畏契约教学", nickname="成员乙"))
    data = json.dumps(m.inputs[-1], ensure_ascii=False)
    assert "当前群背景" in data and "另一群背景" not in data and "私聊背景" not in data
    assert s.calls == [("8:group:10", "无畏契约 教学")]
    assert "成员乙" not in s.calls[0][1]
    assert json.loads(m.inputs[-1][-1]["content"])["speaker_id"] == 5


@pytest.mark.asyncio
async def test_quoted_round_is_one_natural_reply_without_search_or_clarify_template(tmp_path):
    router, m, s = setup(tmp_path)

    class History:
        configured = True

        async def fetch(self, scope, **kwargs):
            return GroupContext(
                scope.key, ({"role": "user", "speaker_id": 4, "text": "杀四剩一的残局", "time": 1},)
            )

    async def quote(*args):
        return PreparedMedia(text_quote_only=True), json.dumps(
            {"shared_message_context": [{"source": "quote", "text": "评价一下刚才那个残局"}]},
            ensure_ascii=False,
        )

    router.group_history = History()
    router.prepare_request_media = quote
    result = await router.handle(
        Request(8, 5, "group", 10, "队友那次四杀还剩一个", nickname="成员乙", reply_message_id=123)
    )
    assert "没看到画面" in result and len(m.inputs) == 1 and not s.calls
    payload = json.dumps(m.inputs[0], ensure_ascii=False)
    assert all(
        x in payload for x in ("牧濑红莉栖", "杀四剩一的残局", "评价一下刚才那个残局", "队友那次四杀还剩一个")
    )
    assert "你指的是哪个具体对象" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["#search", "#搜", "#websearch"])
@pytest.mark.parametrize("where", ["private", "group"])
async def test_retired_commands_are_not_registered_and_cannot_fall_through(tmp_path, command, where):
    router, m, s = setup(tmp_path)
    assert not hasattr(router, "search_chat")
    assert command[1:] not in {name for p in load_plugins() for name in p.commands}
    r = Request(
        8, 9 if where == "private" else 5, where, 9 if where == "private" else 10, command + " Python"
    )
    assert await router.handle(r) is None and not m.inputs and not s.calls
    help_text = await router.handle(Request(8, 9, "private", 9, "#help"))
    assert "#search " not in help_text and "#websearch" not in help_text and "#搜 " not in help_text


@pytest.mark.asyncio
async def test_unaddressed_group_is_never_given_a_tool(tmp_path):
    router, m, s = setup(tmp_path)
    router.group_history = SimpleNamespace(configured=False)
    assert await router.handle(Request(8, 5, "group", 10, "Python 最新版本", addressed=False)) is None
    assert not s.calls and not m.inputs


def test_source_presentation_and_legacy_footer_cleanup_do_not_destroy_links():
    assert not show_sources("Python，别列来源", True)
    assert show_sources("Python，给我原文")
    assert show_sources("这不对，请给我来源")
    assert not show_sources("Python, no sources please", True)
    assert not show_sources("Python 是什么")
    text = "文档：https://example.com/docs\n\n来源：\n[1] 测试\nhttps://example.com/source"
    assert clean_source_footer(text) == "文档：https://example.com/docs"
