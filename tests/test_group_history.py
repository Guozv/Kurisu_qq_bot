"""Triggered replies share current-group discussion while retaining each author."""
import asyncio
import copy
import json

import httpx
import pytest

from apps.qqbot.router import Request, Router
from packages.core.chat import ChatService, ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.group_history import GroupContext, GroupHistoryClient
from packages.core.napcat import SendRejected
from packages.core.websearch import SearchBundle, SearchResult

SCOPE = ConversationScope(800, "group", 100)


def message(identifier, text="普通群聊", *, user_id=901, **changes):
    return {"self_id": 800, "message_type": "group", "group_id": 100, "message_id": identifier,
            "real_seq": str(identifier), "time": 1000, "user_id": user_id,
            "sender": {"user_id": user_id, "nickname": "同名成员"},
            "message": [{"type": "text", "data": {"text": text}}], **changes}


class QQ:
    def __init__(self, responses):
        self.responses, self.calls = responses, []

    async def call(self, action, parameters):
        self.calls.append((action, parameters.copy()))
        value = self.responses[min(len(self.calls) - 1, len(self.responses) - 1)]
        if isinstance(value, Exception):
            raise value
        return value


class Model:
    def __init__(self):
        self.calls = []

    async def complete(self, messages, **kwargs):
        self.calls.append((copy.deepcopy(messages), kwargs))
        return "根据群里的共同话题接着回答。"


    async def complete_message(self,messages,**kwargs):
        self.calls.append((copy.deepcopy(messages),kwargs))
        return {"role":"assistant","tool_calls":[{"id":"g1","type":"function","function":{
            "name":"web_search","arguments":json.dumps({"query":"无畏契约 新手基础教学"})}}]}


class Search:
    configured = True

    def __init__(self):
        self.calls = []

    async def search(self, scope, query):
        self.calls.append((scope.key, query))
        return SearchBundle(query, (SearchResult(query, "https://example.com/tutorial", "游戏基础教程"),))


def make(tmp_path, responses, **overrides):
    values = {"data_dir": tmp_path, "bot_qq": 800, "owner_qq": 900, "allowed_groups": "100,200",
              "onebot_access_token": "synthetic-onebot-token"}
    settings = Settings(_env_file=None, **(values | overrides))
    db, qq = Database(settings.database_path), QQ(responses)
    client = GroupHistoryClient(settings, db, napcat=qq, clock=lambda: 2000)
    return settings, db, qq, client


def incoming(text="接着群里的话题聊", **overrides):
    values = {"bot_id": 800, "user_id": 902, "kind": "group", "target_id": 100, "text": text,
              "addressed": True, "nickname": "同名成员", "message_id": 4, "message_time": 1000}
    return Request(**(values | overrides))


def group_background(messages):
    for entry in messages:
        content = entry.get("content")
        if entry["role"] == "user" and isinstance(content, str) and content.startswith("近期群聊记录"):
            return content.splitlines()[1:]
    raise AssertionError("Missing current-group background")


async def test_api_reads_only_the_triggered_group_before_the_current_message(tmp_path):
    rows = [message(1, "甲的普通发言"), message(2, "乙的普通发言", user_id=902),
            message(3, "机器人的上一条消息", user_id=800), message(4, "当前提问", user_id=902), message(5, "之后才发的内容")]
    _, _, qq, client = make(tmp_path, [{"messages": list(reversed(rows))}])
    context = await client.fetch(SCOPE, message_id=4, message_time=1000)
    assert [item["message_id"] for item in context.messages] == ["1", "2", "3"]
    assert [item["speaker_id"] for item in context.messages] == [901, 902, 800]
    assert context.messages[2]["role"] == "assistant"
    assert qq.calls == [("get_group_msg_history", {
        "group_id": "100", "count": 41, "reverse_order": True, "disable_get_url": True,
        "parse_mult_msg": False, "quick_reply": True, "message_seq": "4",
    })]
    assert "甲的普通发言" not in repr(context)


