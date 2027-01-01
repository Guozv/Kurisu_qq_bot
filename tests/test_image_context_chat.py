"""Historical and quoted images retain their conversation and speaker ownership."""
import base64
import copy
import json
import re
import struct
import zlib
from types import SimpleNamespace

import pytest

from apps.qqbot.router import Request, Router
from packages.core.chat import ChatService, ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.media import MediaRef, MediaUnavailable, PreparedMedia
from packages.core.websearch import SearchBundle, SearchResult


def image_for(number):
    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    pixels = bytes((0, number % 256, (number * 17) % 256, (number * 31) % 256))
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b"")
    return {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png).decode()}}


class RecordingLLM:
    def __init__(self):
        self.calls = []
        self.query=None

    async def complete_message(self,messages,**kwargs):
        if self.query:
            self.calls.append((copy.deepcopy(messages),copy.deepcopy(kwargs)))
            return {"role":"assistant","tool_calls":[{"id":"q"+str(len(self.calls)),"type":"function","function":{"name":"web_search","arguments":json.dumps({"query":self.query})}}]}
        return {"content":await self.complete(messages,**kwargs)}

    async def complete(self, messages, **kwargs):
        self.calls.append((copy.deepcopy(messages), copy.deepcopy(kwargs)))
        return "我看到了本轮提供的图片资料。"


class ImageMedia:
    def __init__(self):
        self.calls = []

    async def prepare(self, scope, refs):
        self.calls.append((scope.key, tuple(refs)))
        return PreparedMedia(images=tuple(image_for(int(ref.file_id)) for ref in refs if ref.kind == "image"))


class RecordingSearch:
    configured = True

    def __init__(self):
        self.calls = []

    async def search(self, scope, query):
        self.calls.append((scope.key, query))
        return SearchBundle(query, (SearchResult("相机 X100", "https://example.com/camera", "相机 X100 最新价格为 900 元。", "2026-11-03"),))


class RecordingResolver:
    def __init__(self, *, refs=(), context="", notes=()):
        self.calls = []
        serialized = json.dumps({"shared_message_context": [{
            "source": "quote", "speaker_id": 901, "speaker_name": "原发言者", "text": context,
            "image_numbers": list(range(1, len(refs) + 1)),
        }]}, ensure_ascii=False) if context else ""
        self.result = SimpleNamespace(refs=tuple(refs), context=serialized, notes=tuple(notes))

    async def resolve(self, scope, user_id, **kwargs):
        self.calls.append((scope.key, user_id, kwargs))
        return self.result


def make_chat(tmp_path, **overrides):
    values = {"data_dir": tmp_path, "bot_qq": 800, "owner_qq": 900,
              "allowed_groups": "100,200", "private_chat_role_reminder": False,
              "group_chat_role_reminder": False, "speech_enabled": False}
    settings = Settings(_env_file=None, **(values | overrides))
    db, llm, media, search = Database(settings.database_path), RecordingLLM(), ImageMedia(), RecordingSearch()
    chat = ChatService(settings, db, llm, media=media, search=search)
    return settings, db, llm, media, search, chat


def make_router(tmp_path, **overrides):
    settings, db, llm, media, search, chat = make_chat(tmp_path, **overrides)
    router = Router(settings, db, llm=llm)
    router.chat = chat
    return db, llm, media, search, router


def read_history(db, scope):
    conn = db.connect()
    try:
        row = conn.execute("SELECT messages FROM conversations WHERE scope=?", (scope.key,)).fetchone()
        return json.loads(row["messages"]) if row else []
    finally:
        conn.close()


def cache_rows(db, scope):
    conn = db.connect()
    try:
        return conn.execute("SELECT * FROM chat_images WHERE scope=?", (scope.key,)).fetchall()
    finally:
        conn.close()


def all_images(messages):
    return [part for message in messages if isinstance(message.get("content"), list)
            for part in message["content"] if part.get("type") == "image_url"]


def text_content(message):
    content = message["content"]
    return "\n".join(part["text"] for part in content if part.get("type") == "text") if isinstance(content, list) else content


def last_generation(llm):
    return next(messages for messages, kwargs in reversed(llm.calls) if kwargs.get("max_tokens") == 2048)


