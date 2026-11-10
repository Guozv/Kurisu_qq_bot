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
        if "SEARCH_PLAN_V1" in messages[0]["content"]:
            return json.dumps({"action": "search", "topic": "无畏契约", "queries": ["无畏契约 新手基础教学"], "reason": "explicit"})
        if kwargs.get("max_tokens") == 384:
            return json.dumps({"topic": "无畏契约", "query": "无畏契约 新手基础教学", "needs_clarification": False})
        return "根据群里的共同话题接着回答。"


class Search:
    configured = True

    def __init__(self):
        self.calls = []

    async def search(self, scope, query):
        self.calls.append((scope.key, query))
        return SearchBundle(query, (SearchResult("基础教学", "https://example.com/tutorial", "游戏基础教程"),))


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
        if entry["role"] == "system" and isinstance(content, str) and '"recent_group_messages"' in content:
            return json.loads(content.split("\n", 1)[1])["recent_group_messages"]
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
    settings, db, _, client = make(tmp_path, [{"messages": [message(1, "重置前"), message(2, "/reset"),
                                                                       message(3, "重置后"), message(4, "当前问题")]}])
    await ChatService(settings, db, Model()).clear(SCOPE, message_id=2)
    context = await client.fetch(SCOPE, message_id=4, message_time=1000)
    assert [item["text"] for item in context.messages] == ["重置后"]


async def test_reset_time_is_used_when_reset_message_is_older_than_the_fetched_window(tmp_path):
    _, db, _, client = make(tmp_path, [{"messages": [message(1, "旧内容", time=998), message(3, "新内容", time=1000)]}])
    db.set_state("group_context_reset", SCOPE.key, {"at": 999, "message_id": "2"})
    context = await client.fetch(SCOPE)
    assert [item["text"] for item in context.messages] == ["新内容"]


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


@pytest.mark.parametrize("command", ["/ping", "/help", "/reset"])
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
    assert [item["speaker_id"] for item in records] == [901, 902]
    assert all(item["speaker_name"] == "同名成员" for item in records)
    conn = db.connect()
    try:
        saved = conn.execute("SELECT messages FROM conversations WHERE scope=?", (SCOPE.key,)).fetchone()[0]
        assert "ORDINARY-GROUP-TOPIC" not in saved
    finally:
        conn.close()
    assert len(qq.calls) == 1


@pytest.mark.parametrize("text", ["你不会自己上网搜吗？", "/search 上面说的游戏新手教学"])
async def test_a_new_speaker_can_search_the_topic_from_other_members_ordinary_messages(tmp_path, text):
    settings, db, _, client = make(tmp_path, [{"messages": [message(1, "大家在聊无畏契约的新手基础教学"),
                                                          message(2, "对，基础操作怎么练", user_id=903), message(4)]}])
    model, search = Model(), Search()
    router = Router(settings, db, llm=model)
    router.group_history = client
    router.chat.search = search
    answer = await router.handle(incoming(text))
    assert "来源：" not in answer and search.calls == [(SCOPE.key, "无畏契约 新手基础教学")]
    payload = json.loads(model.calls[0][0][-1]["content"])
    assert payload["current_speaker"] == "current_member"
    assert payload["recent_group_discussion"][0]["speaker"] == "member_1"
    assert payload["recent_group_discussion"][1]["speaker"] == "member_2"
    assert "同名成员" not in json.dumps(payload, ensure_ascii=False)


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
