"""Offline V2.2 durability tests using the real cache and outbox, with a frozen QQ/model lab."""

from __future__ import annotations

import json
from contextlib import closing
from unittest.mock import AsyncMock

import pytest

from packages.core.profile_memory import ProfileError
from packages.core.relay_ai import RelayAIError
from packages.core.relay_delivery import defer_recovery, permitted
from packages.core.relay_stages.intake import INTAKE_ACTIVE_STATUSES
from test_relay_dispatch import QQ
from test_relay_v21 import V21Lab


@pytest.fixture
def lab(tmp_path):
    harness = V21Lab(tmp_path)
    harness.add_source()
    harness.enable_v2(intake_batch_size=4, outbound_batch_size=4, auto_fallback=True, max_retries=1)
    return harness


def job(lab, iid, stage="intake"):
    with lab.rt.cache._db() as rc:
        return dict(rc.execute(
            "SELECT * FROM relay_evaluation_jobs WHERE owner=? AND item_id=? AND stage=?",
            (lab.rt.cache.owner, iid, stage),
        ).fetchone())


def policy(lab, **changes):
    cfg = lab.db.get_state("relay", lab.rt.key)
    for rule in cfg["rules"].values():
        rule.update(changes)
    lab.db.set_state("relay", lab.rt.key, cfg)


def error(code):
    async def fail(*args, **kwargs):
        raise RelayAIError("模拟 " + code, error_code=code)
    return fail


def current_rule(lab, **kwargs):
    rule = lab.add_rule(**kwargs)
    lab.now += 130
    return rule


@pytest.mark.parametrize("stage", ["intake", "outbound"])
async def test_qwen_keeps_retrying_after_restart_without_switch_or_zero(lab, stage):
    current_rule(lab, outbound_model="qwen")
    policy(lab, max_auto_age_hours=20)
    iid = lab.add_item("连续失败后恢复")
    if stage == "outbound":
        assert await lab.rt.v2.step_intake()
    setattr(lab.ai, stage + "_handler", error("busy"))
    assert await getattr(lab.rt.v2, "step_" + stage)()
    assert job(lab, iid, stage)["attempts"] == 0
    assert lab.rt.cache.latest_assessment(iid, stage) is None
    lab.now += 2
    setattr(lab.ai, stage + "_handler", error("invalid_json"))
    for n, seconds in enumerate((60, 300, 900, 1800, 3600, 3600, 3600), 1):
        step = getattr(lab.rt.v2, "step_" + stage)
        assert await step()
        rec = job(lab, iid, stage)
        assert rec["attempts"] == n and rec["model"] == "qwen" and rec["qwen_retry"]
        assert rec["next_attempt_at"] == lab.now + seconds
        if stage == "intake":
            assert lab.rt.queue_view()["workers"]["intake"]["retry_waiting"] == 1
        result = lab.rt.cache.latest_assessment(iid, stage)
        assert result["status"] == "invalid_output" and result["score"] is None
        assert not lab.outbox()
        lab.now += seconds - 1
        assert not await step()
        lab.restart()
        lab.now += 1
    setattr(lab.ai, stage + "_handler", None)
    assert await getattr(lab.rt.v2, "step_" + stage)()
    assert lab.rt.cache.latest_assessment(iid, stage)["status"] == "completed"
    assert all(x["model"] == "qwen" for x in lab.ai.intake_calls + lab.ai.outbound_calls)
    if stage == "intake":
        assert await lab.rt.v2.step_outbound()
    assert await lab.rt.v2.step_delivery()
    assert len(lab.outbox()) == 1


async def test_offline_backoff_shared_across_stages_and_restarts(lab):
    current_rule(lab, outbound_model="qwen")
    iid = lab.add_item("断线时正在复评")
    assert await lab.rt.v2.step_intake()
    lab.ai.outbound_handler = error("connect_failed")
    assert await lab.rt.v2.step_outbound()
    assert job(lab, iid, "outbound")["attempts"] == 0
    new = lab.add_item("断线积压的另一个任务")
    lab.restart()
    assert not await lab.rt.v2.step_intake()
    assert not await lab.rt.v2.step_outbound()
    assert lab.rt.queue_view()["qwen"]["until"] == lab.now + 15
    lab.now += 15
    lab.ai.intake_handler = error("offline")
    assert await lab.rt.v2.step_intake()
    assert lab.rt.queue_view()["qwen"]["until"] == lab.now + 30
    lab.now += 30
    lab.ai.intake_handler = lab.ai.outbound_handler = None
    assert await lab.rt.v2.step_outbound()
    assert lab.rt.queue_view()["qwen"]["recovered_at"] == lab.now
    assert await lab.rt.v2.step_intake()
    assert job(lab, new)["qwen_retry"]