def select_next(llm, *keys):
    """Select originals on the next model request, validating the actual pre-read payload."""
    original = llm.complete_message
    selected = []

    async def choose(messages, **kwargs):
        assert not all_images(messages)
        names = [tool["function"]["name"] for tool in kwargs.get("tools", ())]
        assert "view_images" in names and "get_group_images" not in names
        prompt = json.dumps(messages, ensure_ascii=False)
        assert all(key in prompt for key in keys)
        selected.append(prompt)
        llm.calls.append((copy.deepcopy(messages), copy.deepcopy(kwargs)))
        llm.complete_message = original
        return {"role": "assistant", "tool_calls": [{
            "id": "select", "type": "function",
            "function": {"name": "view_images", "arguments": json.dumps({"image_ids": keys})},
        }]}

    llm.complete_message = choose
    return selected


def incoming(text="", **overrides):
    values = {"bot_id": 800, "user_id": 900, "kind": "private", "target_id": 900,
              "text": text, "nickname": "测试用户", "addressed": True}
    return Request(**(values | overrides))


@pytest.mark.parametrize("kind,target,user", [("private", 900, 900), ("group", 100, 901)])
async def test_followup_reloads_original_image_at_its_historical_user_turn(tmp_path, kind, target, user):
    _, db, llm, media, _, chat = make_chat(tmp_path)
    scope = ConversationScope(800, kind, target)
    await chat.reply(scope, user, "甲", "请看这张图", attachments=(MediaRef("image", "1"),), message_id=123)
    saved = read_history(db, scope)
    assert saved[0]["image_ids"] and all(re.fullmatch(r"[a-f0-9]{64}", item) for item in saved[0]["image_ids"])
    assert image_for(1)["image_url"]["url"] not in json.dumps(saved)
    if kind == "group":
        selected = select_next(llm, "P1")
    await chat.reply(scope, user, "甲", "继续解释上面图片里的内容", message_id=124)
    messages = last_generation(llm)
    assert all_images(messages) == [image_for(1)]
    assert len(media.calls) == 1
    if kind == "group":
        assert "请看这张图" in selected[0] and "成员1" in selected[0]
        assert "P1 M1 第1张" in str(messages)
    else:
        historical = next(message for message in messages if message["role"] == "user" and "请看这张图" in text_content(message))
        assert historical["content"][1] == image_for(1)
        assert all(set(message) == {"role", "content"} for message in messages)


async def test_history_originals_survive_recreating_chat_service(tmp_path):
    settings, db, _, media, search, chat = make_chat(tmp_path)
    scope = ConversationScope(800, "private", 900)
    await chat.reply(scope, 900, "主人", "保存这张图", attachments=(MediaRef("image", "2"),))
    llm = RecordingLLM()
    restarted = ChatService(settings, Database(settings.database_path), llm, media=media, search=search)
    await restarted.reply(scope, 900, "主人", "重新看看前面的图")
    assert all_images(last_generation(llm)) == [image_for(2)]
    assert cache_rows(db, scope)


async def test_cache_write_failure_preserves_the_already_generated_reply(tmp_path, monkeypatch):
    _, db, _, _, _, chat = make_chat(tmp_path)
    scope = ConversationScope(800, "private", 900)

    def unavailable(*args):
        raise MediaUnavailable("图片历史暂时无法保存，请稍后重试。")

    monkeypatch.setattr(chat.image_history, "save", unavailable)
    answer = await chat.reply(scope, 900, "主人", "看这张图", attachments=(MediaRef("image", "2"),))
    assert answer.startswith("我看到了本轮提供的图片资料。")
    assert any(word in answer for word in ("失败", "无法", "不可用"))
    assert read_history(db, scope)[-1]["content"].startswith("我看到了本轮提供的图片资料。")


async def test_cache_prune_failure_does_not_discard_committed_text_reply(tmp_path, monkeypatch):
    _, db, _, _, _, chat = make_chat(tmp_path)
    scope = ConversationScope(800, "private", 900)

    def unavailable(*args):
        raise MediaUnavailable("图片历史暂时无法清理，请稍后重试。")

    monkeypatch.setattr(chat.image_history, "prune", unavailable)
    answer = await chat.reply(scope, 900, "主人", "普通文字聊天")
    assert answer.startswith("我看到了本轮提供的图片资料。")
    assert read_history(db, scope)[-1]["content"].startswith("我看到了本轮提供的图片资料。")


