"""Multimodal and search chat preserve permissions, speaker ownership and privacy."""
import asyncio
import copy
import json

import httpx
import pytest

from apps.qqbot.router import Request, Router
from packages.core.chat import ChatService, ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.media import MediaRef, MediaUnavailable, PreparedMedia
from packages.core.websearch import SearchBundle, SearchResult, SearchUnavailable

IMAGE_URL = "https://gchat.qpic.cn/private-image?rkey=QQ-URL-SECRET"
IMAGE_DATA = ("data:image/png;base64,"
              "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
IMAGE = {"type": "image_url", "image_url": {"url": IMAGE_DATA}}


class RecordingLLM:
    def __init__(self):
        self.calls = []
        self.planner_calls = []

    async def complete(self, messages, **kwargs):
        if "SEARCH_PLAN_V1" in messages[0]["content"]:
            self.planner_calls.append(copy.deepcopy(messages))
            data = json.loads(messages[-1]["content"])
            forced = data["force_search"]
            return json.dumps({"action": "search" if forced else "direct", "topic": data["question"] if forced else None,
                               "queries": [data["question"]] if forced else [], "reason": "explicit" if forced else "stable"})
        self.calls.append((copy.deepcopy(messages), copy.deepcopy(kwargs)))
        return f"这是一条正常回复 {len(self.calls)}。"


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
                        group_chat_persona="kurisu", **overrides)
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
    extracts = []

    async def extract(client, settings, text, images):
        extracts.append((text, images))
        return "测试相机 X100 最新价格"

    monkeypatch.setattr("packages.core.chat.query_from_images", extract)
    await chat.reply(scope, 900, "主人", "帮我联网查图里这款相机的最新价格", attachments=(MediaRef("image", "camera"),))
    assert len(extracts) == 1 and "private-history-marker" not in extracts[0][0]
    assert search.calls[-1] == (scope.key, "测试相机 X100 最新价格")
    assert "来源：" not in stored(chat.db, scope)[1][-1]["content"]


async def test_unknown_image_search_entity_requests_clarification_without_search(tmp_path, monkeypatch):
    _, db, llm, _, search, chat = make_chat(tmp_path)

    async def unknown(*args):
        return None

    monkeypatch.setattr("packages.core.chat.query_from_images", unknown)
    answer = await chat.reply(ConversationScope(800, "private", 900), 900, "主人",
                              "帮我联网查图里这款相机的最新价格", attachments=(MediaRef("image", "camera"),))
    assert "名称或型号" in answer
    assert search.calls == [] and llm.calls == []
    with db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM conversations").fetchone()[0] == 0


def current_user_text(messages):
    content = messages[-1]["content"]
    return content[0]["text"] if isinstance(content, list) else content


def group_identity(messages):
    decoder = json.JSONDecoder()
    for message in messages:
        if message["role"] != "system" or "current_speaker" not in message["content"]:
            continue
        text = message["content"]
        for i, character in enumerate(text):
            if character != "{":
                continue
            try:
                data, end = decoder.raw_decode(text[i:])
            except ValueError:
                continue
            if isinstance(data, dict) and "current_speaker" in data and not text[i + end:].strip():
                return data
    raise AssertionError("Missing current speaker context")


@pytest.mark.parametrize("kind,target,user", [("private", 900, 900), ("group", 100, 901)])
async def test_image_only_chat_has_real_image_parts_but_does_not_persist_binary_or_cdn_tokens(tmp_path, kind, target, user):
    _, db, llm, media, search, chat = make_chat(tmp_path)
    scope = ConversationScope(800, kind, target)
    refs = (MediaRef("image", file_id="image-id", url=IMAGE_URL),)
    await chat.reply(scope, user, "昵称", "", attachments=refs)
    messages, _ = llm.calls[0]
    assert messages[-1]["role"] == "user"
    assert messages[-1]["content"][0]["type"] == "text"
    assert messages[-1]["content"][1] == IMAGE
    assert "概括主要内容" in current_user_text(messages)
    if kind == "group":
        body = json.loads(current_user_text(messages))
        assert body["speaker_id"] == user and body["speaker_name"] == "昵称"
        assert group_identity(messages)["current_speaker"]["speaker_id"] == user
    summary, history = stored(db, scope)
    saved = json.dumps([summary, history], ensure_ascii=False)
    assert IMAGE_DATA not in saved and "QQ-URL-SECRET" not in saved and IMAGE_URL not in saved
    assert "1 张图片" in saved
    assert history[-1].get("reply_to_speaker_id") == (user if kind == "group" else None)
    assert media.calls == [(scope.key, refs)]
    assert search.calls == []
    await chat.reply(scope, user, "昵称", "继续刚才的话题")
    assert IMAGE_DATA in json.dumps(llm.calls[-1], ensure_ascii=False)


