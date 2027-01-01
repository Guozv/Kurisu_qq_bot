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
        await router.observe_group(Request(800, 202, "group", 101, update, addressed=False, message_id=22))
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
    router.chat.gpt_llm.complete.side_effect = None
    router.chat.gpt_llm.complete.return_value = json.dumps(
        {"action": "no_name", "target": "F1", "evidence": reply.text}
    )
    await router.observe_group(reply)
    router.chat.gpt_llm.complete.assert_awaited_once()
    assert "生效" in await router.handle(reply)
    assert router.chat.gpt_llm.complete_message.await_count == count
    assert "旧称呼" in router.chat.interactions.prompt(101, 202)
    assert not router.chat.interactions.prompt(101, 201)
    await router.chat.clear_member(ConversationScope(800, "group", 101), 202)
    assert not router.chat.interactions.prompt(101, 202)
    assert not router.turns.valid(req)


@pytest.mark.parametrize("action", ["chat", "gpu", "timeout"])
async def test_a_real_qq_reply_allows_normal_chat_and_explicit_feedback(tmp_path, action):
    from test_image_context_chat import RecordingResolver

    router, db, _ = _make_router(tmp_path)
    router.chat.backends.set_group(101, "gpt")
    answer = "你电脑里还是旧的那块显卡吧。"
    router.chat.gpt_llm.complete_message.side_effect = [
        {"role": "assistant", "content": answer},
        {"role": "assistant", "content": "换了哪一款？"} if action == "chat" else {
            "tool_calls": [{"id": "feedback1", "type": "function", "function": {
                "name": "review_reply_feedback", "arguments": "{}"}}]
        },
    ]
    send = AsyncMock(return_value={"message_id": 7111})
    await router.handle(Request(800, 202, "group", 101, "我的配置", message_id=21), send=send)
    router.message_images = RecordingResolver(context=answer)
    text = "之前你沿用的显卡资料已经过期，以后别用了" if action == "gpu" else "我换显卡了"

    async def judge(messages, **kwargs):
        data = json.loads(messages[1]["content"])
        assert data["current"] == text
        assert data["candidates"]["F1"]["text"] == answer
        assert "gpu" in data["candidates"]["F1"]["actions"]
        if action == "timeout":
            raise TimeoutError()
        if action == "chat":
            return '{"action":"chat"}'
        return json.dumps({"action": "gpu", "target": "F1", "evidence": text})

    router.chat.gpt_llm.complete.side_effect = judge
    req = Request(
        800, 202, "group", 101, text, message_id=22, reply_message_id=7111, quoted_text="伪造的正文"
    )
    result = await router.handle(req)
    assert router.chat.gpt_llm.complete_message.await_count == 2
    assert "review_reply_feedback" in str(router.chat.gpt_llm.complete_message.await_args.kwargs)
    assert router.chat.gpt_llm.complete.await_count == int(action != "chat")
    assert req.feedback_unverified is (action == "timeout")
    if action == "gpu":
        assert "生效" in result and req.feedback
        assert "旧显卡" in router.chat.interactions.prompt(101, 202)
        assert "旧显卡" not in router.chat.interactions.prompt(101, 203)
        router.chat.interactions.review(
            101, router.chat.interactions.view(101)["feedback"][0]["id"], "revoke"
        )
        assert "旧显卡" not in router.chat.interactions.prompt(101, 202)
    else:
        assert not req.feedback
        if action == "chat":
            assert result == "换了哪一款？"
        else:
            assert "未能核实" in result
        assert not router.chat.interactions.view(101)["feedback"]


async def test_unquoted_group_chat_and_commands_do_not_launch_feedback_judge(tmp_path):
    router, db, _ = _make_router(tmp_path)
    router.chat.backends.set_group(101, "gpt")
    send = AsyncMock(return_value={"message_id": 7111})
    await router.handle(Request(800, 202, "group", 101, "我的配置", message_id=21), send=send)
    for i, options in enumerate(
        ({"addressed": False}, {"explicit_at": True}, {"reply_message_id": 7111}), 22
    ):
        req = Request(800, 202, "group", 101, "#help" if i == 24 else "我开玩笑的", message_id=i, **options)
        await router.observe_group(req)
        assert not req.feedback
    router.chat.gpt_llm.complete.assert_not_awaited()
