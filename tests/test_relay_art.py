"""Art is an explicit, independent opt-in. All model and QQ requests are offline."""

import json

import pytest

from packages.core.profile_memory import ProfileError
from packages.core.relay_art import (
    ART_STANDARD,
    ILLUSTRATION_STANDARD,
    PENDING_PORTRAIT,
    PORTRAIT_CATEGORIES,
    accepts_art_item,
    is_art_album,
)
from packages.core.relay_prompts_v2 import build_intake_request, build_outbound_request
from packages.core.relay_v2 import (
    PROMPT_VERSION,
    category_matches_lane,
    normalize_v2_config,
    validate_intake_assessment,
    validate_outbound_assessment,
)
from test_relay_ai import env as env, item
from test_relay_retry22 import lab as lab, job
from test_relay_scoring_v22 import appraisal


def setup_rule(lab, portraits=True, albums=True, model="qwen", standard=ILLUSTRATION_STANDARD):
    state = lab.db.get_state("relay", lab.rt.key)
    state["blind"] = dict(model="qwen")
    lab.db.set_state("relay", lab.rt.key, state)
    raw = dict(
        name="作品",
        sources=["101"],
        targets=["303"],
        lane="art",
        model="qwen",
        outbound_model=model,
        enabled=True,
        rev=0,
        threshold=70,
        intake_threshold=50,
        hourly=6,
        delay=60,
        image_ocr=False,
        gpt_images=False,
        standard=standard,
        art_portraits=portraits,
        art_albums=albums,
    )
    lab.act("rule", rule=raw)
    lab.now += 125
    return next(r for r in lab.rt.view()["rules"] if r["lane"] == "art")


def photo(**changes):
    return appraisal(
        **dict(
            dict(
                category="普通照片",
                description="一组有完整妆造和影棚布光的角色写真",
                tags=["写真", "Cosplay"],
                art_score=85,
                share_score=0,
            ),
            **changes,
        )
    )


def mocks(lab, raw, *, cat="成人Cosplay", final=81, recommend=True):
    async def first(model, rows, allowed, **kw):
        return {r["id"]: validate_intake_assessment(raw, model=model) for r in rows}, {}, {}

    async def second(model, rows, allowed, **kw):
        result = dict(category=cat, score=final, recommend=recommend, reason="主题明确", confidence=0.9)
        return {r["id"]: validate_outbound_assessment(result, model=model) for r in rows}, {}, {}

    lab.ai.intake_handler = first
    lab.ai.outbound_handler = second


def record(lab, rule, iid):
    with lab.rt.cache._db() as c:
        row = c.execute(
            "select * from relay_candidates where item_id=? and rule_id=?", (iid, rule["id"])
        ).fetchone()
        return dict(row) if row else {}


def album(title=""):
    return item(
        1,
        "",
        nodes=[dict(speaker="f:one", text=title, images=["x"]), dict(speaker="f:two", text="", images=["y"])],
    )


@pytest.mark.parametrize(
    "title", ["", "《春日花事》", "标题：海边的风\n摄影：小桥", "by Alice", "摄影：A_Studio"]
)
def test_album_shape_allows_one_or_more_pictures(title):
    row = album(title)
    assert is_art_album(row)
    assert not accepts_art_item({"kinds": ["image", "forward"]}, row)
    assert accepts_art_item({"art_portraits": True, "art_albums": True, "kinds": ["image", "forward"]}, row)
    assert not is_art_album(dict(row, context_required=True))
    assert not is_art_album(dict(row, incomplete=True))
    assert not is_art_album(dict(row, excluded=True))
    assert not is_art_album(dict(row, archived=True))
    assert is_art_album(dict(row, nodes=row["nodes"][:1]))
    assert not is_art_album(dict(row, nodes=[dict(speaker="f:one", text="无图", images=[])]))


