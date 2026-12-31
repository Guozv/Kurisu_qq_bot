"""Intake-only art routing. Local QQ, a real temporary outbox and deterministic visual verdicts."""
import json
from contextlib import closing
from unittest.mock import AsyncMock

import pytest

from packages.core.profile_memory import ProfileError
from packages.core.relay_ai import _RULES
from packages.core.relay_art import ART_STANDARD, PREVIOUS_ART_STANDARD, REVIEW_GUIDE
from packages.core.relay_delivery import permitted, prepare
from packages.core.relay_prompts_v2 import build_intake_request, build_outbound_request
from packages.core.relay_state import _upgrade_scoring
from packages.core.relay_v2 import PROMPT_VERSION, effective_outbound_model
from test_relay_ai import env as env, item
from test_relay_art import record, setup_rule
from test_relay_capture import msg, package, picture, seg
from test_relay_retry22 import job, lab as lab
from test_relay_two_routes import first, second


def choose(lab, *, portraits=True, albums=True, **changes):
    rule = setup_rule(lab, portraits=portraits, albums=albums)
    patch = dict(rule, art_intake_only=True, threshold=99, intake_threshold=98)
    lab.act("rule", rule=patch | changes)
    lab.now += 70
    return next(r for r in lab.rt.view()["rules"] if r["id"] == rule["id"])


def rate(lab, label="涩图", **fields):
    async def intake(model, rows, allowed, **kwargs):
        assert model == "qwen" and allowed()
        return {r["id"]: first(label, **fields) for r in rows}, {}, {}

    lab.ai.intake_handler = intake


async def take(lab, *, mid=123, count=1, album=False, caption="", gate="standalone", historical=False,
               age=1, fmt="PNG"):
    cap = lab.rt.capture
    cap.prescreen = AsyncMock(return_value=gate)
    cap.media._image_bytes = AsyncMock(return_value=picture(fmt))
    body = [seg("image", file=f"{mid}-{n}.png") for n in range(count)]
    if album:
        body = package(*([seg("text", text=caption)] if caption else []), *body)
    message = msg(mid, gid=101, at=lab.now-age, body=body)
    assert await cap.capture(101, lab.rt.source(101)["rev"], message, historical=historical) == "saved"
    assert cap.prescreen.await_count == int(not caption)
    return lab.rt.cache.list(gid=101, query=str(mid))[0][0]["id"]


def state(lab, **updates):
    cfg = lab.db.get_state("relay", lab.rt.key)
    cfg["sources"]["101"].update(updates)
    lab.db.set_state("relay", lab.rt.key, cfg)


def test_default_upgrade_stays_opt_in_and_preserves_custom_instructions(lab):
    cfg = dict(v2=dict(prompt_version="relay-v2.7"), rules={
        k: dict(lane="art", art_portraits=True, rev=7, standard=v)
        for k, v in (("a", PREVIOUS_ART_STANDARD), ("b", PREVIOUS_ART_STANDARD+" 另加要求"))
    })
    assert _upgrade_scoring(cfg) and not _upgrade_scoring(cfg)
    assert cfg["rules"]["a"] == dict(lane="art", art_portraits=True, rev=7, standard=ART_STANDARD)
    assert cfg["rules"]["b"]["standard"] == PREVIOUS_ART_STANDARD+" 另加要求"
    assert cfg["v2"]["prompt_version"] == PROMPT_VERSION
    rule = setup_rule(lab, model="manual")
    assert not rule["art_intake_only"]
    assert effective_outbound_model(dict(rule, art_intake_only=True), {}) == "manual"
    with pytest.raises(ProfileError):
        lab.act("rule", rule=dict(rule, art_intake_only=True))
    with pytest.raises(ProfileError):
        lab.act("rule", rule=dict(rule, outbound_model="qwen", art_intake_only="true"))
    fun = lab.add_rule()
    with pytest.raises(ProfileError):
        lab.act("rule", rule=dict(fun, art_intake_only=True))


def test_art_purpose_is_separate_from_esthetics_and_previous_model_opinions(env):
    assert all(REVIEW_GUIDE in p for p in _RULES.values())
    for build in (build_intake_request, build_outbound_request):
        call, *_ = build(env, env.cache, [item(1, "", image=True)], model="qwen",
                         preferences="- 喜欢[涩图] 示例人物，旧描述认为缺少出处", image_ocr=False)
        assert REVIEW_GUIDE in call.system
        for phrase in ("不判断 QQ 是否违规", "不因此扣分", "不改变类别", "旧模型描述", "不能写 92", "未成年性化", "明确偷拍"):
            assert phrase in call.system
        assert "示例人物" not in call.system
        assert "示例人物" in call.payload["owner_preferences"]


