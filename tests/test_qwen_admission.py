"""Admission, credential masks, and attempt accounting. No live requests."""

import asyncio
import json
from contextlib import closing

import httpx
import pytest
from test_hybrid import KEY, env as env, reply

from packages.core import chat_runtime, qwen_http, qwen_text
from packages.core.hybrid import LocalCall, Revoked
from packages.core.qwen_slots import WAIT_LIMIT


def recorded(e):
    return [(r["kind"], r["outcome"]) for r in chat_runtime.counts(e.db, 800, 101, 0)]


def payload(request):
    return json.loads(json.loads(request.content)["messages"][1]["content"])


async def hold_relay(e):
    started, finish = asyncio.Event(), asyncio.Event()

    async def blocked():
        started.set()
        await finish.wait()
        return reply("OK")

    e.responses.append(blocked)
    call = LocalCall("background", {"id": 1}, 10, str)
    worker = asyncio.create_task(e.aux._request("relay", call, call.messages()))
    await asyncio.wait_for(started.wait(), 1)
    return finish, worker


async def test_no_preemption_foreground_priority_and_fifo(env):
    e = env
    finish, worker = await hold_relay(e)
    tasks = [
        asyncio.create_task(e.run(task=t, content=c))
        for t, c in [
            ("url", "page"),
            ("sticker", "sticker"),
            ("judge", "first"),
            ("judge", "second"),
        ]
    ]
    await asyncio.sleep(0)
    assert e.aux.snapshot()["waiting"] == {"judge": 2, "sticker": 1, "url": 1}
    assert e.aux.snapshot()["active_tasks"] == ["relay"]
    assert await e.aux.probe() == "busy"
    assert not worker.done() and len(e.requests) == 1
    assert e.aux.background_limit(5) == 1
    finish.set()
    assert (await worker)[:2] == ("OK", "")
    assert await asyncio.gather(*tasks) == ["OK"] * 4
    assert [payload(r)["latest"] for r in e.requests[1:]] == ["first", "second", "sticker", "page"]
    assert recorded(e).count(("qwen_wait_judge", "acquired")) == 2
    assert not e.aux.active and not e.aux.slots.waiters
    e.cloud.assert_not_awaited()
    e.now[0] += 21
    assert e.aux.background_limit(5) == 5


@pytest.mark.parametrize("method", ["policy", "cancel", "stale", "shutdown"])
async def test_cancelled_or_stale_waiter_does_not_dispatch(env, method):
    e = env
    finish, worker = await hold_relay(e)
    current = [True]
    task = asyncio.create_task(e.run(task="sticker", allowed=lambda: current[0]))
    await asyncio.sleep(0)
    assert e.aux.slots.waiting == {"sticker": 1}
    if method == "policy":
        e.st.update(101, {"redact_text": True})
    elif method == "cancel":
        task.cancel()
    elif method == "stale":
        current[0] = False
    else:
        e.aux.slots.close()
    finish.set()
    with pytest.raises(Revoked if method in {"policy", "stale"} else asyncio.CancelledError):
        await task
    assert (await worker)[0] == "OK"
    assert len(e.requests) == 1
    e.cloud.assert_not_awaited()
    assert not e.aux.active and not e.aux.slots.waiters
    assert await e.run() == "OK"


async def test_waiting_expiry_skips_sticker_and_falls_back_for_url(env, monkeypatch):
    e = env
    finish, worker = await hold_relay(e)
    for task in ("sticker", "url"):
        monkeypatch.setitem(WAIT_LIMIT, task, 0.02)
    assert await asyncio.gather(e.run(task="sticker"), e.run(task="url")) == [None, "cloud"]
    assert ("qwen_skip_sticker", "timeout") in recorded(e)
    assert ("qwen_sticker", "queue_timeout") in recorded(e)
    assert ("fallback_url", "success") in recorded(e)
    assert e.aux.active == 1 and not e.aux.slots.waiters and len(e.requests) == 1
    e.aux.flush()
    assert e.st.view()["total"]["attempts"] == 0
    e.cloud.assert_awaited_once()
    finish.set()
    await worker


async def test_observed_latency_with_short_budget_avoids_expired_request(env):
    e = env
    e.aux.slots.durations["judge"].extend([1, 2, 3, 4, 7])
    e.db.set_state("chat_controls", "800:group:101", {"judge_seconds": 6})
    finish, worker = await hold_relay(e)
    assert await asyncio.wait_for(e.run(), 0.5) == "cloud"
    assert ("qwen_judge", "queue_timeout") in recorded(e)
    finish.set()
    await worker


async def test_read_timeout_is_not_replayed_or_sent_to_another_sticker_selector(env):
    e = env
    e.responses.extend([httpx.ReadTimeout("unknown"), httpx.ReadTimeout("unknown")])
    assert await e.run(task="sticker") is None
    e.cloud.assert_not_awaited()
    assert await e.run() == "cloud"
    e.cloud.assert_awaited_once()
    assert ("qwen_skip_sticker", "timeout") in recorded(e)
    assert len(e.requests) == 2
    assert not any("retry" in kind for kind, _ in recorded(e))