@pytest.mark.parametrize(
    "caption",
    [
        "发我一份",
        "这是啥啊？",
        "摄影：请加群",
        "作者:@群友",
        "https://example.org",
        "《图集》\n这是我同学",
        "by somebody\n我也想要",
    ],
)
def test_free_form_conversations_are_eligible_for_visual_review(caption):
    assert is_art_album(album(caption))


def test_rule_opt_in_preserves_custom_scope_and_versions(lab):
    assert normalize_v2_config({"prompt_version": "relay-v2.2"})["prompt_version"] == PROMPT_VERSION
    explicit = setup_rule(lab)
    assert explicit["standard"] == ART_STANDARD
    assert explicit["kinds"] == ["image", "forward"]
    assert explicit["intake_threshold"] == 50 and explicit["threshold"] == 70
    assert not explicit["image_ocr"] and not explicit["gpt_images"]
    with pytest.raises(ProfileError):
        lab.act("rule", rule=dict(explicit, art_portraits="true"))
    with pytest.raises(ProfileError):
        lab.act("rule", rule=dict(explicit, art_portraits=False))
    lab.act("rule", rule=dict(explicit, art_portraits=False, art_albums=False))
    narrow = lab.rt.view()["rules"][0]
    assert narrow["kinds"] == ["image"] and narrow["standard"] == ILLUSTRATION_STANDARD
    lab.act("rule", rule=dict(narrow, art_portraits=True, standard="只看舞台主题"))
    assert lab.rt.view()["rules"][0]["standard"] == "只看舞台主题"


def test_weak_tags_never_approve_a_personal_photo_or_override_context():
    raw = validate_intake_assessment(photo(), model="qwen")
    assert raw["category"] == "普通照片"
    explicit = photo(category="成人Cosplay", description="造型创作，不是生活随拍")
    assert validate_intake_assessment(explicit, model="qwen")["category"] == "成人Cosplay"
    assert raw["art_score"] == 85 and raw["share_score"] == 0
    assert not category_matches_lane(PENDING_PORTRAIT, "art", rule={"art_portraits": True})
    assert not category_matches_lane(PENDING_PORTRAIT, "fun")
    for tag in ("涩图", "漂亮", "艺术", "人像"):
        raw = photo(description="生活随拍", tags=[tag], art_score=98)
        assert validate_intake_assessment(raw, model="qwen")["category"] == "普通照片"
    for cat in ("聊天截图", "反应表情", "普通截图", "反应动图"):
        raw = photo(category=cat, art_subject="成人Cosplay")
        assert validate_intake_assessment(raw, model="qwen")["category"] == cat
    with pytest.raises(ValueError):
        validate_intake_assessment(photo(art_subject="not-a-subject"), model="qwen")


@pytest.mark.parametrize("category", PORTRAIT_CATEGORIES)
def test_art_subject_review_schema_and_positive_verdict(env, category):
    row = album("标题：影棚作品")
    call, msg, fmt, keys, bad, views = build_intake_request(
        env, env.cache, [row], image_ocr=False, model="qwen"
    )
    assert keys and not bad and views == 2
    fields = fmt["json_schema"]["schema"]["properties"]["items"]["items"]
    assert "art_subject" not in fields["properties"] and "is_portrait" in fields["required"]
    assert set(fields["properties"]["category"]["enum"]) == {"", "屎", "涩图"}
    raw = photo(id="1", category="涩图", is_portrait=True, review_status="", is_reaction=False,
                description=f"公开创作的{category}")
    result = call.decode(json.dumps({"items": [raw]}))[row["id"]]
    assert result["category"] == "涩图" and result["score"] == 85 and result["is_portrait"]
    call, msg, fmt, keys, bad, views = build_outbound_request(
        env, env.cache, [row], image_ocr=False, model="qwen", lane="art_extended", standard=ART_STANDARD
    )
    assert not bad and len(keys) == 1 and views == 2
    assert call.payload["rule"]["lane"] == "art" and "仅评非露骨的二次元插画" not in msg[0]["content"]
    properties = fmt["json_schema"]["schema"]["properties"]["items"]["items"]["properties"]
    assert "art_subject" not in properties and "category" not in properties
    final = dict(id="1", is_portrait=True, is_reaction=False, score=91, recommend=True,
                 reason="影棚摄影作品", confidence=0.95, review_status="")
    for bad in [dict(final, category=category), dict(final, art_subject=category), dict(final, is_portrait=None)]:
        with pytest.raises(ValueError):
            call.decode(json.dumps({"items": [bad]}))
    for review, expected in [("pending", False), ("skipped", False), ("", True)]:
        entry = dict(final, review_status=review)
        verdict = call.decode(json.dumps({"items": [entry]}))[row["id"]]
        assert verdict["category"] == "涩图" and verdict["recommend"] is expected
    for lane, material in [("art", row), ("art_extended", item(1, "无图"))]:
        bad_call, *_ = build_outbound_request(
            env, env.cache, [material], image_ocr=False, model="qwen", lane=lane
        )
        assert bad_call is None


