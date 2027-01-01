"""Offline relay input policy tests using isolated SQLite and mock transports."""

import json
import uuid
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from packages.core.hybrid import Revoked
from packages.core.profile_memory import ProfileError
from packages.core.relay import RelayStore
from packages.core.relay_ai import RelayAIError, _prepare
from packages.core.relay_delivery import anonymous
from packages.core.relay_prompts_v2 import build_intake_request, build_outbound_request
from packages.core.relay_reactions import _blind_call
from test_relay_ai import SELECT, env as env, item, verified_schema
from test_relay_precheck import run, staged as staged
from test_relay_retry22 import current_rule, job, lab as lab
from test_relay_two_prompts import INTAKE, OUTBOUND, response

GID = "71829343"
TEXT = "名字甲说联系方式 QQ 612345678 或 group@example.org"
NAME = "名字甲问待遇怎么变了"


def enable(env, **changes):
    store = RelayStore(env.settings, env.db, clock=lambda: 100.)
    env.db.set_state("admin_workspace", "8888:groups", dict(at=100, items=[dict(id=GID, name="测试群")]))
    params = dict(gid=GID, rev=0, enabled=True, models=True, images=True, confirmed=True,
                  operation_id=uuid.uuid4().hex)
    store.action("source", params | changes)
    return store


def switch(store, redact):
    src = store.source(GID)
    return store.action("source_text", dict(gid=GID, rev=src["rev"], text_rev=src["text_rev"],
                                            redact_text=redact, confirmed=True, operation_id=uuid.uuid4().hex))


def test_policy_preserves_source_grant_rules_assessments_and_pending_delivery(lab):
    current_rule(lab)
    iid = lab.add_item("这是一件未处理的素材")
    ready = lab.add_item("另一件已确认的素材", enqueue=False)
    preview = lab.act("preview", ids=[ready], targets=["202"])
    lab.act("send", token=preview["token"])
    before = lab.db.get_state("relay", lab.rt.key)
    before_job = job(lab, iid)
    pending = lab.outbox()
    assert pending and pending[0]["status"] == "pending"
    src = before["sources"]["101"]
    assert src["redact_text"] is False and src["text_rev"] == 0
    data = dict(operation_id=uuid.uuid4().hex, confirmed=True, gid="101", rev=src["rev"],
                text_rev=0, redact_text=True)
    for patch in ({"confirmed": False}, {"rev": 0}, {"text_rev": False}, {"redact_text": 1}, {"gid": "202"}):
        with pytest.raises(ProfileError):
            lab.rt.action("source_text", data | patch)
    assert lab.rt.action("source_text", data) == lab.rt.action("source_text", data)
    with pytest.raises(ProfileError):
        lab.rt.action("source_text", dict(data, operation_id=uuid.uuid4().hex))
    lab.restart()
    after = lab.db.get_state("relay", lab.rt.key)
    src.update(redact_text=True, text_rev=1)
    assert after == before
    assert job(lab, iid) == before_job and lab.outbox() == pending
    assert lab.rt.cache.get(iid) and lab.rt.cache.get(ready)
    assert lab.rt.cache.latest_assessment(iid) is None
    lab.add_source()
    assert lab.rt.source(101)["redact_text"] is True


@pytest.mark.parametrize("build", [build_intake_request, build_outbound_request])
async def test_default_plain_source_only_qwen_and_no_private_metadata(env, build):
    store = enable(env)
    cfg = env.db.get_state("relay", store.key)
    for key in ("redact_text", "text_rev", "plain_since"):
        cfg["sources"][GID].pop(key)
    env.db.set_state("relay", store.key, cfg)
    assert store.source(GID)["redact_text"] is False
    row = item(37864921, TEXT + " 验证码 432991 test-local-secret api_key=secret123")
    call, messages, _, keys, rejected, _ = build(env, env.cache, [row], model="qwen", vision=False)
    assert not rejected and call.plain_text_mode
    sent = messages[1]["content"]
    assert TEXT in sent
    assert all(value not in sent for value in (row["id"], row["uid"], row["mid"], row["gid"],
                                                "432991", "test-local-secret", "secret123"))
    if build is build_intake_request:
        second, prompt, *_ = _blind_call(call, messages, keys)
        assert second.plain_text_mode and TEXT in prompt[1]["content"]
    for model, compare in (("gpt", False), ("qwen", True), ("other", False)):
        call, messages, *_ = build(env, env.cache, [dict(row, _compare=compare)], model=model, vision=False)
        assert call is None and not messages
    call, messages, *_ = _prepare(env, env.cache, int(GID), [item(1, NAME)], "", False, "fun")
    assert not call.plain_text_mode and NAME not in messages[1]["content"]
    assert NAME not in str(anonymous([item(1, NAME)]))
    switch(store, True)
    assert build(env, env.cache, [row], model="qwen")[0] is None


