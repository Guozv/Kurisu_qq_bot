"""A transport outage can recover a receipt. A rejected quote must stay rejected."""

import time

import httpx
import pytest

from packages.core.media import MediaRef
from test_group_images import GROUP, ask, context, get, images, setup, url
from test_gpt_chat_backend import _completed_sse
from test_message_images import FakeNapCat, quoted, resolver


@pytest.mark.parametrize("case", ["outage", "other_group", "wrong_id", "private_result"])
async def test_receipt_fallback_only_for_unavailable_message(tmp_path, case):
    e = setup(tmp_path, replies=[_completed_sse("回答"), get("P1"), _completed_sse("继续回答")])
    draft = await e.router._chat_turn(
        ask("", 7, attachments=(MediaRef("image", "7"),)), text="", defer_commit=True
    )
    draft.assistant.update(message_ids=[8, 9], message_id=8)
    await e.router.chat._save(draft)
    e.router.group_history.fetch.return_value = context()
    item = quoted(
        message_id=9,
        group_id=101,
        sender={"user_id": 800},
        user_id=800,
        message=[{"type": "text", "data": {"text": "教务查询 · 成绩"}}],
    )
    if case == "outage":
        item = httpx.ConnectError("offline")
    elif case == "other_group":
        item["group_id"] = 102
    elif case == "wrong_id":
        item["message_id"] = 100
    e.router.message_images = resolver(FakeNapCat({"get_msg": item}))
    await e.router.handle(ask("这是谁？", 10, reply_message_id=9))
    if case == "outage":
        assert [images(p) for p in e.gpt_requests] == [[url(7)], [], [url(7)]]
    else:
        assert len(e.gpt_requests) == 1


@pytest.mark.parametrize("case", ["blocked", "forgotten", "undated", "after_reset"])
async def test_verified_author_original_time_before_download(tmp_path, case):
    e = setup(tmp_path)
    item = quoted(
        message_id=9,
        group_id=101,
        sender={"user_id": 202},
        user_id=202,
        message=[{"type": "image", "data": {"file": "7"}}],
    )
    if case == "blocked":
        e.router.blacklist.add(202, 101)
    else:
        e.db.set_state("group_member_reset", f"{GROUP.key}:202", {"at": time.time() - 10})
    if case != "undated":
        item["time"] = int(time.time() - (1 if case == "after_reset" else 20)) * 1000
    e.router.message_images = resolver(FakeNapCat({"get_msg": item}))
    await e.router.handle(ask("看看这张图", 10, reply_message_id=9))
    if case == "after_reset":
        assert images(e.gpt_requests[0]) == [url(7)]
    else:
        assert not e.router.chat.media.calls and not e.gpt_requests
