"""Relay 2.5 scoring and diagnostics. Mock transports and synthetic media only."""

import json

import httpx
import pytest

from packages.core import document_text
from packages.core.llm_errors import LLMUnavailable
from packages.core.relay_ai import RelayAIError, _decode
from packages.core.relay_prompts_v2 import (
    build_intake_request, build_outbound_request, decode_intake_batch, decode_outbound_batch,
)
from packages.core.relay_state import _upgrade_scoring
from packages.core.relay_v2 import (
    FUN_STANDARD, LEGACY_FUN_STANDARDS, PROMPT_VERSION, assessment_matches, build_cache_key,
)
from test_relay_ai import bundle, env as env, item, verified_schema
from test_relay_two_classic import rating
from test_relay_two_prompts import INTAKE, OUTBOUND, response


def test_defaults_and_cache_upgrade():
    assert PROMPT_VERSION == "relay-v2.8"
    previous = next(standard for standard in LEGACY_FUN_STANDARDS if standard.startswith("有槽点就搬"))
    config = dict(v2={"prompt_version": "relay-v2.4"}, rules={
        "a": {"standard": previous}, "b": {"standard": previous + " "}, "c": {"lane": "art", "standard": previous},
    })
    assert _upgrade_scoring(config)
    assert not _upgrade_scoring(config)
    assert config["rules"]["a"]["standard"] == FUN_STANDARD
    assert config["rules"]["b"]["standard"] == previous + " "
    assert config["rules"]["c"]["standard"] == previous
    assert config["v2"]["prompt_version"] == PROMPT_VERSION
    config["v2"]["prompt_version"] = "relay-v2.5"
    assert _upgrade_scoring(config) and config["v2"]["prompt_version"] == PROMPT_VERSION
    config["v2"]["prompt_version"] = "relay-v2.6"
    assert _upgrade_scoring(config) and config["v2"]["prompt_version"] == PROMPT_VERSION
    config["v2"]["prompt_version"] = "relay-v2.7"
    assert _upgrade_scoring(config) and config["v2"]["prompt_version"] == PROMPT_VERSION
    config["v2"]["prompt_version"] = "personal"
    assert not _upgrade_scoring(config)
    args = dict(content_fp="same", model="qwen", stage="intake")
    assert len({build_cache_key(**args), build_cache_key(**args, reply_hint=True),
                build_cache_key(**args, context_required=True), build_cache_key(**args, prompt_version="relay-v2.4")}) == 4


@pytest.mark.parametrize("builder,entry", [(build_intake_request, INTAKE), (build_outbound_request, OUTBOUND)])
def test_optional_reply_and_keyword_are_not_context_dependencies(env, monkeypatch, builder, entry):
    monkeypatch.setattr(document_text, "_ocr", lambda _: "Tibo额度提醒")
    row = item(4, "", image=True, reply_hint=True)
    call, messages, *_ = builder(env, env.cache, [row], model="gpt")
    record, = call.payload["items"]
    assert record["reply_hint"] is record["context_hint"] is True
    assert "requires_context" not in record
    assert "Tibo" not in str(messages)
    assert all(text not in call.system for text in ("0到19", "75至100", "50至74", "必须匹配同群"))
    result = call.decode(response(entry))[row["id"]]
    assert not result["context_required"] and not result["review_status"]
    assert result.get("recommend", True)


def test_mixed_forward_may_be_art_without_intake_disclosure(env):
    row = bundle(3)
    call, messages, *_ = build_outbound_request(
        env, env.cache, [row], model="gpt", lane="art_extended", image_ocr=False,
        intake_hints={row["id"]: {"reason": "synthetic-private-first-review", "score": 41}},
    )
    assert "synthetic-private-first-review" not in str(messages)
    verdict = call.decode(response(dict(OUTBOUND, is_portrait=True)))[row["id"]]
    assert verdict["category"] == "涩图" and verdict["recommend"]
    assert not assessment_matches(verdict, {"lane": "art"})
    assert assessment_matches(verdict, {"lane": "art", "art_portraits": True})


def test_preserve_original_scores_and_conflicting_classification():
    def intake(**kw):
        return decode_intake_batch(response(dict(INTAKE, **kw)), {"1": "x"}, {"1": 1}, model="gpt")["x"]

    for case, expected in ((dict(is_portrait=True), "屎"), (dict(category="涩图", context_required=True), "涩图")):
        held = intake(**case)
        assert held["category"] == expected and held["review_status"] == "pending"
        assert held["score"] == (93 if expected == "屎" else 83)
        assert not assessment_matches(held, {"lane": "fun"})
        assert not assessment_matches(held, {"lane": "art", "art_portraits": True})
    meme = intake(description="表情加梗", context_reason="额度提醒", tags=["表情包"])
    assert assessment_matches(meme, {"lane": "fun"}) and not meme["context_required"]
    reaction = intake(is_reaction=True)
    assert reaction["review_status"] == "skipped" and reaction["score"] == 93
    assert intake(category="", is_reaction=True)["review_status"] == "skipped"
    assert intake(category="涩图", is_reaction=True)["score"] == 83
    out = decode_outbound_batch(response(dict(OUTBOUND, is_reaction=True)), {"1": "x"}, {"1": 1}, model="qwen")["x"]
    assert out["score"] == 92 and out["review_status"] == "skipped" and not out["recommend"]