@pytest.mark.parametrize("other", [
    ConversationScope(800, "group", 100),
    ConversationScope(800, "group", 200),
    ConversationScope(800, "private", 901),
    ConversationScope(801, "private", 900),
])
async def test_private_history_image_never_appears_in_other_conversation(tmp_path, other):
    _, _, llm, _, _, chat = make_chat(tmp_path)
    await chat.reply(ConversationScope(800, "private", 900), 900, "主人", "私人图片", attachments=(MediaRef("image", "3"),))
    await chat.reply(other, 901, "其他用户", "解释前面的图")
    assert all_images(last_generation(llm)) == []


async def test_group_image_retains_original_speaker_when_another_member_follows_up(tmp_path):
    _, _, llm, _, _, chat = make_chat(tmp_path)
    scope = ConversationScope(800, "group", 100)
    await chat.reply(scope, 901, "甲", "这是我的图片", attachments=(MediaRef("image", "4"),), message_id=4)
    selected = select_next(llm, "P1")
    await chat.reply(scope, 902, "乙", "解释甲刚才的图片")
    messages = last_generation(llm)
    assert "成员2" in selected[0] and "这是我的图片" in selected[0]
    assert all_images(messages) == [image_for(4)]
    assert "成员2" in str(messages) and '成员1 说：' in str(messages)


async def test_clear_removes_history_images_and_keeps_other_groups_images(tmp_path):
    _, db, llm, _, _, chat = make_chat(tmp_path)
    private = ConversationScope(800, "private", 900)
    group = ConversationScope(800, "group", 100)
    await chat.reply(private, 900, "主人", "私人图片", attachments=(MediaRef("image", "5"),))
    await chat.reply(group, 901, "甲", "群聊图片", attachments=(MediaRef("image", "6"),), message_id=6)
    await chat.clear(private)
    assert read_history(db, private) == [] and cache_rows(db, private) == []
    await chat.reply(private, 900, "主人", "上面的图是什么")
    assert all_images(last_generation(llm)) == []
    selected = select_next(llm, "P1")
    await chat.reply(group, 901, "甲", "上面的图是什么")
    assert "群聊图片" in selected[0] and "私人图片" not in selected[0]
    assert all_images(last_generation(llm)) == [image_for(6)]


async def test_missing_original_is_reported_and_never_sent_as_an_image(tmp_path):
    _, db, llm, _, _, chat = make_chat(tmp_path)
    scope = ConversationScope(800, "private", 900)
    await chat.reply(scope, 900, "主人", "图片内容", attachments=(MediaRef("image", "7"),))
    image_ids = read_history(db, scope)[0]["image_ids"]
    for path in (tmp_path / "images").rglob("*"):
        if path.name in image_ids:
            path.unlink()
    calls_before = len(llm.calls)
    answer = await chat.reply(scope, 900, "主人", "图里的文字具体是什么")
    assert all(not all_images(messages) for messages, _ in llm.calls[calls_before:])
    assert any(word in answer for word in ("过期", "失效", "重新", "不可用", "无法读取"))


async def test_old_turns_prune_originals_after_the_configured_memory_window(tmp_path):
    _, db, llm, _, _, chat = make_chat(tmp_path, chat_keep_turns=1)
    scope = ConversationScope(800, "private", 900)
    await chat.reply(scope, 900, "主人", "很早的图片", attachments=(MediaRef("image", "8"),))
    await chat.reply(scope, 900, "主人", "这一轮只聊文字")
    assert len(read_history(db, scope)) == 2
    assert cache_rows(db, scope) == []
    await chat.reply(scope, 900, "主人", "下一轮文字")
    assert all_images(last_generation(llm)) == []


async def test_current_and_history_images_share_the_per_request_limit(tmp_path):
    _, _, llm, _, _, chat = make_chat(tmp_path)
    scope = ConversationScope(800, "private", 900)
    for number in range(1, 6):
        await chat.reply(scope, 900, "主人", "图片资料", attachments=(MediaRef("image", str(number)),))
        assert len(all_images(last_generation(llm))) <= 4
    assert image_for(5) in all_images(last_generation(llm))
    await chat.reply(scope, 900, "主人", "比较前面的图片")
    images = all_images(last_generation(llm))
    assert len(images) <= 4 and image_for(5) in images and image_for(1) not in images


