"""A speculative judge never owns a group's execution or delivery lock."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from apps.qqbot.router import Request
from packages.core.chat import ConversationScope
from packages.core.media import MediaRef, PreparedMedia
from test_autoreply import FakeClock, _make_router
from test_image_context_chat import image_for

GROUP = ConversationScope(800, "group", 101)


def message(mid, *, direct=False, **options):
    return Request(
        800,
        201,
        "group",
        101,
        "换个话题，明天吃啥？" if direct else "周末的比赛门票怎么买？",
        addressed=direct,
        message_id=mid,
        **options,
    )


@pytest.fixture
def app(tmp_path):
    router, _, _ = _make_router(tmp_path)
    router.autoreply.clock = FakeClock()
    router.autoreply.set_enabled(101, True)
    return router


@pytest.mark.parametrize("phase", ["fetch", "media", "judge", "quoted_media"])
async def test_direct_precedes_one_slow_check_even_if_cancellation_ignored(app, monkeypatch, phase):
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def block(*args, **kwargs):
        calls.append(phase)
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()  # Simulate a cancellation-resistant provider.
        if phase in {"media", "quoted_media"}:
            return PreparedMedia(images=(image_for(1),)), "", ()
        return phase == "judge"

    app.group_history.configured = phase == "fetch"
    app.group_history.fetch = block
    app._prepare_auto_reply_media = block
    judge = AsyncMock(side_effect=block if phase == "judge" else None, return_value=True)
    monkeypatch.setattr("apps.qqbot.router.should_auto_reply", judge)
    app._chat_turn = AsyncMock(return_value="明确请求已处理")
    options = {"attachments": (MediaRef("image", "1"),)} if phase == "media" else {}
    if phase == "quoted_media":
        options = {"reply_message_id": 97}
    old = message(1, **options)
    pending = asyncio.create_task(app.handle(old))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert not app.request_locks[GROUP.key].locked()
        app.autoreply.clock.advance(90)
        assert await app.handle(message(2, **options)) is None
        assert calls == [phase]
        direct = message(3, direct=True)
        assert await asyncio.wait_for(app.handle(direct), 2) == "明确请求已处理"
        assert app.turns.watching[GROUP.key] is direct.turn
        assert await app.handle(message(4, **options)) is None
    finally:
        release.set()
        result = await pending
    assert result is None
    assert not app._auto_checks and app._chat_turn.await_count == 1
    assert app.autoreply.can_check(101)
    assert judge.await_count == int(phase in {"judge", "quoted_media"})


@pytest.mark.parametrize("phase", ["generate", "send"])
async def test_direct_waits_for_an_answer_already_generating_or_sending(app, monkeypatch, phase):
    entered, release = asyncio.Event(), asyncio.Event()
    events = []

    async def hold():
        entered.set()
        await release.wait()

    async def generate(req, **kwargs):
        events.append(("generate", req.message_id))
        if req.message_id == 1 and phase == "generate":
            await hold()
        return str(req.message_id)

    async def send(message, **kwargs):
        mid = int(message.extract_plain_text())
        events.append(("send", mid))
        if mid == 1 and phase == "send":
            await hold()
        return {"message_id": 7000 + mid}

    app._chat_turn = generate
    monkeypatch.setattr("apps.qqbot.router.should_auto_reply", AsyncMock(return_value=True))
    auto = asyncio.create_task(app.handle(message(1), send=send))
    await asyncio.wait_for(entered.wait(), 2)
    direct = asyncio.create_task(app.handle(message(2, direct=True), send=send))
    await asyncio.sleep(0)
    try:
        assert app.request_locks[GROUP.key].locked() and not app._auto_checks
        assert ("generate", 2) not in events
    finally:
        release.set()
    reports = await asyncio.wait_for(asyncio.gather(auto, direct), 3)
    assert [report.state for report in reports] == ["sent", "sent"]
    assert events == [("generate", 1), ("send", 1), ("generate", 2), ("send", 2)]
    assert not app.autoreply.can_check(101)


@pytest.mark.parametrize("revoke", ["blacklist", "reset", "cooldown", "disabled", "cancel", "irrelevant"])
async def test_check_revalidates_permissions_and_preserves_caller_cancellation(app, monkeypatch, revoke):
    entered, release = asyncio.Event(), asyncio.Event()

    async def judge(*args, **kwargs):
        entered.set()
        await release.wait()
        return True

    app._chat_turn = AsyncMock(return_value="接话")
    monkeypatch.setattr("apps.qqbot.router.should_auto_reply", judge)
    pending = asyncio.create_task(app.handle(message(1)))
    await asyncio.wait_for(entered.wait(), 2)
    if revoke == "blacklist":
        app.blacklist.add(201)
    elif revoke == "reset":
        await app.chat.clear_member(GROUP, 201)
    elif revoke == "cooldown":
        app.autoreply.mark_replied(101)
    elif revoke == "disabled":
        app.autoreply.set_enabled(101, False)
    elif revoke == "cancel":
        pending.cancel()
    else:
        app.blacklist.add(202)
        assert await app.handle(Request(800, 202, "group", 101, "请回答", message_id=4)) is None
        assert await app.handle(Request(800, 201, "group", 101, "#search 已下线", message_id=5)) is None
        assert await app.handle(Request(800, 201, "group", 102, "另一个群", message_id=6)) == "接话"
        app._chat_turn.reset_mock()
    release.set()
    if revoke == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await pending
    else:
        assert await pending == ("接话" if revoke == "irrelevant" else None)
    assert app._chat_turn.await_count == int(revoke == "irrelevant")
    assert not app._auto_checks and not app.request_locks[GROUP.key].locked()


async def test_handler_cancellation_survives_a_judge_that_swallows_cancel(app, monkeypatch):
    entered = asyncio.Event()

    async def judge(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            return True

    app._chat_turn = AsyncMock(return_value="不应回复")
    monkeypatch.setattr("apps.qqbot.router.should_auto_reply", judge)
    pending = asyncio.create_task(app.handle(message(1)))
    await asyncio.wait_for(entered.wait(), 2)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    app._chat_turn.assert_not_awaited()
    assert not app._auto_checks and not app.request_locks[GROUP.key].locked()
