"""Verify owner calibration and the boundary between purpose screening and scoring."""

import io
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from packages.core.relay_prompts_v2 import build_intake_request, build_outbound_request
from packages.core.relay_reactions import apply_prescreen
from packages.core.relay_reassessment import start_recent_review
from packages.core.relay_stages.reassessment import step_reassessment
from test_relay_ai import env as env, item, verified_schema
from test_relay_capture import msg, picture, seg
from test_relay_purpose import REACTION, _gif
from test_relay_retry22 import current_rule, job, lab as lab
from test_relay_two_prompts import INTAKE, response
from test_relay_v2 import V2Lab


@pytest.mark.parametrize("build", [build_intake_request, build_outbound_request])
def test_phone_screenshot_keeps_dialogue_readable_on_8k_without_leaking_feedback_into_rules(env, build):
    image = io.BytesIO()
    Image.new("RGB", (1200, 2670), "purple").save(image, "PNG")
    env.cache.image.return_value = (image.getvalue(), "image/png")
    row = item(1, "", image=True)
    pref = "- 喜欢[屎] 独立案例甲\n- 不喜欢[屎] 这个拼图非常精彩"
    call, messages, _, _, rejected, views = build(
        env, env.cache, [row], model="qwen", preferences=pref, image_ocr=False
    )
    assert not rejected and views == 2 and not call.precompacted
    assert call.payload["items"][0]["nodes"][0]["panels"] == [[1, 2]]
    assert pref == call.payload["owner_preferences"] and pref not in call.system
    for phrase in ("主人标记", "反例", "当事人", "实际利益", "表情合集", "聊天记录", "上下对话", "缺上下文"):
        assert phrase in messages[0]["content"]
    plain, *_ = build(env, env.cache, [row], model="qwen", image_ocr=False)
    assert "owner_preferences" not in str(plain.messages())


@pytest.mark.parametrize(
    "gate,first,verdict",
    [
        ("standalone", INTAKE, "standalone"),
        ("standalone", REACTION, "disputed"),
        ("disputed", INTAKE, "disputed"),
        ("disputed", REACTION, "disputed"),
    ],
)
async def test_no_third_vote_or_label_leak_after_precheck(env, gate, first, verdict):
    env.ai._vision = env.ai._qwen()
    verified_schema(env)
    env.cache.image.return_value = _gif()
    env.answers = [response(first)]
    row = dict(item(4, "", image=True), purpose_gate=gate)
    assessed, _, usage = await env.ai.evaluate_intake("qwen", [row], lambda: True, image_ocr=False)
    assert len(env.requests) == 1 and "reaction_usage" not in usage
    assert "purpose_gate" not in str(env.requests[0])
    record = assessed[row["id"]]
    assert not record["is_reaction"] and record["score"] == first["share_score"]
    assert record["reaction_check"] == verdict
    assert record["review_status"] == ("pending" if verdict == "disputed" else "")
    original = record["reason"]
    assert apply_prescreen(row, record) and record["reason"] == original


async def test_precheck_dispute_survives_restart_and_high_scores_never_become_sendable(lab):
    current_rule(lab, outbound_model="qwen")
    cap = lab.rt.capture
    cap.prescreen = AsyncMock(return_value="disputed")
    cap.media._image_bytes = AsyncMock(return_value=picture())
    inp = msg(101, gid=101, at=lab.now - 62, body=[seg("image", file="p.png")])
    assert await cap.capture(101, lab.rt.source(101)["rev"], inp) == "saved"
    [entry] = lab.rt.items(review_status="pending")["items"]
    iid = entry["id"]
    assert "分歧" in entry["review_reason"]
    assert not lab.rt.cache.allows_selection(iid)
    lab.restart()
    assert await lab.rt.v2.step_intake()
    assert job(lab, iid)["status"] == "review_pending"
    actual = lab.rt.cache.latest_assessment(iid, "intake")
    assert actual["review_status"] == "pending" and actual["score"] > 0 and not actual["is_reaction"]
    assert not lab.rt.cache.get(iid)["archived"]
    assert not lab.rt.cache.allows_selection(iid)
    assert not await lab.rt.v2.step_outbound() and not await lab.rt.v2.step_delivery()
    assert not lab.outbox()


async def test_discard_has_only_counter_and_recall_key_no_media(lab):
    current_rule(lab, outbound_model="qwen")
    cap = lab.rt.capture
    cap.prescreen = AsyncMock(side_effect=["retry", "reaction"])
    cap.media._image_bytes = AsyncMock(return_value=picture())
    inp = msg(91, gid=101, at=lab.now - 1, body=[seg("image", file="p.png")])
    assert await cap.capture(101, lab.rt.source(101)["rev"], inp) == "deferred"
    assert lab.rt.cache.stats()["prescreen_pending"] == 1
    cap.napcat.call.return_value = inp
    lab.now += 200
    assert await cap.retry_prescreen()
    stats = lab.rt.cache.stats()
    assert (
        stats["prescreen_dropped"] == 1
        and stats["prescreen_pending"] == stats["count"] == stats["archived_count"] == 0
    )
    assert await cap.capture(101, lab.rt.source(101)["rev"], inp) == "duplicate"
    assert lab.rt.cache.stats()["prescreen_dropped"] == 1
    with lab.rt.cache._db() as c:
        for table in (
            "items",
            "images",
            "relay_assessments",
            "relay_candidates",
            "relay_prescreen_queue",
            "relay_evaluation_jobs",
            "relay_feedback",
        ):
            assert not c.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
    lab.now += 86400
    assert not lab.rt.cache.stats()["prescreen_dropped"]
    assert not lab.outbox()


@pytest.mark.parametrize("history", [False, True])
async def test_never_suggest_an_items_own_label_when_rechecking(tmp_path, history):
    lab = V2Lab(tmp_path)
    lab.add_source()
    lab.enable_v2()
    previous = lab.add_item("之前的例子")
    lab.rt.prefs.record(
        item_id=previous,
        gid="101",
        signal="manual_score",
        manual_score=86,
        sample_summary="另一个独立例子",
        category="聊天截图",
    )
    lab.add_rule(outbound_model="qwen")
    iid = lab.advance_new_item("需要给分")
    lab.rt.prefs.record(
        item_id=iid, gid="101", signal="like", sample_summary="本题原始标签", category="聊天截图"
    )
    if history:
        assert start_recent_review(lab.rt, "leave-out", limit=1)
        assert await step_reassessment(lab.rt.v2)
        assert await step_reassessment(lab.rt.v2)
    else:
        lab.rt.cache.enqueue_job(iid, "101", "intake", model="qwen")
        assert await lab.rt.v2.step_intake(seed=False)
        assert await lab.rt.v2.step_outbound()
    for call in (lab.ai.intake_calls[0], lab.ai.outbound_calls[0]):
        assert iid in call["ids"]
        assert "本题原始标签" not in call["preferences"]
        assert "另一个独立例子" in call["preferences"] and "人工86分" in call["preferences"]
    assert not lab.outbox()
