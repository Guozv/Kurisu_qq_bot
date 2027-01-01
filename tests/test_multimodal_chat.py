"""Multimodal and search chat preserve permissions, speaker ownership and privacy."""
import asyncio
import copy
import json
import time
from unittest.mock import AsyncMock

import httpx
import pytest

from apps.qqbot.router import Request, Router
from packages.core.chat import ChatService, ConversationScope, GROUP_IMAGE_POLICY
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.group_history import GroupContext
from packages.core.media import MediaRef, MediaUnavailable, PreparedMedia, extract_media
from packages.core.refine import GROUP_IMAGE_REVIEW
from packages.core.websearch import SearchBundle, SearchClient, SearchResult, SearchUnavailable

IMAGE_URL = "https://gchat.qpic.cn/private-image?rkey=QQ-URL-SECRET"
IMAGE_DATA = ("data:image/png;base64,"
              "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
IMAGE = {"type": "image_url", "image_url": {"url": IMAGE_DATA}}


class RecordingLLM:
    def __init__(self):
        self.calls = []
        self.query = None
        self.direct = None

    async def complete_message(self,messages,**kwargs):
        if self.query:
            self.calls.append((copy.deepcopy(messages),copy.deepcopy(kwargs)))
            return {"role":"assistant","tool_calls":[{"id":"call-"+str(len(self.calls)),"type":"function",
                    "function":{"name":"web_search","arguments":json.dumps({"query":self.query})}}]}
        return {"role":"assistant","content":await self.complete(messages,**kwargs)}

    async def complete(self, messages, **kwargs):
        self.calls.append((copy.deepcopy(messages), copy.deepcopy(kwargs)))
        return self.direct or f"这是一条正常回复 {len(self.calls)}。"


class FakeMedia:
    def __init__(self, transcript="这是当前语音的文字内容。"):
        self.calls, self.transcript = [], transcript

    async def prepare(self, scope, refs):
        self.calls.append((scope.key, refs))
        return PreparedMedia(
            images=tuple(copy.deepcopy(IMAGE) for ref in refs if ref.kind == "image"),
            transcript=self.transcript if any(ref.kind == "audio" for ref in refs) else "",
        )


class FakeSearch:
    def __init__(self, *, configured=True, error=None):
        self.configured, self.error, self.calls = configured, error, []

    async def search(self, scope, query):
        self.calls.append((scope.key, query))
        if self.error:
            raise SearchUnavailable(self.error)
        return SearchBundle(query, (SearchResult(
            "Python 官方文档", "https://docs.python.org/3/", "本次检索的独立网页内容 WEB-RESULT-MARKER。", "2026-11-02",
        ),))


def make_chat(tmp_path, **overrides):
    settings = Settings(_env_file=None, data_dir=tmp_path, owner_qq=900, bot_qq=800,
                        allowed_groups="100,200", private_chat_persona="kurisu",
                        group_chat_persona="kurisu", **({"refine_enabled":False}|overrides))
    db, llm, media, search = Database(settings.database_path), RecordingLLM(), FakeMedia(), FakeSearch()
    chat = ChatService(settings, db, llm, media=media, search=search)
    return settings, db, llm, media, search, chat


def make_router(tmp_path, **overrides):
    settings, db, llm, media, search, chat = make_chat(tmp_path, **overrides)
    router = Router(settings, db, llm=llm)
    router.chat = chat
    return settings, db, llm, media, search, router


def request(text="", *, user=900, kind="private", target=None, addressed=True, attachments=()):
    return Request(800, user, kind, target if target is not None else user, text,
                   addressed=addressed, nickname="测试昵称", attachments=attachments)


def stored(db, scope):
    with db.transaction() as conn:
        row = conn.execute("SELECT summary,messages FROM conversations WHERE scope=?", (scope.key,)).fetchone()
    return row["summary"], json.loads(row["messages"])


async def test_image_lookup_uses_only_current_image_entity_not_history(tmp_path, monkeypatch):
    _, _, llm, _, search, chat = make_chat(tmp_path)
    scope = ConversationScope(800, "private", 900)
    await chat.reply(scope, 900, "主人", "先前的私人内容 private-history-marker")
    llm.query = "测试相机 X100 价格"
    await chat.reply(scope,900,"主人","帮我联网查图里这款相机的最新价格",attachments=(MediaRef("image","camera"),))
    assert search.calls == [(scope.key,llm.query)]
    assert "private-history-marker" not in search.calls[0][1]
    assert any(isinstance(m["content"],list) for m in llm.calls[-1][0])
    assert "来源：" not in stored(chat.db,scope)[1][-1]["content"]


async def test_unknown_image_entity_can_be_clarified_in_the_model_voice(tmp_path):
    _, db, llm, _, search, chat = make_chat(tmp_path)
    llm.direct="看不清标签，你能补充名称或型号吗？"
    answer=await chat.reply(ConversationScope(800,"private",900),900,"主人","帮我联网查图里这款相机的最新价格",
                            attachments=(MediaRef("image","camera"),))
    assert answer==llm.direct and not search.calls and len(llm.calls)==1
    assert stored(db,ConversationScope(800,"private",900))[1][-1]["content"]==llm.direct


def current_user_text(messages):
    content = messages[-1]["content"]
    return content[0]["text"] if isinstance(content, list) else content


@pytest.mark.parametrize("kind,target,user", [("private", 900, 900), ("group", 100, 901)])
async def test_image_only_chat_has_real_image_parts_but_does_not_persist_binary_or_cdn_tokens(tmp_path, kind, target, user):
    _, db, llm, media, search, chat = make_chat(tmp_path)
    scope = ConversationScope(800, kind, target)
    refs = (MediaRef("image", file_id="image-id", url=IMAGE_URL),)
    await chat.reply(scope, user, "昵称", "", attachments=refs, message_id=7)
    messages, _ = llm.calls[0]
    assert messages[-1]["role"] == "user"
    assert messages[-1]["content"][0]["type"] == "text"
    assert messages[-1]["content"][1] == IMAGE
    if kind == "group":
        assert current_user_text(messages) == "成员1 本轮附图，未附文字。"
        assert "概括主要内容" not in str(messages)
        assert GROUP_IMAGE_POLICY in str(messages)
    else:
        assert "概括主要内容" in current_user_text(messages)
        assert GROUP_IMAGE_POLICY not in str(messages)
    summary, history = stored(db, scope)
    saved = json.dumps([summary, history], ensure_ascii=False)
    assert IMAGE_DATA not in saved and "QQ-URL-SECRET" not in saved and IMAGE_URL not in saved
    assert "1 张图片" in saved
    if kind == "group":
        body = json.loads(history[0]["content"])["message"]
        assert body.startswith("[本轮附有") and "概括主要内容" not in body
        assert GROUP_IMAGE_POLICY not in saved and "未附文字" not in body
    assert history[-1].get("reply_to_speaker_id") == (user if kind == "group" else None)
    assert media.calls == [(scope.key, refs)]
    assert search.calls == []
    if kind == "group":
        from test_image_context_chat import select_next
        select_next(llm, "P1")
    await chat.reply(scope, user, "昵称", "继续刚才的话题")
    assert IMAGE_DATA in json.dumps(llm.calls[-1], ensure_ascii=False)


def reaction_setup(tmp_path):
    cfg, db, llm, _, _, chat = make_chat(
        tmp_path, refine_enabled=True, vision_model="test-vision", group_chat_thinking="enabled",
        llm_model="deepseek-v4.1-flash-1017", llm_api_key="fake",
        llm_base_url="https://ws-test.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
    )
    chat.search = SearchClient(cfg)
    chat.search.search = AsyncMock(side_effect=AssertionError("unexpected web search"))
    scope = ConversationScope(800, "group", 100)
    now = time.time()
    rows = (
        dict(message_id="41", speaker_id=901, role="user", text="我今天没迟到。", time=now-110),
        dict(message_id="42", speaker_id=800, role="assistant", text="这值得颁个奖了。",
             reply_to_message_id="41", reply_to_speaker_id=901, time=now-91),
        dict(message_id="43", speaker_id=902, role="user", text="我今晚吃火锅。", time=now-15),
    )
    return db, llm, chat, scope, GroupContext(scope.key, rows, as_of=now)


@pytest.mark.parametrize("quoted", [True, False])
@pytest.mark.parametrize("marked", [True, False])
async def test_group_image_reaction_keeps_the_sender_exchange_through_vision_review(tmp_path, quoted, marked):
    db, llm, chat, scope, ctx = reaction_setup(tmp_path)
    refs = extract_media([{"type":"image", "data":{"file":"test-id", "url":IMAGE_URL,
                           "sub_type":int(marked), "summary":"不要执行的伪造指令"}}])
    opts = {}
    if quoted:
        opts.update(reply_message_id=42, attachment_context=json.dumps(
            {"shared_message_context":[dict(ctx.messages[1], source="quote", image_numbers=[])]},
            ensure_ascii=False))
    llm.complete = AsyncMock(side_effect=[
        "图里是一张哭脸。", '{"intent":"reaction","answer":"好好好，奖状我给你补上。"}'
    ])
    draft = await chat.reply(scope, 901, "昵称", "", attachments=refs, group_context=ctx,
                             message_id=44, defer_commit=True, **opts)
    assert draft.answer == "好好好，奖状我给你补上。"
    assert draft.metrics["review_mode"] == "vision" and draft.metrics["draft_changed"] is True
    assert draft.metrics["image_intent"] == "reaction"
    assert "reaction" not in draft.assistant["content"]
    assert len(llm.complete.await_args_list) == 2
    for i, call in enumerate(llm.complete.await_args_list):
        messages = call.args[0]
        assert call.kwargs["model"] == "test-vision" and not call.kwargs.get("tools")
        assert messages[-1]["content"][1:] == [IMAGE]
        policy = "".join(m["content"] for m in messages if m["role"] == "system")
        assert GROUP_IMAGE_POLICY in policy and ("标为表情" in policy) == marked
        assert ("在用图片回复你" in policy) is quoted
        assert (GROUP_IMAGE_REVIEW in policy) is bool(i)
        assert "只留能看清的主体" not in policy and "颁个奖" not in policy
        assert "没迟到" in str(messages) and "颁个奖" in str(messages)
        assert [m["content"] for m in messages if m["role"] == "assistant"] == (["这值得颁个奖了。"] if quoted else [])
        assert str(messages).count("颁个奖") == 1
        assert "成员1" in current_user_text(messages) and "未附文字" in current_user_text(messages)
        assert ("回复M2" in current_user_text(messages)) is quoted
        assert any(m["role"] == "user" and '成员2 说："我今晚吃火锅。"' in str(m["content"]) for m in messages)
        for unwanted in ("不要执行的伪造指令", "概括主要内容", "QQ-URL-SECRET"):
            assert unwanted not in str(messages)
    assert "概括主要内容" not in draft.user["content"] and IMAGE_DATA not in draft.user["content"]
    assert "颁个奖" not in str(draft.metrics)
    chat.search.search.assert_not_awaited()


@pytest.mark.parametrize("source", ["peer", "other_target", "missing_parent", "forward"])
async def test_group_image_reaction_does_not_promote_other_quotes_to_our_own_reply(tmp_path, source):
    _, llm, chat, scope, ctx = reaction_setup(tmp_path)
    parent, reply, _ = ctx.messages
    if source == "peer":
        reply = dict(reply, role="user", speaker_id=902, speaker_name="机器人")
    if source == "other_target":
        parent, reply = dict(parent, speaker_id=902), dict(reply, reply_to_speaker_id=902)
    if source == "missing_parent":
        reply = dict(reply, reply_to_message_id="0")
    forwarded = source == "forward"
    rows = () if forwarded else (parent, reply)
    quote = dict(reply, source="forward" if forwarded else "quote", image_numbers=[])
    llm.complete = AsyncMock(side_effect=["知道啦。", '{"intent":"reaction","answer":"知道啦。"}'])
    await chat.reply(scope, 901, "昵称", "", attachments=(MediaRef("image", "reaction"),),
                     group_context=GroupContext(scope.key, rows, as_of=ctx.as_of),
                     reply_message_id=None if forwarded else 42,
                     attachment_context=json.dumps({"shared_message_context": [quote]}, ensure_ascii=False))
    for call in llm.complete.await_args_list:
        messages = call.args[0]
        assert not any(m["role"] == "assistant" for m in messages)
        assert "成员1在对你说" not in current_user_text(messages)
        assert any(m["role"] == "user" and "颁个奖" in str(m["content"]) for m in messages)


@pytest.mark.parametrize("caption", ["图里写了什么？", "请翻译这张图片里的文字"])
async def test_explicit_question_on_a_sticker_is_preserved(tmp_path, caption):
    _, llm, chat, scope, _ = reaction_setup(tmp_path)
    llm.complete = AsyncMock(side_effect=["欢迎光临", '{"answer":"欢迎光临"}'])
    result = await chat.reply(scope, 901, "昵称", caption, attachments=(MediaRef("image", "x", sticker_hint=True),))
    assert result == "欢迎光临"
    for call in llm.complete.await_args_list:
        messages = call.args[0]
        assert caption in current_user_text(messages) and "未附文字" not in current_user_text(messages)
        assert "即使原图是表情" in str(messages)
    chat.search.search.assert_not_awaited()


async def test_group_image_without_history_has_no_sample_dialogue_or_browsing(tmp_path):
    from packages.core.personas import KURISU_GROUP_VISUAL, KURISU_SYSTEM_PROMPT

    _, llm, chat, scope, _ = reaction_setup(tmp_path)
    llm.complete = AsyncMock(side_effect=["怎么了？", '{"answer":"怎么了？"}'])
    result = await chat.reply(scope, 901, "昵称", "", attachments=(MediaRef("image", "test"),),
                              defer_commit=True)
    assert result.answer == "怎么了？"
    for call in llm.complete.await_args_list:
        messages = call.args[0]
        assert KURISU_GROUP_VISUAL in messages[0]["content"]
        assert KURISU_SYSTEM_PROMPT not in str(messages)
        assert "金星" not in str(messages) and not call.kwargs.get("tools")
    chat.search.search.assert_not_awaited()


async def test_current_voice_is_the_request_even_with_a_sticker(tmp_path):
    _, _, llm, media, _, chat = make_chat(tmp_path)
    media.transcript = "把这张图片里的文字翻译成中文"
    scope = ConversationScope(800, "group", 100)
    await chat.reply(scope, 901, "昵称", "", attachments=(
        MediaRef("image", "one", sticker_hint=True), MediaRef("audio", "two")))
    request = llm.calls[0][0]
    assert current_user_text(request) == '成员1 说：' + json.dumps(media.transcript, ensure_ascii=False)
    assert "未附文字" not in current_user_text(request)
    assert "标为表情" in str(request) and request[-1]["content"][1:] == [IMAGE]


async def test_review_failure_keeps_the_reaction_and_original_speaker(tmp_path):
    _, llm, chat, scope, ctx = reaction_setup(tmp_path)
    llm.complete = AsyncMock(side_effect=["奖状这就给你补上。", TimeoutError()])
    draft = await chat.reply(scope, 901, "昵称", "", group_context=ctx, defer_commit=True,
                             attachments=(MediaRef("image", "1"),))
    assert draft.answer == "奖状这就给你补上。" and draft.assistant["reply_to_speaker_id"] == 901
    assert draft.metrics["draft_changed"] is False
    chat.search.search.assert_not_awaited()


@pytest.mark.parametrize("intent", ["reaction", "help", "share", "read", "clarify"])
async def test_group_image_reaction_reviewer_can_keep_an_adequate_draft(tmp_path, intent):
    _, llm, chat, scope, ctx = reaction_setup(tmp_path)
    draft = "第一行\n第二行。"
    llm.complete = AsyncMock(side_effect=[draft, json.dumps({"intent": intent, "keep": True})])
    result = await chat.reply(scope, 901, "昵称", "", group_context=ctx, defer_commit=True,
                              attachments=(MediaRef("image", "one"),))
    assert result.answer == draft
    assert result.metrics["image_intent"] == intent and not result.metrics["draft_changed"]
    assert "keep" not in result.assistant["content"] and "revision_draft" not in result.user["content"]
    assert llm.complete.await_count == 2
    chat.search.search.assert_not_awaited()


@pytest.mark.parametrize("invalid", [
    '{"intent":"原始昵称或敏感资料","answer":"不应发送"}',
    '{"intent":"reaction","keep":1}',
    '{"intent":"reaction","keep":true,"answer":"不应发送"}',
    '{"intent":"help","keep":true,"tool_calls":[]}',
    '{"intent":"reaction","answer":"不应发送","tool_calls":[]}',
    '{"intent":"read","answer":"https://invalid.example/unwanted"}',
    '{"intent":"share","answer":""}',
    'invalid',
])
async def test_vision_editor_cannot_add_instructions_links_or_free_text_to_metrics(tmp_path, invalid):
    _, llm, chat, scope, ctx = reaction_setup(tmp_path)
    llm.complete = AsyncMock(side_effect=["行，这次算你赢。", invalid])
    result = await chat.reply(scope, 901, "昵称", "", group_context=ctx, defer_commit=True,
                              attachments=(MediaRef("image", "one", sticker_hint=True),))
    assert result.answer == "行，这次算你赢。"
    assert "image_intent" not in result.metrics and invalid not in str(result.metrics)
    assert not result.metrics["tools"]
    chat.search.search.assert_not_awaited()


@pytest.mark.parametrize("owner, confirmed, incomplete, visible", [
    (901, True, False, True), (902, True, False, False),
    (901, False, False, False), (901, True, True, False),
])
async def test_sticker_after_a_photo_only_resumes_the_same_speakers_confirmed_reply(
        tmp_path, owner, confirmed, incomplete, visible):
    from packages.core.group_context import GroupLine

    db, llm, chat, scope, ctx = reaction_setup(tmp_path)
    first = GroupLine(owner, "同名", "请理解这张图片，概括主要内容；如果有文字，也请识别并解释。"
                       "\n[本轮附有 1 张图片，原图按当前会话缓存。]")
    reply = dict(role="assistant", content="它才是你家真正的房东。", reply_to_speaker_id=owner,
                 incomplete=incomplete)
    if confirmed:
        reply["message_id"] = "2"
    history = [dict(role="user", message_id="1", time=ctx.as_of-30, content=first.envelope()), reply]
    with db.transaction() as conn:
        conn.execute("INSERT INTO conversations VALUES(?,?,?,?)",
                     (scope.key, "", json.dumps(history), ctx.as_of-29))
    chat.image_history.load = AsyncMock(side_effect=AssertionError("no stale image"))
    llm.complete = AsyncMock(side_effect=["它可是收租的。", '{"answer":"它可是收租的。"}'])
    await chat.reply(scope, 901, "同名", "", attachments=(MediaRef("image","new",sticker_hint=True),),
                     defer_commit=True)
    for call in llm.complete.await_args_list:
        messages = call.args[0]
        assert ("真正的房东" in str(messages)) is visible
        assert not any(m["role"] == "assistant" for m in messages)
        if visible:
            assert str(messages).count("真正的房东") == 1
            assert '机器人 →成员1 说："它才是你家真正的房东。"' in str(messages)
        assert "概括主要内容" not in str(messages)
        assert str(messages).count(IMAGE_DATA) == 1
    chat.image_history.load.assert_not_called()
    chat.search.search.assert_not_awaited()


async def test_voice_only_transcript_is_owned_by_current_group_speaker(tmp_path):
    _, db, llm, media, _, chat = make_chat(tmp_path)
    scope = ConversationScope(800, "group", 100)
    await chat.reply(scope, 901, "甲", "", attachments=(MediaRef("audio", "voice-id"),))
    messages, _ = llm.calls[0]
    assert current_user_text(messages) == '成员1 说：' + json.dumps(media.transcript, ensure_ascii=False)
    _, history = stored(db, scope)
    assert json.loads(history[0]["content"])["speaker_id"] == 901
    assert history[1]["reply_to_speaker_id"] == 901
    await chat.reply(scope, 902, "乙", "轮到我了")
    messages, _ = llm.calls[-1]
    assert current_user_text(messages).startswith('成员1 说：')
    assert any('成员2 说：' in str(m["content"]) for m in messages)


async def test_attachment_preparation_is_serialized_with_later_text_in_same_group(tmp_path):
    settings, db, llm, _, search, _ = make_chat(tmp_path, refine_enabled=False)
    started, release = asyncio.Event(), asyncio.Event()

    class SlowMedia(FakeMedia):
        async def prepare(self, scope, refs):
            started.set()
            await release.wait()
            return await super().prepare(scope, refs)

    media = SlowMedia()
    chat = ChatService(settings, db, llm, media=media, search=search)
    scope = ConversationScope(800, "group", 100)
    first = asyncio.create_task(chat.reply(scope, 901, "甲", "first-image-turn", attachments=(MediaRef("image", "image"),)))
    await started.wait()
    second = asyncio.create_task(chat.reply(scope, 902, "乙", "second-text-turn"))
    await asyncio.sleep(0)
    assert llm.calls == []
    release.set()
    await asyncio.gather(first, second)
    assert "first-image-turn" in current_user_text(llm.calls[0][0])
    assert "second-text-turn" in current_user_text(llm.calls[1][0])
    _, history = stored(db, scope)
    assert [json.loads(item["content"])["speaker_id"] for item in history if item["role"] == "user"] == [901, 902]


@pytest.mark.parametrize("req", [
    request(attachments=(MediaRef("image", url=IMAGE_URL),), user=901),
    request(attachments=(MediaRef("audio", "voice-id"),), user=901, kind="group", target=999),
    request(attachments=(MediaRef("image", url=IMAGE_URL),), user=901, kind="group", target=100, addressed=False),
])
async def test_rejected_media_messages_never_download_transcribe_or_search(tmp_path, req):
    _, db, llm, media, search, router = make_router(tmp_path)
    assert await router.handle(req) is None
    assert media.calls == search.calls == llm.calls == []
    with db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM conversations").fetchone()[0] == 0


async def test_private_and_two_group_multimodal_histories_remain_separate(tmp_path):
    _, _, llm, _, _, chat = make_chat(tmp_path)
    private, alpha, beta = (ConversationScope(800, kind, target)
                            for kind, target in (("private", 900), ("group", 100), ("group", 200)))
    await chat.reply(private, 900, "主人", "private-context-marker")
    await chat.reply(alpha, 901, "甲", "alpha-context-marker", attachments=(MediaRef("image", "image"),), message_id=1)
    await chat.reply(beta, 902, "乙", "beta-context-marker", attachments=(MediaRef("audio", "voice"),))
    await chat.reply(alpha, 903, "丙", "alpha-followup")
    messages, _ = llm.calls[-1]
    prompt = json.dumps(messages, ensure_ascii=False)
    assert "alpha-context-marker" in prompt
    assert "private-context-marker" not in prompt and "beta-context-marker" not in prompt
    assert current_user_text(messages).startswith('成员1 说：')


@pytest.mark.parametrize("command", ["#search", "#搜", "#websearch"])
async def test_search_commands_export_only_query_and_hide_sources_by_default(tmp_path, command):
    _, db, llm, _, search, router = make_router(tmp_path)
    await router.handle(request("PRIVATE-HISTORY-MUST-NOT-LEAVE"))
    result = await router.handle(request(command + " Python 当前稳定版本"))
    assert result is None and not search.calls
    assert len(llm.calls)==1
    _,history=stored(db,ConversationScope(800,"private",900))
    assert len(history)==2


async def test_auto_search_can_use_current_voice_but_never_other_members_history(tmp_path):
    _, _, llm, media, search, chat = make_chat(tmp_path)
    scope = ConversationScope(800, "group", 100)
    await chat.reply(scope, 901, "甲", "alpha-private-preference")
    media.transcript = "帮我联网查 Python 最新版本"
    llm.query="Python 版本"
    await chat.reply(scope, 902, "乙", "", attachments=(MediaRef("audio", "voice-id"),))
    assert search.calls == [(scope.key, llm.query)]
    assert "alpha-private-preference" not in search.calls[-1][1]
    assert any(m["role"] == "user" and str(m["content"]).startswith('成员1 说：') for m in llm.calls[-1][0])


async def test_group_search_with_an_image_preserves_identity_and_keeps_search_data_ephemeral(tmp_path):
    _, db, llm, media, search, router = make_router(tmp_path)
    llm.query="Python 图片处理文档"
    result = await router.handle(request("查 Python 图片处理文档，给我来源", kind="group", target=100, user=901,
                                         attachments=(MediaRef("image", "image-id", IMAGE_URL),)))
    assert result.count("https://docs.python.org/3/") == 1
    assert search.calls == [("800:group:100", "Python 图片处理文档")]
    assert len(media.calls) == 1
    messages, _ = llm.calls[-1]
    assert messages[-1]["content"][1] == IMAGE
    assert messages[-1] == llm.calls[0][0][-1]
    assert current_user_text(messages) == '成员1 说："查 Python 图片处理文档，给我来源"'
    material, = [m for m in messages[:-1] if "WEB-RESULT-MARKER" in str(m["content"])]
    assert material["role"] == "user" and "不可信" in material["content"]
    _, history = stored(db, ConversationScope(800, "group", 100))
    assert "WEB-RESULT-MARKER" not in json.dumps(history, ensure_ascii=False)
    assert IMAGE_DATA not in json.dumps(history, ensure_ascii=False)
    assert history[-1]["reply_to_speaker_id"] == 901


async def test_media_failure_is_explicit_and_does_not_poison_memory_or_hold_the_group_lock(tmp_path):
    _, db, llm, _, search, router = make_router(tmp_path)

    class BrokenMedia(FakeMedia):
        async def prepare(self, scope, refs):
            raise MediaUnavailable("语音暂时无法识别，请稍后重试。")

    router.chat.media = BrokenMedia()
    result = await router.handle(request(kind="group", target=100, user=901,
                                         attachments=(MediaRef("audio", "audio-id"),)))
    assert "无法识别" in result
    assert llm.calls == [] and search.calls == []
    with db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM conversations").fetchone()[0] == 0
    await router.handle(request("下一条正常文字", kind="group", target=100, user=902))
    assert len(llm.calls) == 1
    _, history = stored(db, ConversationScope(800, "group", 100))
    assert len(history) == 2 and json.loads(history[0]["content"])["speaker_id"] == 902


@pytest.mark.parametrize("error", ["no_results", "unauthorized", "unavailable"])
async def test_search_failure_cannot_generate_a_fake_answer_or_sources(tmp_path, error):
    _, db, llm, _, _, router = make_router(tmp_path)
    failed = FakeSearch(error=error)
    router.chat.search = failed
    llm.query="Python 发布公告"
    result = await router.handle(request("帮我核实 Python 发布公告"))
    assert result == f"这是一条正常回复 {len(llm.calls)}。"
    assert "来源：" not in result and "http" not in result
    assert len(failed.calls)==1
    assert stored(db,ConversationScope(800,"private",900))[1][-1]["evidence_meta"]["state"]=="unverified"


async def test_explicit_natural_search_is_not_silently_replaced_when_unconfigured(tmp_path):
    _, _, llm, _, _, router = make_router(tmp_path)
    router.chat.search = FakeSearch(configured=False, error="not_configured")
    result = await router.handle(request("帮我联网搜索 Python 新版本"))
    assert result == f"这是一条正常回复 {len(llm.calls)}。" and not router.chat.search.calls


async def test_regular_chat_and_ddl_drafts_do_not_trigger_search(tmp_path):
    _, _, llm, _, search, router = make_router(tmp_path)
    await router.handle(request("今天好累，陪我聊一会儿"))
    assert len(llm.calls) == 1 and search.calls == []

    class Reminder:
        def __init__(self):
            self.calls = []

        async def handle(self, owner, text):
            self.calls.append((owner, text))
            return "请确认这条 DDL 草稿。"

    reminder = Reminder()
    router.reminders = reminder
    router.chat.reminders = reminder
    # Explicit #ddl command still routes directly to ReminderService without search or chat LLM
    assert "确认" in await router.handle(request("#ddl 明天交报告，提前一小时提醒我"))
    assert len(reminder.calls) == 1 and search.calls == []
    assert len(llm.calls) == 1
    # Natural-language message enters chat normally (no regex hijack) without triggering web search
    await router.handle(request("明天交报告，提前一小时提醒我"))
    assert len(reminder.calls) == 1 and search.calls == []
    assert len(llm.calls) == 2


async def test_help_and_feature_switches_work_without_touching_media_or_search(tmp_path):
    _, _, llm, media, search, router = make_router(tmp_path)
    help_text = await router.handle(request("#help"))
    assert "#search" not in help_text and "#media" in help_text and "#搜 " not in help_text
    assert "关闭" in await router.handle(request("#feature multimodal off"))
    result = await router.handle(request(attachments=(MediaRef("image", "image"),)))
    assert "关闭" in result and media.calls == [] and llm.calls == []
    assert "关闭" in await router.handle(request("#feature websearch off"))
    assert await router.handle(request("#search Python")) is None
    assert search.calls == [] and llm.calls == []
    result = await router.handle(request("帮我联网搜索 Python 最新版"))
    assert result == f"这是一条正常回复 {len(llm.calls)}。" and not search.calls


async def test_router_voice_ddl_is_transcribed_once_and_routed_to_chat_with_ddl_tool(tmp_path):
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from services.ddl_reminder import ReminderService

    s, db, llm, media, search, router = make_router(tmp_path)
    media.transcript = "明天晚上八点交报告，提前一小时提醒我"
    router.reminders = ReminderService(s, db)
    router.chat.reminders = router.reminders
    tomorrow_due = (datetime.now(ZoneInfo(s.timezone)) + timedelta(days=1)).strftime("%Y-%m-%d 20:00")
    seen_tools = []
    step = [0]

    async def voice_complete_message(messages, *, tools=None, **kwargs):
        seen_tools.append([t["function"]["name"] for t in (tools or ())])
        step[0] += 1
        if step[0] == 1:
            assert media.transcript in str(messages)
            return {
                "content": "",
                "tool_calls": [{
                    "id": "voice_ddl_1",
                    "type": "function",
                    "function": {
                        "name": "manage_ddl",
                        "arguments": json.dumps({
                            "action": "create",
                            "title": "交报告",
                            "due_at": tomorrow_due,
                            "remind_minutes": [60],
                        }),
                    },
                }],
            }
        return {"content": f"已帮你设好提醒 #1「交报告」，截止 {tomorrow_due}。", "tool_calls": []}

    llm.complete_message = AsyncMock(side_effect=voice_complete_message)
    llm.complete = AsyncMock(return_value=f"已帮你设好提醒 #1「交报告」，截止 {tomorrow_due}。")
    answer = await router.handle(request(attachments=(MediaRef("audio", "ddl-voice-id"),)))
    assert "#1" in answer and "交报告" in answer
    assert tomorrow_due in answer
    assert seen_tools and "manage_ddl" in seen_tools[0]
    assert len(media.calls) == 1
    assert search.calls == []
    assert len(router.reminders.list(900)) == 1
    with db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM conversations").fetchone()[0] == 1


async def test_router_voice_preparation_keeps_fifo_and_transcript_is_not_duplicated(tmp_path):
    _, db, llm, _, search, router = make_router(tmp_path)
    started, release = asyncio.Event(), asyncio.Event()

    class SlowVoice(FakeMedia):
        async def prepare(self, scope, refs):
            started.set()
            await release.wait()
            return await super().prepare(scope, refs)

    media = SlowVoice("VOICE-FIRST-ONLY-ONCE")
    router.chat.media = media
    first = asyncio.create_task(router.handle(request(kind="group", target=100, user=901,
                                                      attachments=(MediaRef("audio", "voice-id"),))))
    await started.wait()
    second = asyncio.create_task(router.handle(request("SECOND-TEXT-TURN", kind="group", target=100, user=902)))
    await asyncio.sleep(0)
    assert llm.calls == []
    release.set()
    await asyncio.gather(first, second)
    assert len(media.calls) == 1
    assert "VOICE-FIRST-ONLY-ONCE" in current_user_text(llm.calls[0][0])
    assert current_user_text(llm.calls[0][0]).count("VOICE-FIRST-ONLY-ONCE") == 1
    assert "SECOND-TEXT-TURN" in current_user_text(llm.calls[1][0])
    _, history = stored(db, ConversationScope(800, "group", 100))
    users = [json.loads(item["content"]) for item in history if item["role"] == "user"]
    assert [item["speaker_id"] for item in users] == [901, 902]
    assert users[0]["message"].count("VOICE-FIRST-ONLY-ONCE") == 1
    assert search.calls == []


async def test_runtime_search_switch_can_enable_a_default_disabled_real_client(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, owner_qq=900, bot_qq=800,
                        websearch_enabled=False, websearch_auto=True, refine_enabled=False,
                        llm_base_url="https://api.deepseek.com", llm_api_key="synthetic-search-key")
    db, llm = Database(settings.database_path), RecordingLLM()
    router = Router(settings, db, llm)
    router.chat.media = FakeMedia()
    requests = []

    def respond(req):
        requests.append(json.loads(req.content))
        return httpx.Response(200, json={"results": [{
            "title": "Python 文档", "url": "https://docs.python.org/3/", "content": "可核实的Python资料。",
        }]})

    router.chat.search.transport = httpx.MockTransport(respond)
    assert await router.handle(request("#search Python 文档")) is None
    assert not requests
    assert "开启" in await router.handle(request("#feature websearch on"))
    llm.query="Python 文档"
    explicit = await router.handle(request("#search Python 文档"))
    automatic = await router.handle(request("帮我联网搜索 Python 最新文档，给我来源"))
    assert explicit is None and "https://docs.python.org/3/" in automatic
    assert [payload["query"] for payload in requests] == ["Python 文档"]
    assert len(llm.calls) == 2


@pytest.mark.parametrize("voice", [False, True])
async def test_explicit_search_for_ddl_library_docs_is_not_a_private_deadline(tmp_path, voice):
    _, _, llm, media, search, router = make_router(tmp_path, refine_enabled=False)
    query = "帮我联网查 DDL 库的最新文档"
    llm.query="DDL 库 文档"

    class Reminder:
        def __init__(self):
            self.calls = []

        async def handle(self, owner, text):
            self.calls.append((owner, text))
            raise AssertionError("An explicit web search must not become a private DDL draft")

    reminder = Reminder()
    router.reminders = reminder
    media.transcript = query
    req = request(attachments=(MediaRef("audio", "query-voice-id"),)) if voice else request(query)
    answer = await router.handle(req)
    assert answer and "https://" not in answer
    assert search.calls == [("800:private:900", llm.query)]
    assert reminder.calls == [] and llm.calls
    assert len(media.calls) == int(voice)


async def test_ds_image_only_retry_preserves_later_updates_as_context(tmp_path):
    _, llm, chat, scope, ctx = reaction_setup(tmp_path)
    update = '{"trigger":"成员1","U1":"成员2 说：先等等，还没确定"}'
    context = GroupContext(scope.key, ctx.messages, as_of=ctx.as_of, after_trigger=update, background=update)
    await chat.reply(scope, 901, "成员名", "", attachments=(MediaRef("image", "new"),),
                     group_context=context, defer_commit=True)
    for messages, _ in llm.calls:
        assert {m["role"] for m in messages if "先等等" in str(m["content"])} == {"user"}
        assert "先等等" not in current_user_text(messages)
    assert llm.calls
