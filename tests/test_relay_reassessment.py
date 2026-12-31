"""V2.5 comparisons never authorize a delivery or modify live review history."""

import pytest

from packages.core.profile_memory import ProfileError
from packages.core.relay_ai import RelayAIError
from packages.core.relay_reassessment import (
    comparison_view,
    lease_comparison,
    start_reassessment,
    update_comparison,
)
from packages.core.relay_stages.reassessment import step_reassessment
from test_admin_management import client, env as env, login
from test_relay_two_routes import first, history, ready, second
from test_relay_v2 import lab as lab


def rejected(lab, status="intake_below", *, kind="image", age=61, gid="101"):
    iid = lab.add_item(kind=kind, age=age, gid=gid)
    cache = lab.rt.cache
    cache.save_assessment(iid, gid, first("屎", share_score=13, reason="旧评分"))
    cache.enqueue_job(iid, gid, "intake", model="qwen", status=status)
    return iid


async def test_isolated_pair_and_archived_reaction_persist_no_send(lab):
    _, art = ready(lab)
    plain = rejected(lab)
    reaction = rejected(lab, age=62)
    lab.rt.cache.archive_reaction_item(reaction)
    lab.ai.intake_fn = lambda row, _: first() if row["id"] == reaction else first("屎", share_score=12)
    lab.ai.outbound_fn = lambda *_: second(score=78)
    old = history(lab.rt.cache)
    assert comparison_view(lab.rt) == {"batch": None, "total": 0, "items": []}
    assert start_reassessment(lab.rt, "run01")
    assert not start_reassessment(lab.rt, "run01")
    assert comparison_view(lab.rt)["total"] == 2
    assert await step_reassessment(lab.rt.v2)
    assert comparison_view(lab.rt)["batch"]["completed"] == 1
    lab.restart()
    assert await step_reassessment(lab.rt.v2)
    assert not await step_reassessment(lab.rt.v2)
    assert len(lab.ai.intake_calls) == len(lab.ai.outbound_calls) == 1
    assert lab.ai.outbound_calls[0]["model"] == lab.ai.intake_calls[0]["model"] == "qwen"
    assert lab.ai.outbound_calls[0]["ids"] == [reaction]
    assert lab.ai.outbound_calls[0]["intake_hints"] is None
    summary = comparison_view(lab.rt, recommended=True)
    assert summary["total"] == summary["batch"]["recommended"] == 1
    assert summary["batch"]["completed"] == 2 and summary["batch"]["status"] == "completed"
    [entry] = summary["items"]
    assert entry["archived"] and entry["recommended"]
    assert entry["old_intake"]["score"] == 13 and entry["new_intake"]["score"] == 85
    assert entry["new_outbound"]["score"] == 78
    assert entry["nodes"][0]["speaker"] == "群友 A" and "uid" not in entry
    assert comparison_view(lab.rt, limit=1)["items"][0]["id"] == plain
    assert comparison_view(lab.rt, limit=1, offset=1)["items"] == [entry]
    assert history(lab.rt.cache) == old
    assert lab.rt.cache.get(reaction)["archived"]
    assert lab.rt.cache.delivery_category(reaction) == "屎"
    assert not lab.rt.catchup_preview(art["id"])["count"]
    with pytest.raises(ProfileError):
        lab.act("preview", ids=[reaction], targets=["303"])
    assert not await lab.rt.v2.step_delivery()
    assert not lab.outbox()
    lab.rt.capture.napcat.call.assert_not_awaited()
    with lab.rt.cache._db() as conn:
        assert set(conn.execute("SELECT model,origin FROM relay_usage_origins").fetchone()) == {
            "qwen",
            "reassessment",
        }


async def test_content_only_snapshot_delivery_and_privacy_exclusions(lab):
    ready(lab)
    good = [
        rejected(lab, status)
        for status in (
            "category_mismatch",
            "intake_below",
            "outbound_below",
            "missing_context",
            "review_pending",
            "skipped",
        )
    ]
    for status in (
        "review_only",
        "delivery_uncertain",
        "sent",
        "cancelled",
        "waiting_manual",
        "revoked",
        "in_outbox",
        "delivery_failed",
        "pending_intake",
        "model_unavailable",
    ):
        rejected(lab, status)
    excluded = rejected(lab)
    lab.rt.cache.exclude(excluded, True)
    rejected(lab, age=86401)
    protected = rejected(lab, "category_mismatch")
    with lab.rt.cache._db(write=True) as c:
        c.execute(
            "UPDATE relay_evaluation_jobs SET skip_reason='本地安全检查未通过：privacy' WHERE item_id=?",
            (protected,),
        )
    # Even without an outbox row, a recorded attempt must be treated as uncertain.
    sent = rejected(lab)
    with lab.db.transaction() as c:
        c.execute(
            "INSERT INTO relay_deliveries(scope,id,ids) VALUES (?, 'unknown', json_array(?))",
            (lab.rt.key, sent),
        )
    lab.add_source("102", images=False)
    rejected(lab, gid="102")
    assert start_reassessment(lab.rt, "frozen")
    assert set(row["id"] for row in comparison_view(lab.rt)["items"]) == set(good)
    rejected(lab)
    assert not start_reassessment(lab.rt, "frozen")
    assert comparison_view(lab.rt)["total"] == 6
    lab.rt.cache.delete(good[0])
    assert comparison_view(lab.rt)["total"] == 5
    lab.now += 72 * 3600 + 1
    lab.rt.cache.prune()
    assert comparison_view(lab.rt)["batch"] is None