async def test_old_queue_cannot_be_upgraded_when_reenabling_plain_text(env):
    store = enable(env, redact_text=True)
    rows = [item(10, NAME, first_seen=99), item(11, NAME, first_seen=101)]
    before, *_ = build_intake_request(env, env.cache, rows, model="qwen")
    assert not before.plain_text_mode and NAME not in str(before.payload)
    switch(store, False)
    after, *_ = build_intake_request(env, env.cache, rows, model="qwen")
    first, second = after.payload["items"]
    assert NAME not in str(first) and NAME in str(second)
    other, *_ = build_intake_request(env, env.cache, [item(12, NAME, gid="102")], model="qwen")
    assert not other.plain_text_mode and NAME not in str(other.payload)


async def test_precheck_plain_input_keeps_anonymous_speakers_and_strips_credentials(staged):
    staged.item["nodes"][0]["text"] = TEXT + " 验证码 772233"
    assert await run(staged, "reaction", "standalone") == "disputed"
    assert len(staged.calls) == 2
    for call in staged.calls:
        payload = call["messages"][1]["content"][0]["text"]
        assert TEXT in payload and json.loads(payload)["items"][0]["nodes"][0]["speaker"] == 1
        assert all(v not in payload for v in ("772233", staged.item["uid"], staged.item["mid"], "secret-image"))


async def test_classic_qwen_review_and_paired_projection(env):
    enable(env)
    row = item(7, NAME)
    env.answers = [SELECT, json.dumps({"1": dict(score=80, tag="剧情反转")}), SELECT]
    await env.run(rows=[row])
    await env.ai.review([row], lambda: True, image_ocr=True)
    assert all(NAME in str(req) for req in env.requests)
    compare = {}
    for model in ("qwen", "gpt"):
        await env.ai.pick(model, [[row]], "", False, lambda: True, compare=compare, lane="blind")
    assert NAME not in str(env.requests[-1]) and env.requests[-1] == env.gpt.complete.call_args.args[0]


@pytest.mark.parametrize("stage,entry", [("intake", INTAKE), ("outbound", OUTBOUND)])
async def test_sent_work_survives_foreground_but_not_policy_changes(env, stage, entry):
    store = enable(env)
    row = item(6, TEXT)
    evaluate = getattr(env.ai, "evaluate_" + stage)

    def reply(messages):
        assert TEXT in str(messages)
        env.ai.metrics.foreground = 1
        output = dict(entry, reason=NAME)
        if stage == "intake":
            output.update(description="名字甲与群友讨论", tags=["名字甲", "612345678"], context_reason=NAME)
        return response(output)

    def change_and_restore(messages):
        switch(store, True)
        switch(store, False)
        return response(entry)

    env.answers = [reply, change_and_restore]
    scores, rejected, _ = await evaluate("qwen", [row], lambda: True, vision=False)
    assert not rejected and scores[row["id"]]["score"] > 0
    assert all(v not in str(scores) for v in ("名字甲", "612345678", "group@example.org"))
    env.ai.metrics.foreground = 0
    with pytest.raises(RelayAIError) as exc:
        await evaluate("qwen", [row], lambda: True, vision=False)
    assert exc.value.error_code == "revoked" and not exc.value.not_sent
    assert len(env.requests) == 2
    env.gpt.complete.assert_not_called()


@pytest.mark.parametrize("reason", ["busy", "foreground"])
async def test_rejected_admission_is_not_model_failure(env, monkeypatch, reason):
    enable(env)
    record = Mock()
    monkeypatch.setattr(env.hybrid.store, "record", record)
    monkeypatch.setattr(env.hybrid, "_request", AsyncMock(return_value=(None, reason, None, None)))
    with pytest.raises(RelayAIError) as exc:
        await env.ai.evaluate_intake("qwen", [item(7, TEXT)], lambda: True, vision=False)
    assert exc.value.error_code == "busy" and exc.value.deferred and exc.value.not_sent
    record.assert_not_called()
    assert not env.requests


async def test_gpt_rejects_plain_projection_even_if_routed_incorrectly(env):
    enable(env)
    call, messages, fmt, keys, *_ = build_intake_request(env, env.cache, [item(3, TEXT)], model="qwen")
    with pytest.raises(Revoked):
        await env.ai._run_v2_call(model="gpt", gid=int(GID), call=call, messages=messages, fmt=fmt,
                                  submitted_ids=keys.values(), authorized=lambda: True)
    env.gpt.complete.assert_not_called()


async def test_model_echoing_email_is_still_rejected(env):
    enable(env)
    env.answers = [response(dict(INTAKE, description=TEXT))]
    with pytest.raises(RelayAIError, match="隐私") as exc:
        await env.ai.evaluate_intake("qwen", [item(8, TEXT)], lambda: True, vision=False)
    assert "group@example.org" not in str(exc.value)
    env.gpt.complete.assert_not_called()


