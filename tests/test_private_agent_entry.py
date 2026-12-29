"""Offline owner routing with fake models, QQ delivery, and a previously enabled browser bridge."""

from base64 import b64encode
from unittest.mock import AsyncMock, Mock

import pytest

from apps.qqbot import personal
from apps.qqbot.question_retry import NOTICE
from apps.qqbot.router import AGENT_UNAVAILABLE
from packages.core import agent_mode, goal_dialogue
from packages.core.chat import ConversationScope
from packages.core.gpt_recovery import GPTFailure
from packages.core.media import MediaRef, PreparedMedia
from packages.core.personal_tools import CURRENT
from packages.core.private_hybrid import private_scope
from test_admin_management import env as env
from test_agent_engine import agent as agent, q
from test_gpt_chat_backend import PNG_1X1


@pytest.fixture
def active(agent):
    router = agent.router
    router.chat.backends.set_private("gpt")
    router.web.set_enabled(True)
    router.web.reply = AsyncMock(return_value="网页回答")
    router._chat_turn = AsyncMock(return_value="旧私聊")
    router.chat.gpt_llm.complete_message.return_value = {"content": "助手回答"}
    return agent


@pytest.mark.parametrize("text", ["你好呀", "为什么天是蓝色的？", "#话题#", ""])
async def test_owner_text_and_image_share_agent_context(active, monkeypatch, text):
    router = active.router
    req = q(text)
    if not text:
        req.attachments = (MediaRef("image", "fake"),)
        router.chat.media.prepare = AsyncMock(
            return_value=PreparedMedia(
                images=(
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64," + b64encode(PNG_1X1).decode()},
                    },
                )
            )
        )
    checked = AsyncMock(wraps=goal_dialogue.handle)
    monkeypatch.setattr(goal_dialogue, "handle", checked)
    active.execute = AsyncMock(wraps=active.execute)
    active.memory.prepare = AsyncMock(wraps=active.memory.prepare)
    assert await router.handle(req) == "助手回答"
    checked.assert_awaited_once_with(active, req)
    active.execute.assert_awaited_once_with(req)
    active.memory.prepare.assert_awaited_once_with(req)
    assert req.agent_turn and req.personal is not None and CURRENT.get() is None
    call = router.chat.gpt_llm.complete_message.await_args
    assert "个人 Agent" in call.args[0][0]["content"]
    if not text:
        assert "data:image/png" in str(call.args)
    router._chat_turn.assert_not_awaited()
    router.web.reply.assert_not_awaited()


async def test_explicit_web_and_gpt_commands_keep_agent_in_charge(active):
    router = active.router
    assert "个人助手" in await router.handle(q("#web on"))
    assert router.web.enabled
    assert "#reset" in await router.handle(q("#help chat"))
    assert "接管" not in await router.handle(q("#gpt status"))
    assert "私聊通道：个人助手" in router.status()
    assert "已清空" in await router.handle(q("#reset"))
    assert "DeepSeek" in await router.handle(q("#gpt private deepseek"))
    assert await router.handle(q("#gpt 你好吗？")) == "助手回答"
    scope = ConversationScope(800, "private", 900)
    assert router.chat.backends.resolve(scope) == "deepseek"
    router.llm.configured = True
    router.llm.complete = AsyncMock(return_value="使用已选模型")
    assert await router.handle(q("你好", 39)) == "使用已选模型"
    assert "个人 Agent" in router.llm.complete.await_args.args[0][0]["content"]
    router.chat.gpt_llm.complete_message.assert_awaited_once()
    router.web.reply.assert_not_awaited()
    router._chat_turn.assert_not_awaited()


