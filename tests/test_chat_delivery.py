"""Wire acknowledgements, including lost replies, never use the configured QQ gateway."""
import asyncio
import json
import time
from unittest.mock import AsyncMock

import pytest

from apps.qqbot.router import Request, Router
from packages.core.chat import ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.napcat import SendRejected
from packages.core.outbound_media import MediaReply, TEXT_PART_SIZE, outbound_plan


class Writer:
    def __init__(self):
        self.calls = []
        self.answer = "只在确认之后记住这条回答"

    async def complete(self, messages, **kwargs):
        self.calls.append(messages)
        return self.answer


@pytest.fixture
def router(tmp_path):
    s = Settings(_env_file=None, bot_qq=8, owner_qq=9, allowed_groups="10,11", data_dir=tmp_path,
                 websearch_enabled=False, chatgpt_web_enabled=False, refine_enabled=False,
                 group_context_enabled=False, chat_keep_turns=1)
    return Router(s, Database(s.database_path), Writer())


GROUP = ConversationScope(8, "group", 10)


def incoming(number=1, *, group=True, member=9):
    return Request(8, member, "group" if group else "private", 10 if group else 9,
                   "你今天过得怎么样", nickname="临时昵称", message_id=number)


def delivery(r, incoming_id=1):
    with r.db.transaction() as conn:
        return dict(conn.execute("SELECT * FROM chat_deliveries WHERE incoming=?", (str(incoming_id),)).fetchone())


def history(r):
    with r.db.transaction() as conn:
        row = conn.execute("SELECT messages FROM conversations").fetchone()
        return json.loads(row[0]) if row else []


@pytest.mark.parametrize("group", [True, False])
@pytest.mark.parametrize(("result", "state"), [
    (None, "uncertain"), ({"message_id": 0}, "uncertain"), ({"message_id": True}, "uncertain"),
    ({"message_id": "junk"}, "uncertain"), (TimeoutError(), "uncertain"), (SendRejected(), "failed"),
    ({"message_id": -72}, "sent"),
])
async def test_no_ghost_history_and_no_automatic_retry_even_after_restart(router, group, result, state):
    async def transport(message, **options):
        assert options == {"at_sender": group, "reply_message": group}
        assert not history(router)
        assert delivery(router)["state"] == "generated"
        if isinstance(result, Exception):
            raise result
        return result

    send = AsyncMock(side_effect=transport)
    req = incoming(group=group)
    report = await router.handle(req, send=send)
    assert report.state == state == delivery(router)["state"]
    assert router.llm.answer not in str(delivery(router)) and req.text not in str(delivery(router))
    assert bool(history(router)) == (state == "sent")
    if state == "sent":
        assert history(router)[-1]["message_id"] == "-72"
    restarted = Router(router.settings, router.db, router.llm)
    restarted.chat.deliveries.recover()
    assert await restarted.handle(req, send=send) is None
    send.assert_awaited_once()
    assert len(router.llm.calls) == 1


@pytest.mark.parametrize("position", ["before", "after"])
@pytest.mark.parametrize("fail_body", [False, True])
async def test_optional_media_is_independent_of_body(router, position, fail_body):
    router._decorate_chat = lambda req, answer: MediaReply(router.llm.answer, b"image", True, position=position)

    async def transport(message, **options):
        is_body = bool(message.extract_plain_text())
        assert options["reply_message"] == is_body
        if is_body == fail_body:
            raise SendRejected()
        return {"message_id": 82 if is_body else 83}

    report = await router.handle(incoming(), send=transport)
    skipped = fail_body and position == "after"
    assert report.parts_sent == (0 if skipped else 1)
    assert report.state == ("failed" if fail_body else "sent")
    assert report.optional_state == ("skipped" if skipped else "sent" if fail_body else "failed")
    assert bool(history(router)) != fail_body
    assert json.loads(delivery(router)["receipts"]) == ([] if fail_body else ["82"])


async def test_send_is_serialized_and_compaction_only_runs_after_confirmation(router):
    started, release = asyncio.Event(), asyncio.Event()

    async def transport(message, **options):
        started.set()
        await release.wait()
        return {"message_id": 72}

    first = asyncio.create_task(router.handle(incoming(), send=transport))
    await started.wait()
    failed = asyncio.create_task(router.handle(incoming(2), send=AsyncMock(return_value=None)))
    await asyncio.sleep(0)
    assert len(router.llm.calls) == 1 and not history(router)
    release.set()
    await asyncio.gather(first, failed)
    assert len(router.llm.calls) == 2
    assert history(router)[0]["message_id"] == "1"
    assert "只在确认之后" in str(router.llm.calls[1])