@pytest.mark.parametrize(
    "kind,text,n", [("image", "", 1), ("image", "", 3), ("forward", "", 3), ("forward", "作者：测试", 2),
                      ("forward", "今天画了这个，喜欢吗？", 1)]
)
async def test_approved_photo_routes_only_to_art_after_independent_approval(lab, kind, text, n):
    lab.add_rule(targets=["202"], outbound_model="qwen")
    rule = setup_rule(lab)
    mocks(lab, photo(art_subject="成人Cosplay"))
    iid = lab.add_item(text, kind=kind, img_count=n)
    assert await lab.rt.v2.step_intake()
    assert record(lab, rule, iid)["status"] == "pending_outbound"
    assert not lab.outbox()
    assert await lab.rt.v2.step_outbound()
    assert record(lab, rule, iid)["status"] == "pending_delivery"
    assert await lab.rt.v2.step_delivery()
    assert len(lab.outbox()) == 1 and lab.outbox()[0]["target_id"] == 303
    assert not await lab.rt.v2.step_delivery()


@pytest.mark.parametrize(
    "subject,score,status",
    [
        ("普通照片", 95, "category_mismatch"),
        (PENDING_PORTRAIT, 95, "review_pending"),
        ("成人Cosplay", 69, "outbound_below"),
        ("公开成人写真", 70, "pending_delivery"),
    ],
)
async def test_final_type_and_score_are_required(lab, subject, score, status):
    rule = setup_rule(lab)
    mocks(lab, photo(art_score=50, art_subject="成人Cosplay"), cat=subject, final=score)
    iid = lab.add_item("", kind="image", img_count=1)
    assert await lab.rt.v2.step_intake()
    assert await lab.rt.v2.step_outbound()
    assert record(lab, rule, iid)["status"] == status
    assert not lab.outbox()


@pytest.mark.parametrize(
    "case", ["closed", "low", "context", "dialogue", "album_off", "history", "ordinary", "local"]
)
async def test_art_scope_never_bypasses_guards(lab, case):
    setup_rule(
        lab,
        portraits=case != "closed",
        albums=case not in ("closed", "album_off"),
        model="local" if case == "local" else "qwen",
    )
    raw = photo(art_score=49 if case == "low" else 90, context_required=case == "context")
    if case == "ordinary":
        raw.update(description="随手拍的路边", tags=["生活照"])
    elif case == "dialogue":
        raw.update(category="合并转发")
    elif case != "local":
        raw.update(art_subject="成人Cosplay")
    mocks(lab, raw)
    iid = lab.add_item(
        "我不想分享" if case == "dialogue" else "",
        kind="forward" if case in ("dialogue", "album_off") else "image",
        img_count=3,
        historical=case == "history",
    )
    assert await lab.rt.v2.step_intake()
    await lab.rt.v2.step_outbound()
    await lab.rt.v2.step_delivery()
    assert not lab.outbox() and not lab.ai.outbound_calls
    assert job(lab, iid)["status"] != "sent"