async def test_context_limit_requests_smaller_input_without_reporting_a_413(env):
    verified_schema(env)
    env.answers = [httpx.Response(400, json={"error": {"code": "context_length_exceeded"}})]
    with pytest.raises(RelayAIError, match="上下文超限") as exc:
        await env.ai.evaluate_intake("qwen", [item(8, NAME)], lambda: True, vision=False)
    assert exc.value.error_code == "request_too_large"
    assert exc.value.context_limit and "413" not in str(exc.value) and not exc.value.not_sent
    assert env.hybrid.capabilities.get("relay", True) and len(env.bodies) == 1
    assert exc.value.submitted_ids == {"opaque-8"}


async def test_admission_revoked_before_submission_is_not_charged(env, monkeypatch):
    monkeypatch.setattr(env.hybrid, "_request", AsyncMock(side_effect=Revoked(not_sent=True)))
    with pytest.raises(RelayAIError, match="授权") as exc:
        await env.ai.evaluate_intake("qwen", [item(8, NAME)], lambda: True, vision=False)
    assert exc.value.error_code == "revoked" and exc.value.not_sent
    assert not env.requests


async def test_credentials_only_and_cross_source_material_fail_closed(env):
    enable(env)
    row = item(8, "验证码 543210")
    call, messages, _, _, rejected, _ = build_intake_request(env, env.cache, [row], model="qwen")
    assert call is None and not messages and rejected == {row["id"]: "privacy"}
    with pytest.raises(ValueError):
        _prepare(env, env.cache, int(GID), [item(1, TEXT), item(2, TEXT, gid="102")], "", False,
                 "fun", model="qwen")


async def test_policy_revoked_between_projection_and_dispatch(env, monkeypatch):
    store = enable(env)
    original = env.hybrid._request

    async def change(*args, **kwargs):
        switch(store, True)
        return await original(*args, **kwargs)

    monkeypatch.setattr(env.hybrid, "_request", change)
    with pytest.raises(RelayAIError) as exc:
        await env.ai.evaluate_outbound("qwen", [item(8, TEXT)], lambda: True, vision=False)
    assert exc.value.error_code == "revoked" and exc.value.not_sent
    assert not env.requests and not env.gpt.complete.called


async def test_reaction_followup_not_admitted_is_not_counted_as_http_failure(env, monkeypatch):
    enable(env)
    env.answers = [response(dict(INTAKE, category="", review_status="skipped", is_reaction=True))]
    original = env.hybrid._request

    async def unavailable_after_intake(*args, **kwargs):
        if env.requests:
            return None, "busy", None, None
        return await original(*args, **kwargs)

    monkeypatch.setattr(env.hybrid, "_request", unavailable_after_intake)
    row = item(15, "名字甲讨论 token 上限")
    scores, _, usage = await env.ai.evaluate_intake("qwen", [row], lambda: True, vision=False)
    assert len(env.requests) == 1 and "名字甲讨论 token 上限" in str(env.requests)
    assert scores[row["id"]]["reaction_check"] == "unavailable"
    assert "reaction_usage" not in usage


async def test_source_text_does_not_grant_model_or_image_access(env):
    store = enable(env, models=False, images=False, redact_text=True)
    switch(store, False)
    src = store.source(GID)
    assert src["enabled"] and not src["models"] and not src["images"]
    call, *_ = build_intake_request(env, env.cache, [item(25, NAME)], model="qwen")
    assert not call.plain_text_mode and NAME not in str(call.payload)


def test_upgrade_preserves_queued_text_policy_and_restart_does_not_shift_boundary(lab):
    cfg = lab.db.get_state("relay", lab.rt.key)
    before = cfg["sources"]["101"]
    for key in ("redact_text", "text_rev", "plain_since"):
        before.pop(key)
    lab.db.set_state("relay", lab.rt.key, cfg)
    iid = lab.add_item("群友提供了一段素材")
    queued = job(lab, iid)
    cutoff = lab.now
    lab.restart()
    assert lab.rt.source(101) == dict(before, redact_text=False, text_rev=0, plain_since=cutoff)
    assert job(lab, iid) == queued
    lab.now += 150
    newer = lab.add_item("群友提供了另一段素材")
    lab.restart()
    assert lab.rt.source(101)["plain_since"] == cutoff
    rows = [lab.rt.cache.get(key) for key in (iid, newer)]
    call, *_ = build_intake_request(lab, lab.rt.cache, rows, model="qwen", vision=False)
    a, b = call.payload["items"]
    assert "群友提供" not in str(a) and "群友提供" in str(b)
