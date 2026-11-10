"""Near-turn role reminders are private request context, not conversation memory."""
import copy
import json
import time

import pytest

from packages.core.chat import ChatService, ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.personas import private_role_reminder, private_system_prompt


class RecordingLLM:
    def __init__(self):
        self.calls = []

    async def complete(self, messages, **kwargs):
        self.calls.append((copy.deepcopy(messages), copy.deepcopy(kwargs)))
        return "记忆摘要：实验编号 X。" if kwargs.get("model") == "summary-only" else "收到这轮消息。"


def make_chat(tmp_path, **overrides):
    settings = Settings(_env_file=None, data_dir=tmp_path, llm_summary_model="summary-only", **overrides)
    db = Database(settings.database_path)
    llm = RecordingLLM()
    return settings, db, llm, ChatService(settings, db, llm)


async def test_reminder_follows_memory_and_history_but_precedes_latest_private_input(tmp_path):
    settings, db, llm, chat = make_chat(tmp_path, private_chat_persona="kurisu")
    scope = ConversationScope(800, "private", 900)
    history = [{"role": "user", "content": "请记住实验编号 X。"},
               {"role": "assistant", "content": "已经记住。"}]
    summary = "用户讨论的是实验编号 X，不是编号 Y。"
    with db.transaction() as conn:
        conn.execute("INSERT INTO conversations VALUES(?,?,?,?)",
                     (scope.key, summary, json.dumps(history, ensure_ascii=False), time.time()))

    await chat.reply(scope, 900, "主人", "接着说这个实验。")
    messages, _ = llm.calls[0]
    reminder = private_role_reminder(settings)
    assert reminder
    assert messages[0] == {"role": "system", "content": private_system_prompt(settings)}
    assert summary in messages[1]["content"]
    assert messages[2:4] == history
    assert messages[-2] == {"role": "system", "content": reminder}
    assert messages[-1] == {"role": "user", "content": "接着说这个实验。"}
    with db.transaction() as conn:
        row = conn.execute("SELECT summary,messages FROM conversations WHERE scope=?", (scope.key,)).fetchone()
    stored = json.loads(row["messages"])
    assert row["summary"] == summary
    assert stored == history + [messages[-1], {"role": "assistant", "content": "收到这轮消息。"}]
    assert all(item["role"] != "system" for item in stored)
    assert reminder not in row["messages"]


@pytest.mark.parametrize("overrides", [
    {"private_chat_persona": "default"},
    {"private_chat_persona": "kurisu", "private_chat_role_reminder": False},
    {"private_chat_persona": "kurisu", "private_chat_system_prompt": "只使用用户指定的私人角色设定。"},
])
async def test_opt_out_default_and_custom_private_prompts_do_not_receive_kurisu_reminder(tmp_path, overrides):
    settings, _, llm, chat = make_chat(tmp_path, **overrides)
    await chat.reply(ConversationScope(800, "private", 900), 900, "主人", "你好")
    messages, _ = llm.calls[0]
    assert private_role_reminder(settings) == ""
    assert messages[0] == {"role": "system", "content": private_system_prompt(settings)}
    assert messages[-1] == {"role": "user", "content": "你好"}
    assert len(messages) == 3 and "没有联网核实资料" in messages[1]["content"]


async def test_two_group_contexts_never_receive_private_role_reminder(tmp_path):
    settings, _, llm, chat = make_chat(tmp_path, private_chat_persona="kurisu")
    reminder = private_role_reminder(settings)
    assert reminder
    await chat.reply(ConversationScope(800, "group", 100), 901, "甲", "甲群内容")
    await chat.reply(ConversationScope(800, "group", 200), 902, "乙", "乙群内容")
    for messages, _ in llm.calls:
        assert [message["role"] for message in messages] == ["system", "system", "system", "user"]
        assert "current_speaker" in messages[-2]["content"]
        assert messages[0] == {"role": "system", "content": settings.chat_system_prompt}
        assert reminder not in json.dumps(messages, ensure_ascii=False)
        assert "牧濑红莉栖" not in json.dumps(messages, ensure_ascii=False)
    assert "乙群内容" not in json.dumps(llm.calls[0][0], ensure_ascii=False)
    assert "甲群内容" not in json.dumps(llm.calls[1][0], ensure_ascii=False)


async def test_compaction_uses_only_real_dialogue_and_does_not_accumulate_role_reminders(tmp_path):
    settings, db, llm, chat = make_chat(tmp_path, private_chat_persona="kurisu", chat_keep_turns=1)
    scope = ConversationScope(800, "private", 900)
    reminder = private_role_reminder(settings)
    assert reminder
    await chat.reply(scope, 900, "主人", "实验编号 X。")
    await chat.reply(scope, 900, "主人", "请继续。")
    await chat.reply(scope, 900, "主人", "再补充一点。")

    replies = [(messages, kwargs) for messages, kwargs in llm.calls if kwargs.get("model") != "summary-only"]
    summaries = [(messages, kwargs) for messages, kwargs in llm.calls if kwargs.get("model") == "summary-only"]
    assert len(replies) == 3 and len(summaries) == 2
    for messages, _ in replies:
        assert sum(item["content"] == reminder for item in messages) == 1
        assert messages[-2] == {"role": "system", "content": reminder}
        assert messages[-1]["role"] == "user"
    for messages, _ in summaries:
        assert reminder not in json.dumps(messages, ensure_ascii=False)
        source = json.loads(messages[-1]["content"])
        assert all(item["role"] in {"user", "assistant"} for item in source["messages"])
    with db.transaction() as conn:
        row = conn.execute("SELECT summary,messages FROM conversations WHERE scope=?", (scope.key,)).fetchone()
    stored = json.loads(row["messages"])
    assert len(stored) == 2
    assert stored[0] == {"role": "user", "content": "再补充一点。"}
    assert reminder not in row["messages"] and reminder not in row["summary"]
