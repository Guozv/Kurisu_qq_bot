"""Synthetic only. No model, production settings or QQ transport required."""

import asyncio
import json
from contextlib import closing
from types import SimpleNamespace

import httpx
import pytest
import test_hybrid

from packages.core import chat_runtime, llama_tasks
from packages.core.admin_workspace import validate_operation
from packages.core.hybrid import LocalCall
from packages.core.profile_memory import ProfileError
from services.admin_web.chat_runtime import _events

env = test_hybrid.env
reply = test_hybrid.reply


def events(e, task="judge"):
    return [r["outcome"] for r in chat_runtime.counts(e.db, 800, 101, 0) if r["kind"] == "qwen_" + task]


async def run(e, task, count=2):
    return await e.aux.run(101, task, e.cloud, lambda p: LocalCall(
        "synthetic", {"candidates": [{"id": i+1} for i in range(count)]}, 64, str), lambda: True)


async def test_capabilities_are_synthetic_scoped_and_candidates_are_exact(env):
    e = env
    summary = {"title": "a", "summary": "b", "tags": ["c"]}
    e.responses.extend(map(reply, ["OK", "SKIP", "0", summary]))
    await e.aux.detect_llama()
    for _ in range(3):
        await e.aux.maintain()
    assert e.aux.capabilities == {"judge": True, "sticker": True, "url": True}
    assert not chat_runtime.counts(e.db, 800, 101, 0)
    assert all("synthetic" not in r.content.decode() for r in e.requests)
    e.responses.extend(map(reply, ["REPLY", "2", summary, "3"]))
    assert await run(e, "judge") == "REPLY"
    assert json.loads(e.requests[-1].content)["grammar"] == 'root ::= "REPLY" | "SKIP"'
    assert await run(e, "sticker") == "2"
    assert json.loads(e.requests[-1].content)["grammar"] == 'root ::= "0" | "1" | "2"'
    assert json.loads(await run(e, "url")) == summary
    assert json.loads(e.requests[-1].content)["response_format"]["type"] == "json_schema"
    assert await run(e, "sticker") == "cloud"
    assert events(e, "sticker") == ["success", "candidate"]
    assert not e.aux.capabilities["sticker"] and e.aux.capabilities["judge"]
    assert len(e.requests) == 8 and e.cloud.await_count == 1
    e.aux.local.model = "Qwen-next"
    await e.aux.maintain()
    assert e.aux.capabilities == {}


async def test_ignored_parameters_and_disabled_tasks_never_constrain_live_requests(env):
    e = env
    e.st.update(101, {"url": False, "sticker": False})
    await e.aux.detect_llama()
    e.responses.append(reply("UNCONSTRAINED"))
    await e.aux.maintain()
    assert e.aux.capabilities == {"judge": False}
    before = len(e.requests)
    await e.aux.maintain()
    assert len(e.requests) == before
    assert await e.run() == "OK"
    assert "grammar" not in json.loads(e.requests[-1].content)
    e.st.set_enabled(False)
    await e.aux.detect_llama()
    await e.aux.maintain()
    assert len(e.requests) == before + 1


async def test_backoff_and_single_half_open_trial_even_with_parallel_capacity(env):
    e = env
    await e.aux.detect_llama()
    e.s.local_llm_max_concurrency = 4
    for _ in range(3):
        e.responses.extend([httpx.Response(500), httpx.Response(500)])
        assert await e.run() == "cloud"
    for delay in [60, 120, 300]:
        assert e.aux.circuits["judge"][1] - e.now[0] == delay
        e.now[0] += delay
        assert e.aux._bypass("judge") == "paused"
        assert not e.aux._bypass("sticker")
        e.responses.extend([httpx.Response(500), httpx.Response(500)])
        await e.aux.maintain()
    assert e.aux.circuits["judge"][1] - e.now[0] == 900
    e.now[0] += 900
    e.responses.append(reply("SKIP"))
    await e.aux.maintain()
    assert not e.aux._bypass("judge")
    started, release = asyncio.Event(), asyncio.Event()

    async def waiting():
        started.set()
        await release.wait()
        return reply("REPLY")

    e.responses.append(waiting)
    pending = asyncio.create_task(run(e, "judge"))
    async with asyncio.timeout(1):
        await started.wait()
    assert e.aux._bypass("judge") == "busy" and not e.aux._bypass("sticker")
    release.set()
    assert await pending == "REPLY"
    assert e.aux.circuits["judge"] == (0, 0) and not e.aux.half_open