async def test_historical_manual_rescore_is_idempotent_and_visible_but_cannot_send(lab):
    setup_rule(lab)
    mocks(lab, photo(art_subject="成人Cosplay"))
    iid = lab.add_item("", kind="image", img_count=2, historical=True, enqueue=False)
    rule_id = "manual:intake:qwen:test"
    for _ in range(2):
        jid = lab.rt.cache.enqueue_job(
            iid, "101", "intake", rule_id=rule_id, model="qwen", source_kind="manual"
        )
    assert await lab.rt.v2.step_intake(seed=False)
    assert lab.rt.items(intake_origin="manual")["items"][0]["intake"]["art_score"] == 85
    assert lab.rt.items(intake_origin="live")["total"] == 0
    assert lab.rt.cache.latest_assessment(iid, "intake", rule_id="") is None
    assert not await lab.rt.v2.step_outbound()
    assert not await lab.rt.v2.step_delivery()
    assert not lab.outbox()
    assert not record(lab, lab.rt.view()["rules"][0], iid)
    lab.restart()
    assert lab.rt.cache.enqueue_job(iid, "101", "intake", rule_id=rule_id, model="qwen") == jid
    assert not await lab.rt.v2.step_intake(seed=False)
    assert len(lab.ai.intake_calls) == 1 and lab.ai.intake_calls[0]["model"] == "qwen"


@pytest.mark.parametrize("category", ["反应表情", "通知截图"])
async def test_art_review_cannot_change_archive_or_context_on_restart(lab, category):
    setup_rule(lab)
    mocks(lab, photo(category=category))
    iid = lab.add_item("", kind="image", img_count=1, historical=True, enqueue=False)
    lab.rt.cache.enqueue_job(
        iid, "101", "intake", rule_id="manual:intake:qwen:preview", model="qwen", source_kind="manual"
    )
    assert await lab.rt.v2.step_intake(seed=False)
    lab.restart()
    lab.rt.cache.archive_existing_reaction_stickers()
    item_after = lab.rt.cache.get(iid)
    assert not item_after.get("archived") and not item_after.get("context_required")
    assert not lab.outbox()
    assert lab.rt.items(intake_origin="manual")["total"] == 1


async def test_art_rule_disabled_in_flight_cannot_dispatch_approved_album(lab):
    rule = setup_rule(lab)
    mocks(lab, photo(art_subject="成人Cosplay"))
    iid = lab.add_item("", kind="forward", img_count=3)
    assert await lab.rt.v2.step_intake()
    assert await lab.rt.v2.step_outbound()
    candidate = record(lab, rule, iid)
    assert candidate["status"] == "pending_delivery"
    old_material = lab.rt.cache.get(iid)
    narrowed = dict(rule, art_albums=False, kinds=["image"])
    assert lab.rt.v2._verify_delivery_credential(candidate, old_material, narrowed, lab.rt.view()["v2"])
    lab.act("rule", rule=narrowed)
    await lab.rt.v2.step_delivery()
    assert not lab.outbox()


def test_unconfirmed_subject_cannot_become_an_approval_or_hit_the_old_cache():
    high = photo(category="普通日常", art_subject="二次元插画", description="完整人物绘画", tags=["插画"])
    assert validate_intake_assessment(high, model="qwen")["category"] == "二次元插画"
    pending = photo(category="成人Cosplay", art_subject="其他")
    assert validate_intake_assessment(pending, model="qwen")["category"] == PENDING_PORTRAIT
    for cat in PORTRAIT_CATEGORIES:
        assert not category_matches_lane(cat, "art", rule={})
        assert not category_matches_lane(cat, "art", rule={"art_portraits": True}, context_required=True)
        assert not category_matches_lane(cat, "fun", rule={"art_portraits": True})
