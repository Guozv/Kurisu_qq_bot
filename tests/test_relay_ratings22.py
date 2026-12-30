"""Regression checks for per-item, non-billable ratings and truthful relay statistics."""

import pytest

from packages.core.relay_stages.delivery import sync_delivery_statuses
from test_relay_v2 import lab as lab


def score(category="聊天截图", value=81, model="qwen", **kwargs):
    return dict(
        model=model,
        status="completed",
        category=category,
        score=value,
        description="独特的离谱素材",
        tags=["奇怪"],
        **kwargs,
    )


async def test_same_content_cache_has_local_records_and_no_second_invoice(lab):
    lab.add_source()
    lab.enable_v2()
    rule = lab.add_rule(outbound_model="qwen")
    c = lab.rt.cache
    originals = []
    for i in range(2):
        iid = lab.advance_new_item("重复转发但需要自己的分数")
        assert await lab.rt.v2.step_intake()
        assert await lab.rt.v2.step_outbound()
        for stage in ("intake", "outbound"):
            row = c.latest_assessment(iid, stage)
            assert row and row["item_id"] == iid and row["score"] >= 75
            if not i:
                originals.append(row["id"])
            else:
                assert row["cached_from"] in originals and row["id"] not in originals
                assert row["input_tokens"] is None and row["output_tokens"] is None
                if stage == "outbound":
                    assert row["rule_id"] == rule["id"]
        with c._db() as db:
            pair = db.execute(
                "SELECT intake_assessment_id,outbound_assessment_id FROM relay_candidates "
                "WHERE item_id=? AND rule_id=?",
                (iid, rule["id"]),
            ).fetchone()
            assert list(pair) == [c.latest_assessment(iid, s)["id"] for s in ("intake", "outbound")]
    assert len(lab.ai.intake_calls) == len(lab.ai.outbound_calls) == 1
    with c._db() as db:
        assert tuple(
            db.execute("SELECT sum(requests),sum(cache_hits) FROM relay_model_usage").fetchone()
        ) == (2, 2)
    assert c.funnel_stats()["intake_passed"] == 2
    assert lab.rt.items()["items"][0]["intake"]["cached_from"]
    lab.act("feedback", item_id=iid, signal="like")
    with c._db() as db:
        assert db.execute("SELECT intake_score,sample_summary FROM relay_feedback").fetchone()[
            "sample_summary"
        ]


def test_feedback_before_rating_repaired_after_commit_and_scoped(lab):
    lab.add_source()
    lab.enable_v2()
    item = lab.advance_new_item("等评分")
    lab.act("feedback", item_id=item, signal="like")
    cache = lab.rt.cache
    cache.save_assessment(item, "101", score())
    cache.save_assessment(item, "101", score(stage="outbound", value=94))
    with cache._db() as db:
        f = db.execute("SELECT * FROM relay_feedback WHERE active=1").fetchone()
        assert (f["sample_summary"], f["intake_score"], f["outbound_score"]) == ("独特的离谱素材", 81, 94)
    prefs = lab.rt.prefs
    assert "独特的离谱素材" in prefs.retrieve_examples(gid="101", lane="fun")
    assert "独特的离谱素材" not in prefs.retrieve_examples(gid="101", lane="art")
    assert "独特的离谱素材" not in prefs.retrieve_examples(gid="102")
    prefs.record(item_id=item, gid="101", signal="wrong_category", corrected_category="二次元插画")
    assert "独特的离谱素材" not in prefs.retrieve_examples(gid="101", lane="fun")
    assert "独特的离谱素材" in prefs.retrieve_examples(gid="101", lane="art")
    lab.now += 72 * 3600
    assert "独特的离谱素材" not in prefs.retrieve_examples(gid="101", lane="art")


def test_latest_valid_ratings_survive_failed_rescore_and_compare_is_deterministic(lab):
    lab.add_source()
    c = lab.rt.cache
    item = lab.advance_new_item()
    for value in (42, 87):
        c.save_assessment(item, "101", score(value=value))
        c.save_assessment(item, "101", score(model="gpt", stage="outbound", value=value + 5))
    c.save_assessment(item, "101", dict(stage="intake", status="invalid_output", error="bad"))
    c.save_assessment(item, "101", dict(stage="outbound", status="failed", error="timeout"))
    ui = lab.rt.items(failed_only=True)["items"][0]
    assert ui["intake"]["score"] == 87 and ui["outbound"]["score"] == 92
    assert ui["intake"]["last_error"] == "bad" and ui["outbound"]["last_error"] == "timeout"
    assert c.latest_assessment(item, "outbound")["status"] == "failed"
    assert c.compare_stats()["qwen_avg"] == 87
    assert c.compare_stats()["gpt_avg"] == 92
    assert c.compare_stats()["paired_count"] == 1
    assert c.funnel_stats()["intake_completed"] == 1


def test_funnel_never_counts_rejected_or_history_as_passed(lab):
    lab.add_source()
    c = lab.rt.cache
    for status in ["intake_below", "category_mismatch", "missing_context", "excluded", "review_only"]:
        item = lab.advance_new_item(status, historical=status == "review_only")
        aid = c.save_assessment(item, "101", score())
        c.upsert_candidate(item, "101", "r", status=status, intake_assessment_id=aid)
    assert c.funnel_stats()["intake_pass_rate"] == 0
    assert c.funnel_stats()["intake_completed"] == 4
    c.enqueue_job(item, "101", "outbound", rule_id="manual:outbound:qwen", status="pending_outbound")
    assert c.funnel_stats()["intake_passed"] == 0


