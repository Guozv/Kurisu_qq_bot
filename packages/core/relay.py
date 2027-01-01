"""Owner-only control plane for group-to-group curated relay."""

import hashlib
import json
import re
import time
from contextlib import closing
from datetime import datetime

from . import relay_compression, relay_correction
from .profile_memory import ProfileError, number, packed, state, text
from .relay_art import accepts_art_item, is_art_album
from .relay_cache import RelayCache
from .relay_decisions import prefiltered_count, recent
from .relay_pool import totals
from .relay_delivery import active, anonymous, delivery_mode, enqueue, fingerprint, manual_modes, material
from .relay_preferences import RelayPreferences
from .relay_quota import RelayQuota
from .relay_v2 import (
    ALL_CATEGORIES,
    LIVE_SCORING_VERSION,
    ART,
    REVIEW_STATUSES,
    assessment_matches,
    display_category,
    is_portrait,
    review_status_for,
    CATEGORY_TREE,
    FEEDBACK_SIGNALS,
    INTAKE_MODELS,
    OUTBOUND_MODELS,
    REASONING_EFFORTS,
    normalize_v2_config,
)
from .relay_state import (
    BJ,
    KINDS,
    SCHEMA,
    allowed,
    blind_stats,
    bool_field,
    config,
    detach,
    directory,
    group_ids,
    ident,
    ids,
    invalidate,
    require,
    rule_config,
    save,
    scope,
    targets,
)
from .reply_blacklist import GroupReplyBlacklist


def _show_current_error(job):
    """Keep retry history in storage without promising a retry on a finished job."""
    from .relay_pipeline import INTAKE_ACTIVE_STATUSES, OUTBOUND_ACTIVE_STATUSES

    if (
        job["stage"] in ("intake", "outbound")
        and job["status"] not in (*INTAKE_ACTIVE_STATUSES, *OUTBOUND_ACTIVE_STATUSES)
        and job["last_error_code"] in (
            "busy", "offline", "connect_failed", "connect_timeout", "request_too_large",
            "bad_request", "invalid_fields", "invalid_json",
        )
    ):
        job["last_error_code"] = job["error"] = ""


def _snapshot(item, *, with_context=False):
    result = {key: item[key] for key in ("gid", "id", "kind", "at", "nodes")}
    if with_context:
        result["context_required"] = True
        if item.get("context"):
            result["context"] = item["context"]
    return result


def _selection(rows, result):
    category = result.get("category", "")
    needs_context = bool(result.get("context_required") or category == "上下文截图")
    items = [_snapshot(i, with_context=needs_context) for i in rows if i["id"] in result["ids"]]
    return {"ids": result["ids"], "category": display_category(category), "items": items,
            "context_required": needs_context, "review_status": review_status_for(result),
            "is_portrait": is_portrait(result)}


def _comparison(c, s, cache, trial):
    rows = material(c, s, cache, json.loads(trial["candidates"]))
    a, b = json.loads(trial["first"]), json.loads(trial["second"])
    if not trial["vote"]:
        for pick in (a, b):
            if pick.get("context_required") or pick.get("category") == "上下文截图":
                require(
                    any(r.get("context") and r["id"] in pick["ids"] for r in rows),
                    "关联讨论已失效，系统会自动补充样本。",
                    409,
                )
    return dict(
        id=trial["id"],
        items=[_snapshot(i) for i in rows],
        a=_selection(rows, a),
        b=_selection(rows, b),
        images_omitted=bool(a.get("images_omitted")),
    )


def _parse_backfill_markers(raw) -> dict[str, int]:
    """Normalize persisted `relay_backfill_v2` state (supports legacy list & versioned dict)."""
    if isinstance(raw, list):
        return {str(g): 1 for g in raw if g}
    if isinstance(raw, dict):
        out: dict[str, int] = {}
        for k, v in raw.items():
            if k and type(v) is int and v > 0:
                out[str(k)] = v
        return out
    return {}


def _bump_backfill_generations(c, key: str, gids) -> None:
    glist = [str(g) for g in gids if g]
    if not glist:
        return
    markers = _parse_backfill_markers(state(c, "relay_backfill_v2", key, {}))
    for gid in glist:
        markers[gid] = markers.get(gid, 0) + 1
    c.execute(
        "INSERT INTO state(namespace,key,value) VALUES('relay_backfill_v2',?,?) "
        "ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value",
        (key, packed(markers)),
    )