@pytest.mark.parametrize("changes", [
    {"group_id": 200}, {"message_type": "private"}, {"self_id": 801}, {"group_id": None},
    {"sender": {"user_id": True}}, {"time": None}, {"message_id": True},
    {"user_id": 999, "sender": {"user_id": 901}},
])
async def test_other_groups_accounts_private_messages_and_invalid_metadata_are_excluded(tmp_path, changes):
    _, _, _, client = make(tmp_path, [{"messages": [message(1, "WRONG-SCOPE-MARKER", **changes), message(2, "正确的本群消息")]}])
    context = await client.fetch(SCOPE)
    assert [item["text"] for item in context.messages] == ["正确的本群消息"]
    assert "WRONG-SCOPE-MARKER" not in context.context()


async def test_local_count_and_text_limits_keep_the_most_recent_discussion(tmp_path):
    rows = [message(index, str(index) + "x" * 990) for index in range(1, 31)]
    _, _, _, client = make(tmp_path, [{"messages": rows}], group_context_messages=8, group_context_max_chars=2000)
    context = await client.fetch(SCOPE)
    assert len(context.messages) <= 8
    assert sum(len(item["text"]) for item in context.messages) <= 2000
    assert context.messages[-1]["message_id"] == "30"


async def test_media_is_a_marker_and_quotes_retain_the_original_target(tmp_path):
    segments = [{"type": "reply", "data": {"id": "1"}}, {"type": "text", "data": {"text": "看这个"}},
                {"type": "image", "data": {"url": "https://gchat.qpic.cn/image?token=SYNTHETIC-SECRET"}},
                {"type": "record", "data": {"file": "/private/audio"}}, {"type": "at", "data": {"qq": "901"}}]
    _, _, qq, client = make(tmp_path, [{"messages": [message(1, "先前的话"), message(2, user_id=902, message=segments)]}])
    context = await client.fetch(SCOPE)
    record = context.messages[-1]
    assert record["reply_to_message_id"] == "1" and record["reply_to_speaker_id"] == 901
    assert record["mentioned_speaker_ids"] == [901]
    assert record["text"] == "看这个 [图片] [语音]"
    assert "SYNTHETIC-SECRET" not in context.context() and "/private/audio" not in context.context()
    assert len(qq.calls) == 1


async def test_missing_anchor_retries_the_same_group_and_filters_by_time(tmp_path):
    _, _, qq, client = make(tmp_path, [SendRejected("Synthetic internal error"), {"messages": [
        message(1, "之前"), message(5, "未来", time=1001),
    ]}])
    context = await client.fetch(SCOPE, message_id=4, message_time=1000)
    assert [item["text"] for item in context.messages] == ["之前"]
    assert len(qq.calls) == 2 and "message_seq" not in qq.calls[-1][1]
    assert all(call[1]["group_id"] == "100" for call in qq.calls)


async def test_share_card_history_keeps_public_article_and_sender_without_preview_or_token(tmp_path):
    url = "https://example.org/news?id=1001"
    card = {"type":"json","data":{"data":json.dumps({
        "app":"com.tencent.tuwen.lua","config":{"token":"SYNTHETIC-SECRET"},
        "meta":{"news":{"title":"分享的新闻","desc":"摘要","jumpUrl":url,"preview":"https://example.org/cover.png"}},
    },ensure_ascii=False)}}
    _, _, _, client = make(tmp_path,[{"messages":[message(1,user_id=903,message=[card])]}])
    context = await client.fetch(SCOPE)
    record, = context.messages
    assert record["speaker_id"] == 903 and url in record["text"] and "分享的新闻" in record["text"]
    assert "SYNTHETIC-SECRET" not in record["text"] and "cover.png" not in record["text"]
    assert context.recent_images == ()


@pytest.mark.parametrize("failure", [
    httpx.ConnectError("Synthetic private error text"), SendRejected("Synthetic private error text"),
    ValueError("Synthetic private error text"), {"messages": "invalid"},
])
async def test_unavailable_history_has_a_safe_visible_note(tmp_path, failure):
    _, _, _, client = make(tmp_path, [failure])
    context = await client.fetch(SCOPE)
    assert not context.messages and "暂时无法读取" in context.note
    assert "Synthetic private" not in repr(context)


