"""Short-lived review of recent material, separate from live delivery decisions."""
from __future__ import annotations

import json

from .relay_delivery import active, available
from .relay_state import image_ocr_required, require

_VOTES = ("like", "dislike", "top_tier", "not_funny")


def received_ids(main, scope):
    return {row[0] for row in main.execute(
        "SELECT i.value FROM relay_deliveries d,json_each(d.ids) i "
        "WHERE d.scope=? AND coalesce(d.receipt,'')!=''", (scope,),
    )}


def _old_ocr_only(row, item, cfg):
    # For a text-free image, only the OCR step could have raised this intake
    # rejection. An explicit recent review runs the current preflight again.
    return (
        row["stage"] == "intake" and row["status"] == "category_mismatch"
        and row["skip_reason"] == "本地安全检查未通过：privacy"
        and item["kind"] == "image" and bool(item["nodes"])
        and all(n["images"] and not n["text"].strip() for n in item["nodes"])
        and not image_ocr_required(cfg, item["gid"])
    )


def recent_eligible(conn, owner, item_id, sent, *, item, cfg):
    """An existing receipt allows review only. Leave ambiguous or active jobs alone."""
    if conn.execute(
        "SELECT 1 FROM relay_reaction_corrections WHERE owner=? AND item_id=?", (owner, item_id)
    ).fetchone():
        return False
    for row in conn.execute(
        """SELECT status,paused,skip_reason,stage FROM relay_evaluation_jobs WHERE owner=? AND item_id=?
           UNION ALL SELECT status,0,skip_reason,NULL FROM relay_candidates WHERE owner=? AND item_id=?""",
        (owner, item_id, owner, item_id),
    ):
        status = row["status"]
        if (row["skip_reason"] or "").startswith("本地安全检查") and not _old_ocr_only(row, item, cfg):
            return False
        if (row["paused"]
                or status.startswith(("waiting_", "pending_"))
                or status in {"cancelled", "excluded", "revoked", "sending", "delivery_uncertain",
                              "partial_sent", "in_outbox", "model_unavailable", "paused"}
                or (status == "sent" and not sent)):
            return False
    return True


def latest_batch(conn, owner, *, recent):
    """Select each view's own latest snapshot, including when upgrading a read-only cache."""
    marker = conn.execute("SELECT 1 FROM sqlite_master WHERE name='relay_recent_batches'").fetchone()
    if not marker and recent:
        return None
    where = ""
    if marker:
        exists = "EXISTS" if recent else "NOT EXISTS"
        where = f" AND {exists} (SELECT 1 FROM relay_recent_batches b WHERE b.owner=c.owner AND b.batch=c.id)"
    return conn.execute(
        "SELECT id,started_at,window_start,window_end FROM relay_comparisons c WHERE c.owner=?"
        + where + " ORDER BY started_at DESC,id DESC LIMIT 1", (owner,),
    ).fetchone()


def recent_review_view(conn, batch, query, args, sent, offset, limit, recommended, unrated, project):
    feedback = {}
    for row in conn.execute(
        """SELECT r.item_id,f.signal,f.manual_score,v.feedback_id
           FROM (SELECT h.owner,h.batch,h.item_id""" + query + """) r JOIN relay_feedback f
             ON f.owner=r.owner AND f.item_id=r.item_id AND f.active=1
           LEFT JOIN relay_recent_votes v
             ON v.feedback_id=f.id AND v.owner=r.owner AND v.batch=r.batch AND v.item_id=r.item_id
           ORDER BY f.updated_at DESC,f.rowid DESC""", args,
    ):
        values = feedback.setdefault(row["item_id"], {})
        if row["feedback_id"]:
            values["reviewed"] = True
        if row["signal"] in _VOTES:
            values.setdefault("signal", row["signal"])
        if row["manual_score"] is not None:
            values.setdefault("manual_score", row["manual_score"])
    reviewed = [k for k, v in feedback.items() if v.get("reviewed")]
    batch.update(reviewed=len(reviewed), include_archived=False)
    if recommended:
        query += " AND h.recommended=1"
    if unrated:
        query += " AND h.item_id NOT IN (SELECT value FROM json_each(?))"
        args = [*args, json.dumps(reviewed)]
    total = conn.execute("SELECT count(*) " + query, args).fetchone()[0]
    items = []
    for row in conn.execute(
        "SELECT h.*,i.at,i.kind,i.gid,i.archived,i.payload" + query
        + " ORDER BY i.at DESC,i.collected DESC,i.rowid DESC LIMIT ? OFFSET ?", (*args, limit, offset),
    ):
        item = project(row)
        item.update(sent=item["id"] in sent, reviewed=False, signal="", manual_score=None)
        item.update(feedback.get(item["id"], {}))
        items.append(item)
    return {"batch": batch, "total": total, "items": items}


def recent_feedback(store, main, cfg, item, data):
    """Bind owner feedback to the actual completed review, never a score supplied by the UI."""
    batch, gid = data["recent_batch"], item["gid"]
    signal = data["signal"]
    require(isinstance(batch, str) and 1 <= len(batch) <= 64 and signal in (*_VOTES, "manual_score"))
    require((signal == "manual_score") == (data.get("manual_score") is not None))
    require(not data.get("corrected_category") and not data.get("note"))
    with store.cache._db() as conn:
        latest = latest_batch(conn, store.cache.owner, recent=True)
        require(latest and latest["id"] == batch, "重审批次已更新，请刷新。", 409)
        row = conn.execute(
            """SELECT h.source_rev,h.new_intake,h.new_outbound FROM relay_comparison_items h
               JOIN items i ON i.id=h.item_id WHERE h.owner=? AND h.batch=? AND h.item_id=?
                 AND i.gid=? AND i.excluded=0 AND i.archived=0 AND i.at>? AND h.status='completed'""",
            (store.cache.owner, batch, item["id"], gid, store.clock() - 72 * 3600),
        ).fetchone()
    require(row and row["new_intake"], "素材已失效或重审未完成。", 409)
    src = cfg["sources"].get(gid, {})
    require(src.get("models") and active(main, store.s, cfg, gid, rev=row["source_rev"])
            and (src.get("images") or not any(n["images"] for n in item["nodes"]))
            and available(main, store.s, gid, item["uid"]), "来源授权已变更。", 403)
    return json.loads(row["new_intake"]), json.loads(row["new_outbound"] or "{}")
