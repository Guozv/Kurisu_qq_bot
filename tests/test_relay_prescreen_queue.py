"""No QQ, model, or delivery I/O. Exercise the runtime and on-disk cache together."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from packages.core import relay_precheck, relay_prescreen_queue as queue
from packages.core.relay_cache import TTL
from packages.core.relay_reassessment import comparison_view, start_recent_review
from packages.core.relay_stages.reassessment import step_reassessment
from test_relay_capture import msg, package, picture, seg
from test_relay_v21 import V21Lab


def row(lab, *body, mid=75):
    return msg(mid, gid=101, at=lab.now - 3, body=list(body) or [seg("image", file="secret.gif")])


def pending(lab):
    with lab.rt.cache._db() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM relay_prescreen_queue")]


def empty_library(lab):
    with lab.rt.cache._db() as conn:
        for table in ("items", "images", "relay_assessments", "relay_evaluation_jobs"):
            assert not conn.execute(f"SELECT 1 FROM {table}").fetchone()
    assert not lab.outbox()


def capture(lab, message, **kwargs):
    return lab.rt.capture.capture(101, lab.rt.source(101)["rev"], message, **kwargs)


@pytest.fixture
def lab(tmp_path, monkeypatch):
    lab = V21Lab(tmp_path)
    lab.add_source()
    lab.enable_v2()
    lab.rt.capture.media._image_bytes = AsyncMock(return_value=picture())
    lab.screen = AsyncMock(return_value="standalone")
    monkeypatch.setattr(relay_precheck, "screen", lab.screen)
    return lab


@pytest.mark.parametrize("verdict", ["reaction", "standalone", "disputed"])
@pytest.mark.parametrize("kind", ["single", "album", "forward"])
async def test_whole_item_screened_before_any_material_is_saved(lab, verdict, kind):
    body = [seg("image", file="secret.gif")]
    if kind != "single":
        body.append(seg("image", file="secret.png"))
    if kind == "forward":
        body = [seg("forward", content=[seg("node", uin="323", content=[part]) for part in body])]
    message = row(lab, *body)

    async def vote(rt, item, images, allowed):
        assert rt is lab.rt and allowed()
        assert list(images) == [i for n in item["nodes"] for i in n["images"]]
        assert len(images) == (1 if kind == "single" else 2)
        assert images[next(iter(images))][:2] == picture()
        empty_library(lab)
        return verdict

    lab.screen.side_effect = vote
    outcome = await capture(lab, message)
    assert not pending(lab)
    assert await capture(lab, message) == "duplicate"
    lab.screen.assert_awaited_once()
    if verdict == "reaction":
        assert outcome == "skipped"
        empty_library(lab)
        with lab.rt.cache._db() as conn:
            assert conn.execute("SELECT count(*) FROM removed").fetchone()[0] == 1
    else:
        assert outcome == "saved"
        item, = lab.rt.cache.list()[0]
        assert item["purpose_gate"] == verdict
        with lab.rt.cache._db() as conn:
            job, = conn.execute("SELECT * FROM relay_evaluation_jobs")
            assert (job["item_id"], job["model"], job["status"]) == (item["id"], "qwen", "pending_intake")


@pytest.mark.parametrize("case", ["mixed", "text", "gpt", "models_off", "images_off", "legacy"])
async def test_original_flow_without_new_model_access(lab, case):
    message = row(lab)
    if case in ("mixed", "text"):
        body = [seg("text", text="一段对话")]
        if case == "mixed":
            body += message["message"]
        message["message"] = package(*body)
    elif case == "gpt":
        lab.act("v2_settings", settings={"source_intake_models": {"101": "gpt"}})
    elif case == "legacy":
        lab.act("v2_settings", settings={"enabled": False})
    else:
        lab.add_source(models=case != "models_off", images=False)
    assert await capture(lab, message) == "saved"
    assert "purpose_gate" not in lab.rt.cache.list()[0][0]
    lab.screen.assert_not_awaited()
    assert not pending(lab)


async def test_timeout_restart_retry_backoff_and_history_never_promoted(lab):
    message = row(lab, seg("image", url="https://a.qpic.cn/content?rkey=secret"))
    lab.screen.side_effect = [TimeoutError(), "retry", "standalone"]
    assert await capture(lab, message, historical=True) == "deferred"
    assert await capture(lab, message) == "duplicate"
    job, = pending(lab)
    assert set(job) == {"owner", "gid", "mid", "rev", "uid", "at", "historical", "kind", "image_count",
                        "attempts", "due", "token", "reaction_seen", "first_seen"}
    assert job["first_seen"] == lab.now
    assert "secret" not in repr(job) and job["due"] > lab.now
    empty_library(lab)
    lab.restart()
    cap = lab.rt.capture
    cap.media._image_bytes = AsyncMock(return_value=picture())
    cap.napcat.call.return_value = message
    assert not await cap.retry_prescreen()
    cap.napcat.call.assert_not_awaited()
    first = job["due"] - lab.now
    lab.now = job["due"]
    assert await cap.retry_prescreen()
    empty_library(lab)
    job, = pending(lab)
    assert job["due"] - lab.now > first
    lab.now = job["due"]
    assert await cap.retry_prescreen()
    assert not pending(lab)
    assert [c.args for c in cap.napcat.call.await_args_list] == [("get_msg", {"message_id": 75})] * 2
    assert lab.rt.cache.list()[0][0]["historical"] is True
    with lab.rt.cache._db() as conn:
        job, = conn.execute("SELECT * FROM relay_evaluation_jobs")
        assert (job["source_kind"], job["priority_tier"]) == ("history", 3)
    assert not lab.outbox()


async def test_backfill_enqueues_images_without_waiting_for_models_and_live_retry_goes_first(lab):
    cap = lab.rt.capture
    batch = [row(lab, mid=i) for i in range(1, 51)]
    cap.napcat.call.return_value = {"messages": batch}
    assert "待预判 50 条" in await cap.backfill(101, 50)
    assert len(pending(lab)) == 50
    cap.media._image_bytes.assert_not_awaited()
    lab.screen.assert_not_awaited()
    empty_library(lab)
    live = row(lab)
    lab.screen.side_effect = ["retry", "standalone"]
    assert await capture(lab, live) == "deferred"
    lab.now += 30
    cap.napcat.call.return_value = live
    assert await cap.retry_prescreen()
    assert cap.napcat.call.await_args.args == ("get_msg", {"message_id": 75})
    assert all(j["historical"] for j in pending(lab))
    assert lab.rt.cache.list()[0][0]["historical"] is False


@pytest.mark.parametrize("change", [
    {"group_id": 102}, {"self_id": 42}, {"message_id": 99}, {"message_type": "private"},
    {"time": 111}, {"user_id": 79, "sender": {"user_id": 79}}, {"recalled": True},
    {"message": package(seg("text", text="替换"))},
    {"message": [seg("image", file="1"), seg("image", file="2")]},
])
async def test_retry_rejects_mismatched_or_recalled_qq_message(lab, change):
    message = row(lab)
    lab.screen.return_value = "retry"
    assert await capture(lab, message) == "deferred"
    lab.now += 60
    cap = lab.rt.capture
    cap.napcat.call.return_value = {**message, **change}
    assert await cap.retry_prescreen()
    assert not pending(lab)
    lab.screen.assert_awaited_once()
    cap.media._image_bytes.assert_awaited_once()
    empty_library(lab)


@pytest.mark.parametrize("cancel", ["recall", "clear", "revoke", "blacklist", "expire", "change_model"])
async def test_cancel_or_expire_without_refetch(lab, cancel):
    lab.screen.return_value = "retry"
    assert await capture(lab, row(lab)) == "deferred"
    lab.now += 60
    if cancel == "recall":
        lab.rt.cache.recall(101, 75, active=False)
    elif cancel == "clear":
        lab.rt.cache.clear(101)
    elif cancel == "revoke":
        lab.add_source(images=False)
    elif cancel == "blacklist":
        lab.blacklist.add(222, 101)
    elif cancel == "change_model":
        lab.act("v2_settings", settings={"source_intake_models": {"101": "gpt"}})
    else:
        lab.now += TTL
        lab.rt.cache.prune()
    await lab.rt.capture.retry_prescreen()
    lab.rt.capture.napcat.call.assert_not_awaited()
    assert not pending(lab)
    empty_library(lab)


@pytest.mark.parametrize("pause", [
    {"paused": True}, {"intake_paused": True}, {"source_intake_models": {"101": "paused"}},
    {"history_paused": True},
])
async def test_pause_holds_only_reference_until_resume(lab, pause):
    message = row(lab)
    lab.act("v2_settings", settings=pause)
    assert await capture(lab, message, historical=True) == "deferred"
    lab.now += 60
    cap = lab.rt.capture
    assert await cap.retry_prescreen()
    empty_library(lab)
    cap.napcat.call.assert_not_awaited()
    lab.screen.assert_not_awaited()
    cap.media._image_bytes.assert_not_awaited()
    lab.enable_v2()
    lab.now = pending(lab)[0]["due"]
    cap.napcat.call.return_value = message
    assert await cap.retry_prescreen()
    assert not pending(lab)
    assert lab.rt.cache.list()[0][0]["historical"]


@pytest.mark.parametrize("cancel", ["recall", "clear", "blacklist"])
async def test_duplicate_and_cancellation_during_model_call(lab, cancel):
    started, resume = asyncio.Event(), asyncio.Event()

    async def blocked(rt, item, images, allowed):
        started.set()
        await resume.wait()
        assert not allowed()
        return "standalone"

    lab.screen.side_effect = blocked
    message = row(lab, *package(seg("image", file="secret.gif")))
    task = asyncio.create_task(capture(lab, message))
    await asyncio.wait_for(started.wait(), 3)
    try:
        assert await capture(lab, message) == "duplicate"
        if cancel == "blacklist":
            lab.blacklist.add(323, 101)
        elif cancel == "clear":
            lab.rt.cache.clear(101)
        else:
            lab.rt.cache.recall(101, 75)
    finally:
        resume.set()
    assert await task == "skipped"
    assert not pending(lab)
    empty_library(lab)


async def test_expired_lease_reclaimed_once_and_stale_finish_does_not_cancel_it(lab):
    assert await capture(lab, row(lab), historical=True, _defer=True) == "deferred"
    first = queue.claim(lab.rt.cache, TTL)
    assert queue.claim(lab.rt.cache, TTL) is None
    lab.now += 3600
    second = queue.claim(lab.rt.cache, TTL)
    assert second["token"] != first["token"]
    queue.finish(lab.rt.cache, "101", "75", first["token"], retry=False)
    assert pending(lab)[0]["token"] == second["token"]


@pytest.mark.parametrize("stage", ["reserve", "save", "discard"])
async def test_revocation_or_deletion_between_check_and_commit(lab, stage, monkeypatch):
    from packages.core import relay_capture

    cache = lab.rt.cache
    target = {"reserve": queue.reserve, "save": cache.save, "discard": cache.discard_prescreen}[stage]
    original_io = relay_capture._stage_io
    lab.screen.return_value = "reaction" if stage == "discard" else "standalone"

    async def revoke_before_io(fn, *args, **kwargs):
        if fn == target:
            if stage == "reserve":
                lab.add_source(images=False)
            else:
                cache.clear(101)
        return await original_io(fn, *args, **kwargs)

    monkeypatch.setattr(relay_capture, "_stage_io", revoke_before_io)
    assert await capture(lab, row(lab)) == "skipped"
    assert not pending(lab) and not cache.known(101, 75)
    if stage == "reserve":
        lab.screen.assert_not_awaited()
    empty_library(lab)


async def test_media_and_get_msg_timeouts_do_not_lose_the_original_reference(lab):
    cap = lab.rt.capture
    message = row(lab)
    message["time"] = lab.now + 1
    cap.media._image_bytes.side_effect = [TimeoutError(), picture()]
    cap.napcat.call.side_effect = [TimeoutError(), message]
    assert await capture(lab, message) == "deferred"
    lab.now = pending(lab)[0]["due"]
    assert await cap.retry_prescreen()
    lab.screen.assert_not_awaited()
    empty_library(lab)
    lab.now = pending(lab)[0]["due"]
    assert await cap.retry_prescreen()
    assert not pending(lab)
    assert lab.rt.cache.list()[0][0]["at"] == message["time"]


async def test_run_processes_persisted_retries_without_new_qq_event(lab):
    message = row(lab)
    lab.screen.side_effect = ["retry", "standalone"]
    assert await capture(lab, message) == "deferred"
    lab.now = pending(lab)[0]["due"]
    lab.restart()
    cap = lab.rt.capture
    cap.media._image_bytes = AsyncMock(return_value=picture())
    cap.napcat.call.return_value = message
    task = asyncio.create_task(cap.run())
    try:
        async with asyncio.timeout(3):
            while pending(lab):
                await asyncio.sleep(0.01)
        assert lab.rt.cache.list()[0][0]["mid"] == "75"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_only_current_lease_can_remember_vote(lab):
    assert await capture(lab, row(lab), historical=True, _defer=True) == "deferred"
    cache = lab.rt.cache
    first = queue.claim(cache, TTL)
    stale = queue.Lease(cache, 101, "75", first["token"], lambda: True)
    lab.now += 3600
    second = queue.claim(cache, TTL)
    assert not stale() and not stale.remember_reaction()
    assert pending(lab)[0]["reaction_seen"] == 0
    active = queue.Lease(cache, 101, "75", second["token"], lambda: True)
    assert active() and active.remember_reaction()
    lab.now += 3600
    third = queue.claim(cache, TTL)
    assert third["reaction_seen"] == 1
    cache.recall(101, 75)
    assert not queue.Lease(cache, 101, "75", third["token"], lambda: True).remember_reaction()
    assert not pending(lab)


async def test_same_revision_and_bot_cannot_resume_another_owners_message(lab):
    message = row(lab)
    assert await capture(lab, message, historical=True, _defer=True) == "deferred"
    original, = pending(lab)
    assert original["owner"] == "900" and lab.rt.cache.stats()["prescreen_pending"] == 1

    lab.settings.owner_qq = 901
    assert not await lab.rt.capture.retry_prescreen()
    assert pending(lab) == [original]
    lab.restart()
    lab.add_source()
    lab.enable_v2()
    assert lab.rt.source(101)["rev"] == original["rev"]
    assert lab.rt.cache.stats()["prescreen_pending"] == 0
    assert not await lab.rt.capture.retry_prescreen()
    assert await capture(lab, message) == "duplicate"
    lab.rt.capture.napcat.call.assert_not_awaited()
    lab.screen.assert_not_awaited()
    assert pending(lab) == [original]

    lab.settings.owner_qq = 900
    lab.restart()
    lab.rt.capture.napcat.call.return_value = message
    lab.rt.capture.media._image_bytes = AsyncMock(return_value=picture())
    assert await lab.rt.capture.retry_prescreen()
    assert not pending(lab)
    assert lab.rt.cache.list()[0][0]["historical"]


@pytest.mark.parametrize("cause", ["offline", "outbound", "slot", "cooldown", "vision", "foreground"])
async def test_known_model_wait_does_not_refetch_history(lab, cause):
    from types import SimpleNamespace

    cap, pipe, ai = lab.rt.capture, lab.rt.v2, lab.rt.ai
    batch = {mid: row(lab, mid=mid) for mid in range(1, 5)}
    for message in batch.values():
        assert await capture(lab, message, historical=True, _defer=True) == "deferred"
    if cause == "offline":
        pipe._qwen_offline_until = lab.now + 1000
    elif cause == "outbound":
        pipe._outbound_waiting_qwen = 1
    elif cause == "slot":
        await pipe.qwen_semaphore.acquire()
    elif cause == "cooldown":
        ai._qwen_wait = lambda _: True
    elif cause == "vision":
        ai.vision_ready = False
        lab.rt.next_probe = lab.now + 1000
    else:
        ai.metrics = SimpleNamespace(foreground=1)

    for _ in range(2):
        for _ in batch:
            assert await cap.retry_prescreen()
        assert not await cap.retry_prescreen()
        lab.now = pending(lab)[0]["due"]
    cap.napcat.call.assert_not_awaited()
    cap.media._image_bytes.assert_not_awaited()
    lab.screen.assert_not_awaited()
    empty_library(lab)
    assert len(pending(lab)) == 4

    if cause == "slot":
        pipe.qwen_semaphore.release()
    pipe._outbound_waiting_qwen = 0
    ai._qwen_wait = lambda _: None
    ai.metrics = None
    ai.vision_ready = True
    lab.now += 1000
    cap.napcat.call.side_effect = lambda action, params, **_: batch[params["message_id"]]
    assert await cap.retry_prescreen()
    assert len(pending(lab)) == 3
    cap.napcat.call.assert_awaited_once()
    cap.media._image_bytes.assert_awaited_once()
    lab.screen.assert_awaited_once()


@pytest.mark.parametrize("change", ["normal", "recall", "cancel"])
async def test_due_precheck_gets_a_turn_between_continuous_reviews(lab, monkeypatch, change):
    """Reproduce an idle-only review continuously taking the only Qwen slot."""
    cap, pipe = lab.rt.capture, lab.rt.v2
    lab.enable_v2(intake_batch_size=1)
    for i in range(3):
        lab.add_item(f"已有话题{i}", enqueue=False)
    assert start_recent_review(lab.rt, "frozen")
    msg = row(lab)
    assert await capture(lab, msg, _defer=True) == "deferred"
    started, release, claimed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    loading, finish = asyncio.Event(), asyncio.Event()
    old_call, old_lease = lab.ai.evaluate_intake, cap._leased

    async def paused(*args, **kwargs):
        started.set()
        await release.wait()
        return await old_call(*args, **kwargs)

    async def leased(*args):
        claimed.set()
        return await old_lease(*args)

    async def get_msg(*args, **kwargs):
        assert not pipe.qwen_semaphore.locked()
        loading.set()
        await finish.wait()
        return msg

    monkeypatch.setattr(lab.ai, "evaluate_intake", paused)
    monkeypatch.setattr(cap, "_leased", leased)
    cap.napcat.call.side_effect = get_msg
    audit = asyncio.create_task(step_reassessment(pipe))
    retry = None
    try:
        async with asyncio.timeout(4):
            await started.wait()
            retry = asyncio.create_task(cap.retry_prescreen())
            await claimed.wait()
            cap.napcat.call.assert_not_awaited()
            if change == "recall":
                lab.rt.cache.recall("101", "75")
            if change == "cancel":
                retry.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await retry
            release.set()
            assert await audit
            if change == "normal":
                await loading.wait()
                assert not await step_reassessment(pipe)
                assert pending(lab)[0]["attempts"] == 0
                finish.set()
                assert await retry
                assert not pending(lab)
                lab.screen.assert_awaited_once()
            else:
                if change == "recall":
                    assert await retry
                    assert not pending(lab)
                else:
                    entry, = pending(lab)
                    assert not entry["token"] and entry["due"] > lab.now
                cap.napcat.call.assert_not_awaited()
                lab.screen.assert_not_awaited()
            assert await step_reassessment(pipe)
            assert comparison_view(lab.rt, recent=True)["batch"]["completed"] == 2
            assert not lab.outbox()
    finally:
        release.set()
        finish.set()
        await asyncio.gather(*[t for t in (audit, retry) if t], return_exceptions=True)
