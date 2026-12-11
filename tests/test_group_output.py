"""Internal routing metadata must not become QQ reply text or a style example."""
import copy
import json
import time

import pytest

from packages.core.chat import ChatService, ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.group_context import normalize_group_reply


def envelope(message="评什么理？先把事情讲清楚。", **overrides):
    return json.dumps({
        "speaker_id": 800,
        "reply_to_speaker_id": 901,
        "reply_to_speaker_name": "测试成员",
        "message": message,
        **overrides,
    }, ensure_ascii=False)


class AnswerLLM:
    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    async def complete(self, messages, **kwargs):
        self.calls.append(copy.deepcopy(messages))
        return self.answer


def make_chat(tmp_path, answer):
    settings = Settings(_env_file=None, data_dir=tmp_path, group_chat_persona="kurisu")
    db = Database(settings.database_path)
    llm = AnswerLLM(answer)
    return db, llm, ChatService(settings, db, llm)


def stored_messages(db, scope):
    with db.transaction() as conn:
        row = conn.execute("SELECT messages FROM conversations WHERE scope=?", (scope.key,)).fetchone()
    return json.loads(row["messages"])


async def test_routing_envelope_is_removed_before_return_and_storage(tmp_path):
    body = "评什么理？先把事情讲清楚。"
    db, _, chat = make_chat(tmp_path, envelope(body))
    scope = ConversationScope(800, "group", 100)

    assert await chat.reply(scope, 901, "测试成员", "来评评理") == body
    stored = stored_messages(db, scope)
    assert stored[-1]["content"] == body
    assert stored[-1]["reply_to_speaker_id"] == 901
    assert stored[-1]["reply_to_speaker_name"] == "测试成员"


@pytest.mark.parametrize("layers", [1, 2, 4])
def test_nested_routing_envelopes_are_unwrapped(layers):
    text = "这是实际聊天正文。"
    for _ in range(layers):
        text = envelope(text)
    assert normalize_group_reply(text, 800, 901) == "这是实际聊天正文。"


@pytest.mark.parametrize("body", [
    '{"message":"业务数据","count":2}',
    '正文中包含 {"speaker_id":123}，只是文字。',
    '```python\nprint("hello")\n```',
    '```json\n{"message":"业务数据"}\n```',
])
def test_extracted_body_keeps_json_code_and_regular_text(body):
    assert normalize_group_reply(envelope(body), 800, 901) == body


@pytest.mark.parametrize("answer", [
    "这是自然聊天正文。",
    '{"message":"合法业务数据"}',
    '{"status":"ok","items":[1,2]}',
    '[{"message":"一条记录"}]',
    'null',
    '"一个JSON字符串"',
    '正文前缀 ' + envelope(),
    envelope() + ' 正文后缀',
    '```json\n' + envelope() + '\n```',
    '```python\nrecord = ' + envelope() + '\n```',
    '{"speaker_id":800,"message":"不完整的业务对象"}',
])
def test_non_routing_outputs_and_code_examples_are_preserved(answer):
    assert normalize_group_reply(answer, 800, 901) == answer


@pytest.mark.parametrize("overrides", [
    {"speaker_id": 801},
    {"reply_to_speaker_id": 902},
    {"speaker_id": "800"},
    {"reply_to_speaker_id": "901"},
    {"speaker_id": True},
    {"reply_to_speaker_name": None},
    {"message": ""},
    {"message": "   "},
    {"message": {"text": "nested business data"}},
    {"extra": "this is an explicit business object"},
])
def test_only_full_schema_with_matching_identity_is_unwrapped(overrides):
    answer = envelope(**overrides)
    assert normalize_group_reply(answer, 800, 901) == answer


async def test_existing_leaked_history_is_rendered_as_text_without_erasing_archive(tmp_path):
    db, llm, chat = make_chat(tmp_path, "这次正常回答。")
    scope = ConversationScope(800, "group", 100)
    history = [
        {"role": "user", "content": json.dumps({
            "speaker_id": 901, "speaker_name": "旧成员", "message": "先前的话题",
        }, ensure_ascii=False)},
        {"role": "assistant", "content": envelope("旧回复正文。"),
         "reply_to_speaker_id": 901, "reply_to_speaker_name": "旧成员"},
    ]
    with db.transaction() as conn:
        conn.execute("INSERT INTO conversations VALUES(?,?,?,?)", (
            scope.key, "", json.dumps(history, ensure_ascii=False), time.time(),
        ))

    assert await chat.reply(scope, 902, "新成员", "接着说") == "这次正常回答。"
    assistant_examples = [message["content"] for message in llm.calls[-1] if message["role"] == "assistant"]
    assert assistant_examples == []
    assert any('机器人 →成员2 说："旧回复正文。"' in str(m["content"]) for m in llm.calls[-1] if m["role"] == "user")
    assert stored_messages(db, scope)[:2] == history


async def test_private_reply_is_not_subject_to_group_routing_unwrap(tmp_path):
    answer = envelope()
    db, _, chat = make_chat(tmp_path, answer)
    scope = ConversationScope(800, "private", 901)
    assert await chat.reply(scope, 901, "测试成员", "给我一个数据对象") == answer
    assert stored_messages(db, scope)[-1]["content"] == answer
