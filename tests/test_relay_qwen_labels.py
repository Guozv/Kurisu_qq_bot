"""Offline checks for Qwen intake classification, reaction conflicts and bounded repair."""

import json

import httpx
import pytest

from packages.core.relay_prompts_v2 import build_intake_request, build_outbound_request, decode_intake_batch
from packages.core.relay_v2 import AssessmentFieldError, assessment_matches
from test_relay_ai import env as env, item, verified_schema
from test_relay_request_limits import attach_gateway
from test_relay_retry22 import current_rule, job, lab as lab
from test_relay_two_prompts import INTAKE, response


def parse(entry, *, retry=0, model="qwen"):
    result = decode_intake_batch(response(entry), {"1": "key"}, {"1": 1}, model=model, format_retry=retry)
    return result["key"]


def test_purpose_before_status_and_no_classification_during_review(env):
    row = item(3, "合成测试")
    first, _, fmt, *_ = build_intake_request(env, env.cache, [row], model="qwen", vision=False)
    schema = fmt["json_schema"]["schema"]["properties"]["items"]["items"]
    assert list(schema["properties"])[:3] == schema["required"][:3] == ["id", "category", "review_status"]
    assert schema["properties"]["category"]["enum"] == ["屎", "涩图", ""]
    assert first.system.index("category") < first.system.index("review_status")
    second, *_ = build_outbound_request(
        env, env.cache, [row], model="qwen", vision=False, intake_hints={row["id"]: {"reason": "不可泄露"}},
    )
    assert "category" not in second.system and "不可泄露" not in str(second.messages())
    for prompt in (first.system, second.system):
        assert all(word in prompt for word in ("动漫表情", "情绪循环", "通用反应模板", "独立事件", "GIF 切帧", "画工"))


@pytest.mark.parametrize("category,diagnostic", [
    (None, "类型"), (False, "类型"), ([], "类型"), ("private-value", "枚举"), ("", "双空"),
])
def test_qwen_category_diagnostics_do_not_echo_content(category, diagnostic):
    with pytest.raises(AssessmentFieldError) as exc:
        parse(dict(INTAKE, category=category))
    assert "category" in str(exc.value) and diagnostic in str(exc.value)
    assert "private-value" not in str(exc.value) and exc.value.error_code == "invalid_fields"


@pytest.mark.parametrize("changes,field", [
    ({"category": "未知"}, "category"), ({"category": None}, "category"),
    ({"is_reaction": 0}, "is_reaction"), ({"is_portrait": "false"}, "is_portrait"),
    ({"context_required": 1}, "context_required"), ({"share_score": -1}, "share_score"),
    ({"art_score": 2.5}, "art_score"), ({"review_status": "unknown"}, "review_status"),
    ({"id": True}, "id"), ({"reaction_conflict": True}, "冲突字段"), ({"target": 1}, "target"),
])
def test_format_retry_still_rejects_invalid_fields(changes, field):
    with pytest.raises(AssessmentFieldError, match=field):
        parse(dict(INTAKE, category="") | changes, retry=2)


def test_blank_repair_is_qwen_only_and_requires_explicit_fields():
    with pytest.raises(AssessmentFieldError, match="category.*缺失"):
        parse({k: v for k, v in INTAKE.items() if k != "category"}, retry=1)
    for name in ("review_status", "is_reaction", "context_required"):
        with pytest.raises(AssessmentFieldError, match=name):
            parse({k: v for k, v in INTAKE.items() if k != name} | {"category": ""}, retry=1)
    with pytest.raises(AssessmentFieldError, match="category"):
        parse(dict(INTAKE, category=""), model="gpt", retry=1)
    for status in ("pending", "skipped"):
        verdict = parse(dict(INTAKE, category="", review_status=status))
        assert verdict["review_status"] == status and "reaction_conflict" not in verdict


@pytest.mark.parametrize("changes,category", [
    ({"category": "屎"}, "屎"), ({"category": "art", "review_status": "skipped"}, "涩图"),
    ({"review_status": "pending"}, ""), ({"is_portrait": True}, ""), ({"context_required": True}, ""),
])
def test_screening_conflict_preserves_scores_and_explicit_class(changes, category):
    entry = dict(INTAKE, category="", is_reaction=True) | changes
    verdict = parse(entry)
    assert verdict["reaction_conflict"] and verdict["is_reaction"] and verdict["review_status"] == "pending"
    assert verdict["primary_category"] == verdict["category"] == category
    assert verdict["score"] == (83 if category == "涩图" else 93)
    assert (verdict["share_score"], verdict["art_score"], verdict["quality_score"]) == (93, 83, 89)
    assert not any(assessment_matches(verdict, {"lane": lane, "art_portraits": True}) for lane in ("fun", "art"))


def test_clean_reaction_and_gpt_compatibility():
    for model, category in (("qwen", ""), ("gpt", "屎")):
        verdict = parse(dict(INTAKE, category=category, review_status="skipped", is_reaction=True), model=model)
        assert verdict["review_status"] == "skipped" and verdict["is_reaction"]
        assert "reaction_conflict" not in verdict and verdict["share_score"] == 93


async def test_real_queue_only_retries_blank_item_once_then_holds_without_archiving(lab):
    current_rule(lab, outbound_model="qwen")
    valid = lab.add_item("保留这一件")
    blank = lab.add_item("只有这一件需要重试")
    batches = []

    def gateway(request):
        body = json.loads(request.content)
        rows = json.loads(body["messages"][1]["content"])["items"]
        batches.append([row["nodes"][0]["text"] for row in rows])
        entries = [
            dict(INTAKE, id=row["id"], category="" if row["nodes"][0]["text"] == "只有这一件需要重试" else "屎")
            for row in rows
        ]
        return httpx.Response(200, json={"choices": [{"message": {"content": response(*entries)}}]})

    attach_gateway(lab, gateway)
    verified_schema(lab)
    try:
        assert await lab.rt.v2.step_intake()
        assert lab.rt.cache.latest_assessment(valid, "intake")["score"] == 93
        failed = job(lab, blank)
        assert failed["batch_limit"] == 1 and "双空" in failed["error"]
        lab.now = failed["next_attempt_at"] + 1
        assert await lab.rt.v2.step_intake()
        assert len(batches) == 2 and len(batches[0]) == 2 and batches[1] == ["只有这一件需要重试"]
        held = lab.rt.cache.latest_assessment(blank, "intake")
        assert held["review_status"] == "pending" and not held["category"] and not held["is_reaction"]
        assert held["reason"] == "模型未明确分类，待核"
        assert (held["share_score"], held["art_score"], held["quality_score"]) == (93, 83, 89)
        assert job(lab, blank)["status"] == "review_pending" and not lab.rt.cache.get(blank)["archived"]
        assert not await lab.rt.v2.step_intake() and not lab.outbox()
    finally:
        await lab.hybrid.close()