async def test_explicitly_rejected_grammar_retries_once_without_it(env):
    e = env
    e.aux.capabilities["judge"] = True
    e.aux.identity = (e.aux.local.url, e.aux.local.model)
    e.responses.extend(
        [
            httpx.Response(400, json={"error": {"code": "unsupported_parameter", "param": "grammar"}}),
            reply("OK"),
        ]
    )
    assert await e.run() == "OK"
    assert "grammar" in json.loads(e.requests[0].content)
    assert "grammar" not in json.loads(e.requests[1].content)
    assert recorded(e) == [("qwen_retry_judge", "bad_request"), ("qwen_judge", "success")]
    e.aux.flush()
    total = e.st.view()["total"]
    assert (total["attempts"], total["success"], total["failed"]) == (2, 1, 1)
    assert total["tasks"]["judge"] == {"total": 1, "success": 1}
    assert (total["input"], total["output"]) == (42, 2)


async def test_generic_400_keeps_capabilities_and_never_retries(env):
    e = env
    e.aux.capabilities["judge"] = True
    e.aux.identity = (e.aux.local.url, e.aux.local.model)
    e.responses.append(httpx.Response(400, json={"error": {"message": "invalid request " + KEY}}))
    assert await e.run() == "cloud"
    assert e.aux.capabilities["judge"] and len(e.requests) == 1
    assert ("qwen_judge", "bad_request") in recorded(e)
    assert KEY not in repr(e.aux.snapshot())


@pytest.mark.parametrize("code,reason", [(400, "context_limit"), (413, "request_too_large")])
async def test_context_rejection_reduces_only_text_inside_real_window(env, code, reason):
    e = env
    e.db.set_state("chat_controls", "800", {"context": 32768, "url_input": 16000})
    e.responses.extend(
        [httpx.Response(code, json={"error": {"code": "context_length_exceeded"}}), reply("OK")]
    )
    assert (
        await e.aux.run(
            101,
            "url",
            e.cloud,
            lambda p: LocalCall("short", {"page_text": p.text("文" * 8000, 8000)}, 800, str),
            lambda: True,
        )
        == "OK"
    )
    first, second = map(payload, e.requests)
    assert 100 < len(first["page_text"].encode()) <= 8192 - 768 - 800
    assert second["page_text"] == first["page_text"][: len(first["page_text"]) // 2]
    assert second["truncated"] and ("qwen_retry_url", reason) in recorded(e)
    e.cloud.assert_not_awaited()


@pytest.mark.parametrize("code", [429, 503])
async def test_bounded_retry_and_server_cooldown(env, code):
    e = env
    e.responses.append(httpx.Response(code, headers={"Retry-After": "0"}))
    assert await e.run() == "OK"
    assert len(e.requests) == 2
    e.responses.append(httpx.Response(code, headers={"Retry-After": "120"}))
    assert await e.run() == "cloud"
    assert e.aux.circuits["judge"][1] == e.now[0] + 120
    e.now[0] += 60
    assert await e.run() == "cloud"
    assert len(e.requests) == 3
    assert qwen_http.retry_after("invalid") is None


@pytest.mark.parametrize(
    "secret",
    [
        "验证码：12 34 56",
        "短信码是12-34-56",
        "123456 is your verification code",
        "OTP: 123456",
        "Authorization: Bearer fake123456",
        "密码是fake123456",
        '"token":"fake123456"',
        "https://example.org/path?token=fake123456",
        "ｐａｓｓｗｏｒｄ＝fake123456",
        "sk-12345678",
        "Cookie: sid=123456; session=fake123456",
        KEY,
    ],
)
async def test_active_group_masks_only_credential_values_and_keeps_original_prose(env, secret):
    e = env
    body = "普通成员 QQ 12390001 手机 13800000000 one@example.org 讨论 token 用量 task-123abc。"
    assert await e.run(content=f"{body}\n{secret}\n后面的讨论") == "OK"
    text = payload(e.requests[0])["latest"]
    assert body in text and "后面的讨论" in text
    assert secret not in text and "123456" not in text and "34 56" not in text and "34-56" not in text
    assert qwen_text.has_credential(secret, e.s)
    assert not qwen_text.has_credential(text, e.s)
    assert not qwen_text.has_credential(qwen_text.HIDDEN, e.s)
    e.aux.flush()
    with closing(e.db.connect()) as c:
        for table in ("state", "chat_events"):
            assert "one@example.org" not in str([tuple(r) for r in c.execute(f"SELECT * FROM {table}")])


async def test_group_and_background_policy_remain_independent(env):
    e = env
    e.st.update(102, {"mode": "hybrid", "redact_text": True})
    e.st.update(101, {"memory": True})
    for gid, task in [(101, "judge"), (102, "judge"), (101, "memory")]:
        e.now[0] += 10
        assert await e.run(gid, task, content="请联系 someone@example.org 咨询") == "OK"
    assert ["someone@example.org" in payload(r)["latest"] for r in e.requests] == [True, False, False]
    assert await e.run(content=KEY) == "cloud"
    assert len(e.requests) == 3
    assert ("qwen_judge", "privacy") in recorded(e)