@pytest.mark.parametrize(
    "condition,expected",
    [
        ("personal_agent", "个人助手已关闭"),
        ("chat", "聊天功能已关闭"),
        ("execution", "多步执行已关闭"),
        ("gpt", "GPT 聊天功能已关闭"),
        ("auth", "尚未完成授权"),
        ("error", AGENT_UNAVAILABLE),
        ("empty", AGENT_UNAVAILABLE),
        ("detached", AGENT_UNAVAILABLE),
    ],
)
async def test_disabled_or_failed_agent_never_falls_back(active, condition, expected):
    router = active.router
    if condition == "execution":
        active.db.set_state(agent_mode.NS, private_scope(active.settings), dict(enabled=False, revision=1))
    elif condition == "auth":
        router.chat.gpt_llm.configured = False
    elif condition == "error":
        active.execute = AsyncMock(side_effect=RuntimeError("private contents"))
    elif condition == "empty":
        router.chat.reply = AsyncMock(return_value=None)
    elif condition == "detached":
        router.personal = None
    else:
        active.db.set_state("features", condition, False)
    send = AsyncMock(return_value={"message_id": 123})
    result = await active.route(q("为什么天是蓝色的？"), send)
    assert expected in result.text and "private contents" not in result.text
    assert "Kurisu" in await router.handle(q("#help", 34))
    assert not active.questions.pending and CURRENT.get() is None
    router._chat_turn.assert_not_awaited()
    router.web.reply.assert_not_awaited()
    router.chat.gpt_llm.complete_message.assert_not_awaited()


async def test_startup_failure_rejects_owner_prompts_but_keeps_commands_and_group_chat(env, monkeypatch):
    router = env.router
    router.web.set_enabled(True)
    router.web.reply = AsyncMock()
    router.chat.reply = AsyncMock()
    router._chat_turn = AsyncMock(return_value="群聊回答")
    monkeypatch.setattr(personal, "PersonalAgent", Mock(side_effect=RuntimeError("startup failure")))
    personal.start(router, [])
    assert router.personal is None
    for i, text in enumerate(["你好", "#gpt 能看见吗", "#无法识别"], 10):
        assert await router.handle(q(text, i)) == AGENT_UNAVAILABLE
    assert "DDL" in await router.handle(q("#ddl list"))
    assert await router.handle(q("你好", user=202)) is None
    other = q("你好")
    other.target_id = 202
    assert await router.handle(other) is None
    router.web.reply.assert_not_awaited()
    router.chat.reply.assert_not_awaited()
    router._chat_turn.assert_not_awaited()
    assert await router.handle(q("你好", user=202, kind="group")) == "群聊回答"
    router._chat_turn.assert_awaited_once()


async def test_public_search_and_owner_reminders_remain_available(active):
    router = active.router
    active.settings.websearch_auto = True
    assert await router.handle(q("公开发布的最新消息是什么？")) == "助手回答"
    client = router.chat.gpt_llm.complete_message
    assert client.await_args.kwargs["web_search"]
    assert await router.handle(q("我还有哪些 DDL？", 34)) == "助手回答"
    assert not client.await_args.kwargs["web_search"]
    assert "manage_ddl" in {t["function"]["name"] for t in client.await_args.kwargs["tools"]}
    router.web.reply.assert_not_awaited()
    router._chat_turn.assert_not_awaited()


@pytest.mark.parametrize("detached", [False, True])
async def test_safe_retry_ignores_browser_switch_but_requires_same_agent(active, detached):
    router = active.router
    active.questions.clock = lambda: 0
    send = AsyncMock(side_effect=[{"message_id": 41}, {"message_id": 42}])
    client = router.chat.gpt_llm.complete_message
    client.side_effect = [GPTFailure("connect"), {"content": "安全续答"}]
    result = await active.route(q("为什么天是蓝色的？"), send)
    assert result.text == NOTICE
    if detached:
        router.personal = None
    active.questions.clock = lambda: 20
    await active.questions.tick()
    assert active.questions.pending is None
    assert send.await_count == client.await_count == (1 if detached else 2)
    if not detached:
        assert not client.await_args.kwargs["web_search"]
        assert send.await_args.args[0].extract_plain_text() == "安全续答"
    router._chat_turn.assert_not_awaited()
    router.web.reply.assert_not_awaited()
