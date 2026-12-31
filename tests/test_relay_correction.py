"""Owner corrections use real SQLite state and mocked models/transport only."""

import json
import uuid

import pytest

from packages.core.profile_memory import ProfileError
from packages.core.relay_cache import RelayCache, TTL
from packages.core.relay_delivery import permitted
from packages.platform.read_view import read_view
from test_relay_retry22 import current_rule, job, lab as lab


def correct(lab, key, decision):
    return lab.act("correct_reaction", item_id=key, decision=decision)


def score(cache, key, *, reaction=False, check="", stage="intake", **changes):
    values = dict(
        stage=stage, score=88, share_score=88, category="" if reaction else "屎",
        model="qwen", prompt_version="relay-v2.6", is_reaction=reaction,
        review_status="skipped" if reaction else "", samples={"reaction_check": check} if check else {},
    )
    return cache.save_assessment(key, "101", values | changes, cache_key="sample-key")


@pytest.mark.parametrize("decision,category", [("fun", "屎"), ("art", "涩图")])
def test_restored_archive_survives_expiry_and_restart_without_authorizing_send(lab, decision, category):
    rule = current_rule(lab)
    key = lab.add_item("", kind="image", img_count=1)
    cache = lab.rt.cache
    original = cache.get(key)
    score(cache, key, reaction=True, check="confirmed")
    assert cache.archive_existing_reaction_stickers() == 1
    before = cache.latest_assessment(key)
    lab.now += TTL + 5
    cache.prune()
    assert lab.rt.items(archived_only=True)["total"] == 1
    result = correct(lab, key, decision)
    assert result["correction"] == decision and "无法撤回" in result["message"]
    lab.restart()
    lab.rt.v2.startup_sync()
    cache = lab.rt.cache
    cache.prune()
    assert not cache.archive_reaction_item(key)
    assert not cache.archive_existing_reaction_stickers()
    assert cache.latest_assessment(key) == before
    assert cache.stats()["count"] == 1 and cache.stats()["archived_count"] == 0
    assert not lab.rt.items(archived_only=True)["items"]
    token = read_view.set(True)
    try:
        [restored] = lab.rt.items(category=category, queue_status="review_only")["items"]
    finally:
        read_view.reset(token)
    assert restored["review_only"] and restored["reaction_corrected"] and not restored["archived"]
    assert restored["archive_reason"] == "reaction" and restored["correction"] == decision
    assert restored["intake"]["reaction_check"] == "confirmed" and restored["intake"]["score"] == 88
    assert restored["at"] == original["at"] and restored["nodes"] == original["nodes"]
    assert cache.image(101, restored["nodes"][0]["images"][0])
    assert cache.get(key)["archived"] and not cache.allows_selection(key)
    assert not lab.rt.catchup_preview(rule["id"])["count"]
    with pytest.raises(ProfileError):
        lab.act("preview", ids=[key], targets=["202"])
    assert not lab.outbox()
    correct(lab, key, "reaction")
    assert lab.rt.items(archived_only=True)["items"][0]["correction"] == "reaction"
    assert not lab.rt.items()["items"]


@pytest.mark.parametrize("decision", ["fun", "art", "reaction"])
async def test_correction_stops_pending_and_fences_inflight_jobs(lab, decision):
    rule = current_rule(lab, outbound_model="local")
    key = lab.add_item("尚未发送")
    assert await lab.rt.v2.step_intake()
    assert await lab.rt.v2.step_outbound()
    assert await lab.rt.v2.step_delivery()
    [pending] = lab.outbox()
    assert permitted(lab.settings, lab.db, lab.rt.cache, pending)
    original = lab.rt.cache.latest_assessment(key)
    correct(lab, key, decision)
    assert lab.outbox()[0]["status"] == "cancelled"
    assert not permitted(lab.settings, lab.db, lab.rt.cache, pending)
    assert not lab.rt.cache.allows_selection(key, rule)
    assert job(lab, key, "delivery")["review_only"]
    assert lab.rt.cache.latest_assessment(key) == original
    lab.restart()
    assert not await lab.rt.v2.step_delivery()
    assert not lab.rt.catchup_preview(rule["id"])["count"]
    assert len(lab.outbox()) == 1