@pytest.mark.parametrize("scope", [ConversationScope(800, "private", 900), ConversationScope(801, "group", 100)])
async def test_invalid_fetch_scope_is_rejected_before_any_api_call(tmp_path, scope):
    _, _, qq, client = make(tmp_path, [{"messages": []}])
    with pytest.raises(ValueError):
        await client.fetch(scope)
    assert qq.calls == []


async def test_disabled_feature_never_queries_history(tmp_path):
    _, _, qq, client = make(tmp_path, [{"messages": [message(1)]}], group_context_enabled=False)
    assert (await client.fetch(SCOPE)).messages == () and qq.calls == []


async def test_reset_marker_prevents_old_group_discussion_from_returning(tmp_path):
    settings, db, _, client = make(tmp_path, [{"messages": [message(1, "重置前"), message(2, "#reset"),
                                                                       message(3, "重置后"), message(4, "当前问题")]}])
    await ChatService(settings, db, Model()).clear(SCOPE, message_id=2)
    context = await client.fetch(SCOPE, message_id=4, message_time=1000)
    assert [item["text"] for item in context.messages] == ["重置后"]


async def test_reset_time_is_used_when_reset_message_is_older_than_the_fetched_window(tmp_path):
    _, db, _, client = make(tmp_path, [{"messages": [message(1, "旧内容", time=998), message(3, "新内容", time=1000)]}])
    db.set_state("group_context_reset", SCOPE.key, {"at": 999, "message_id": "2"})
    context = await client.fetch(SCOPE)
    assert [item["text"] for item in context.messages] == ["新内容"]


async def test_self_reset_filters_only_forgotten_history_including_bot_replies(tmp_path):
    reply = message(2, user_id=800)
    reply["message"] = [{"type": "reply", "data": {"id": "1"}}, {"type": "text", "data": {"text": "旧答"}}]
    settings, db, _, client = make(tmp_path, [{"messages": [
        message(1, "旧问"), reply, message(3, "别人的话", user_id=902),
        message(4, "#memory reset me"), message(5, "从这里开始"),
    ]}])
    await ChatService(settings, db, Model()).clear_member(SCOPE, 901, message_id=4)
    context = await client.fetch(SCOPE, message_time=1000)
    assert [item["text"] for item in context.messages] == ["别人的话", "从这里开始"]


@pytest.mark.parametrize("req", [
    incoming(addressed=False), incoming(target_id=999), incoming(bot_id=801),
    incoming(kind="private", target_id=900, user_id=901),
])
async def test_untriggered_or_disallowed_messages_do_not_fetch_or_call_the_model(tmp_path, req):
    settings, db, qq, client = make(tmp_path, [{"messages": [message(1)]}])
    model = Model()
    router = Router(settings, db, llm=model)
    router.group_history = client
    assert await router.handle(req) is None and qq.calls == model.calls == []


@pytest.mark.parametrize("command", ["#ping", "#help", "#reset"])
async def test_commands_do_not_fetch_discussion(tmp_path, command):
    settings, db, qq, client = make(tmp_path, [{"messages": [message(1)]}])
    model = Model()
    router = Router(settings, db, llm=model)
    router.group_history = client
    assert await router.handle(incoming(command))
    assert qq.calls == model.calls == []


async def test_plain_chat_receives_ordinary_members_background_without_archiving_it(tmp_path):
    settings, db, qq, client = make(tmp_path, [{"messages": [message(1, "ORDINARY-GROUP-TOPIC"),
                                                          message(2, "另一位同名成员的发言", user_id=902), message(4)]}])
    model = Model()
    router = Router(settings, db, llm=model)
    router.group_history = client
    await router.handle(incoming())
    records = group_background(model.calls[-1][0])
    assert [s.split(" ", 2)[2] for s in records] == ['成员2 说："ORDINARY-GROUP-TOPIC"', '成员1 说："另一位同名成员的发言"']
    assert [s.split()[0] for s in records] == ["M1", "M2"]
    conn = db.connect()
    try:
        saved = conn.execute("SELECT messages FROM conversations WHERE scope=?", (SCOPE.key,)).fetchone()[0]
        assert "ORDINARY-GROUP-TOPIC" not in saved
    finally:
        conn.close()
    assert len(qq.calls) == 1


