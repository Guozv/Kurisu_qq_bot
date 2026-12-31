"""Independent Qwen checks use mock HTTP, generated fixtures and a temporary database."""

import io
import json

import httpx
import pytest
from PIL import Image

from packages.core.relay_ai import RelayAIError
from packages.core.relay_reactions import _blind_call, _decode
from packages.core.relay_prompts_v2 import build_intake_request
from test_relay_ai import env as env, item, verified_schema
from test_relay_request_limits import attach_gateway, parts
from test_relay_retry22 import current_rule, job, lab as lab, policy
from test_relay_two_prompts import INTAKE, OUTBOUND, response


def _gif():
    buf = io.BytesIO()
    frames = [Image.new("RGB", (400, 350), (i * 48, 20, 60)) for i in range(4)]
    frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:], duration=150)
    return buf.getvalue(), "image/gif"


def _reply(text):
    return httpx.Response(200, json={
        "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 21},
    })


def _purposes(*values):
    return response(*(dict(id=str(n), purpose=v) for n, v in enumerate(values, start=1)))


REACTION = dict(INTAKE, review_status="skipped", category="", is_reaction=True, share_score=94,
                tags=["来自首轮的标签"], reason="来自首轮的理由", description="来自首轮的描述")


@pytest.mark.parametrize("answer,state", [
    ("reaction", "confirmed"), ("standalone", "disputed"), ("uncertain", "disputed"),
    ("missing", "unavailable"), ("timeout", "unavailable"), ("refused", "unavailable"),
])
async def test_real_confirmation_is_blind_and_retains_score(lab, answer, state):
    current_rule(lab, outbound_model="qwen")
    policy(lab, image_ocr=False)
    iid = lab.add_item("", kind="image", img_count=1)
    calls = []

    def gateway(request):
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            return _reply(response(REACTION))
        if answer == "timeout":
            raise httpx.ReadTimeout("synthetic")
        if answer == "refused":
            return httpx.Response(413)
        if answer == "missing":
            return _reply(response({"id": "2", "purpose": "reaction"}))
        return _reply(_purposes(answer))

    attach_gateway(lab, gateway)
    try:
        assert await lab.rt.v2.step_intake()
        assert len(calls) == 2
        one, two = [x["messages"] for x in calls]
        assert len(parts(one)) == 1 and parts(one) == parts(two)
        assert len(two) == 2 and [m["role"] for m in two] == ["system", "user"]
        assert not any(k in two[1]["content"][0]["text"] for k in
                       ("来自首轮", "owner_preferences", "category", "score", "reason", "is_reaction", iid))
        row = lab.rt.cache.latest_assessment(iid)
        assert row["reaction_check"] == state and row["score"] == 94
        archived = state == "confirmed"
        assert bool(row["is_reaction"]) == archived
        assert row["review_status"] == ("skipped" if archived else "pending")
        assert job(lab, iid)["status"] == ("archived" if archived else "review_pending")
        assert not lab.rt.cache.allows_selection(iid)
        with lab.rt.cache._db() as conn:
            count, failed = conn.execute(
                "SELECT sum(requests),sum(failures) FROM relay_model_usage WHERE stage='reaction' AND model='qwen'"
            ).fetchone()
            assert count == 1 and failed == (state == "unavailable")
        lab.rt.cache.archive_existing_reaction_stickers()
        assert lab.rt.cache.get(iid)["archived"] == archived
        assert not await lab.rt.v2.step_outbound() and not await lab.rt.v2.step_delivery()
        assert not lab.outbox()
    finally:
        await lab.hybrid.close()


@pytest.mark.parametrize("answer,state", [
    ("reaction", "disputed"), ("standalone", "standalone"), ("uncertain", "disputed"),
])
async def test_animation_checks_primary_purpose_before_automatic_sharing(env, answer, state):
    env.ai._vision = env.ai._qwen()
    verified_schema(env)
    env.cache.image.return_value = _gif()
    env.answers = [response(dict(INTAKE, category="涩图")), _purposes(answer)]
    result, rejected, meta = await env.ai.evaluate_intake(
        "qwen", [item(4, "", image=True)], lambda: True, image_ocr=False, preferences="不要带到下一轮",
    )
    assert not rejected and not env.answers
    assert len(env.bodies) == 2 and meta["reaction_usage"]["views"] == 4
    assert env.bodies[1]["response_format"]["json_schema"]["name"] == "relay_purpose"
    assert env.bodies[1]["max_tokens"] == 128
    assert parts(env.requests[0]) == parts(env.requests[1])
    assert env.cache.image.call_count == 1
    verdict = next(iter(result.values()))
    assert verdict["score"] == 83 and verdict["category"] == "涩图"
    assert verdict["reaction_check"] == state and not verdict["is_reaction"]
    assert verdict["review_status"] == ("" if answer == "standalone" else "pending")


