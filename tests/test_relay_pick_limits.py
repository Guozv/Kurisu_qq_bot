"""Offline gateway checks for the legacy admin trial and blind comparison."""

import base64
import copy
import io
import json

import httpx
import pytest
from PIL import Image

from packages.core import relay_ai
from packages.core.relay_ai import RelayAIError
from test_relay_ai import SELECT, classified, env as env, item, verified_schema


def picture(env, side=900):
    buf = io.BytesIO()
    Image.new("RGB", (side, side), "teal").save(buf, "JPEG")
    env.cache.image.return_value = buf.getvalue(), "image/jpeg"
    env.ai._vision = env.ai._qwen()
    verified_schema(env)


def gallery(count):
    row = item(1, "", image=True)
    row["nodes"][0]["images"] = [f"source-{i}" for i in range(count)]
    return row


def unpack(messages):
    text, *parts = messages[1]["content"]
    sizes = []
    for part in parts:
        data = base64.b64decode(part["image_url"]["url"].split(",")[1])
        with Image.open(io.BytesIO(data)) as image:
            sizes.append(image.width)
    return json.loads(text["text"]), sizes


async def trial(env, rows, *, lane="fun", model="qwen", compare=None):
    return await env.ai.pick(
        model,
        [[r] for r in rows],
        "保留补充标准",
        True,
        lambda: env.active,
        lane=lane,
        compare=compare,
        image_ocr=False,
    )


@pytest.mark.parametrize("cap,counts", [(8192, [2, 1]), (16384, [4, 2])])
async def test_trial_shrinks_only_the_submitted_prefix(env, cap, counts):
    picture(env)
    env.settings.local_llm_context_tokens = cap
    rows = [item(i, "", image=True) for i in range(1, 5)]
    env.answers = [httpx.Response(413), classified("漫画", "反转")]
    pick = await trial(env, rows)
    assert pick["_screened"] == [r["id"] for r in rows[: counts[-1]]]
    assert pick["ids"] == [rows[0]["id"]] and not pick["_rejected"]
    assert not env.gpt.complete.called
    assert env.cache.image.call_count == 4
    for body, n in zip(env.bodies, counts, strict=True):
        payload, widths = unpack(body["messages"])
        assert widths == [640] * n
        assert [r["nodes"][0]["images"] for (r,) in payload["groups"]] == [[i + 1] for i in range(n)]
        fields = body["response_format"]["json_schema"]["schema"]["properties"]
        assert fields["ids"]["items"]["enum"] == list(range(1, n + 1))
    # The context limit belongs to Qwen, never a standalone GPT trial.
    env.gpt_answer = classified("漫画", "反转")
    assert len((await trial(env, rows, model="gpt"))["_screened"]) == 4


@pytest.mark.parametrize(
    "lane,answer",
    [
        ("fun", classified("漫画", "反转")),
        ("art", classified("插画", "插画")),
        ("art_extended", json.dumps({
            "ids": [1], "score": 98, "category": "涩图", "description": "成人角色摄影",
            "review_status": "", "is_portrait": True, "is_reaction": False, "context_required": False,
        })),
    ],
)
async def test_large_singleton_keeps_standard_and_all_views_before_resampling(env, lane, answer):
    picture(env)
    row = gallery(8)
    if lane == "art_extended":
        row["kind"] = "forward"
        row["nodes"][0]["text"] = "《春日图集》"
    original = copy.deepcopy(row)
    env.answers = [httpx.Response(413), httpx.Response(413), answer]
    pick = await trial(env, [row], lane=lane)
    assert row == original
    assert pick["ids"] == pick["_screened"] == [row["id"]]
    assert not pick["_rejected"] and not env.gpt.complete.called
    expected = [(384, [1, 3, 5, 6, 8]), (320, [1, 8]), (256, [1])]
    for messages, (side, positions) in zip(env.requests, expected, strict=True):
        payload, widths = unpack(messages)
        [[record]] = payload["groups"]
        assert payload["standard"] == "保留补充标准"
        assert record["image_count"] == 8 and record["sample_positions"] == positions
        assert widths == [side] * len(positions)
        assert "source-" not in str(messages)


async def test_trial_excludes_unsent_ordinals_from_decoder_and_separates_privacy_vetoes(env):
    picture(env)
    rows = [item(8, "密码"), *[item(i, "", image=True) for i in range(1, 4)]]
    answer = classified("漫画", "反转")
    env.answers = [answer, answer.replace("[1]", "[3]")]
    result = await trial(env, rows)
    assert result["_screened"] == ["opaque-1", "opaque-2"]
    assert result["_rejected"] == {"opaque-8": "privacy"}
    with pytest.raises(RelayAIError, match="格式无效"):
        await trial(env, rows)
    assert len(env.requests) == 2 and not env.gpt.complete.called


