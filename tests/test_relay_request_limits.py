"""HTTP 413 is request-local. No real gateway, network, or QQ delivery."""

import base64
import copy
import io
import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from PIL import Image
from pydantic import SecretStr

from packages.core import agent_metrics
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.hybrid import AuxiliaryModelRouter, LocalCall
from packages.core.relay_ai import RelayAI, RelayAIError, _qwen_error
from packages.core.relay_prompts_v2 import build_intake_request, build_outbound_request
from test_relay_ai import env as env, item
from test_relay_retry22 import current_rule, error, job, lab as lab, policy
from test_relay_scoring_v22 import appraisal


@pytest.mark.parametrize(
    "payload", [b'{"error":{"code":413,"type":"context_error"}}', b"<html>too large</html>"]
)
async def test_413_does_not_break_circuit_or_disable_constraints(tmp_path, payload):
    replies = [413, 413, 413, 200]

    def handler(request):
        if replies.pop(0) == 413:
            return httpx.Response(413, content=payload)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "123"}, "finish_reason": "stop"}]}
        )

    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        bot_qq=800,
        owner_qq=900,
        hybrid_enabled=True,
        local_llm_base_url="https://mock.invalid/v1",
        local_llm_model="Qwen-test",
        local_llm_api_key=SecretStr("synthetic-test-key"),
    )
    router = AuxiliaryModelRouter(
        settings, Database(settings.database_path), transport=httpx.MockTransport(handler)
    )
    router.capabilities = {"relay": True, "url": True}
    router.identity = (router.local.url, router.local.model)
    call = LocalCall("sys", {"items": []}, 512, json.loads)
    fmt = {"type": "json_schema", "json_schema": {"name": "relay_intake_v2"}}
    try:
        for _ in range(3):
            result, reason, *_ = await router._request("relay", call, call.messages(), relay_format=fmt)
            assert result is None and reason == "request_too_large"
            exc = _qwen_error(router, "relay", reason)
            assert exc.error_code == reason and "413" in str(exc)
            assert router.capabilities["relay"] is True
            assert not router._bypass("relay") and not router.blocked
        result, reason, *_ = await router._request("relay", call, call.messages(), relay_format=fmt)
        assert not reason and result == 123
    finally:
        await router.close()


def picture(n=900):
    buf = io.BytesIO()
    Image.new("RGB", (n, n - 50), "teal").save(buf, "JPEG")
    return buf.getvalue(), "image/jpeg"


def parts(messages):
    return [p["image_url"]["url"] for p in messages[-1]["content"] if p.get("type") == "image_url"]


@pytest.mark.parametrize("builder,per_item", [(build_intake_request, 512), (build_outbound_request, 384)])
def test_8k_projection_keeps_whole_items_and_counts_response_tokens(env, builder, per_item):
    rows = [item(i, "", image=True) for i in range(1, 5)]
    original = copy.deepcopy(rows)
    pending = rows[:]
    groups = []
    while pending:
        call, msg, fmt, keys, rejected, views = builder(
            env, env.cache, pending, model="qwen", image_ocr=False
        )
        groups.append(list(keys.values()))
        assert len(keys) == views == len(parts(msg)) == len(call.payload["items"])
        assert not rejected and call.max_tokens == per_item * len(keys)
        assert list(keys) == [str(i + 1) for i in range(len(keys))]
        assert [v["nodes"][0]["images"] for v in call.payload["items"]] == [[i + 1] for i in range(views)]
        assert [v["text"] for v in msg[-1]["content"][1:] if v["type"] == "text"] == [
            f"图{i + 1}" for i in range(views)
        ]
        pending = pending[len(keys) :]
    assert groups == [[r["id"] for r in original[:2]], [r["id"] for r in original[2:]]]
    for model, cap in [("gpt", 8192), ("qwen", 16384)]:
        env.settings.local_llm_context_tokens = cap
        call, msg, _, keys, _, views = builder(env, env.cache, rows, model=model, image_ocr=False)
        assert len(keys) == len(parts(msg)) == views == 4
        assert call.max_tokens == 4 * per_item
    assert rows == original