async def test_clear_static_art_and_gpt_do_not_request_auxiliary_review(env):
    env.ai._vision = env.ai._qwen()
    env.answers = [response(INTAKE)]
    env.gpt_answer = response(REACTION)
    for model in ("qwen", "gpt"):
        _, _, meta = await env.ai.evaluate_intake(
            model, [item(8, "", image=True)], lambda: True, image_ocr=False,
        )
        assert "reaction_usage" not in meta
    assert len(env.bodies) == 1 and env.gpt.complete.await_count == 1


async def test_disagreement_even_when_category_and_reaction_both_positive(env):
    env.answers = [response(dict(REACTION, category="屎")), _purposes("reaction")]
    results, _, _ = await env.ai.evaluate_intake(
        "qwen", [item(7, "一些内容")], lambda: True, vision=False,
    )
    verdict = next(iter(results.values()))
    assert verdict["score"] == 94 and verdict["category"] == "屎"
    assert verdict["review_status"] == "pending" and not verdict["is_reaction"]
    assert verdict["reaction_check"] == "disputed"


def test_selected_subset_reindexed_and_other_text_and_image_left_out(env):
    rows = [item(9, "a-context", image=True), item(2, "b-context", image=True)]
    call, messages, _, keys, _, _ = build_intake_request(
        env, env.cache, rows, model="qwen", image_ocr=False, preferences="owner-text"
    )
    blind, msg, _, views = _blind_call(call, messages, {"2": keys["2"]})
    assert views == 1 and len(parts(msg)) == 1 and parts(msg) == parts(messages)[1:]
    [one] = blind.payload["items"]
    assert one["id"] == "1" and one["nodes"][0]["images"] == [1]
    assert "b-context" in str(one) and "a-context" not in str(one)
    assert "owner-text" not in str(blind.payload)
    assert blind.decode(_purposes("reaction")) == {keys["2"]: "reaction"}


@pytest.mark.parametrize("invalid", [
    dict(id=True, purpose="reaction"), dict(id=2, purpose="reaction"),
    dict(id=1, purpose="standalone", send=True), dict(id=1, purpose="standalone", score=99),
])
def test_binding_never_accepts_duplicate_foreign_ids_or_side_effects(invalid):
    for raw in [response(invalid), _purposes("standalone", "reaction").replace('"2"', '"1"')]:
        with pytest.raises(ValueError):
            _decode(raw, {"1": "test-key"})


async def test_revoke_during_blind_check_does_not_save(env):
    def revoke(messages):
        env.active = False
        return _purposes("reaction")
    env.answers = [response(REACTION), revoke]
    with pytest.raises(RelayAIError) as caught:
        await env.ai.evaluate_intake("qwen", [item(4, "不会出库")], lambda: env.active, vision=False)
    assert caught.value.error_code == "revoked"


async def test_initial_normal_but_outbound_claims_reaction_means_hold(lab):
    current_rule(lab, outbound_model="qwen")
    policy(lab, image_ocr=False)
    iid = lab.add_item("", kind="image", img_count=1)
    replies = [response(INTAKE), response(dict(OUTBOUND, is_reaction=True, recommend=False, review_status="skipped"))]
    attach_gateway(lab, lambda _: _reply(replies.pop(0)))
    try:
        assert await lab.rt.v2.step_intake() and await lab.rt.v2.step_outbound()
        decision = lab.rt.cache.latest_assessment(iid, "outbound")
        assert decision["reaction_check"] == "disputed" and decision["review_status"] == "pending"
        assert not decision["recommend"] and decision["score"] == 92
        assert job(lab, iid, "outbound")["status"] == "review_pending"
        assert not lab.rt.cache.get(iid)["archived"] and not lab.rt.cache.allows_selection(iid)
        assert not await lab.rt.v2.step_delivery() and not lab.outbox()
    finally:
        await lab.hybrid.close()


@pytest.mark.parametrize("check", ["disputed","unavailable"])
def test_hold_blocks_other_targets_without_poisoning_fresh_copies(lab, check):
    rule = current_rule(lab, outbound_model="qwen")
    key = lab.add_item("独立事件", enqueue=False)
    cache = lab.rt.cache
    good = dict(stage="intake", category="屎", model="qwen", score=89, status="completed")
    cache.save_assessment(key, "101", good)
    assert cache.allows_selection(key, rule)
    hold = dict(good, stage="outbound", review_status="pending", samples={"reaction_check": check})
    cache.save_assessment(key, "101", hold, rule_id="manual:review", origin="manual")
    assert cache.allows_selection(key, rule)
    cache.save_assessment(key, "101", hold, rule_id="other", cache_key="copy", origin="live")
    assert not cache.allows_selection(key, rule)
    assert not cache.lookup_assessment_cache("copy", gid="101")
    cache.save_assessment(key, "101", dict(good, stage="outbound"), rule_id="other", origin="live")
    assert cache.allows_selection(key, rule)
