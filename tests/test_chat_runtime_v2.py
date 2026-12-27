"""Only synthetic messages and local transports are used."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import test_hybrid

from apps.qqbot.response_tasks import ReplyTasks
from apps.qqbot.router import Request
from apps.qqbot.transport import send_reply
from packages.core import chat_runtime, llama_tasks
from packages.core.chat import ConversationScope
from packages.core.chat_delivery import DeliveryLog
from packages.core.hybrid import LocalCall

hybrid_env = test_hybrid.env


def sse(*, thinking=False, finish="stop"):
    events = [
        {"choices": [{"delta": {"reasoning_content": "never stored" if thinking else ""}}]},
        {"choices": [{"delta": {"content": "OK"}, "finish_reason": finish}]},
        {"choices": [], "usage": {"prompt_tokens": 87, "completion_tokens": 64}},
    ]
    return httpx.Response(
        200,
        headers={"Content-Type": "text/event-stream"},
        text="".join("data: " + json.dumps(e) + "\r\n\r\n" for e in events) + "data: [DONE]\n",
    )


async def test_probe_stream_and_task_isolation(hybrid_env):
    e = hybrid_env
    e.responses.extend([sse(thinking=True), sse(), sse(), *[sse(finish="length") for _ in range(3)]])
    await e.aux.detect_llama()
    assert e.aux.llama_mode == "template"
    assert await e.run() == "OK"
    wire = json.loads(e.requests[-1].content)
    assert wire["max_tokens"] == 64 and wire["chat_template_kwargs"] == {"enable_thinking": False}
    for _ in range(3):
        assert await e.run() == "cloud"
    events = chat_runtime.counts(e.db, 800, 101, 0)
    assert events[0]["first_ms"] is not None
    assert events[-1]["outcome"] == "truncated" and events[-1]["output"] == 64
    assert e.aux._bypass("judge") == "paused"
    assert not e.aux._bypass("sticker")
    assert "never stored" not in str(events)


async def test_sse_size_bound():
    with pytest.raises(ValueError, match="too large"):
        await llama_tasks.stream_result(httpx.Response(200, content=b"a" * 524289), {})


def test_input_safety_margin_and_pruning():
    call = LocalCall("prompt", {"page_text": "这段内容很长。\n" * 5000}, 16, str)
    llama_tasks.fit(call, "url", chat_runtime.DEFAULTS)
    assert call.payload["truncated"] and call.max_tokens == 800
    assert len(call.messages()[1]["content"].encode()) < 16384 - 800 - 768


@pytest.mark.parametrize("group", [True, False])
async def test_progress_is_not_delivery_or_history(hybrid_env, group):
    db = hybrid_env.db
    log = DeliveryLog(db)
    sender = AsyncMock(return_value={"message_id": 992})
    tasks = ReplyTasks(
        SimpleNamespace(db=db, chat=SimpleNamespace(deliveries=log), _permitted=lambda req: True)
    )
    req = Request(
        800, 900, "group" if group else "private", 101 if group else 900, "question", message_id=123
    )
    scope = ConversationScope(800, req.kind, req.target_id)
    await asyncio.gather(*(tasks.progress(req, scope, sender, 0) for _ in range(2)))
    sender.assert_awaited_once()
    assert not log.seen(scope, req)
    assert sender.await_args.kwargs["reply_message"] == group
    req.addressed = False
    req.message_id = 124
    db.set_state("chat_controls", "800", {"progress": False})
    await tasks.progress(req, scope, sender, 0)
    sender.assert_awaited_once()


async def test_delayed_decoration_does_not_block_or_overtake(hybrid_env):
    tasks = ReplyTasks(None)
    tasks.live = True
    log = DeliveryLog(hybrid_env.db)
    scope = ConversationScope(800, "group", 101)
    send = AsyncMock(return_value={"message_id": 982})
    req = Request(800, 201, "group", 101, "message", message_id=502)
    blocked = asyncio.Event()
    choice = object()

    async def wait(*_):
        await blocked.wait()
        return choice

    after = SimpleNamespace(choose=wait, finish=Mock())
    async with asyncio.timeout(1):
        report = await send_reply(
            log, scope, req, "回复", send, lambda: True, after_text=after, schedule=tasks.scheduler(scope)
        )
    assert report.state == "sent" and log.seen(scope, req)
    await asyncio.sleep(0)
    tasks.advance(scope.key)
    blocked.set()
    await report.decoration
    after.finish.assert_called_once_with(choice, "skipped")
    send.assert_awaited_once()
    assert not tasks.jobs