async def test_reassessment_pauses_resumes_and_inflight_revocation_wins(lab):
    ready(lab)
    key = rejected(lab)
    start_reassessment(lab.rt, "pausable")
    cfg = lab.db.get_state("relay", lab.rt.key)
    cfg["v2"]["history_paused"] = True
    lab.db.set_state("relay", lab.rt.key, cfg)
    assert not await step_reassessment(lab.rt.v2)
    assert comparison_view(lab.rt)["batch"]["status"] == "paused"
    cfg["v2"]["history_paused"] = False
    lab.db.set_state("relay", lab.rt.key, cfg)
    lab.ai.hook_intake = lambda: lab.rt.cache.exclude(key, True)
    assert await step_reassessment(lab.rt.v2)
    assert comparison_view(lab.rt)["total"] == 0
    with lab.rt.cache._db() as c:
        assert tuple(c.execute("SELECT status, new_intake FROM relay_comparison_items").fetchone()) == (
            "skipped",
            None,
        )
    assert not lab.ai.outbound_calls and not lab.outbox()


async def test_rule_or_source_revision_invalidates_snapshot(lab):
    rule, _ = ready(lab)
    rejected(lab)
    start_reassessment(lab.rt, "rev")
    cfg = lab.db.get_state("relay", lab.rt.key)
    cfg["rules"][rule["id"]]["rev"] += 1
    lab.db.set_state("relay", lab.rt.key, cfg)
    assert await step_reassessment(lab.rt.v2)
    assert not lab.ai.intake_calls
    assert comparison_view(lab.rt)["batch"]["skipped"] == 1


async def test_lease_expiration_and_newer_lease_wins(lab):
    ready(lab)
    rejected(lab)
    start_reassessment(lab.rt, "lease")
    [old] = lease_comparison(lab.rt.cache, 1)
    assert not lease_comparison(lab.rt.cache, 1)
    lab.now += 301
    [current] = lease_comparison(lab.rt.cache, 1)
    assert not update_comparison(lab.rt.cache, old, status="completed", recommended=True)
    assert update_comparison(lab.rt.cache, current, status="failed")
    assert comparison_view(lab.rt)["batch"]["failed"] == 1


async def test_reassessment_only_failed_item_retried_no_fake_zero(lab):
    ready(lab)
    a, b = rejected(lab), rejected(lab)
    start_reassessment(lab.rt, "partial")

    async def partial(*_args, **_kwargs):
        return {a: first("屎", share_score=12)}, {}, {"item_errors": {b: "字段无效：score"}}

    normal = lab.ai.evaluate_intake
    lab.ai.evaluate_intake = partial
    assert await step_reassessment(lab.rt.v2)
    data = {x["id"]: x for x in comparison_view(lab.rt)["items"]}
    assert data[a]["new_intake"]["score"] == 12 and data[b]["new_intake"] is None
    assert data[b]["attempts"] == 1 and data[b]["next_attempt_at"] > lab.now
    assert not await step_reassessment(lab.rt.v2)
    lab.ai.evaluate_intake = normal
    lab.ai.fail_intake = RelayAIError("HTTP 400", error_code="bad_request")
    for _ in range(2):
        lab.now += 121
        assert await step_reassessment(lab.rt.v2)
        assert lab.ai.intake_calls[-1]["ids"] == [b]
    assert comparison_view(lab.rt)["batch"]["failed"] == 1
    assert not lab.ai.outbound_calls and not lab.outbox()


async def test_dependent_image_missing_discussion_never_invents_context(lab):
    ready(lab)
    key = rejected(lab)
    start_reassessment(lab.rt, "ctx")
    lab.ai.intake_fn = lambda *_: first("屎", context_required=True)
    assert await step_reassessment(lab.rt.v2)
    assert await step_reassessment(lab.rt.v2)
    [row] = comparison_view(lab.rt)["items"]
    assert not row["recommended"] and "待核" in row["reason"]
    assert not lab.rt.cache.get(key).get("context_required")
    assert not lab.ai.outbound_calls and not lab.outbox()
    assert all(a.args[0] == "get_group_msg_history" for a in lab.rt.capture.napcat.call.await_args_list)


