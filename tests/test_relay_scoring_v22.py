"""Offline V2.2 scoring, pre-upgrade routing and complementary projections."""

import copy
import io
import json
from pathlib import Path

import pytest
from PIL import Image

from packages.core import document_text
from packages.core.relay_ai import _RULES, _decode, _sample_positions
from packages.core.relay_frames import sample_frames
from packages.core.relay_prompts_v2 import build_intake_request, build_outbound_request
from packages.core.relay_review import review_request
from packages.core.relay_v2 import (
    FUN_STANDARD, LEGACY_FUN_STANDARDS, PROMPT_VERSION, SHARE_CATEGORIES, build_cache_key,
    category_matches_lane, default_v2_config, intake_threshold_for, normalize_v2_config,
    outbound_threshold_for, primary_score_for, validate_intake_assessment,
)
from test_relay_ai import env as env, item
from test_relay_frames import _animation
from test_relay_v2 import lab as lab


def appraisal(**kwargs):
    return dict(dict(category="怪图", description="荒唐场面", share_score=83, art_score=94, quality_score=80,
                     context_required=False, context_reason="", tags=["离谱"], reason="有槽点", confidence=0.8),
                **kwargs)


def wire_appraisal(**kwargs):
    """Current model response; appraisal() above also covers historical labels."""
    return appraisal(**dict(dict(category="屎", review_status="", is_portrait=False, is_reaction=False), **kwargs))


def wire_verdict(**kwargs):
    return dict(dict(score=81, recommend=True, reason="值得转发", confidence=0.9,
                     review_status="", is_portrait=False, is_reaction=False), **kwargs)


def test_new_taxonomy_and_legacy_scores():
    cfg = default_v2_config()
    assert not category_matches_lane("反应动图", "fun", context_required=True)
    assert normalize_v2_config({"prompt_version": "relay-v2.1"})["prompt_version"] == PROMPT_VERSION
    for cat in SHARE_CATEGORIES:
        assert category_matches_lane(cat, "fun") and not category_matches_lane(cat, "art")
        assert intake_threshold_for(cat, "fun", cfg) == 50
        assert outbound_threshold_for(cat, "fun", cfg) == 75
        verdict = _decode(json.dumps(dict(ids=[1], category=cat, score=90, reason="值得吐槽")),
                          {1: ("i", "image", True)})
        assert verdict["ids"] == ["i"]
    assert intake_threshold_for("二次元插画", "art", cfg) == 50
    assert outbound_threshold_for("二次元插画", "art", cfg) == 70
    score = validate_intake_assessment(appraisal(), model="qwen")
    assert score["score"] == score["share_score"] == 83
    assert primary_score_for(score, "art") == 94
    assert primary_score_for(dict(humor_score=80, share_score=0), "fun") == 0
    assert primary_score_for(dict(humor_score=80, share_score=None), "fun") == 80
    for fields in ({"share_score": 101}, {"share_score": False}, {"share_score": -1},
                   {"share_score": None, "humor_score": 95}, {"humor_score": 10}):
        with pytest.raises(ValueError):
            validate_intake_assessment(appraisal(**fields), model="gpt")
    fields = appraisal(humor_score=61)
    fields.pop("share_score")
    assert validate_intake_assessment(fields, model="gpt")["score"] == 61


def test_all_review_paths_and_default_copy_use_share_criteria(env):
    row = item(1, "", image=True)
    prompts = [_RULES["blind"], _RULES["fun"]]
    for builder in (build_intake_request, build_outbound_request, review_request):
        kwargs = {} if builder is review_request else {"model": "gpt"}
        call, messages, fmt, *_ = builder(env, env.cache, [row], image_ocr=False, **kwargs)
        prompts.append(messages[0]["content"])
        if builder is build_intake_request:
            required = fmt["json_schema"]["schema"]["properties"]["items"]["items"]["required"]
            assert "share_score" in required and "humor_score" not in required
        if builder is review_request:
            assert call.decode(json.dumps({"1": {"score": 86, "tag": "怪图"}}))[row["id"]]["category"] == "屎"
    for prompt in prompts:
        for term in ("有槽点就搬", "不要求笑点", "分享欲", "上下文完整", "主人偏好", "不固定加权",
                     "奇葩新闻", "尴尬名场面", "额度提醒", "匿名关联讨论"):
            assert term in prompt
        assert "笑点完整" not in prompt
    assert FUN_STANDARD in Path("services/admin_web/static/relay/shared.js").read_text()