@pytest.mark.parametrize("status,attempted,expected", [
    ("sending", False, "cancelled"), ("sending", True, "sending"),
    ("sent", True, "sent"), ("uncertain", True, "uncertain"),
])
def test_receipts_and_started_sends_are_never_rewritten(lab, status, attempted, expected):
    current_rule(lab)
    iid = lab.add_item("已确认的发送", enqueue=False)
    preview = lab.act("preview", ids=[iid], targets=["202"])
    lab.act("send", token=preview["token"])
    receipt = "ack" if status == "sent" else ""
    with lab.db.transaction() as c:
        c.execute("UPDATE outbox SET status=?", (status,))
        c.execute("UPDATE relay_deliveries SET attempted=?,receipt=?", (lab.now if attempted else None, receipt))
    correct(lab, iid, "reaction")
    assert lab.outbox()[0]["status"] == expected
    with lab.db.transaction() as c:
        assert c.execute("SELECT receipt FROM relay_deliveries").fetchone()[0] == receipt
    assert lab.rt.items(archived_only=True)["items"][0]["deliveries"][0]["status"] == expected


def test_owner_scope_exact_match_cache_copies_and_cleanup(lab):
    current_rule(lab)
    lab.add_source("102")
    original = lab.add_item("相同原件", enqueue=False)
    copy = lab.add_item("相同原件", enqueue=False)
    other = lab.add_item("相同原件", gid="102", enqueue=False)
    unequal = lab.add_item("不同原件", enqueue=False)
    cache = lab.rt.cache
    score(cache, original)
    assert cache.lookup_assessment_cache("sample-key", gid="101")
    correct(lab, copy, "fun")
    assert not cache.lookup_assessment_cache("sample-key", gid="101")
    assert cache.reaction_correction(cache.get(original)) == "fun"
    assert not cache.reaction_correction(cache.get(other))
    assert not cache.reaction_correction(cache.get(unequal))
    assert not cache.reaction_correction({"gid": "101"})
    second = RelayCache(lab.settings.model_copy(update={"owner_qq": 808}), clock=lambda: lab.now)
    assert not second.reaction_correction(cache.get(copy))
    correct(lab, copy, "art")
    assert cache.reaction_correction(cache.get(original)) == "art"
    cache.delete(copy)
    assert not cache.reaction_correction(cache.get(original))
    assert cache.lookup_assessment_cache("sample-key", gid="101")


def test_nothing_can_reenable_excluded_or_pending_items(lab):
    current_rule(lab)
    key = lab.add_item("待核")
    score(lab.rt.cache, key, review_status="pending", stage="outbound", check="disputed")
    lab.act("exclude", ids=[key], excluded=True)
    correct(lab, key, "art")
    [item] = lab.rt.items(review_status="pending", excluded_only=True)["items"]
    assert item["excluded"] and item["outbound"]["reaction_check"] == "disputed"
    lab.act("exclude", ids=[key], excluded=False)
    assert not lab.rt.cache.allows_selection(key)
    assert lab.rt.cache.latest_assessment(key, "outbound")["reaction_check"] == "disputed"
    with pytest.raises(ProfileError):
        lab.act("preview", ids=[key], targets=["202"])


def test_validation_replay_history_and_revocation(lab):
    current_rule(lab)
    iid = lab.add_item("正文勿存放在纠正记录")
    args = dict(operation_id=uuid.uuid4().hex, item_id=iid, decision="art", confirmed=True)
    for changes in ({"confirmed": False}, {"decision": "unknown"}, {"item_id": "missing"}):
        with pytest.raises(ProfileError):
            lab.rt.action("correct_reaction", args | changes)
    result = lab.rt.action("correct_reaction", args)
    assert lab.rt.action("correct_reaction", args) == result
    with pytest.raises(ProfileError):
        lab.rt.action("correct_reaction", args | {"decision": "fun"})
    correct(lab, iid, "fun")
    with lab.rt.cache._db() as c:
        history = [dict(r) for r in c.execute("SELECT * FROM relay_reaction_corrections ORDER BY rowid")]
    assert [r["decision"] for r in history] == ["art", "fun"]
    assert "正文" not in json.dumps(history, ensure_ascii=False)
    src = lab.rt.source(101)
    lab.act("source", gid="101", enabled=False, models=False, images=False, rev=src["rev"])
    with pytest.raises(ProfileError):
        correct(lab, iid, "reaction")
    assert lab.rt.cache.reaction_correction(lab.rt.cache.get(iid)) == "fun"
    lab.now += TTL + 1
    lab.rt.cache.prune()
    with lab.rt.cache._db() as c:
        assert not c.execute("SELECT 1 FROM relay_reaction_corrections").fetchone()


@pytest.mark.parametrize("check,archived", [
    ("confirmed", True), ("disputed", False), ("unavailable", False), ("", False),
])
def test_boot_requires_confirmed_qwen_reaction(lab, check, archived):
    iid = lab.add_item("独立复核")
    score(lab.rt.cache, iid, reaction=True, check=check)
    lab.restart()
    lab.rt.v2.startup_sync()
    assert lab.rt.cache.get(iid)["archived"] is archived
    assert not lab.rt.cache.archive_existing_reaction_stickers()


