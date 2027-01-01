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


@pytest.mark.parametrize("choice", ["view", "text", "blocked", "flash", "card"])
async def test_auto_review_keeps_late_nontext_events_as_scoped_metadata(tmp_path, choice):
    import time
    from packages.core.group_history import GroupContext
    from packages.core.media import extract_media
    from test_image_context_chat import ImageMedia, image_for

    review_payloads, drafts = [], []
    def review(messages, **kwargs):
        if messages[0]["content"] == REVIEW:
            review_payloads.append(json.loads(messages[1]["content"]))
            return "RETRY"
        return "REPLY"

    router, db, _ = _make_router(tmp_path, gpt_complete=review)
    router.chat.backends.set_group(101, "gpt")
    router.autoreply.set_enabled(101, True)
    router.settings.group_context_enabled = True
    router.group_history.configured = True
    router.group_history.fetch.return_value = GroupContext("800:group:101", as_of=time.time() - 10)
    router.chat.media = media = ImageMedia()
    sample = {"file": "76", "url": "https://example.org/history?credential=FAKE_QQ_HANDLE"}
    if choice == "flash":
        sample["type"] = "flash"
    refs = extract_media([{"type": "image", "data": sample}], include_market=True)
    update = Request(800, 207, "group", 101, "", addressed=False, message_id=25,
                     reply_message_id=21, attachments=refs)
    if choice == "card":
        update.attachments = ()
        update.has_quoted_share_card = True
        update.forward_ids = ("not-a-model-id",)

    async def generate(messages, **kwargs):
        drafts.append(json.dumps(messages, ensure_ascii=False))
        assert "FAKE_QQ_HANDLE" not in drafts[-1] and "not-a-model-id" not in drafts[-1]
        if len(drafts) == 1:
            await router.observe_group(update)
            if choice == "blocked":
                router.blacklist.add(207, 101)
            return {"role": "assistant", "content": "第一稿"}
        if len(drafts) == 2:
            assert not media.calls and "data:image" not in drafts[-1] and "U1" in drafts[-1]
            if choice in ("blocked", "flash", "card"):
                assert "P1 U1" not in drafts[-1]
            else:
                assert "P1 U1 第1张" in drafts[-1]
                assert any(t["function"]["name"] == "view_images" for t in kwargs["tools"])
            if choice == "view":
                return {"tool_calls": [{"id": "see", "type": "function", "function": {
                    "name": "view_images", "arguments": json.dumps(dict(image_ids=["P1"]))}}]}
        if len(drafts) == 3:
            assert choice == "view" and image_for(76)["image_url"]["url"] in drafts[-1]
        return {"role": "assistant", "content": "第二稿"}

    router.chat.gpt_llm.complete_message.side_effect = generate
    req = Request(800, 202, "group", 101, "在聊这件事", addressed=False, message_id=21)
    result = await router.handle(req)
    if choice == "blocked":
        assert not media.calls and result is None
        return
    assert len(review_payloads) == 1 and "FAKE_QQ_HANDLE" not in str(review_payloads)
    row = review_payloads[0]["updates"][0]
    assert row["id"] == "U1" and row["from"] == "成员2" and row["reply_to"] == "trigger"
    assert row["attachments"] == (["forward"] if choice == "card" else ["image"])
    assert len(media.calls) == int(choice == "view") and result == "第二稿"
