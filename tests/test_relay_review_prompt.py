"""Synthetic review projections and responses, with no model calls."""

import base64
import json
from unittest.mock import Mock

import pytest

from packages.core import document_text
from packages.core.relay_review import _decode, review_request
from test_relay_ai import bundle, env as env, item


async def test_review_scores_bind_to_their_own_item_and_allowed_tags(env, monkeypatch):
    monkeypatch.setattr(document_text, "_ocr", Mock(side_effect=["", "", "额度提醒"]))
    rows = [bundle(14), item(15, "", image=True), item(16, "", image=True, context_required=True), item(17, "今天下雨")]
    call, _, schema, keys, rejected = review_request(env, env.cache, rows)
    assert not rejected
    assert keys == {str(i): row["id"] for i, row in enumerate(rows, 1)}
    ratings = {
        "4": dict(score=0, tag="平淡对话"),
        "2": dict(score=100, tag="神回复"),
        "3": dict(score=12, tag="需要上下文"),
        "1": dict(score=37, tag="缺乏铺垫"),
    }
    result = call.decode(json.dumps(ratings))
    assert all(r["status"] == "scored" and r["at"] > 0 for r in result.values())
    assert [(r["score"], r["category"], r["reason"], r["views"]) for r in map(result.get, keys.values())] == [
        (37, "屎", "缺乏铺垫", 1),
        (100, "屎", "神回复", 1),
        (12, "屎", "需要上下文", 1),
        (0, "屎", "平淡对话", 0),
    ]
    fields = schema["json_schema"]["schema"]["properties"]
    for ordinal, invalid in [("1", "神回复"), ("2", "剧情反转"), ("3", "神回复")]:
        choices = fields[ordinal]["properties"]["category"]["enum"]
        assert "tag" not in fields[ordinal]["properties"] and invalid not in choices
        assert result[keys[ordinal]]["context_required"] == (ordinal == "3")
        with pytest.raises(ValueError):
            call.decode(json.dumps(ratings | {ordinal: dict(score=99, tag=invalid)}))


@pytest.mark.parametrize(
    "raw",
    [
        "[]",
        "{}",
        '{"1":{"score":18,"tag":"神回复"},"1":{"score":20,"tag":"神回复"}}',
        '{"1":{"score":18,"tag":"神回复"},"2":{"score":20,"tag":"神回复"}}',
        '{"1":{"score":18,"score":99,"tag":"神回复"}}',
        '{"1":{"score":18,"tag":"神回复","explanation":"多余字段"}}',
        '{"1":{"score":18,"tag":"任意理由"}}',
        '{"1":{"score":18,"tag":null}}',
        *[json.dumps({"1": dict(score=s, tag="神回复")}) for s in (False, None, "81", 1.5, -1, 101)],
    ],
)
def test_decode_rejects_malformed_or_ambiguous_ratings(raw):
    with pytest.raises(ValueError):
        _decode(raw, {"1": "private-id"}, {"1": ("神回复",)}, {"1": 1})


async def test_review_preview_limit_defers_whole_remaining_item_without_ocr(env, monkeypatch):
    ocr = Mock(side_effect=AssertionError("OCR disabled"))
    monkeypatch.setattr(document_text, "_ocr", ocr)
    rows = [item(n, "", image=True) for n in (10, 20, 30)]
    for row, count in zip(rows, [2, 3, 8], strict=True):
        row["nodes"][0]["images"] = [f"private-file-{row['id']}-{i}" for i in range(count)]
    for batch, expected in [(rows, [[1, 2], [3, 4, 5]]), (rows[2:], [[1, 2, 3, 4, 5]])]:
        call, messages, _, keys, rejected = review_request(env, env.cache, batch, image_ocr=False)
        assert not rejected and list(keys.values()) == [r["id"] for r in batch[: len(expected)]]
        assert [r["nodes"][0]["images"] for r in call.payload["items"]] == expected
        _, *parts = messages[1]["content"]
        assert [p["text"] for p in parts[::2]] == [f"图{i}" for i in range(1, 6)]
        assert [p["type"] for p in parts[1::2]] == ["image_url"] * 5
        assert "private-file" not in str(messages)
    ocr.assert_not_called()
    assert env.cache.image.call_count == 10


async def test_review_omits_identifiers_and_rejects_sensitive_text(env):
    unsafe = item(23456789, "验证码 654321")
    safe = bundle(34567890)
    call, messages, schema, keys, rejected = review_request(env, env.cache, [unsafe, safe], image_ocr=False)
    assert rejected == {unsafe["id"]: "privacy"}
    assert keys == {"1": safe["id"]}
    assert [n["speaker"] for n in call.payload["items"][0]["nodes"]] == [1, 2, 2, 1]
    projected = json.dumps([messages, schema], ensure_ascii=False)
    for value in (
        safe["gid"],
        safe["uid"],
        safe["name"],
        safe["mid"],
        unsafe["mid"],
        "f:bob",
        "opaque-",
        "secret-image",
        "654321",
    ):
        assert value not in projected
    image = messages[1]["content"][-1]["image_url"]["url"]
    assert b"secret-image-location" not in base64.b64decode(image.split(",")[1])
    assert review_request(env, env.cache, [unsafe], image_ocr=False) == (None, [], None, {}, rejected)


