"""Recent item reviews are isolated from both comparison history and all delivery queues."""

import pytest

from packages.core.profile_memory import ProfileError
from packages.core.relay_reassessment import (
    comparison_allowed,
    comparison_view,
    lease_comparison,
    start_reassessment,
    start_recent_review,
)
from packages.core.relay_stages.reassessment import step_reassessment
from test_admin_management import client, env as env, login
from test_relay_reassessment import rejected
from test_relay_retry22 import policy
from test_relay_two_routes import first, history, ready, second
from test_relay_v2 import lab as lab


def recent(lab, **options):
    return comparison_view(lab.rt, recent=True, **options)


def delivery(lab, key, receipt):
    with lab.db.transaction() as c:
        c.execute(
            """INSERT INTO relay_deliveries(scope,id,ids,receipt) VALUES (?,?,json_array(?),?)""",
            (lab.rt.key, key, key, receipt),
        )


async def finish(lab):
    lab.ai.intake_fn = lambda *_: first("屎", share_score=82, description="本轮新评分说明")
    lab.ai.outbound_fn = lambda *_: second("fun", score=79)
    for _ in range(210):
        if not await step_reassessment(lab.rt.v2):
            return
    pytest.fail("review did not drain")


async def test_receipted_sent_items_reviewed_once_without_delivery_or_replacing_origin(lab):
    ready(lab)
    old = rejected(lab)
    sent = rejected(lab, "sent", age=56)
    delivery(lab, sent, "ok")
    unknown = rejected(lab, "sent", age=55)
    delivery(lab, unknown, "")
    assert start_reassessment(lab.rt, "reject")
    await finish(lab)
    original = comparison_view(lab.rt)
    assert original["total"] == 1 and original["items"][0]["id"] == old
    lab.now += 1
    other = rejected(lab, age=40)
    older = rejected(lab, age=86555)
    archived = rejected(lab, age=50)
    lab.rt.cache.archive_reaction_item(archived)
    lab.rt.cache.exclude(rejected(lab, age=41), True)
    for status in ("waiting_manual", "pending_delivery", "revoked", "cancelled", "delivery_uncertain"):
        rejected(lab, status, age=45)
    baseline = history(lab.rt.cache)
    assert start_recent_review(lab.rt, "recent")
    assert not start_recent_review(lab.rt, "recent")
    assert comparison_view(lab.rt) == original
    assert [r["id"] for r in recent(lab)["items"]] == [other, sent, old, older]
    assert not recent(lab)["batch"]["include_archived"]
    assert not recent(lab)["batch"]["reviewed"]
    await finish(lab)
    lab.restart()
    page = recent(lab, recommended=True)
    assert page["total"] == page["batch"]["completed"] == page["batch"]["recommended"] == 4
    assert [r["id"] for r in page["items"] if r["sent"]] == [sent]
    assert all(r["new_intake"]["score"] == 82 and r["new_outbound"]["score"] == 79 for r in page["items"])
    assert all(not {"uid", "mid", "rules", "lease", "payload"}.intersection(row) for row in page["items"])
    assert comparison_view(lab.rt) == original
    assert history(lab.rt.cache) == baseline
    assert not lab.outbox()
    assert all(v["model"] == "qwen" for v in lab.ai.intake_calls + lab.ai.outbound_calls)
    lab.rt.capture.napcat.call.assert_not_awaited()


