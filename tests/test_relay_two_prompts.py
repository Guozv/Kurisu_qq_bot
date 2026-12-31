"""Offline wire contract for the two Relay V2 scoring stages."""

import json

import pytest

from packages.core.relay_prompts_v2 import build_intake_request, build_outbound_request
from test_relay_ai import env as env, item


COMMON = dict(id="1", review_status="", is_portrait=False, is_reaction=False, confidence=0.95, reason="可分享")
INTAKE = dict(
    **COMMON, category="屎", description="剧情有槽点", share_score=93, art_score=83, quality_score=89,
    context_required=False, context_reason="", tags=[],
)
OUTBOUND = dict(**COMMON, score=92, recommend=True)


def response(*entries):
    return json.dumps({"items": entries})


@pytest.mark.parametrize("builder,entry", [(build_intake_request, INTAKE), (build_outbound_request, OUTBOUND)])
def test_strict_schema_and_per_item_validation(env, builder, entry):
    rows = [item(n, "", image=True) for n in (1, 2)]
    call, messages, fmt, keys, rejected, views = builder(env, env.cache, rows, model="qwen", image_ocr=False)
    assert not rejected and views == 2 and len(keys) == 2
    assert "allowed_categories" not in str(call.payload)
    assert "art_subject" not in messages[0]["content"]
    fields = fmt["json_schema"]["schema"]["properties"]["items"]["items"]
    props = fields["properties"]
    assert fields["additionalProperties"] is False
    assert set(fields["required"]) == props.keys() == entry.keys()
    assert props["review_status"]["enum"] == ["", "pending", "skipped"]
    assert props["is_portrait"] == props["is_reaction"] == {"type": "boolean"}
    if builder is build_intake_request:
        assert props["category"]["enum"] == ["屎", "涩图", ""]
        assert "主要分享目的" in messages[0]["content"]
    else:
        assert "category" not in messages[0]["content"]
        assert "intake_hint" not in str(call.payload)
    second = dict(entry, id="2")
    assert set(call.decode(response(second, entry))) == set(keys.values())
    for name in entry:
        without = {k: v for k, v in entry.items() if k != name}
        if name == "id":
            with pytest.raises(ValueError, match="id"):
                call.decode(response(without, second))
            continue
        result = call.decode(response(without, second))
        if name in {"description", "tags", "reason", "context_reason", "quality_score", "confidence"}:
            assert not result.errors and set(result) == set(keys.values())
        else:
            assert list(result) == [keys["2"]] and name in result.errors[keys["1"]]
    for bad in ("2", "3", True, False, 1.0, None, "1 ", "01", [], {}):
        with pytest.raises(ValueError, match="id"):
            call.decode(response(dict(entry, id=bad), second))
    for patch in (
        {"is_portrait": 1}, {"is_reaction": "false"}, {"review_status": "approved"},
        {"category": "怪图"}, {"art_subject": "其他"}, {"confidence": True},
    ):
        result = call.decode(response(dict(entry, **patch), second))
        assert list(result) == [keys["2"]] and list(result.errors) == [keys["1"]]
        with pytest.raises(ValueError):
            call.decode(response(dict(entry, **patch)))
    incomplete = call.decode(response(entry))
    assert list(incomplete) == [keys["1"]] and list(incomplete.errors) == [keys["2"]]
    with pytest.raises(ValueError):
        call.decode(json.dumps({"items": [entry, second], "category": "屎"}))
    with pytest.raises(ValueError):
        call.decode(response(entry, second).replace('"id": "1"', '"id": "1", "id": "1"'))


def test_intake_separates_purpose_from_screening(env):
    row = item(1, "", image=True)
    call, *_ = build_intake_request(env, env.cache, [row], model="gpt", image_ocr=False)
    for category in ("屎", "涩图"):
        verdict = call.decode(response(dict(INTAKE, category=category, tags=["Cosplay"])))[row["id"]]
        assert verdict["category"] == category and not verdict["is_portrait"]
    uncertain = dict(INTAKE, category="涩图", review_status="pending", is_portrait=True)
    verdict = call.decode(response(uncertain))[row["id"]]
    assert verdict["review_status"] == "pending" and verdict["is_portrait"]
    archived = dict(INTAKE, category="", review_status="skipped", is_reaction=True)
    verdict = call.decode(response(archived))[row["id"]]
    assert not verdict["category"] and verdict["is_reaction"]
    assert (verdict["share_score"], verdict["art_score"], verdict["quality_score"]) == (93, 83, 89)


@pytest.mark.parametrize("lane,category", [("fun", "屎"), ("art", "涩图"), ("art_extended", "涩图")])
def test_server_assigns_lane_and_enforces_outbound_exclusions(env, lane, category):
    row = item(1, "", image=True)
    call, *_ = build_outbound_request(env, env.cache, [row], model="gpt", lane=lane, image_ocr=False)
    portraits = lane == "art_extended"
    assert call.payload["rule"]["lane"] == ("art" if portraits else lane)
    assert call.payload["rule"]["art_portraits"] is portraits
    for patch, expected in (
        ({}, True), ({"is_portrait": True}, portraits), ({"is_reaction": True}, False),
        ({"review_status": "pending", "is_portrait": True}, False), ({"review_status": "skipped"}, False),
    ):
        verdict = call.decode(response(dict(OUTBOUND, **patch)))[row["id"]]
        assert verdict["category"] == category
        assert verdict["recommend"] is expected
    for override in ("屎", "涩图", ""):
        with pytest.raises(ValueError):
            call.decode(response(dict(OUTBOUND, category=override)))


def test_requires_context_is_enforced_per_item(env):
    empty = {"author": "群友 A", "before": [], "after": []}
    linked = dict(empty, before=[{"speaker": "群友 B", "text": "关联讨论"}])
    rows = [
        item(1, "", image=True, context_required=True, context=empty),
        item(2, "", image=True, context_required=True, context=linked),
    ]
    intake, *_ = build_intake_request(env, env.cache, rows, model="qwen", image_ocr=False)
    results = intake.decode(response(INTAKE, dict(INTAKE, id="2", category="涩图")))
    assert results[rows[0]["id"]]["context_required"]
    assert results[rows[1]["id"]]["review_status"] == "pending"

    call, *_ = build_outbound_request(env, env.cache, rows, model="gpt", image_ocr=False)
    assert "context" not in call.payload["items"][0]
    assert call.payload["items"][1]["context"] == linked
    results = call.decode(response(OUTBOUND, dict(OUTBOUND, id="2")))
    assert all(entry["context_required"] for entry in results.values())
    assert not results[rows[0]["id"]]["recommend"]
    assert results[rows[1]["id"]]["recommend"]