@pytest.mark.parametrize("stage", ["intake", "outbound"])
async def test_remote_limit_splits_persistently_without_offline_backoff(lab, stage):
    current_rule(lab, outbound_model="qwen")
    ids = [lab.add_item(f"素材{i}") for i in range(4)]
    if stage == "outbound":
        assert await lab.rt.v2.step_intake()
    setattr(lab.ai, stage + "_handler", error("request_too_large"))
    assert await getattr(lab.rt.v2, "step_" + stage)()
    records = [job(lab, i, stage) for i in ids]
    assert len({j["batch_group"] for j in records}) == 2
    assert all(j["batch_limit"] == 2 and j["split_depth"] == 1 and "413" in j["error"] for j in records)
    assert not any(j["attempts"] or j["truncation_count"] for j in records)
    assert lab.rt.v2._qwen_offline_until == 0
    lab.restart()
    lab.now += 3
    setattr(lab.ai, stage + "_handler", None)
    for _ in range(2):
        assert await getattr(lab.rt.v2, "step_" + stage)()
    assert all(lab.rt.cache.latest_assessment(i, stage)["status"] == "completed" for i in ids)
    assert not lab.outbox()


@pytest.mark.parametrize("stage", ["intake", "outbound"])
async def test_one_item_shrinks_before_resampling_and_yields_to_other_work(lab, stage):
    current_rule(lab, outbound_model="qwen")
    iid = lab.add_item("", kind="image", img_count=8)
    if stage == "outbound":
        assert await lab.rt.v2.step_intake()
    setattr(lab.ai, stage + "_handler", error("request_too_large"))
    for level in (1, 2, 3):
        assert await getattr(lab.rt.v2, "step_" + stage)()
        j = job(lab, iid, stage)
        assert j["input_level"] == level and j["batch_limit"] == 1
        assert j["attempts"] == 0 and j["next_attempt_at"] <= lab.now + 3 and not j["lease_owner"]
        assert not lab.rt.cache.latest_assessment(iid, stage)
        lab.now += 4
        lab.restart()
    assert await getattr(lab.rt.v2, "step_" + stage)()
    j = job(lab, iid, stage)
    assert j["attempts"] == 1 and j["next_attempt_at"] > lab.now + 5 and j["qwen_retry"]
    assert lab.rt.cache.latest_assessment(iid, stage)["score"] is None
    assert not lab.rt.v2._qwen_offline_until
    setattr(lab.ai, stage + "_handler", None)
    other = lab.add_item("其他任务")
    assert await lab.rt.v2.step_intake()
    if stage == "outbound":
        assert await lab.rt.v2.step_outbound()
    assert lab.rt.cache.latest_assessment(other, stage)["status"] == "completed"
    assert not lab.outbox()


@pytest.mark.parametrize("builder", [build_intake_request, build_outbound_request])
def test_reduced_image_request_preserves_evidence_and_sample_positions(env, builder):
    env.cache.image.return_value = picture()
    env.settings.local_llm_context_tokens = 16384  # server can still impose a smaller limit
    original = item(1, "原始对话不能删", image=True)
    original["nodes"][0]["images"] = [f"source{i}" for i in range(8)]
    raw = copy.deepcopy(original)
    for level, views, side in [(0, 5, 640), (1, 5, 384), (2, 2, 320), (3, 1, 256)]:
        row = dict(original, _qwen_input_level=level)
        call, messages, _, keys, _, seen = builder(
            env, env.cache, [row], model="qwen", image_ocr=False, preferences="偏好示例"
        )
        assert ("owner_preferences" in call.payload) == (level == 0)
        assert seen == len(parts(messages)) == views
        assert "原始对话不能删" in str(call.payload)
        assert "_qwen_input_level" not in str(messages)
        assert all(
            Image.open(io.BytesIO(base64.b64decode(url.split(",")[1]))).width == side
            for url in parts(messages)
        )
        entry = (
            appraisal()
            if builder == build_intake_request
            else dict(category="怪图", score=81, recommend=True, reason="值得转发", confidence=0.9)
        )
        result = call.decode(json.dumps({"items": [dict(entry, id="1")]}))[original["id"]]
        sample = result["samples"]
        assert sample["total"] == 8 and len(sample["positions"]) == views == result["views"]
        assert sample["positions"] == call.payload["items"][0]["sample_positions"]
        assert sample.get("input_level", 0) == level
        if level:
            assert sample["max_side"] == side
    assert raw == original