async def test_multimodal_switch_hides_cached_images_from_later_model_requests(tmp_path):
    _, db, llm, _, _, chat = make_chat(tmp_path)
    scope = ConversationScope(800, "private", 900)
    await chat.reply(scope, 900, "主人", "图片资料", attachments=(MediaRef("image", "9"),))
    db.set_state("features", "multimodal", False)
    await chat.reply(scope, 900, "主人", "继续这个话题")
    assert all_images(last_generation(llm)) == []


async def test_followup_image_search_identifies_cached_image_without_exporting_history(tmp_path, monkeypatch):
    _, _, llm, _, search, chat = make_chat(tmp_path)
    scope = ConversationScope(800, "private", 900)
    await chat.reply(scope, 900, "主人", "私人背景不得传给搜索 PRIVATE-BACKGROUND", attachments=(MediaRef("image", "10"),))
    llm.query="相机 X100 最新价格"
    await chat.reply(scope, 900, "主人", "帮我联网查图里相机的最新价格")
    assert any(image_for(10) in all_images(ms) for ms,kw in llm.calls if kw.get("tools"))
    assert search.calls == [(scope.key, "相机 X100 最新价格")]
    assert "PRIVATE-BACKGROUND" not in search.calls[0][1]
    assert image_for(10) in all_images(last_generation(llm))


@pytest.mark.parametrize("request_values", [
    {"user_id": 901},
    {"kind": "group", "target_id": 999, "user_id": 901},
    {"kind": "group", "target_id": 100, "user_id": 901, "addressed": False},
    {"bot_id": 801},
])
async def test_quoted_or_forwarded_messages_are_never_resolved_before_permission(tmp_path, request_values):
    _, llm, media, search, router = make_router(tmp_path)
    resolver = RecordingResolver(refs=(MediaRef("image", "11"),))
    router.message_images = resolver
    request = incoming("看看引用图片", reply_message_id=123, forward_ids=("forward-123",), **request_values)
    assert await router.handle(request) is None
    assert resolver.calls == media.calls == search.calls == llm.calls == []


async def test_quoted_image_is_downloaded_then_used_with_current_speaker_and_quote_context(tmp_path):
    _, llm, media, _, router = make_router(tmp_path)
    resolver = RecordingResolver(refs=(MediaRef("image", "12"),), context="引用发言者 901 的图片和说明 QUOTED-CAPTION")
    router.message_images = resolver
    answer = await router.handle(incoming("看看引用的图", reply_message_id=123))
    assert answer
    assert resolver.calls[0][0:2] == ("800:private:900", 900)
    assert resolver.calls[0][2]["reply_message_id"] == 123
    assert media.calls[0][1] == resolver.result.refs
    messages = last_generation(llm)
    assert all_images(messages) == [image_for(12)]
    assert "QUOTED-CAPTION" in json.dumps(messages, ensure_ascii=False)


@pytest.mark.parametrize("kind,target,user", [("private", 900, 900), ("group", 100, 901)])
@pytest.mark.parametrize("question", ["图片说了什么", "请识别截图文字", "这张图片里有什么？"])
async def test_quote_reading_reaches_vision_in_one_turn_without_retrieval(
        tmp_path, kind, target, user, question):
    _, llm, media, search, router = make_router(
        tmp_path, refine_enabled=False, llm_base_url="https://models.example.org/v1", llm_model="test", vision_model="test-vision")
    router.message_images = RecordingResolver(refs=(MediaRef("image", "31"),), context="引用原图")
    answer = await router.handle(incoming(question, kind=kind, target_id=target, user_id=user,
                                         reply_message_id=123))
    assert "要查哪个主题" not in answer
    assert not search.calls and len(llm.calls) == 1
    assert len(media.calls) == 1
    messages = last_generation(llm)
    assert messages[-1]["content"][1] == image_for(31)
    assert llm.calls[-1][1]["model"] == "test-vision"


async def test_forward_only_message_can_start_image_chat_without_plain_text(tmp_path):
    _, llm, media, _, router = make_router(tmp_path)
    resolver = RecordingResolver(refs=(MediaRef("image", "13"),), context="转发聊天图片资料")
    router.message_images = resolver
    answer = await router.handle(incoming(forward_ids=("forward-123",)))
    assert answer and llm.calls
    assert resolver.calls[0][2]["forward_ids"] == ("forward-123",)
    assert media.calls[0][1] == resolver.result.refs
    assert all_images(last_generation(llm)) == [image_for(13)]