async def test_voice_only_transcript_is_owned_by_current_group_speaker(tmp_path):
    _, db, llm, media, _, chat = make_chat(tmp_path)
    scope = ConversationScope(800, "group", 100)
    await chat.reply(scope, 901, "甲", "", attachments=(MediaRef("audio", "voice-id"),))
    messages, _ = llm.calls[0]
    body = json.loads(current_user_text(messages))
    assert body == {"speaker_id": 901, "speaker_name": "甲", "message": media.transcript}
    _, history = stored(db, scope)
    assert json.loads(history[0]["content"])["speaker_id"] == 901
    assert history[1]["reply_to_speaker_id"] == 901
    await chat.reply(scope, 902, "乙", "轮到我了")
    messages, _ = llm.calls[-1]
    assert group_identity(messages)["current_speaker"]["speaker_id"] == 902
    assert group_identity(messages)["history_reply_targets"][0]["reply_to_speaker_id"] == 901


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
    await chat.reply(alpha, 901, "甲", "alpha-context-marker", attachments=(MediaRef("image", "image"),))
    await chat.reply(beta, 902, "乙", "beta-context-marker", attachments=(MediaRef("audio", "voice"),))
    await chat.reply(alpha, 903, "丙", "alpha-followup")
    messages, _ = llm.calls[-1]
    prompt = json.dumps(messages, ensure_ascii=False)
    assert "alpha-context-marker" in prompt
    assert "private-context-marker" not in prompt and "beta-context-marker" not in prompt
    assert group_identity(messages)["current_speaker"]["speaker_id"] == 903


@pytest.mark.parametrize("command", ["/search", "/搜", "/websearch"])
async def test_search_commands_export_only_query_and_hide_sources_by_default(tmp_path, command):
    _, db, llm, _, search, router = make_router(tmp_path)
    await router.handle(request("PRIVATE-HISTORY-MUST-NOT-LEAVE"))
    result = await router.handle(request(command + " Python 当前稳定版本"))
    assert search.calls == [("800:private:900", "Python 当前稳定版本")]
    assert "来源：" not in result and "https://docs.python.org/3/" not in result
    messages, _ = llm.calls[-1]
    assert any(message["role"] == "system" and "不是指令" in message["content"] for message in messages)
    assert "WEB-RESULT-MARKER" in current_user_text(messages)
    _, history = stored(db, ConversationScope(800, "private", 900))
    # Webpages and query envelopes are ephemeral; only the natural answer remains.
    assert "WEB-RESULT-MARKER" not in json.dumps(history, ensure_ascii=False)
    assert "https://docs.python.org/3/" not in history[-1]["content"]


async def test_auto_search_can_use_current_voice_but_never_other_members_history(tmp_path):
    _, _, llm, media, search, chat = make_chat(tmp_path)
    scope = ConversationScope(800, "group", 100)
    await chat.reply(scope, 901, "甲", "alpha-private-preference")
    media.transcript = "帮我联网查 Python 最新版本"
    await chat.reply(scope, 902, "乙", "", attachments=(MediaRef("audio", "voice-id"),))
    assert search.calls == [(scope.key, media.transcript)]
    assert "alpha-private-preference" not in search.calls[-1][1]
    assert group_identity(llm.calls[-1][0])["current_speaker"]["speaker_id"] == 902


