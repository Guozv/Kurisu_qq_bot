"""Lease and score intake batches, honoring consent, quota and cached assessments."""

from __future__ import annotations

import asyncio
from contextlib import closing

from .. import relay_models
from ..relay_ratings import batch_origin, origin
from ..relay_ai import RelayAIError
from ..relay_delivery import available
from ..relay_reactions import apply_prescreen, mark, record_check
from ..relay_state import config
from ..relay_topics import eligible
from ..relay_v2 import (
    build_cache_key,
    context_fingerprint,
    effective_intake_model,
    standard_version,
)
from .materials import _has_image
from .scoring import _OFFLINE_CODES, _SPLITTABLE_CODES, _classify_error, _model_rows

INTAKE_ACTIVE_STATUSES = ("pending_intake", "waiting_intake_quota", "waiting_quota", "waiting_vision", "model_unavailable")


class IntakeStage:
    async def step_intake(self, *, seed: bool = True) -> bool:
        """Process one Stage-1 intake batch with priority tiers, fair group RR, and adaptive sizing."""
        with closing(self.rt.db.connect()) as c:
            cfg = config(c, self.rt.s)
        v2 = self._v2(cfg)
        if not v2.get("enabled") or v2.get("paused") or v2.get("intake_paused"):
            return False
        self._detect_resumed_sources(cfg, v2)
        await asyncio.to_thread(self._consume_persisted_backfill, cfg, v2)
        if self._resume_backfill_gids:
            await asyncio.to_thread(self._seed_one_page, cfg, v2, limit=200)
        now = self.rt.clock()
        sources = self._active_intake_sources(cfg, v2)
        if not sources:
            self._intake_state = "paused" if cfg["sources"] else "idle"
            return False
        # P1-2: Isolate Qwen offline backoff to Qwen tasks ONLY; keep GPT sources and
        # manual GPT rescore jobs running without ever auto-switching Qwen jobs to GPT!
        qwen_offline = self._qwen_offline_until > now
        gpt_only_gids = (
            [gid for gid in sources if effective_intake_model(v2, gid) == "gpt"]
            if qwen_offline
            else None
        )
        if seed:
            await asyncio.to_thread(
                self.cache.seed_untracked_items,
                sources,
                model=v2["intake_model"],
                config_version=int(v2.get("intake_config_version", v2.get("config_version", 1))),
            )
        eff_limit = self._effective_intake_batch_size(v2)
        jobs = await asyncio.to_thread(
            self.cache.lease_jobs,
            "intake",
            INTAKE_ACTIVE_STATUSES,
            limit=eff_limit,
            lease_owner="intake",
            lease_seconds=max(180, int(max(v2["qwen_timeout"], v2["gpt_timeout"])) + 90),
            last_gid=self._intake_last_gid,
            exclude_history=bool(v2.get("history_paused")),
            allowed_gids=sources,
            gpt_only_gids=gpt_only_gids,
        )
        if not jobs:
            self._intake_state = "idle"
            return False
        with relay_models.batch("intake", jobs[0]) as selection:
            return await self._score_intake(jobs, cfg, v2, selection)

    async def _score_intake(self, jobs, cfg, v2, selection):
        gid = jobs[0]["gid"]
        self._intake_last_gid = gid
        is_manual = str(jobs[0].get("rule_id", "")).startswith("manual:")
        src = cfg["sources"].get(gid)
        if not src or not src["enabled"] or not src["models"]:
            for j in jobs:
                self.cache.update_leased_job(j, status="revoked", lease_owner="", lease_until=0, skip_reason="来源授权已撤销")
            return True
        # P1-4: Manual rescore honors the exact model stored on the job!
        model = jobs[0]["model"] if (is_manual and jobs[0]["model"] in ("qwen", "gpt")) else effective_intake_model(v2, gid)
        model = selection.provider(model)
        if model == "paused":
            for j in jobs:
                self.cache.update_leased_job(j, lease_owner="", lease_until=0)
            return False
        if model == "qwen" and self._qwen_offline_until > self.rt.clock():
            self._defer_offline(jobs, self._qwen_offline_until)
            return False
        # P1-1: Auto-probe Qwen vision capability if due!
        if self._maybe_probe_vision(model, src):
            await self.rt._probe()
        rev = src["rev"]
        ocr = self._ocr_policy(cfg, gid)
        preview_limit = int(v2.get("intake_preview_limit", 5))
        has_img_consent = bool(src.get("images"))
        vision = has_img_consent and (model in ("gpt", "qoder_cn") or self.rt.ai.vision_ready)

        items_to_eval = []
        cache_keys = {}
        version = int(v2.get("intake_config_version", v2.get("config_version", 1)))
        identity = selection.identity(getattr(self.rt.ai, "evaluation_identity", str)(model))
        seen_item_ids = set()
        now = self.rt.clock()
        for j in jobs:
            if j["qwen_retry"] and model != "qwen":
                self.cache.update_leased_job(
                    j, status="review_only", lease_owner="", lease_until=0, review_only=1,
                    skip_reason="模型设置已变更，停止原 Qwen 重试",
                )
                continue
            if model != j["model"]:
                if not self.cache.update_leased_job(j, model=model):
                    continue
                j["model"] = model
            if j["item_id"] in seen_item_ids:
                self.cache.update_leased_job(j, status="duplicate", lease_owner="", lease_until=0, skip_reason="同批去重")
                continue
            seen_item_ids.add(j["item_id"])
            item = self.cache.get(j["item_id"])
            if not item:
                self.cache.update_leased_job(j, status="expired", lease_owner="", lease_until=0)
                continue
            if item.get("excluded"):
                self.cache.update_leased_job(j, status="excluded", lease_owner="", lease_until=0, skip_reason="人工排除")
                continue
            if not eligible(item):
                self.cache.update_leased_job(j, status="category_mismatch", lease_owner="", lease_until=0, skip_reason="素材不完整")
                continue
            # P0-1 vs P1-1: distinguish unauthorized images (`revoked`) vs temporary vision wait (`waiting_vision`)!
            if _has_image(item):
                if not has_img_consent:
                    self.cache.update_leased_job(j, status="revoked", lease_owner="", lease_until=0, skip_reason="来源未授权图片外发")
                    continue
                if not vision:
                    next_try = max(now + 30, getattr(self.rt, "next_probe", 0))
                    self.cache.update_leased_job(j, status="waiting_vision", next_attempt_at=next_try, lease_owner="", lease_until=0, skip_reason="等待 Qwen 视觉探测恢复")
                    continue
            with closing(self.rt.db.connect()) as c:
                if not available(c, self.rt.s, gid, item["uid"]):
                    self.cache.update_leased_job(j, status="revoked", lease_owner="", lease_until=0, skip_reason="发言人被屏蔽")
                    continue
            pref_ver = int(v2.get("preference_version", 0)) if v2.get("use_preferences", True) else 0
            ckey = build_cache_key(
                reply_hint=item.get("reply_hint") is True,
                content_fp=item.get("fingerprint", ""),
                kind=item.get("kind", ""),
                context_required=bool(item.get("context_required")),
                model=model,
                stage="intake",
                prompt_version=v2["prompt_version"],
                rule_standard_ver=standard_version("intake", ""),
                preview_limit=preview_limit,
                image_ocr=ocr,
                context_fp=context_fingerprint(item.get("context")),
                preference_version=pref_ver,
                auth_scope=f"{self._auth_scope(gid)}:{rev}:{version}:{origin(j, item)}:{bool(v2.get('use_preferences', True))}",
                model_version=repr((identity, True, v2.get("gpt_reasoning_effort"))),
            )
            hold = item.get("purpose_gate") == "disputed"
            cached = None if is_manual or hold else self.cache.lookup_assessment_cache(ckey, gid=gid)
            if cached:
                if not self._is_job_valid(j, gid, rev, rule_id=j["rule_id"], rule_rev=j.get("rule_rev", 0),
                                          model=model, require_images=_has_image(item)):
                    self.cache.update_job_if_active(j["id"], j["cancel_generation"], status="revoked",
                                                    lease_owner="", lease_until=0, skip_reason="来源或规则已变更")
                    continue
                cached = self.cache.reuse_assessment(j, ckey, version)
                if not cached:
                    self.cache.update_job_if_active(j["id"], j["cancel_generation"], lease_owner="", lease_until=0)
                    continue
                self.quota.record_cache_hit(model=model, stage="intake", gid=gid, origin=origin(j, item))
                self._route_after_intake(item, cached, cached["id"], cfg, v2, ckey, intake_job=j)
                self._last_progress_at = self.rt.clock()
                continue
            cache_keys[item["id"]] = ckey
            items_to_eval.append((j, item))

        if not items_to_eval:
            return True

        if model == "gpt":
            async with self.quota.gpt_semaphore:
                decision = self.quota.reserve(origin=batch_origin(items_to_eval), model="gpt", stage="intake", gid=gid, v2=v2)
                if not decision.allowed:
                    for j, _ in items_to_eval:
                        self.cache.update_leased_job(j, status="waiting_intake_quota", next_attempt_at=decision.recover_at,
                            lease_owner="", lease_until=0, skip_reason=decision.reason,
                        )
                    return True
                return await self._exec_intake_batch(gid, rev, model, ocr, vision, preview_limit, v2, cfg, items_to_eval, cache_keys)

        if model == "qoder_cn":
            # Only the model center reserves Qoder capacity. The relay ledger
            # records attribution, independently of the GPT and Qwen budgets.
            return await self._exec_intake_batch(
                gid, rev, model, ocr, vision, preview_limit, v2, cfg, items_to_eval, cache_keys
            )

        # Shared physical Qwen concurrency gate (Part D 6.3): yield briefly if outbound Qwen is waiting.
        if self._outbound_waiting_qwen > 0:
            await asyncio.sleep(0)
        async with self.qwen_semaphore:
            items_to_eval = self._qwen_batch(items_to_eval)
            if not items_to_eval:
                return False
            return await self._exec_intake_batch(gid, rev, model, ocr, vision, preview_limit, v2, cfg, items_to_eval, cache_keys)

    async def _exec_intake_batch(self, gid, rev, model, ocr, vision, preview_limit, v2, cfg, items_to_eval, cache_keys):
        level, rows = _model_rows(model, items_to_eval)
        example_ids = []
        batch_has_images = any(_has_image(r) for r in rows)
        reserved_at = self.rt.clock()
        pref_text = (
            self.prefs.retrieve_examples(
                gid=gid, exclude_item_ids=[r["id"] for r in rows], selected_item_ids=example_ids,
            )
            if not level and v2.get("use_preferences", True) else ""
        )
        expected_intake_ver = int(v2.get("intake_config_version", v2.get("config_version", 1)))
        req_timeout = int(v2.get("qwen_timeout", 90) if model == "qwen" else v2.get("gpt_timeout", 90))
        self._intake_state = "working"
        self._intake_active_items = len(rows)
        self._intake_active_images = min(preview_limit, sum(len(n.get("images", [])) for r in rows for n in r.get("nodes", [])))
        self._intake_started_at = reserved_at

        def auth_ok():
            return self._check_source_auth(gid, rev, model=model, require_images=batch_has_images)

        def intake_ver_ok():
            with closing(self.rt.db.connect()) as c:
                current = config(c, self.rt.s)
            cur_v2 = self._v2(current)
            return (
                cur_v2.get("enabled") and not cur_v2.get("paused")
                and int(cur_v2.get("intake_config_version", cur_v2.get("config_version", 1))) == expected_intake_ver
            )

        # P1-1: Pausing outbound review (or even stage-local intake_paused after a batch
        # started) MUST NOT revoke or kill an in-flight intake batch! Global pause or an
        # intake config version change discards stale output and keeps the job resumable
        # as pending_intake (NEVER permanently revoked). Only consent revocation revokes.
        def allowed():
            return intake_ver_ok() and auth_ok()

        try:
            def request_allowed():
                return (allowed() and self._batch_active(items_to_eval)
                        and (not example_ids or self.prefs.examples_allowed(gid, example_ids)))

            if not self._batch_ready(items_to_eval, "intake", model, request_allowed):
                if model == "gpt":
                    self.quota.complete(model=model, stage="intake", gid=gid, reserved_at=reserved_at)
                return True
            try:
                with self._provider_reservation(model, "intake", gid, items_to_eval, v2) as reservation:
                    if reservation:
                        reserved_at = reservation.reserved_at
                    results, rejected, meta = await self.rt.ai.evaluate_intake(
                        model,
                        rows,
                        request_allowed,
                        vision=vision,
                        image_ocr=ocr,
                        preview_limit=preview_limit,
                        preferences=pref_text,
                        reasoning_effort=v2.get("gpt_reasoning_effort", "medium"),
                        timeout=req_timeout,
                        prompt_version=v2["prompt_version"],
                    )
            except RelayAIError as exc:
                msg = str(exc)
                err_code = _classify_error(exc)
                context_limit = getattr(exc, "context_limit", False)
                invalid = err_code in ("invalid_json", "invalid_fields") or "格式无效" in msg
                if model == "gpt" or not getattr(exc, "not_sent", False):
                    self.quota.complete(
                        origin=batch_origin(items_to_eval),
                        model=model, stage="intake", gid=gid, failed=(not exc.deferred and err_code != "busy"),
                        error=msg, reserved_at=reserved_at,
                    )
                if err_code in _OFFLINE_CODES and model == "qwen":
                    until = self._record_qwen_offline(msg)
                    self._defer_offline([pair[0] for pair in items_to_eval], until, err_code, msg)
                    return True
                if err_code in _SPLITTABLE_CODES:
                    items_to_eval = self._submitted_jobs(items_to_eval, exc)
                    if self._split_truncated_batch(
                        items_to_eval, stage="intake", v2=v2, error_code=err_code, context_limit=context_limit,
                    ):
                        return True
                if err_code == "generation_timeout":
                    self._timeout_intake_streak += 1
                    self._stable_intake_streak = 0
                for j, item in items_to_eval:
                    if err_code == "truncated":
                        self.cache.update_job_if_active(
                            j["id"], j.get("cancel_generation", 0),
                            truncation_count=int(j.get("truncation_count", 0) or 0) + 1,
                        )
                        msg_eff = "单件输出仍被截断" if len(items_to_eval) == 1 else msg
                    else:
                        msg_eff = msg
                    self._handle_model_failure(
                        j, item, model, v2, msg_eff,
                        deferred=exc.deferred, retry_at=exc.retry_at, invalid=invalid, error_code=err_code,
                        precompacted=exc.precompacted, context_limit=context_limit,
                    )
                return True
        finally:
            self._intake_active_items = 0
            self._intake_active_images = 0
            self._intake_started_at = 0.0
            if self._intake_state == "working":
                self._intake_state = "idle"

        self.quota.complete(
            origin=batch_origin(items_to_eval), preview_images=meta.get("views", 0),
            failed=bool(meta.get("item_errors")), error=next(iter(meta.get("item_errors", {}).values()), ""),
            model=model, stage="intake", gid=gid,
            ms=meta.get("ms", 0.0),
            input_tokens=meta.get("input_tokens"),
            output_tokens=meta.get("output_tokens"),
            reserved_at=reserved_at,
        )
        record_check(self.quota, meta, v2=v2, gid=gid, origin=batch_origin(items_to_eval))
        if model == "qwen":
            self._record_qwen_success(v2)
        else:
            self._last_progress_at = self.rt.clock()
        if not auth_ok():
            for j, _ in items_to_eval:
                self.cache.update_job_if_active(
                    j["id"], j.get("cancel_generation", 0),
                    status="revoked", lease_owner="", lease_until=0, skip_reason="授权已撤销，结果作废",
                )
            return True
        if not intake_ver_ok():
            # Global pause or config change requeues for resume/re-eval, NEVER revokes!
            for j, _ in items_to_eval:
                self.cache.update_job_if_active(
                    j["id"], j.get("cancel_generation", 0),
                    status="pending_intake", lease_owner="", lease_until=0, skip_reason="入库配置已变更或全局暂停，等待恢复",
                )
            return True
        with closing(self.rt.db.connect()) as c:
            fresh_cfg = config(c, self.rt.s)
        for j, item in items_to_eval:
            iid = item["id"]
            expected_gen = int(j.get("cancel_generation", 0) or 0)
            # P0-2: Guard against in-flight cancellation!
            if not self.cache.job_not_cancelled(j["id"], expected_gen):
                continue
            # Re-verify item exclusion & sender blacklist before committing!
            fresh_item = self.cache.get(iid)
            if not fresh_item or fresh_item.get("excluded"):
                self.cache.update_job_if_active(j["id"], expected_gen, status="excluded" if fresh_item else "expired", lease_owner="", lease_until=0, skip_reason="提交前复检已排除")
                continue
            with closing(self.rt.db.connect()) as c:
                if not available(c, self.rt.s, gid, fresh_item["uid"]):
                    self.cache.update_job_if_active(j["id"], expected_gen, status="revoked", lease_owner="", lease_until=0, skip_reason="提交前复检发言人被屏蔽")
                    continue
            if iid in results:
                res = results[iid]
                apply_prescreen(fresh_item, res)
                if model in ("qwen", "qoder_cn") and res.get("is_reaction") and res.get("category") in ("", "屎", "涩图"):
                    if res.get("reaction_conflict"):
                        mark(res, "disputed")
                    elif (res.get("samples") or {}).get("reaction_check") != "confirmed":
                        mark(res, "unavailable")
                compact = level or (res.get("samples") or {}).get("preflight")
                ckey = "" if compact else cache_keys[iid]
                ctx_fp = context_fingerprint(item.get("context"))
                aid = self.cache.save_assessment(
                    iid, gid, res, allowed=allowed, job=j, cache_key=ckey,
                    rule_id=j.get("rule_id", ""),
                    config_version=expected_intake_ver, context_fp=ctx_fp,
                    views=res.get("views", 0), origin=origin(j, item), preference_used=bool(pref_text) and not compact,
                    input_tokens=meta.get("input_tokens"),
                    output_tokens=meta.get("output_tokens"),
                    ms=meta.get("ms"),
                )
                if aid:
                    if str(j.get("rule_id", "")).startswith("manual:"):
                        self.cache.update_job_if_active(j["id"], expected_gen, status="intake_done", lease_owner="", lease_until=0, skip_reason="人工重评完成（不自动发送）")
                    else:
                        self._route_after_intake(item, {**res, "context_fp": ctx_fp}, aid, fresh_cfg, v2, ckey, intake_job=j)
                else:
                    self.cache.update_job_if_active(j["id"], expected_gen, status="revoked", lease_owner="", lease_until=0, skip_reason="授权或素材变化")
            elif iid in meta.get("item_errors", {}):
                self._handle_model_failure(
                    j, item, model, v2, meta["item_errors"][iid], invalid=True, error_code="invalid_fields",
                )
            elif iid in rejected:
                self.cache.update_job_if_active(
                    j["id"], expected_gen, status="category_mismatch", lease_owner="", lease_until=0,
                    skip_reason=f"本地安全检查未通过：{rejected[iid]}",
                )
            else:
                self.cache.update_job_if_active(j["id"], expected_gen, lease_owner="", lease_until=0)
        return True
