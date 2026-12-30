"""Consistency across QQ admission, agent handoff, and backend-specific replies."""

from unittest.mock import AsyncMock, Mock

import pytest

from apps.qqbot import bot_management
from apps.qqbot.router import Request
from packages.chat.routing import TurnBudget, select
from packages.core import agent_mode, goal_dialogue, workflow_dialogue, workflow_private
from packages.core.chat import ConversationScope
from packages.core.media import MediaRef, PreparedMedia
from packages.core.reasoning_policy import save
from packages.core.share_cards import ShareCard
from test_admin_management import env as env
from test_agent_engine import agent as agent, q
from test_ddl_tool import _make_env
from test_gpt_chat_backend import _completed_sse, _setup_router

CARD = ShareCard("https://example.org/article", "测试文章", "摘要")


async def test_card_only_oneshot_has_gpt_deadline_and_bypasses_browser(tmp_path):
    env = _setup_router(tmp_path, gpt_sse=[_completed_sse("已读卡片")])
    router = env.router
    router.web.set_enabled(True)
    router.web.reply = AsyncMock()
    save(env.settings, env.db, {"direct": "max", "automatic": "high", "seconds": 300})
    req = Request(800, 201, "private", 201, "#gpt", message_id=22, share_cards=(CARD,))
    assert router._direct_gpt(req) and router._turn_timeout(req) == 300
    assert await router.handle(req) == "已读卡片"
    assert len(env.gpt_requests) == 1 and "测试文章" in str(env.gpt_requests[0])
    assert not env.ds_requests
    router.web.reply.assert_not_awaited()
    req.text = "#gpt status"
    assert not select(req).oneshot
    assert not select(req).api_turn(router.plugins)


def test_media_switches_and_non_gpt_card_budget(tmp_path):
    router = _make_env(tmp_path).router
    req = q("#gpt")
    assert not select(req).oneshot
    req.reply_message_id = 0
    assert select(req).oneshot
    req.reply_message_id = None
    req.share_cards = (CARD,)
    req.text = ""
    assert router._turn_timeout(req) >= 60
    assert router._turn_timeout(req, automatic=True) >= 60


def test_same_deadline_for_gpt_queue_and_generation():
    direct = TurnBudget(0, 90, True, False)
    research = TurnBudget(0, 90, False, True)
    assert direct.queue(30) == 60 and direct.generation(70) == 20
    assert research.queue(30) == 180 and research.generation(70) == 90


async def test_owner_classifiers_run_once_and_oneshot_has_no_actions(agent, monkeypatch):
    router = agent.router
    router.chat.backends.set_private("gpt")
    router.chat.gpt_llm.complete_message.return_value = {"content": "好的"}
    checks = []
    for module, method, wrapper in (
        (goal_dialogue, "handle", AsyncMock),
        (bot_management, "handle", AsyncMock),
        (workflow_dialogue, "route", Mock),
        (workflow_private, "route", Mock),
    ):
        check = wrapper(wraps=getattr(module, method))
        monkeypatch.setattr(module, method, check)
        checks.append(check)
    assert await router.handle(q("你好呀")) == "好的"
    assert await router.handle(q("#gpt 你好", 44)) == "好的"
    assert [check.call_count for check in checks] == [1, 1, 1, 1]


async def test_revoked_autonomous_grant_during_media_never_calls_another_model(agent):
    router = agent.router
    router.chat.backends.set_private("gpt")
    agent.db.set_state(agent_mode.AUTONOMOUS_NS, agent.memory.scope, {"enabled": True, "revision": 1})
    agent.execute = AsyncMock()
    router.llm.complete = AsyncMock()
    router.web.reply = AsyncMock()

    async def switch(*args, **kwargs):
        router.chat.backends.set_private("deepseek")
        return PreparedMedia(), ""

    router.prepare_request_media = switch
    req = q("帮我分析一下")
    req.attachments = (MediaRef("image", "fake"),)
    assert await router.handle(req) is None
    assert req._autonomous_revision == 1
    agent.execute.assert_not_awaited()
    router.chat.gpt_llm.complete_message.assert_not_awaited()
    router.llm.complete.assert_not_awaited()
    router.web.reply.assert_not_awaited()


@pytest.mark.parametrize("backend", ["gpt", "deepseek"])
async def test_shared_private_clarification_history_metadata(tmp_path, backend):
    env = _make_env(tmp_path, chatgpt=True)
    chat = env.router.chat
    chat.gpt_llm = env.llm
    scope = ConversationScope(800, "private", 900)
    question = "2036年9月1日提醒我交报告"
    draft = await chat.reply(
        scope,
        900,
        "主人",
        question,
        message_id=77,
        backend=backend,
        share_cards=(CARD,),
        defer_commit=True,
    )
    assert draft.user["ddl_source_text"] == question
    assert "测试文章" in draft.user["ddl_untrusted_context"]
    assert draft.user["ddl_chain_id"] == draft.assistant["ddl_chain_id"]
    for item in (draft.user, draft.assistant):
        assert item["ddl_pending_clarification"] and item["ddl_private"]
    assert env.db.get_state("ddl_pending_chain", scope.key) is None
