"""Offline tests for per-group member profiles, alias matching, routing, and commands."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from apps.qqbot.router import Request, Router
from packages.core.autoreply import AutoReplyStore, format_judge_context, should_auto_reply
from packages.core.chat import ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.group_history import GroupContext
from packages.core.group_profiles import GroupProfileStore, _alias_in_text, _matchable_alias
from packages.core.group_view import GroupView


def _make_settings(tmp_path):
    return Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900, allowed_groups="101,102")


def _sample_bundle():
    return {
        "version": 1,
        "exported_at": "2026-12-18T00:00:00Z",
        "groups": {
            "101": {
                "group_id": 101,
                "group_name": "Alpha Lab",
                "enabled": True,
                "members": [
                    {
                        "user_id": 201,
                        "kind": "human",
                        "nickname": "Northwind",
                        "card": "AlphaLeader",
                        "aliases": ["lc", "Alpha", "队长"],
                        "bio": "Loves cooperative tactical shooters and evening five-stacks.",
                    },
                    {
                        "user_id": 202,
                        "kind": "human",
                        "nickname": "Starfield",
                        "card": "Stardust",
                        "aliases": ["星辰", "xchen", "数"],
                        "bio": "Plays strategy card games and benchmarks local models.",
                    },
                    {
                        "user_id": 301,
                        "kind": "bot",
                        "nickname": "HelperTwo",
                        "card": "MatchBot",
                        "aliases": ["MatchBot", "对局助手"],
                        "bio": "Automated match scoreboard bot.",
                    },
                    {
                        "user_id": 800,
                        "kind": "bot",
                        "nickname": "AlphaLeader",
                        "card": "SelfBot",
                        "aliases": ["KurisuSelf"],
                        "bio": "The bot itself.",
                    },
                ],
                "extra_references": [
                    {
                        "name": "Phantom",
                        "aliases": ["Ghost99"],
                        "note": "Unconfirmed nickname mentioned in card.",
                    }
                ],
            },
            "999": {
                "group_id": 999,
                "group_name": "Unallowed Group",
                "enabled": True,
                "members": [],
                "extra_references": [],
            },
        },
    }


def _make_router(tmp_path, *, llm_complete=None, gpt_complete=None, history_messages=()):
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        bot_qq=800,
        owner_qq=900,
        allowed_groups="101,102",
        onebot_access_token="synthetic",
        websearch_enabled=False,
        websearch_auto=False,
        cs_enabled=False,
        sticker_enabled=False,
        refine_enabled=False,
        group_context_enabled=bool(history_messages),
    )
    db = Database(settings.database_path)
    llm = SimpleNamespace(
        complete=AsyncMock(side_effect=llm_complete or (lambda *a, **kw: "收到。")),
        complete_message=AsyncMock(
            side_effect=lambda *a, **kw: {"role": "assistant", "content": llm_complete(*a, **kw) if llm_complete else "收到。"}
        ),
        configured=True,
    )
    router = Router(settings, db, llm=llm)
    router.chat.gpt_llm = SimpleNamespace(
        configured=True,
        model="gpt-6.3-astra",
        login=SimpleNamespace(
            status=lambda: {
                "connected": True,
                "plan": True,
                "model": "gpt-6.3-astra",
                "models": {"gpt-6.3-astra": "gpt-6.3-astra"},
            }
        ),
        complete=AsyncMock(side_effect=gpt_complete or (lambda *a, **kw: "好的，我看懂了。")),
        complete_message=AsyncMock(
            side_effect=lambda *a, **kw: {"role": "assistant", "content": gpt_complete(*a, **kw) if gpt_complete else "好的，我看懂了。"}
        ),
    )
    router.group_history = SimpleNamespace(
        configured=bool(history_messages),
        fetch=AsyncMock(return_value=GroupContext("800:group:101", tuple(history_messages))),
    )
    return router, db, settings


def test_alias_matching_boundaries():
    assert _matchable_alias("lc") is True
    assert _matchable_alias("21") is True
    assert _matchable_alias("数") is False
    assert _matchable_alias(".") is False
    assert _matchable_alias("……") is False

    assert _alias_in_text("lc", "lc在吗") is True
    assert _alias_in_text("lc", "喊LC一起打") is True
    assert _alias_in_text("lc", "welcome to localhost") is False
    assert _alias_in_text("21", "叫21上线") is True
    assert _alias_in_text("21", "2021年的记录") is False
    assert _alias_in_text("y轴", "y轴怎么算") is True
    assert _alias_in_text("y轴", "my轴") is False
    assert _alias_in_text("星辰", "把星辰喊出来") is True
    assert _alias_in_text("数", "高等数学") is False


def test_store_import_crud_search_and_render(tmp_path):
    settings = _make_settings(tmp_path)
    db = Database(settings.database_path)
    store = GroupProfileStore(settings, db)

    summary = store.import_bundle(_sample_bundle(), allowed_groups=[101, 102])
    assert summary == {
        "imported_groups": [101],
        "skipped_groups": [999],
        "total_members": 4,
        "enabled_groups": [101],
    }
    assert store.enabled(101) is True
    assert store.enabled(102) is False
    assert store.is_bot(101, 301) is True
    assert store.is_bot(101, 800) is True
    assert store.is_bot(101, 201) is False

    # Alias lookup and mutation
    assert [m["user_id"] for m in store.find_by_alias(101, "lc")] == [201]
    assert [m["user_id"] for m in store.find_by_alias(101, "数")] == [202]
    updated = store.add_alias(101, 202, "XC")
    assert "XC" in updated["aliases"]
    assert "XC" in store.add_alias(101, 202, "xc")["aliases"]
    removed, after = store.remove_alias(101, 202, "XC")
    assert removed is True
    assert "XC" not in after["aliases"]

    store.set_bio(101, 202, "Updated synthetic bio")
    assert store.member(101, 202)["bio"] == "Updated synthetic bio"
    store.set_kind(101, 202, "bot")
    assert store.is_bot(101, 202) is True
    store.set_kind(101, 202, "human")

    # Render context connects active 成员N and mentioned offline alias + extra_reference
    gv = GroupView(800, 201)
    gv.member(201)
    rendered = store.render_context(
        101,
        gv,
        "帮我问下星辰和Ghost99和KurisuSelf来不来",
        active_uids=(201, 800),
    )
    assert "成员1（AlphaLeader / Northwind）" in rendered
    assert "Stardust / Starfield（当前未直接发言）" in rendered
    assert "[待确认称呼] Phantom（别名：Ghost99）" in rendered
    assert "其余成员称呼索引：MatchBot / HelperTwo[机器人](对局助手)" in rendered
    assert "SelfBot" not in rendered
    assert "KurisuSelf" not in rendered

    compact = store.render_context(101, gv, "喊对局助手", active_uids=(201,), compact=True)
    assert "[机器人]" in compact
    assert "其余成员称呼索引" not in compact

    # Global feature switch and per-group switch gate rendering
    db.set_state("features", "group_profiles", False)
    assert store.render_context(101, gv, "星辰", active_uids=(201,)) == ""
    db.set_state("features", "group_profiles", True)
    store.set_enabled(101, False)
    assert store.render_context(101, gv, "星辰", active_uids=(201,)) == ""

    store.clear_group(101)
    assert store.member(101, 201) is None


async def test_chat_gpt_and_autoreply_inject_profiles_and_skip_bots(tmp_path):
    ds_calls = []
    gpt_calls = []

    def ds_fn(messages, **kwargs):
        ds_calls.append((messages, kwargs))
        if kwargs.get("thinking") == "disabled":
            return "SKIP"
        return "我这就喊他。"

    def gpt_fn(messages, **kwargs):
        gpt_calls.append((messages, kwargs))
        return "星辰刚才不是还在摸鱼吗。"

    history = [
        {"message_id": "1", "speaker_id": 201, "speaker_name": "AlphaLeader", "text": "今晚五排缺一", "time": 1797000000},
    ]
    router, db, _ = _make_router(tmp_path, llm_complete=ds_fn, gpt_complete=gpt_fn, history_messages=history)
    router.chat.profiles.import_bundle(_sample_bundle(), allowed_groups=[101, 102])

    # DeepSeek addressed turn injects group profile context
    reply = await router.handle(Request(800, 201, "group", 101, "帮我喊下星辰", addressed=True, nickname="AlphaLeader", message_id=2))
    assert reply == "我这就喊他。"
    chat_calls = [call for call in ds_calls if call[1].get("thinking") != "disabled"]
    assert "get_member_profile" in {t["function"]["name"] for t in chat_calls[0][1]["tools"]}
    ds_prompt = "\n".join(m["content"] for m in chat_calls[0][0] if isinstance(m.get("content"), str))
    assert "AlphaLeader / Northwind" in ds_prompt
    assert "Stardust / Starfield" in ds_prompt

    # GPT addressed turn injects group profile context
    router.chat.backends.set_group(101, "gpt")
    gpt_reply = await router.handle(Request(800, 201, "group", 101, "星辰在干嘛", addressed=True, nickname="AlphaLeader", message_id=3))
    assert gpt_reply == "星辰刚才不是还在摸鱼吗。"
    gpt_prompt = "\n".join(m["content"] for m in gpt_calls[0][0] if isinstance(m.get("content"), str))
    assert "AlphaLeader / Northwind" in gpt_prompt
    assert "Stardust / Starfield" in gpt_prompt

    # Auto-reply judge sees compact profile context and skips bot speakers before calling LLM
    router.autoreply = AutoReplyStore(router.settings, db)
    router.autoreply.set_enabled(101, True)

    bot_req = Request(800, 301, "group", 101, "今日战报已生成", addressed=False, nickname="MatchBot", message_id=4)
    assert router._auto_reply_eligible(bot_req) is False
    assert await router.handle(bot_req) is None
    assert len(gpt_calls) == 1  # No extra GPT call for bot speaker

    human_req = Request(800, 201, "group", 101, "lc和星辰都还没上号", addressed=False, nickname="AlphaLeader", message_id=5)
    scope = ConversationScope(800, "group", 101)
    ctx = GroupContext("800:group:101", history)
    judge_text = format_judge_context(scope, human_req, ctx, router.settings.timezone, profiles=router.chat.profiles)
    assert "Stardust / Starfield" in judge_text
    assert "其余成员称呼索引" not in judge_text

    assert await should_auto_reply(router.chat, scope, human_req, group_context=ctx) is False
    assert len(gpt_calls) == 2


async def test_profile_plugin_commands_and_group_cleanup(tmp_path):
    router, _, _ = _make_router(tmp_path)
    router.chat.profiles.import_bundle(_sample_bundle(), allowed_groups=[101, 102])

    # Group or non-owner rejected
    denied_group = await router.handle(Request(800, 900, "group", 101, "#画像 状态", addressed=True))
    assert "私聊" in denied_group
    denied_user = await router.handle(Request(800, 201, "private", 201, "#画像 状态", addressed=True))
    assert denied_user is None

    # Status
    status = await router.handle(Request(800, 900, "private", 900, "#画像", addressed=True))
    assert "群 101（Alpha Lab）：已开启" in status
    assert "群友 2 人 · 机器人 2 个 · 待确认 1 条" in status
    assert "群 102：未开启" in status

    # Find, add alias, remove alias, bio, kind
    found = await router.handle(Request(800, 900, "private", 900, "#画像 查 101 lc", addressed=True))
    assert "QQ 201 [群友]" in found
    add_res = await router.handle(Request(800, 900, "private", 900, "#画像 别名增 101 201 新外号", addressed=True))
    assert "新外号" in add_res
    del_res = await router.handle(Request(800, 900, "private", 900, "#画像 别名删 101 201 新外号", addressed=True))
    assert "已从群 101 成员 201 删除别名" in del_res
    bio_res = await router.handle(Request(800, 900, "private", 900, "#画像 简介 101 201 会打FPS", addressed=True))
    assert "会打FPS" in bio_res
    kind_res = await router.handle(Request(800, 900, "private", 900, "#画像 标记 101 202 bot", addressed=True))
    assert "机器人" in kind_res
    assert router.chat.profiles.is_bot(101, 202) is True

    # Toggle enable/disable + Router.status()
    off_res = await router.handle(Request(800, 900, "private", 900, "#画像 关闭 101", addressed=True))
    assert "已关闭画像注入：101" in off_res
    on_res = await router.handle(Request(800, 900, "private", 900, "#画像 开启 101", addressed=True))
    assert "已开启画像注入：101" in on_res
    assert "群成员画像：101" in router.status()

    # #group remove cleans up group profiles
    await router.handle(Request(800, 900, "private", 900, "#group remove 101", addressed=True))
    assert router.chat.profiles.member(101, 201) is None