async def test_comparison_api_owner_only_and_read_only(env):
    async with client(env) as c:
        routes = ["/api/workspace/relay/reassessment", "/console/api/workspace/relay/reassessment"]
        for url in routes:
            assert (await c.get(url)).status_code == 401
        await login(c)
        for url in routes:
            result = await c.get(url)
            assert result.status_code == 200 and result.json() == {"batch": None, "items": [], "total": 0}
            assert (await c.get(url + "?limit=81")).status_code == 422
            assert (await c.post(url)).status_code >= 400


@pytest.mark.parametrize("stage", ["intake", "outbound"])
async def test_live_batch_saves_valid_sibling_and_retries_only_broken_result(lab, stage):
    lab.add_source()
    lab.enable_v2()
    lab.add_rule(outbound_model="qwen")
    known = lab.advance_new_item()
    broken = lab.advance_new_item()
    lab.ai.intake_fn = lambda *_: first("屎")
    if stage == "outbound":
        assert await lab.rt.v2.step_intake()

    async def partial(*args, **kw):
        assert {row["id"] for row in args[1]} == {known, broken}
        good = first("屎") if stage == "intake" else second("fun")
        return {known: good}, {}, {"item_errors": {broken: "字段无效：score"}}

    setattr(lab.ai, "evaluate_" + stage, partial)
    assert await getattr(lab.rt.v2, "step_" + stage)()
    good = lab.rt.cache.latest_assessment(known, stage)
    bad = lab.rt.cache.latest_assessment(broken, stage)
    assert good["status"] == "completed" and good["score"] >= 75
    assert bad["status"] == "invalid_output" and bad["score"] is None
    with lab.rt.cache._db() as conn:
        task = conn.execute(
            "SELECT * FROM relay_evaluation_jobs WHERE stage=? AND item_id=?", (stage, broken)
        ).fetchone()
        assert task["last_error_code"] == "invalid_fields" and "score" in task["error"]
        assert task["batch_limit"] == 1 and task["next_attempt_at"] > lab.now
        assert not conn.execute(
            "SELECT 1 FROM relay_evaluation_jobs WHERE item_id=? AND stage='delivery'", (broken,)
        ).fetchone()
    assert not lab.outbox()


async def test_comparison_respects_source_pause_and_late_candidate_cancel(lab):
    rule, _ = ready(lab)
    key = rejected(lab)
    start_reassessment(lab.rt, "source")
    cfg = lab.db.get_state("relay", lab.rt.key)
    cfg["v2"]["source_intake_models"] = {"101": "paused"}
    lab.db.set_state("relay", lab.rt.key, cfg)
    assert await step_reassessment(lab.rt.v2)
    assert not lab.ai.intake_calls
    assert comparison_view(lab.rt)["batch"]["status"] == "paused"
    cfg["v2"]["source_intake_models"] = {}
    lab.db.set_state("relay", lab.rt.key, cfg)
    lab.now += 20
    lab.rt.cache.upsert_candidate(key, "101", rule["id"], status="cancelled")
    assert await step_reassessment(lab.rt.v2)
    assert not lab.ai.intake_calls
    assert comparison_view(lab.rt)["batch"]["skipped"] == 1


async def test_comparison_queue_gives_live_work_priority_and_shrinks_on_413(lab):
    ready(lab)
    rejected(lab)
    start_reassessment(lab.rt, "size")
    async with lab.rt.v2.qwen_semaphore:
        assert not await step_reassessment(lab.rt.v2)
    lab.rt.v2._outbound_waiting_qwen = 1
    assert not await step_reassessment(lab.rt.v2)
    lab.rt.v2._outbound_waiting_qwen = 0
    levels = []

    async def oversized(model, rows, allowed, **kwargs):
        assert model == "qwen" and allowed()
        levels.append(rows[0]["_qwen_input_level"])
        if levels[-1] < 3:
            raise RelayAIError("HTTP 413", error_code="request_too_large")
        return {rows[0]["id"]: first("屎", share_score=12)}, {}, {}

    lab.ai.evaluate_intake = oversized
    for _ in range(4):
        assert await step_reassessment(lab.rt.v2)
        lab.now += 2
    assert levels == [0, 1, 2, 3]
    assert comparison_view(lab.rt)["batch"]["completed"] == 1
    assert not lab.outbox()


