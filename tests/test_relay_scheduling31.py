"""Offline relay scheduling under foreground contention, outages and restarts."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from packages.core import relay_prescreen_queue as queue
from packages.core.relay_ai import RelayAIError
from packages.core.relay_cache import TTL
from packages.core.relay_reassessment import comparison_view, start_recent_review
from packages.core.relay_stages.reassessment import step_reassessment
from test_relay_capture import picture
from test_relay_prescreen_queue import capture, pending, row
from test_relay_request_limits import attach_gateway
from test_relay_retry22 import current_rule, job, lab as lab, policy


def stats(lab):
    data = lab.rt.cache.stats()
    return tuple(data["prescreen_" + key] for key in
                 ("pending", "waiting", "media_failed", "model_failed", "oldest_seconds"))


async def test_legacy_reference_retains_timestamp_checkpoint_and_historical_scope(lab):
    msg = row(lab)
    assert await capture(lab, msg, _defer=True, historical=True) == "deferred"
    with lab.rt.cache._db(write=True) as c:
        c.execute("UPDATE relay_prescreen_queue SET first_seen=0, attempts=51, reaction_seen=1")
        c.execute("DROP TABLE relay_prescreen_retry")
        assert queue.counts(c, lab.now, "900")["prescreen_oldest_seconds"] == 3
    lab.restart()
    cap = lab.rt.capture
    cap.media._image_bytes = AsyncMock(return_value=picture())
    cap.napcat.call.return_value = msg
    lab.ai._qwen_wait = lambda _: True
    for n in range(3):
        assert await cap.retry_prescreen()
        entry, = pending(lab)
        assert entry["first_seen"] == 0 and entry["attempts"] == 51 and entry["reaction_seen"] == 1
        assert stats(lab) == (1, 1, 0, 0, 3 + 5 * n)
        assert entry["due"] == lab.now + 5
        lab.now = entry["due"]
    cap.napcat.call.assert_not_awaited()
    cap.media._image_bytes.assert_not_awaited()
    lab.ai._qwen_wait = lambda _: None
    cap.napcat.call.side_effect = [TimeoutError(), msg, msg]
    assert await cap.retry_prescreen()
    entry, = pending(lab)
    assert entry["attempts"] == 52 and entry["due"] == lab.now + 15
    assert stats(lab)[:4] == (1, 0, 1, 0)
    lab.now = entry["due"]
    cap.prescreen = AsyncMock(side_effect=[TimeoutError(), "disputed"])
    assert await cap.retry_prescreen()
    entry, = pending(lab)
    assert entry["attempts"] == 53 and entry["due"] == lab.now + 30
    assert stats(lab)[:4] == (1, 0, 0, 1)
    lab.now = entry["due"]
    assert await cap.retry_prescreen()
    assert all(c.args[2].reaction_seen for c in cap.prescreen.await_args_list)
    assert stats(lab) == (0, 0, 0, 0, 0)
    saved, = lab.rt.cache.list()[0]
    assert saved["historical"] and saved["first_seen"] == 0 and saved["purpose_gate"] == "disputed"
    assert job(lab, saved["id"])["priority_tier"] == 3
    assert not lab.outbox()
    with lab.rt.cache._db() as c:
        assert not c.execute("SELECT 1 FROM relay_prescreen_retry").fetchone()


@pytest.mark.parametrize("change", ["recall", "expire", "clear"])
async def test_foreground_before_download_waits_and_respects_removal(lab, change):
    cap = lab.rt.capture
    cap.media._image_bytes = AsyncMock(return_value=picture())
    lab.ai.metrics = SimpleNamespace(foreground=1)
    assert await capture(lab, row(lab)) == "deferred"
    cap.media._image_bytes.assert_not_awaited()
    assert stats(lab) == (1, 1, 0, 0, 0)
    assert not pending(lab)[0]["attempts"]
    if change == "recall":
        lab.rt.cache.recall(101, 75)
    elif change == "clear":
        lab.rt.cache.clear(101)
    else:
        lab.now += TTL
        lab.rt.cache.prune()
    lab.now += 60
    assert not await cap.retry_prescreen()
    assert stats(lab) == (0, 0, 0, 0, 0)
    cap.napcat.call.assert_not_awaited()


@pytest.mark.parametrize("code,failed", [
    ("busy", False), ("rate_limit", False), ("offline", False), ("connect_failed", False),
    ("invalid_json", True), ("generation_timeout", True),
])
async def test_second_vote_deadline_and_accounting(lab, code, failed):
    current_rule(lab)
    policy(lab, image_ocr=False)
    attach_gateway(lab, Mock(side_effect=AssertionError("unexpected gateway")))
    msg = row(lab)
    cap = lab.rt.capture
    cap.media._image_bytes = AsyncMock(return_value=picture())
    cap.napcat.call.return_value = msg
    error = RelayAIError("模拟", error_code=code, retry_at=lab.now + 70)
    error.not_sent = code == "busy"
    call = lab.rt.ai._run_v2_call = AsyncMock(side_effect=[
        ({"staged": "reaction"}, {}), error, ({"staged": "standalone"}, {}),
    ])
    try:
        assert await capture(lab, msg) == "deferred"
        entry, = pending(lab)
        assert entry["attempts"] == int(failed)
        assert stats(lab)[:4] == (1, int(not failed), 0, int(failed))
        assert entry["due"] == error.retry_at and entry["reaction_seen"]
        lab.now = entry["due"] - 1
        assert not await cap.retry_prescreen()
        cap.napcat.call.assert_not_awaited()
        lab.now += 1
        assert await cap.retry_prescreen()
        systems = [c.kwargs["call"].system for c in call.await_args_list]
        assert systems[0] != systems[1] == systems[2]
        assert stats(lab) == (0, 0, 0, 0, 0)
        assert lab.rt.cache.list()[0][0]["purpose_gate"] == "disputed"
        summary = lab.rt.v2.quota.summary({})
        assert summary["qwen"]["requests"] == summary["by_origin"][0]["requests"] == 3 - int(error.not_sent)
    finally:
        await lab.hybrid.close()


@pytest.mark.parametrize("stage", ["intake", "outbound"])
async def test_shrink_after_leasing_and_immediate_full_batch_recovery(lab, stage):
    current_rule(lab, outbound_model="qwen")
    pipe = lab.rt.v2
    ids = [lab.add_item(f"素材{i}") for i in range(4)]
    if stage == "outbound":
        assert await pipe.step_intake()
    step = getattr(pipe, "step_" + stage)
    calls = getattr(lab.ai, stage + "_calls")
    lab.hybrid = SimpleNamespace(background_limit=lambda limit: limit)
    async with pipe.qwen_semaphore:
        task = asyncio.create_task(step())
        async with asyncio.timeout(4):
            while not all(job(lab, iid, stage)["lease_owner"] for iid in ids):
                await asyncio.sleep(0.01)
        lab.hybrid.background_limit = lambda limit: 1
    assert await task
    assert [len(c["ids"]) for c in calls] == [1]
    for iid in set(ids) - set(calls[0]["ids"]):
        pending_job = job(lab, iid, stage)
        assert not pending_job["lease_owner"] and not pending_job["attempts"]
    lab.hybrid.background_limit = lambda limit: limit
    assert await step()
    assert [len(c["ids"]) for c in calls] == [1, 3]
    assert sorted(calls[0]["ids"] + calls[1]["ids"]) == sorted(ids)
    assert pipe.quota.summary({})["qwen"]["requests"] == 2 + int(stage == "outbound")


@pytest.mark.parametrize("stage", ["intake", "outbound"])
async def test_waiting_foreground_and_late_yield_do_not_charge(lab, stage):
    current_rule(lab, outbound_model="qwen")
    pipe = lab.rt.v2
    iid = lab.add_item("延后一次")
    if stage == "outbound":
        assert await pipe.step_intake()
    step = getattr(pipe, "step_" + stage)
    initial = pipe.quota.summary({})["total_requests"]
    lab.ai._qwen_wait = lambda _: True
    assert not await step()
    assert not getattr(lab.ai, stage + "_calls")
    assert not job(lab, iid, stage)["lease_owner"]
    lab.now += 2
    lab.ai._qwen_wait = lambda _: None
    error = RelayAIError("前台优先", error_code="busy", deferred=True)
    error.not_sent = True
    setattr(lab.ai, stage + "_handler", AsyncMock(side_effect=error))
    assert await step()
    assert pipe.quota.summary({})["total_requests"] == initial
    assert not job(lab, iid, stage)["attempts"]
    lab.now += 2
    setattr(lab.ai, stage + "_handler", None)
    assert await step()
    assert pipe.quota.summary({})["total_requests"] == initial + 1


async def test_gpt_route_and_batch_unaffected(lab):
    lab.enable_v2(intake_model="gpt", intake_batch_size=4)
    lab.hybrid = SimpleNamespace(background_limit=Mock(return_value=1))
    lab.ai._qwen_wait = lambda _: True
    for i in range(4):
        lab.add_item(f"其他模型{i}")
    assert await lab.rt.v2.step_intake()
    call, = lab.ai.intake_calls
    assert call["model"] == "gpt" and len(call["ids"]) == 4
    lab.hybrid.background_limit.assert_not_called()


async def test_idle_reassessment_yields_and_recovers_without_replaying(lab):
    for i in range(4):
        lab.add_item(f"旧素材{i}", enqueue=False)
    assert start_recent_review(lab.rt, "frozen")
    lab.ai._qwen_wait = lambda _: True
    assert not await step_reassessment(lab.rt.v2)
    lab.ai._qwen_wait = lambda _: None
    lab.hybrid = SimpleNamespace(background_limit=lambda n: 1)
    assert await step_reassessment(lab.rt.v2)
    lab.hybrid.background_limit = lambda n: n
    assert await step_reassessment(lab.rt.v2)
    calls = lab.ai.intake_calls
    assert [len(c["ids"]) for c in calls] == [1, 3]
    assert len(set(calls[0]["ids"] + calls[1]["ids"])) == 4
    assert comparison_view(lab.rt, recent=True)["batch"]["completed"] == 4
    assert not lab.outbox()


@pytest.mark.parametrize("stage", ["intake", "outbound"])
async def test_context_size_is_not_reported_as_http_413(lab, stage):
    current_rule(lab, outbound_model="qwen")
    ids = [lab.add_item(f"长上下文{i}") for i in range(2)]
    if stage == "outbound":
        assert await lab.rt.v2.step_intake()
    step = getattr(lab.rt.v2, "step_" + stage)
    error = RelayAIError("上下文超限", error_code="request_too_large")
    error.context_limit = True
    setattr(lab.ai, stage + "_handler", AsyncMock(side_effect=error))
    assert await step()
    for iid in ids:
        record = job(lab, iid, stage)
        assert record["batch_limit"] == 1 and record["attempts"] == 0
        assert "上下文超限" in record["error"] and "413" not in record["error"]
    lab.now += 1
    assert await step() and await step()
    for iid in ids:
        record = job(lab, iid, stage)
        assert record["input_level"] == 1 and record["attempts"] == 0
        assert "上下文超限" in record["error"] and "413" not in record["error"]


async def test_unconfigured_service_waits_before_reading_live_or_queued_media(lab):
    attach_gateway(lab, Mock(side_effect=AssertionError("unexpected gateway")))
    cap = lab.rt.capture
    cap.media._image_bytes = AsyncMock(return_value=picture())
    try:
        lab.settings.hybrid_enabled = False
        assert await capture(lab, row(lab)) == "deferred"
        lab.now = pending(lab)[0]["due"]
        assert await cap.retry_prescreen()
        assert not pending(lab)[0]["attempts"]
        assert stats(lab)[:4] == (1, 1, 0, 0)
        cap.napcat.call.assert_not_awaited()
        cap.media._image_bytes.assert_not_awaited()
        assert not lab.rt.v2.quota.summary({})["total_requests"]
    finally:
        await lab.hybrid.close()


def test_release_only_this_qwen_reservation_across_midnight(lab):
    quota = lab.rt.v2.quota
    key = dict(stage="intake", gid="101", origin="live", v2={})
    quota.reserve(model="gpt", **key)
    quota.reserve(model="qwen", **key)
    before = lab.now
    error = RelayAIError("前台优先", error_code="busy")
    error.not_sent = True
    with pytest.raises(RelayAIError), quota.qwen_reservation(**key):
        lab.now += 86400
        quota.reserve(model="qwen", **key)
        raise error
    assert quota.summary({})["qwen"]["requests"] == 1
    lab.now = before
    summary = quota.summary({})
    assert summary["qwen"]["requests"] == summary["gpt"]["requests"] == 1
    assert all(record["requests"] == 1 for record in summary["by_origin"])
    with pytest.raises(TimeoutError), quota.qwen_reservation(**key):
        raise TimeoutError()
    assert quota.summary({})["qwen"]["requests"] == 2


async def test_empty_qq_body_can_resume_but_recall_still_wins(lab):
    msg = row(lab)
    assert await capture(lab, msg, _defer=True) == "deferred"
    cap = lab.rt.capture
    cap.napcat.call.side_effect = [dict(msg, message=[]), dict(msg, message=[], recalled=True)]
    cap.media._image_bytes = AsyncMock(return_value=picture())
    assert await cap.retry_prescreen()
    assert stats(lab)[:4] == (1, 0, 1, 0)
    lab.now = pending(lab)[0]["due"]
    assert await cap.retry_prescreen()
    assert stats(lab) == (0, 0, 0, 0, 0)
    cap.media._image_bytes.assert_not_awaited()
