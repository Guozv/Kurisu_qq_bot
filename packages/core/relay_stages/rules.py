"""Apply local filters, age and score thresholds and route candidates between stages."""

from __future__ import annotations

from collections import Counter
from urllib.parse import urlsplit

from ..memory_privacy import _PRIVACY_URL_RE
from ..relay_art import accepts_art_item, art_intake_only
from ..relay_state import in_hours
from ..relay_v2 import (
    REACTION_CATEGORIES,
    assessment_matches,
    display_category,
    review_status_for,
    LANE_CATEGORY,
    effective_outbound_model,
    intake_threshold_for,
    outbound_threshold_for,
    primary_score_for,
)
from .materials import _item_body, _needs_context


def _rule_local_filter(row: dict, rule: dict, *, repeat_counts: Counter | None = None, check_hours: bool = True) -> str:
    """Full parity with V1 `_eligible()` + `_triggers()`. Returns skip code or empty string."""
    if check_hours and not in_hours(rule, row["at"]):
        return "outside_hours"
    if rule.get("include") and row["uid"] not in rule["include"]:
        return "sender"
    if row["uid"] in rule.get("exclude", []):
        return "sender"
    if rule.get("kinds") and row["kind"] not in rule["kinds"]:
        return "kind"
    if rule.get("lane") == "art" and not accepts_art_item(rule, row):
        return "kind"
    body = _item_body(row)
    if any(w.casefold() in body for w in rule.get("blocked", [])):
        return "blocked"
    if int(rule.get("repeats", 0) or 0) > 0 and repeat_counts is not None:
        if repeat_counts.get(row.get("fingerprint", ""), 0) < int(rule["repeats"]):
            return "trigger"
    if rule.get("keywords") and not any(w.casefold() in body for w in rule["keywords"]):
        return "trigger"
    if rule.get("domains"):
        hosts = [urlsplit(m[0]).hostname or "" for m in _PRIVACY_URL_RE.finditer(body)]
        if not any(
            h == d.casefold() or h.endswith("." + d.casefold())
            for h in hosts
            for d in rule["domains"]
        ):
            return "trigger"
    return ""