@pytest.mark.parametrize("receipt,expected", [("10101", "sent"), ("", "delivery_uncertain")])
async def test_receipt_replaces_pending_explanation(lab, receipt, expected):
    lab.add_source()
    lab.enable_v2()
    lab.add_rule(outbound_model="local")
    item = lab.advance_new_item("回执")
    await lab.rt.v2.step_intake()
    await lab.rt.v2.step_outbound()
    assert await lab.rt.v2.step_delivery()
    with lab.db.transaction() as db:
        db.execute("UPDATE outbox SET status='sent'")
        db.execute("UPDATE relay_deliveries SET receipt=?", (receipt,))
    sync_delivery_statuses(lab.db, lab.rt.cache, lab.rt.key)
    assert sync_delivery_statuses(lab.db, lab.rt.cache, lab.rt.key) == 0
    with lab.rt.cache._db() as c:
        rows = c.execute(
            "SELECT status,skip_reason FROM relay_candidates WHERE item_id=?", (item,)
        ).fetchall()
        assert rows and all(r[0] == expected and "等待发送回执" not in r[1] for r in rows)
        assert not c.execute(
            "SELECT 1 FROM relay_evaluation_jobs WHERE skip_reason LIKE '%等待发送回执%'"
        ).fetchone()


def test_existing_cache_hit_and_early_vote_repaired_once_without_auto_approval(lab):
    lab.add_source()
    lab.enable_v2()
    first = lab.advance_new_item("同一份素材")
    old = lab.rt.cache.save_assessment(first, "101", score(), cache_key="old-key")
    copy = lab.advance_new_item("同一份素材")
    lab.act("feedback", item_id=copy, signal="like")
    lab.rt.cache.enqueue_job(copy, "101", "intake", model="qwen", status="category_mismatch")
    lab.add_source(gid="102")
    foreign = lab.advance_new_item("同一份素材", gid="102")
    lab.rt.cache.enqueue_job(foreign, "102", "intake", model="qwen", status="category_mismatch")
    with lab.rt.cache._db(write=True) as db:
        db.execute("DELETE FROM relay_ratings_upgrade")
    for _ in range(2):
        lab.restart()
        c = lab.rt.cache
        with c._db() as db:
            assert (
                db.execute("SELECT count(*) FROM relay_assessments WHERE item_id=?", (copy,)).fetchone()[0]
                == 1
            )
            assert (
                db.execute("SELECT count(*) FROM relay_assessments WHERE item_id=?", (foreign,)).fetchone()[0]
                == 0
            )
            assert db.execute("SELECT count(*) FROM relay_candidates").fetchone()[0] == 0
            assert (
                db.execute("SELECT count(*) FROM relay_evaluation_jobs WHERE stage!='intake'").fetchone()[0]
                == 0
            )
        assert not lab.outbox()
        assert not c.latest_assessment(copy)
        recovered = c.latest_assessment(copy, valid_only=True)
        assert recovered["origin"] == "repair" and recovered["cached_from"] == old
        assert not recovered["cache_key"] and recovered["recommend"] is None
        assert "独特的离谱素材" in lab.rt.prefs.retrieve_examples(gid="101")
        assert "独特的离谱素材" not in lab.rt.prefs.retrieve_examples(gid="102")


def test_text_similarity_and_scope_for_preference_samples(lab):
    lab.add_source()
    prefs = lab.rt.prefs
    for desc in ("抽象通知奇闻", "小猫画画", "贴纸测试", "宝宝巴士"):
        item = lab.advance_new_item(desc)
        prefs.record(item_id=item, gid="101", signal="like", category="聊天截图", sample_summary=desc)
    ctx = prefs.retrieve_examples(gid="101", lane="fun", descriptions=["不要错过抽象通知"])
    assert "抽象通知奇闻" in ctx and "小猫画画" not in ctx
    assert "抽象通知奇闻" not in prefs.retrieve_examples(gid="101", lane="art")
    assert ctx.count("- 喜欢") == 2


async def test_cancelled_source_and_input_change_never_use_a_stale_cache_entry(lab):
    lab.add_source()
    lab.enable_v2()
    lab.add_rule(outbound_model="qwen")
    lab.advance_new_item("原文")
    await lab.rt.v2.step_intake()
    lab.ai.evaluation_identity = lambda _: "different-model"
    lab.advance_new_item("原文")
    await lab.rt.v2.step_intake()
    assert len(lab.ai.intake_calls) == 2
    lab.add_source("102")
    lab.advance_new_item("原文", gid="102")
    await lab.rt.v2.step_intake()
    assert len(lab.ai.intake_calls) == 3


async def test_manual_review_cannot_supply_an_automatic_credential(lab):
    lab.add_source()
    lab.enable_v2(independent_review=True)
    rule = lab.add_rule(outbound_model="qwen")
    c = lab.rt.cache
    item_id = lab.advance_new_item("有人工分析但没有独立出库结论")
    await lab.rt.v2.step_intake()
    c.save_assessment(
        item_id, "101", score(value=96, stage="outbound", recommend=True),
        rule_id="manual:outbound:qwen", cache_key="reserved",
    )
    assert not c.lookup_assessment_cache("reserved", gid="101")
    with c._db() as conn:
        job = dict(conn.execute("SELECT * FROM relay_evaluation_jobs WHERE stage='outbound'").fetchone())
        cand = dict(conn.execute("SELECT * FROM relay_candidates WHERE item_id=?", (item_id,)).fetchone())
    assert c.reuse_assessment(job, "reserved", 1) is None
    assert not c.latest_assessment(item_id, "outbound", rule_id=rule["id"])
    assert lab.rt.v2._verify_delivery_credential(cand, c.get(item_id), rule, lab.rt.view()["v2"])
    assert not lab.outbox()