@pytest.mark.parametrize("code", ["first_timeout", "generation_timeout", "invalid_json", "truncated"])
async def test_outbound_persists_both_halves_and_singletons(lab, code):
    current_rule(lab, outbound_model="qwen")
    ids = [lab.add_item("拆批复评" + str(n)) for n in range(4)]
    assert await lab.rt.v2.step_intake()
    lab.ai.outbound_handler = error(code)
    assert await lab.rt.v2.step_outbound()
    lab.restart()
    lab.now += 1
    assert await lab.rt.v2.step_outbound()
    assert await lab.rt.v2.step_outbound()
    assert [len(x["ids"]) for x in lab.ai.outbound_calls] == [4, 2, 2]
    assert all(job(lab, iid, "outbound")["attempts"] == 0 for iid in ids)
    lab.restart()
    lab.now += 1
    for _ in ids:
        assert await lab.rt.v2.step_outbound()
    assert all(job(lab, iid, "outbound")["attempts"] == 1 for iid in ids)
    assert len({job(lab, iid, "outbound")["batch_group"] for iid in ids}) == 4
    assert all(job(lab, iid, "outbound")["next_attempt_at"] == lab.now + 60 for iid in ids)


async def test_fairness_sticks_across_restart_and_skips_not_due(lab):
    lab.enable_v2(intake_batch_size=1)
    manual = lab.add_item("手动置顶", priority_tier=0)
    retry = lab.add_item("到期重试", priority_tier=2)
    later = lab.add_item("未到期", priority_tier=2)
    lab.rt.cache.update_job(job(lab, later)["id"], next_attempt_at=lab.now + 100)
    history = lab.add_item("历史", historical=True)
    live = {lab.add_item(f"新鲜{n}") for n in range(12)}
    for _ in range(8):
        lab.restart()
        assert await lab.rt.v2.step_intake(seed=False)
    calls = [call["ids"][0] for call in lab.ai.intake_calls]
    assert calls[0] == manual and set(calls[1:4]) <= live
    assert calls[4:6] == [retry, history]
    assert later not in calls


async def test_lease_rollover_pause_cancel_and_immediate_retry(lab):
    iid = lab.add_item("旧进程迟到的回复")
    old = lab.rt.cache.lease_jobs("intake", INTAKE_ACTIVE_STATUSES, lease_seconds=10)[0]
    lab.now += 11
    lab.restart()
    nxt = lab.rt.cache.lease_jobs("intake", INTAKE_ACTIVE_STATUSES)[0]
    assert not lab.rt.cache.update_leased_job(old, status="intake_done")
    assert lab.rt.cache.save_assessment(iid, "101", {"score": 100}, job=old) is None
    assert lab.rt.cache.update_leased_job(nxt, lease_owner="", lease_until=0)
    lab.ai.intake_handler = error("invalid_json")
    assert await lab.rt.v2.step_intake()
    lab.act("queue_action", id=old["id"], op="pause")
    lab.restart()
    assert lab.rt.queue_view(status="paused")["items"][0]["attempts"] == 1
    assert lab.rt.queue_view()["counts"] == {"paused": 1}
    assert lab.act("queue_control", op="retry_failed")["retried"] == 0
    with pytest.raises(ProfileError):
        lab.act("queue_action", id=old["id"], op="retry")
    lab.act("queue_action", id=old["id"], op="resume")
    assert not await lab.rt.v2.step_intake()
    lab.act("queue_action", id=old["id"], op="retry")
    assert await lab.rt.v2.step_intake()
    assert job(lab, iid)["attempts"] == 2
    lab.act("queue_action", id=old["id"], op="cancel")
    with pytest.raises(ProfileError):
        lab.act("queue_action", id=old["id"], op="retry")
    lab.now += 3600
    assert not await lab.rt.v2.step_intake()
    assert job(lab, iid)["status"] == "cancelled"


async def test_revoking_a_paused_job_is_final(lab):
    iid = lab.add_item("先暂停后撤权")
    jid = job(lab, iid)["id"]
    lab.act("queue_action", id=jid, op="pause")
    lab.add_source(models=False, images=False)
    lab.restart()
    assert not lab.rt.queue_view(status="paused")["items"]
    assert job(lab, iid)["status"] == "revoked"
    for op in ("retry", "resume"):
        with pytest.raises(ProfileError):
            lab.act("queue_action", id=jid, op=op)
    assert not await lab.rt.v2.step_intake()


