import json

import pytest

from packages.core.relay_prompts_v2 import build_intake_request
from test_relay_ai import env as env, item
from test_relay_retry22 import error, job, lab as lab
from test_relay_two_prompts import INTAKE, response


@pytest.mark.parametrize("code", ["invalid_json", "invalid_fields"])
async def test_format_retry_isolated_after_restart(lab, code):
    iid = lab.add_item("格式重试")
    lab.ai.intake_handler = error(code)
    assert await lab.rt.v2.step_intake()
    rec = job(lab, iid)
    assert rec["batch_limit"] == 1 and rec["batch_group"]
    lab.restart()
    lab.now = rec["next_attempt_at"] + 1
    captured = []

    async def capture(model, rows, allowed, **kwargs):
        captured.extend(rows)
        return await error(code)(model, rows, allowed)

    lab.ai.intake_handler = capture
    assert await lab.rt.v2.step_intake()
    assert captured[0]["_qwen_format_retry"] == 1
    assert not lab.outbox()


def test_retry_prompt_and_binding(env):
    row = item(3, "合成素材")
    def build(n, model="qwen"):
        return build_intake_request(env, env.cache, [dict(row, _qwen_format_retry=n)],
                                    model=model, vision=False)[0]
    normal, retry, again = map(build, range(3))
    assert normal.system != retry.system != again.system
    assert build(0, "gpt").system == build(1, "gpt").system
    assert normal.payload == retry.payload == again.payload
    assert retry.decode(response(INTAKE))[row["id"]]["score"] == 93
    with pytest.raises(ValueError):
        retry.decode(response(dict(INTAKE, id="2")))
    with pytest.raises(ValueError):
        retry.decode(response(dict(INTAKE, share_score=120)))


def test_single_qwen_intake_accepts_only_unambiguous_wrappers(env):
    row = item(3, "合成素材")
    call = build_intake_request(env, env.cache, [row], model="qwen", vision=False)[0]
    for data in (INTAKE, [INTAKE]):
        assert call.decode(json.dumps(data))[row["id"]]["score"] == 93
    for data in ([INTAKE, INTAKE], dict(INTAKE, target="x"), dict(INTAKE, id="2"),
                 dict(INTAKE, items=None), dict(INTAKE, share_score=-1)):
        with pytest.raises(ValueError):
            call.decode(json.dumps(data))
    gpt = build_intake_request(env, env.cache, [row], model="gpt", vision=False)[0]
    with pytest.raises(ValueError):
        gpt.decode(json.dumps(INTAKE))


@pytest.mark.parametrize("category,state,expected", [
    (" 涩图 ", "", "涩图"), ("fun", "", "屎"), ("art", "", "涩图"),
    ("跳过", "skipped", ""), ("skipped", "skipped", ""), ("待核", "pending", ""),
    (None, "skipped", ""), (None, "pending", ""),
])
def test_qwen_wire_labels_require_an_explicit_decision(env, category, state, expected):
    row = item(3, "合成素材", image=True)
    call = build_intake_request(env, env.cache, [row], model="qwen", image_ocr=False)[0]
    parsed = call.decode(response(dict(INTAKE, category=category, review_status=state)))[row["id"]]
    assert parsed["category"] == expected and parsed["review_status"] == state
    assert parsed["share_score"] == 93 and parsed["art_score"] == 83
    for label, wrong in [("跳过", ""), ("skipped", "pending"), ("待核", "skipped"), (None, ""),
                         ("艺术创作", "skipped"), ({"fun": True}, "skipped")]:
        with pytest.raises(ValueError, match="category"):
            call.decode(response(dict(INTAKE, category=label, review_status=wrong)))


async def test_qwen_outbound_format_retry_stays_in_its_lane(lab):
    from test_relay_retry22 import current_rule

    current_rule(lab, outbound_model="qwen")
    iid = lab.add_item("独立复评格式")
    assert await lab.rt.v2.step_intake()
    lab.ai.outbound_handler = error("invalid_json")
    assert await lab.rt.v2.step_outbound()
    record = job(lab, iid, "outbound")
    assert record["batch_limit"] == 1
    lab.now = record["next_attempt_at"] + 1
    lab.restart()
    captured = []

    async def capture(model, rows, allowed, **kwargs):
        captured.extend(rows)
        return await error("invalid_json")(model, rows, allowed)

    lab.ai.outbound_handler = capture
    assert await lab.rt.v2.step_outbound()
    assert captured[0]["_qwen_format_retry"] == 1
    assert not lab.outbox()


def test_qwen_outbound_retry_preserves_evidence_and_has_no_classification(env):
    from packages.core.relay_prompts_v2 import build_outbound_request
    from test_relay_two_prompts import OUTBOUND

    row = item(5, "合成复评")
    def build(n, model="qwen"):
        return build_outbound_request(env, env.cache, [dict(row, _qwen_format_retry=n)],
                                      model=model, vision=False)[0]
    normal, retry, again = map(build, range(3))
    assert normal.system != retry.system != again.system
    assert build(0, "gpt").system == build(2, "gpt").system
    assert normal.payload == retry.payload == again.payload
    assert "category" not in again.system and "recommend" in again.system
    for text in (response(OUTBOUND), json.dumps(OUTBOUND), json.dumps([OUTBOUND])):
        assert retry.decode(text)[row["id"]]["score"] == 92
    for invalid in ([OUTBOUND, OUTBOUND], dict(OUTBOUND, id="42"), dict(OUTBOUND, send=True)):
        with pytest.raises(ValueError):
            retry.decode(json.dumps(invalid))
    with pytest.raises(ValueError):
        again.decode(response(dict(OUTBOUND, category="屎")))