def test_migrate_only_exact_default_and_preserve_revision_and_consent(lab):
    lab.add_source()
    lab.enable_v2()
    rule = lab.add_rule()
    cfg = lab.db.get_state("relay", lab.rt.key)
    cfg["v2"]["prompt_version"] = "relay-v2.1"
    expected = copy.deepcopy(cfg)
    expected["v2"]["prompt_version"] = PROMPT_VERSION
    for n, standard in enumerate(LEGACY_FUN_STANDARDS):
        for lane, value in (("fun", standard), ("art", standard), ("fun", standard + "只看本校")):
            key = f"{lane}{n}-{len(value)}"
            row = dict(rule, id=key, standard=value, lane=lane, image_ocr=False, gpt_images=False)
            cfg["rules"][key] = row
            expected["rules"][key] = dict(row, standard=FUN_STANDARD if lane == "fun" and value == standard else value)
    lab.db.set_state("relay", lab.rt.key, cfg)
    for _ in range(2):
        lab.restart()
        assert lab.db.get_state("relay", lab.rt.key) == expected


def test_multiple_images_fit_once_and_reveal_complementary_views(env, monkeypatch, lab):
    monkeypatch.setattr(document_text, "_ocr", lambda *_: pytest.fail("OCR disabled"))
    row = item(1, "", image=True)
    images = [f"private{i}" for i in range(1, 10)]
    row["nodes"][0]["images"] = images.copy()
    extra = item(2, "", image=True)
    lab.add_source()
    iid = lab.add_item("", kind="image")
    for builder, stage, expected in (
        (build_intake_request, "intake", [1, 3, 5, 7, 9]),
        (build_outbound_request, "outbound", [2, 4, 5, 6, 8]),
    ):
        env.cache.image.reset_mock()
        call, messages, _, keys, rejected, views = builder(
            env, env.cache, [row, extra], model="qwen", image_ocr=False, preview_limit=9,
        )
        assert views == 5 and not rejected and keys == {"1": row["id"]}
        assert [i.args[1] for i in env.cache.image.call_args_list] == [images[i - 1] for i in expected]
        assert call.payload["items"][0]["sample_positions"] == expected
        assert row["nodes"][0]["images"] == images
        assert sum(p["type"] == "image_url" for p in messages[1]["content"]) == 5
        assert "private1" not in str(call.payload)
        raw = wire_appraisal() if stage == "intake" else wire_verdict(score=84)
        rated = call.decode(json.dumps({"items": [dict(raw, id="1")]}))[row["id"]]
        assert rated["samples"]["positions"] == expected
        assert sum(v["count"] for v in rated["samples"]["views"]) == 5
        assert lab.rt.cache.save_assessment(iid, "101", rated, views=views)
        assert lab.rt.cache.latest_assessment(iid, stage)["samples"] == rated["samples"]
        assert lab.rt.items()["items"][0][stage]["samples"] == rated["samples"]
    assert lab.rt.items()["items"][0]["intake"]["share_score"] == 83


def test_complement_uses_actual_intake_budget_and_isolates_cache():
    for total in range(1, 30):
        for initial in range(1, 6):
            first = _sample_positions(total, initial)
            previous = sorted(i + 1 for i in first)
            for limit in range(1, 6):
                second = _sample_positions(total, limit, complementary=True, previous=previous)
                assert len(second) == min(limit, total)
                assert len(second | first) == min(total, initial + limit)
    keys = dict(stage="outbound", content_fp="fp", model="qwen")
    assert build_cache_key(**keys, intake_positions=[1, 9]) != build_cache_key(**keys, intake_positions=[1, 5, 9])


def test_animation_complements_and_panel_budget(env):
    with _animation([(n * 20, 0, 0) for n in range(9)]) as source:
        first = sample_frames(source, 4)
        second = sample_frames(source, 4, complementary=True)
        assert len({frame.getpixel((0, 0)) for frame in first + second}) == 8
    tall = io.BytesIO()
    Image.new("RGB", (440, 2000), "white").save(tall, "PNG")
    anim = io.BytesIO()
    with _animation(["red", "green", "blue"]) as source:
        source.save(anim, "GIF", save_all=True)
    env.cache.image.side_effect = lambda gid, key: ({"a": anim, "b": tall}[key].getvalue(), "")
    row = item(1, "", image=True)
    row["nodes"][0]["images"] = ["a", "b"]
    for builder in (build_intake_request, build_outbound_request):
        call, messages, _, _, _, views = builder(env, env.cache, [row], model="gpt", image_ocr=False)
        assert views == 5
        node = call.payload["items"][0]["nodes"][0]
        assert node["animation_frames"] == [[1, 2, 3]] and node["panels"] == [[4, 5]]
        assert len(messages[1]["content"]) == 11