def test_correcting_a_cached_copy_blocks_transactional_reuse_and_stale_writes(lab):
    current_rule(lab)
    cache = lab.rt.cache
    key = lab.add_item("原件", enqueue=False)
    original = score(cache, key)
    copy = lab.add_item("原件")
    [job_copy] = cache.lease_jobs("intake", ("pending_intake",), lease_owner="one")
    assert cache.reuse_assessment(job_copy, "sample-key", 1)["cached_from"] == original
    pending = lab.add_item("原件")
    [leased] = cache.lease_jobs("intake", ("pending_intake",), lease_owner="two")
    assert leased["item_id"] == pending
    assert cache.lookup_assessment_cache("sample-key", gid="101")
    correct(lab, copy, "fun")
    assert not cache.reuse_assessment(leased, "sample-key", 1)
    assert not cache.update_leased_job(job_copy, status="pending_delivery")
    assert not cache.archive_reaction_item(pending)
    assert not cache.get(pending)["archived"]
    assert not lab.outbox()


async def test_rule_review_and_picks_show_the_same_lock(lab):
    rule = current_rule(lab, outbound_model="manual")
    key = lab.add_item("手审测试")
    assert await lab.rt.v2.step_intake()
    [pending] = lab.rt.review_queue()["items"]
    with lab.db.transaction() as c:
        c.execute("INSERT INTO relay_decisions VALUES(?,?,?,?,?,?,?,?)", (
            lab.rt.key, "classic", "101", lab.now, rule["id"], json.dumps([key]),
            json.dumps({"ids": [key], "category": "屎"}), "trial",
        ))
    correct(lab, key, "art")
    [review] = lab.rt.review_queue()["items"]
    assert review["item"]["correction"] == "art" and review["item"]["review_only"]
    [pick] = lab.rt.view()["picks"]
    assert pick["items"][0]["correction"] == "art" and pick["items"][0]["review_only"]
    with pytest.raises(ProfileError):
        lab.act("manual_decision", item_id=key, rule_id=rule["id"], rule_rev=rule["rev"],
                targets=["202"], candidate_version=pending["candidate_version"], decision="approve_send")
    assert not await lab.rt.v2.step_delivery()


async def test_stale_preview_and_scheduled_catchup_cannot_send_after_correction(lab):
    rule = current_rule(lab)
    key = lab.add_item("已有预览", enqueue=False)
    score(lab.rt.cache, key)
    preview = lab.act("preview", ids=[key], targets=["202"])
    assert lab.rt.catchup_preview(rule["id"])["count"] == 1
    lab.act("catchup_start", rule_id=rule["id"], rule_rev=rule["rev"], target="202")
    correct(lab, key, "fun")
    assert lab.rt.catchup_preview(rule["id"])["count"] == 0
    assert not lab.db.get_state("relay_catchup_v2", lab.rt.key)["202"]["active"]
    assert not await lab.rt.v2.step_catchup()
    with pytest.raises(ProfileError):
        lab.act("send", token=preview["token"])
    assert not lab.outbox()


@pytest.mark.parametrize("decision,allowed", [("fun", True), ("reaction", False), ("art", False)])
def test_a_separate_exact_copy_still_requires_a_matching_real_verdict(lab, decision, allowed):
    rule = current_rule(lab)
    first = lab.add_item("同一原件", enqueue=False)
    other = lab.add_item("同一原件", enqueue=False)
    score(lab.rt.cache, other)
    correct(lab, first, decision)
    assert lab.rt.cache.allows_selection(other, rule) is allowed
    assert lab.rt.cache.allows_selection(other) is allowed
    assert lab.rt.catchup_preview(rule["id"])["count"] == int(allowed)
    assert not lab.rt.cache.allows_selection(first, rule)


def test_new_dispute_wins_over_legacy_reaction_at_restart(lab):
    key = lab.add_item("", kind="image", img_count=1)
    cache = lab.rt.cache
    assert cache.save_review(
        cache.get(key),
        dict(category="反应表情", score=8, reason="过去误判", at=lab.now, views=1, status="scored"),
        lambda: True,
    )
    score(cache, key, check="disputed", review_status="pending")
    lab.restart()
    lab.rt.v2.startup_sync()
    assert not lab.rt.cache.get(key)["archived"]
    assert lab.rt.items(review_status="pending")["items"][0]["intake"]["reaction_check"] == "disputed"