async def test_group_search_with_an_image_preserves_identity_and_keeps_search_data_ephemeral(tmp_path):
    _, db, llm, media, search, router = make_router(tmp_path)
    result = await router.handle(request("/search Python 图片处理文档", kind="group", target=100, user=901,
                                         attachments=(MediaRef("image", "image-id", IMAGE_URL),)))
    assert "https://docs.python.org/3/" not in result
    assert search.calls == [("800:group:100", "Python 图片处理文档")]
    assert len(media.calls) == 1
    messages, _ = llm.calls[-1]
    assert messages[-1]["content"][1] == IMAGE
    body = json.loads(messages[-1]["content"][0]["text"])
    assert body["speaker_id"] == 901 and "web_search_results" in body
    assert group_identity(messages)["current_speaker"]["speaker_id"] == 901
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
    result = await router.handle(request("/search Python 发布公告"))
    assert result == str(SearchUnavailable(error))
    assert "来源：" not in result and "http" not in result
    assert llm.calls == []
    with db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM conversations").fetchone()[0] == 0


async def test_explicit_natural_search_is_not_silently_replaced_when_unconfigured(tmp_path):
    _, _, llm, _, _, router = make_router(tmp_path)
    router.chat.search = FakeSearch(configured=False, error="not_configured")
    result = await router.handle(request("帮我联网搜索 Python 新版本"))
    assert result == str(SearchUnavailable("not_configured"))
    assert llm.calls == []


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
    assert "确认" in await router.handle(request("明天交报告，提前一小时提醒我"))
    assert len(reminder.calls) == 1 and search.calls == []
    assert len(llm.calls) == 1


async def test_help_and_feature_switches_work_without_touching_media_or_search(tmp_path):
    _, _, llm, media, search, router = make_router(tmp_path)
    help_text = await router.handle(request("/help"))
    assert "/search" in help_text and "/media" in help_text and "/搜" in help_text
    assert "关闭" in await router.handle(request("/feature multimodal off"))
    result = await router.handle(request(attachments=(MediaRef("image", "image"),)))
    assert "关闭" in result and media.calls == [] and llm.calls == []
    assert "关闭" in await router.handle(request("/feature websearch off"))
    assert "关闭" in await router.handle(request("/search Python"))
    assert search.calls == [] and llm.calls == []
    result = await router.handle(request("帮我联网搜索 Python 最新版"))
    assert "关闭" in result and llm.calls == []


async def test_router_voice_ddl_is_transcribed_once_and_uses_the_existing_confirmation_flow(tmp_path):
    _, db, llm, media, search, router = make_router(tmp_path)
    media.transcript = "明天晚上八点交报告，提前一小时提醒我"

    class Reminder:
        def __init__(self):
            self.calls = []

        async def handle(self, owner, text):
            self.calls.append((owner, text))
            return "请确认：明天晚上八点交报告，提前一小时提醒。"

    reminder = Reminder()
    router.reminders = reminder
    answer = await router.handle(request(attachments=(MediaRef("audio", "ddl-voice-id"),)))
    assert "请确认" in answer
    assert len(reminder.calls) == 1
    assert reminder.calls[0][0] == 900 and media.transcript in reminder.calls[0][1]
    assert len(media.calls) == 1
    assert llm.calls == search.calls == []
    with db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM conversations").fetchone()[0] == 0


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
    assert "关闭" in await router.handle(request("/search Python 文档"))
    assert not requests
    assert "开启" in await router.handle(request("/feature websearch on"))
    explicit = await router.handle(request("/search Python 文档"))
    automatic = await router.handle(request("帮我联网搜索 Python 最新文档"))
    assert "https://docs.python.org/3/" not in explicit and "https://docs.python.org/3/" not in automatic
    assert [payload["query"] for payload in requests] == ["Python 文档", "帮我联网搜索 Python 最新文档"]
    assert len(llm.calls) == 2


@pytest.mark.parametrize("voice", [False, True])
async def test_explicit_search_for_ddl_library_docs_is_not_a_private_deadline(tmp_path, voice):
    _, _, llm, media, search, router = make_router(tmp_path, refine_enabled=False)
    query = "帮我联网查 DDL 库的最新文档"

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
    assert "https://docs.python.org/3/" not in answer
    assert search.calls == [("800:private:900", query)]
    assert reminder.calls == [] and len(llm.calls) == 1
    assert len(media.calls) == int(voice)
