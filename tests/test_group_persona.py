"""Shared character prompts must preserve group boundaries and access rules."""
import copy
import json

import pytest

from apps.qqbot.router import Request, Router
from packages.core.chat import HLTV_TOOL_POLICY, ChatService, ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.personas import (
    KURISU_SYSTEM_PROMPT,
    group_role_reminder,
    group_system_prompt,
    private_role_reminder,
)
from packages.core.search_planner import NO_LIVE_POLICY


class RecordingLLM:
    def __init__(self):
        self.calls = []

    async def complete_message(self, messages, **kwargs):
        return {"content": await self.complete(messages, **kwargs)}

    async def complete(self, messages, **kwargs):
        self.calls.append((copy.deepcopy(messages), copy.deepcopy(kwargs)))
        return "群会话摘要。" if kwargs.get("model") == "summary-only" else "模型答复。"


def make_chat(tmp_path, **overrides):
    settings = Settings(_env_file=None, data_dir=tmp_path, llm_summary_model="summary-only", **overrides)
    db = Database(settings.database_path)
    llm = RecordingLLM()
    return settings, db, llm, ChatService(settings, db, llm)


async def test_same_card_in_private_and_two_groups_keeps_histories_and_speakers_separate(tmp_path):
    settings, _, llm, chat = make_chat(
        tmp_path, private_chat_persona="kurisu", group_chat_persona="kurisu",
    )
    contexts = [
        (ConversationScope(800, "private", 900), 900, "主人", "private-only-marker"),
        (ConversationScope(800, "group", 100), 901, "甲群成员", "alpha-only-marker"),
        (ConversationScope(800, "group", 200), 902, "乙群成员", "beta-only-marker"),
    ]
    for scope, user_id, name, marker in contexts:
        await chat.reply(scope, user_id, name, marker)
    for scope, user_id, name, _ in contexts:
        await chat.reply(scope, user_id, name, "继续刚才的话题")

    reminder = group_role_reminder(settings)
    assert reminder and reminder != private_role_reminder(settings)
    assert "1–2句短话" in reminder and "别排比" in reminder and "别用客服话开头" in reminder
    assert "speaker_id、speaker_name 标识发言者，message 是正文" in reminder
    assert "只接本群当前发言者和本群历史，不串私聊或别群" in reminder
    for index, (scope, user_id, name, marker) in enumerate(contexts):
        messages, _ = llm.calls[index + 3]
        assert messages[0] == {"role": "system", "content": KURISU_SYSTEM_PROMPT}
        serialized = json.dumps(messages, ensure_ascii=False)
        assert marker in serialized
        assert all(other_marker not in serialized for *_, other_marker in contexts if other_marker != marker)
        if scope.kind == "group":
            assert messages[-2] == {"role": "system", "content": reminder}
            assert json.loads(messages[-1]["content"]) == {
                "speaker_id": user_id, "speaker_name": name, "message": "继续刚才的话题",
            }


async def test_enabling_group_persona_keeps_prior_group_messages_and_summary(tmp_path):
    settings, db, llm, chat = make_chat(tmp_path)
    scope = ConversationScope(800, "group", 100)
    await chat.reply(scope, 901, "甲", "existing-group-fact")
    with db.transaction() as conn:
        row = conn.execute("SELECT messages FROM conversations WHERE scope=?", (scope.key,)).fetchone()
        history = json.loads(row["messages"])
        conn.execute("UPDATE conversations SET summary=? WHERE scope=?", ("earlier-group-summary", scope.key))

    settings.group_chat_persona = "kurisu"
    await chat.reply(scope, 902, "乙", "接着讨论")
    messages, _ = llm.calls[-1]
    assert messages[0]["content"] == KURISU_SYSTEM_PROMPT
    assert "earlier-group-summary" in messages[1]["content"]
    assert messages[2] == history[0]
    assert messages[3]["content"] == history[1]["content"]
    context = next(message["content"] for message in messages if message["role"] == "system"
                   and "current_speaker" in message["content"])
    identity = json.loads(context[context.index("{"):])
    assert identity["history_reply_targets"][0]["reply_to_speaker_id"] == 901
    assert messages[-2]["content"] == group_role_reminder(settings)
    with db.transaction() as conn:
        row = conn.execute("SELECT summary,messages FROM conversations WHERE scope=?", (scope.key,)).fetchone()
    assert row["summary"] == "earlier-group-summary"
    assert json.loads(row["messages"])[:2] == history
    assert len(json.loads(row["messages"])) == 4


async def test_private_custom_prompt_does_not_override_group_character_card(tmp_path):
    custom = "custom-private-role-marker"
    settings, _, llm, chat = make_chat(
        tmp_path, private_chat_persona="kurisu", private_chat_system_prompt=custom,
        group_chat_persona="kurisu",
    )
    await chat.reply(ConversationScope(800, "private", 900), 900, "主人", "你好")
    await chat.reply(ConversationScope(800, "group", 100), 901, "甲", "你好")
    private_messages, _ = llm.calls[0]
    group_messages, _ = llm.calls[1]
    assert private_messages[0] == {"role": "system", "content": custom}
    assert len(private_messages) == 3
    assert private_messages[1]["role"] == "system"
    assert private_messages[1]["content"].endswith(NO_LIVE_POLICY)
    assert group_messages[0] == {"role": "system", "content": KURISU_SYSTEM_PROMPT}
    assert group_messages[-2]["content"] == group_role_reminder(settings)
    assert custom not in json.dumps(group_messages)