@pytest.mark.parametrize("score,album,fmt,caption", [
    (0, False, "PNG", ""), (25, False, "GIF", ""), (49, True, "PNG", ""),
    (70, True, "PNG", "主题摄影"), (100, False, "PNG", ""),
])
async def test_confirmed_art_uses_own_live_intake_with_no_model_or_score_floor(lab, score, album, fmt, caption):
    lab.add_rule(targets=["202"], outbound_model="qwen")
    rule = choose(lab)
    assert rule["outbound_model"] == "qwen" and effective_outbound_model(rule, {}) == "local"
    rate(lab, art_score=score)
    iid = await take(lab, count=2 if album else 1, album=album, caption=caption, fmt=fmt)
    pipe, cache = lab.rt.v2, lab.rt.cache
    assert await pipe.step_intake()
    before = cache.latest_assessment(iid, "intake")
    assert before["art_score"] == score and before["category"] == "涩图"
    assert record(lab, rule, iid)["status"] == "pending_outbound"
    assert job(lab, iid, "outbound")["model"] == "local"
    assert not lab.outbox()
    # Temporary vision unavailability cannot trigger GPT or force a second remote judgment.
    lab.ai.vision_ready = False
    pipe._qwen_offline_until = lab.now + 900
    assert await pipe.step_outbound()
    current = record(lab, rule, iid)
    assert current["status"] == "pending_delivery" and current["priority_score"] == score
    assert current["intake_assessment_id"] == current["outbound_assessment_id"] == before["id"]
    assert cache.latest_assessment(iid, "outbound") is None
    assert not lab.ai.outbound_calls and len(lab.ai.intake_calls) == 1
    assert not await pipe.step_delivery()
    lab.now += 61
    assert await pipe.step_delivery()
    out, = lab.outbox()
    assert out["target_id"] == 303 and permitted(lab.settings, lab.db, cache, out)
    if album:
        body = prepare(lab.settings, lab.db, cache, out)
        assert "主题摄影" not in str(body)
        with closing(lab.db.connect()) as c:
            assert json.loads(c.execute("SELECT hashes FROM relay_deliveries").fetchone()[0])["projection"]["delivery_mode"] == "images_only"
    assert not await pipe.step_delivery()
    assert len(lab.outbox()) == 1 and cache.latest_assessment(iid, "intake") == before


@pytest.mark.parametrize("stop", ["paused", "old", "historical", "disputed", "pending", "skipped", "portraits",
                                   "albums", "no_precheck", "context", "revoke", "exclude", "rule_change",
                                   "intake_link", "source_consent", "owner_action", "no_views", "old_prompt"])
async def test_art_intake_only_cannot_override_guards(lab, stop):
    rule = choose(lab, portraits=stop != "portraits", albums=stop not in ("albums", "portraits"))
    if stop == "no_precheck":
        iid = lab.add_item("", kind="image", img_count=1, age=1)
    else:
        iid = await take(lab, gate="disputed" if stop == "disputed" else "standalone", album=stop == "albums",
                         historical=stop == "historical", age=90 if stop == "old" else 1)
    rate(lab, art_score=100, review_status=stop if stop in ("pending", "skipped") else "",
         context_required=stop == "context")
    pipe, cache = lab.rt.v2, lab.rt.cache
    assert await pipe.step_intake()
    if stop == "paused":
        lab.enable_v2(outbound_paused=True)
    if stop == "revoke":
        state(lab, images=False)
    if stop == "rule_change":
        lab.act("rule", rule=dict(rule, art_intake_only=False))
    if stop == "exclude":
        cache.exclude(iid, True)
    if stop in ("no_views", "old_prompt", "owner_action"):
        field, val = {"old_prompt": ("prompt_version", "relay-v2.7"), "no_views": ("views", 0),
                      "owner_action": ("origin", "manual")}[stop]
        with cache._db(write=True) as c:
            c.execute(f"UPDATE relay_assessments SET {field}=? WHERE item_id=?", (val, iid))
    await pipe.step_outbound()
    if stop in ("intake_link", "source_consent"):
        assert record(lab, rule, iid)["status"] == "pending_delivery"
        if stop == "intake_link":
            with cache._db(write=True) as c:
                c.execute("UPDATE relay_candidates SET intake_assessment_id='stale' WHERE item_id=?", (iid,))
        else:
            state(lab, images=False)
    lab.now += 61
    await pipe.step_delivery()
    assert not lab.outbox() and not lab.ai.outbound_calls


@pytest.mark.parametrize("change", ["source", "rating", "target", "pause", "rule"])
async def test_outbox_rechecks_art_approval_right_before_send(lab, change):
    rule = choose(lab)
    rate(lab, art_score=15)
    iid = await take(lab)
    pipe, cache = lab.rt.v2, lab.rt.cache
    assert await pipe.step_intake() and await pipe.step_outbound()
    lab.now += 61
    assert await pipe.step_delivery()
    out, = lab.outbox()
    assert permitted(lab.settings, lab.db, cache, out)
    if change == "source":
        state(lab, models=False)
    elif change == "rating":
        with cache._db(write=True) as c:
            c.execute("UPDATE relay_candidates SET outbound_assessment_id='' WHERE item_id=?", (iid,))
    elif change == "target":
        lab.db.set_state("access", "groups", [])
    elif change == "pause":
        lab.enable_v2(paused=True)
    else:
        lab.act("rule", rule=dict(rule, art_intake_only=False))
    assert not permitted(lab.settings, lab.db, cache, out)


