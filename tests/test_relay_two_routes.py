"""Two categories, with eligibility kept separate across history, scoring and delivery."""

import json

import pytest

from packages.core.profile_memory import ProfileError
from packages.core.relay_prompts_v2 import decode_intake_batch, decode_outbound_batch
from packages.core.relay_v2 import (
    ALL_CATEGORIES,
    DEFAULT_INTAKE_THRESHOLDS,
    DEFAULT_OUTBOUND_THRESHOLDS,
    PROMPT_VERSION,
    display_category,
    normalize_v2_config,
)
from test_relay_art import record, setup_rule
from test_relay_scoring_v22 import wire_appraisal, wire_verdict
from test_relay_v2 import lab as lab


def first(category="涩图", **fields):
    entry = wire_appraisal(**dict({"id": "1", "category": category, "is_portrait": category == "涩图",
                                   "description": "公开的成人角色摄影作品", "art_score": 85}, **fields))
    return decode_intake_batch(json.dumps({"items": [entry]}), {"1": "x"}, {"1": 1}, model="qwen")["x"]


def second(lane="art_extended", **fields):
    entry = wire_verdict(**dict({"id": "1", "is_portrait": lane == "art_extended", "score": 84}, **fields))
    return decode_outbound_batch(
        json.dumps({"items": [entry]}), {"1": "x"}, {"1": 1}, model="qwen", lane=lane,
    )["x"]


def ready(lab):
    lab.add_source()
    lab.enable_v2(independent_review=False)
    fun = lab.add_rule(outbound_model="qwen")
    art = setup_rule(lab)
    return fun, art