@pytest.mark.parametrize("text", ["你不会自己上网搜吗？", "查一下上面说的游戏新手教学"])
async def test_a_new_speaker_can_search_the_topic_from_other_members_ordinary_messages(tmp_path, text):
    settings, db, _, client = make(tmp_path, [{"messages": [message(1, "大家在聊无畏契约的新手基础教学"),
                                                          message(2, "对，基础操作怎么练", user_id=903), message(4)]}])
    model, search = Model(), Search()
    router = Router(settings, db, llm=model)
    router.group_history = client
    router.chat.search = search
    answer = await router.handle(incoming(text))
    assert "来源：" not in answer and search.calls == [(SCOPE.key, "无畏契约 新手基础教学")]
    rows=group_background(model.calls[0][0])
    assert len(rows) == 2 and rows[0].split()[2] != rows[1].split()[2]
    assert model.calls[0][0][-1]["content"].startswith('成员1 说：')
    assert all("同名成员" not in q for _,q in search.calls)


async def test_group_context_cannot_be_injected_into_private_or_another_group(tmp_path):
    settings, db, _, _ = make(tmp_path, [{"messages": []}])
    model = Model()
    chat = ChatService(settings, db, model)
    context = GroupContext(SCOPE.key, ({"text": "UNRELATED-GROUP-CONTEXT"},))
    for scope in (ConversationScope(800, "private", 900), ConversationScope(800, "group", 200)):
        with pytest.raises(ValueError):
            await chat.reply(scope, 900, "主人", "你好", group_context=context)
    assert model.calls == []


async def test_group_access_is_rechecked_after_waiting_for_history(tmp_path):
    settings, db, _, client = make(tmp_path, [{"messages": []}])
    model = Model()

    class Revoke:
        async def call(self, action, parameters):
            db.set_state("access", "groups", [])
            return {"messages": [message(1, "权限撤回期间的内容")]}

    client.napcat = Revoke()
    router = Router(settings, db, llm=model)
    router.group_history = client
    assert await router.handle(incoming()) is None and model.calls == []


async def test_history_timeout_returns_a_note_without_leaking_or_stalling(tmp_path, monkeypatch):
    _, _, _, client = make(tmp_path, [{"messages": []}])
    timeout = asyncio.timeout
    monkeypatch.setattr("packages.core.group_history.asyncio.timeout", lambda seconds: timeout(0.01))

    class Slow:
        async def call(self, action, parameters):
            await asyncio.sleep(10)

    client.napcat = Slow()
    context = await client.fetch(SCOPE)
    assert context.note and not context.messages


async def test_transport_links_pair_a_delivered_response_with_the_original_speaker(tmp_path):
    from packages.core.group_view import GroupView

    items = [
        message(1, "#agenda 确认顺序", user_id=902, time=970),
        message(2, "另一位的安排", user_id=903, time=975),
        message(3, user_id=800, time=980, message=[
            {"type":"reply", "data":{"id":"1"}},
            {"type":"at", "data":{"qq":"902"}},
            {"type":"text", "data":{"text":"第一项开幕，第二项观展。"}},
        ]),
        message(4, "第二个呢", user_id=902, time=1000),
    ]
    *_, client = make(tmp_path, [{"messages":items}])
    ctx = await client.fetch(SCOPE, message_id=4, message_time=1000)
    view = GroupView(800, 902)
    dialogue, recent, active = view.dialogue([], ctx.messages, 1000, 0, as_of=ctx.as_of)
    assert "成员1 " in dialogue and "#agenda" in dialogue and "第二项观展" in dialogue
    assert "同名成员" not in dialogue and "902" not in dialogue
    assert [r["message_id"] for r in recent] == ["2"] and not active
    assert not view.room_pairs