async def test_fun_still_uses_its_score_and_second_model(lab):
    fun = lab.add_rule(targets=["202"], outbound_model="qwen")
    art = choose(lab)
    rate(lab, "屎", is_portrait=False, share_score=90)
    async def verdict(model, rows, allowed, **kw):
        assert allowed()
        return {row["id"]: second("fun", score=74) for row in rows}, {}, {}
    lab.ai.outbound_handler = verdict
    iid = await take(lab)
    assert await lab.rt.v2.step_intake() and await lab.rt.v2.step_outbound()
    assert len(lab.ai.outbound_calls) == 1
    assert record(lab, fun, iid)["status"] == "outbound_below"
    assert record(lab, art, iid)["status"] == "category_mismatch"
    assert not lab.outbox()


@pytest.mark.parametrize("skew", [0, 10])
async def test_enabling_direct_does_not_promote_older_queued_images(lab, skew):
    original = setup_rule(lab)
    rate(lab, art_score=2)
    cap = lab.rt.capture
    incoming = msg(227, gid=101, at=lab.now + skew, body=[seg("image", file="a.png")])
    assert await cap.capture(101, lab.rt.source(101)["rev"], incoming, _defer=True) == "deferred"
    if skew:
        lab.now += 5
    lab.act("rule", rule=dict(original, art_intake_only=True))
    lab.now += 125
    lab.restart()
    cap = lab.rt.capture
    cap.prescreen = AsyncMock(return_value="standalone")
    cap.napcat.call.return_value = incoming
    cap.media._image_bytes = AsyncMock(return_value=picture("PNG"))
    assert await cap.retry_prescreen()
    assert await lab.rt.v2.step_intake()
    await lab.rt.v2.step_outbound()
    await lab.rt.v2.step_delivery()
    assert not lab.outbox() and not lab.ai.outbound_calls


async def test_no_v1_model_requests_for_v2_intake_only_rule(lab):
    choose(lab)
    lab.enable_v2(enabled=False)
    screen = lab.rt._screen = AsyncMock(return_value=True)
    await lab.rt.tick()
    screen.assert_not_awaited()
    assert not lab.outbox()


async def test_direct_duplicate_reuses_the_right_intake_without_bypassing_a_disputed_check(lab):
    rule = choose(lab, outbound_model="gpt")
    rate(lab, art_score=11)
    for n, gate in enumerate(("standalone", "standalone", "disputed")):
        iid = await take(lab, mid=301+n, gate=gate)
        assert await lab.rt.v2.step_intake()
        if n < 2:
            assert await lab.rt.v2.step_outbound()
        lab.now += 80
        await lab.rt.v2.step_delivery()
        result = record(lab, rule, iid)
        assert result["status"] == ("in_outbox", "duplicate", "review_pending")[n]
        if n == 1:
            cached = lab.rt.cache.latest_assessment(iid, "intake")
            assert cached["cached_from"] and cached["id"] == result["intake_assessment_id"]
            assert cached["cached_from"] != result["outbound_assessment_id"]
        assert not lab.ai.outbound_calls and len(lab.outbox()) == 1
    assert len(lab.ai.intake_calls) == 2


async def test_unstamped_v27_queue_preserves_reference_but_cannot_grant_direct_delivery(lab):
    rule = choose(lab)
    rate(lab, art_score=98)
    original = msg(208, gid=101, at=lab.now, body=[seg("image", file="t.png")])
    assert await lab.rt.capture.capture(101, lab.rt.source(101)["rev"], original, _defer=True) == "deferred"
    with lab.rt.cache._db(write=True) as rc:
        rc.execute("ALTER TABLE relay_prescreen_queue DROP COLUMN first_seen")
    for _ in range(2):
        lab.restart()
        with lab.rt.cache._db() as rc:
            old, = rc.execute("SELECT first_seen,mid FROM relay_prescreen_queue")
            assert not old["first_seen"] and old["mid"] == "208"
    lab.now += 85
    cap = lab.rt.capture
    cap.prescreen = AsyncMock(return_value="standalone")
    cap.napcat.call.return_value = original
    cap.media._image_bytes = AsyncMock(return_value=picture("PNG"))
    assert await cap.retry_prescreen()
    assert await lab.rt.v2.step_intake() and await lab.rt.v2.step_outbound()
    iid = lab.rt.cache.list()[0][0]["id"]
    assert record(lab, rule, iid)["status"] == "review_only"
    assert not await lab.rt.v2.step_delivery()
    assert not lab.outbox() and not lab.ai.outbound_calls


async def test_direct_respects_target_hourly_limit_and_keeps_group_queues_isolated(lab):
    rule = choose(lab, hourly=1)
    rate(lab, art_score=0)
    for mid, fmt in [(303, "PNG"), (304, "GIF")]:
        key = await take(lab, mid=mid, fmt=fmt)
        assert await lab.rt.v2.step_intake() and await lab.rt.v2.step_outbound()
        lab.now += 61
        await lab.rt.v2.step_delivery()
        assert len(lab.outbox()) == 1
    assert record(lab, rule, key)["status"] == "waiting_delivery_quota"
    assert not lab.ai.outbound_calls