async def test_mixed_forward_compares_once_and_cannot_widen_manual_projection(lab):
    ready(lab)
    key = rejected(lab, kind="forward")
    cache = lab.rt.cache
    with cache._db(write=True) as conn:
        conn.execute(
            """UPDATE items SET payload=json_set(payload,'$.nodes[0].images',json_array('img'))
                        WHERE id=?""",
            (key,),
        )
        conn.execute("INSERT INTO images VALUES (?,?,?,?)", (key, "img", "image/png", b"fixture"))
    before = history(cache)
    start_reassessment(lab.rt, "mixed")
    lab.ai.intake_fn = lambda *_: first()
    lab.ai.outbound_fn = lambda *_: second(score=85)
    for _ in range(2):
        assert await step_reassessment(lab.rt.v2)
    assert comparison_view(lab.rt, recommended=True)["total"] == 1
    assert lab.ai.outbound_calls[0]["lane"] == "art_extended"
    assert history(cache) == before and cache.delivery_category(key) == "屎"
    assert not lab.outbox()


async def test_live_malformed_batch_is_split_and_does_not_pause_other_stages(lab):
    lab.add_source()
    lab.enable_v2()
    lab.add_rule(outbound_model="qwen")
    keys = [lab.advance_new_item() for _ in range(2)]
    lab.ai.fail_intake = RelayAIError("字段无效：id", error_code="invalid_fields")
    assert await lab.rt.v2.step_intake()
    with lab.rt.cache._db() as conn:
        tasks = conn.execute(
            "SELECT item_id, batch_group, batch_limit, attempts FROM relay_evaluation_jobs"
        ).fetchall()
        assert sorted(t[0] for t in tasks) == sorted(keys)
        assert len(set(t[1] for t in tasks)) == 2 and all(tuple(t[2:]) == (1, 0) for t in tasks)
    assert not lab.rt.v2._qwen_offline_until
    lab.now += 2
    lab.ai.fail_intake = None
    assert await lab.rt.v2.step_intake()
    assert len(lab.ai.intake_calls[-1]["ids"]) == 1


@pytest.mark.parametrize("stage", ["intake", "outbound"])
async def test_pre_cutover_retry_may_recover_a_score_but_never_a_new_send(lab, stage):
    lab.add_source()
    lab.enable_v2()
    lab.add_rule(outbound_model="qwen")
    key = lab.advance_new_item()
    lab.ai.intake_fn = lambda *_: first("屎")
    lab.ai.outbound_fn = lambda *_: second("fun")
    if stage == "outbound":
        assert await lab.rt.v2.step_intake()
    else:
        lab.rt.cache.enqueue_job(key, "101", "intake", model="qwen", status="pending_intake")
    with lab.rt.cache._db(write=True) as conn:
        conn.execute("UPDATE items SET scoring_version=22 WHERE id=?", (key,))
        conn.execute(
            "UPDATE relay_evaluation_jobs SET qwen_retry=1, status='model_unavailable' WHERE item_id=? AND stage=?",
            (key, stage),
        )
    lab.restart()
    assert await getattr(lab.rt.v2, "step_" + stage)()
    assert lab.rt.cache.latest_assessment(key, stage)["status"] == "completed"
    assert next(j["status"] for j in lab.job_statuses(key) if j["stage"] == stage) == "review_only"
    assert not await lab.rt.v2.step_delivery()
    assert not lab.outbox()
    assert not lab.rt.cache.get(lab.advance_new_item()).get("legacy_material")


@pytest.mark.parametrize("stage", ["intake", "outbound"])
async def test_isolated_reassessment_retries_include_only_local_format_hints(lab, stage):
    ready(lab)
    key = rejected(lab)
    assert start_reassessment(lab.rt, "format")
    if stage == "outbound":
        lab.ai.intake_fn = lambda *_: first()
        assert await step_reassessment(lab.rt.v2)
    prior = history(lab.rt.cache)
    calls = []

    async def broken(model, rows, allowed, **kw):
        assert model == "qwen" and allowed()
        assert len(rows) == 1 and rows[0]["id"] == key
        calls.append(rows[0].get("_qwen_format_retry", 0))
        if len(calls) < 3:
            raise RelayAIError("字段无效：category", error_code="invalid_fields")
        result = first("屎", share_score=13) if stage == "intake" else second()
        return {key: result}, {}, {}

    setattr(lab.ai, "evaluate_" + stage, broken)
    for i in range(3):
        assert await step_reassessment(lab.rt.v2)
        lab.now += 121
    assert calls == [0, 1, 2]
    assert comparison_view(lab.rt)["batch"]["completed"] == 1
    assert history(lab.rt.cache) == prior and not lab.outbox()
