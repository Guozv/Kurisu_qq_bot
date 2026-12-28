"""Offline tests of owner-only, pre-submission continuations through the normal QQ router."""

import asyncio
import json
from contextlib import closing
from unittest.mock import AsyncMock

import pytest

from apps.qqbot.question_retry import NOTICE
from packages.core import private_reliability
from packages.core.chat import ConversationScope
from packages.core.gpt_recovery import GPTFailure
from test_admin_management import env as env
from test_agent_engine import agent as agent, q

QUESTION = "为什么天是蓝色的？"
ANSWER = "因为空气分子对短波长光的散射更强。"


@pytest.fixture
def active(agent):
    agent.router.chat.backends.set_private("gpt")
    agent.router.chat.gpt_llm.complete_message.side_effect = [GPTFailure("connect"), {"content": ANSWER}]
    agent.questions.clock = lambda: 0
    return agent


def wire():
    return AsyncMock(side_effect=[{"message_id": 310}, {"message_id": 311}, {"message_id": 312}])


async def start(a, send):
    result = await a.route(q(QUESTION), send)
    assert result.text == NOTICE
    assert a.questions.pending
    a.questions.clock = lambda: 15


async def test_owner_question_resumes_with_tools_disabled_and_one_final_receipt(active):
    send = wire()
    await start(active, send)
    assert await active.route(q(QUESTION), send) is None  # duplicate incoming event
    await active.questions.tick()
    await active.questions.tick()
    assert not active.questions.pending
    calls = active.router.chat.gpt_llm.complete_message.await_args_list
    assert len(calls) == send.await_count == 2
    assert calls[1].kwargs["reasoning_effort"] == calls[0].kwargs["reasoning_effort"]
    assert not calls[1].kwargs["web_search"]
    assert {t["function"]["name"] for t in calls[1].kwargs["tools"]} <= {"request_deep_reasoning"}
    assert send.await_args.args[0].extract_plain_text() == ANSWER
    with closing(active.db.connect()) as c:
        rows = json.loads(c.execute("SELECT messages FROM conversations").fetchone()[0])
        assert [m["content"] for m in rows] == [QUESTION, ANSWER]
        assert rows[-1]["message_ids"] == ["311"]
        assert c.execute("SELECT COUNT(*) FROM chat_deliveries").fetchone()[0] == 2


@pytest.mark.parametrize(
    "kind", ["unknown", "timeout", "certificate", "quota", "rate_limit", "auth", "provider"]
)
async def test_no_retry_for_uncertain_or_rejected_submissions(active, kind):
    active.router.chat.gpt_llm.complete_message.side_effect = GPTFailure(kind)
    result = await active.route(q(QUESTION), wire())
    assert result.text == str(GPTFailure(kind))
    assert not active.questions.pending


@pytest.mark.parametrize(
    "text",
    [
        "能否给我发送通知？",
        "可以提醒我明天取快递吗？",
        "密码为什么是 secret？",
        "现在几点？",
        "你好",
        "帮我执行命令好吗？",
    ],
)
async def test_non_questions_or_sensitive_operations_never_queued(active, text):
    await active.route(q(text), wire())
    assert not active.questions.pending


@pytest.mark.parametrize(
    "condition", ["age", "changed", "cancel", "reset", "external_reset", "revoke", "backend", "policy"]
)
async def test_stale_or_disabled_question_discarded_before_generation(active, condition):
    send = wire()
    await start(active, send)
    if condition == "age":
        active.questions.clock = lambda: 600
    elif condition in {"changed", "cancel", "reset"}:
        text = {"changed": "换一个问题，什么是浮力？", "cancel": "取消续答", "reset": "#reset"}[condition]
        result = await active.route(q(text, 90), send)
        if condition == "cancel":
            assert "已取消" in result.text
    elif condition == "external_reset":
        await active.router.chat.clear(ConversationScope(800, "private", 900))
    elif condition == "revoke":
        active.db.set_state("features", "chat", False)
    elif condition == "backend":
        active.router.chat.backends.set_private("deepseek")
    else:
        with active.db.transaction() as c:
            private_reliability.change(c, active.settings, "recovery", False, 0)
            private_reliability.change(c, active.settings, "recovery", True, 1)
    count = active.router.chat.gpt_llm.complete_message.await_count
    sent = send.await_count
    await active.questions.tick()
    assert not active.questions.pending
    assert active.router.chat.gpt_llm.complete_message.await_count == count and send.await_count == sent


