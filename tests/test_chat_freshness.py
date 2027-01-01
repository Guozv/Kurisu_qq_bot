"""Interleave new incoming messages with a delayed generation, without QQ."""

import asyncio
import json
from contextlib import closing
from unittest.mock import AsyncMock

import pytest
from test_autoreply import _make_router

from apps.qqbot.router import Request
from packages.core.chat import ConversationScope
from packages.core.topics import REVIEW


@pytest.mark.parametrize(
    "direct,update,decision,expected",
    [
        (False, "不用了，已经解决了", "CANCEL", []),
        (False, "补充，应该是 Python 版本有问题", "RETRY", ["补充后回复"]),
        (False, "同问", "KEEP", ["初稿"]),
        (False, "这边没搞定，会员资格还没续", "KEEP", ["初稿"]),
        (False, "同问", "CANCEL", []),
        (False, "同问", "RETRY", ["补充后回复"]),
        (False, "他说算了，可我还在问", "KEEP", ["初稿"]),
        (False, "同问", "KEEP ANYWAY", []),
        (True, "换个话题吧", None, ["初稿"]),
    ],
)
async def test_review_only_automatic(tmp_path, direct, update, decision, expected):
    started, finish = asyncio.Event(), asyncio.Event()
    calls = []

    async def model(messages, **kwargs):
        calls.append(json.dumps(messages, ensure_ascii=False))
        if not started.is_set():
            started.set()
            await finish.wait()
            return {"role": "assistant", "content": "初稿"}
        assert decision == "RETRY"
        assert update in calls[-1] and "初稿" not in calls[-1]
        return {"role": "assistant", "content": "补充后回复"}

    reviews = []

    def judge(messages, **kwargs):
        if messages[0]["content"] == REVIEW:
            reviews.append(json.loads(messages[1]["content"]))
            return decision
        return "REPLY"

    router, db, _ = _make_router(tmp_path, gpt_complete=judge)
    router.chat.backends.set_group(101, "gpt")
    router.autoreply.set_enabled(101, True)
    router.chat.gpt_llm.complete_message.side_effect = model
    # The judge uses complete(), not the tool-capable response method.
    send = AsyncMock(return_value={"message_id": 7001})
    req = Request(800, 202, "group", 101, "程序怎么修", addressed=direct, message_id=21)
    async with asyncio.timeout(4):
        task = asyncio.create_task(router.handle(req, send=send))
        await started.wait()
        router.observe_group(Request(800, 202, "group", 101, update, addressed=False, message_id=22))
        finish.set()
        await task
    assert [call.args[0].extract_plain_text() for call in send.await_args_list] == expected
    assert len(calls) == (2 if decision == "RETRY" else 1)
    if direct:
        assert not reviews
    else:
        assert len(reviews) == 1 and reviews[0]["draft"] == "初稿"
        assert reviews[0]["trigger"]["text"] == "程序怎么修"
        assert reviews[0]["updates"] == [{"from": "成员1", "text": update, "id": "U1"}]
    with closing(db.connect()) as conn:
        row = conn.execute("SELECT messages FROM conversations WHERE scope='800:group:101'").fetchone()
        if not expected:
            assert not row
        elif "初稿" not in expected:
            assert "初稿" not in row[0]


async def test_verified_feedback_short_circuits_chat_and_resets(tmp_path):
    router, db, _ = _make_router(tmp_path)
    router.chat.backends.set_group(101, "gpt")
    req = Request(800, 202, "group", 101, "你好", message_id=21)
    await router.handle(req, send=AsyncMock(return_value={"message_id": 7001}))
    count = router.chat.gpt_llm.complete_message.await_count
    reply = Request(
        800, 202, "group", 101, "以后别这么叫我", message_id=22, reply_message_id=7001, addressed=False
    )
    router.observe_group(reply)
    assert "生效" in await router.handle(reply)
    assert router.chat.gpt_llm.complete_message.await_count == count
    assert "旧称呼" in router.chat.interactions.prompt(101, 202)
    assert not router.chat.interactions.prompt(101, 201)
    await router.chat.clear_member(ConversationScope(800, "group", 101), 202)
    assert not router.chat.interactions.prompt(101, 202)
    assert not router.turns.valid(req)
