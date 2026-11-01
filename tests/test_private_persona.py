"""Private role configuration must not alter group prompts or erase history."""
import copy
import json

from packages.core.chat import ChatService, ConversationScope
from packages.core.config import Settings
from packages.core.db import Database


class CapturingLLM:
    def __init__(self):
        self.calls = []

    async def complete(self, messages, **kwargs):
        self.calls.append(copy.deepcopy(messages))
        return "已记录这轮对话。"


def make_chat(tmp_path, **kwargs):
    settings = Settings(_env_file=None, data_dir=tmp_path,
                        chat_system_prompt="通用群聊助手：清晰、客观地回答。", **kwargs)
    db = Database(settings.database_path)
    llm = CapturingLLM()
    return settings, db, llm, ChatService(settings, db, llm)


async def test_kurisu_persona_is_private_only_and_groups_keep_separate_context(tmp_path):
    settings, db, llm, chat = make_chat(tmp_path, private_chat_persona="kurisu")
    await chat.reply(ConversationScope(800, "private", 900), 900, "主人", "私人问题 private-marker")
    await chat.reply(ConversationScope(800, "group", 100), 901, "甲", "甲群问题 alpha-marker")
    await chat.reply(ConversationScope(800, "group", 200), 902, "乙", "乙群问题 beta-marker")

    assert len(llm.calls) == 3
    assert "牧濑红莉栖" in llm.calls[0][0]["content"]
    for messages, own_marker, other_markers in (
        (llm.calls[1], "alpha-marker", ("private-marker", "beta-marker")),
        (llm.calls[2], "beta-marker", ("private-marker", "alpha-marker")),
    ):
        assert messages[0] == {"role": "system", "content": settings.chat_system_prompt}
        serialized = json.dumps(messages, ensure_ascii=False)
        assert "牧濑红莉栖" not in serialized
        assert own_marker in serialized
        assert not any(marker in serialized for marker in other_markers)


async def test_custom_private_prompt_overrides_preset_without_changing_group(tmp_path):
    custom = "私人交流风格：保持温柔简洁，使用指定的自定义称呼。"
    settings, db, llm, chat = make_chat(
        tmp_path, private_chat_persona="kurisu", private_chat_system_prompt=custom,
    )
    await chat.reply(ConversationScope(800, "private", 900), 900, "主人", "你好")
    await chat.reply(ConversationScope(800, "group", 100), 901, "群成员", "你好")

    assert llm.calls[0][0] == {"role": "system", "content": custom}
    assert "牧濑红莉栖" not in llm.calls[0][0]["content"]
    assert llm.calls[1][0] == {"role": "system", "content": settings.chat_system_prompt}


async def test_default_private_role_preserves_existing_prompt_configuration(tmp_path):
    settings, db, llm, chat = make_chat(tmp_path)
    await chat.reply(ConversationScope(800, "private", 900), 900, "主人", "继续原来的聊天")

    assert llm.calls[0][0] == {"role": "system", "content": settings.chat_system_prompt}


async def test_changing_private_persona_keeps_existing_private_history(tmp_path):
    settings, db, llm, chat = make_chat(tmp_path)
    scope = ConversationScope(800, "private", 900)
    await chat.reply(scope, 900, "主人", "请记住之前讨论的实验 previous-experiment")

    settings.private_chat_persona = "kurisu"
    await chat.reply(scope, 900, "主人", "继续讨论这个实验")

    current = llm.calls[-1]
    assert "牧濑红莉栖" in current[0]["content"]
    assert current[1] == {"role": "user", "content": "请记住之前讨论的实验 previous-experiment"}
    assert current[2] == {"role": "assistant", "content": "已记录这轮对话。"}
    assert current[-1] == {"role": "user", "content": "继续讨论这个实验"}
    with db.transaction() as conn:
        rows = conn.execute("SELECT scope,messages FROM conversations").fetchall()
    assert len(rows) == 1
    assert rows[0]["scope"] == scope.key
    assert len(json.loads(rows[0]["messages"])) == 4
