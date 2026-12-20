import asyncio
from unittest.mock import AsyncMock
import pytest
from packages.core.reasoning_policy import policy, save
from packages.core.profile_memory import ProfileError
from packages.core.chat import ConversationScope
from packages.core.search_evidence import turn_deadline
from apps.qqbot.router import Request
from test_gpt_chat_backend import _setup_router, _completed_sse, _make_gpt_client


async def test_direct_and_proactive_have_separate_effort_without_output_cap(tmp_path):
    e = _setup_router(tmp_path, gpt_sse=[_completed_sse("你好。"), _completed_sse("知道啦。")])
    save(e.settings, e.router.db, {"direct": "max", "automatic": "high", "seconds": 300})
    scope = ConversationScope(800, "group", 101)
    await e.router.chat.reply(scope, 202, "乙", "解释这个问题", backend="gpt")
    await e.router.chat.reply(scope, 202, "乙", "你好呀", backend="gpt", auto_reply=True)
    assert [r["reasoning"]["effort"] for r in e.gpt_requests] == ["max", "high"]
    assert all(
        not any(k in r for k in ("max_tokens", "max_output_tokens", "max_completion_tokens"))
        for r in e.gpt_requests
    )
    req = Request(800, 202, "group", 101, "#gpt 请详细分析")
    assert e.router._turn_timeout(req) == 300
    assert e.router._turn_timeout(req, automatic=True) != 300


async def test_network_read_budget_is_bound_by_turn_deadline(tmp_path):
    captured = []

    def handler(req):
        captured.append(req.extensions["timeout"])
        return _completed_sse("done")

    client, _ = _make_gpt_client(tmp_path, handler)
    with turn_deadline(250):
        await client.complete_message(
            [{"role": "user", "content": "hello"}], reasoning_effort="max", timeout_seconds=300
        )
    assert 240 < captured[0]["read"] <= 250
    assert captured[0]["connect"] == 8


async def test_queue_wait_does_not_grant_a_new_gpt_deadline(tmp_path, monkeypatch):
    e = _setup_router(tmp_path, gpt_sse=[])
    e.router.chat.backends.set_group(101, "gpt")
    req = Request(800, 202, "group", 101, "请认真回答", addressed=True)
    lock = e.router.request_locks.setdefault("800:group:101", asyncio.Lock())
    await lock.acquire()
    monkeypatch.setattr(e.router, "_turn_timeout", lambda req: 0.15)

    async def slow(*args, **kwargs):
        await asyncio.sleep(0.1)
        return "不应完成"

    e.router._handle_authorized = AsyncMock(side_effect=slow)
    task = asyncio.create_task(e.router.handle(req))
    await asyncio.sleep(0.1)
    lock.release()
    result = await task
    assert "时限" in result
    assert e.router.chat.deliveries is not None


def test_policy_validation_and_persistence(tmp_path):
    e = _setup_router(tmp_path, gpt_sse=[])
    v = {"direct": "max", "automatic": "high", "seconds": 300}
    save(e.settings, e.router.db, v)
    assert policy(e.settings, e.router.db) == v
    for invalid in ({**v, "seconds": 0}, {**v, "direct": "ultra"}, {**v, "seconds": True}):
        with pytest.raises(ProfileError):
            save(e.settings, e.router.db, invalid)