def history(cache):
    with cache._db() as c:
        return {
            table: [tuple(r) for r in c.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            for table in ("relay_assessments", "relay_feedback", "relay_evaluation_jobs", "relay_candidates")
        }


def test_binary_defaults_and_old_thresholds():
    assert ALL_CATEGORIES == ("屎", "涩图")
    assert DEFAULT_INTAKE_THRESHOLDS == {"屎": 50, "涩图": 50}
    assert DEFAULT_OUTBOUND_THRESHOLDS == {"屎": 75, "涩图": 70}
    cfg = normalize_v2_config({"prompt_version": "relay-v2.3", "independent_review": False,
                               "intake_thresholds": {"插画": 55, "好屎精选": 45}})
    assert cfg["prompt_version"] == PROMPT_VERSION != "relay-v2.3"
    assert cfg["independent_review"] and cfg["intake_thresholds"] == {"屎": 45, "涩图": 55}
    assert {display_category(x) for x in ("聊天记录", "怪图", "上下文截图", "动态梗图", "漫画", "原生记录")} == {"屎"}
    assert {display_category(x) for x in ("二次元插画", "成人Cosplay", "公开成人写真", "写真待核", "插画")} == {"涩图"}
    assert not any(display_category(x) for x in ("普通照片", "表情", "反应动图", "普通截图", "无法分类", ""))


def test_history_screen_pair_keeps_85_and_original_records_no_backfill(lab):
    _, rule = ready(lab)
    c = lab.rt.cache
    held = []
    for n in range(2):
        key = lab.advance_new_item("", kind="image", historical=True)
        held.append(key)
        c.save_assessment(key, "101", dict(stage="intake", category="成人Cosplay", primary_category="写真",
                           model="qwen", score=85, art_score=85, prompt_version="relay-v2.3"))
        c.save_assessment(key, "101", dict(stage="outbound", category="写真待核", primary_category="写真",
                           model="qwen", score=0, recommend=False, reason=f"无法确认公开属性 {n}",
                           prompt_version="relay-v2.3"), rule_id=rule["id"])
        c.enqueue_job(key, "101", "outbound", model="qwen", rule_id=rule["id"],
                      status="category_mismatch", skip_reason="复评分类不匹配：写真待核")
    skipped = lab.advance_new_item("", kind="image", historical=True)
    c.save_assessment(skipped, "101", dict(category="普通照片", model="qwen", score=35, reason="日常照"))
    zero = lab.advance_new_item("", kind="image", historical=True)
    c.save_assessment(zero, "101", first("屎", share_score=85))
    c.save_assessment(zero, "101", second("fun", score=0, recommend=False))
    before = history(c)
    for _ in range(2):
        lab.restart()
        assert lab.rt.view()["categories"] == {"屎": ["屎"], "涩图": ["涩图"]}
        for offset in (0, 1):
            page = lab.rt.items(category="涩图", review_status="pending", limit=1, offset=offset)
            assert page["total"] == 2
            [row] = page["items"]
            assert row["id"] == held[1 - offset]
            assert row["display_category"] == "涩图" and row["review_status"] == "pending"
            assert row["review_reason"] == row["queue"]["skip_reason"] == f"无法确认公开属性 {1 - offset}"
            assert row["intake"]["score"] == 85 and row["outbound"]["score"] == 0
            assert "divergence" not in row
        [skipped_row] = lab.rt.items(review_status="skipped")["items"]
        assert skipped_row["id"] == skipped and skipped_row["display_category"] == ""
        [low] = lab.rt.items(divergence="high")["items"]
        assert low["id"] == zero and low["divergence"] == -85
        assert lab.rt.items(outbound_max=0)["total"] == 1
        assert lab.rt.catchup_preview(rule["id"])["count"] == 0
        assert history(lab.rt.cache) == before
    assert not lab.ai.intake_calls and not lab.ai.outbound_calls and not lab.outbox()


@pytest.mark.parametrize("where", ["intake", "outbound"])
async def test_hold_wins_over_a_high_score_and_cannot_be_promoted(lab, where):
    fun, art = ready(lab)
    key = lab.advance_new_item("", kind="image")
    reason = "无法确认公开属性"
    lab.ai.intake_fn = lambda *_: first(review_status="pending" if where == "intake" else "", reason=reason)
    lab.ai.outbound_fn = lambda *_: second(review_status="pending", score=98, recommend=True, reason=reason)
    assert await lab.rt.v2.step_intake()
    assert bool(await lab.rt.v2.step_outbound()) == (where == "outbound")
    assert not await lab.rt.v2.step_delivery()
    assert not lab.outbox()
    assert not lab.rt.cache.allows_selection(key, art)
    assert not lab.rt.cache.allows_selection(key, fun)
    assert lab.rt.catchup_preview(art["id"])["count"] == 0
    assert lab.rt.catchup_preview(fun["id"])["count"] == 0
    candidate = record(lab, art, key)
    assert candidate["status"] == "review_pending"
    [row] = lab.rt.review_queue()["items"]
    assert row["review_status"] == "pending" and row["display_category"] == "涩图"
    assert row["review_reason"] == reason and row["intake_score"] == 85
    assert any(j["review_status"] == "pending" for j in lab.rt.cache.queue_summary()["items"])
    with pytest.raises(ProfileError):
        lab.act("preview", ids=[key], targets=["303"])
    with pytest.raises(ProfileError):
        lab.act("manual_decision", item_id=key, rule_id=art["id"], decision="approve_send",
                candidate_version=candidate["candidate_version"])
    lab.act("feedback", item_id=key, signal="wrong_category", corrected_category="屎")
    assert lab.rt.items(category="屎", review_status="pending")["total"] == 1
    assert lab.rt.items(category="涩图")["total"] == 0
    assert not lab.rt.cache.allows_selection(key, fun)
    assert not lab.outbox()


@pytest.mark.parametrize("label,expected", [("屎", "202"), ("涩图", "303")])
async def test_only_one_lane_receives_approved_content_and_hints_stay_private(lab, label, expected):
    fun, art = ready(lab)
    key = lab.advance_new_item("", kind="image")
    lab.ai.intake_fn = lambda *_: first(label)
    lane = "art_extended" if label == "涩图" else "fun"
    lab.ai.outbound_fn = lambda *_: second(lane)
    assert await lab.rt.v2.step_intake()
    assert await lab.rt.v2.step_outbound()
    assert not await lab.rt.v2.step_outbound()
    [call] = lab.ai.outbound_calls
    assert call["lane"] == lane and call["intake_hints"] is None
    assert record(lab, art if label == "涩图" else fun, key)["status"] == "pending_delivery"
    assert await lab.rt.v2.step_delivery()
    [sent] = lab.outbox()
    assert str(sent["target_id"]) == expected
    assert not await lab.rt.v2.step_delivery()


@pytest.mark.parametrize("reaction,ambiguous", [(True, False), (False, True), (False, False)])
async def test_declined_content_never_leaks_into_either_lane(lab, reaction, ambiguous):
    ready(lab)
    key = lab.advance_new_item("", kind="image")
    state = "pending" if ambiguous else "skipped"
    def verdict(*_):
        result = first("" if (ambiguous or reaction) else "屎", review_status=state, is_reaction=reaction,
                       share_score=91, reason="表情" if reaction else "不适合分享")
        if reaction:
            result["samples"] = {"reaction_check": "confirmed"}
        return result
    lab.ai.intake_fn = verdict
    assert await lab.rt.v2.step_intake()
    assert not await lab.rt.v2.step_outbound()
    assert not await lab.rt.v2.step_delivery()
    [row] = lab.rt.items(archived_only=reaction, review_status=state)["items"]
    assert row["id"] == key and row["display_category"] == ""
    if reaction:
        assert row["intake"]["score"] == 91
    assert not lab.rt.cache.allows_selection(key)
    assert not lab.ai.outbound_calls and not lab.outbox()


async def test_mixed_manual_rechecks_use_their_first_category_and_never_send(lab):
    ready(lab)
    keys = [lab.advance_new_item("", kind="image", historical=True) for _ in range(2)]
    for key, label in zip(keys, ("屎", "涩图")):
        lab.rt.cache.save_assessment(key, "101", first(label))
    lab.act("rescore", ids=keys, stage="outbound", model="qwen")
    lab.ai.outbound_fn = lambda row, m: second("fun" if row["id"] == keys[0] else "art_extended")
    assert await lab.rt.v2.step_outbound()
    assert await lab.rt.v2.step_outbound()
    assert {call["lane"]: call["ids"] for call in lab.ai.outbound_calls} == {
        "fun": keys[:1], "art_extended": keys[1:],
    }
    assert not await lab.rt.v2.step_delivery()
    assert not lab.outbox()


@pytest.mark.parametrize("mixed", [False, True])
def test_prior_photo_label_and_private_holds_cannot_be_overruled_on_restart(lab, mixed):
    lab.add_source()
    lab.enable_v2()
    rule = setup_rule(lab, portraits=False, albums=False)
    key = lab.advance_new_item("", kind="image")
    cache = lab.rt.cache
    if mixed:
        cache.save_assessment(key, "101", first(is_portrait=False))
        cache.save_assessment(key, "101", second("art"), rule_id=rule["id"])
    review = dict(status="scored", at=lab.now, views=1, category="艺术创作", score=85, reason="角色写真")
    if mixed:
        review.update(category="涩图", is_portrait=True, review_status="pending", context_required=False,
                      is_reaction=False, reason="待核实公开性")
    assert cache.save_review(cache.get(key), review, lambda: True)
    for _ in range(2):
        [row] = lab.rt.items(review_status="pending", category="涩图")["items"]
        assert row["review_reason"] and row["review"] == review
        assert not lab.rt.cache.allows_selection(key, rule)
        assert not lab.rt.cache.allows_selection(key)
        assert lab.rt.catchup_preview(rule["id"])["count"] == 0
        with pytest.raises(ProfileError):
            lab.act("preview", ids=[key], targets=["303"])
        lab.restart()
    assert not lab.outbox()


async def test_orphan_second_stage_and_cached_recommendation_cannot_send(lab):
    fun, _ = ready(lab)
    key = lab.advance_new_item("缺少初评的测试")
    cache = lab.rt.cache
    cache.enqueue_job(key, "101", "outbound", rule_id=fun["id"], model="qwen", status="pending_outbound")
    assert await lab.rt.v2.step_outbound()
    assert not lab.ai.outbound_calls and record(lab, fun, key)["status"] == "review_only"
    result = second("fun")
    aid = cache.save_assessment(key, "101", result, rule_id=fun["id"])
    cache.upsert_candidate(key, "101", fun["id"], status="pending_delivery", outbound_assessment_id=aid)
    assert not cache.allows_selection(key, fun)
    assert lab.rt.catchup_preview(fun["id"])["count"] == 0
    await lab.rt.v2.step_delivery()
    assert not lab.outbox()


def test_no_image_no_portrait_approval():
    item = wire_appraisal(id="1", category="涩图", is_portrait=True)
    response = decode_intake_batch(json.dumps({"items": [item]}), {"1": "a"}, {"1": 0}, model="gpt")
    assert not response["a"]["category"] and response["a"]["review_status"] == "pending"
    out = decode_outbound_batch(json.dumps({"items": [wire_verdict(id="1", score=91, is_portrait=True)]}),
                                {"1": "a"}, {"1": 0}, model="gpt", lane="art_extended")
    assert not out["a"]["recommend"] and out["a"]["review_status"] == "pending"
