"""Check credentials, enqueue eligible targets, pace catch-up and reconcile receipts."""

from __future__ import annotations

import json
from contextlib import closing

from ..profile_memory import ProfileError
from ..relay_art import accepts_art_item, art_intake_only
from ..relay_delivery import active, enqueue, material, next_recovery_slot
from ..relay_state import config, ident, in_hours, targets
from .. import relay_models
from ..relay_v2 import (
    STOPPED_CANDIDATE_STATUSES,
    art_approval_matches,
    assessment_matches,
    context_fingerprint,
    effective_outbound_model,
    outbound_threshold_for,
    primary_score_for,
)

DELIVERY_ACTIVE_STATUSES = ("pending_delivery", "waiting_delivery_quota")
_CONTEXT_MISSING = "缺少可核验的匿名关联讨论"
_CONTEXT_CHANGED = "关联讨论已变化或过期"


def _aggregate_outbox_status(per_target: dict[str, str]) -> str:
    """Derive a truthful aggregate status across multiple target groups (P1-4)."""
    if not per_target:
        return "in_outbox"
    vals = set(per_target.values())
    if "pending_delivery" in vals:
        return "pending_delivery"
    if "waiting_delivery_quota" in vals:
        return "waiting_delivery_quota"
    if "delivery_uncertain" in vals:
        return "delivery_uncertain"
    if "sending" in vals:
        return "sending"
    if "in_outbox" in vals:
        return "in_outbox"
    if "sent" in vals:
        if vals & {"delivery_failed", "cancelled"}:
            return "partial_sent"
        return "sent"
    if "delivery_failed" in vals:
        return "delivery_failed"
    if vals == {"duplicate"}:
        return "duplicate"
    if "cancelled" in vals:
        return "cancelled"
    return "in_outbox"