async def test_search_command_can_resolve_quoted_image_before_entity_lookup(tmp_path, monkeypatch):
    _, llm, _, search, router = make_router(tmp_path)
    resolver = RecordingResolver(refs=(MediaRef("image", "14"),))
    router.message_images = resolver
    llm.query="相机 X100 最新价格"
    answer = await router.handle(incoming("查图里这款相机最新价格", reply_message_id=123))
    assert answer and resolver.calls
    assert any(image_for(14) in all_images(ms) for ms,kw in llm.calls if kw.get("tools"))
    assert search.calls == [("800:private:900", "相机 X100 最新价格")]


async def test_failed_quote_cannot_silently_substitute_a_previous_image(tmp_path):
    _, llm, _, _, router = make_router(tmp_path)
    await router.handle(incoming("之前的图片", attachments=(MediaRef("image", "21"),)))
    before = len(llm.calls)
    router.message_images = RecordingResolver(notes=("无法确认引用消息属于当前聊天，请重新发送。",))
    answer = await router.handle(incoming("看看引用的图片", reply_message_id=777))
    assert "无法确认" in answer and len(llm.calls) == before


@pytest.mark.parametrize("text", ["接着聊吧", "图三的战绩", "这张图"])
async def test_plain_text_quote_still_chats_when_images_are_disabled(tmp_path, text):
    db, llm, media, _, router = make_router(tmp_path)
    db.set_state("features", "multimodal", False)
    resolver = RecordingResolver()
    router.message_images = resolver
    answer = await router.handle(incoming(text, reply_message_id=777))
    assert answer and llm.calls and resolver.calls == media.calls == []


async def test_direct_image_and_quote_keep_correct_image_numbers(tmp_path):
    _, llm, _, _, router = make_router(tmp_path)
    router.message_images = RecordingResolver(refs=(MediaRef("image", "23"),), context="引用者的图片")
    await router.handle(incoming("比较两张图片", attachments=(MediaRef("image", "22"),), reply_message_id=777))
    user = text_content(last_generation(llm)[-1])
    assert '"image_numbers": [2]' in user
    assert all_images(last_generation(llm)) == [image_for(22), image_for(23)]


async def test_group_reaction_and_quoted_photo_have_distinct_owners_and_numbers(tmp_path):
    _, llm, _, search, router = make_router(tmp_path, refine_enabled=False)
    router.message_images = RecordingResolver(refs=(MediaRef("image", "23"),), context="这是我做的蛋糕")
    await router.handle(incoming(kind="group", target_id=100, user_id=902,
                                 attachments=(MediaRef("image", "22", sticker_hint=True),),
                                 reply_message_id=777))
    messages = last_generation(llm)
    assert all_images(messages) == [image_for(22), image_for(23)]
    policy = "".join(m["content"] for m in messages if m["role"] == "system")
    assert "第1张标为表情" in policy and "第2张标为表情" not in policy
    context = [m["content"] for m in messages if m["role"] == "user" and isinstance(m["content"], str)]
    assert any("成员2" in m and "这是我做的蛋糕" in m and "2" in m.split("蛋糕")[-1] for m in context)
    assert "这是我做的蛋糕" not in policy and not search.calls


async def test_quoted_sticker_hint_survives_router_and_does_not_change_the_speaker(tmp_path):
    from packages.core.media import MediaService

    _, llm, _, search, router = make_router(tmp_path, refine_enabled=False)
    def inline(i):
        return "base64://" + image_for(i)["image_url"]["url"].split(",", 1)[1]

    router.chat.media = MediaService(router.settings)
    router.message_images = RecordingResolver(
        refs=(MediaRef("image", inline(3), sticker_hint=True),), context="朋友发的表情")
    await router.handle(incoming(kind="group", target_id=100, user_id=902, reply_message_id=777,
                                 attachments=(MediaRef("image", inline(2)),)))
    messages = last_generation(llm)
    assert all_images(messages) == [image_for(2), image_for(3)]
    system = "".join(m["content"] for m in messages if m["role"] == "system")
    assert "第2张标为表情" in system and "第1张标为表情" not in system
    assert "前1张图是成员1直接发送" in system and "朋友发的表情" not in system
    assert not search.calls