def transport_pair(uid=902, at=1000):
    return [{"role":"user", "speaker_id":uid, "speaker_name":"同名", "text":"#list", "time":at-10, "message_id":"12"},
            {"role":"assistant", "speaker_id":800, "text":"甲、乙、丙", "time":at, "message_id":"13",
             "reply_to_message_id":"12", "reply_to_speaker_id":uid}]


@pytest.mark.parametrize("change", [
    {"speaker_id": 999}, {"reply_to_message_id": "unknown"}, {"reply_to_speaker_id": 999},
    {"time": 965}, {"time": 1060}, {"time": None}, {"message_id": ""}, {"role": "user"},
])
def test_never_infer_reply_ownership_from_adjacent_lines_or_names(change):
    from packages.core.group_view import GroupView

    data = transport_pair()
    data[-1].update(change)
    view = GroupView(800, 902)
    assert not view.dialogue([], data, 1050, 0, as_of=1050)[0]
    assert not view.room_pairs


def test_replaying_real_message_ids_deduplicates_the_saved_exchange_and_keeps_order():
    from packages.core.group_context import GroupLine
    from packages.core.group_view import GroupView

    transport = transport_pair()
    saved = [{"role":"user", "time":990, "message_id":"12", "content":GroupLine(902, "同名", "#list").envelope()},
             {"role":"assistant", "content":"甲、乙、丙", "reply_to_speaker_id":902}]
    newer = transport_pair(at=1015)
    newer[0].update(message_id="14", text="#books")
    newer[1].update(message_id="15", reply_to_message_id="14", text="一、二、三")
    view = GroupView(800, 902)
    dialogue, remaining, archive = view.dialogue(saved, transport+newer, 1020, 0, as_of=1020)
    assert dialogue.count("甲、乙、丙") == 1
    assert dialogue.index("甲、乙、丙") < dialogue.index("一、二、三")
    assert not remaining and not archive
    saved[-1]["identity"] = True
    assert not view.dialogue(saved, transport, 1020, 0)[0]


def test_expired_and_unlinked_outputs_do_not_survive_the_live_lookback():
    from packages.core.group_view import GroupView

    view = GroupView(800, 902)
    old = transport_pair()
    assert not view.dialogue([], old, 2200, 0, as_of=2200)[0]
    assert not view.dialogue([], old[1:], 1010, 0, as_of=1010)[0]


async def test_fetch_captures_non_bot_recent_image_refs_and_skips_bot_or_reset(tmp_path):
    rows = [
        message(1, user_id=901, time=900, message=[{"type": "image", "data": {"file": "reset.png"}}]),
        message(2, user_id=901, time=910, text="#reset"),
        message(
            3,
            user_id=901,
            time=950,
            message=[
                {"type": "text", "data": {"text": "看战绩"}},
                {"type": "image", "data": {"url": "https://gchat.qpic.cn/a.png"}},
            ],
        ),
        message(4, user_id=800, time=960, message=[{"type": "image", "data": {"file": "bot.png"}}]),
        message(
            5,
            user_id=902,
            time=970,
            message=[{"type": "image", "data": {"file": "meme.png", "sub_type": "1"}}],
        ),
    ]
    _, db, _, client = make(tmp_path, [{"messages": rows}])
    db.set_state("group_context_reset", SCOPE.key, {"message_id": "2", "at": 910})
    context = await client.fetch(SCOPE, message_id=6, message_time=1000)
    assert [item["message_id"] for item in context.recent_images] == ["3", "5"]
    assert context.recent_images[0]["text"] == "看战绩 [图片]"
    assert context.recent_images[0]["refs"][0].url == "https://gchat.qpic.cn/a.png"
    assert context.recent_images[0]["refs"][0].sticker_hint is False
    assert context.recent_images[1]["refs"][0].sticker_hint is True