def test_freeze_exact_last_hundred_uses_library_order_and_does_not_expand(lab):
    ready(lab)
    policy(lab, image_ocr=False)
    keys = [
        rejected(lab, "category_mismatch", age=120 - i // 2) if i in (18, 29, 60)
        else lab.add_item(str(i), age=120 - i // 2) for i in range(108)
    ]
    with lab.rt.cache._db(write=True) as c:
        c.execute("UPDATE relay_evaluation_jobs SET skip_reason='本地安全检查未通过：privacy'")
    lab.rt.cache.exclude(keys[-5], True)
    lab.rt.cache.archive_reaction_item(keys[-3])
    assert start_recent_review(lab.rt, "sample")
    lab.advance_new_item("later")
    pages = [recent(lab, offset=n, limit=20) for n in range(0, 100, 20)]
    assert all(p["total"] == p["batch"]["total"] == 100 for p in pages)
    expected = [i for i in reversed(keys) if i not in (keys[-5], keys[-3])][:100]
    assert [r["id"] for p in pages for r in p["items"]] == expected
    assert comparison_view(lab.rt)["batch"] is None
    with pytest.raises(ProfileError):
        start_recent_review(lab.rt, "over", limit=101)


async def test_recent_rechecks_only_legacy_image_ocr_holds_under_current_policy(lab):
    ready(lab)
    picture = rejected(lab, "category_mismatch")
    rejected(lab, "category_mismatch", kind="forward")
    other = rejected(lab, "category_mismatch")
    with lab.rt.cache._db(write=True) as c:
        c.execute("UPDATE relay_evaluation_jobs SET skip_reason='本地安全检查未通过：privacy'")
        c.execute("UPDATE relay_evaluation_jobs SET skip_reason='本地安全检查未通过：media' WHERE item_id=?", (other,))
    baseline = history(lab.rt.cache)
    policy(lab, image_ocr=True)
    assert start_recent_review(lab.rt, "strict")
    assert not recent(lab)["total"]
    policy(lab, image_ocr=False)
    assert start_reassessment(lab.rt, "ordinary")
    assert not comparison_view(lab.rt)["total"]
    lab.now += 1
    assert start_recent_review(lab.rt, "explicit")
    assert [r["id"] for r in recent(lab)["items"]] == [picture]
    leased = lease_comparison(lab.rt.cache, 3)
    assert comparison_allowed(lab.rt, leased)
    cfg = lab.db.get_state("relay", lab.rt.key)
    next(iter(cfg["rules"].values()))["image_ocr"] = True
    lab.db.set_state("relay", lab.rt.key, cfg)
    assert not comparison_allowed(lab.rt, leased)
    policy(lab, image_ocr=False)
    lab.now += 301
    await finish(lab)
    assert recent(lab)["batch"]["recommended"] == 1
    assert history(lab.rt.cache) == baseline
    assert not lab.outbox()


async def test_only_explicit_current_batch_feedback_counts_as_reviewed_and_uses_review_score(lab):
    ready(lab)
    a, b = rejected(lab), rejected(lab)
    lab.act("feedback", item_id=a, signal="dislike")
    assert start_recent_review(lab.rt, "editor")
    assert not recent(lab)["batch"]["reviewed"]
    with pytest.raises(ProfileError):
        lab.act("feedback", item_id=a, recent_batch="editor", signal="like")
    await finish(lab)
    base = history(lab.rt.cache)
    for opts in (
        dict(signal="exclude"),
        dict(signal="wrong_category", corrected_category="屎"),
        dict(signal="like", manual_score=88),
        dict(signal="manual_score"),
        dict(signal="like", note="unexpected"),
    ):
        with pytest.raises(ProfileError):
            lab.act("feedback", item_id=a, recent_batch="editor", **opts)
    assert history(lab.rt.cache) == base
    data = dict(item_id=a, recent_batch="editor", signal="like", operation_id="one-operation")
    lab.rt.action("feedback", data)
    lab.rt.action("feedback", data)
    lab.act("feedback", item_id=a, recent_batch="editor", signal="manual_score", manual_score=0)
    by_id = {r["id"]: r for r in recent(lab)["items"]}
    assert by_id[a]["reviewed"] and by_id[a]["signal"] == "like" and by_id[a]["manual_score"] == 0
    assert recent(lab)["batch"]["reviewed"] == 1
    filtered = recent(lab, unrated=True, recommended=True)
    assert filtered["total"] == 1 and filtered["items"][0]["id"] == b
    with lab.rt.cache._db() as c:
        votes = c.execute(
            "SELECT signal,intake_score,outbound_score FROM relay_feedback WHERE active=1"
        ).fetchall()
        assert {tuple(row) for row in votes} == {("like", 82, 79), ("manual_score", 82, 79)}
        assert c.execute("SELECT count(*) FROM relay_recent_votes").fetchone()[0] == 2
    assert "人工0分" in lab.rt.prefs.retrieve_examples(gid="101")
    assert not lab.outbox()
    lab.now += 1
    assert start_recent_review(lab.rt, "next")
    assert not recent(lab)["batch"]["reviewed"]
    with pytest.raises(ProfileError):
        lab.act("feedback", item_id=a, recent_batch="editor", signal="like")
    lab.rt.cache.recall("101", lab.rt.cache.get(a)["mid"])
    assert recent(lab)["total"] == 1
    with lab.rt.cache._db() as c:
        assert not c.execute("SELECT 1 FROM relay_recent_votes").fetchone()


def test_review_rechecks_permissions_and_receipts_after_lease(lab):
    ready(lab)
    sent = rejected(lab, "sent")
    delivery(lab, sent, "ok")
    assert start_recent_review(lab.rt, "review")
    jobs = lease_comparison(lab.rt.cache, 4)
    assert len(jobs) == 1 and comparison_allowed(lab.rt, jobs)
    with lab.db.transaction() as c:
        c.execute("UPDATE relay_deliveries SET receipt=NULL")
    assert not comparison_allowed(lab.rt, jobs)
    lab.add_source(images=False)
    assert recent(lab)["total"] == 0
    assert not comparison_allowed(lab.rt, jobs)


async def test_review_api_auth_and_empty_read_only(env):
    async with client(env) as c:
        urls = [root + "/workspace/relay/recent-review" for root in ("/api", "/console/api")]
        for url in urls:
            assert (await c.get(url)).status_code == 401
        await login(c)
        for url in urls:
            assert (await c.get(url + "?unrated=true")).json() == {"batch": None, "total": 0, "items": []}
            assert (await c.get(url + "?limit=90")).status_code == 422
            assert (await c.post(url)).status_code >= 400
