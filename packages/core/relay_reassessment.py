"""Owner-only comparisons and recent material review.

The production queue is read only here. Votes use the normal feedback flow.
There is no approval or send action in either comparison mode.
"""

from __future__ import annotations

import json
import secrets
from contextlib import closing

from .profile_memory import ProfileError, packed
from .relay_delivery import POSSIBLY_SENT, active, anonymous, available
from .relay_state import config, require
from .relay_topics import eligible
from .relay_v2 import display_category, effective_intake_model, review_status_for
from .relay_recent import latest_batch, recent_review_view, recent_eligible, received_ids

_PENDING = ("pending_intake", "pending_outbound")
_STOP = {
    "cancelled",
    "excluded",
    "revoked",
    "paused",
    "duplicate",
    "sent",
    "delivery_uncertain",
    "in_outbox",
    "sending",
    "partial_sent",
    "delivery_failed",
    "model_unavailable",
    "expired",
}
_CONTENT = {
    "archived": "纯反应表情已归档",
    "review_pending": "待核",
    "skipped": "模型跳过",
    "missing_context": "缺少关联讨论",
    "outbound_below": "复评未推荐或低于门槛",
    "intake_below": "初评低于门槛",
    "category_mismatch": "分类或图集不匹配",
}


def _rating(value):
    if not value:
        return None
    samples = value.get("samples") or {}
    if isinstance(samples, str):
        samples = json.loads(samples)
    return {
        "is_reaction": bool(value.get("is_reaction")),
        "reaction_check": value.get("reaction_check") or samples.get("reaction_check", ""),
        "category": display_category(value.get("category")),
        "score": value.get("score"),
        "review_status": review_status_for(value),
        "reason": (value.get("reason") or "")[:100],
        "recommend": None if value.get("recommend") is None else bool(value["recommend"]),
    }


def _blocked(main, store, *, allow_received=False):
    """Exclude all targets on any possible delivery, including a missing receipt."""
    return {
        row[0]
        for row in main.execute(
            "SELECT value FROM relay_deliveries d LEFT JOIN outbox o ON o.dedupe_key='relay:'||d.id, "
            f"json_each(d.ids) WHERE d.scope=? AND {POSSIBLY_SENT}"
            + (" AND (coalesce(d.receipt,'')='' OR o.status IN ('pending','sending','uncertain'))"
               if allow_received else ""),
            (store.key,),
        )
    }


def _content_reason(conn, owner, item):
    jobs = conn.execute(
        "SELECT status,skip_reason,paused FROM relay_evaluation_jobs WHERE owner=? AND item_id=? "
        "AND rule_id NOT LIKE 'manual:%' ORDER BY updated_at DESC",
        (owner, item["id"]),
    ).fetchall()
    if any(
        j["paused"]
        or j["status"] in _STOP
        or j["status"].startswith(("waiting_", "pending_"))
        or j["skip_reason"].startswith("本地安全检查")
        for j in jobs
    ):
        return ""
    if item["archived"] and item["archive_reason"] == "reaction":
        return _CONTENT["archived"]
    candidates = conn.execute(
        "SELECT status,skip_reason FROM relay_candidates WHERE owner=? AND item_id=? "
        "ORDER BY updated_at DESC",
        (owner, item["id"]),
    ).fetchall()
    if any(c["status"] in _STOP or c["status"].startswith(("pending_", "waiting_")) for c in candidates):
        return ""
    # A rejection from an unrelated lane is not a reason to revisit a
    # time-expired, manually stopped, filtered, or otherwise ineligible item.
    for status, label in _CONTENT.items():
        for row in [*jobs, *candidates]:
            if row["status"] != status:
                continue
            reason = row["skip_reason"] or ""
            if status == "category_mismatch" and reason not in ("category_mismatch", "kind", ""):
                if not reason.startswith(("分类不匹配", "复评分类不匹配", "本地过滤：kind", "不符合插画")):
                    continue
            if status == "category_mismatch" and any(j["status"] == "review_only" for j in jobs):
                continue
            return label if reason in ("", status, "kind") else reason[:120]
    return ""


def _baseline(conn, owner, iid):
    values = {}
    for row in conn.execute(
        """SELECT stage,category,score,status,review_status,is_reaction,recommend,reason,samples
           FROM relay_assessments WHERE owner=? AND item_id=? AND status IN ('completed','legacy')
           AND stage IN ('intake','legacy','outbound') AND origin NOT IN ('manual','repair')
           AND rule_id NOT LIKE 'manual:%' ORDER BY (stage='legacy'),created_at DESC,rowid DESC""",
        (owner, iid),
    ):
        stage = "outbound" if row["stage"] == "outbound" else "intake"
        if stage not in values:
            values[stage] = packed(_rating(dict(row)))
    return values.get("intake"), values.get("outbound")


