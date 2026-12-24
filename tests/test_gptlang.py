"""Offline tests for the standalone GPTLangGenerator plugin (#龙语 / #gptlang)."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from apps.qqbot.router import Request, Router
from packages.core.admin_workspace import WorkspaceStore
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.gptlang import (
    MAX_INPUT_CHARS,
    REPLY_PROMPT,
    TRANSLATE_PROMPT,
    ParsedGptLang,
    parse_args,
    sanitize_output,
)


def _make_router(tmp_path, *, ds_reply="DS 龙语回复", gpt_reply="GPT 龙语回复", ds_configured=True, gpt_configured=True):
    settings = Settings(
        _env_file=None,
        bot_qq=800,
        owner_qq=201,
        data_dir=tmp_path,
        allowed_groups="101",
        chatgpt_chat_enabled=True,
        gptlang_enabled=True,
    )
    db = Database(settings.database_path)
    llm = SimpleNamespace(configured=ds_configured, complete=AsyncMock(return_value=ds_reply))
    router = Router(settings, db, llm=llm)
    gpt_llm = SimpleNamespace(configured=gpt_configured, complete=AsyncMock(return_value=gpt_reply))
    router.chat.gpt_llm = gpt_llm
    return router, db, llm, gpt_llm


def test_parse_args_modes_backends_quotes_and_management():
    assert parse_args("") == ParsedGptLang("help")
    assert parse_args("help") == ParsedGptLang("help")
    assert parse_args("帮助") == ParsedGptLang("help")
    assert parse_args("状态") == ParsedGptLang("status")
    assert parse_args("status") == ParsedGptLang("status")
    assert parse_args("后端 gpt") == ParsedGptLang("set_backend", backend="gpt")
    assert parse_args("backend ds") == ParsedGptLang("set_backend", backend="deepseek")
    assert parse_args("后端 bad").error

    assert parse_args("手柄失灵了") == ParsedGptLang("generate", mode="reply", backend=None, text="手柄失灵了")
    assert parse_args("回复 手柄失灵了") == ParsedGptLang("generate", mode="reply", backend=None, text="手柄失灵了")
    assert parse_args("翻译 这家店真难吃") == ParsedGptLang("generate", mode="translate", backend=None, text="这家店真难吃")
    assert parse_args("翻译 gpt 这家店真难吃") == ParsedGptLang("generate", mode="translate", backend="gpt", text="这家店真难吃")
    assert parse_args("gpt 翻译 这家店真难吃") == ParsedGptLang("generate", mode="translate", backend="gpt", text="这家店真难吃")
    assert parse_args("ds 回复 测试") == ParsedGptLang("generate", mode="reply", backend="deepseek", text="测试")

    # Quote fallbacks
    assert parse_args("", quoted_text="原消息") == ParsedGptLang("generate", mode="reply", backend=None, text="原消息")
    assert parse_args("翻译", quoted_text="原消息") == ParsedGptLang("generate", mode="translate", backend=None, text="原消息")
    assert parse_args("gpt 翻译", quoted_text="原消息") == ParsedGptLang("generate", mode="translate", backend="gpt", text="原消息")

    # Bare flags without text or quote return help
    assert parse_args("gpt") == ParsedGptLang("help")
    assert parse_args("ds") == ParsedGptLang("help")
    assert parse_args("翻译") == ParsedGptLang("help")
    assert parse_args("回复") == ParsedGptLang("help")

    assert "[CQ:" not in sanitize_output("hello [CQ:at,qq=all] [cq:face,id=1]")
    assert "**" not in REPLY_PROMPT
    cleaned = sanitize_output(
        "### 总结\n\n"
        "> 引用一句\n\n"
        "不过，**这次难吃并不一定意味着每次都难吃。** 😂\n\n"
        "- **个人口味**：因人而异。\n"
        "* **厨师发挥**：`可能失手`。\n"
        "参考 [点评](https://example.com) 🎉\n\n\n"
        "```text\n额外说明\n```\n"
        "残留**星号 [CQ:at,qq=all]"
    )
    assert "**" not in cleaned
    assert "###" not in cleaned
    assert "```" not in cleaned
    assert "`" not in cleaned
    assert "https://example.com" not in cleaned
    assert "[CQ:" not in cleaned
    assert "\n\n\n" not in cleaned
    assert "• 个人口味：因人而异。" in cleaned
    assert "• 厨师发挥：可能失手。" in cleaned
    assert "点评 🎉" in cleaned
    assert "😂" in cleaned
    assert "不过，这次难吃并不一定意味着每次都难吃。 😂" in cleaned


async def test_gptlang_reply_translate_backend_selection_and_isolation(tmp_path):
    router, db, ds_llm, gpt_llm = _make_router(tmp_path, ds_reply="不过，不一定意味着坏了。[CQ:at,qq=all]", gpt_reply="严格来说，这是 GPT 龙语。")

    # Default backend is DeepSeek; allowed group member works without @mention
    ans = await router.handle(Request(800, 202, "group", 101, "#龙语 我手柄失灵了", addressed=False))
    assert ans.startswith("不过，不一定意味着坏了。")
    assert "[CQ:" not in ans
    ds_call = ds_llm.complete.await_args
    assert ds_call.args[0][0] == {"role": "system", "content": REPLY_PROMPT}
    assert ds_call.args[0][1] == {"role": "user", "content": "我手柄失灵了"}
    assert gpt_llm.complete.await_count == 0

    # Translate mode wraps input in <原文> and scales max_tokens
    await router.handle(Request(800, 202, "group", 101, "#gptlang 翻译 " + "好" * 100, addressed=False))
    tr_call = ds_llm.complete.await_args
    assert tr_call.args[0][0] == {"role": "system", "content": TRANSLATE_PROMPT}
    assert "<原文>\n" + "好" * 100 + "\n</原文>" in tr_call.args[0][1]["content"]
    assert tr_call.kwargs["max_tokens"] == 900

    # Per-call GPT override uses reasoning_effort="low"
    ans_gpt = await router.handle(Request(800, 202, "group", 101, "#龙语 gpt 翻译 这家店真难吃", addressed=False))
    assert ans_gpt == "严格来说，这是 GPT 龙语。"
    gpt_call = gpt_llm.complete.await_args
    assert gpt_call.args[0][0] == {"role": "system", "content": TRANSLATE_PROMPT}
    assert gpt_call.kwargs["reasoning_effort"] == "low"

    # Quoted message fallback works without repeating text
    await router.handle(Request(800, 202, "group", 101, "#龙语 翻译", addressed=False, quoted_text="今天喝了三杯可乐"))
    assert "今天喝了三杯可乐" in ds_llm.complete.await_args.args[0][1]["content"]

    # Non-owner cannot switch default backend; owner can
    denied = await router.handle(Request(800, 202, "group", 101, "#龙语 后端 gpt", addressed=False))
    assert "仅供主人" in denied
    assert "已切换为" in await router.handle(Request(800, 201, "private", 201, "#龙语 后端 gpt"))
    assert "默认后端：GPT (gpt)" in await router.handle(Request(800, 202, "group", 101, "#龙语 状态", addressed=False))
    await router.handle(Request(800, 202, "group", 101, "#龙语 默认走GPT", addressed=False))
    assert gpt_llm.complete.await_count == 2

    # Explicit ds override still routes to DeepSeek even when default is GPT
    await router.handle(Request(800, 202, "group", 101, "#龙语 ds 强制走DS", addressed=False))
    assert ds_llm.complete.await_args.args[0][1]["content"] == "强制走DS"

    # Input length guard
    too_long = await router.handle(Request(800, 202, "group", 101, "#龙语 " + "字" * (MAX_INPUT_CHARS + 1), addressed=False))
    assert "输入过长" in too_long

    # Full isolation: zero conversation rows and zero profile writes
    with db.connect() as c:
        assert c.execute("SELECT count(*) FROM conversations").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM profile_documents").fetchone()[0] == 0


async def test_gptlang_permissions_feature_toggle_help_and_unavailable_backends(tmp_path):
    router, db, ds_llm, gpt_llm = _make_router(tmp_path, ds_configured=False, gpt_configured=False)

    # Unallowed group and non-owner private denied
    assert await router.handle(Request(800, 202, "group", 999, "#龙语 测试", addressed=False)) is None
    assert await router.handle(Request(800, 202, "private", 202, "#龙语 测试")) is None

    # Blacklisted member denied
    router.blacklist.add(202, 101)
    assert await router.handle(Request(800, 202, "group", 101, "#龙语 测试", addressed=False)) is None
    router.blacklist.remove(202, 101)

    # Unavailable backend errors explain the fallback option
    assert "DeepSeek 后端未配置" in await router.handle(Request(800, 202, "group", 101, "#龙语 ds 你好", addressed=False))
    assert "GPT 后端当前未启用" in await router.handle(Request(800, 202, "group", 101, "#龙语 gpt 你好", addressed=False))

    # Help entry and admin Workspace flag
    help_text = await router.handle(Request(800, 202, "group", 101, "#help 龙语", addressed=False))
    assert "龙语生成器" in help_text and "#龙语 翻译" in help_text
    assert WorkspaceStore(router.settings, db).flags()["gptlang"] is True

    # Independent feature toggle works
    assert "已关闭" in await router.handle(Request(800, 201, "private", 201, "#feature gptlang off"))
    assert await router.handle(Request(800, 202, "group", 101, "#龙语 你好", addressed=False)) == "该功能已关闭。"
    assert WorkspaceStore(router.settings, db).flags()["gptlang"] is False
    assert "已开启" in await router.handle(Request(800, 201, "private", 201, "#feature gptlang on"))
    assert WorkspaceStore(router.settings, db).flags()["gptlang"] is True
