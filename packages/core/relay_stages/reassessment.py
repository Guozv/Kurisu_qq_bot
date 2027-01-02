"""Run owner-requested Qwen comparisons only when live scoring is idle."""

from __future__ import annotations

import asyncio
from contextlib import closing

from ..relay_ai import RelayAIError
from ..relay_art import model_lane
from ..relay_cache import _key
from ..relay_context import related
from ..relay_reactions import mark, record_check
from ..relay_reassessment import comparison_allowed, lease_comparison, update_comparison
from ..relay_state import config
from .. import relay_models
from ..relay_v2 import (
    PROMPT_VERSION,
    assessment_matches,
    effective_intake_model,
    intake_threshold_for,
    outbound_threshold_for,
    primary_score_for,
    review_status_for,
)
from .materials import _has_image
from .rules import _rule_local_filter
from .scoring import _OFFLINE_CODES, _SPLITTABLE_CODES, _classify_error


def _choices(pipeline, job, first, cfg):
    """Simulate content eligibility, never the time window, hourly cap or target queue."""
    choices = {}
    item, cat, v2 = job["item"], first["category"], cfg["v2"]
    reason = "当前规则无匹配分类"
    for rid in job["rules"]:
        rule = cfg["rules"][rid]
        lane = rule["lane"]
        if not assessment_matches(first, rule, context_required=bool(first.get("context_required"))):
            continue
        repeats = pipeline._repeat_counts(job["gid"]) if rule.get("repeats") else None
        if _rule_local_filter(item, rule, repeat_counts=repeats, check_hours=False):
            reason = "未匹配当前筛选条件"
            continue
        score = primary_score_for(first, lane)
        threshold = intake_threshold_for(cat, lane, v2, rule)
        if score is None or score < threshold:
            reason = f"初评未达到 {threshold} 分"
            continue
        if first.get("context_required") and (
            not rule.get("context_enabled", True) or item["kind"] != "image"
        ):
            reason = "待核，无法补充同群关联讨论"
            continue
        # Identical standards only need one independent review. The lowest
        # matching threshold answers "would any matching rule recommend it?".
        key = (
            model_lane(rule),
            rule.get("standard"),
            rule.get("image_ocr", True),
            rule.get("preferences_enabled", True),
            tuple(rule.get("blocked", ())),
            tuple(rule.get("exclude", ())),
        )
        if key not in choices or outbound_threshold_for(cat, lane, v2, rule) < outbound_threshold_for(
            cat, lane, v2, choices[key]
        ):
            choices[key] = rule
    return {r["id"]: r["rev"] for r in choices.values()}, reason


def _finish(pipeline, job, result, cfg):
    cache = pipeline.cache
    state = review_status_for(result)
    detail = result.get("reason") or ""
    if job["status"] == "pending_intake":
        choices, reason = ({}, detail) if state else _choices(pipeline, job, result, cfg)
        if not choices:
            update_comparison(cache, job, status="completed", new_intake=result, reason=reason or "未入选")
        else:
            update_comparison(
                cache,
                job,
                status="pending_outbound",
                rules=choices,
                new_intake=result,
                attempts=0,
                input_level=0,
                reason="等待独立复评",
            )
        return
    rid, *remaining = job["rules"]
    rule = cfg["rules"][rid]
    threshold = outbound_threshold_for(result["category"], rule["lane"], cfg["v2"], rule)
    passed = bool(
        not state
        and result.get("recommend")
        and result["score"] >= threshold
        and assessment_matches(result, rule, context_required=bool(job["item"].get("context_required")))
    )
    if remaining and not passed and not state:
        update_comparison(
            cache,
            job,
            rules={k: job["rules"][k] for k in remaining},
            new_outbound=result,
            reason="等待其他适用规则复评",
            attempts=0,
            input_level=0,
        )
        return
    reason = "达到推荐标准，仅供对比" if passed else (detail or "复评未推荐")
    if not passed and not state and result["score"] < threshold:
        reason = f"复评未达到 {threshold} 分"
    update_comparison(
        cache, job, status="completed", new_outbound=result, recommended=int(passed), reason=reason
    )