@pytest.mark.parametrize("category", ["普通日常", "普通照片", "普通截图", "壁纸", "二次元插画", "无法分类"])
async def test_context_flag_does_not_make_wrong_category_eligible(lab, category):
    assert not category_matches_lane(category, "fun", context_required=True)
    lab.add_source()
    lab.enable_v2()
    lab.add_rule()
    iid = lab.advance_new_item("", kind="image", context_required=True)
    lab.ai.intake_fn = lambda r, m: validate_intake_assessment(
        appraisal(category=category, context_required=True, share_score=100), model=m,
    )
    await lab.rt.v2.step_intake()
    assert [(j["stage"], j["status"]) for j in lab.job_statuses(iid)] == [("intake", "category_mismatch")]
    assert not await lab.rt.v2.step_context()
    assert not lab.ai.outbound_calls and not lab.outbox()


@pytest.mark.parametrize("category", ["通知截图", "文书截图", "额度提醒"])
async def test_context_disabled_veto_even_if_model_omits_flag(lab, category):
    lab.add_source()
    lab.enable_v2()
    rule = lab.add_rule()
    cfg = lab.db.get_state("relay", lab.rt.key)
    cfg["rules"][rule["id"]]["context_enabled"] = False
    lab.db.set_state("relay", lab.rt.key, cfg)
    iid = lab.advance_new_item("", kind="image")
    lab.ai.intake_fn = lambda r, m: validate_intake_assessment(appraisal(category=category), model=m)
    await lab.rt.v2.step_intake()
    assert lab.rt.cache.get(iid)["context_required"]
    assert [j["status"] for j in lab.job_statuses(iid)] == ["missing_context"]
    assert not lab.ai.outbound_calls and not lab.outbox()


async def test_newly_identified_context_during_outbound_cannot_send(lab):
    lab.add_source()
    lab.enable_v2()
    lab.add_rule()
    iid = lab.advance_new_item("", kind="image")
    lab.ai.outbound_fn = lambda r, m: dict(stage="outbound", model=m, category="文书截图", score=99, recommend=True)
    await lab.rt.v2.step_intake()
    await lab.rt.v2.step_outbound()
    assert lab.rt.cache.get(iid)["context_required"]
    assert "missing_context" in {j["status"] for j in lab.job_statuses(iid)}
    assert not await lab.rt.v2.step_delivery()
    assert not lab.outbox()


async def test_upgrade_keeps_approved_delivery_and_history_but_blocks_old_auto_routes(lab):
    lab.add_source()
    lab.enable_v2()
    rule = lab.add_rule()
    approved = lab.advance_new_item("已通过复评")
    await lab.rt.v2.step_intake()
    await lab.rt.v2.step_outbound()
    pending = lab.advance_new_item("旧版待复评")
    await lab.rt.v2.step_intake()
    unscored = lab.advance_new_item("旧版待初评")
    cache = lab.rt.cache
    # Simulate a V2.1 cache, without advancing time or changing source/rule revisions.
    with cache._db(write=True) as c:
        c.execute("UPDATE relay_assessments SET prompt_version='relay-v2.1'")
        c.execute("ALTER TABLE items DROP COLUMN scoring_version")
        c.execute("ALTER TABLE relay_assessments DROP COLUMN share_score")
        c.execute("ALTER TABLE relay_assessments DROP COLUMN samples")
    for _ in range(2):
        lab.restart()
        lab.rt.v2.startup_sync()
        assert lab.rt.cache.get(approved)["legacy_material"]
        assert lab.rt.cache.latest_assessment(approved)["legacy"]
        assert lab.rt.cache.latest_assessment(approved)["share_score"] is None
        assert primary_score_for(lab.rt.cache.latest_assessment(approved), "fun") == 85
        assert "review_only" in {j["status"] for j in lab.job_statuses(pending)}
        assert "pending_delivery" in {j["status"] for j in lab.job_statuses(approved)}
        assert not await lab.rt.v2.step_outbound()
    assert await lab.rt.v2.step_intake()
    assert lab.ai.intake_calls[-1]["ids"] == [unscored]
    assert [j["status"] for j in lab.job_statuses(unscored)] == ["review_only"]
    jobs = {j["item_id"]: j for j in lab.rt.queue_view()["items"]}
    assert jobs[unscored]["review_only"] and not jobs[unscored].get("auto_deadline")
    assert not await lab.rt.v2.step_intake()
    assert await lab.rt.v2.step_delivery()
    assert [json.loads(d["ids"]) for d in lab.outbox()] == [[approved]]
    assert not await lab.rt.v2.step_delivery()
    assert lab.rt.view()["rules"][0]["rev"] == rule["rev"]
    new = lab.advance_new_item("新版待初评")
    assert not lab.rt.cache.get(new).get("legacy_material")
    assert await lab.rt.v2.step_intake()
    assert "pending_outbound" in {j["status"] for j in lab.job_statuses(new)}