@pytest.mark.parametrize("action", ["pause", "exclude", "cancel", "revoke"])
async def test_inflight_stop_fences_result_and_restart(lab, action):
    current_rule(lab, outbound_model="local")
    iid = lab.add_item("处理期间停止")
    jid = job(lab, iid)["id"]

    async def stop(*args, **kwargs):
        if action == "exclude":
            lab.act("exclude", ids=[iid], excluded=True)
            lab.act("exclude", ids=[iid], excluded=False)
        elif action == "revoke":
            lab.add_source(models=False, images=False)
        else:
            lab.act("queue_action", id=jid, op=action)
        raise RelayAIError("超时", error_code="generation_timeout")

    lab.ai.intake_handler = stop
    assert await lab.rt.v2.step_intake()
    lab.restart()
    lab.now += 3600
    assert not await lab.rt.v2.step_intake()
    assert not lab.outbox()
    assert lab.rt.cache.latest_assessment(iid) is None


@pytest.mark.parametrize("stage", ["intake", "outbound"])
@pytest.mark.parametrize("joint_upgrade", [False, True])
@pytest.mark.parametrize("waiting", [False, True])
async def test_upgrade_fences_previous_failures_even_after_success_and_restart(lab, stage, joint_upgrade, waiting):
    current_rule(lab, outbound_model="qwen")
    iid = lab.add_item("升级前失败记录")
    if stage == "outbound":
        assert await lab.rt.v2.step_intake()
    status = "pending_" + stage if waiting else "model_unavailable"
    lab.rt.cache.update_job(job(lab, iid, stage)["id"], attempts=3, status=status)
    # Simulate the pre-2.2 on-disk schema. Opening the existing cache upgrades it in place.
    with lab.rt.cache._db(write=True) as rc:
        for col in ("review_only", "qwen_retry", "paused"):
            rc.execute("ALTER TABLE relay_evaluation_jobs DROP COLUMN " + col)
        if joint_upgrade:
            rc.execute("ALTER TABLE items DROP COLUMN scoring_version")
    lab.restart()
    assert job(lab, iid, stage)["review_only"]
    assert await getattr(lab.rt.v2, "step_" + stage)()
    assert lab.rt.cache.latest_assessment(iid, stage)["status"] == "completed"
    assert job(lab, iid, stage)["status"] == "review_only"
    lab.restart()
    for _ in range(3):
        await lab.rt.v2.tick()
    assert not lab.outbox()


@pytest.mark.parametrize("age_hours", [20, 24])
async def test_per_rule_deadline_allows_only_missing_intake_until_ttl(lab, age_hours):
    current_rule(lab, outbound_model="qwen")
    policy(lab, max_auto_age_hours=age_hours)
    iid = lab.add_item("临界时间")
    lab.ai.intake_handler = error("generation_timeout")
    assert await lab.rt.v2.step_intake()
    at = lab.rt.cache.get(iid)["at"]
    lab.now = at + age_hours * 3600 - 300
    row = lab.rt.queue_view()["items"][0]
    assert row["near_deadline"] and row["auto_deadline"] == lab.now + 300
    lab.now += 300
    lab.ai.intake_handler = None
    assert await lab.rt.v2.step_intake()
    assert job(lab, iid)["status"] == "review_only"
    assert lab.rt.cache.latest_assessment(iid)["score"] == 82
    assert not await lab.rt.v2.step_outbound()
    assert not await lab.rt.v2.step_delivery()
    other = lab.add_item("最后一次")
    lab.now += 72 * 3600
    assert not await lab.rt.v2.step_intake()
    assert lab.rt.cache.get(other) is None


async def test_delivery_skips_unready_top_twenty(lab):
    current_rule(lab, outbound_model="local")
    ids = [lab.add_item(f"延迟{n}", age=1) for n in range(21)]
    ready = lab.add_item("已就绪", age=61)
    while await lab.rt.v2.step_intake():
        pass
    while await lab.rt.v2.step_outbound():
        pass
    with lab.rt.cache._db(write=True) as rc:
        rc.execute("UPDATE relay_candidates SET priority_score=100 WHERE item_id!=?", (ready,))
    assert await lab.rt.v2.step_delivery()
    with closing(lab.db.connect()) as c:
        row = c.execute("SELECT ids FROM relay_deliveries").fetchone()
    assert json.loads(row[0]) == [ready]
    assert not await lab.rt.v2.step_delivery()
    assert all(job(lab, iid, "delivery")["status"] == "pending_delivery" for iid in ids)