async def _context(pipeline, job, rule, allowed):
    """Use a transient, de-identified excerpt. Never alter live attachments."""
    item = job["item"]
    raw = await related(pipeline.rt.capture, item, allowed, rule=rule)
    if not raw or not (raw["before"] or raw["after"]):
        return False
    keys = [_key(item["gid"], node["mid"]) for side in ("before", "after") for node in raw[side]]
    if not allowed():
        return False
    with pipeline.cache._db() as conn:
        if any(
            conn.execute(
                "SELECT 1 FROM removed WHERE key=? AND expires>?", (k, pipeline.rt.clock())
            ).fetchone()
            for k in keys
        ):
            return False
    job["dependencies"] = keys
    item.update(
        context_required=True,
        context={
            "author": raw["author"],
            **{
                side: [{"speaker": n["speaker"], "text": n["text"]} for n in raw[side]]
                for side in ("before", "after")
            },
        },
    )
    return True


def _defer(pipeline, job, code, message, *, split=False, retry_at=0):
    cache, now = pipeline.cache, pipeline.rt.clock()
    if split:
        update_comparison(cache, job, isolated=1, reason="缩小批次后重试", next_attempt_at=now + 1)
    elif code == "request_too_large" and job["input_level"] < (3 if _has_image(job["item"]) else 1):
        update_comparison(
            cache,
            job,
            isolated=1,
            input_level=job["input_level"] + 1,
            reason="请求超限，将缩小预览后重试",
            next_attempt_at=now + 1,
        )
    elif code in _OFFLINE_CODES or code in ("busy", "rate_limit", "revoked"):
        update_comparison(cache, job, reason=message, next_attempt_at=max(now + 15, retry_at))
    else:
        attempts = job["attempts"] + 1
        # Bound the one-off report. This does not change the production retry policy.
        done = attempts >= 3
        update_comparison(
            cache,
            job,
            status="failed" if done else job["status"],
            isolated=1,
            attempts=attempts,
            reason=message,
            next_attempt_at=0 if done else now + 60 * attempts,
        )