async def test_context_can_only_be_sent_with_same_live_anonymous_attachment(lab):
    lab.add_source()
    lab.enable_v2()
    rule = lab.add_rule()
    iid = lab.advance_new_item("", kind="image")
    lab.ai.intake_fn = lambda r, m: validate_intake_assessment(appraisal(category="文书截图"), model=m)
    await lab.rt.v2.step_intake()

    async def discussion(*args, **kwargs):
        return {"author": "群友 A", "before": [{"speaker": "群友 B", "text": "看这份文书", "mid": "42"}], "after": []}

    assert await lab.rt.v2._resolve_context(discussion)
    assert "mid" not in lab.rt.cache.get(iid)["context"]["before"][0]
    assert await lab.rt.v2.step_outbound()
    assert "pending_delivery" in {j["status"] for j in lab.job_statuses(iid)}
    item = lab.rt.cache.get(iid)
    assert not lab.rt.v2._verify_delivery_credential({}, item, rule, default_v2_config())
    assert lab.rt.catchup_preview(rule["id"], "202")["count"] == 1
    lab.act("catchup_start", rule_id=rule["id"], rule_rev=rule["rev"], target="202")
    replacement = await discussion()
    replacement["before"][0]["text"] = "另一份讨论"
    assert lab.rt.cache.attach_context(item, replacement)
    assert lab.rt.catchup_preview(rule["id"], "202")["count"] == 0
    await lab.rt.v2.step_catchup()
    assert not lab.outbox()
    assert not await lab.rt.v2.step_delivery()
    assert not lab.outbox()
    assert {j["status"] for j in lab.job_statuses(iid) if j["stage"] == "delivery"} == {"missing_context"}
    lab.now += 1801
    assert "关联讨论" in lab.rt.v2._verify_delivery_credential({}, lab.rt.cache.get(iid), rule, default_v2_config())


async def test_context_required_cache_hit_keeps_the_veto_and_view_metadata(lab):
    lab.add_source()
    lab.enable_v2()
    lab.add_rule(outbound_model="qwen")
    lab.ai.intake_fn = lambda row, model: {
        "model": model, "stage": "intake", "score": 92, "share_score": 92,
        "category": "文书截图", "context_required": True,
        "status": "completed", "samples": {"positions": [0, 2, 4]},
    }
    original = lab.advance_new_item("同一内容的文书")
    await lab.rt.v2.step_intake()
    copy = lab.advance_new_item("同一内容的文书")
    await lab.rt.v2.step_intake()
    assert len(lab.ai.intake_calls) == 1
    rating = lab.rt.cache.latest_assessment(copy)
    assert rating["cached_from"] == lab.rt.cache.latest_assessment(original)["id"]
    assert rating["share_score"] == 92 and rating["samples"]["positions"] == [0, 2, 4]
    assert lab.rt.cache.get(copy).get("context_required")
    assert not lab.outbox()


@pytest.mark.parametrize("from_migration", [True, False])
def test_manual_preview_rejects_bare_legacy_context_screenshot(lab, from_migration):
    from packages.core.profile_memory import ProfileError

    lab.add_source()
    lab.enable_v2()
    lab.add_rule(outbound_model="qwen")
    iid = lab.advance_new_item("", kind="image")
    cache = lab.rt.cache
    review = {"score": 90, "category": "上下文截图", "reason": "需要上下文", "at": lab.now, "views": 1, "status": "scored"}
    if from_migration:
        with cache._db(write=True) as db:
            db.execute("INSERT INTO reviews(item_id, owner, body) VALUES(?,?,?)", (iid, cache.owner, json.dumps(review)))
        lab.restart()
    else:
        assert cache.save_review(cache.get(iid), review, lambda: True)
    assert lab.rt.cache.get(iid)["context_required"]
    with pytest.raises(ProfileError, match="关联讨论"):
        lab.act("preview", ids=[iid], targets=["202"])
    assert not lab.outbox()


def test_same_content_with_different_reference_and_kind_has_a_distinct_key():
    from packages.core.relay_v2 import build_cache_key

    args = dict(content_fp="same", stage="intake", model="qwen")
    plain = build_cache_key(**args, kind="image")
    assert plain != build_cache_key(**args, kind="image", context_required=True)
    assert plain != build_cache_key(**args, kind="forward")