class RuleStage:
    def _auto_boundary(self, v2: dict, rule: dict | None = None) -> float:
        """P0-2: Old material collected before cutover, V2 enable, or rule creation is review_only."""
        auto_since = float(getattr(self.rt, "_auto_since", 0.0) or 0.0)
        enabled_at = float(v2.get("enabled_at", 0.0) or 0.0)
        rule_since = float((rule or {}).get("since", 0.0) or 0.0)
        return max(auto_since, enabled_at, rule_since)

    def _is_too_old_for_auto(self, item: dict, v2: dict, rule: dict | None, now: float) -> bool:
        at = float(item.get("at", 0))
        if at < self._auto_boundary(v2, rule):
            return True
        max_hours = int((rule or {}).get("max_auto_age_hours") or v2.get("max_auto_age_hours", 6))
        return (now - at) >= max_hours * 3600

    def _route_after_intake(self, item: dict, assessment: dict, intake_id: str, cfg: dict, v2: dict, intake_cache_key: str, *, intake_job: dict | None = None):
        """Evaluate all enabled rules locally using ONE shared intake assessment."""
        now = self.rt.clock()
        gid = item["gid"]
        intake_job_id = intake_job["id"] if intake_job else self.cache.enqueue_job(item["id"], gid, "intake")
        expected_gen = int((intake_job or {}).get("cancel_generation", 0) or 0)
        if not intake_job_id or not self.cache.job_not_cancelled(intake_job_id, expected_gen):
            return
        if item.get("excluded"):
            self.cache.update_job_if_active(intake_job_id, expected_gen, status="excluded", lease_owner="", lease_until=0, skip_reason="人工排除")
            return
        if intake_job and intake_job.get("review_only"):
            self.cache.update_leased_job(
                intake_job, status="review_only", lease_owner="", lease_until=0,
                skip_reason="旧失败任务已补分，仅供审阅，不自动补发",
            )
            return
        correction = self.cache.reaction_correction(item)
        if correction == "reaction":
            self.cache.archive_reaction_item(item["id"], reason="reaction")
            return
        if correction and (assessment.get("is_reaction") or assessment.get("category") != LANE_CATEGORY[correction]):
            self.cache.update_job_if_active(
                intake_job_id, expected_gen, status="review_only", lease_owner="", lease_until=0,
                skip_reason="同群同一素材曾由主人纠正，当前判断有分歧，仅供审阅",
            )
            return
        if item.get("archived") or assessment.get("is_reaction") or assessment.get("category") in REACTION_CATEGORIES:
            self.cache.archive_reaction_item(item["id"], reason="reaction")
            self.cache.update_job_if_active(
                intake_job_id, expected_gen, status="archived",
                lease_owner="", lease_until=0, skip_reason="表情包已归档（仅用于模型测试）",
            )
            return
        needs_ctx = _needs_context(item, assessment)
        if not self.cache.update_job_if_active(
            intake_job_id,
            expected_gen,
            status="intake_done",
            lease_owner="",
            lease_until=0,
            context_required=int(needs_ctx),
            priority_score=int(assessment.get("score") or 0),
        ):
            return
        # Historical backfill OR pre-cutover/pre-V2 items stay review_only!
        if item.get("legacy_material"):
            self.cache.update_job_if_active(intake_job_id, expected_gen, status="review_only", skip_reason="旧版采集，仅供审阅")
            return
        if item.get("historical"):
            self.cache.update_job_if_active(intake_job_id, expected_gen, status="review_only", skip_reason="历史补拉仅供审阅")
            return
        if float(item.get("at", 0)) < self._auto_boundary(v2, None):
            self.cache.update_job_if_active(intake_job_id, expected_gen, status="review_only", skip_reason="V2 启用前采集，仅供审阅")
            return

        rules = [r for r in cfg["rules"].values() if r["enabled"] and gid in r["sources"]]
        state = review_status_for(assessment)
        if state and (assessment.get("review_status") or state == "pending"):
            # A hold is terminal. It is neither a routing failure nor an
            # approval request that can be sent via "approve_send".
            status = "review_pending" if state == "pending" else "skipped"
            reason = assessment.get("reason") or ("需要核实" if state == "pending" else "不适合转发")
            if not self.cache.update_job_if_active(intake_job_id, expected_gen, status=status, skip_reason=reason):
                return
            if state == "pending":
                for rule in rules:
                    if (display_category(assessment.get("category")) == LANE_CATEGORY[rule["lane"]]
                            and not self._is_too_old_for_auto(item, v2, rule, now)
                            and not _rule_local_filter(item, rule)):
                        self.cache.upsert_candidate(item["id"], gid, rule["id"], status=status,
                                                    intake_assessment_id=intake_id, skip_reason=reason,
                                                    priority_score=int(assessment.get("score") or 0))
            return
        if not rules:
            if needs_ctx:
                self.cache.enqueue_job(
                    item["id"], gid, "context", status="pending_context", context_required=True,
                    config_version=v2["config_version"],
                )
            else:
                self.cache.update_job_if_active(intake_job_id, expected_gen, status="review_only", skip_reason="无启用规则")
            return

        repeats = self._repeat_counts(gid)
        matched_any = False
        best_skip = "category_mismatch"
        missing_reason = ""
        for rule in rules:
            if self._is_too_old_for_auto(item, v2, rule, now):
                best_skip = "review_only"
                reason = "规则或 V2 启用前采集，仅供审阅" if float(item.get("at", 0)) < self._auto_boundary(v2, rule) else "超过自动投递时限，仅供审阅"
                self.cache.upsert_candidate(
                    item["id"], gid, rule["id"], status="review_only",
                    intake_assessment_id=intake_id, skip_reason=reason,
                    priority_score=int(primary_score_for(assessment, rule["lane"]) or 0),
                )
                continue
            local_skip = _rule_local_filter(item, rule, repeat_counts=repeats)
            if local_skip:
                best_skip = local_skip
                self.cache.upsert_candidate(
                    item["id"], gid, rule["id"], status="category_mismatch",
                    intake_assessment_id=intake_id, skip_reason=f"本地过滤：{local_skip}",
                )
                continue
            lane = rule.get("lane", "fun")
            if not assessment_matches(assessment, rule, context_required=needs_ctx):
                best_skip = "category_mismatch"
                self.cache.upsert_candidate(
                    item["id"], gid, rule["id"], status="category_mismatch",
                    intake_assessment_id=intake_id,
                    skip_reason=f"分类不匹配：{assessment['category']}",
                )
                continue
            if needs_ctx and (not rule.get("context_enabled", True) or item["kind"] != "image"):
                missing_reason = ("仅支持为独立图片补查关联讨论，打包记录需人工核实"
                                  if item["kind"] != "image" else "需要匿名关联讨论，该规则未启用补查")
                self.cache.upsert_candidate(
                    item["id"], gid, rule["id"], status="missing_context", intake_assessment_id=intake_id,
                    context_status="missing", skip_reason=missing_reason,
                )
                continue
            if needs_ctx:
                matched_any = True
                self.cache.upsert_candidate(
                    item["id"], gid, rule["id"], status="pending_context",
                    intake_assessment_id=intake_id, context_status="pending",
                    context_reason=assessment.get("context_reason", "") or "需要关联讨论",
                    priority_score=int(primary_score_for(assessment, lane) or 0),
                )
                self.cache.enqueue_job(
                    item["id"], gid, "context", rule_id=rule["id"], rule_rev=rule["rev"],
                    status="pending_context", context_required=True,
                    config_version=v2["config_version"],
                    priority_score=int(primary_score_for(assessment, lane) or 0),
                )
                continue

            score = primary_score_for(assessment, lane)
            threshold = intake_threshold_for(assessment["category"], lane, v2, rule)
            if score is None or (not art_intake_only(rule) and score < threshold):
                best_skip = "intake_below"
                self.cache.upsert_candidate(
                    item["id"], gid, rule["id"], status="intake_below",
                    intake_assessment_id=intake_id,
                    priority_score=int(score or 0),
                    skip_reason=f"初评 {score} 分低于门槛 {threshold} 分",
                )
                continue
            matched_any = True
            out_model = effective_outbound_model(rule, v2)
            out_status = "waiting_manual" if out_model == "manual" else "pending_outbound"
            self.cache.upsert_candidate(
                item["id"], gid, rule["id"], status=out_status,
                intake_assessment_id=intake_id, priority_score=int(score),
            )
            self.cache.enqueue_job(
                item["id"], gid, "outbound", rule_id=rule["id"], rule_rev=rule["rev"],
                model=out_model, status=out_status, config_version=v2["config_version"],
                priority_score=int(score),
            )
        if not matched_any:
            final_status = best_skip if best_skip in ("review_only", "intake_below") else "category_mismatch"
            self.cache.update_job_if_active(
                intake_job_id, expected_gen, status="missing_context" if missing_reason else final_status,
                skip_reason=missing_reason or best_skip,
            )
        else:
            # Wake outbound worker immediately when any candidate needs context or outbound review.
            self.notify_outbound()

    def _apply_local_outbound(self, job: dict, item: dict, intake: dict | None, rule: dict, v2: dict, *, reuse_reason: str):
        if not intake or intake.get("status") != "completed":
            self.cache.update_leased_job(job, status="model_unavailable", lease_owner="", lease_until=0, skip_reason="缺少初评结果")
            return
        lane = rule.get("lane", "fun")
        score = primary_score_for(intake, lane)
        threshold = outbound_threshold_for(intake.get("category", ""), lane, v2, rule)
        cat_ok = assessment_matches(intake, rule, context_required=bool(item.get("context_required")))
        recommend = bool(cat_ok and score is not None and score >= threshold)
        verdict = {
            "category": intake.get("category", ""),
            "review_status": intake.get("review_status", ""),
            "is_portrait": intake.get("is_portrait", False),
            "is_reaction": intake.get("is_reaction", False),
            "score": int(score or 0),
            "recommend": recommend,
            "reason": f"{reuse_reason}：{intake.get('reason', '')}"[:100],
            "confidence": intake.get("confidence", 0.5),
        }
        self._apply_outbound_verdict(job, item, verdict, intake.get("id", ""), rule, v2)

    def _apply_outbound_verdict(self, job: dict, item: dict, verdict: dict, out_id: str, rule: dict, v2: dict):
        gid, rule_id = item["gid"], rule["id"]
        if not self.cache.job_not_cancelled(job["id"], job["cancel_generation"]):
            return
        if job.get("review_only") or item.get("legacy_material") or self._is_too_old_for_auto(item, v2, rule, self.rt.clock()):
            reason = "旧失败任务已补分，仅供审阅" if job.get("review_only") else "超过自动投递时限，仅供审阅"
            if self.cache.update_leased_job(job, status="review_only", lease_owner="", lease_until=0, skip_reason=reason):
                self.cache.upsert_candidate(item["id"], gid, rule_id, status="review_only",
                                            outbound_assessment_id=out_id, skip_reason=reason)
            return
        if item.get("archived") or verdict.get("is_reaction") or verdict.get("category") in REACTION_CATEGORIES:
            self.cache.archive_reaction_item(item["id"], reason="reaction")
            self.cache.update_job_if_active(
                job["id"], job.get("cancel_generation", 0),
                status="archived", lease_owner="", lease_until=0,
                skip_reason="表情包已归档（仅用于模型测试）",
            )
            return
        lane = rule.get("lane", "fun")
        needs_ctx = _needs_context(item, verdict)
        score = verdict.get("score")
        threshold = outbound_threshold_for(verdict.get("category", ""), lane, v2, rule)
        review = review_status_for(verdict)
        if review and (verdict.get("review_status") or review == "pending"):
            status = "review_pending" if review == "pending" else "skipped"
            reason = verdict.get("reason") or ("需要核实" if review == "pending" else "不适合转发")
            if self.cache.update_leased_job(job, status=status, lease_owner="", lease_until=0, skip_reason=reason):
                self.cache.upsert_candidate(item["id"], gid, rule_id, status=status,
                                            outbound_assessment_id=out_id, skip_reason=reason,
                                            priority_score=int(job.get("priority_score") or 0))
            return
        if not assessment_matches(verdict, rule, context_required=needs_ctx):
            reason = f"复评分类不匹配：{verdict.get('category', '')}"
            self.cache.update_leased_job(job, status="category_mismatch", lease_owner="", lease_until=0, skip_reason=reason)
            self.cache.upsert_candidate(item["id"], gid, rule_id, status="category_mismatch", outbound_assessment_id=out_id, skip_reason=reason)
            return
        if needs_ctx and (not rule.get("context_enabled", True) or not item.get("context")):
            reason = "缺少可核验的关联讨论"
            self.cache.update_leased_job(job, status="missing_context", lease_owner="", lease_until=0, skip_reason=reason)
            self.cache.upsert_candidate(item["id"], gid, rule_id, status="missing_context", outbound_assessment_id=out_id, skip_reason=reason)
            return
        if not verdict.get("recommend") or score is None or score < threshold:
            reason = verdict.get("reason") or f"复评 {score} 分低于门槛 {threshold} 分"
            self.cache.update_leased_job(job, status="outbound_below", lease_owner="", lease_until=0, skip_reason=reason[:120], priority_score=int(score or 0))
            self.cache.upsert_candidate(item["id"], gid, rule_id, status="outbound_below", outbound_assessment_id=out_id, priority_score=int(score or 0), skip_reason=reason[:120])
            return
        self._approve_delivery(job, item, out_id, rule, v2, score)

    def _approve_delivery(self, job, item, out_id, rule, v2, score):
        """Queue an existing decision. Keep the original score for sorting only."""
        gid, rule_id = item["gid"], rule["id"]
        if not self.cache.update_leased_job(job, status="pending_delivery", lease_owner="", lease_until=0, priority_score=int(score), skip_reason=""):
            return
        self.cache.upsert_candidate(item["id"], gid, rule_id, status="pending_delivery", outbound_assessment_id=out_id, priority_score=int(score), skip_reason="")
        self.cache.enqueue_job(
            item["id"], gid, "delivery", rule_id=rule_id, rule_rev=rule.get("rev", 0),
            status="pending_delivery", priority_score=int(score),
            manual_boost=int(job.get("manual_boost", 0)), config_version=v2["config_version"],
        )
        self.notify_delivery()

    def re_evaluate_local(self, rule: dict, cfg: dict) -> int:
        """Re-apply updated local threshold/targets/schedule WITHOUT calling any model or auto-sending."""
        v2 = self._v2(cfg)
        updated = 0
        with self.cache._db() as conn:
            rows = conn.execute(
                "SELECT DISTINCT item_id, gid FROM relay_assessments "
                "WHERE owner=? AND stage='intake' AND status='completed'",
                (self.cache.owner,),
            ).fetchall()
        repeats_by_gid: dict[str, Counter] = {}
        for row in rows:
            if row["gid"] not in rule.get("sources", []):
                continue
            item = self.cache.get(row["item_id"])
            if not item or item.get("excluded") or item.get("historical") or item.get("legacy_material"):
                continue
            if self._is_too_old_for_auto(item, v2, rule, self.rt.clock()):
                continue
            intake = self.cache.latest_assessment(item["id"], "intake", rule_id="")
            if not intake:
                continue
            repeats = repeats_by_gid.setdefault(item["gid"], self._repeat_counts(item["gid"]))
            local_skip = _rule_local_filter(item, rule, repeat_counts=repeats)
            lane = rule.get("lane", "fun")
            if local_skip:
                self.cache.upsert_candidate(item["id"], item["gid"], rule["id"], status="category_mismatch", skip_reason=f"本地过滤：{local_skip}")
                updated += 1
                continue
            score = primary_score_for(intake, lane)
            threshold = intake_threshold_for(intake.get("category", ""), lane, v2, rule)
            if review_status_for(intake):
                continue
            if not assessment_matches(intake, rule, context_required=bool(item.get("context_required"))):
                self.cache.upsert_candidate(item["id"], item["gid"], rule["id"], status="category_mismatch", skip_reason="分类不匹配")
            elif score is not None and (art_intake_only(rule) or score >= threshold):
                self.cache.upsert_candidate(
                    item["id"], item["gid"], rule["id"], status="review_only",
                    intake_assessment_id=intake["id"], priority_score=int(score),
                    skip_reason="规则门槛已更新（仅本地重判，不自动补发旧素材）",
                )
            else:
                self.cache.upsert_candidate(
                    item["id"], item["gid"], rule["id"], status="intake_below",
                    intake_assessment_id=intake["id"], priority_score=int(score or 0),
                    skip_reason=f"本地重判：初评 {score} 分低于新门槛 {threshold} 分",
                )
            updated += 1
        return updated