def test_clean_wire_variation_and_bounded_metadata():
    entry = dict(INTAKE, id=1, share_score=98.0, extra=True, description="图" * 201, tags=["字" * 32] * 9,
                 reason="理" * 128, context_reason="因" * 150)
    raw = "```JSON " + json.dumps({"items": [entry], "note": "ignore"}) + " ```"
    result = decode_intake_batch(raw, {"1": "x"}, {"1": 1}, model="gpt")["x"]
    assert type(result["share_score"]) is int and result["share_score"] == 98 and "extra" not in result
    assert result["description"] == "图" * 150 and result["tags"] == ["字" * 24] * 5
    assert result["reason"] == "理" * 100 and result["context_reason"] == "因" * 100
    pick = _decode(json.dumps(rating(ids=["1"], score=97.0, extra=True, description="图" * 20)),
                   {1: ("pic", "image", True)})
    assert pick["score"] == 97 and pick["ids"] == ["pic"] and pick["reason"] == "图" * 12
    previous = _decode(json.dumps(dict(ids=[], score=91, reason="纯反应", category="跳过")), {})
    assert not previous["ids"] and previous["score"] == 91 and previous["is_reaction"]


@pytest.mark.parametrize("field", ["target", "target_group", "rewrite", "send_at", "message", "tool_calls",
                                   "category", "lane", "humor_score", "share_score", "context_required"])
def test_outbound_decision_overrides_are_unsafe(field):
    with pytest.raises(ValueError) as raised:
        decode_outbound_batch(response(OUTBOUND | {field: "private-value"}), {"1": "x"}, {"1": 1}, model="qwen")
    assert "private-value" not in str(raised.value)


@pytest.mark.parametrize("stage,entry", [("intake", INTAKE), ("outbound", OUTBOUND)])
@pytest.mark.parametrize("model", ["qwen", "gpt"])
async def test_provider_keeps_valid_rows_and_reports_private_id_only_in_meta(env, stage, entry, model):
    raw = response(dict(entry, id=2, is_portrait="synthetic-private-value"), entry)
    env.answers = [raw]
    env.gpt_answer = raw
    rows = [item(i, "内容完整") for i in (20, 10)]
    result, rejected, meta = await getattr(env.ai, "evaluate_" + stage)(model, rows, lambda: True, vision=False)
    assert list(result) == ["opaque-20"] and not rejected
    assert meta["item_errors"] == result.errors == {"opaque-10": "字段无效：is_portrait"}
    assert not any("opaque-" in str(messages) for messages in env.requests)
    assert "synthetic-private-value" not in str(meta)
    if model == "qwen":
        assert env.hybrid.circuits["relay"] == (0, 0)


@pytest.mark.parametrize("model", ["qwen", "gpt"])
@pytest.mark.parametrize("problem,code,detail", [
    (400, "bad_request", "400"), (413, "request_too_large", "413"),
    ("connect", "connect_failed", "连接"), ("json", "invalid_json", "JSON"),
    ("field", "invalid_fields", "share_score"), ("id", "invalid_fields", "id"),
])
async def test_failure_diagnostics_are_sanitized_and_distinct(env, problem, code, detail, model):
    verified_schema(env)
    secret = "private-synthetic-detail"
    if type(problem) is int:
        env.answers = [httpx.Response(problem, text=secret)]
        env.gpt.complete.side_effect = LLMUnavailable("请求参数或模型不支持（400）。" if problem == 400
                                                      else "服务暂时不可用（HTTP 413）。")
    elif problem == "connect":
        def fail(*args):
            raise httpx.ConnectError(secret)

        env.answers = [fail]
        env.gpt.complete.side_effect = LLMUnavailable("ChatGPT 服务暂时不可用（ConnectError）。")
    else:
        raw = {"field": response(dict(INTAKE, share_score=secret)), "id": response(dict(INTAKE, id=secret)),
               "json": "{" + secret}[problem]
        env.answers = [raw]
        env.gpt_answer = raw
    with pytest.raises(RelayAIError) as caught:
        await env.ai.evaluate_intake(model, [item(8, "安全内容")], lambda: True, vision=False)
    error = caught.value
    assert error.error_code == code and detail in str(error) and secret not in str(error)
    assert error.submitted_ids == {"opaque-8"}
    assert secret not in env.hybrid.last_error
    if model == "qwen" and problem in (400, 413):
        assert env.hybrid.circuits["relay"] == (0, 0)
        # Neither a bare 400 nor a 413 identifies an unsupported schema parameter.
        assert env.hybrid.capabilities["url"] and env.hybrid.capabilities.get("relay", True) is True
