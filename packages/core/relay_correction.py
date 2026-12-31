"""Owner decisions are a private review overlay, never a delivery credential."""

from __future__ import annotations

from .personal_delivery import put, state
from .relay_state import require

# Keep decisions only as long as the original is retained. No caption, name,
# thumbnail or derived embedding is stored with the decision.
SCHEMA = """
CREATE TABLE IF NOT EXISTS relay_reaction_corrections (
 owner TEXT NOT NULL, operation_id TEXT NOT NULL,
 item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
 gid TEXT NOT NULL, fingerprint TEXT NOT NULL,
 decision TEXT NOT NULL CHECK(decision IN ('fun','art','reaction')),
 was_archived INTEGER NOT NULL, archive_reason TEXT NOT NULL,
 created_at REAL NOT NULL, PRIMARY KEY(owner,operation_id)
);
CREATE INDEX IF NOT EXISTS rrc_item ON relay_reaction_corrections(owner,item_id);
CREATE INDEX IF NOT EXISTS rrc_exact ON relay_reaction_corrections(owner,gid,fingerprint);
"""

# Use rowid to order successive corrections within a single clock tick.
ITEM_JOIN = """ LEFT JOIN relay_reaction_corrections rx ON rx.rowid=(
 SELECT r.rowid FROM relay_reaction_corrections r WHERE r.owner=? AND r.item_id=i.id
 ORDER BY r.rowid DESC LIMIT 1)"""
EXACT_DECISION = """(SELECT rx.decision FROM relay_reaction_corrections rx
 WHERE rx.owner=? AND rx.gid=i.gid AND rx.fingerprint=json_extract(i.payload,'$.fingerprint')
 ORDER BY rx.rowid DESC LIMIT 1)"""
VISIBLE_ARCHIVE = "(i.archived=1 AND coalesce(rx.decision,'reaction')='reaction')"

# Both the key lookup and transactional reuse must recheck the *content*.
# A corrected cached copy may refer to an uncorrected source item.
CACHE_SCOPE = """ AND i.archived=0 AND a.is_reaction=0
 AND coalesce(json_extract(a.samples,'$.reaction_check'),'') NOT IN ('disputed','unavailable')
 AND NOT EXISTS (SELECT 1 FROM relay_reaction_corrections rx
   WHERE rx.owner=a.owner AND rx.gid=i.gid AND rx.fingerprint=json_extract(i.payload,'$.fingerprint'))"""


def latest(conn, owner, item):
    if not isinstance(item, dict):
        return ""
    gid, fp = item.get("gid"), item.get("fingerprint")
    if not owner or not gid or not isinstance(fp, str) or not fp:
        return ""
    row = conn.execute(
        """SELECT decision FROM relay_reaction_corrections
           WHERE owner=? AND gid=? AND fingerprint=? ORDER BY rowid DESC LIMIT 1""",
        (owner, str(gid), fp),
    ).fetchone()
    return row[0] if row else ""


def annotate(item, row):
    """Only owner-facing views use logical archive membership."""
    decision = row["correction"] or ""
    if decision:
        item.update(
            correction=decision, archived=decision == "reaction", reaction_corrected=True,
            review_only=True, corrected_at=row["corrected_at"],
            display_category={"fun": "屎", "art": "涩图", "reaction": ""}[decision],
        )


def record(conn, owner, operation, item, decision, now, cutoff):
    """Lock the item and fence stale workers in the same cache transaction."""
    key = item["id"]
    row = conn.execute(
        """SELECT archived,archive_reason,json_extract(payload,'$.fingerprint') AS fingerprint
           FROM items WHERE id=? AND gid=? AND kind IN ('image','forward') AND (at>? OR archived=1)""",
        (key, item["gid"], cutoff),
    ).fetchone()
    require(row and row["fingerprint"] and row["fingerprint"] == item.get("fingerprint"),
            "素材已变化或过期，请刷新。", 409)
    prior = conn.execute(
        "SELECT item_id,decision FROM relay_reaction_corrections WHERE owner=? AND operation_id=?",
        (owner, operation),
    ).fetchone()
    if prior:
        require(tuple(prior) == (key, decision), "操作编号不匹配。", 409)
        return
    conn.execute(
        """INSERT INTO relay_reaction_corrections
           (owner,operation_id,item_id,gid,fingerprint,decision,was_archived,archive_reason,created_at)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (owner, operation, key, item["gid"], row["fingerprint"], decision,
         row["archived"], row["archive_reason"], now),
    )
    if decision == "reaction":
        conn.execute("UPDATE items SET archived=1,archive_reason='reaction' WHERE id=? AND archived=0", (key,))
    # Never clear a physical archive. It protects the original beyond the
    # ordinary TTL and prevents any old sender from treating it as sendable.
    status = "archived" if decision == "reaction" else "review_only"
    reason = "主人确认纯表情，已归档" if decision == "reaction" else "主人已纠正表情误判，仅供审阅"
    conn.execute(
        """UPDATE relay_evaluation_jobs SET status=?,review_only=1,lease_owner='',lease_until=0,
           cancel_generation=cancel_generation+1,paused=0,next_attempt_at=0,skip_reason=?,updated_at=?
           WHERE owner=? AND item_id=? AND rule_id NOT LIKE 'manual:%'
           AND status NOT IN ('sent','delivery_uncertain','cancelled','excluded','revoked')""",
        (status, reason, now, owner, key),
    )
    conn.execute(
        """UPDATE relay_candidates SET status=?,manual_approved=0,next_attempt_at=0,
           cancel_generation=cancel_generation+1,candidate_version=candidate_version+1,
           skip_reason=?,updated_at=? WHERE owner=? AND item_id=?
           AND status NOT IN ('sent','delivery_uncertain','cancelled','excluded','revoked')""",
        ("excluded" if decision == "reaction" else "review_only", reason, now, owner, key),
    )


def cancel_pending(main, scope, item_id):
    # A sender that has already committed attempted may be waiting for a QQ
    # receipt. Keep that fact intact, including uncertain and partial sends.
    main.execute(
        """UPDATE outbox SET status='cancelled'
           WHERE status IN ('pending','sending') AND dedupe_key IN (
             SELECT 'relay:'||d.id FROM relay_deliveries d,json_each(d.ids) i
             WHERE d.scope=? AND i.value=? AND coalesce(d.receipt,'')=''
               AND (outbox.status='pending' OR d.attempted IS NULL))""",
        (scope, item_id),
    )

    batches = state(main, "relay_catchup_v2", scope, {})
    changed = False
    for batch in batches.values() if isinstance(batches, dict) else ():
        if not isinstance(batch, dict) or not batch.get("active") or item_id not in batch.get("queue", ()):
            continue
        batch["queue"].remove(item_id)
        batch.get("context_fingerprints", {}).pop(item_id, None)
        batch["skipped_count"] = int(batch.get("skipped_count") or 0) + 1
        batch["active"] = bool(batch["queue"])
        batch["last_message"] = "已跳过主人纠正的素材。"
        changed = True
    if changed:
        put(main, "relay_catchup_v2", scope, batches)