async def test_preflight_can_reduce_sampling_without_truncating_a_long_forward(env):
    picture(env)
    row = gallery(8)
    row["kind"] = "forward"
    text = "完整铺垫" * 500 + "最后的反转"
    row["nodes"][0]["text"] = text
    env.answers = [SELECT]
    pick = await trial(env, [row, item(2, "留到下一轮")])
    assert pick["ids"] == pick["_screened"] == [row["id"]]
    assert not pick["_rejected"] and len(env.requests) == 1
    payload, widths = unpack(env.requests[0])
    [[record]] = payload["groups"]
    assert record["nodes"][0]["text"] == text
    assert widths == [320, 320] and record["sample_positions"] == [1, 8]


async def test_blind_replays_final_projection_only_and_refuses_changed_material(env, monkeypatch):
    monkeypatch.setattr(relay_ai.document_text, "_ocr", lambda _: "")
    picture(env)
    rows = [gallery(5), item(2, "这条不能混入缩批重试")]
    env.gpt_answer = classified("漫画", "反转")
    env.answers = [httpx.Response(413), env.gpt_answer]
    compare = {}
    pick = await trial(env, rows, lane="blind", compare=compare)
    assert len(env.requests) == 2 and unpack(env.requests[-1])[1] == [320] * 2
    assert compare["ids"] == pick["ids"] == [rows[0]["id"]]
    assert not env.gpt.complete.called
    # The engine keeps only the projection while waiting for a GPT slot.
    resumed = {"projection": compare["projection"]}
    await trial(env, rows, lane="blind", model="gpt", compare=resumed)
    assert env.gpt.complete.call_args.args[0] == env.requests[-1]
    picture(env, 128)
    with pytest.raises(RelayAIError, match="材料已变化"):
        await trial(env, rows, lane="blind", model="gpt", compare=resumed)
    assert env.gpt.complete.await_count == 1


async def test_413_never_replays_unchanged_tiny_images_or_commits_a_blind_result(env, monkeypatch):
    monkeypatch.setattr(relay_ai.document_text, "_ocr", lambda _: "")
    picture(env, 32)
    env.answers = [httpx.Response(413) for _ in range(4)]
    compare = {}
    with pytest.raises(RelayAIError, match="413") as err:
        await trial(env, [gallery(1)], lane="blind", compare=compare)
    assert err.value.submitted_ids == {"opaque-1"}
    sizes = [len(json.dumps(messages)) for messages in env.requests]
    assert 1 <= len(sizes) <= 2 and sizes == sorted(set(sizes), reverse=True)
    assert not compare and not env.gpt.complete.called


async def test_revocation_during_retry_preparation_stops_before_second_request(env, monkeypatch):
    picture(env)
    env.answers = [httpx.Response(413), classified("漫画", "反转")]
    encode = relay_ai._preview_part

    def revoke(panel, side):
        if env.requests:
            env.active = False
        return encode(panel, side)

    monkeypatch.setattr(relay_ai, "_preview_part", revoke)
    with pytest.raises(RelayAIError, match="授权"):
        await trial(env, [gallery(5)])
    assert len(env.requests) == 1 and not env.gpt.complete.called


async def test_text_preserves_whole_records_and_does_not_retry_unchanged_413(env):
    rows = [item(i, "一段很短的对话") for i in range(1, 5)]
    env.answers = [SELECT, httpx.Response(413)]
    assert (await env.run(rows=rows))["_screened"] == [r["id"] for r in rows]
    with pytest.raises(RelayAIError, match="413"):
        await env.run(rows=rows[:1])
    oversized = await env.run(rows=[item(8, "完整对话" * 1000)])
    assert oversized["_screened"] == [] and oversized["_rejected"] == {"opaque-8": "input_limit"}
    assert len(env.requests) == 2 and not env.gpt.complete.called


async def test_old_portrait_reply_cannot_authorize_a_new_trial(env):
    picture(env)
    env.answers = [classified("成人Cosplay", "成人Cosplay")]
    pick = await trial(env, [gallery(2)], lane="art_extended")
    assert pick["ids"] == [] and not env.gpt.complete.called
    assert pick["review_status"] == "pending" and pick["skip_code"] == "unsuitable"