def start_reassessment(store, batch_id, *, window_end=None):
    """Explicit operator entry point. Reusing an ID resumes the original fixed window."""
    return _start_batch(store, batch_id, window_end)


def start_recent_review(store, batch_id, *, limit=100, window_end=None):
    """Operator only. One immutable sample of current non-archived items, including sent ones."""
    require(type(limit) is int and 1 <= limit <= 100)
    return _start_batch(store, batch_id, window_end, recent_count=limit)


def _start_batch(store, batch_id, window_end, *, recent_count=0):
    now, owner = store.clock(), store.cache.owner
    end = now if window_end is None else float(window_end)
    require(owner and isinstance(batch_id, str) and 1 <= len(batch_id) <= 64 and now - 86400 <= end <= now)
    start = now - 72 * 3600 if recent_count else end - 86400
    with closing(store.db.connect()) as main, store.cache._db(write=True) as conn:
        main.execute("BEGIN")
        cfg = config(main, store.s)
        require(cfg["v2"]["enabled"] and not cfg["blind"].get("running"), "请先启用双阶段筛选并完成盲测。")
        if not conn.execute(
            "INSERT OR IGNORE INTO relay_comparisons VALUES (?,?,?,?,?)",
            (owner, batch_id, now, start, end),
        ).rowcount:
            return False
        if recent_count:
            conn.execute("INSERT INTO relay_recent_batches VALUES (?,?,?)", (owner, batch_id, recent_count))
        delivered = _blocked(main, store, allow_received=bool(recent_count))
        sent = received_ids(main, store.key) if recent_count else set()
        sources = {
            gid: src
            for gid, src in cfg["sources"].items()
            if src.get("models") and active(main, store.s, cfg, gid)
        }
        added = 0
        order = "at DESC,collected DESC,rowid DESC" if recent_count else "at"
        for row in conn.execute(
            "SELECT id,gid,archived,archive_reason,payload FROM items "
            f"WHERE at>=? AND at<? AND collected<=? AND excluded=0 ORDER BY {order}",
            (start, end, end),
        ):
            gid, iid = row["gid"], row["id"]
            if gid not in sources or iid in delivered:
                continue
            item = json.loads(row["payload"])
            if recent_count and (row["archived"] or effective_intake_model(cfg["v2"], gid) != "qwen"
                                 or not recent_eligible(conn, owner, iid, iid in sent, item=item, cfg=cfg)):
                continue
            if not eligible(item) or not available(main, store.s, gid, item["uid"]):
                continue
            if any(n["images"] for n in item["nodes"]) and not sources[gid].get("images"):
                continue
            reason = ("已发送" if iid in sent else "未发送") if recent_count else _content_reason(conn, owner, row)
            if not reason:
                continue
            rules = {r["id"]: r["rev"] for r in cfg["rules"].values() if r["enabled"] and gid in r["sources"]}
            if not rules and not recent_count:
                continue
            conn.execute(
                """INSERT INTO relay_comparison_items
                   (owner,batch,item_id,source_rev,rules,old_reason,old_intake,old_outbound)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (
                    owner,
                    batch_id,
                    iid,
                    sources[gid]["rev"],
                    packed(rules),
                    reason,
                    *_baseline(conn, owner, iid),
                ),
            )
            added += 1
            if recent_count and added >= recent_count:
                break
        return True


def comparison_view(store, offset=0, limit=30, recommended=False, *, recent=False, unrated=False):
    """Project the most recent batch. Never expose source message identifiers."""
    require(0 <= offset <= 10000000 and 1 <= limit <= 80)
    empty = {"batch": None, "total": 0, "items": []}
    with closing(store.db.connect()) as main:
        cfg = config(main, store.s)
        gids = [g for g, src in cfg["sources"].items() if src.get("models") and active(main, store.s, cfg, g)]
        sent = received_ids(main, store.key) if recent else set()
    if not gids:
        return empty
    with store.cache._db() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='relay_comparisons'").fetchone():
            return empty
        row = latest_batch(conn, store.cache.owner, recent=recent)
        if not row:
            return empty
        batch = dict(row)
        clauses = []
        args = [store.cache.owner, batch["id"]]
        for gid in gids:
            src = cfg["sources"][gid]
            images = "" if src.get("images") else " AND NOT EXISTS (SELECT 1 FROM images WHERE item_id=i.id)"
            clauses.append(f"(i.gid=? AND h.source_rev=?{images})")
            args.extend((gid, src["rev"]))
        query = (
            " FROM relay_comparison_items h JOIN items i ON i.id=h.item_id "
            "WHERE h.owner=? AND h.batch=? AND i.excluded=0 AND (" + " OR ".join(clauses) + ")"
        )
        if recent:
            query += " AND i.archived=0 AND i.at>?"
            args.append(store.clock() - 72 * 3600)
            with closing(store.db.connect()) as main:
                hidden = [iid for iid, gid, uid in conn.execute(
                    "SELECT h.item_id,i.gid,json_extract(i.payload,'$.uid')" + query, args
                ) if not available(main, store.s, gid, uid)]
            if hidden:
                query += " AND i.id NOT IN (SELECT value FROM json_each(?))"
                args.append(json.dumps(hidden))
        batch.update(
            dict(
                conn.execute(
                    """SELECT count(*) AS total, count(*) FILTER(WHERE h.status NOT IN ('pending_intake','pending_outbound')) AS completed,
               count(*) FILTER(WHERE h.recommended=1) AS recommended, count(*) FILTER(WHERE h.status='failed') AS failed,
               count(*) FILTER(WHERE h.status='skipped') AS skipped"""
                    + query,
                    args,
                ).fetchone()
            )
        )
        v2 = cfg.get("v2", {})
        paused = (
            not v2.get("enabled")
            or cfg.get("blind", {}).get("running")
            or all(effective_intake_model(v2, gid) == "paused" for gid in gids)
            or any(v2.get(k) for k in ("paused", "history_paused", "intake_paused", "outbound_paused"))
        )
        batch["status"] = (
            "completed" if batch["completed"] == batch["total"] else "paused" if paused else "running"
        )
        if recent:
            return recent_review_view(conn, batch, query, args, sent, offset, limit, recommended, unrated, _project)
        if recommended:
            query += " AND h.recommended=1"
        rows = []
        for record in conn.execute(
            "SELECT h.*,i.at,i.kind,i.gid,i.archived,i.payload"
            + query
            + " ORDER BY i.at DESC,h.item_id LIMIT ? OFFSET ?",
            (*args, limit, offset),
        ):
            rows.append(_project(record))
        return {"batch": batch, "total": batch["recommended" if recommended else "total"], "items": rows}


def _project(data):
    item = json.loads(data["payload"])
    shown = {name: data[name] for name in (
        "at", "kind", "gid", "old_reason", "status", "reason", "attempts", "next_attempt_at",
    )}
    try:
        nodes = anonymous([dict(item, context_required=False)])[0]["nodes"]
    except ProfileError:
        nodes = [{"speaker": "", "text": "此素材无法匿名预览", "images": []}]
    shown.update(id=data["item_id"], nodes=nodes, archived=bool(data["archived"]),
                 recommended=bool(data["recommended"]))
    for name in ("old_intake", "old_outbound", "new_intake", "new_outbound"):
        shown[name] = _rating(json.loads(data[name])) if data[name] else None
    return shown


def _due(owner, now):
    return (
        """FROM relay_comparison_items h JOIN items i ON h.item_id=i.id
           WHERE h.owner=? AND h.status IN (?,?) AND h.next_attempt_at<=? AND h.lease_until<=?
           ORDER BY h.status DESC, h.next_attempt_at, i.at, i.id LIMIT 12""",
        (owner, *_PENDING, now, now),
    )


def lease_comparison(cache, limit):
    """Only take an idle slot. A split retry or outbound review is a singleton."""
    now = cache.clock()
    sql, args = _due(cache.owner, now)
    with cache._db() as conn:
        if not conn.execute("SELECT 1 " + sql, args).fetchone():
            return []
    token = secrets.token_hex(12)
    with cache._db(write=True) as conn:
        rows = []
        for row in conn.execute(
            """SELECT h.*,i.gid,i.archived,i.excluded,i.payload,
               EXISTS(SELECT 1 FROM relay_feedback f WHERE f.owner=h.owner AND f.item_id=i.id
               AND active=1 AND signal='needs_context') AS needs_context """
            + sql,
            args,
        ):
            if rows and (
                row["gid"] != rows[0]["gid"]
                or row["batch"] != rows[0]["batch"]
                or row["isolated"]
                or row["status"] != "pending_intake"
            ):
                continue
            job = dict(row)
            item = json.loads(job.pop("payload"))
            if rows and item.get("model_revision", 0) != rows[0]["item"].get("model_revision", 0):
                continue
            item.pop("purpose_gate", None)
            # Starting fresh must not inherit an obsolete automatic context
            # decision or the old archive flag. User feedback remains binding.
            if item.pop("context_required", False):
                item["reply_hint"] = True
            if job.pop("needs_context"):
                item["context_required"] = True
            job.update(item=item, lease=token, rules=json.loads(job["rules"]))
            if job["new_intake"]:
                job["new_intake"] = json.loads(job["new_intake"])
            rows.append(job)
            if len(rows) >= limit or row["isolated"] or row["status"] == "pending_outbound":
                break
        conn.executemany(
            """UPDATE relay_comparison_items SET lease=?,lease_until=?
               WHERE owner=? AND batch=? AND item_id=?""",
            [(token, now + 300, cache.owner, r["batch"], r["item_id"]) for r in rows],
        )
        return rows


def update_comparison(cache, job, **changes):
    """Compare the lease so a stale task cannot finish after eviction or re-lease."""
    columns = {
        "status",
        "new_intake",
        "new_outbound",
        "reason",
        "rules",
        "recommended",
        "isolated",
        "input_level",
        "attempts",
        "next_attempt_at",
    }
    if not changes.keys() <= columns:
        raise ValueError("Unexpected comparison column")
    values = dict(lease="", lease_until=0, next_attempt_at=0) | changes
    for field in ("new_intake", "new_outbound", "rules"):
        if field in values:
            values[field] = packed(values[field])
    with cache._db(write=True) as conn:
        return (
            conn.execute(
                "UPDATE relay_comparison_items SET "
                + ",".join(k + "=?" for k in values)
                + " WHERE owner=? AND batch=? AND item_id=? AND lease=? AND lease_until>?",
                (*values.values(), cache.owner, job["batch"], job["item_id"], job["lease"], cache.clock()),
            ).rowcount
            == 1
        )


def comparison_allowed(store, jobs):
    """Recheck the fixed snapshot before model submission and before recording each result."""
    now = store.clock()
    with closing(store.db.connect()) as main, store.cache._db() as conn:
        cfg = config(main, store.s)
        v2 = cfg["v2"]
        if (
            not v2["enabled"]
            or cfg["blind"].get("running")
            or any(v2[k] for k in ("paused", "intake_paused", "outbound_paused", "history_paused"))
        ):
            return False
        if not jobs or any(j["batch"] != jobs[0]["batch"] for j in jobs):
            return False
        recent = bool(conn.execute(
            "SELECT 1 FROM relay_recent_batches WHERE owner=? AND batch=?",
            (store.cache.owner, jobs[0]["batch"]),
        ).fetchone())
        delivered = _blocked(main, store, allow_received=recent)
        sent = received_ids(main, store.key) if recent else set()
        for job in jobs:
            gid, iid, item = job["gid"], job["item_id"], job["item"]
            if recent and (
                effective_intake_model(v2, gid) != "qwen"
                or not recent_eligible(conn, store.cache.owner, iid, iid in sent, item=item, cfg=cfg)
            ):
                return False
            if any(
                conn.execute("SELECT 1 FROM removed WHERE key=? AND expires>?", (key, now)).fetchone()
                for key in job.get("dependencies", ())
            ):
                return False
            src = cfg["sources"].get(gid, {})
            if (
                iid in delivered
                or effective_intake_model(v2, gid) == "paused"
                or not src.get("models")
                or not active(main, store.s, cfg, gid, rev=job["source_rev"])
                or (any(n["images"] for n in item["nodes"]) and not src.get("images"))
                or not available(main, store.s, gid, item["uid"])
            ):
                return False
            if any(
                not (rule := cfg["rules"].get(key))
                or not rule["enabled"]
                or rule["rev"] != rev
                or gid not in rule["sources"]
                for key, rev in job["rules"].items()
            ):
                return False
            if not conn.execute(
                """SELECT 1 FROM relay_comparison_items h JOIN items i ON h.item_id=i.id
                   WHERE h.owner=? AND h.batch=? AND h.item_id=? AND h.lease=? AND h.lease_until>?
                   AND i.gid=? AND i.at>? AND i.excluded=0 AND (?=0 OR i.archived=0) AND NOT EXISTS (
                     SELECT 1 FROM relay_candidates rc WHERE rc.owner=h.owner AND rc.item_id=h.item_id
                     AND (rc.status IN ('cancelled','revoked','partial_sent','delivery_uncertain',
                         'pending_delivery','waiting_delivery_quota','in_outbox','waiting_manual')
                         OR (rc.status='sent' AND ?=0)
                         OR (rc.status='excluded' AND i.archived=0)))
                   AND NOT EXISTS (
                     SELECT 1 FROM relay_evaluation_jobs j WHERE j.owner=h.owner AND j.item_id=h.item_id
                   AND j.rule_id NOT LIKE 'manual:%' AND (j.paused=1 OR (j.status='sent' AND ?=0) OR j.status IN
                     ('cancelled','excluded','revoked','in_outbox','sending','delivery_uncertain',
                      'pending_delivery','waiting_delivery_quota','waiting_manual')))""",
                (job["owner"], job["batch"], iid, job["lease"], now, gid, now - 72 * 3600,
                 recent, iid in sent, iid in sent),
            ).fetchone():
                return False
    return True
