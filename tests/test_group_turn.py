"""Run both reply backends through the router with a real local memory database."""

import json
from unittest.mock import AsyncMock

import pytest
from test_autoreply import _make_router

from apps.qqbot.router import Request


@pytest.mark.parametrize("backend", ["gpt", "deepseek"])
@pytest.mark.parametrize("direct", [True, False])
async def test_recall_after_judgment_only(tmp_path, backend, direct):
    calls = []

    def complete(messages, **kwargs):
        calls.append(json.dumps(messages, ensure_ascii=False))
        return "REPLY" if not direct and len(calls) == 1 else "知道啦"

    router, db, llm = _make_router(tmp_path, llm_complete=complete, gpt_complete=complete)
    llm.complete_message.side_effect = lambda messages, **kw: {
        "role": "assistant",
        "content": complete(messages, **kw),
    }
    router.chat.backends.set_group(101, backend)
    router.autoreply.set_enabled(101, True)
    memory = router.chat.group_memory
    memory.upsert_memories(101, [{"topic": "烧烤约定", "summary": "周六江边集合"}])
    memory.upsert_memories(102, [{"topic": "烧烤约定", "summary": "隔壁私有计划"}])
    req = Request(
        800, 202, "group", 101, "烧烤约定是怎么安排的", addressed=direct, nickname="Bob", message_id=21
    )
    send = AsyncMock(return_value={"message_id": 7001})
    result = await router.handle(req, send=send)
    assert result.state == "sent"
    if not direct:
        assert "周六江边集合" not in calls[0]
    assert "周六江边集合" in calls[-1] and "隔壁私有计划" not in "".join(calls)
    assert memory.list_items(101)["items"][0]["access_count"] == 1
    db.set_state("chat_controls", "800:group:101", {"recall": False})
    assert not router.turns.valid(req)
    req.message_id = 22
    req.addressed = True
    await router.handle(req, send=send)
    assert "周六江边集合" not in calls[-1]


async def test_invalidation_during_generation_is_respected(tmp_path):
    def complete(messages, **kwargs):
        item = router.chat.group_memory.list_items(101)["items"][0]
        router.chat.group_memory.manage_item(101, item["id"], "invalidate")
        return "旧内容"

    router, _, _ = _make_router(tmp_path, gpt_complete=complete)
    router.chat.backends.set_group(101, "gpt")
    router.chat.group_memory.upsert_memories(101, [{"topic": "烧烤约定", "summary": "周六江边集合"}])
    req = Request(800, 202, "group", 101, "烧烤约定呢", nickname="Bob", message_id=21)
    send = AsyncMock()
    await router.handle(req, send=send)
    assert req.turn.hits
    send.assert_not_awaited()