def attach_gateway(lab, gateway):
    lab.settings.hybrid_enabled = True
    lab.settings.local_llm_base_url = "https://mock.invalid/v1"
    lab.settings.local_llm_model = "Qwen-test"
    lab.settings.local_llm_api_key = SecretStr("synthetic-test-key")
    lab.hybrid = AuxiliaryModelRouter(lab.settings, lab.db, transport=httpx.MockTransport(gateway))
    lab.personal = SimpleNamespace(metrics=agent_metrics.Metrics(lab.settings, lab.db))
    lab.rt.ai = RelayAI(lab, lab.rt.cache)
    lab.rt.ai._vision = lab.rt.ai._qwen()
    lab.rt.cache.image = Mock(return_value=picture())


@pytest.mark.parametrize("stage", ["intake", "outbound"])
async def test_wire_413_does_not_penalize_unsent_jobs(lab, stage):
    """Four leased / two on the wire / only those two may be split."""
    current_rule(lab, outbound_model="qwen")
    policy(lab, image_ocr=False)
    ids = [lab.add_item("", kind="image", img_count=1) for _ in range(4)]
    if stage == "outbound":
        assert await lab.rt.v2.step_intake()
    wire_counts = []

    def gateway(request):
        body = json.loads(request.content)
        count = len(parts(body["messages"]))
        wire_counts.append(count)
        if len(wire_counts) == 1:
            return httpx.Response(413)
        entry = (
            appraisal()
            if stage == "intake"
            else dict(category="怪图", score=81, recommend=True, reason="值得转发", confidence=0.9)
        )
        answer = json.dumps({"items": [dict(entry, id=str(i + 1)) for i in range(count)]})
        return httpx.Response(
            200, json={"choices": [{"message": {"content": answer}, "finish_reason": "stop"}]}
        )

    attach_gateway(lab, gateway)
    step = getattr(lab.rt.v2, "step_" + stage)
    try:
        assert await step()
        jobs = [job(lab, i, stage) for i in ids]
        assert wire_counts == [2], [j["error"] for j in jobs]
        assert all(not j["lease_owner"] and not j["attempts"] for j in jobs)
        split = [j for j in jobs if j["last_error_code"] == "request_too_large"]
        assert len(split) == 2 and all(j["batch_limit"] == 1 for j in split)
        assert sum(not j["split_depth"] and not j["last_error_code"] for j in jobs) == 2
        assert await step()
        lab.now += 3
        for _ in range(2):
            assert await step()
        assert wire_counts == [2, 2, 1, 1]
        assert all(lab.rt.cache.latest_assessment(i, stage)["status"] == "completed" for i in ids)
        assert not lab.outbox()
    finally:
        await lab.hybrid.close()


@pytest.mark.parametrize("builder", [build_intake_request, build_outbound_request])
def test_short_text_keeps_full_batch_at_8k(env, builder):
    rows = [item(i, "一段短的转发记录") for i in range(1, 5)]
    call, messages, _, keys, rejected, views = builder(env, env.cache, rows, model="qwen", image_ocr=False)
    assert list(keys.values()) == [row["id"] for row in rows]
    assert not rejected and views == 0
    assert len(call.payload["items"]) == 4 and isinstance(messages[-1]["content"], str)


@pytest.mark.parametrize("stage", ["intake", "outbound"])
async def test_late_413_cannot_revive_a_cancelled_item(lab, stage):
    current_rule(lab, outbound_model="qwen")
    iid = lab.add_item("", kind="image", img_count=5)
    if stage == "outbound":
        assert await lab.rt.v2.step_intake()

    async def cancel_before_return(*args, **kwargs):
        lab.act("queue_action", id=job(lab, iid, stage)["id"], op="cancel")
        raise RelayAIError("HTTP 413", error_code="request_too_large")

    setattr(lab.ai, stage + "_handler", cancel_before_return)
    assert await getattr(lab.rt.v2, "step_" + stage)()
    lab.now += 600
    lab.restart()
    assert not await getattr(lab.rt.v2, "step_" + stage)()
    row = job(lab, iid, stage)
    assert row["status"] == "cancelled" and not row["input_level"] and not row["lease_owner"]
    assert not lab.rt.cache.latest_assessment(iid, stage) and not lab.outbox()