async def _evaluate(pipeline, jobs, cfg):
    rt, cache, v2 = pipeline.rt, pipeline.cache, cfg["v2"]
    live = []
    for job in jobs:
        if effective_intake_model(v2, job["gid"]) == "paused":
            _defer(pipeline, job, "busy", "来源已暂停，等待恢复")
        elif comparison_allowed(rt, [job]):
            live.append(job)
        else:
            update_comparison(cache, job, status="skipped", reason="授权、规则、素材或投递状态已变化")
    if not live:
        return
    one = live[0]
    gid = one["gid"]
    stage = one["status"].removeprefix("pending_")
    rule = cfg["rules"][next(iter(one["rules"]))] if stage == "outbound" else None
    example_ids = []

    def allowed():
        return (not pipeline.stopping and comparison_allowed(rt, live)
                and (not example_ids or pipeline.prefs.examples_allowed(gid, example_ids)))

    src = cfg["sources"][gid]
    if any(_has_image(j["item"]) for j in live) and not rt.ai.vision_ready:
        if pipeline._maybe_probe_vision("qwen", src) and allowed():
            await rt._probe()
        if not rt.ai.vision_ready:
            for job in live:
                _defer(pipeline, job, "busy", "等待 Qwen 视觉能力恢复", retry_at=rt.next_probe)
            return
    if wait := pipeline._background_wait():
        for job in live:
            _defer(pipeline, job, "busy", "等待前台任务完成", retry_at=getattr(wait, "retry_at", 0))
        return
    cap = pipeline._background_limit(len(live))
    for extra in live[cap:]:
        update_comparison(cache, extra)
    live = live[:cap]
    kwargs = dict(
        vision=src.get("images", False) and rt.ai.vision_ready,
        preview_limit=v2[stage + "_preview_limit"],
        prompt_version=PROMPT_VERSION,
        image_ocr=pipeline._ocr_policy(cfg, gid),
        timeout=v2["qwen_timeout"],
    )
    prefs = {"gid": gid, "exclude_item_ids": [j["item"]["id"] for j in live], "selected_item_ids": example_ids}
    if rule:
        first, item = one["new_intake"], one["item"]
        item["_intake_positions"] = (first.get("samples") or {}).get("positions", [])
        if first.get("context_required") and not await _context(pipeline, one, rule, allowed):
            remaining = {k: v for k, v in one["rules"].items() if k != rule["id"]}
            if remaining:
                update_comparison(cache, one, rules=remaining, reason="核对其余规则的关联讨论")
            else:
                update_comparison(cache, one, status="completed", reason="待核，未找到可核验的同群讨论")
            return
        kwargs.update(
            lane=model_lane(rule),
            standard=rule.get("standard", ""),
            image_ocr=rule.get("image_ocr", True),
            intake_hints=None,
        )
        prefs.update(
            lane=rule["lane"],
            category=first["category"],
            tags=first.get("tags", []),
            descriptions=[first.get("description", "")],
        )
    if not one["input_level"] and v2["use_preferences"] and (not rule or rule.get("preferences_enabled", True)):
        kwargs["preferences"] = pipeline.prefs.retrieve_examples(**prefs)
    rows = [dict(j["item"], _qwen_input_level=j["input_level"], _compare=True) for j in live]
    # Singletons have a bounded retry budget. Never replay an identical
    # malformed response at zero temperature or expose the previous answer.
    if len(rows) == 1 and one["attempts"]:
        rows[0]["_qwen_format_retry"] = one["attempts"]
    if not allowed():
        for job in live:
            _defer(pipeline, job, "revoked", "授权或素材变化，等待复查")
        return
    evaluate = rt.ai.evaluate_outbound if rule else rt.ai.evaluate_intake
    model = relay_models.current().provider("qwen")
    ledger = dict(model=model, origin="reassessment", stage="audit_" + stage, gid=gid)
    try:
        results, rejected, meta = await evaluate(model, rows, allowed, **kwargs)
    except RelayAIError as exc:
        code = _classify_error(exc)
        if not getattr(exc, "not_sent", False):
            pipeline.quota.reserve(**ledger, v2=v2)
            pipeline.quota.complete(**ledger, failed=True, error=str(exc))
        submitted = {j["item_id"] for j in live} if exc.submitted_ids is None else exc.submitted_ids
        for job in live:
            if job["item_id"] not in submitted:
                update_comparison(cache, job)
                continue
            if exc.precompacted and code == "request_too_large":
                job["input_level"] = max(1, job["input_level"])
            _defer(
                pipeline,
                job,
                code,
                str(exc),
                retry_at=exc.retry_at,
                split=code in _SPLITTABLE_CODES and len(submitted) > 1,
            )
        return
    record_check(pipeline.quota, meta, v2=v2, gid=gid, origin="reassessment")
    errors = meta.get("item_errors", {})
    if results or errors:
        pipeline.quota.reserve(**ledger, v2=v2)
        pipeline.quota.complete(
            **ledger,
            failed=bool(errors),
            error=next(iter(errors.values()), ""),
            preview_images=meta.get("views", 0),
            ms=meta.get("ms", 0),
            input_tokens=meta.get("input_tokens"),
            output_tokens=meta.get("output_tokens"),
        )
    for job in live:
        iid = job["item_id"]
        if not comparison_allowed(rt, [job]):
            update_comparison(cache, job, status="skipped", reason="授权、规则、素材或投递状态已变化")
        elif iid in results:
            if rule and results[iid].get("is_reaction"):
                mark(results[iid], "disputed")
            _finish(pipeline, job, results[iid], cfg)
        elif iid in errors:
            _defer(pipeline, job, "invalid_fields", errors[iid])
        elif iid in rejected:
            update_comparison(cache, job, status="skipped", reason=f"本地检查未通过：{rejected[iid]}")
        else:
            update_comparison(cache, job)  # Deferred by the preview or context budget.


async def step_reassessment(pipeline):
    """At most one Qwen request per idle turn. No writes on an empty queue."""
    if (
        pipeline.stopping
        or pipeline.review_turns().locked()
        or pipeline.qwen_semaphore.locked()
        or pipeline._outbound_waiting_qwen
        or pipeline._qwen_offline_until > pipeline.rt.clock()
        or pipeline._background_wait()
    ):
        return False
    with closing(pipeline.rt.db.connect()) as main:
        cfg = config(main, pipeline.rt.s)
    v2 = cfg["v2"]
    if (
        not v2["enabled"]
        or cfg["blind"].get("running")
        or any(v2[k] for k in ("paused", "intake_paused", "outbound_paused", "history_paused"))
    ):
        return False
    async with pipeline.review_turns(), pipeline.qwen_semaphore:
        jobs = await asyncio.to_thread(lease_comparison, pipeline.cache, pipeline._background_limit(v2["intake_batch_size"]))
        if not jobs:
            return False
        try:
            with relay_models.source("reassessment", jobs[0]["item"]):
                await _evaluate(pipeline, jobs, cfg)
        except Exception:
            for job in jobs:
                _defer(pipeline, job, "internal", "内部错误，未保存模型结果")
            raise
    return True