def sync_delivery_statuses(db, cache, owner_key: str) -> int:
    """Synchronize authoritative Outbox / relay_deliveries receipts back into V2 tables.

    P1-2: Honors `retry_after_at` so stale `failed`/`cancelled` rows from an earlier
          attempt never overwrite a fresh retry, while ALWAYS honoring `sent` and
          `uncertain` so we never double-send.
    P2-1: Skips unchanged rows to avoid unnecessary SQLite writes.
    """
    with closing(db.connect()) as c:
        rows = c.execute(
            """SELECT d.id, d.target, d.ids, d.rule, d.receipt, d.at, o.status, o.last_error
               FROM relay_deliveries d
               JOIN outbox o ON o.dedupe_key='relay:'||d.id
               WHERE d.scope=? AND d.rule!=''
               ORDER BY d.at DESC, o.id DESC LIMIT 300""",
            (owner_key,),
        ).fetchall()
    if not rows:
        return 0
    # Latest record per (item_id, rule, target), plus any historical sent/uncertain lock.
    records: dict[tuple[str, str], dict[str, list[tuple[float, str, str]]]] = {}
    for row in rows:
        try:
            item_ids = json.loads(row["ids"] or "[]")
        except (TypeError, ValueError):
            continue
        ost = row["status"]
        if ost == "sent":
            mapped = "sent" if row["receipt"] else "delivery_uncertain"
        elif ost == "sending":
            mapped = "sending"
        elif ost == "pending":
            mapped = "in_outbox"
        elif ost == "uncertain":
            mapped = "delivery_uncertain"
        elif ost == "cancelled":
            mapped = "cancelled"
        else:
            mapped = "delivery_failed"
        err = str(row["last_error"] or "")[:100] if mapped == "delivery_failed" else ""
        at = float(row["at"] or 0.0)
        for iid in item_ids:
            records.setdefault((iid, row["rule"]), {}).setdefault(str(row["target"]), []).append((at, mapped, err))

    updated = 0
    with cache._db(write=True) as conn:
        for (iid, rule_id), targets in records.items():
            cand = conn.execute(
                "SELECT status, target_statuses, skip_reason, retry_after_at FROM relay_candidates "
                "WHERE owner=? AND item_id=? AND rule_id=?",
                (cache.owner, iid, rule_id),
            ).fetchone()
            if not cand:
                continue
            retry_after = float(cand["retry_after_at"] or 0.0)
            try:
                existing_ts = json.loads(cand["target_statuses"] or "{}")
                if not isinstance(existing_ts, dict):
                    existing_ts = {}
            except (TypeError, ValueError):
                existing_ts = {}
            merged_ts = dict(existing_ts)
            err = ""
            for target, entries in targets.items():
                # Always respect any authoritative sent / uncertain row regardless of retry_after.
                locked = next((m for _, m, _ in entries if m in ("sent", "delivery_uncertain")), None)
                if locked:
                    merged_ts[target] = locked
                    continue
                # Otherwise only apply attempts at or after retry_after_at (if a retry is active!).
                latest_at, latest_status, latest_err = entries[0]
                if (retry_after > 0 and latest_at <= retry_after
                        and latest_status in ("delivery_failed", "cancelled")
                        and existing_ts.get(target) in ("pending_delivery", "waiting_delivery_quota")):
                    continue
                merged_ts[target] = latest_status
                if latest_err:
                    err = latest_err
            agg = _aggregate_outbox_status(merged_ts)
            ts_json = json.dumps(merged_ts, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            # P0: Manual/consent stop states (cancelled, excluded, revoked) MUST NOT be
            # overwritten by receipt sync! Preserve authoritative sent/uncertain receipts
            # in target_statuses ONLY, while keeping the candidate locked as stopped.
            if cand["status"] in (*STOPPED_CANDIDATE_STATUSES, "review_only"):
                if cand["target_statuses"] != ts_json:
                    conn.execute(
                        "UPDATE relay_candidates SET target_statuses=? WHERE owner=? AND item_id=? AND rule_id=?",
                        (ts_json, cache.owner, iid, rule_id),
                    )
                    updated += 1
                continue
            reason = {
                "sent": "", "in_outbox": "已进入发送队列，等待回执", "sending": "正在发送",
                "delivery_uncertain": "未确认送达，不自动重发",
                "partial_sent": "部分目标已送达，请核对其他目标",
                "delivery_failed": err or "发送失败", "cancelled": "发送已取消",
            }.get(agg, err or cand["skip_reason"])
            changed = (cand["status"], cand["target_statuses"], cand["skip_reason"]) != (agg, ts_json, reason)
            if changed:
                conn.execute(
                    """UPDATE relay_candidates SET status=?, target_statuses=?, skip_reason=?
                       WHERE owner=? AND item_id=? AND rule_id=?""",
                    (agg, ts_json, reason, cache.owner, iid, rule_id),
                )
            delta = conn.execute(
                """UPDATE relay_evaluation_jobs
                   SET status=?, skip_reason=?, error=CASE WHEN ?='sent' THEN '' ELSE error END
                   WHERE owner=? AND item_id=? AND rule_id=? AND stage IN ('delivery','outbound')
                     AND status NOT IN ('cancelled','excluded','revoked','review_only')
                     AND (status!=? OR skip_reason!=? OR (?='sent' AND error!=''))""",
                (agg, reason, agg, cache.owner, iid, rule_id, agg, reason, agg),
            ).rowcount
            updated += int(bool(changed or delta))
    return updated


class DeliveryStage:
    def _delivery_stop(self, rc, cand, rule):
        return rc.execute(
            """SELECT CASE WHEN status IN ('cancelled','excluded','revoked') THEN status
                           WHEN paused THEN 'paused' WHEN review_only THEN 'review_only'
                           ELSE 'revoked' END AS status
               FROM relay_evaluation_jobs WHERE owner=? AND item_id=?
                 AND ((stage='intake' AND rule_id='') OR (stage IN ('context','outbound','delivery') AND rule_id=?))
                 AND (status IN ('cancelled','excluded','revoked') OR paused=1 OR review_only=1
                      OR (rule_rev>0 AND rule_rev!=?)) LIMIT 1""",
            (self.cache.owner, cand["item_id"], cand["rule_id"], rule["rev"]),
        ).fetchone()

    def _verify_delivery_credential(self, cand: dict, item: dict, rule: dict, v2: dict) -> str:
        """P0-1: Verify an authoritative outbound approval before allowing Outbox enqueue.

        Returns empty string if authorized to send, otherwise clear skip reason.
        """
        with relay_models.select("relay.outbound", "rule:" + rule["id"], item.get("model_revision", 0)) as route:
            out_model = route.provider(effective_outbound_model(rule, v2))
        lane = rule.get("lane", "fun")
        if lane == "art" and not accepts_art_item(rule, item):
            return "不符合当前插画或写真图集范围"
        needs_ctx = bool(item.get("context_required"))
        if needs_ctx and (
            not rule.get("context_enabled", True) or item.get("kind") != "image"
            or not item.get("context") or lane != "fun"
        ):
            return _CONTEXT_MISSING
        if not self.cache.allows_selection(item["id"], rule):
            return "素材待核、已跳过或与当前规则不符"
        if out_model == "manual":
            if not int(cand.get("manual_approved") or 0):
                return "尚未获得人工批准发送"
            return ""
        if out_model == "local":
            intake = self.cache.latest_assessment(item["id"], "intake", rule_id="")
            if art_intake_only(rule):
                return "" if art_approval_matches(cand, item, intake, rule, v2) else "初评已变化或不满足仅初评分类条件"
            if not intake or intake.get("status") != "completed":
                return "缺少有效的初评结果"
            score = primary_score_for(intake, lane)
            threshold = outbound_threshold_for(intake.get("category", ""), lane, v2, rule)
            if not assessment_matches(intake, rule, context_required=needs_ctx):
                return "初评分类与规则不匹配"
            if score is None or score < threshold:
                return f"初评 {score} 分低于门槛 {threshold} 分"
            return ""
        # Model-based delivery requires a rule-specific approval. Intake alone never authorizes it.
        outbound = self.cache.latest_assessment(item["id"], "outbound", rule_id=rule["id"])
        if outbound and outbound.get("status") == "completed" and outbound.get("model") == out_model:
            if outbound.get("context_required") and not needs_ctx:
                return _CONTEXT_MISSING
            if (needs_ctx or outbound.get("context_fp")) and outbound.get("context_fp") != context_fingerprint(item.get("context")):
                return _CONTEXT_CHANGED
            if not outbound.get("recommend"):
                return "出库模型未推荐转发"
            score = outbound.get("score")
            threshold = outbound_threshold_for(outbound.get("category", ""), lane, v2, rule)
            if not assessment_matches(outbound, rule, context_required=needs_ctx):
                return "复评分类与规则不匹配"
            if type(score) is not int or score < threshold:
                return f"复评 {score} 分低于门槛 {threshold} 分"
            return ""
        # Only honour a pre-upgrade reuse if the candidate already records that exact approval.
        if item.get("legacy_material") and cand.get("status") in DELIVERY_ACTIVE_STATUSES and not outbound:
            intake = self.cache.latest_assessment(item["id"], "intake", rule_id="")
            if (intake and intake.get("status") == "completed" and intake.get("model") == out_model
                    and cand.get("outbound_assessment_id") == intake.get("id")
                    and intake.get("prompt_version") in ("relay-v2.0", "relay-v2.1")):
                score = primary_score_for(intake, lane)
                threshold = outbound_threshold_for(intake.get("category", ""), lane, v2, rule)
                if assessment_matches(intake, rule, context_required=needs_ctx) and score is not None and score >= threshold:
                    return ""
        return f"缺少有效的 {out_model.upper()} 出库复评结果"

    def _next_target_slot(self, c, target_list: list[str], now: float) -> float:
        """Estimate earliest time a rolling 3600s target quota frees up."""
        earliest = 0.0
        for t in target_list:
            row = c.execute(
                "SELECT min(coalesce(d.attempted,d.at)) FROM relay_deliveries d "
                "JOIN outbox o ON o.dedupe_key='relay:'||d.id "
                "WHERE d.scope=? AND d.target=? AND o.status IN ('pending','sending','sent','uncertain') "
                "AND coalesce(d.attempted,d.at)>?",
                (self.key, str(t), now - 3600),
            ).fetchone()
            if row and row[0]:
                candidate_at = float(row[0]) + 3600.0 + 1.0
                earliest = min(earliest or candidate_at, candidate_at)
        return max(now + 60.0, earliest)

    async def step_delivery(self) -> bool:
        """Priority-queue dispatch with strict credential check & per-target states (P0-1, P0-2, P1-5)."""
        sync_delivery_statuses(self.rt.db, self.cache, self.key)
        now = self.rt.clock()
        with closing(self.rt.db.connect()) as c:
            cfg = config(c, self.rt.s)
        v2 = self._v2(cfg)
        if not v2.get("enabled") or v2.get("paused") or cfg["blind"].get("running"):
            return False
        with self.cache._db() as conn:
            # No fixed top-N window: delayed or out-of-hours rules cannot block a ready rule.
            rows = [
                dict(r)
                for r in conn.execute(
                    """SELECT c.*, i.at AS item_at,
                              EXISTS(SELECT 1 FROM relay_evaluation_jobs j
                                     WHERE j.owner=c.owner AND j.item_id=c.item_id AND j.qwen_retry=1
                                       AND ((j.stage='intake' AND j.rule_id='')
                                            OR (j.stage='outbound' AND j.rule_id=c.rule_id))) AS recovery
                       FROM relay_candidates c JOIN items i ON i.id=c.item_id
                       WHERE c.owner=? AND c.status IN ('pending_delivery','waiting_delivery_quota')
                         AND c.next_attempt_at<=? AND i.at<=?
                       ORDER BY c.manual_boost DESC, recovery ASC, c.priority_score DESC, c.enqueued_at ASC""",
                    (self.cache.owner, now, now - 60),
                ).fetchall()
            ]
        if not rows:
            return False
        for cand in rows:
            rule = cfg["rules"].get(cand["rule_id"])
            if not rule or not rule["enabled"]:
                continue
            if now - float(cand["item_at"]) < max(60, rule.get("delay", 60)):
                continue
            if not in_hours(rule, now):
                continue
            # P0: Final hard check for cancelled, excluded, or revoked associated jobs!
            if cand["status"] in STOPPED_CANDIDATE_STATUSES:
                continue
            with self.cache._db() as conn:
                stopped_job = self._delivery_stop(conn, cand, rule)
            if stopped_job:
                if stopped_job["status"] == "paused":
                    continue
                self.cache.upsert_candidate(
                    cand["item_id"], cand["gid"], cand["rule_id"],
                    status=stopped_job["status"], skip_reason="任务已停止",
                )
                continue
            item = self.cache.get(cand["item_id"])
            if not item:
                self.cache.upsert_candidate(cand["item_id"], cand["gid"], cand["rule_id"], status="expired", skip_reason="素材已过期")
                continue
            if item.get("excluded"):
                self.cache.upsert_candidate(cand["item_id"], cand["gid"], cand["rule_id"], status="excluded", skip_reason="人工排除")
                continue
            if item.get("archived"):
                self.cache.upsert_candidate(cand["item_id"], cand["gid"], cand["rule_id"], status="excluded", skip_reason="表情包已归档（仅用于模型测试）")
                continue
            # P0-2: Final hard guard against historical or pre-cutover/pre-rule material!
            if item.get("historical") or self._is_too_old_for_auto(item, v2, rule, now):
                reason = "规则或 V2 启用前采集，停止自动投递" if float(item.get("at", 0)) < self._auto_boundary(v2, rule) else "超过自动投递时限，停止自动投递"
                self.cache.upsert_candidate(cand["item_id"], cand["gid"], cand["rule_id"], status="review_only", skip_reason=reason)
                dj = self.cache.enqueue_job(item["id"], cand["gid"], "delivery", rule_id=rule["id"])
                if dj:
                    self.cache.update_job(dj, status="review_only", lease_owner="", lease_until=0, skip_reason=reason)
                continue
            # P0-1: Mandatory outbound credential check! NEVER send without valid approval.
            cred_err = self._verify_delivery_credential(cand, item, rule, v2)
            if cred_err:
                if cred_err in (_CONTEXT_MISSING, _CONTEXT_CHANGED):
                    with self.cache._db(write=True) as conn:
                        for table in ("relay_candidates", "relay_evaluation_jobs"):
                            conn.execute(
                                f"UPDATE {table} SET status='missing_context',skip_reason=?,updated_at=? "
                                "WHERE owner=? AND item_id=? AND rule_id=? AND status IN (?,?)",
                                (cred_err, now, self.cache.owner, item["id"], rule["id"], *DELIVERY_ACTIVE_STATUSES),
                            )
                    continue
                out_model = effective_outbound_model(rule, v2)
                wait_st = "waiting_manual" if out_model == "manual" else "waiting_outbound_quota"
                if art_intake_only(rule):
                    wait_st = "review_only"
                self.cache.upsert_candidate(cand["item_id"], cand["gid"], cand["rule_id"], status=wait_st, skip_reason=cred_err)
                continue
            # P1-5: Determine exact remaining targets (skip targets already in_outbox / sent / duplicate / uncertain).
            try:
                per_target = json.loads(cand.get("target_statuses") or "{}")
                if not isinstance(per_target, dict):
                    per_target = {}
            except (TypeError, ValueError):
                per_target = {}
            # P0-1: Explicit allow-list! Only dispatch targets never tried, explicitly
            # marked pending_delivery, or waiting for rolling hourly quota recovery.
            # Never re-send delivery_failed, cancelled, in_outbox, sent, duplicate, or uncertain.
            remaining_targets = [
                str(t) for t in rule["targets"]
                if per_target.get(str(t)) in (None, "", "pending_delivery", "waiting_delivery_quota")
            ]
            if not remaining_targets:
                agg = _aggregate_outbox_status(per_target)
                self.cache.upsert_candidate(cand["item_id"], cand["gid"], cand["rule_id"], status=agg, target_statuses=per_target)
                continue
            expected_cand_ver = int(cand.get("candidate_version") or 1)
            expected_cancel_gen = int(cand.get("cancel_generation") or 0)
            expected_rule_rev = int(rule.get("rev", 0) or 0)
            dispatched = []
            outcomes: dict[str, str] = {}
            retry_at = 0.0
            with self.rt.db.transaction() as c:
                # P0 race fix: AFTER acquiring BEGIN IMMEDIATE on bot.sqlite3
                # (same global lock order as RelayStore.action: bot.sqlite3 -> relay_cache),
                # re-read authoritative candidate, jobs, rule version & consent before enqueue()!
                fresh = config(c, self.rt.s)
                now = self.rt.clock()
                fresh_v2 = self._v2(fresh)
                fresh_rule = fresh["rules"].get(cand["rule_id"])
                if not fresh_rule or not fresh_rule["enabled"] or int(fresh_rule.get("rev", 0) or 0) != expected_rule_rev:
                    continue
                if (not fresh_v2.get("enabled") or fresh_v2.get("paused") or fresh["blind"].get("running")
                        or not fresh["blind"].get("model") or not in_hours(fresh_rule, now)
                        or cand["gid"] not in fresh_rule["sources"]
                        or self._is_too_old_for_auto(item, fresh_v2, fresh_rule, now)):
                    continue
                if not active(c, self.rt.s, fresh, cand["gid"]):
                    self.cache.upsert_candidate(cand["item_id"], cand["gid"], cand["rule_id"], status="revoked", skip_reason="来源授权已撤销")
                    continue
                source = fresh["sources"][cand["gid"]]
                if art_intake_only(fresh_rule) and not (source.get("models") and source.get("images")):
                    self.cache.upsert_candidate(cand["item_id"], cand["gid"], cand["rule_id"],
                                                status="revoked", skip_reason="来源图片授权已撤销")
                    continue
                with self.cache._db() as rc:
                    fresh_cand = rc.execute(
                        "SELECT * "
                        "FROM relay_candidates WHERE owner=? AND item_id=? AND rule_id=?",
                        (self.cache.owner, cand["item_id"], cand["rule_id"]),
                    ).fetchone()
                    fresh_stopped = self._delivery_stop(rc, cand, fresh_rule)
                if (
                    not fresh_cand
                    or fresh_cand["status"] not in DELIVERY_ACTIVE_STATUSES
                    or fresh_cand["next_attempt_at"] > now
                    or fresh_stopped is not None
                    or int(fresh_cand["candidate_version"] or 1) != expected_cand_ver
                    or int(fresh_cand["cancel_generation"] or 0) != expected_cancel_gen
                ):
                    continue
                try:
                    fresh_ts = json.loads(fresh_cand["target_statuses"] or "{}")
                    if not isinstance(fresh_ts, dict):
                        fresh_ts = {}
                except (TypeError, ValueError):
                    fresh_ts = {}
                per_target = fresh_ts
                remaining_targets = [
                    str(t) for t in fresh_rule["targets"]
                    if per_target.get(str(t)) in (None, "", "pending_delivery", "waiting_delivery_quota")
                ]
                if not remaining_targets:
                    continue
                if not set(remaining_targets) <= targets(c, self.rt.s):
                    self.cache.upsert_candidate(cand["item_id"], cand["gid"], cand["rule_id"], status="revoked", skip_reason="目标群未授权")
                    continue
                try:
                    selected = material(c, self.rt.s, self.cache, [item["id"]], automatic=True)
                except ProfileError as exc:
                    self.cache.upsert_candidate(cand["item_id"], cand["gid"], cand["rule_id"], status="revoked", skip_reason=str(exc)[:100])
                    continue
                if self._verify_delivery_credential(dict(fresh_cand), selected[0], fresh_rule, fresh_v2):
                    continue
                max_age = fresh_rule.get("max_auto_age_hours") or fresh_v2["max_auto_age_hours"]
                deadline = float(item["at"]) + int(max_age) * 3600
                pace_slots = {}
                if cand["recovery"]:
                    for target in remaining_targets:
                        slot = next_recovery_slot(c, self.key, target)
                        if slot > now:
                            pace_slots[target] = slot
                            outcomes[target] = "recovery_interval"
                    remaining_targets = [t for t in remaining_targets if t not in pace_slots]
                dispatched = enqueue(
                    c, self.rt.s, self.rt.db, fresh, selected, remaining_targets, now,
                    rule=fresh_rule, outcomes=outcomes, deadline=deadline,
                    mode="recovery" if cand["recovery"] else "automatic",
                ) if remaining_targets else []
                quota_targets = [t for t, o in outcomes.items() if o == "hourly_limit"]
                retries = list(pace_slots.values())
                if quota_targets:
                    retries.append(self._next_target_slot(c, quota_targets, now))
                retry_at = min(deadline, *retries) if retries else 0.0
            for t, outcome in outcomes.items():
                if outcome == "queued":
                    per_target[t] = "in_outbox"
                elif outcome in ("hourly_limit", "recovery_interval"):
                    per_target[t] = "waiting_delivery_quota"
                elif outcome == "duplicate":
                    per_target[t] = "duplicate"
            agg = _aggregate_outbox_status(per_target)
            reason = (
                "积压恢复中，目标群两次投递至少间隔 120 秒" if pace_slots
                else "部分目标群达到每小时发送上限，等待恢复" if retry_at
                else ("目标群近七天已有相同或相似内容" if agg == "duplicate" else ("已进入 Outbox，等待发送回执" if dispatched else ""))
            )
            ts_json = json.dumps(per_target, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            # Guard post-enqueue writeback: NEVER overwrite a stop state or newer cancel_generation!
            with self.cache._db(write=True) as wc:
                updated = wc.execute(
                    """UPDATE relay_candidates
                       SET status=?, target_statuses=?, skip_reason=?, next_attempt_at=?,
                           candidate_version=candidate_version+1, updated_at=?
                       WHERE owner=? AND item_id=? AND rule_id=?
                         AND status NOT IN ('cancelled','excluded','revoked')
                         AND cancel_generation=? AND candidate_version=?""",
                    (agg, ts_json, reason[:120], retry_at, now, self.cache.owner, item["id"], cand["rule_id"],
                     expected_cancel_gen, expected_cand_ver),
                ).rowcount
                if not updated:
                    continue
                wc.execute(
                    """UPDATE relay_evaluation_jobs
                       SET status=?, next_attempt_at=?, lease_owner='', lease_until=0,
                           skip_reason=?, updated_at=?
                       WHERE owner=? AND item_id=? AND rule_id=? AND stage IN ('outbound','delivery')
                         AND status NOT IN ('cancelled','excluded','revoked')
                         AND paused=0""",
                    (agg, retry_at, reason[:120], now, self.cache.owner, item["id"], cand["rule_id"]),
                )
            if dispatched:
                return True
        return False

    async def step_catchup(self) -> bool:
        """Dispatch at most one catch-up item per target group while keeping >= 60s spacing
        and respecting the rule's rolling hourly quota. Zero SQLite writes when idle.
        """
        jobs_map = self.rt.db.get_state("relay_catchup_v2", self.key, {})
        if not isinstance(jobs_map, dict) or not any(isinstance(j, dict) and j.get("active") for j in jobs_map.values()):
            return False
        now = self.rt.clock()
        did_any = False
        changed = False
        with self.rt.db.transaction() as c:
            raw = c.execute(
                "SELECT value FROM state WHERE namespace='relay_catchup_v2' AND key=?",
                (self.key,),
            ).fetchone()
            jobs_map = json.loads(raw[0]) if raw and raw[0] else {}
            if not isinstance(jobs_map, dict):
                return False
            cfg = config(c, self.rt.s)
            if not cfg["v2"]["enabled"] or cfg["v2"]["paused"] or cfg["blind"].get("running"):
                return False
            for tgt, job in list(jobs_map.items()):
                if not isinstance(job, dict) or not job.get("active"):
                    continue
                q = list(job.get("queue") or [])
                if not q:
                    job["active"] = False
                    job["last_message"] = f"补发完成：已入队 {job.get('sent_count', 0)} 条，跳过 {job.get('skipped_count', 0)} 条。"
                    changed = True
                    continue
                rule = cfg["rules"].get(job.get("rule_id", ""))
                if not rule or not rule["enabled"] or job.get("rule_rev") != rule["rev"]:
                    job["active"] = False
                    job["queue"] = []
                    job["last_message"] = "规则已修改、停用或删除，补发已停止。"
                    changed = True
                    continue
                if now < float(job.get("next_dispatch_at") or 0.0):
                    continue
                if not cfg["blind"].get("model"):
                    job["active"] = False
                    job["queue"] = []
                    job["last_message"] = "未选定正式模型，补发已停止。"
                    changed = True
                    continue
                if not in_hours(rule, now):
                    job["next_dispatch_at"] = now + 60.0
                    job["last_message"] = "当前不在规则发送时段，等待进入时段后继续。"
                    changed = True
                    continue
                if str(tgt) not in targets(c, self.rt.s) or str(tgt) not in rule.get("targets", []):
                    job["active"] = False
                    job["queue"] = []
                    job["last_message"] = "目标群已移除或未授权，补发已停止。"
                    changed = True
                    continue
                interval = max(60.0, float(job.get("interval_seconds", 60) or 60))
                # Enforce >= 60s spacing against the actual latest delivery to this target too!
                last_row = c.execute(
                    "SELECT max(coalesce(d.attempted, d.at)) FROM relay_deliveries d "
                    "JOIN outbox o ON o.dedupe_key='relay:'||d.id "
                    "WHERE d.scope=? AND d.target=? AND o.status IN ('pending','sending','sent','uncertain')",
                    (self.key, str(tgt)),
                ).fetchone()
                if last_row and last_row[0] and (now - float(last_row[0])) < interval:
                    job["next_dispatch_at"] = float(last_row[0]) + interval
                    changed = True
                    continue
                hourly = int(rule.get("hourly", job.get("hourly", 6)) or 6)
                job["hourly"] = hourly
                job.setdefault("batch_id", ident())
                # Reapply the same threshold, context, dedupe and consent checks used at confirmation.
                eligible, _ = self.rt._catchup_candidates(c, cfg, rule, str(tgt), now=now)
                allowed_ids = {row[2] for row in eligible}
                # Pop until one item successfully enqueues, hourly cap is hit, or queue empties.
                while q:
                    iid = q.pop(0)
                    item = self.cache.get(iid)
                    if iid not in allowed_ids or not item or item.get("excluded") or item.get("archived"):
                        job["skipped_count"] = int(job.get("skipped_count", 0)) + 1
                        changed = True
                        continue
                    with self.cache._db() as rc:
                        stopped = rc.execute(
                            "SELECT 1 FROM relay_candidates WHERE owner=? AND item_id=? AND rule_id=? "
                            "AND status IN ('cancelled','excluded','revoked') LIMIT 1",
                            (self.cache.owner, iid, rule["id"]),
                        ).fetchone() or rc.execute(
                            "SELECT 1 FROM relay_evaluation_jobs WHERE owner=? AND item_id=? "
                            "AND ((stage='intake' AND rule_id='') OR (stage IN ('context','outbound','delivery') AND rule_id=?)) "
                            "AND status IN ('cancelled','excluded','revoked') LIMIT 1",
                            (self.cache.owner, iid, rule["id"]),
                        ).fetchone()
                    if stopped:
                        job["skipped_count"] = int(job.get("skipped_count", 0)) + 1
                        changed = True
                        continue
                    try:
                        selected = material(c, self.rt.s, self.cache, [iid], automatic=False)
                    except ProfileError:
                        job["skipped_count"] = int(job.get("skipped_count", 0)) + 1
                        changed = True
                        continue
                    if context_fingerprint(selected[0].get("context")) != job.get("context_fingerprints", {}).get(iid, ""):
                        job["skipped_count"] = int(job.get("skipped_count", 0)) + 1
                        changed = True
                        continue
                    outcomes: dict[str, str] = {}
                    try:
                        dispatched = enqueue(
                            c, self.rt.s, self.rt.db, cfg, selected, [str(tgt)], now,
                            rule=rule, outcomes=outcomes, hourly_limit=hourly,
                            mode="catchup", batch_id=job["batch_id"],
                        )
                    except ProfileError as exc:
                        err_msg = str(exc)
                        if "每小时" in err_msg:
                            # Put item back and wait until rolling 1-hour slot opens!
                            q.insert(0, iid)
                            job["next_dispatch_at"] = self._next_target_slot(c, [str(tgt)], now)
                            job["last_message"] = f"已达每小时上限（{hourly} 批/小时），等待额度恢复。"
                            changed = True
                            break
                        job["skipped_count"] = int(job.get("skipped_count", 0)) + 1
                        changed = True
                        continue
                    if dispatched:
                        job["sent_count"] = int(job.get("sent_count", 0)) + 1
                        job["last_dispatch_at"] = now
                        job["next_dispatch_at"] = now + interval
                        job["last_message"] = f"已入队 {job['sent_count']} / {job.get('queued_total', job['sent_count'])} 条（间隔 60 秒）。"
                        changed = True
                        did_any = True
                        break
                    job["skipped_count"] = int(job.get("skipped_count", 0)) + 1
                    changed = True
                job["queue"] = q
                if not q and job.get("active"):
                    job["active"] = False
                    job["last_message"] = f"补发完成：已入队 {job.get('sent_count', 0)} 条，跳过 {job.get('skipped_count', 0)} 条。"
                    changed = True
            if changed:
                c.execute(
                    "INSERT INTO state(namespace,key,value) VALUES('relay_catchup_v2',?,?) "
                    "ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value",
                    (self.key, json.dumps(jobs_map, ensure_ascii=False, sort_keys=True)),
                )
        return did_any

    def _next_catchup_wait(self, idle_poll: float) -> float:
        jobs_map = self.rt.db.get_state("relay_catchup_v2", self.key, {})
        if not isinstance(jobs_map, dict):
            return idle_poll
        now = self.rt.clock()
        waits = [
            max(0.2, float(j.get("next_dispatch_at") or 0.0) - now)
            for j in jobs_map.values()
            if isinstance(j, dict) and j.get("active")
        ]
        if not waits:
            return idle_poll
        return min(idle_poll, min(waits))