async def test_backlog_pacing_is_durable_per_target_and_does_not_block_fresh(lab):
    current_rule(lab, outbound_model="local", targets=["202", "303"])
    ids = [lab.add_item(f"积压{n}") for n in range(2)]
    lab.ai.intake_handler = error("error")
    assert await lab.rt.v2.step_intake()
    lab.now += 60
    lab.ai.intake_handler = None
    assert await lab.rt.v2.step_intake()
    assert await lab.rt.v2.step_outbound()
    assert await lab.rt.v2.step_delivery()
    assert len(lab.outbox()) == 2
    assert not await lab.rt.v2.step_delivery()
    assert any(job(lab, iid, "delivery")["next_attempt_at"] == lab.now + 120 for iid in ids)
    lab.restart()
    fresh = lab.add_item("新料", age=0)
    assert await lab.rt.v2.step_intake()
    assert await lab.rt.v2.step_outbound()
    lab.now += 59
    assert not await lab.rt.v2.step_delivery()
    lab.now += 1
    assert await lab.rt.v2.step_delivery()
    assert job(lab, fresh, "delivery")["status"] == "in_outbox"
    lab.now += 59
    assert not await lab.rt.v2.step_delivery()
    lab.now += 1
    assert await lab.rt.v2.step_delivery()
    assert len(lab.outbox()) == 6
    # Delayed QQ connection: ensure two queued recovery deliveries cannot bunch up at real send time.
    first, _, live, _, second, _ = lab.outbox()
    with lab.db.transaction() as c:
        c.execute("UPDATE relay_deliveries SET attempted=? WHERE id=?", (lab.now, first["body"]))
        c.execute("UPDATE outbox SET status='sending',attempts=1 WHERE id=?", (second["id"],))
        assert defer_recovery(c, lab.settings, second, lab.now)
        assert not defer_recovery(c, lab.settings, live, lab.now)
    assert lab.outbox()[4]["next_attempt"] == lab.now + 120 and lab.outbox()[4]["attempts"] == 0


@pytest.mark.parametrize("reason", ["rule", "cancel", "threshold"])
async def test_manual_catchup_revalidates_before_queue_and_at_actual_send(lab, reason):
    rule = current_rule(lab, outbound_model="local")
    first = lab.add_item("补发一", historical=True)
    second = lab.add_item("补发二", historical=True)
    assert await lab.rt.v2.step_intake()
    assert {r["item_id"] for r in lab.rt.queue_view()["items"]} == {first, second}
    lab.act("catchup_start", rule_id=rule["id"], target="202", rule_rev=rule["rev"])
    assert await lab.rt.v2.step_catchup()
    row = lab.outbox()[0]
    assert permitted(lab.settings, lab.db, lab.rt.cache, row)
    if reason == "rule":
        policy(lab, rev=rule["rev"] + 1)
        assert not permitted(lab.settings, lab.db, lab.rt.cache, row)
    elif reason == "cancel":
        assert lab.rt.view()["catchup"]["202"]["cancellable"]
        lab.act("catchup_cancel", target="202")
        assert lab.outbox()[0]["status"] == "cancelled"
        assert not permitted(lab.settings, lab.db, lab.rt.cache, row)
    else:
        for iid in (first, second):
            lab.rt.cache.save_assessment(iid, "101", dict(stage="intake", model="qwen", category="聊天截图",
                                                        humor_score=1, score=1, status="completed"))
    lab.now += 61
    assert not await lab.rt.v2.step_catchup()
    assert len(lab.outbox()) == 1


@pytest.mark.parametrize("status", ["sent", "uncertain", "sending", "pending", "missing"])
async def test_no_retry_on_unconfirmed_or_outstanding_receipts_even_with_stale_candidate(lab, status):
    current_rule(lab, outbound_model="local")
    iid = lab.add_item("待核验")
    for _ in range(3):
        assert await lab.rt.v2.tick()
    with lab.rt.cache._db(write=True) as rc:
        rc.execute("UPDATE relay_candidates SET status='delivery_failed',target_statuses=?",
                   (json.dumps({"202": "delivery_failed"}),))
        rc.execute("UPDATE relay_evaluation_jobs SET status='delivery_failed' WHERE stage='delivery'")
    with lab.db.transaction() as c:
        if status == "missing":
            c.execute("DELETE FROM outbox")
        else:
            c.execute("UPDATE outbox SET status=?", (status,))
    jid = job(lab, iid, "delivery")["id"]
    with pytest.raises(ProfileError):
        lab.act("queue_action", id=jid, op="retry", target="202")
    assert job(lab, iid, "delivery")["status"] == "delivery_failed"


