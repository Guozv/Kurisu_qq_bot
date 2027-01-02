"""Lease outbound batches and independently evaluate or reuse approved assessments."""

from __future__ import annotations

import asyncio
from contextlib import closing

from .. import relay_models
from ..relay_ratings import batch_origin, origin
from ..relay_ai import RelayAIError
from ..relay_art import accepts_art_item, art_intake_only, model_lane
from ..relay_delivery import available
from ..relay_reactions import mark
from ..relay_state import config
from ..relay_v2 import (
    build_cache_key,
    context_fingerprint,
    effective_outbound_model,
    standard_version,
    ART,
    assessment_matches,
    confirmed_art_intake,
    display_category,
    primary_score_for,
    review_status_for,
)
from .materials import _has_image
from .scoring import _OFFLINE_CODES, _SPLITTABLE_CODES, _classify_error, _model_rows

OUTBOUND_ACTIVE_STATUSES = ("pending_outbound", "waiting_outbound_quota", "waiting_quota", "waiting_vision", "model_unavailable")


class OutboundStage:
    def _manual_first(self, job):
        """A comparison uses its own Qwen result, never an unrelated live label."""
        if job["rule_id"] != "manual:compare:gpt":
            return self.cache.latest_assessment(job["item_id"], "intake", valid_only=True), False
        with self.cache._db() as conn:
            first = conn.execute(
                "SELECT status FROM relay_evaluation_jobs WHERE owner=? AND item_id=? "
                "AND stage='intake' AND rule_id='manual:compare:qwen'",
                (self.cache.owner, job["item_id"]),
            ).fetchone()
        if first and first["status"] != "intake_done":
            return None, first["status"] in {
                "pending_intake", "waiting_intake_quota", "waiting_quota", "waiting_vision", "model_unavailable",
            }
        return self.cache.latest_assessment(
            job["item_id"], "intake", rule_id="manual:compare:qwen", valid_only=True,
        ), False

    async def step_outbound(self) -> bool:
        """Stage-2: independent outbound evaluation with strict image consent, quota, priority & caching."""
        with closing(self.rt.db.connect()) as c:
            cfg = config(c, self.rt.s)
        v2 = self._v2(cfg)
        if not v2.get("enabled") or v2.get("paused") or v2.get("outbound_paused"):
            return False
        sources = self._active_outbound_sources(cfg)
        if not sources:
            self._outbound_state = "idle"
            return False
        jobs = await asyncio.to_thread(
            self.cache.lease_jobs,
            "outbound",
            OUTBOUND_ACTIVE_STATUSES,
            limit=v2["outbound_batch_size"],
            lease_owner="outbound",
            lease_seconds=max(180, int(max(v2["qwen_timeout"], v2["gpt_timeout"])) + 90),
            last_gid=self._outbound_last_gid,
            exclude_history=bool(v2.get("history_paused")),
            allowed_gids=sources,
            skip_qwen=self._qwen_offline_until > self.rt.clock(),
        )
        if not jobs:
            self._outbound_state = "idle"
            return False
        with relay_models.batch("outbound", jobs[0]) as selection:
            return await self._score_outbound(jobs, cfg, v2, selection)

    async def _score_outbound(self, jobs, cfg, v2, selection):
        gid, rule_id = jobs[0]["gid"], jobs[0]["rule_id"]
        self._outbound_last_gid = gid
        is_manual_job = str(rule_id).startswith("manual:")
        same = jobs
        rule = (
            {
                "id": rule_id,
                "rev": 0,
                "lane": "fun",
                "standard": "",
                "enabled": True,
                "image_ocr": self._ocr_policy(cfg, gid),
                "preferences_enabled": True,
                "outbound_model": jobs[0]["model"] or "gpt",
                "threshold": 75,
                "targets": [],
                "sources": [gid],
            }
            if is_manual_job
            else cfg["rules"].get(rule_id)
        )
        src = cfg["sources"].get(gid)
        if not rule or not rule["enabled"] or gid not in rule["sources"] or not src or not src["enabled"] or not src["models"]:
            for j in same:
                self.cache.update_leased_job(j, status="revoked", lease_owner="", lease_until=0, skip_reason="规则或授权已变更")
            return True
        if not is_manual_job and any(j.get("rule_rev") and j["rule_rev"] != rule["rev"] for j in same):
            for j in same:
                if j.get("rule_rev") and j["rule_rev"] != rule["rev"]:
                    self.cache.update_leased_job(j, status="revoked", lease_owner="", lease_until=0, skip_reason="规则版本已变更")
            same = [j for j in same if not (j.get("rule_rev") and j["rule_rev"] != rule["rev"])]
            if not same:
                return True

        out_model = (jobs[0]["model"] if (is_manual_job and jobs[0]["model"] in ("qwen", "gpt")) else effective_outbound_model(rule, v2))
        out_model = selection.provider(out_model)
        if out_model != "qwen":
            for j in same:
                if j["qwen_retry"]:
                    self.cache.update_leased_job(
                        j, status="review_only", lease_owner="", lease_until=0, review_only=1,
                        skip_reason="模型设置已变更，停止原 Qwen 重试",
                    )
            same = [j for j in same if not j["qwen_retry"]]
            if not same:
                return True
        elif self._qwen_offline_until > self.rt.clock():
            self._defer_offline(same, self._qwen_offline_until)
            return True
        if out_model == "manual":
            for j in same:
                self.cache.update_leased_job(j, status="waiting_manual", lease_owner="", lease_until=0)
                self.cache.upsert_candidate(j["item_id"], gid, rule_id, status="waiting_manual")
            return True

        if self._maybe_probe_vision(out_model, src):
            await self.rt._probe()

        now = self.rt.clock()
        lane = rule.get("lane", "fun")
        standard = rule.get("standard", "")
        ocr = rule.get("image_ocr", True) is not False
        preview_limit = int(v2.get("outbound_preview_limit", 5))
        has_img_consent = bool(src.get("images"))
        vision = has_img_consent and (out_model in ("gpt", "qoder_cn") or (out_model == "qwen" and self.rt.ai.vision_ready))
        pref_ver = int(v2.get("preference_version", 0)) if (v2.get("use_preferences", True) and rule.get("preferences_enabled", True)) else 0
        rev = src["rev"]

        items_to_eval = []
        cache_keys = {}
        version = int(v2.get("outbound_config_version", v2.get("config_version", 1)))
        identity = None if out_model == "local" else selection.identity(
            getattr(self.rt.ai, "evaluation_identity", str)(out_model)
        )
        seen_ids = set()
        for j in same:
            if out_model != j["model"]:
                if not self.cache.update_leased_job(j, model=out_model):
                    continue
                j["model"] = out_model
            if j["item_id"] in seen_ids:
                self.cache.update_leased_job(j, status="duplicate", lease_owner="", lease_until=0, skip_reason="同批去重")
                continue
            seen_ids.add(j["item_id"])
            item = self.cache.get(j["item_id"])
            if not item:
                self.cache.update_leased_job(j, status="expired", lease_owner="", lease_until=0)
                continue
            repair_only = j["qwen_retry"] and out_model == "qwen" and (j["review_only"] or item.get("legacy_material"))
            if not is_manual_job and item.get("legacy_material") and not repair_only:
                reason = "旧版采集，仅供审阅"
                self.cache.update_leased_job(j, status="review_only", lease_owner="", lease_until=0, skip_reason=reason)
                self.cache.upsert_candidate(item["id"], gid, rule_id, status="review_only", skip_reason=reason)
                continue
            if item.get("excluded"):
                self.cache.update_leased_job(j, status="excluded", lease_owner="", lease_until=0, skip_reason="人工排除")
                if not is_manual_job:
                    self.cache.upsert_candidate(item["id"], gid, rule_id, status="excluded", skip_reason="人工排除")
                continue
            with closing(self.rt.db.connect()) as c:
                if not available(c, self.rt.s, gid, item["uid"]):
                    self.cache.update_leased_job(j, status="revoked", lease_owner="", lease_until=0, skip_reason="发言人被屏蔽")
                    continue
            # P0-1: NEVER send images to GPT OR Qwen without explicit source image consent!
            if _has_image(item) and (out_model != "local" or art_intake_only(rule)):
                if not has_img_consent:
                    self.cache.update_leased_job(j, status="revoked", lease_owner="", lease_until=0, skip_reason="来源未授权图片外发")
                    if not is_manual_job:
                        self.cache.upsert_candidate(item["id"], gid, rule_id, status="revoked", skip_reason="来源未授权图片外发")
                    continue
                if out_model != "local" and not vision:
                    next_try = max(now + 30, getattr(self.rt, "next_probe", 0))
                    self.cache.update_leased_job(j, status="waiting_vision", next_attempt_at=next_try, lease_owner="", lease_until=0, skip_reason="等待 Qwen 视觉探测恢复")
                    continue
            if not is_manual_job and (item.get("historical") or self._is_too_old_for_auto(item, v2, rule, now)):
                reason = (
                    "历史补拉仅供审阅" if item.get("historical")
                    else ("规则或 V2 启用前采集，仅供审阅" if float(item.get("at", 0)) < self._auto_boundary(v2, rule) else "超过自动投递时限，仅供审阅")
                )
                self.cache.update_leased_job(j, status="review_only", lease_owner="", lease_until=0, skip_reason=reason)
                self.cache.upsert_candidate(item["id"], gid, rule_id, status="review_only", skip_reason=reason)
                continue
            if is_manual_job:
                intake, waiting = self._manual_first(j)
                if waiting:
                    self.cache.update_leased_job(j, next_attempt_at=now + 10, lease_owner="", lease_until=0,
                                                 skip_reason="等本次对照初评完成")
                    continue
                label = display_category((intake or {}).get("category"))
                if not label or review_status_for(intake):
                    self.cache.update_leased_job(j, status="review_only", lease_owner="", lease_until=0,
                                                 skip_reason="没有可复评的确定分类，请先核对初评")
                    continue
                # A manual review has no delivery targets. Keep each request
                # homogeneous, even when the owner selected both lanes.
                selected = "art" if label == ART else "fun"
                if items_to_eval and selected != lane:
                    self.cache.update_leased_job(j, lease_owner="", lease_until=0)
                    continue
                lane = selected
                rule.update(lane=lane, art_portraits=lane == "art", art_albums=lane == "art",
                            kinds=["image", "forward"])
            else:
                intake = self.cache.latest_assessment(item["id"], "intake", rule_id="")
                if not intake or intake.get("status") != "completed" or intake.get("score") is None:
                    reason = "缺少有效初评，不能确定复评类别"
                    if self.cache.update_leased_job(j, status="review_only", lease_owner="", lease_until=0, skip_reason=reason):
                        self.cache.upsert_candidate(item["id"], gid, rule_id, status="review_only", skip_reason=reason)
                    continue
                if not assessment_matches(
                    intake, rule, context_required=bool(intake.get("context_required") or item.get("context_required")),
                ):
                    reason = intake.get("reason") or "初评待核、已跳过或与当前规则不符"
                    status = "review_pending" if review_status_for(intake) == "pending" else "skipped"
                    if self.cache.update_leased_job(j, status=status, lease_owner="", lease_until=0, skip_reason=reason):
                        self.cache.upsert_candidate(item["id"], gid, rule_id, status=status, skip_reason=reason)
                    continue
            if lane == "art" and not accepts_art_item(rule, item):
                self.cache.update_leased_job(j, status="category_mismatch", lease_owner="", lease_until=0,
                                             skip_reason="不符合插画或写真图集范围")
                if not is_manual_job:
                    self.cache.upsert_candidate(item["id"], gid, rule_id, status="category_mismatch",
                                                skip_reason="不符合插画或写真图集范围")
                continue
            if not is_manual_job and art_intake_only(rule):
                # Retain the queue's pause, lease and cancellation semantics.
                # The original live rating is the only approval. No second
                # model request, synthetic rating or score threshold.
                score = primary_score_for(intake, lane)
                if (j["review_only"] or score is None or not confirmed_art_intake(item, intake, rule, v2)
                        or not self.cache.allows_selection(item["id"], rule)):
                    reason = "没有当前素材的有效初评，仅供审阅"
                    if self.cache.update_leased_job(j, status="review_only", lease_owner="", lease_until=0, skip_reason=reason):
                        self.cache.upsert_candidate(item["id"], gid, rule_id, status="review_only", skip_reason=reason)
                    continue
                if not self._is_job_valid(j, gid, rev, rule_id=rule_id, rule_rev=rule["rev"], require_images=True):
                    self.cache.update_leased_job(j, status="revoked", lease_owner="", lease_until=0, skip_reason="来源或规则已变更")
                    continue
                self._approve_delivery(j, item, intake["id"], rule, v2, score)
                continue
            positions = ((intake or {}).get("samples") or {}).get("positions", [])
            if positions:
                item["_intake_positions"] = positions
            ctx_fp = context_fingerprint(item.get("context"))
            ckey = build_cache_key(
                reply_hint=item.get("reply_hint") is True,
                content_fp=item.get("fingerprint", ""),
                kind=item.get("kind", ""),
                context_required=bool(item.get("context_required")),
                model=out_model,
                stage="outbound",
                prompt_version=v2["prompt_version"],
                rule_standard_ver=standard_version(model_lane(rule), standard),
                intake_positions=positions,
                preview_limit=preview_limit,
                image_ocr=ocr,
                context_fp=ctx_fp,
                preference_version=pref_ver,
                auth_scope=f"{self._auth_scope(gid)}:{rev}:{version}:{origin(j, item)}:{bool(v2.get('use_preferences', True))}",
                model_version=repr((identity, v2.get("independent_review", True), v2.get("gpt_reasoning_effort"))),
            )
            if not is_manual_job and out_model == "local":
                self._apply_local_outbound(j, item, intake, rule, v2, reuse_reason="本地规则判定")
                continue
            cached = None if is_manual_job else self.cache.lookup_assessment_cache(ckey, gid=gid)
            if cached:
                if not self._is_job_valid(j, gid, rev, rule_id=j["rule_id"], rule_rev=j.get("rule_rev", 0),
                                          model=out_model, require_images=_has_image(item)):
                    self.cache.update_job_if_active(j["id"], j["cancel_generation"], status="revoked",
                                                    lease_owner="", lease_until=0, skip_reason="来源或规则已变更")
                    continue
                cached = self.cache.reuse_assessment(j, ckey, version)
                if not cached:
                    self.cache.update_job_if_active(j["id"], j["cancel_generation"], lease_owner="", lease_until=0)
                    continue
                self.quota.record_cache_hit(model=out_model, stage="outbound", gid=gid, origin=origin(j, item))
                self._apply_outbound_verdict(j, item, cached, cached["id"], rule, v2)
                continue
            cache_keys[item["id"]] = ckey
            items_to_eval.append((j, item, intake))

        if not items_to_eval:
            return True

        if out_model == "gpt":
            async with self.quota.gpt_semaphore:
                decision = self.quota.reserve(origin=batch_origin(items_to_eval), model="gpt", stage="outbound", gid=gid, v2=v2)
                if not decision.allowed:
                    for j, item, _ in items_to_eval:
                        self.cache.update_leased_job(j, status="waiting_outbound_quota", next_attempt_at=decision.recover_at,
                            lease_owner="", lease_until=0, skip_reason=decision.reason,
                        )
                        if not is_manual_job:
                            self.cache.upsert_candidate(
                                item["id"], gid, rule_id, status="waiting_outbound_quota",
                                skip_reason="GPT 复评额度达到上限，等待恢复",
                                next_attempt_at=decision.recover_at,
                            )
                    return True
                return await self._exec_outbound_batch(gid, rev, out_model, rule, ocr, vision, preview_limit, v2, items_to_eval, cache_keys)

        if out_model == "qwen":
            self._outbound_waiting_qwen += 1
            try:
                async with self.qwen_semaphore:
                    items_to_eval = self._qwen_batch(items_to_eval)
                    if not items_to_eval:
                        return False
                    return await self._exec_outbound_batch(gid, rev, out_model, rule, ocr, vision, preview_limit, v2, items_to_eval, cache_keys)
            finally:
                self._outbound_waiting_qwen = max(0, self._outbound_waiting_qwen - 1)
        return await self._exec_outbound_batch(gid, rev, out_model, rule, ocr, vision, preview_limit, v2, items_to_eval, cache_keys)

    async def _exec_outbound_batch(self, gid, rev, model, rule, ocr, vision, preview_limit, v2, items_to_eval, cache_keys):
        level, rows = _model_rows(model, items_to_eval)
        example_ids = []
        batch_has_images = any(_has_image(r) for r in rows)
        reserved_at = self.rt.clock()
        lane = rule.get("lane", "fun")
        standard = rule.get("standard", "")
        pref_text = (
            self.prefs.retrieve_examples(
                gid=gid, lane=lane,
                exclude_item_ids=[r["id"] for r in rows],
                selected_item_ids=example_ids,
                categories=[a["category"] for _, _, a in items_to_eval if a and a.get("category")],
                tags=[tag for _, _, a in items_to_eval if a for tag in a.get("tags", [])],
                descriptions=[a.get("description", "") for _, _, a in items_to_eval if a],
            )
            if (not level and v2.get("use_preferences", True) and rule.get("preferences_enabled", True))
            else ""
        )
        expected_outbound_ver = int(v2.get("outbound_config_version", v2.get("config_version", 1)))
        rule_id = rule["id"]
        expected_rule_rev = int(rule.get("rev", 0) or 0)
        is_manual_job = str(rule_id).startswith("manual:")
        req_timeout = int(v2.get("qwen_timeout", 90) if model == "qwen" else v2.get("gpt_timeout", 90))
        self._outbound_state = "working"

        def auth_ok():
            with closing(self.rt.db.connect()) as c:
                current = config(c, self.rt.s)
            cur_rule = current["rules"].get(rule_id)
            rule_ok = is_manual_job or bool(
                cur_rule and cur_rule["enabled"] and (not expected_rule_rev or cur_rule["rev"] == expected_rule_rev)
            )
            return rule_ok and self._check_source_auth(gid, rev, model=model, require_images=batch_has_images)

        def outbound_ver_ok():
            with closing(self.rt.db.connect()) as c:
                current = config(c, self.rt.s)
            cur_v2 = self._v2(current)
            return (
                cur_v2.get("enabled") and not cur_v2.get("paused")
                and int(cur_v2.get("outbound_config_version", cur_v2.get("config_version", 1))) == expected_outbound_ver
            )

        # P1-1: Pausing intake (or stage-local outbound_paused after a batch started)
        # MUST NOT revoke or kill this batch! Global pause or an outbound config version
        # change discards stale output and keeps the job resumable as pending_outbound.
        def allowed():
            return outbound_ver_ok() and auth_ok()

        try:
            def request_allowed():
                return (allowed() and self._batch_active(items_to_eval)
                        and (not example_ids or self.prefs.examples_allowed(gid, example_ids)))

            if not self._batch_ready(items_to_eval, "outbound", model, request_allowed):
                if model == "gpt":
                    self.quota.complete(model=model, stage="outbound", gid=gid, reserved_at=reserved_at)
                return True
            try:
                with self._provider_reservation(model, "outbound", gid, items_to_eval, v2) as reservation:
                    if reservation:
                        reserved_at = reservation.reserved_at
                    results, rejected, meta = await self.rt.ai.evaluate_outbound(
                        model,
                        rows,
                        request_allowed,
                        lane=model_lane(rule),
                        standard=standard,
                        vision=vision,
                        image_ocr=ocr,
                        preview_limit=preview_limit,
                        preferences=pref_text,
                        reasoning_effort=v2.get("gpt_reasoning_effort", "medium"),
                        timeout=req_timeout,
                        prompt_version=v2["prompt_version"],
                        intake_hints=None,
                    )
            except RelayAIError as exc:
                msg = str(exc)
                err_code = _classify_error(exc)
                context_limit = getattr(exc, "context_limit", False)
                invalid = err_code in ("invalid_json", "invalid_fields") or "格式无效" in msg
                self._outbound_last_error = msg[:120]
                if model == "gpt" or not getattr(exc, "not_sent", False):
                    self.quota.complete(
                        origin=batch_origin(items_to_eval),
                        model=model, stage="outbound", gid=gid, failed=(not exc.deferred and err_code != "busy"),
                        error=msg, reserved_at=reserved_at,
                    )
                if err_code in _OFFLINE_CODES and model == "qwen":
                    until = self._record_qwen_offline(msg)
                    self._defer_offline([pair[0] for pair in items_to_eval], until, err_code, msg)
                    return True
                if err_code in _SPLITTABLE_CODES:
                    items_to_eval = self._submitted_jobs(items_to_eval, exc)
                    if self._split_truncated_batch(
                        items_to_eval, stage="outbound", v2=v2, error_code=err_code, context_limit=context_limit,
                    ):
                        return True
                for j, item, _ in items_to_eval:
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
            if self._outbound_state == "working":
                self._outbound_state = "idle"

        self._outbound_last_error = ""
        if model == "qwen":
            self._record_qwen_success(v2, stage="outbound")
        self.quota.complete(
            origin=batch_origin(items_to_eval), preview_images=meta.get("views", 0),
            failed=bool(meta.get("item_errors")), error=next(iter(meta.get("item_errors", {}).values()), ""),
            model=model, stage="outbound", gid=gid,
            ms=meta.get("ms", 0.0),
            input_tokens=meta.get("input_tokens"),
            output_tokens=meta.get("output_tokens"),
            reserved_at=reserved_at,
        )
        if not auth_ok():
            for j, _, _ in items_to_eval:
                self.cache.update_job_if_active(
                    j["id"], j.get("cancel_generation", 0),
                    status="revoked", lease_owner="", lease_until=0, skip_reason="规则或授权已变更，结果作废",
                )
            return True
        if not outbound_ver_ok():
            for j, _, _ in items_to_eval:
                self.cache.update_job_if_active(
                    j["id"], j.get("cancel_generation", 0),
                    status="pending_outbound", lease_owner="", lease_until=0, skip_reason="出库配置已变更或全局暂停，等待恢复",
                )
            return True

        for j, item, _ in items_to_eval:
            iid = item["id"]
            expected_gen = int(j.get("cancel_generation", 0) or 0)
            # P0-2: Guard against in-flight cancellation!
            if not self.cache.job_not_cancelled(j["id"], expected_gen):
                continue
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
                # The intake did not mark this as a reaction. An independent
                # review disagreeing with it must never archive the original.
                if res.get("is_reaction") and not is_manual_job:
                    mark(res, "disputed")
                compact = level or (res.get("samples") or {}).get("preflight")
                aid = self.cache.save_assessment(
                    iid, gid, res, allowed=allowed, job=j, cache_key="" if compact else cache_keys[iid],
                    rule_id=rule_id, config_version=expected_outbound_ver,
                    context_fp=context_fingerprint(item.get("context")),
                    views=res.get("views", 0), origin=origin(j, item), preference_used=bool(pref_text) and not compact,
                    input_tokens=meta.get("input_tokens"),
                    output_tokens=meta.get("output_tokens"),
                    ms=meta.get("ms"),
                )
                if aid:
                    if is_manual_job:
                        self.cache.update_job_if_active(j["id"], expected_gen, status="outbound_done", lease_owner="", lease_until=0, skip_reason="人工复评完成（不自动发送）")
                    else:
                        self._apply_outbound_verdict(j, item, res, aid, rule, v2)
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