async def test_locking_and_resume_are_per_task(env):
    e = env
    for task in ("judge", "url"):
        for _ in range(3):
            e.aux._outcome(task, "invalid_json", 0)
    validate_operation("ui.hybrid.resume", {"kind":"judge"})
    with pytest.raises(ProfileError):
        validate_operation("ui.hybrid.resume", {"kind":"private"})
    e.aux.resume("judge")
    assert not e.aux._bypass("judge") and e.aux._bypass("url") == "paused"


class Broken(httpx.AsyncByteStream):
    def __init__(self, *, content=False, timeout=False):
        self.content, self.timeout = content, timeout

    async def __aiter__(self):
        if self.content:
            yield b'data: {"choices":[{"delta":{"content":"synthetic"}}]}\n'
        if self.timeout:
            raise httpx.ReadTimeout("synthetic")
        yield b'data: [DONE]\n'


@pytest.mark.parametrize("response,reason", [
    (httpx.ConnectTimeout("synthetic"), "connect_timeout"),
    (httpx.Response(200, headers={"content-type":"text/event-stream"}, stream=Broken(timeout=True)), "first_timeout"),
    (httpx.Response(200, headers={"content-type":"text/event-stream"}, stream=Broken(content=True, timeout=True)), "generation_timeout"),
    (httpx.Response(200, headers={"content-type":"text/event-stream"}, stream=Broken()), "incomplete_stream"),
    (reply("", message={"content":"", "reasoning_content":"synthetic"}, finish_reason="length"), "thinking_limit"),
    (httpx.Response(200, content=b"bad-json"), "invalid_json"),
    (reply("synthetic"), "bad_shape"),
])
async def test_transport_boundaries_and_outcome_rates(env, response, reason):
    e = env
    e.responses.append(response)
    if reason == "connect_timeout":
        e.responses.append(httpx.ConnectTimeout("synthetic second attempt"))
    assert await e.run() == "cloud"
    assert events(e) == [reason]
    e.aux.active = e.s.local_llm_max_concurrency
    e.cloud.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        await e.run()
    with closing(e.db.connect()) as conn:
        stats, *_ = _events(conn, 800, [101], 0, 4e9)
    for key in ("qwen", "qwen_judge"):
        summary = stats[key].summary(routed=True)
        assert summary["attempts"] == 1 + int(reason == "connect_timeout") and summary["fallback_events"] == 2
        assert summary["fallback_rate"] == 100 and summary["fallback_success_rate"] == 50
        assert summary["fallback_latency"]["samples"] == 2
        assert summary["fallback_reasons"] == {"timeout": 1}
        assert summary["thinking"] == int(reason=="thinking_limit")
    assert "synthetic" not in str(chat_runtime.counts(e.db, 800, 101, 0))


def test_trim_keeps_source_order_and_drops_only_lowest_priority():
    req = SimpleNamespace(text="指定主题", user_id=2, reply_message_id=100)
    rows = [{"speaker_id": 2 if i == 1 else 3, "message_id": i+100,
             "text": ("指定主题" if i == 2 else "无关") + "图"*54} for i in range(10)]
    scores = []
    selected = llama_tasks.relevant_rows(rows, req, scores=scores)
    call = LocalCall("a", {"recent": [str(r["message_id"])+r["text"] for r in selected]},
                     16, str, recent_scores=tuple(scores))
    llama_tasks.fit(call, "judge", {**chat_runtime.DEFAULTS, "judge_input":300})
    assert [s[:3] for s in call.payload["recent"]] == ["100", "101", "102"]
    candidate = {"id": 1, "meaning":"yes", "visual":"long", "style":"long", "avoid":"no", "use":"yay"}
    call = LocalCall("a", {"candidates":[candidate]}, 16, str)
    llama_tasks.fit(call, "sticker", chat_runtime.DEFAULTS, slow=True)
    assert candidate == {"id":1, "meaning":"yes", "avoid":"no", "use":"yay"}