async def test_late_response_after_new_owner_message_discarded(active):
    send = wire()
    await start(active, send)
    inside = asyncio.Event()

    async def slow(*args, **kwargs):
        inside.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            return {"content": ANSWER}

    active.router.chat.gpt_llm.complete_message.side_effect = slow
    task = asyncio.create_task(active.questions.tick())
    await asyncio.wait_for(inside.wait(), 2)
    await active.route(q("#reset", 200), send)
    await asyncio.wait_for(task, 2)
    assert not active.questions.pending
    assert send.await_count == 2 and ANSWER not in str(send.await_args_list)


async def test_queued_question_backoff_then_unknown_does_not_replay(active):
    send = wire()
    await start(active, send)
    client = active.router.chat.gpt_llm.complete_message
    client.side_effect = [GPTFailure("connect"), GPTFailure("unknown")]
    await active.questions.tick()
    assert active.questions.pending
    await active.questions.tick()
    assert client.await_count == 2
    active.questions.clock = lambda: 45
    await active.questions.tick()
    assert not active.questions.pending
    assert send.await_count == 1 and client.await_count == 3


@pytest.mark.parametrize("when", ["wait", "final"])
async def test_uncertain_qq_send_drops_question(active, when):
    send = AsyncMock(side_effect=[{}] if when == "wait" else [{"message_id": 8}, {}])
    await active.route(q(QUESTION), send)
    active.questions.clock = lambda: 20
    await active.questions.tick()
    await active.questions.tick()
    assert not active.questions.pending
    assert send.await_count == (1 if when == "wait" else 2)
    with closing(active.db.connect()) as c:
        assert not c.execute("SELECT 1 FROM conversations").fetchone()


async def test_no_retry_of_second_round_after_tool_response(active):
    client = active.router.chat.gpt_llm.complete_message
    client.side_effect = [
        {
            "tool_calls": [
                {"type": "function", "id": "call", "function": {"name": "manage_ddl", "arguments": "{}"}}
            ]
        },
        GPTFailure("connect"),
    ]
    result = await active.route(q(QUESTION), wire())
    assert result.text != NOTICE and client.await_count == 2
    assert not active.questions.pending


async def test_agent_off_and_non_owner_turns_never_defer(active):
    send = wire()
    await active.route(q(QUESTION, user=401), send)
    active.db.set_state("features", "personal_agent", False)
    await active.route(q(QUESTION), send)
    assert not active.questions.pending


async def test_authorization_revision_change_stops_retry(active):
    from types import SimpleNamespace
    from packages.core import gpt_recovery

    llm = active.router.chat.gpt_llm
    valid = {"revision": "first"}

    async def failed(*args, **kwargs):
        gpt_recovery.active().login_revision = valid["revision"]
        raise GPTFailure("connect")

    llm.login = SimpleNamespace(current=lambda rev: valid["revision"] == rev)
    llm.complete_message.side_effect = failed
    send = wire()
    await start(active, send)
    valid["revision"] = "second"
    await active.questions.tick()
    assert llm.complete_message.await_count == send.await_count == 1
    assert not active.questions.pending


async def test_second_tick_during_delivery_cannot_submit_again(active):
    inside, finish = asyncio.Event(), asyncio.Event()

    async def send(msg, **kw):
        if msg.extract_plain_text() == ANSWER:
            inside.set()
            await finish.wait()
            return {"message_id": 32}
        return {"message_id": 31}

    await start(active, send)
    task = asyncio.create_task(active.questions.tick())
    await asyncio.wait_for(inside.wait(), 2)
    await active.questions.tick()
    finish.set()
    await asyncio.wait_for(task, 2)
    assert active.router.chat.gpt_llm.complete_message.await_count == 2
    assert not active.questions.pending