class RelayStore:
    def __init__(self, settings, db, *, clock=time.time):
        self.s, self.db, self.clock = settings, db, clock
        self.key = scope(settings)
        self.cache = RelayCache(settings, clock=clock)
        self.quota = RelayQuota(self.cache, clock=clock)
        self.prefs = RelayPreferences(self.cache, clock=clock, db=db, settings=settings)
        GroupReplyBlacklist(db, settings.bot_qq)
        db.execute_script(SCHEMA)

    def configured(self, gid):
        cfg = self.db.get_state("relay", self.key, {})
        return str(gid) in cfg.get("sources", {})

    def compression_policy(self):
        return relay_compression.options(self.db.get_state("relay", self.key, {}))

    def source(self, gid):
        with closing(self.db.connect()) as c:
            cfg = config(c, self.s)
            if active(c, self.s, cfg, gid):
                return cfg["sources"][str(gid)]

    def revoke(self, c, gid):
        cfg = config(c, self.s)
        if cfg["sources"] or cfg["rules"]:
            detach(c, self.s, cfg, str(gid), remove=True)
            save(c, self.s, cfg)

    def items(
        self,
        gid="",
        kind="",
        query="",
        offset=0,
        limit=40,
        sort="recent",
        category="",
        intake_model="",
        outbound_model="",
        intake_min=None,
        intake_max=None,
        outbound_min=None,
        outbound_max=None,
        manual_status="",
        divergence="",
        queue_status="",
        queue_statuses=None,
        context_only=False,
        excluded_only=False,
        failed_only=False,
        archived_only=False,
        delivery_status="",
        intake_origin="",
        review_status="",
    ):
        require(review_status in REVIEW_STATUSES, "审核状态无效。")
        require(
            sort in (
                "recent", "score_desc", "score_asc",
                "intake_desc", "outbound_desc", "manual_desc", "divergence_desc",
            )
        )
        require(kind in KINDS or not kind)
        require(0 <= offset <= 10000000 and 1 <= limit <= 80)
        cfg = self.db.get_state("relay", self.key, {})
        sources = cfg.get("sources", {})
        if gid:
            require(gid in sources, "未登记的来源。", 403)
        if not sources:
            return {"items": [], "total": 0}
        sent_ids = None
        if delivery_status in ("sent", "unsent"):
            with closing(self.db.connect()) as c:
                rows_sent = c.execute(
                    "SELECT d.ids FROM relay_deliveries d JOIN outbox o ON o.dedupe_key='relay:'||d.id "
                    "WHERE d.scope=? AND o.status='sent' AND coalesce(d.receipt,'')!=''",
                    (self.key,),
                ).fetchall()
                sent_ids = [iid for r in rows_sent for iid in json.loads(r[0] or "[]")]
        rows, total, reviewed = self.cache.review_items(
            [gid] if gid else sources,
            query=text(query, 80),
            kind=kind,
            offset=offset,
            limit=limit,
            sort=sort,
            category=text(category, 24),
            review_status=review_status,
            intake_model=intake_model if intake_model in ("qwen", "gpt", "manual") else "",
            intake_origin=intake_origin if intake_origin in ("manual", "live", "history", "repair") else "",
            outbound_model=outbound_model if outbound_model in ("qwen", "gpt", "local", "manual") else "",
            intake_min=intake_min if isinstance(intake_min, int) and 0 <= intake_min <= 100 else None,
            intake_max=intake_max if isinstance(intake_max, int) and 0 <= intake_max <= 100 else None,
            outbound_min=outbound_min if isinstance(outbound_min, int) and 0 <= outbound_min <= 100 else None,
            outbound_max=outbound_max if isinstance(outbound_max, int) and 0 <= outbound_max <= 100 else None,
            manual_status=manual_status if manual_status in ("scored", "unscored") else "",
            divergence=divergence if divergence in ("high", "qwen_high", "gpt_high") else "",
            queue_status=text(queue_status, 32),
            queue_statuses=queue_statuses,
            context_only=bool(context_only),
            excluded_only=bool(excluded_only),
            failed_only=bool(failed_only),
            archived_only=bool(archived_only),
            sent_ids=sent_ids,
            delivery_status=delivery_status if delivery_status in ("sent", "unsent") else "",
        )
        if not total:
            return {"items": [], "total": 0}
        if rows:
            with closing(self.db.connect()) as c:
                modes = manual_modes(c, self.s, self.cache, rows)
            for row in rows:
                row.pop("source_hashes", None)
                row["delivery_mode"] = modes[row["id"]]
                if row["delivery_mode"] == "images_only" and is_art_album(row):
                    row["art_album"] = True
                if row.get("queue"):
                    _show_current_error(row["queue"])
                    if row.get("archived") and row["queue"]["status"] == "category_mismatch":
                        row["queue"].update(status="archived", skip_reason="表情包已归档（仅用于模型测试）")
                    if row["queue"]["status"] == "missing_context":
                        row.update(review_status="pending", review_reason=row["queue"]["skip_reason"])
                    if row.get("review_reason") and row["queue"]["status"] == "category_mismatch":
                        row["queue"]["skip_reason"] = row["review_reason"]
            by_id = {row["id"]: row for row in rows}
            seen = set()
            marks = ",".join("?" for _ in rows)
            with closing(self.db.connect()) as c:
                for iid, target, status, receipt in c.execute(
                    f"""SELECT i.value,d.target,o.status,d.receipt FROM relay_deliveries d
                        JOIN outbox o ON o.dedupe_key='relay:'||d.id, json_each(d.ids) i
                        WHERE d.scope=? AND i.value IN ({marks})
                        ORDER BY d.at DESC,o.id DESC""", (self.key, *by_id),
                ):
                    if (iid,target) in seen:
                        continue
                    seen.add((iid,target))
                    if status == "sent" and not receipt:
                        status = "uncertain"
                    by_id[iid].setdefault("deliveries", []).append(dict(target=target, status=status))
        return dict(items=rows, total=total, reviewed=reviewed)

    def _catchup_candidates(self, c, cfg, rule, target: str, *, now: float, contexts=None):
        """Select eligible unsent library items meeting rule threshold for catch-up send."""
        from .relay_delivery import POSSIBLY_SENT, WEEK, _duplicate, _hashes, available
        from .relay_pipeline import _rule_local_filter
        from .relay_topics import eligible
        from .relay_v2 import (
            LEGACY_CATEGORY_MAP,
            STOPPED_CANDIDATE_STATUSES,
            context_fingerprint,
            outbound_threshold_for,
            primary_score_for,
        )

        v2 = normalize_v2_config(cfg.get("v2"))
        lane = rule.get("lane", "fun")
        sources = [g for g in rule.get("sources", []) if g in cfg.get("sources", {}) and cfg["sources"][g]["enabled"]]
        # Gather already sent/pending/uncertain item IDs & 7-day hashes for this target group.
        sent_ids: set[str] = set()
        recent_hashes: list[dict] = []
        for ids_json, hashes_json, at in c.execute(
            "SELECT d.ids, d.hashes, d.at FROM relay_deliveries d "
            "LEFT JOIN outbox o ON o.dedupe_key='relay:'||d.id "
            f"WHERE d.scope=? AND d.target=? AND {POSSIBLY_SENT}",
            (self.key, str(target)),
        ).fetchall():
            try:
                sent_ids.update(json.loads(ids_json or "[]"))
            except (TypeError, ValueError):
                pass
            if float(at or 0) > now - WEEK and hashes_json:
                try:
                    recent_hashes.append(json.loads(hashes_json))
                except (TypeError, ValueError):
                    pass
        skipped = {
            "already_sent": 0,
            "duplicate": 0,
            "below_threshold": 0,
            "category_mismatch": 0,
            "missing_context": 0,
            "excluded_or_stopped": 0,
            "local_filter": 0,
            "unscored": 0,
        }
        eligible_items: list[tuple[int, float, str]] = []
        if not sources:
            return eligible_items, skipped
        ph = ",".join("?" for _ in sources)
        with self.cache._db() as rc:
            rows = rc.execute(
                f"SELECT i.id, i.gid, i.at, i.excluded, i.archived, i.payload, a.expires, a.body AS related "
                f"FROM items i LEFT JOIN attachments a ON a.item_id=i.id "
                f"WHERE i.kind IN ('image','forward') AND i.archived=0 AND i.at>? AND i.gid IN ({ph}) "
                "AND NOT EXISTS (SELECT 1 FROM relay_reaction_corrections rx WHERE rx.owner=? AND rx.item_id=i.id) "
                f"AND coalesce({relay_correction.EXACT_DECISION},?)=?",
                (now - 72 * 3600, *sources, self.cache.owner, self.cache.owner, lane, lane),
            ).fetchall()
            cand_stops = {
                r[0] for r in rc.execute(
                    "SELECT item_id FROM relay_candidates WHERE owner=? AND rule_id=? AND status IN ('cancelled','excluded','revoked')",
                    (self.cache.owner, rule["id"]),
                ).fetchall()
            }
            job_stops = {
                r[0] for r in rc.execute(
                    "SELECT item_id FROM relay_evaluation_jobs WHERE owner=? "
                    "AND ((stage='intake' AND rule_id='') OR (stage IN ('context','outbound','delivery') AND rule_id=?)) "
                    "AND status IN ('cancelled','excluded','revoked')",
                    (self.cache.owner, rule["id"]),
                ).fetchall()
            }
            # Preload latest assessments & V1 reviews per item.
            out_map = {}
            for r in rc.execute(
                "SELECT item_id, category, score, recommend, status, context_required, context_fp, "
                "review_status, is_portrait, is_reaction, prompt_version FROM relay_assessments "
                "WHERE owner=? AND stage='outbound' AND rule_id=? AND status='completed' "
                "AND origin NOT IN ('manual','repair') "
                "ORDER BY created_at ASC, rowid ASC",
                (self.cache.owner, rule["id"]),
            ).fetchall():
                out_map[r["item_id"]] = dict(r)
            in_map = {}
            for r in rc.execute(
                "SELECT item_id, stage, category, share_score, humor_score, art_score, score, context_required, "
                "status, review_status, is_portrait, is_reaction FROM relay_assessments "
                "WHERE owner=? AND stage IN ('intake','legacy') AND status IN ('completed','legacy') "
                "AND rule_id NOT LIKE 'manual:%' AND origin NOT IN ('manual','repair') "
                "ORDER BY (stage='legacy') DESC, created_at ASC, rowid ASC",
                (self.cache.owner,),
            ).fetchall():
                in_map[r["item_id"]] = dict(r)
            v1_map = {}
            for r in rc.execute(
                "SELECT item_id, body FROM reviews WHERE owner=?", (self.cache.owner,)
            ).fetchall():
                try:
                    body = json.loads(r["body"] or "{}")
                    if body.get("status") == "scored":
                        v1_map[r["item_id"]] = body
                except (TypeError, ValueError):
                    pass

        for r in rows:
            iid = r["id"]
            if r["excluded"] or r["archived"] or iid in cand_stops or iid in job_stops:
                skipped["excluded_or_stopped"] += 1
                continue
            item = dict(json.loads(r["payload"]), excluded=bool(r["excluded"]), archived=bool(r["archived"]), reply="")
            if r["expires"] is not None:
                item["context_required"] = True
                if r["related"] and r["expires"] > now:
                    item["context"] = json.loads(r["related"])
            if not eligible(item):
                skipped["local_filter"] += 1
                continue
            if iid in sent_ids:
                skipped["already_sent"] += 1
                continue
            if item.get("context_required") and (not item.get("context") or not rule.get("context_enabled", True)):
                skipped["missing_context"] += 1
                continue
            if _rule_local_filter(item, rule, check_hours=False):
                skipped["local_filter"] += 1
                continue
            oa = out_map.get(iid)
            ia = in_map.get(iid)
            v1 = v1_map.get(iid)
            ctx = context_fingerprint(item.get("context"))
            if review_status_for(v1) or (oa and oa["category"] in ALL_CATEGORIES and (not ia or ia["stage"] != "intake")):
                skipped["category_mismatch"] += 1
                continue
            if oa:
                if (oa.get("context_required") and not ctx) or (oa.get("context_fp") or "") != ctx:
                    skipped["missing_context"] += 1
                    continue
                if oa.get("recommend") == 0:
                    skipped["below_threshold"] += 1
                    continue
                cat = str(oa.get("category") or "")
                score = oa.get("score")
            elif ia:
                cat = str(ia.get("category") or "")
                score = primary_score_for(ia, lane)
            elif v1:
                raw_cat = str(v1.get("category") or "")
                cat = LEGACY_CATEGORY_MAP.get(raw_cat, raw_cat)
                score = v1.get("score")
            else:
                skipped["unscored"] += 1
                continue
            sources_to_check = [x for x in (ia, oa) if x] or [dict(v1, category=cat)]
            if not all(assessment_matches(x, rule, context_required=bool(item.get("context_required")))
                       for x in sources_to_check):
                skipped["category_mismatch"] += 1
                continue
            threshold = outbound_threshold_for(cat, lane, v2, rule)
            if type(score) is not int or score < threshold:
                skipped["below_threshold"] += 1
                continue
            if not available(c, self.s, item["gid"], item["uid"]):
                skipped["excluded_or_stopped"] += 1
                continue
            if any(_duplicate(_hashes([item]), rh) for rh in recent_hashes):
                skipped["duplicate"] += 1
                continue
            # Also reject if another candidate row stopped on STOPPED_CANDIDATE_STATUSES.
            _ = STOPPED_CANDIDATE_STATUSES
            if contexts is not None and ctx:
                contexts[iid] = ctx
            eligible_items.append((int(score), float(item["at"]), iid))
        eligible_items.sort(key=lambda t: (-t[0], t[1]))
        return eligible_items, skipped

    def catchup_preview(self, rule_id: str, target: str = ""):
        now = self.clock()
        with closing(self.db.connect()) as c:
            cfg = config(c, self.s)
            rule = cfg["rules"].get(text(rule_id, 64))
            require(rule, "规则不存在。", 404)
            chosen_target = str(number(target)) if target else (str(rule["targets"][0]) if rule.get("targets") else "")
            require(chosen_target in rule.get("targets", []) and chosen_target in targets(c, self.s), "目标群无效或未授权。", 403)
            items_, skipped = self._catchup_candidates(c, cfg, rule, chosen_target, now=now)
        count = len(items_)
        hourly = int(rule.get("hourly", 6) or 6)
        # Estimate duration considering both 60s spacing and hourly cap.
        if count == 0:
            est_min = 0
        else:
            full_hours = (count - 1) // max(1, hourly)
            rem = (count - 1) % max(1, hourly)
            est_min = full_hours * 60 + rem
        return {
            "rule_id": rule["id"],
            "rule_name": rule["name"],
            "rule_rev": int(rule.get("rev", 0)),
            "lane": rule.get("lane", "fun"),
            "threshold": int(rule.get("threshold", 75)),
            "target": chosen_target,
            "hourly": hourly,
            "interval_seconds": 60,
            "count": count,
            "skipped": skipped,
            "estimated_minutes": est_min,
            "sample_ids": [iid for _, _, iid in items_[:10]],
        }

    def review_queue(self, offset=0, limit=20):
        """P1-1: Exact `item x rule` pending review queue with rule name, rev & target snapshot."""
        require(0 <= offset <= 10000000 and 1 <= limit <= 80)
        with closing(self.db.connect()) as c:
            cfg = config(c, self.s)
            names = directory(c, self.s)
        sources = cfg.get("sources", {})
        if not sources:
            return {"items": [], "total": 0}
        from .relay_v2 import QUOTA_WAIT_STATUSES
        statuses = ("waiting_manual", "review_pending", "review_only", "missing_context", *QUOTA_WAIT_STATUSES, "waiting_vision", "partial_sent", "delivery_failed")
        rows, total = self.cache.review_candidates(list(sources), statuses=statuses, offset=offset, limit=limit)
        rules = cfg.get("rules", {})
        self.cache.annotate_corrections([row["item"] for row in rows])
        enriched = []
        for row in rows:
            rule = rules.get(row["rule_id"], {})
            row["item"]["delivery_mode"] = delivery_mode(row["item"], ART if rule.get("lane") == "art" else "")
            if row["status"] == "missing_context":
                row.update(review_status="pending", review_reason=row["skip_reason"])
                row["item"].update(review_status="pending", review_reason=row["skip_reason"])
            tlist = [str(t) for t in rule.get("targets", [])]
            enriched.append(
                {
                    **row,
                    "rule_name": rule.get("name", "已移除规则"),
                    "rule_rev": int(rule.get("rev", 0) or 0),
                    "rule_enabled": bool(rule.get("enabled")),
                    "targets": tlist,
                    "target_names": {t: names.get(t, f"群 {t}") for t in tlist},
                }
            )
        return {"items": enriched, "total": total}

    def image(self, gid, key):
        require(self.configured(gid), "来源已移除。", 403)
        image = self.cache.image(gid, key)
        require(image, "图片已过期。", 404)
        return image

    def _blind(self, c, cfg, now):
        trial_rows = c.execute("SELECT * FROM relay_trials WHERE scope=? ORDER BY at", (self.key,)).fetchall()
        result = blind_stats(c, self.s, now)
        blind = dict(running=False, report="", model="")
        blind.update(cfg["blind"])
        blind.update(
            total=20,
            ready=len(trial_rows),
            voted=sum(bool(r["vote"]) for r in trial_rows),
            current=None,
            results=result,
        )
        if result:
            result["examples"] = []
        for row in trial_rows:
            if row["gid"] not in cfg["sources"]:
                continue
            if not row["vote"] and not blind["current"]:
                try:
                    blind["current"] = _comparison(c, self.s, self.cache, row)
                except ProfileError:
                    continue
            elif result and len(result["examples"]) < 5:
                try:
                    view = _comparison(c, self.s, self.cache, row)
                except ProfileError:
                    continue
                first = json.loads(row["first"])["model"]
                if view["a"] != view["b"] or row["vote"] == "neither":
                    winner = {"a": first, "b": json.loads(row["second"])["model"]}.get(
                        row["vote"], row["vote"]
                    )
                    example = dict(id=row["id"], vote=winner)
                    example[first] = view["a"]
                    example[json.loads(row["second"])["model"]] = view["b"]
                    result["examples"].append(example)
        if blind["running"] and blind["ready"] < 20:
            counts, retry = totals(c, self.s, self.cache, cfg, now)
            blind["pool"] = counts
            if blind.get("retry_at", 0) <= now:
                blind["retry_at"] = 0
                if not counts["available"]:
                    if counts["settling"]:
                        blind["report"] = "正在等待新素材满 30 秒。"
                    elif counts["waiting"]:
                        blind.update(report="其余候选在等待重试，新素材会优先处理。", retry_at=retry)
                    elif counts["history"]:
                        blind["report"] = "新消息已筛完，可以从暂存库取样或等待新消息。"
                    elif cfg["probe"].get("available") and not cfg["probe"].get("vision"):
                        blind["report"] = "Qwen 暂时只支持文字，正在等待可比较的合并转发。"
                    else:
                        blind["report"] = "暂无新的合格素材，收到新素材后会自动继续。"
        elif blind["ready"] == 20 and not result:
            blind.update(report="已生成全部 20 组，请完成剩余投票。", retry_at=0)
        return blind

    def queue_view(self, gid="", status="", tier="", limit=60):
        """Server-side filtered queue view with live worker state, throughput metrics & alerts."""
        require(0 <= limit <= 200)
        if str(tier) not in ("", "0", "1", "2", "3"):
            raise ProfileError("优先级筛选无效。")
        from .relay_pipeline import (
            INTAKE_ACTIVE_STATUSES,
            OUTBOUND_ACTIVE_STATUSES,
            compute_queue_alerts,
        )
        with closing(self.db.connect()) as c:
            cfg = config(c, self.s)
        v2 = normalize_v2_config(cfg.get("v2"))
        quota = self.quota.summary(v2)
        summary = self.cache.queue_summary(status=text(status, 32), gid=text(gid, 32), tier=str(tier), limit=limit)
        by_source = self.cache.queue_by_source(list(cfg.get("sources", {}).keys()))
        # Prefer live runtime telemetry published by the bot worker process.
        published = self.db.get_state("relay_runtime_v2", self.key, {}) or {}
        tiers = self.cache.count_runnable_by_tier("intake", INTAKE_ACTIVE_STATUSES)
        out_waiting = self.cache.count_runnable_by_tier("outbound", OUTBOUND_ACTIVE_STATUSES)["total"]
        pub_workers = published.get("workers") if isinstance(published, dict) else None
        pub_iw = (pub_workers or {}).get("intake") or {}
        pub_ow = (pub_workers or {}).get("outbound") or {}
        intake_paused = bool(v2.get("paused") or v2.get("intake_paused"))
        outbound_paused = bool(v2.get("paused") or v2.get("outbound_paused"))
        now = self.clock()
        qwen = self.db.get_state("relay_qwen_backoff_v22", self.key, None)
        if not isinstance(qwen, dict):
            qwen = {"since": pub_iw.get("offline_since") or 0, "until": pub_iw.get("offline_until") or 0}
        offline_until = float(qwen.get("until") or 0)
        for job in summary["items"]:
            at = float(job.get("item_at") or 0)
            job["expires_at"] = at + 72 * 3600
            _show_current_error(job)
            if job["status"] == "missing_context":
                job.update(review_status="pending", review_reason=job["skip_reason"])
            job["retry_scheduled"] = bool(
                job["qwen_retry"] and job["status"] in (*INTAKE_ACTIVE_STATUSES, *OUTBOUND_ACTIVE_STATUSES)
            )
            if job["model"] == "qwen" and job["status"] in (*INTAKE_ACTIVE_STATUSES, *OUTBOUND_ACTIVE_STATUSES):
                job["next_attempt_at"] = max(job["next_attempt_at"], offline_until)
            deadlines = [
                at + int(rule.get("max_auto_age_hours") or v2["max_auto_age_hours"]) * 3600
                for rule in cfg["rules"].values()
                if rule["enabled"] and job["gid"] in rule["sources"]
                and (not job["rule_id"] or job["rule_id"] == rule["id"])
                and (not job["rule_rev"] or job["rule_rev"] == rule["rev"])
                and at >= max(rule["since"], v2.get("enabled_at", 0))
            ]
            approved = job["stage"] == "delivery" and job["status"] in {"pending_delivery", "waiting_delivery_quota", "in_outbox", "sent"}
            if job["status"] == "review_only" or (job["scoring_version"] < LIVE_SCORING_VERSION and not approved):
                job["review_only"] = True
            if not job["historical"] and not job["review_only"] and deadlines:
                job["auto_deadline"] = max(deadlines)
                job["near_deadline"] = 0 < max(deadlines) - now <= 3600
            job["review_only"] = bool(job["review_only"] or job.get("auto_deadline", 0) <= now)
        metrics = self.cache.throughput_metrics(
            window_seconds=600,
            current_batch_size=int(pub_iw.get("current_batch_items") or 0),
        )
        workers = {
            "intake": {
                "model": v2.get("intake_model", "qwen"),
                "state": "paused" if intake_paused else (
                    pub_iw.get("state") if pub_iw.get("state") in ("working", "offline", "waiting_quota")
                    else "idle"
                ),
                "current_batch_items": int(pub_iw.get("current_batch_items") or 0),
                "current_batch_images": int(pub_iw.get("current_batch_images") or 0),
                "elapsed_seconds": float(pub_iw.get("elapsed_seconds") or 0.0),
                "live_waiting": tiers[0] + tiers[1],
                "retry_waiting": sum(r["retry_waiting"] for r in by_source),
                "history_waiting": tiers[3],
                "rate_per_min": metrics["intake_per_min"],
                "eta_seconds": metrics["eta_seconds"],
                "offline_since": float(qwen.get("since") or 0.0),
                "offline_until": offline_until,
                "last_progress_at": float(pub_iw.get("last_progress_at") or 0.0),
                "last_error": str(pub_iw.get("last_error") or ""),
                "paused": intake_paused,
            },
            "outbound": {
                "model": v2.get("default_outbound_model", "gpt"),
                "state": "paused" if outbound_paused else (
                    "waiting_quota" if (quota.get("gpt") or {}).get("recover_at") and v2.get("default_outbound_model") == "gpt"
                    else (pub_ow.get("state") if pub_ow.get("state") in ("working", "offline", "waiting_quota") else "idle")
                ),
                "waiting": out_waiting,
                "hourly_used": (quota.get("gpt") or {}).get("hourly_requests", 0),
                "hourly_limit": (quota.get("gpt") or {}).get("hourly_limit", v2.get("gpt_hourly_limit", 6)),
                "daily_used": (quota.get("gpt") or {}).get("requests", 0),
                "daily_limit": (quota.get("gpt") or {}).get("daily_limit", v2.get("gpt_daily_limit", 30)),
                "avg_seconds": round(float((quota.get("gpt") or {}).get("avg_ms", 0.0)) / 1000.0, 1),
                "recover_at": (quota.get("gpt") or {}).get("recover_at", 0.0),
                "last_error": str(pub_ow.get("last_error") or ""),
                "paused": outbound_paused,
            },
            "history_paused": bool(v2.get("history_paused")),
        }
        alerts = compute_queue_alerts(workers, metrics, quota, now)
        return {
            **summary,
            "qwen": qwen,
            "by_source": by_source,
            "workers": workers,
            "metrics": metrics,
            "alerts": alerts,
        }

    def view(self):
        now = self.clock()
        today = datetime.fromtimestamp(now, BJ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        with closing(self.db.connect()) as c:
            c.execute("BEGIN")
            cfg = config(c, self.s)
            names, permitted = directory(c, self.s), allowed(c, self.s)
            groups = [
                dict(id=g, name=names.get(g, "群 " + g), joined=g in names, allowed=g in permitted)
                for g in sorted(names.keys() | permitted | cfg["sources"].keys())
            ]
            stats = self.cache.stats()
            scored, skipped = c.execute(
                "SELECT count(*) FILTER (WHERE status IN ('picked','skipped','queued')), "
                "count(*) FILTER (WHERE status='skipped') FROM relay_decisions WHERE scope=? AND rule!='' AND at>=?",
                (self.key, today),
            ).fetchone()
            sent = c.execute(
                "SELECT count(*) FROM relay_deliveries WHERE scope=? AND attempted>=? "
                "AND coalesce(receipt,'')!=''",
                (self.key, today),
            ).fetchone()[0]
            filtered = prefiltered_count(c, self.key, today)
            stats.update(today_scored=scored, today_sent=sent, today_skipped=skipped, prefiltered=filtered)
            deliveries = [
                dict(r)
                for r in c.execute(
                    "SELECT d.id,d.gid,d.target,d.at,json_array_length(d.ids) AS count,"
                    "CASE WHEN o.status='sent' AND coalesce(d.receipt,'')='' THEN 'uncertain' ELSE o.status END AS status,"
                    "CASE WHEN o.status='sent' THEN '' ELSE o.last_error END AS error "
                    "FROM relay_deliveries d JOIN outbox o ON o.dedupe_key='relay:'||d.id "
                    "WHERE d.scope=? ORDER BY d.at DESC LIMIT 100",
                    (self.key,),
                )
            ]
            jobs = [
                dict(r)
                for r in c.execute(
                    "SELECT action,status,message,at FROM relay_requests WHERE scope=? AND action IN "
                    "('probe','backfill','trial') ORDER BY at DESC LIMIT 12",
                    (self.key,),
                )
            ]
            picks = []
            for row in c.execute(
                "SELECT * FROM relay_decisions WHERE scope=? AND pick!='' ORDER BY at DESC LIMIT 40",
                (self.key,),
            ):
                if row["gid"] not in cfg["sources"]:
                    continue
                pick = json.loads(row["pick"])
                try:
                    rows = material(c, self.s, self.cache, pick["ids"])
                except ProfileError:
                    continue
                rule = cfg["rules"].get(row["rule"], {})
                pick.setdefault("lane", rule.get("lane", "fun"))
                pick["rule_id"] = row["rule"]
                pick.update(context_required=bool(pick.get("context_required") or pick.get("category") == "上下文截图"),
                            is_portrait=is_portrait(pick), review_status=review_status_for(pick),
                            category=display_category(pick.get("category", "")))
                for item in rows:
                    item["delivery_mode"] = delivery_mode(item, pick["category"])
                    if item["delivery_mode"] == "images_only" and is_art_album(item):
                        item["art_album"] = True
                picks.append(
                    dict(
                        **pick,
                        id=row["id"],
                        items=rows,
                        at=row["at"],
                        rule=rule.get("name", "已移除规则"),
                        status=row["status"],
                    )
                )
            self.cache.annotate_corrections([item for pick in picks for item in pick["items"]])
            # Console reads must never reconcile the delivery queue. The worker
            # already does this in DeliveryStage independently of the admin UI.
            from packages.platform.read_view import read_view
            if not read_view.get():
                from .relay_pipeline import sync_delivery_statuses
                sync_delivery_statuses(self.db, self.cache, self.key)
            v2 = normalize_v2_config(cfg.get("v2"))
            quota = self.quota.summary(v2)
            funnel = self.cache.funnel_stats(since=today)
            queue = self.queue_view(limit=40)
            prefs = self.prefs.summary()
            compare = self.cache.compare_stats()
            catchup = self.db.get_state("relay_catchup_v2", self.key, {}) or {}
            if isinstance(catchup, dict):
                for entry in catchup.values():
                    if isinstance(entry, dict) and entry.get("batch_id"):
                        entry["cancellable"] = bool(c.execute(
                            """SELECT 1 FROM relay_delivery_policy p JOIN outbox o ON o.dedupe_key='relay:'||p.id
                               WHERE p.scope=? AND p.batch_id=? AND p.cancelled=0 AND o.status IN ('pending','sending')
                               LIMIT 1""", (self.key, entry["batch_id"])
                        ).fetchone())
            return dict(
                groups=groups,
                sources=list(cfg["sources"].values()),
                compression=dict(relay_compression.options(cfg).state(), rev=cfg.get("compression_rev", 0)),
                rules=list(cfg["rules"].values()),
                jobs=jobs,
                picks=picks,
                decisions=recent(c, self.key, cfg),
                deliveries=deliveries,
                stats=stats,
                blind=self._blind(c, cfg, now),
                probe=cfg["probe"] or dict(available=False, vision=False, detail="尚未验证 Qwen 能力。"),
                v2=v2,
                categories={k: list(v) for k, v in CATEGORY_TREE.items()},
                quota=quota,
                funnel=funnel,
                queue=queue,
                preferences=prefs,
                compare=compare,
                catchup=catchup if isinstance(catchup, dict) else {},
            )

    def _retry_queue_job(self, c, cfg, jid, target, now):
        """Only queue failed targets. Validate the job and candidate before mutating either."""
        with self.cache._db(write=True) as rc:
            row = rc.execute(
                "SELECT * FROM relay_evaluation_jobs WHERE owner=? AND id=?", (self.cache.owner, jid)
            ).fetchone()
            require(row, "任务不存在。", 404)
            require(not row["paused"] and (not row["lease_owner"] or row["lease_until"] <= now),
                    "任务已暂停或正在处理。", 409)
            stage, iid, rid = row["stage"], row["item_id"], row["rule_id"]
            require(stage in ("intake", "outbound", "context", "delivery"), "当前任务不可重试。", 409)
            if stage == "delivery":
                require(rid and not rid.startswith("manual:"), "投递缺少有效规则。", 409)
            item = rc.execute("SELECT * FROM items WHERE id=?", (iid,)).fetchone()
            require(item and not item["excluded"] and item["at"] > now - 72 * 3600,
                    "素材已失效或已排除。", 409)
            if rid and not rid.startswith("manual:"):
                rule = cfg["rules"].get(rid)
                require(rule and rule["enabled"] and row["gid"] in rule["sources"]
                        and (not row["rule_rev"] or row["rule_rev"] == rule["rev"]),
                        "规则已变化，无法重试。", 409)
            if stage == "delivery":
                cand = rc.execute(
                    "SELECT * FROM relay_candidates WHERE owner=? AND item_id=? AND rule_id=?",
                    (self.cache.owner, iid, rid),
                ).fetchone()
                if not cand:
                    # Legacy standalone jobs have no dispatch authority.
                    require(row["status"] == "model_unavailable", "未找到待重试候选。", 409)
                else:
                    require(row["status"] in ("delivery_failed","partial_sent")
                            and cand["status"] in ("delivery_failed","partial_sent"),
                            "只允许重试已明确失败的目标群。", 409)
                    ts = json.loads(cand["target_statuses"] or "{}")
                    failed = [t for t, status in ts.items() if status == "delivery_failed"]
                    require(failed and (not target or target in failed), "该目标群没有明确失败的投递。", 409)
                    for tgt in ([target] if target else failed):
                        require(tgt in rule["targets"] and tgt in targets(c, self.s), "目标群未授权。", 409)
                        attempts = c.execute(
                            """SELECT d.rule, d.receipt, d.attempted, o.status, o.last_error
                               FROM relay_deliveries d LEFT JOIN outbox o ON o.dedupe_key='relay:'||d.id,
                                    json_each(d.ids) i
                               WHERE d.scope=? AND d.target=? AND i.value=? ORDER BY d.at DESC, o.id DESC""",
                            (self.key, tgt, iid),
                        ).fetchall()
                        require(attempts and attempts[0]["rule"] == rid and attempts[0]["status"] in ("failed","expired")
                                and all(a["status"] in ("failed","expired","cancelled") and not a["receipt"]
                                        and (not a["attempted"] or a["last_error"] == "onebot_rejected")
                                        for a in attempts),
                                "原投递仍在处理、已发送或结果不确定，禁止重试。", 409)
                        ts[tgt] = "pending_delivery"
                    rc.execute(
                        """UPDATE relay_candidates SET status='pending_delivery', target_statuses=?,
                           delivery_attempt=delivery_attempt+1, retry_after_at=?, next_attempt_at=0,
                           candidate_version=candidate_version+1, skip_reason='人工触发投递重试', updated_at=?
                           WHERE owner=? AND item_id=? AND rule_id=?""",
                        (packed(ts), now, now, self.cache.owner, iid, rid),
                    )
            else:
                require(row["status"] in ("model_unavailable","missing_context","waiting_vision",
                                          "waiting_quota","waiting_intake_quota","waiting_outbound_quota")
                        or (row["status"] == "pending_" + stage and row["last_error_code"]),
                        "仅可重试失败或等待模型的任务。", 409)
            rc.execute(
                """UPDATE relay_evaluation_jobs SET status=?, next_attempt_at=?,
                   attempts=CASE WHEN model='qwen' THEN attempts ELSE 0 END,
                   priority_tier=0, manual_boost=1, lease_owner='', lease_until=0,
                   cancel_generation=cancel_generation+1, skip_reason='', updated_at=?
                   WHERE owner=? AND id=?""",
                ("pending_" + stage, now, now, self.cache.owner, jid),
            )

    def action(self, action, data):
        require(self.s.bot_qq and self.s.owner_qq, "主人或机器人账号未配置。", 403)
        op = data.get("operation_id")
        require(isinstance(op, str) and re.fullmatch("[A-Za-z0-9_-]{8,90}", op))
        digest = hashlib.sha256(packed([action, data]).encode()).hexdigest()
        now = self.clock()
        clear = None
        with self.db.transaction() as c:
            session = state(c, "personal_delivery", "active", {})
            if session:
                require(
                    session.get("bot") == self.s.bot_qq and session.get("owner") == self.s.owner_qq,
                    "机器人或主人已变更。",
                    403,
                )
            prior = c.execute(
                "SELECT digest,message FROM relay_requests WHERE scope=? AND op=?", (self.key, op)
            ).fetchone()
            if prior:
                require(prior["digest"] == digest, "操作编号不匹配。", 409)
                if action == "correct_reaction":
                    return {"message": prior["message"], "correction": data["decision"]}
                return {"message": prior["message"]}
            cfg = config(c, self.s)
            if action in ("source", "source_text", "compression", "clear", "rule", "remove", "select_model", "send", "delete", "v2_settings", "rescore", "catchup_start", "correct_reaction"):
                require(data.get("confirmed") is True, "请确认本次操作。", 409)
            status, params = "done", {}
            msg = "已保存。"
            extra = {}
            if action in ("source", "source_text", "clear", "backfill"):
                gid = str(number(data.get("gid")))
                src = cfg["sources"].get(gid)
                if action == "backfill":
                    count = data.get("count")
                    require(type(count) is int and count in (50, 100, 200, 500))
                    require(active(c, self.s, cfg, gid), "请启用采集。", 409)
                    params = dict(gid=gid, count=count, rev=src["rev"])
                    status, msg = "queued", "历史补拉已排队，仅进入素材库。"
                else:
                    require(
                        number(data.get("rev"), zero=True) == (src or {}).get("rev", 0),
                        "来源配置已变化，请刷新。",
                        409,
                    )
                    if action == "source_text":
                        require(src, "来源未登记。")
                        require(type(data.get("text_rev")) is int and data["text_rev"] == src["text_rev"],
                                "来源文字设置已变化，请刷新。", 409)
                        redact = bool_field(data, "redact_text")
                        # This is a model input policy only. Keep the source grant,
                        # delivery references, scoring cache and rule revisions intact.
                        if src["redact_text"] != redact:
                            src.update(redact_text=redact, text_rev=src["text_rev"] + 1)
                            if not redact:
                                src["plain_since"] = now
                        msg = "已启用 Qwen 文字脱敏。" if redact else "已切换为 Qwen 原文模式。"
                    elif action == "clear":
                        require(src, "来源未登记。")
                        detach(c, self.s, cfg, gid, remove=True)
                        clear = gid
                        msg = "已关闭来源、取消相关队列并清除暂存素材。"
                    else:
                        enabled = bool_field(data, "enabled")
                        if enabled:
                            require(gid in directory(c, self.s, fresh=now), "机器人未加入该群。", 403)
                        else:
                            require(src)
                        models, images = bool_field(data, "models"), bool_field(data, "images")
                        require(not images or models, "允许图像筛选前请先确认模型授权。")
                        redact = (src or {}).get("redact_text", False)
                        if "redact_text" in data:
                            redact = bool_field(data, "redact_text")
                            require(not src or src["redact_text"] == redact, "请单独调整 Qwen 文字脱敏。", 409)
                        detach(c, self.s, cfg, gid)
                        cfg["sources"][gid] = dict(
                            redact_text=redact,
                            text_rev=(src or {}).get("text_rev", 0),
                            plain_since=(src or {}).get("plain_since", 0),
                            gid=gid,
                            enabled=enabled,
                            models=models,
                            images=images,
                            rev=cfg["revision"],
                            report="",
                            since=now,
                        )
                        if not enabled or not models:
                            self.cache.cancel_source_jobs(gid, images_only=False)
                        elif not images:
                            self.cache.cancel_source_jobs(gid, images_only=True)
                        msg = ("来源已启用。" if enabled else "来源已暂停。") + "相关自动规则需手动启用。"
            elif action in ("probe", "trial"):
                if action == "trial":
                    r = cfg["rules"].get(text(data.get("id"), 64))
                    require(r and r["rev"] == data.get("rev"), "规则已变更。", 409)
                    params = dict(id=r["id"], rev=r["rev"])
                status, msg = "queued", "任务已排队，请稍后查看结果。"
            elif action == "rule" or action == "remove":
                local_changed = False
                if action == "rule":
                    old_rule = cfg["rules"].get(text((data.get("rule") or {}).get("id", ""), 64))
                    r = rule_config(data.get("rule"), cfg, targets(c, self.s), now)
                    cfg["rules"][r["id"]] = r
                    if old_rule:
                        local_changed = any(
                            old_rule.get(k) != r.get(k)
                            for k in ("threshold", "intake_threshold", "hourly", "targets", "start", "end", "delay")
                        )
                else:
                    r = cfg["rules"].get(text(data.get("id"), 64))
                    require(r and r["rev"] == data.get("rev"), "规则已变更。", 409)
                    cfg["rules"].pop(r["id"])
                    msg = "已删除规则。"
                invalidate(c, self.s, rule_id=r["id"])
                if local_changed:
                    extra["local_re_evaluated"] = True
            elif action == "compression":
                revision = cfg.get("compression_rev", 0)
                require(type(data.get("rev")) is int and data["rev"] == revision, "压缩设置已变化，请刷新后重试。", 409)
                values = data.get("settings")
                require(isinstance(values, dict) and set(values) == {"enabled", "target_kib", "max_edge"},
                        "请提供完整的图片压缩设置。")
                try:
                    policy = relay_compression.Options(**values)
                except (TypeError, ValueError):
                    raise ProfileError("目标应为 256 到 8192 KiB，最长边填 0 或 320 到 8192 像素。") from None
                cfg.update(compression=policy.state(), compression_rev=revision+1)
                msg = "图片压缩设置已保存，只影响后续采集。"
            elif action == "v2_settings":
                cur_v2 = normalize_v2_config(cfg.get("v2"))
                patch = data.get("settings")
                require(isinstance(patch, dict), "设置格式无效。")
                if "enabled" in patch:
                    require(type(patch["enabled"]) is bool)
                    cur_v2["enabled"] = patch["enabled"]
                if "intake_model" in patch:
                    require(patch["intake_model"] in INTAKE_MODELS, "入库模型选项无效。")
                    cur_v2["intake_model"] = patch["intake_model"]
                if "default_outbound_model" in patch:
                    require(patch["default_outbound_model"] in OUTBOUND_MODELS, "默认出库模型选项无效。")
                    cur_v2["default_outbound_model"] = patch["default_outbound_model"]
                if "gpt_reasoning_effort" in patch:
                    require(patch["gpt_reasoning_effort"] in REASONING_EFFORTS, "推理强度无效。")
                    cur_v2["gpt_reasoning_effort"] = patch["gpt_reasoning_effort"]
                if "source_intake_models" in patch:
                    src_ov = patch["source_intake_models"]
                    require(isinstance(src_ov, dict))
                    cleaned = {}
                    for k, v in src_ov.items():
                        if v in ("", None):
                            continue
                        require(str(k) in cfg["sources"] and v in INTAKE_MODELS, "来源群覆盖配置无效。")
                        cleaned[str(k)] = v
                    cur_v2["source_intake_models"] = cleaned
                for key, low, high in (
                    ("intake_batch_size", 1, 4),
                    ("intake_preview_limit", 1, 5),
                    ("intake_coalesce_seconds", 0, 10),
                    ("qwen_timeout", 15, 180),
                    ("qwen_max_output_tokens", 256, 4096),
                    ("idle_poll_seconds", 5, 60),
                    ("outbound_batch_size", 1, 4),
                    ("outbound_preview_limit", 1, 5),
                    ("gpt_timeout", 15, 180),
                    ("gpt_daily_limit", 0, 1000),
                    ("gpt_hourly_limit", 0, 100),
                    ("max_auto_age_hours", 1, 72),
                    ("max_retries", 0, 6),
                ):
                    if key in patch:
                        val = patch[key]
                        require(type(val) is int and low <= val <= high, f"{key} 超出允许范围。")
                        cur_v2[key] = val
                for bkey in (
                    "use_preferences", "auto_fallback",
                    "paused", "intake_paused", "outbound_paused", "history_paused",
                ):
                    if bkey in patch:
                        require(type(patch[bkey]) is bool)
                        cur_v2[bkey] = patch[bkey]
                for map_key in ("intake_thresholds", "outbound_thresholds"):
                    if isinstance(patch.get(map_key), dict):
                        for k, v in patch[map_key].items():
                            if k in cur_v2[map_key]:
                                require(type(v) is int and 0 <= v <= 100, "门槛应为 0 至 100 的整数。")
                                cur_v2[map_key][k] = v
                old_v2 = normalize_v2_config(cfg.get("v2"))
                # P1-1: Refresh cutover boundary on EVERY False -> True transition!
                if cur_v2["enabled"] and not old_v2.get("enabled"):
                    cur_v2["enabled_at"] = now
                elif old_v2.get("enabled_at"):
                    cur_v2["enabled_at"] = old_v2["enabled_at"]
                bump_intake = any(
                    old_v2.get(k) != cur_v2.get(k)
                    for k in ("intake_model", "source_intake_models", "intake_preview_limit", "prompt_version")
                )
                bump_outbound = any(
                    old_v2.get(k) != cur_v2.get(k)
                    for k in (
                        "default_outbound_model", "outbound_preview_limit",
                        "gpt_reasoning_effort", "independent_review", "use_preferences",
                        "auto_fallback", "prompt_version",
                    )
                )
                if bump_intake:
                    cur_v2["intake_config_version"] = int(old_v2.get("intake_config_version", 1)) + 1
                if bump_outbound:
                    cur_v2["outbound_config_version"] = int(old_v2.get("outbound_config_version", 1)) + 1
                bump = bump_intake or bump_outbound
                if bump:
                    cur_v2["config_version"] = int(old_v2.get("config_version", 1)) + 1
                # P1-1: Persist resumed source gids atomically in bot.sqlite3 so a fast
                # pause->capture->resume between worker polls ALWAYS backfills!
                from .relay_v2 import effective_intake_model
                resumed_gids = [
                    gid for gid, src in cfg["sources"].items()
                    if src["enabled"] and src["models"]
                    and effective_intake_model(old_v2, gid) == "paused"
                    and effective_intake_model(cur_v2, gid) in ("qwen", "gpt")
                ]
                if resumed_gids:
                    _bump_backfill_generations(c, self.key, resumed_gids)
                cfg["v2"] = cur_v2
                msg = "V2 模型与额度设置已保存。" + ("已更新配置版本，在途旧任务将重新校验。" if bump else "")
                extra["config_version"] = cur_v2["config_version"]
                extra["intake_config_version"] = cur_v2["intake_config_version"]
                extra["outbound_config_version"] = cur_v2["outbound_config_version"]
            elif action == "queue_control":
                ctrl_op = data.get("op")
                allowed_ops = (
                    "pause_intake", "resume_intake",
                    "pause_outbound", "resume_outbound",
                    "pause_history", "resume_history",
                    "probe_models", "retry_failed",
                    "prioritize_job", "clean_redundant_history",
                )
                require(ctrl_op in allowed_ops, "队列控制操作无效。")
                cur_v2 = normalize_v2_config(cfg.get("v2"))
                if ctrl_op in ("pause_intake", "resume_intake"):
                    paused = ctrl_op == "pause_intake"
                    cur_v2["intake_paused"] = paused
                    if not paused:
                        cur_v2["paused"] = False
                        from .relay_v2 import effective_intake_model
                        resumed_gids = [
                            gid for gid, src in cfg["sources"].items()
                            if src["enabled"] and src["models"]
                            and effective_intake_model(cur_v2, gid) in ("qwen", "gpt")
                        ]
                        if resumed_gids:
                            _bump_backfill_generations(c, self.key, resumed_gids)
                    # P1-1: Normal pause/resume MUST NOT bump config_version or revoke in-flight jobs!
                    cfg["v2"] = cur_v2
                    msg = "已暂停入库初评队列。" if paused else "已恢复入库初评队列。"
                elif ctrl_op in ("pause_outbound", "resume_outbound"):
                    paused = ctrl_op == "pause_outbound"
                    cur_v2["outbound_paused"] = paused
                    if not paused:
                        cur_v2["paused"] = False
                    # P1-1: Pausing outbound review MUST NOT invalidate or revoke in-flight intake jobs!
                    cfg["v2"] = cur_v2
                    msg = "已暂停出库复评队列。" if paused else "已恢复出库复评队列。"
                elif ctrl_op in ("pause_history", "resume_history"):
                    paused = ctrl_op == "pause_history"
                    cur_v2["history_paused"] = paused
                    cfg["v2"] = cur_v2
                    msg = "已暂停历史评分任务。" if paused else "已恢复历史评分任务。"
                elif ctrl_op == "probe_models":
                    status, msg = "queued", "已排队重新探测模型能力。"
                    params = {"action": "probe"}
                elif ctrl_op == "retry_failed":
                    retried = self.cache.retry_failed_jobs()
                    msg = f"已将 {retried} 条失败任务重新加入重试队列（P2）。"
                    extra["retried"] = retried
                elif ctrl_op == "prioritize_job":
                    jid = text(data.get("id"), 64)
                    require(jid, "缺少任务编号。", 422)
                    require(self.cache.prioritize_job(jid), "任务不存在或当前状态不支持置顶。", 409)
                    msg = "已将该任务提升为最高优先级（P0）。"
                else:
                    cleaned = self.cache.migrate_redundant_history_intake_jobs()
                    msg = f"已清理 {cleaned} 条冗余历史初评任务（未删除任何素材或有效评分）。"
                    extra["cleaned"] = cleaned
            elif action == "pause_scoring":
                cur_v2 = normalize_v2_config(cfg.get("v2"))
                paused = bool_field(data, "paused")
                cur_v2["paused"] = paused
                if not paused:
                    cur_v2["intake_paused"] = False
                    cur_v2["outbound_paused"] = False
                    from .relay_v2 import effective_intake_model
                    resumed_gids = [
                        gid for gid, src in cfg["sources"].items()
                        if src["enabled"] and src["models"]
                        and effective_intake_model(cur_v2, gid) in ("qwen", "gpt")
                    ]
                    if resumed_gids:
                        _bump_backfill_generations(c, self.key, resumed_gids)
                # P1-1: Normal pause/resume keeps unfinished tasks resumable without revoking them!
                cfg["v2"] = cur_v2
                msg = "已暂停自动评分。" if paused else "已恢复自动评分。"
            elif action == "correct_reaction":
                item_id = ids([data.get("item_id")], 1)[0]
                decision = data.get("decision")
                require(decision in ("fun", "art", "reaction"), "纠正目标无效。")
                item = self.cache.get(item_id)
                require(item and item["gid"] in cfg["sources"], "素材不存在或来源未登记。", 404)
                require(active(c, self.s, cfg, item["gid"]), "来源授权已撤销。", 403)
                # Hold the same bot DB lock as final transport authorization.
                # The cache fence survives even if the outbox transaction fails.
                self.cache.correct_reaction(op, item, decision)
                relay_correction.cancel_pending(c, self.key, item_id)
                extra["correction"] = decision
                msg = ("已标记为纯表情并归档。" if decision == "reaction" else "已纠正分类，素材留在普通库仅供审阅。")
                msg += "已停止待发送任务，已发出或已开始发送的消息无法撤回。"
            elif action == "feedback":
                item_id = text(data.get("item_id"), 64)
                item = self.cache.get(item_id)
                require(item and item["gid"] in cfg["sources"], "素材不存在或来源未登记。", 404)
                signal = data.get("signal")
                require(signal in FEEDBACK_SIGNALS, "反馈类型无效。")
                corrected = text(data.get("corrected_category", ""), 24)
                if corrected:
                    corrected = display_category(corrected)
                    require(corrected in ALL_CATEGORIES, "修正分类只能选择屎或涩图。")
                manual_score = data.get("manual_score")
                if manual_score is not None:
                    require(type(manual_score) is int and 0 <= manual_score <= 100, "人工评分应为 0 至 100 整数。")
                if "recent_batch" in data:
                    from .relay_recent import recent_feedback

                    intake, outbound = recent_feedback(self, c, cfg, item, data)
                else:
                    intake = self.cache.latest_assessment(item_id, "intake", valid_only=True)
                    outbound = self.cache.latest_assessment(item_id, "outbound", valid_only=True)
                fb = self.prefs.record(
                    item_id=item_id,
                    recent_batch=data.get("recent_batch"),
                    gid=item["gid"],
                    signal=signal,
                    category=display_category((intake or {}).get("category") or ""),
                    corrected_category=corrected,
                    manual_score=manual_score,
                    note=text(data.get("note", ""), 100),
                    tags=(intake or {}).get("tags", []),
                    intake_score=(intake or {}).get("score"),
                    outbound_score=None if review_status_for(outbound) == "pending" else (outbound or {}).get("score"),
                    sample_summary=(intake or {}).get("description", ""),
                )
                cur_v2 = normalize_v2_config(cfg.get("v2"))
                cur_v2["preference_version"] = int(cur_v2.get("preference_version", 0)) + 1
                cfg["v2"] = cur_v2
                if signal == "exclude":
                    self.cache.exclude(item_id, True)
                    c.execute(
                        "UPDATE outbox SET status='cancelled' WHERE status='pending' AND dedupe_key IN "
                        "(SELECT 'relay:'||d.id FROM relay_deliveries d,json_each(d.ids) i "
                        "WHERE d.scope=? AND i.value=?)",
                        (self.key, item_id),
                    )
                elif signal == "needs_context":
                    from .relay_ratings import require_context
                    with self.cache._db(write=True) as rc:
                        require_context(rc, item_id)
                    self.cache.enqueue_job(
                        item_id, item["gid"], "context", status="pending_context",
                        context_required=True, config_version=cur_v2["config_version"],
                    )
                msg = "已记录主人反馈，不会触发历史自动发送。"
                extra["feedback"] = fb
            elif action == "remove_feedback":
                fid = text(data.get("id"), 64)
                require(self.prefs.remove(fid), "反馈记录不存在。", 404)
                cur_v2 = normalize_v2_config(cfg.get("v2"))
                cur_v2["preference_version"] = int(cur_v2.get("preference_version", 0)) + 1
                cfg["v2"] = cur_v2
                msg = "已移除该条反馈。"
            elif action == "rescore":
                keys = list(dict.fromkeys(ids(data.get("ids"), 20)))
                stage = data.get("stage", "intake")
                model = data.get("model", "qwen")
                require(stage in ("intake", "outbound", "compare") and model in ("qwen", "gpt"), "重评参数无效。")
                cur_v2 = normalize_v2_config(cfg.get("v2"))
                queued_n = 0
                for key in keys:
                    item = self.cache.get(key)
                    require(item and item["gid"] in cfg["sources"], "包含已失效素材。", 409)
                    src = cfg["sources"][item["gid"]]
                    require(src["enabled"] and src["models"], "来源群尚未授权模型筛选。", 403)
                    has_img = any(n.get("images") for n in item.get("nodes", []))
                    require(not has_img or src["images"], "来源群未授权图片外发，无法重评图片素材。", 403)
                    if stage == "compare":
                        self.cache.enqueue_job(key, item["gid"], "intake", rule_id="manual:compare:qwen", model="qwen", status="pending_intake", config_version=cur_v2["config_version"], priority_tier=0, source_kind="manual")
                        self.cache.enqueue_job(key, item["gid"], "outbound", rule_id="manual:compare:gpt", model="gpt", status="pending_outbound", config_version=cur_v2["config_version"], priority_tier=0, source_kind="manual")
                    else:
                        st = "pending_intake" if stage == "intake" else "pending_outbound"
                        jid = self.cache.enqueue_job(key, item["gid"], stage, rule_id=f"manual:{stage}:{model}", model=model, status=st, config_version=cur_v2["config_version"], priority_tier=0, source_kind="manual")
                        if jid:
                            self.cache.update_job(jid, model=model, status=st, attempts=0, next_attempt_at=now, lease_owner="", lease_until=0, config_version=cur_v2["config_version"], priority_tier=0, source_kind="manual", skip_reason="", error="", last_error_code="")
                    queued_n += 1
                msg = f"已排队 {queued_n} 件素材重新评分（仅更新评分，不会自动发送）。"
                extra["queued"] = queued_n
            elif action == "manual_decision":
                item_id = text(data.get("item_id"), 64)
                rule_id = text(data.get("rule_id", ""), 64)
                decision = data.get("decision")
                require(decision in ("approve", "approve_send", "reject", "exclude_global"), "审核操作无效。")
                item = self.cache.get(item_id)
                require(item and item["gid"] in cfg["sources"], "素材不存在。", 404)
                if decision == "approve_send":
                    require(not item.get("excluded"), "已排除的素材不能批准发送。", 409)
                    require(not item.get("archived"), "已归档的表情包仅用于模型测试，不能转发。", 409)
                    # P1-2: ALL 4 snapshot fields are strictly required!
                    require(rule_id, "请明确指定要批准的转发规则（禁止自动猜测目标群）。", 422)
                    require(type(data.get("rule_rev")) is int, "缺少规则版本号 rule_rev。", 422)
                    require(type(data.get("candidate_version")) is int, "缺少候选版本号 candidate_version。", 422)
                    require(
                        isinstance(data.get("targets"), list)
                        and bool(data["targets"])
                        and all(isinstance(t, str) and t.strip() for t in data["targets"]),
                        "缺少目标群快照 targets。",
                        422,
                    )
                    rule = cfg["rules"].get(rule_id)
                    require(rule and rule["enabled"] and item["gid"] in rule["sources"], "指定的规则无效或已停用。", 409)
                    from .relay_v2 import effective_outbound_model
                    require(
                        effective_outbound_model(rule, normalize_v2_config(cfg.get("v2"))) == "manual",
                        "只有人工审核模式的规则支持直接批准发送。",
                        409,
                    )
                    require(
                        data["rule_rev"] == int(rule.get("rev", 0)),
                        "规则已更新，请刷新待审核页后重新确认。",
                        409,
                    )
                    require(
                        sorted(str(x) for x in data["targets"]) == sorted(str(x) for x in rule.get("targets", [])),
                        "目标群配置已变化，请刷新后重新确认。",
                        409,
                    )
                    require(self.cache.allows_selection(item_id, rule), "素材待核、已跳过或与规则不符。", 409)
                    # Atomic state & version check: only waiting_manual candidates may be approved once.
                    require(
                        self.cache.approve_manual_candidate(item_id, rule_id, data["candidate_version"]),
                        "候选不存在、已处理或版本已变化，请刷新后重试。",
                        409,
                    )
                    dj = self.cache.enqueue_job(
                        item_id, item["gid"], "delivery", rule_id=rule_id, rule_rev=rule.get("rev", 0),
                        status="pending_delivery", manual_boost=1,
                    )
                    if dj:
                        self.cache.update_job(dj, status="pending_delivery", manual_boost=1, lease_owner="", lease_until=0, skip_reason="人工已批准发送")
                    msg = f"已按规则「{rule['name']}」批准并加入待发送队列。"
                elif decision == "approve":
                    with self.cache._db(write=True) as cc:
                        if rule_id:
                            cc.execute(
                                "UPDATE relay_candidates SET manual_boost=1, updated_at=? WHERE owner=? AND item_id=? AND rule_id=?",
                                (now, self.cache.owner, item_id, rule_id),
                            )
                            cc.execute(
                                "UPDATE relay_evaluation_jobs SET manual_boost=1, status=CASE WHEN status='waiting_manual' THEN 'review_only' ELSE status END, updated_at=? WHERE owner=? AND item_id=? AND rule_id=?",
                                (now, self.cache.owner, item_id, rule_id),
                            )
                        else:
                            cc.execute(
                                "UPDATE relay_candidates SET manual_boost=1, updated_at=? WHERE owner=? AND item_id=?",
                                (now, self.cache.owner, item_id),
                            )
                            cc.execute(
                                "UPDATE relay_evaluation_jobs SET manual_boost=1, status=CASE WHEN status='waiting_manual' THEN 'review_only' ELSE status END, updated_at=? WHERE owner=? AND item_id=?",
                                (now, self.cache.owner, item_id),
                            )
                    msg = "已标记优先审阅（不会自动入队发送）。"
                elif decision == "reject":
                    # P1: reject REQUIRES an explicit valid rule_id (NEVER falls through to global exclude!).
                    require(rule_id, "请指定要拒绝的规则编号。", 422)
                    with self.cache._db(write=True) as cc:
                        crow = cc.execute(
                            "SELECT target_statuses FROM relay_candidates WHERE owner=? AND item_id=? AND rule_id=?",
                            (self.cache.owner, item_id, rule_id),
                        ).fetchone()
                        require(crow, "未找到该规则对应的候选记录。", 404)
                        ts = json.loads(crow["target_statuses"] or "{}")
                        if not isinstance(ts, dict):
                            ts = {}
                        for tk, tv in list(ts.items()):
                            if tv not in ("sent", "delivery_uncertain"):
                                ts[tk] = "excluded"
                        ts_json = json.dumps(ts, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                        cc.execute(
                            "UPDATE relay_candidates SET status='excluded', manual_approved=0, "
                            "target_statuses=?, next_attempt_at=0, candidate_version=candidate_version+1, "
                            "skip_reason='人工拒绝本规则', updated_at=? "
                            "WHERE owner=? AND item_id=? AND rule_id=?",
                            (ts_json, now, self.cache.owner, item_id, rule_id),
                        )
                        cc.execute(
                            "UPDATE relay_evaluation_jobs SET status='excluded', paused=0, cancel_generation=cancel_generation+1, "
                            "lease_owner='', lease_until=0, skip_reason='人工拒绝本规则', updated_at=? "
                            "WHERE owner=? AND item_id=? AND rule_id=? AND status NOT IN ('sent','delivery_uncertain')",
                            (now, self.cache.owner, item_id, rule_id),
                        )
                    c.execute(
                        "UPDATE outbox SET status='cancelled' WHERE status='pending' AND dedupe_key IN "
                        "(SELECT 'relay:'||d.id FROM relay_deliveries d,json_each(d.ids) i "
                        "WHERE d.scope=? AND i.value=? AND d.rule=?)",
                        (self.key, item_id, rule_id),
                    )
                    msg = "已拒绝当前规则的候选（不影响其他规则）。"
                elif decision == "exclude_global":
                    # Explicit global exclude cancels all rules' pending jobs/candidates/outbox and sets items.excluded=1.
                    c.execute(
                        "UPDATE outbox SET status='cancelled' WHERE status='pending' AND dedupe_key IN "
                        "(SELECT 'relay:'||d.id FROM relay_deliveries d,json_each(d.ids) i "
                        "WHERE d.scope=? AND i.value=?)",
                        (self.key, item_id),
                    )
                    with self.cache._db(write=True) as cc:
                        crows = cc.execute(
                            "SELECT id, target_statuses FROM relay_candidates WHERE owner=? AND item_id=?",
                            (self.cache.owner, item_id),
                        ).fetchall()
                        for crow in crows:
                            ts = json.loads(crow["target_statuses"] or "{}")
                            if isinstance(ts, dict):
                                for tk, tv in list(ts.items()):
                                    if tv not in ("sent", "delivery_uncertain"):
                                        ts[tk] = "excluded"
                                ts_json = json.dumps(ts, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                            else:
                                ts_json = "{}"
                            cc.execute(
                                "UPDATE relay_candidates SET status='excluded', manual_approved=0, "
                                "target_statuses=?, next_attempt_at=0, candidate_version=candidate_version+1, "
                                "skip_reason='人工全局排除', updated_at=? WHERE id=?",
                                (ts_json, now, crow["id"]),
                            )
                        cc.execute(
                            "UPDATE relay_evaluation_jobs SET status='excluded', paused=0, cancel_generation=cancel_generation+1, "
                            "lease_owner='', lease_until=0, skip_reason='人工全局排除', updated_at=? "
                            "WHERE owner=? AND item_id=? AND status NOT IN ('sent','delivery_uncertain')",
                            (now, self.cache.owner, item_id),
                        )
                        cc.execute("UPDATE items SET excluded=1 WHERE id=?", (item_id,))
                    msg = "已全局排除该素材（已同步取消全部规则待发任务）。"
            elif action == "queue_action":
                jid = text(data.get("id"), 64)
                op_kind = data.get("op")
                require(op_kind in ("retry", "cancel", "pause", "resume"), "队列操作无效。")
                if op_kind == "retry":
                    self._retry_queue_job(c, cfg, jid, text(data.get("target", ""), 32), now)
                    msg = "已重新加入待处理队列。"
                elif op_kind in ("pause", "resume"):
                    paused = op_kind == "pause"
                    require(self.cache.pause_job(jid, paused), "任务不存在或状态已变化，请刷新。", 409)
                    msg = "已暂停，保留失败次数及计划时间。" if paused else "已恢复，按原计划继续处理。"
                else:
                    res = self.cache.cancel_job_cascade(jid, reason="人工取消")
                    require(res is not None, "任务不存在。", 404)
                    require(not res.get("blocked"), "已发送或投递结果不确定的任务无法取消。", 409)
                    # Also cancel any pending Outbox entries (never touch sent/uncertain!).
                    c.execute(
                        "UPDATE outbox SET status='cancelled' WHERE status='pending' AND dedupe_key IN "
                        "(SELECT 'relay:'||d.id FROM relay_deliveries d,json_each(d.ids) i "
                        "WHERE d.scope=? AND i.value=? AND (?='' OR d.rule=?))",
                        (self.key, res["item_id"], res["rule_id"], res["rule_id"]),
                    )
                    msg = "已同步取消任务、候选与待发送 Outbox 记录。"
            elif action == "blind_start":
                blind = cfg["blind"]
                require(not blind.get("model") and not blind_stats(c, self.s, now), "已完成本轮对比。", 409)
                require(
                    any(r["enabled"] and r["models"] for r in cfg["sources"].values()),
                    "请先启用至少一个来源的模型筛选授权。",
                    409,
                )
                if data.get("history_source"):
                    g = str(number(data["history_source"]))
                    require(
                        data.get("confirmed") is True
                        and active(c, self.s, cfg, g)
                        and cfg["sources"][g]["models"],
                        "使用暂存历史进行盲测必须确认来源与模型授权。",
                        403,
                    )
                    blind["history_source"] = g
                elif "history_source" in data:
                    blind.pop("history_source", None)
                blind.update(running=True, retry_at=0, report="等待同一批候选素材，盲测期间不发群。")
                msg = "已开始对比，将先用合成图片探测 Qwen。"
            elif action == "vote":
                vote = data.get("vote")
                require(vote in ("a", "b", "both", "neither"))
                row = c.execute(
                    "SELECT * FROM relay_trials WHERE scope=? AND id=? AND vote=''",
                    (self.key, text(data.get("id"), 64)),
                ).fetchone()
                require(row, "样本已过期或已投票。", 409)
                _comparison(c, self.s, self.cache, row)
                c.execute(
                    "UPDATE relay_trials SET vote=? WHERE scope=? AND id=?", (vote, self.key, row["id"])
                )
                if blind_stats(c, self.s, now):
                    cfg["blind"].update(running=False, report="20 组对比已完成，请选择正式模型。")
                msg = "已记录这一票。"
            elif action == "select_model":
                model = data.get("model")
                require(model in ("qwen", "gpt") and blind_stats(c, self.s, now), "请先完成 20 组投票。", 409)
                cfg["blind"].update(model=model, running=False, report="已选择正式模型，请单独启用转发规则。")
                for r in cfg["rules"].values():
                    if r["enabled"]:
                        r.update(enabled=False, rev=r["rev"] + 1)
                invalidate(c, self.s)
                cfg["revision"] += 1
                msg = cfg["blind"]["report"]
            elif action in ("exclude", "delete"):
                keys = ids(data.get("ids"))
                for key in keys:
                    row = self.cache.get(key)
                    require(row and row["gid"] in cfg["sources"], "素材已失效。", 409)
                for key in keys:
                    if action == "delete" or data.get("excluded") is True:
                        c.execute(
                            "UPDATE outbox SET status='cancelled' WHERE status='pending' AND dedupe_key IN "
                            "(SELECT 'relay:'||d.id FROM relay_deliveries d,json_each(d.ids) i "
                            "WHERE d.scope=? AND i.value=?)",
                            (self.key, key),
                        )
                    if action == "delete":
                        self.cache.delete(key)
                    else:
                        self.cache.exclude(key, bool_field(data, "excluded"))
                msg = "已更新暂存素材。"
            elif action == "preview":
                require(cfg["blind"].get("model"), "请先完成盲测并选择模型。", 409)
                rows = material(c, self.s, self.cache, ids(data.get("ids"), 1))
                require(not rows[0].get("archived"), "已归档的表情包仅用于模型测试，不能预览发送。", 409)
                gid = rows[0]["gid"]
                require(self.cache.allows_selection(rows[0]["id"]), "素材待核或已跳过，不能发送。", 409)
                if "pick_id" in data:
                    selected = c.execute(
                        "SELECT pick,rule FROM relay_decisions WHERE scope=? AND gid=? AND id=? AND pick!=''",
                        (self.key, gid, text(data["pick_id"], 64)),
                    ).fetchone()
                    pick = json.loads(selected["pick"]) if selected else {}
                    require(pick.get("ids") == data["ids"], "精选记录已变化，请刷新。", 409)
                    require(not review_status_for(pick), "该结果待核或已跳过，不能发送。", 409)
                    if pick.get("lane") == "art" or display_category(pick.get("category", "")) == ART:
                        current_rule = cfg["rules"].get(selected["rule"], {})
                        require(
                            current_rule.get("lane") == "art" and gid in current_rule.get("sources", ())
                            and accepts_art_item(current_rule, rows[0])
                            and (not is_portrait(pick) or current_rule.get("art_portraits") is True),
                            "插画或写真规则范围已变化，请重新筛选。", 409,
                        )
                    if pick.get("context_required") or pick.get("category") == "上下文截图":
                        require(rows[0].get("context"), "关联讨论已过期，请重新筛选。", 409)
                dest = group_ids(data.get("targets"))
                require(
                    active(c, self.s, cfg, gid) and set(dest) <= targets(c, self.s) and gid not in dest,
                    "请检查来源和目标群。",
                    403,
                )
                token = ident()
                mode = manual_modes(c, self.s, self.cache, rows)[rows[0]["id"]]
                params = dict(
                    targets=dest, token=token, ids=data["ids"], delivery_mode=mode,
                    digest=fingerprint(rows, delivery_mode=mode), rev=cfg["revision"],
                )
                extra = dict(token=token, items=anonymous(rows, delivery_mode=mode), targets=dest, delivery_mode=mode)
                msg = "请核对图片中是否有敏感信息。预览 5 分钟内有效。"
            elif action == "send":
                token = text(data.get("token"), 64)
                row = c.execute(
                    "SELECT * FROM relay_requests WHERE scope=? AND action='preview' AND at>? "
                    "AND status='done' AND json_extract(params,'$.token')=?",
                    (self.key, now - 300, token),
                ).fetchone()
                require(row, "预览已过期或已确认。", 409)
                preview = json.loads(row["params"])
                rows = material(c, self.s, self.cache, preview["ids"])
                require(self.cache.allows_selection(rows[0]["id"]), "素材待核或已跳过，不能发送。", 409)
                mode = preview.get("delivery_mode")
                current_mode = manual_modes(c, self.s, self.cache, rows)[rows[0]["id"]]
                require(
                    cfg["revision"] == preview["rev"] and mode == current_mode
                    and fingerprint(rows, delivery_mode=mode) == preview["digest"],
                    "素材或授权变化，请重新预览。",
                    409,
                )
                enqueue(c, self.s, self.db, cfg, rows, preview["targets"], now, delivery_mode=mode)
                c.execute(
                    "UPDATE relay_requests SET status='used' WHERE op=? AND scope=?", (row["op"], self.key)
                )
                msg = "已进入队列，请在发送记录核对投递结果。"
            elif action == "catchup_start":
                require(cfg["blind"].get("model"), "请先完成盲测并选择模型。", 409)
                rid = text(data.get("rule_id"), 64)
                rule = cfg["rules"].get(rid)
                require(rule and rule["enabled"], "请选择一条已启用的转发规则。", 409)
                require(type(data.get("rule_rev")) is int and data["rule_rev"] == int(rule.get("rev", 0)),
                        "规则已更新，请刷新后重试。", 409)
                tgt = str(number(data.get("target")))
                require(tgt in rule.get("targets", []) and tgt in targets(c, self.s), "目标群无效或未授权。", 403)
                contexts = {}
                items_, skipped = self._catchup_candidates(c, cfg, rule, tgt, now=now, contexts=contexts)
                require(items_, "当前没有符合门槛的未发素材可补发。", 409)
                jobs_map = state(c, "relay_catchup_v2", self.key, {})
                if not isinstance(jobs_map, dict):
                    jobs_map = {}
                require(not (jobs_map.get(tgt) or {}).get("active"), "该目标群已有补发任务，请先停止。", 409)
                jobs_map[tgt] = {
                    "active": True,
                    "batch_id": ident(),
                    "rule_id": rule["id"],
                    "rule_name": rule["name"],
                    "rule_rev": int(rule.get("rev", 0)),
                    "target": tgt,
                    "hourly": int(rule.get("hourly", 6) or 6),
                    "interval_seconds": 60,
                    "queue": [iid for _, _, iid in items_],
                    "context_fingerprints": contexts,
                    "queued_total": len(items_),
                    "sent_count": 0,
                    "skipped_count": 0,
                    "last_dispatch_at": 0.0,
                    "next_dispatch_at": now,
                    "started_at": now,
                    "last_message": f"已创建补发任务：{len(items_)} 条，间隔 60 秒。",
                }
                c.execute(
                    "INSERT INTO state(namespace,key,value) VALUES('relay_catchup_v2',?,?) "
                    "ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value",
                    (self.key, packed(jobs_map)),
                )
                extra = {"queued": len(items_), "skipped": skipped, "target": tgt}
                msg = f"已启动补发：{len(items_)} 条达标未发素材将按 60 秒间隔发往群 {tgt}。"
            elif action == "catchup_cancel":
                tgt = str(number(data.get("target")))
                jobs_map = state(c, "relay_catchup_v2", self.key, {})
                if isinstance(jobs_map, dict) and tgt in jobs_map:
                    batch_id = jobs_map[tgt].get("batch_id")
                    if data.get("batch_id"):
                        require(data["batch_id"] == batch_id, "补发任务已变化，请刷新后重试。", 409)
                    if batch_id:
                        c.execute(
                            "UPDATE relay_delivery_policy SET cancelled=1 WHERE scope=? AND batch_id=?",
                            (self.key, batch_id),
                        )
                        c.execute(
                            """UPDATE outbox SET status='cancelled' WHERE status='pending' AND dedupe_key IN
                               (SELECT 'relay:'||id FROM relay_delivery_policy WHERE scope=? AND batch_id=?)""",
                            (self.key, batch_id),
                        )
                    jobs_map[tgt]["active"] = False
                    jobs_map[tgt]["queue"] = []
                    jobs_map[tgt]["last_message"] = "已停止补发并取消本批待发送消息。"
                    c.execute(
                        "INSERT INTO state(namespace,key,value) VALUES('relay_catchup_v2',?,?) "
                        "ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value",
                        (self.key, packed(jobs_map)),
                    )
                msg = "已停止该群的补发任务。"
            else:
                raise ProfileError("未知的搬运操作。")
            if status == "queued":
                require(
                    not c.execute(
                        "SELECT 1 FROM relay_requests WHERE scope=? AND action=? AND params=? "
                        "AND status IN ('queued','running')",
                        (self.key, action, packed(params)),
                    ).fetchone(),
                    "相同任务正在处理。",
                    409,
                )
            save(c, self.s, cfg)
            c.execute(
                "INSERT INTO relay_requests VALUES(?,?,?,?,?,?,?,?)",
                (self.key, op, action, digest, packed(params), status, msg, now),
            )
        if clear:
            self.cache.clear(clear)
        if extra.get("local_re_evaluated") and action == "rule":
            from types import SimpleNamespace
            from .relay_pipeline import RelayPipelineV2
            with closing(self.db.connect()) as c:
                fresh_cfg = config(c, self.s)
            saved_rule = fresh_cfg["rules"].get(r["id"])
            if saved_rule:
                extra["re_evaluated_count"] = RelayPipelineV2(
                    SimpleNamespace(s=self.s, db=self.db, cache=self.cache, clock=self.clock)
                ).re_evaluate_local(saved_rule, fresh_cfg)
        return dict(message=msg, **extra)