async def test_revoked_access_and_partial_send_only_remember_acknowledged_prefix(router):
    router.llm.answer = "前" * TEXT_PART_SIZE + "绝对不可见的尾巴"

    async def transport(*args, **kwargs):
        router.blacklist.add(9, 10)
        return {"message_id": 100}

    report = await router.handle(incoming(), send=transport)
    assert report.state == "failed" and report.error == "AccessRevoked"
    assert history(router)[-1]["content"] == "前" * TEXT_PART_SIZE
    assert history(router)[-1]["incomplete"] is True
    assert delivery(router)["body_total"] == 2


async def test_permission_change_before_send_prevents_conversation_write(router):
    async def revoke(*args, **kwargs):
        router.blacklist.add(7, 10)
        return "不会送达的回答"

    router.llm.complete = revoke
    send = AsyncMock()
    report = await router.handle(incoming(member=7), send=send)
    assert report.state == "failed" and not history(router)
    send.assert_not_awaited()


def test_restart_cannot_broadcast_an_interrupted_attempt(router):
    log = router.chat.deliveries
    log.begin(GROUP, incoming(), outbound_plan("未知正文"))
    log.recover()
    assert delivery(router)["state"] == "uncertain"
    assert log.seen(GROUP, incoming()) and not log.seen(GROUP, incoming(member=7))
    assert not log.seen(ConversationScope(8, "group", 11), incoming())


async def test_reconcile_only_exact_same_scope_same_bot_parent_and_body(router):
    await router.handle(incoming(), send=AsyncMock(return_value=None))
    now = time.time()

    def row(mid, uid, body, parent=None):
        segments = [{"type": "text", "data": {"text": body}}]
        if parent:
            segments.insert(0, {"type": "reply", "data": {"id": str(parent)}})
        return {"self_id": 8, "message_id": mid, "message_type": "group", "group_id": 10,
                "time": now, "user_id": uid, "sender": {"user_id": uid}, "message": segments}

    def check(*answers):
        router.group_history._parse(GROUP, [row(1, 9, "原问题"), *answers], None, now + 5)
        return delivery(router)

    echo = row(63, 8, router.llm.answer, 1)
    assert check(row(61, 8, router.llm.answer, 99), row(62, 7, router.llm.answer, 1),
                 row(63, 8, "另外一段话", 1), {**echo, "group_id": 11})["state"] == "uncertain"
    assert check(echo, {**echo, "message_id": 64})["state"] == "uncertain"
    confirmed = check(echo)
    assert confirmed["state"] == "sent" and confirmed["verified"] == 1
    assert confirmed["fingerprint"] is None and json.loads(confirmed["receipts"]) == ["63"]
    assert not history(router)


async def test_reset_drops_delivery_metadata_and_pending_fingerprints(router):
    await router.handle(incoming(member=7), send=AsyncMock(return_value=None))
    await router.handle(incoming(2, member=9), send=AsyncMock(return_value=None))
    await router.chat.clear_member(GROUP, 7)
    assert not router.chat.deliveries.seen(GROUP, incoming(member=7))
    assert router.chat.deliveries.seen(GROUP, incoming(2))
    await router.chat.clear(GROUP)
    assert not router.chat.deliveries.seen(GROUP, incoming(2))


async def test_uncertain_notice_is_local_and_expires_on_next_success(router):
    await router.handle(incoming(), send=AsyncMock(return_value={}))
    log = router.chat.deliveries
    assert "不能确认" in log.last_problem(GROUP, 9)
    assert not log.last_problem(GROUP, 7)
    assert not log.last_problem(ConversationScope(8, "group", 11), 9)
    req = incoming(2)
    req.text = "上一条发出去了吗"
    await router.handle(req, send=AsyncMock(return_value={"message_id": 3}))
    assert "不能确认" in str(router.llm.calls[-1])
    assert router.llm.answer not in str(router.llm.calls[-1])
    assert not log.last_problem(GROUP, 9)