async def test_io_exception_after_media_call_is_uncertain(tmp_path):
    qq = QQ(tmp_path)
    try:
        item = await qq.collect(10)
        qq.queue(item)
        qq.client._media_call = AsyncMock(side_effect=OSError("lost after submit"))
        await qq.tick()
        await qq.tick()
        assert qq.outbox()[0]["status"] == "uncertain"
        qq.client._media_call.assert_awaited_once()
    finally:
        await qq.dispatch.close()


async def test_old_untracked_failed_assessment_seeds_for_review_only(lab):
    current_rule(lab, outbound_model="local")
    iid = lab.add_item("无队列记录的旧失败", enqueue=False)
    lab.rt.cache.save_assessment(iid, "101", {"stage": "intake", "model": "qwen", "status": "failed"})
    assert await lab.rt.v2.step_intake()
    assert job(lab, iid)["status"] == "review_only"
    assert lab.rt.cache.latest_assessment(iid)["status"] == "completed"
    assert not await lab.rt.v2.step_outbound()


async def test_rule_change_or_expiry_blocks_approved_delivery_before_qq(lab):
    rule = current_rule(lab, outbound_model="local")
    policy(lab, max_auto_age_hours=20)
    first, second = lab.add_item("临期投递"), lab.add_item("换规则")
    assert await lab.rt.v2.step_intake()
    assert await lab.rt.v2.step_outbound()
    with lab.rt.cache._db(write=True) as rc:
        rc.execute("UPDATE relay_candidates SET manual_boost=1 WHERE item_id=?", (first,))
    assert await lab.rt.v2.step_delivery()
    [out] = lab.outbox()
    assert permitted(lab.settings, lab.db, lab.rt.cache, out)
    policy(lab, rev=rule["rev"] + 1)
    assert not await lab.rt.v2.step_delivery()
    assert not permitted(lab.settings, lab.db, lab.rt.cache, out)
    policy(lab, rev=rule["rev"])
    lab.now = lab.rt.cache.get(first)["at"] + 20 * 3600
    assert not permitted(lab.settings, lab.db, lab.rt.cache, out)
    assert not await lab.rt.v2.step_delivery()
    assert len(lab.outbox()) == 1
    assert second != first


async def test_cached_work_obeys_leases_and_manual_pause(lab):
    current_rule(lab, outbound_model="qwen")
    first = lab.add_item("重复条目需要单独的入库凭证")
    assert await lab.rt.v2.step_intake()
    cache = lab.rt.cache
    source = cache.latest_assessment(first)
    copy = lab.add_item("重复条目需要单独的入库凭证")
    key = source["cache_key"]
    assert cache.lookup_assessment_cache(key, gid="101")
    old = cache.lease_jobs("intake", INTAKE_ACTIVE_STATUSES, lease_seconds=10)[0]
    lab.now += 11
    assert not cache.reuse_assessment(old, key, 1)
    current = cache.lease_jobs("intake", INTAKE_ACTIVE_STATUSES)[0]
    assert not cache.reuse_assessment(old, key, 1)
    lab.act("queue_action", id=current["id"], op="pause")
    assert not cache.reuse_assessment(current, key, 1)
    assert cache.latest_assessment(copy) is None
    lab.act("queue_action", id=current["id"], op="resume")
    assert await lab.rt.v2.step_intake()
    assert cache.latest_assessment(copy)["cached_from"] == source["id"]
    assert len(lab.ai.intake_calls) == 1
    assert not lab.outbox()


async def test_historical_score_does_not_replace_new_intake(lab):
    current_rule(lab, outbound_model="qwen")
    old = lab.add_item("同内容跨历史与实时", historical=True)
    assert await lab.rt.v2.step_intake()
    fresh = lab.add_item("同内容跨历史与实时")
    assert await lab.rt.v2.step_intake()
    assert len(lab.ai.intake_calls) == 2
    assert lab.rt.cache.latest_assessment(old)["origin"] == "history"
    assert lab.rt.cache.latest_assessment(fresh)["origin"] == "live"
    assert not lab.outbox()