async def test_review_rejects_invalid_batches_before_accessing_media(env):
    row = item(1, "", image=True)
    other_group = item(2, "", image=True, gid="902")
    oversized = [item(i, "", image=True) for i in range(5)]
    for rows in ([], [row, row], [row, other_group], oversized):
        with pytest.raises(ValueError):
            review_request(env, env.cache, rows, image_ocr=False)
    env.cache.image.assert_not_called()


async def test_real_review_method_uses_only_qwen_and_rechecks_after_request(env, monkeypatch):
    from packages.core.relay_ai import RelayAIError
    from test_relay_ai import _answer, verified_schema

    monkeypatch.setattr(document_text, "_ocr", Mock(side_effect=AssertionError("disabled")))
    verified_schema(env)
    rows = [item(1, "", image=True), item(2, "", image=True)]
    payload = json.dumps({"1": dict(score=18, tag="单纯反应"), "2": dict(score=84, tag="构图出彩")})

    def revoke(messages):
        env.active = False
        return payload

    env.answers = [_answer, payload, revoke]
    with pytest.raises(RelayAIError):
        await env.ai.review(rows, lambda: True, image_ocr=False)
    assert (await env.ai.probe())["vision"]
    results, rejected = await env.ai.review(rows, lambda: env.active, image_ocr=False)
    assert not rejected and [z["score"] for z in results.values()] == [18, 84]
    assert env.bodies[-1]["response_format"]["json_schema"]["name"] == "relay_ratings"
    assert env.bodies[-1]["max_tokens"] == 256
    with pytest.raises(RelayAIError):
        await env.ai.review(rows, lambda: env.active, image_ocr=False)
    env.gpt.complete.assert_not_awaited()
    document_text._ocr.assert_not_called()


def test_forward_album_review_is_not_constrained_to_dialogue(env):
    from packages.core.relay_prompts_v2 import build_intake_request
    from packages.core.relay_v2 import PROMPT_VERSION, normalize_v2_config

    album = item(70, "", nodes=[
        dict(speaker="f:alice", text="", images=["secret-image"]) for _ in range(3)
    ])
    rows = [album, item(71, "今天下雨")]
    call, _, schema, keys, rejected = review_request(env, env.cache, rows, image_ocr=False)
    assert not rejected
    fields = schema["json_schema"]["schema"]["properties"]
    assert "涩图" in fields["1"]["properties"]["category"]["enum"]
    assert "涩图" not in fields["2"]["properties"]["category"]["enum"]
    assert "角色写真" not in fields["1"]["properties"]["category"]["enum"]
    assert "角色写真" not in fields["2"]["properties"]["category"]["enum"]
    rated = call.decode(json.dumps({"1": dict(score=82, tag="角色写真"), "2": dict(score=22, tag="平淡对话")}))
    assert rated[keys["1"]]["category"] == "涩图"
    assert rated[keys["1"]]["is_portrait"] and rated[keys["1"]]["review_status"] == "pending"
    assert rated[keys["2"]]["category"] == "屎"
    _, messages, *_ = build_intake_request(env, env.cache, rows, model="qwen", image_ocr=False)
    assert "角色写真" in messages[0]["content"] and "涩图" in messages[0]["content"]
    assert normalize_v2_config({"prompt_version": "relay-v2.0"})["prompt_version"] == PROMPT_VERSION


@pytest.mark.parametrize("tag", ["单纯反应", "仅表达态度", "循环表情"])
def test_reaction_scores_preserved_even_when_model_rates_them_high(tag):
    from packages.core.relay_v2 import (
        REACTION_CATEGORIES, validate_intake_assessment, validate_outbound_assessment,
    )

    result = _decode(json.dumps({"1": dict(score=95, tag=tag)}), {"1": "x"}, {"1": [tag]}, {"1": 1})
    assert result["x"]["score"] == 95 and result["x"]["review_status"] == "skipped"
    for category in REACTION_CATEGORIES:
        common = dict(category=category, reason="反应图", confidence=0.95)
        intake = validate_intake_assessment(
            dict(**common, description="表情", humor_score=96, art_score=90, quality_score=95,
                 context_required=True, context_reason="缺少前文", tags=[]), model="qwen"
        )
        assert intake["score"] == intake["humor_score"] == 96
        assert intake["art_score"] == 90 and intake["review_status"] == "skipped"
        assert not intake["context_required"]
        out = validate_outbound_assessment(dict(**common, score=99, recommend=True), model="gpt")
        assert out["score"] == 99 and out["review_status"] == "skipped" and not out["recommend"]