@pytest.mark.parametrize("persona,reminder_enabled", [("default", True), ("kurisu", False)])
async def test_default_group_and_disabled_reminder_have_no_extra_role_message(tmp_path, persona, reminder_enabled):
    settings, _, llm, chat = make_chat(
        tmp_path, private_chat_persona="kurisu", group_chat_persona=persona,
        group_chat_role_reminder=reminder_enabled,
    )
    await chat.reply(ConversationScope(800, "group", 100), 901, "甲", "你好")
    messages, _ = llm.calls[0]
    expected = settings.chat_system_prompt if persona == "default" else KURISU_SYSTEM_PROMPT
    assert group_system_prompt(settings) == expected
    assert group_role_reminder(settings) == ""
    assert messages[0] == {"role": "system", "content": expected}
    assert len(messages) == 4
    assert messages[1]["content"].endswith(NO_LIVE_POLICY)
    assert messages[-2]["role"] == "system"
    assert "current_speaker" in messages[-2]["content"]


async def test_group_role_context_is_not_persisted_or_sent_to_summary(tmp_path):
    settings, db, llm, chat = make_chat(tmp_path, group_chat_persona="kurisu", chat_keep_turns=1)
    scope = ConversationScope(800, "group", 100)
    for text in ("first-group-turn", "second-group-turn", "third-group-turn"):
        await chat.reply(scope, 901, "甲", text)
    replies = [messages for messages, kwargs in llm.calls if kwargs.get("model") != "summary-only"]
    summaries = [messages for messages, kwargs in llm.calls if kwargs.get("model") == "summary-only"]
    reminder = group_role_reminder(settings)
    assert reminder
    assert len(replies) == 3 and len(summaries) == 2
    for messages in replies:
        assert messages[-2] == {"role": "system", "content": reminder}
        assert sum(message["content"] == reminder for message in messages) == 1
    for messages in summaries:
        serialized = json.dumps(messages, ensure_ascii=False)
        assert reminder not in serialized and KURISU_SYSTEM_PROMPT not in serialized
        source = json.loads(messages[-1]["content"])
        assert all(message["role"] in {"user", "assistant"} for message in source["messages"])
    with db.transaction() as conn:
        row = conn.execute("SELECT summary,messages FROM conversations WHERE scope=?", (scope.key,)).fetchone()
    stored = json.loads(row["messages"])
    assert len(stored) == 2
    assert all(message["role"] != "system" for message in stored)
    assert json.loads(stored[0]["content"])["message"] == "third-group-turn"
    assert reminder not in row["messages"] and reminder not in row["summary"]


async def test_group_character_card_does_not_inherit_private_sampling_controls(tmp_path):
    _, _, llm, chat = make_chat(
        tmp_path, group_chat_persona="kurisu", private_chat_temperature=0.95,
        private_chat_thinking="disabled",
    )
    await chat.reply(ConversationScope(800, "private", 900), 900, "主人", "你好")
    await chat.reply(ConversationScope(800, "group", 100), 901, "甲", "你好")
    _, private_options = llm.calls[0]
    _, group_options = llm.calls[1]
    assert private_options["temperature"] == 0.95
    assert private_options["thinking"] == "disabled"
    assert "thinking" not in group_options
    assert group_options.get("temperature", 0.7) == 0.7


async def test_group_persona_preserves_allowlist_trigger_and_private_management_rules(tmp_path):
    settings, db, llm, _ = make_chat(
        tmp_path, owner_qq=900, bot_qq=800, allowed_groups="100,200", group_chat_persona="kurisu",
    )
    router = Router(settings, db, llm)
    for group, addressed in ((999, True), (100, False)):
        assert await router.handle(Request(800, 901, "group", group, "hello", addressed=addressed)) is None
    assert llm.calls == []
    with db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM conversations").fetchone()[0] == 0
    result = await router.handle(Request(800, 901, "group", 100, "/feature gmail off"))
    assert "主人" in result and "私聊" in result
    assert db.get_state("features", "gmail") is None
    assert router.groups == [100, 200]
    assert llm.calls == []
    assert await router.handle(Request(800, 901, "group", 100, "hello")) == "模型答复。"
    assert llm.calls[0][0][0]["content"] == KURISU_SYSTEM_PROMPT


async def test_group_reminder_stays_next_to_latest_speaker_with_stickers_and_tools(tmp_path):
    class SchemaOnlyMcp:
        enabled = True

        async def tools(self):
            return ({"type": "function", "function": {"name": "hltv_ranking", "parameters": {}}},)

    settings, db, llm, _ = make_chat(tmp_path, group_chat_persona="kurisu")
    chat = ChatService(settings, db, llm, hltv_mcp=SchemaOnlyMcp())
    assert await chat.reply(ConversationScope(800, "group", 100), 901, "甲", "一起看比赛？",
                            sticker_labels=("无奈",)) == "模型答复。"
    messages, kwargs = llm.calls[0]
    assert kwargs["tools"][0]["function"]["name"] == "hltv_ranking"
    assert messages[-3] == {"role": "system", "content": HLTV_TOOL_POLICY}
    assert messages[-2]["role"] == "system"
    assert messages[-2]["content"].startswith(group_role_reminder(settings).replace("只发正文。", "") + "\n")
    assert "[[表情包:前:标签]]" in messages[-2]["content"]
    assert json.loads(messages[-1]["content"]) == {"speaker_id": 901, "speaker_name": "甲", "message": "一起看比赛？"}
