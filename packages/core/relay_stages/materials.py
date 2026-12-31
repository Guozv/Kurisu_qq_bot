"""Inspect material, verify source consent and attach anonymous discussion context."""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import closing

from ..relay_delivery import active
from ..relay_state import config
from ..relay_v2 import CATEGORY_TO_PRIMARY, CONTEXT_PRIMARIES, effective_outbound_model


def _item_body(row: dict) -> str:
    return " ".join(n.get("text", "") for n in row.get("nodes", [])).casefold()


def _has_image(row: dict) -> bool:
    return any(n.get("images") for n in row.get("nodes", []))


def _needs_context(item: dict, assessment: dict) -> bool:
    # Legacy structured categories retain their original dependency. Neither a
    # native reply nor an explanation/score is permission to read group history.
    return bool(
        item.get("context_required")
        or assessment.get("context_required")
        or CATEGORY_TO_PRIMARY.get(assessment.get("category")) in CONTEXT_PRIMARIES
    )


class MaterialStage:
    def _ocr_policy(self, cfg: dict, gid: str) -> bool:
        rules = [r for r in cfg["rules"].values() if r["enabled"] and gid in r["sources"]]
        return not rules or any(r.get("image_ocr", True) is not False for r in rules)

    def _auth_scope(self, gid: str) -> str:
        return f"{self.key}:{gid}"

    def _repeat_counts(self, gid: str) -> Counter:
        rows, _ = self.cache.list(int(gid), limit=500)
        return Counter(r.get("fingerprint", "") for r in rows)

    def _check_source_auth(self, gid: str, rev: int | None = None, *, model: str = "", require_images: bool = False) -> bool:
        with closing(self.rt.db.connect()) as c:
            cfg = config(c, self.rt.s)
            if not active(c, self.rt.s, cfg, gid, rev=rev):
                return False
            src = cfg["sources"].get(gid, {})
            if not src.get("models"):
                return False
            if require_images and not src.get("images"):
                return False
            if model == "gpt" and not self.rt.db.get_state("features", "gpt", self.rt.s.chatgpt_chat_enabled):
                return False
            return True

    def _is_job_valid(self, job: dict, gid: str, rev: int | None = None, *, rule_id: str = "", rule_rev: int = 0, model: str = "", require_images: bool = False) -> bool:
        """Unified validity check across intake, context, outbound & delivery (P0-1)."""
        if not self.cache.job_not_cancelled(job["id"], job.get("cancel_generation", 0)):
            return False
        if not self._check_source_auth(gid, rev, model=model, require_images=require_images):
            return False
        if rule_id and not str(rule_id).startswith("manual:"):
            with closing(self.rt.db.connect()) as c:
                cur_rule = config(c, self.rt.s)["rules"].get(rule_id)
            if not cur_rule or not cur_rule["enabled"] or (rule_rev and cur_rule["rev"] != rule_rev):
                return False
            with self.cache._db() as conn:
                cand = conn.execute(
                    "SELECT status FROM relay_candidates WHERE owner=? AND item_id=? AND rule_id=?",
                    (self.cache.owner, job["item_id"], rule_id),
                ).fetchone()
                stopped = conn.execute(
                    "SELECT 1 FROM relay_evaluation_jobs WHERE owner=? AND item_id=? "
                    "AND ((stage='intake' AND rule_id='') OR (stage IN ('context','outbound','delivery') AND rule_id=?)) "
                    "AND status IN ('cancelled','excluded','revoked') LIMIT 1",
                    (self.cache.owner, job["item_id"], rule_id),
                ).fetchone()
            if (cand and cand["status"] in ("cancelled", "revoked", "excluded")) or stopped:
                return False
        return True

    async def _resolve_context(self, related) -> bool:
        """Stage-1.5: enrich context-required screenshots with unified cancel guard (P0-1)."""
        with closing(self.rt.db.connect()) as c:
            v2 = self._v2(config(c, self.rt.s))
        if not v2.get("enabled") or v2.get("paused") or v2.get("outbound_paused"):
            return False
        jobs = await asyncio.to_thread(
            self.cache.lease_jobs, "context", ("pending_context",), limit=1, lease_owner="context"
        )
        if not jobs:
            return False
        job = jobs[0]
        gid = job["gid"]
        with closing(self.rt.db.connect()) as c:
            cfg = config(c, self.rt.s)
            is_active = active(c, self.rt.s, cfg, gid)
        v2 = self._v2(cfg)
        rule = cfg["rules"].get(job["rule_id"])
        item = self.cache.get(job["item_id"])
        if not item or item.get("excluded"):
            self.cache.update_leased_job(job, status="excluded" if item else "expired", lease_owner="", lease_until=0)
            return True
        # A queued hint from an earlier version is not a confirmed dependency.
        # Model confirmations and explicit owner requests persist an attachment
        # marker even when no discussion has been found yet.
        if not item.get("context_required") or item.get("archived"):
            self.cache.update_leased_job(job, status="review_only", lease_owner="", lease_until=0,
                                         skip_reason="没有已确认的图片上下文依赖")
            return True
        if item["kind"] != "image":
            self.cache.update_leased_job(job, status="missing_context", lease_owner="", lease_until=0,
                                         skip_reason="仅支持为独立图片补查关联讨论，打包记录需人工核实")
            return True
        if not is_active or (job["rule_id"] and (
            not rule or not rule["enabled"] or gid not in rule["sources"]
            or (job.get("rule_rev") and job["rule_rev"] != rule["rev"])
        )):
            self.cache.update_leased_job(job, status="revoked", lease_owner="", lease_until=0, skip_reason="规则或授权已变更")
            return True
        if rule and self._is_too_old_for_auto(item, v2, rule, self.rt.clock()):
            self.cache.update_leased_job(job, status="review_only", lease_owner="", lease_until=0, skip_reason="超过自动投递时限")
            return True
        if rule and (item.get("legacy_material") or not rule.get("context_enabled", True)):
            reason = "旧版采集或规则未启用关联讨论，仅供审阅"
            self.cache.update_leased_job(job, status="review_only", lease_owner="", lease_until=0, skip_reason=reason)
            self.cache.upsert_candidate(item["id"], gid, rule["id"], status="review_only", skip_reason=reason)
            return True
        src_rev = cfg["sources"][gid]["rev"]
        rule_id = job["rule_id"]
        rule_rev = int((rule or {}).get("rev", 0) or 0)

        def guard():
            return self._is_job_valid(job, gid, src_rev, rule_id=rule_id, rule_rev=rule_rev)

        if not guard():
            self.cache.update_leased_job(job, status="revoked", lease_owner="", lease_until=0,
                                         skip_reason="授权或规则已变更")
            return True

        ctx = await related(self.rt.capture, item, guard, rule=rule)
        # Re-verify cancellation, consent, and rule_rev immediately AFTER async related() returns!
        if not guard():
            if self.cache.job_not_cancelled(job["id"], job.get("cancel_generation", 0)):
                self.cache.update_leased_job(job, status="revoked", lease_owner="", lease_until=0, skip_reason="授权或规则已变更")
            return True
        attached = await asyncio.to_thread(self.cache.attach_context, item, ctx) if ctx else False
        # Re-verify once more before creating downstream outbound candidate/job!
        if not guard():
            return True
        if not attached:
            reason = "未找到可核验的同群关联讨论，待核实，不能单独转发"
            if self.cache.update_leased_job(job, status="missing_context", lease_owner="", lease_until=0,
                                            skip_reason=reason) and rule:
                self.cache.upsert_candidate(
                    item["id"], gid, rule_id, status="missing_context",
                    context_status="missing", context_reason=reason, skip_reason=reason,
                )
            return True
        if not rule:
            # An owner request or an assessment without a matching rule can
            # enrich the private library but never create an outbound job.
            self.cache.update_leased_job(job, status="review_only", lease_owner="", lease_until=0,
                                         skip_reason="已附加匿名关联讨论，仅供审阅")
            return True
        if not self.cache.update_leased_job(job, status="intake_done", lease_owner="", lease_until=0, skip_reason=""):
            return True
        out_model = effective_outbound_model(rule, v2)
        out_status = "waiting_manual" if out_model == "manual" else "pending_outbound"
        self.cache.upsert_candidate(
            item["id"], gid, rule_id, status=out_status,
            context_status="attached", context_reason="已附加匿名关联讨论",
        )
        self.cache.enqueue_job(
            item["id"], gid, "outbound", rule_id=rule_id, rule_rev=rule_rev,
            model=out_model, status=out_status, config_version=v2["config_version"],
            priority_score=int(job.get("priority_score", 0)),
        )
        return True