@pytest.mark.parametrize("stage", ["intake", "outbound"])
@pytest.mark.parametrize("reject_once", [True, False])
async def test_preflight_keeps_all_views_and_skips_redundant_retry(lab, stage, reject_once):
    current_rule(lab, outbound_model="qwen")
    policy(lab, image_ocr=False)
    iid = lab.add_item("", kind="image", img_count=5)
    if stage == "outbound":
        assert await lab.rt.v2.step_intake()
    sent = []

    def gateway(request):
        data = json.loads(request.content)
        shown = parts(data["messages"])
        sent.append([Image.open(io.BytesIO(base64.b64decode(u.split(",")[1]))).width for u in shown])
        assert "owner_preferences" not in str(data)
        if reject_once and len(sent) == 1:
            return httpx.Response(413)
        verdict = (
            appraisal()
            if stage == "intake"
            else dict(category="怪图", score=81, recommend=True, reason="值得转发", confidence=0.9)
        )
        answer = json.dumps({"items": [dict(verdict, id="1")]})
        return httpx.Response(
            200, json={"choices": [{"message": {"content": answer}, "finish_reason": "stop"}]}
        )

    attach_gateway(lab, gateway)
    lab.rt.v2.prefs.retrieve_examples = Mock(return_value="可省略的偏好示例")
    step = getattr(lab.rt.v2, "step_" + stage)
    try:
        assert await step()
        assert sent == [[384] * 5]
        if reject_once:
            assert job(lab, iid, stage)["input_level"] == 2
            lab.now += 3
            assert await step()
            assert sent == [[384] * 5, [320] * 2]
        res = lab.rt.cache.latest_assessment(iid, stage)
        assert res["status"] == "completed" and not res["preference_used"]
        assert res["samples"]["total"] == 5
        assert len(res["samples"]["positions"]) == (2 if reject_once else 5)
        assert bool(res["samples"].get("preflight")) is not reject_once
        with lab.rt.cache._db() as c:
            assert (
                c.execute("SELECT cache_key FROM relay_assessments WHERE id=?", (res["id"],)).fetchone()[0]
                == ""
            )
        assert not lab.outbox()
    finally:
        await lab.hybrid.close()


def test_8k_intake_preserves_all_four_gif_frames_before_request(env):
    buf = io.BytesIO()
    frames = [Image.new("RGB", (500, 350), (i * 48, 20, 60)) for i in range(4)]
    frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:], duration=150)
    env.cache.image.return_value = (buf.getvalue(), "image/gif")
    picture_row = item(1, "", image=True)
    others = [item(2, "保留在原队列")]
    call, msg, _, keys, rejected, views = build_intake_request(
        env, env.cache, [picture_row, *others], model="qwen", image_ocr=False, preferences="可选示例"
    )
    assert views == 4 and len(keys) == 1 and not rejected
    assert all(Image.open(io.BytesIO(base64.b64decode(url.split(",")[1]))).width == 384 for url in parts(msg))
    assert "owner_preferences" not in call.payload
    assert env.cache.image.call_count == 1
    sample = call.decode(json.dumps({"items": [dict(appraisal(), id="1")]}))[picture_row["id"]]["samples"]
    assert sample["preflight"] and sample["positions"] == [1]
    assert sample["views"] == [{"position": 1, "kind": "frames", "count": 4}]


async def test_finished_queue_job_does_not_display_a_pending_retry(lab):
    current_rule(lab, outbound_model="qwen")
    iid = lab.add_item("", kind="image", img_count=4)
    lab.ai.intake_handler = error("request_too_large")
    assert await lab.rt.v2.step_intake()

    def queue_record():
        return next(j for j in lab.rt.queue_view()["items"] if j["item_id"] == iid and j["stage"] == "intake")

    assert "413" in queue_record()["error"]
    lab.ai.intake_handler = None
    lab.now += 3
    assert await lab.rt.v2.step_intake()
    assert lab.rt.cache.latest_assessment(iid, "intake")["status"] == "completed"
    assert not queue_record()["error"] and not queue_record()["last_error_code"]
    assert job(lab, iid, "intake")["last_error_code"] == "request_too_large"


def test_terminal_job_keeps_history_but_hides_old_retry_from_material_detail(lab):
    iid = lab.add_item("", kind="image", img_count=4)
    job_id = job(lab, iid)["id"]
    lab.rt.cache.update_job(job_id, last_error_code="request_too_large", error="HTTP 413，下次单独重试")
    assert "413" in lab.rt.items()["items"][0]["queue"]["error"]
    lab.rt.cache.update_job(job_id, status="intake_done")
    shown = lab.rt.items()["items"][0]["queue"]
    assert not shown["last_error_code"] and not shown["error"]
    assert "413" in job(lab, iid)["error"]
