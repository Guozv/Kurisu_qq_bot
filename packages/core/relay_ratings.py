"""Rating provenance and local-only repair for the owner's relay cache.

All functions run in the caller's cache transaction. No job creation, model
requests, or changes to per-target delivery permissions happen here.
"""

from __future__ import annotations

import json
import secrets

from . import relay_correction
from .relay_v2 import CATEGORY_TO_PRIMARY, LEGACY_CATEGORY_MAP, LIVE_SCORING_VERSION, review_status_for


def origin(job, item):
    if str(job.get("rule_id", "")).startswith("manual:") or job.get("source_kind") == "manual":
        return "manual"
    if item.get("historical") or item.get("legacy_material") or job.get("review_only"):
        return "history"
    return "live"


def batch_origin(rows):
    kinds = {origin(row[0], row[1]) for row in rows}
    return kinds.pop() if len(kinds) == 1 else "mixed"


def hydrate_feedback(conn, owner, item_id):
    """Fill only missing evidence. A later rescore never rewrites an earlier vote."""
    rows = conn.execute(
        "SELECT id,gid,category,sample_summary,tags,intake_score,outbound_score,manual_score,model_diff "
        "FROM relay_feedback f WHERE item_id=? AND owner=? AND active=1 "
        "AND NOT EXISTS (SELECT 1 FROM relay_recent_votes v WHERE v.feedback_id=f.id)",
        (item_id, owner),
    ).fetchall()
    if not rows:
        return
    ratings = {}
    for row in conn.execute(
        "SELECT a.stage,a.gid,a.category,a.description,a.tags,a.score,a.review_status FROM relay_assessments a "
        "JOIN items i ON a.item_id=i.id AND a.gid=i.gid WHERE a.owner=? AND a.item_id=? "
        "AND a.status IN ('completed','legacy') AND a.score IS NOT NULL "
        "ORDER BY a.created_at DESC,a.rowid DESC",
        (owner, item_id),
    ):
        ratings.setdefault(row["stage"], dict(row))
    first = ratings.get("intake") or ratings.get("legacy") or {}
    if not first:
        # A private V1 review can precede both its projection and the owner's
        # feedback. Read it within this transaction without creating a V2 job.
        prior = conn.execute(
            "SELECT r.body,i.gid FROM reviews r JOIN items i ON i.id=r.item_id "
            "WHERE r.owner=? AND r.item_id=? AND json_valid(r.body)", (owner, item_id),
        ).fetchone()
        body = json.loads(prior["body"]) if prior else {}
        if isinstance(body, dict) and body.get("status") == "scored" and type(body.get("score")) is int and 0 <= body["score"] <= 100:
            category = str(body.get("category") or "")
            mapped = LEGACY_CATEGORY_MAP.get(category, category if category in CATEGORY_TO_PRIMARY else "无法分类")
            first = {"score": body["score"], "category": mapped, "gid": prior["gid"]}
    last = ratings.get("outbound") or {}
    if review_status_for(last) == "pending":
        last = {}
    for fb in rows:
        if (first or last).get("gid") != fb["gid"]:
            continue
        intake = fb["intake_score"] if fb["intake_score"] is not None else first.get("score")
        outbound = fb["outbound_score"] if fb["outbound_score"] is not None else last.get("score")
        diff = fb["model_diff"]
        if fb["manual_score"] is not None and (intake is not None or outbound is not None):
            diff = (outbound if outbound is not None else intake) - fb["manual_score"]
        conn.execute(
            """UPDATE relay_feedback SET category=coalesce(nullif(category,''),?),
                      sample_summary=coalesce(nullif(sample_summary,''),?),
                      tags=CASE WHEN tags='[]' THEN ? ELSE tags END,
                      intake_score=?,outbound_score=?,model_diff=? WHERE id=?""",
            (
                first.get("category", ""),
                first.get("description", "")[:120],
                first.get("tags", "[]"),
                intake,
                outbound,
                diff,
                fb["id"],
            ),
        )


def require_context(conn, item_id):
    """Record the dependency only. A verified discussion must belong to this item."""
    conn.execute(
        "INSERT OR IGNORE INTO attachments(item_id,body,expires,deps) VALUES (?,NULL,0,'[]')",
        (item_id,),
    )


def _clone(conn, source, *, item_id, rule_id, at, kind, version):
    """Materialise a local score with its own ID, but no second cost or timer."""
    row = dict(source)
    row.update(
        id=secrets.token_hex(10),
        item_id=item_id,
        rule_id=rule_id,
        created_at=at,
        cached_from=source["id"],
        input_tokens=None,
        output_tokens=None,
        ms=None,
        origin=kind,
        config_version=version,
    )
    # A reconstructed library record may not be used as evidence for a new send.
    if kind == "repair":
        row.update(cache_key="", recommend=None)
    fields = ",".join(row)
    params = ",".join("?" for _ in row)
    conn.execute(f"INSERT INTO relay_assessments ({fields}) VALUES ({params})", tuple(row.values()))
    if kind != "repair" and row["context_required"]:
        require_context(conn, item_id)
    hydrate_feedback(conn, row["owner"], item_id)
    return row


def reuse(conn, job, key, owner, now, cutoff, config_version):
    """Resolve the key and bind the result to this specific item and rule atomically."""
    j = conn.execute(
        """SELECT i.id,i.gid,i.payload,i.scoring_version FROM items i JOIN relay_evaluation_jobs j
             ON i.id=j.item_id AND i.gid=j.gid
           WHERE j.id=? AND j.owner=? AND j.cancel_generation=? AND j.stage=? AND j.rule_id=?
             AND j.item_id=? AND i.excluded=0 AND i.archived=0 AND i.at>?
             AND j.paused=0 AND j.lease_owner!='' AND j.lease_until>?
             AND j.status NOT IN ('cancelled','revoked','excluded','expired','review_only')""",
        (job["id"], owner, job["cancel_generation"], job["stage"], job["rule_id"], job["item_id"], cutoff, now),
    ).fetchone()
    if not j:
        return None
    source = conn.execute(
        f"""SELECT a.* FROM relay_assessments a JOIN items i ON a.item_id=i.id AND a.gid=i.gid
           WHERE a.owner=? AND a.gid=? AND a.stage=? AND a.cache_key=?
             AND a.cached_from='' AND a.status='completed' AND a.score IS NOT NULL
             AND a.rule_id NOT LIKE 'manual:%' AND a.origin NOT IN ('manual','repair')
             AND i.at>? AND i.excluded=0 {relay_correction.CACHE_SCOPE}
           ORDER BY a.created_at DESC,a.rowid DESC LIMIT 1""",
        (owner, j["gid"], job["stage"], key, cutoff),
    ).fetchone()
    if not source:
        return None
    latest = conn.execute(
        """SELECT * FROM relay_assessments WHERE owner=? AND item_id=? AND stage=? AND rule_id=?
           ORDER BY created_at DESC,rowid DESC LIMIT 1""",
        (owner, job["item_id"], job["stage"], job["rule_id"]),
    ).fetchone()
    if (
        latest
        and latest["status"] == "completed"
        and latest["origin"] not in ("manual", "repair")
        and latest["cache_key"] == key
        and (latest["id"] == source["id"] or latest["cached_from"] == source["id"])
    ):
        return latest
    return _clone(
        conn,
        source,
        item_id=j["id"],
        rule_id=job["rule_id"],
        at=now,
        kind=origin(job, dict(json.loads(j["payload"]), legacy_material=j["scoring_version"] < LIVE_SCORING_VERSION)),
        version=config_version,
    )


def _repair_missing(conn, owner, cutoff):
    """Restore V2.1 cache hits with matching scope, content and a prior successful
    source. Only completed routing decisions qualify, never queued or failed work.
    """
    items = conn.execute(
        """SELECT j.item_id,j.gid,j.model,j.config_version,j.updated_at,i.payload,
                  json_extract(i.payload,'$.fingerprint') AS fp
             FROM relay_evaluation_jobs j JOIN items i ON j.item_id=i.id AND i.gid=j.gid
            WHERE j.owner=? AND j.stage='intake' AND j.rule_id='' AND i.at>? AND i.excluded=0
              AND j.status IN ('intake_done','category_mismatch','intake_below','review_only')
              AND NOT EXISTS (SELECT 1 FROM relay_assessments a
                WHERE a.item_id=i.id AND a.owner=j.owner AND a.stage='intake')
              AND NOT EXISTS (SELECT 1 FROM attachments WHERE item_id=i.id)""",
        (owner, cutoff),
    ).fetchall()
    if not items:
        return
    sources = {}
    for row in conn.execute(
        f"""SELECT a.*,json_extract(i.payload,'$.fingerprint') AS fp
             FROM relay_assessments a JOIN items i ON i.id=a.item_id AND i.gid=a.gid
            WHERE a.owner=? AND a.stage='intake' AND a.status='completed' AND a.context_fp=''
              AND a.score IS NOT NULL AND a.cache_key!='' AND a.cached_from=''
              AND i.at>? AND i.excluded=0 {relay_correction.CACHE_SCOPE}
            ORDER BY a.created_at DESC,a.rowid DESC""",
        (owner, cutoff),
    ):
        src = dict(row)
        fp = src.pop("fp")
        sources.setdefault((src["gid"], fp, src["model"], src["config_version"]), []).append(src)
    for item in items:
        if not item["fp"]:
            continue
        matches = sources.get((item["gid"], item["fp"], item["model"], item["config_version"]), ())
        prior = next((s for s in matches if s["created_at"] <= item["updated_at"]), None)
        if prior:
            _clone(
                conn,
                prior,
                item_id=item["item_id"],
                rule_id="repair:library",
                at=item["updated_at"],
                kind="repair",
                version=prior["config_version"],
            )


def ensure_columns(conn):
    fields = {r["name"] for r in conn.execute("PRAGMA table_info(relay_assessments)")}
    for name, ddl in (
        ("cached_from", "TEXT NOT NULL DEFAULT ''"),
        ("origin", "TEXT NOT NULL DEFAULT 'live'"),
        ("preference_used", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if name not in fields:
            conn.execute(f"ALTER TABLE relay_assessments ADD COLUMN {name} {ddl}")


def migrate(conn, owner, cutoff):
    conn.execute("CREATE TABLE IF NOT EXISTS relay_ratings_upgrade(owner TEXT PRIMARY KEY)")
    if (
        not owner
        or not conn.execute("INSERT OR IGNORE INTO relay_ratings_upgrade VALUES (?)", (owner,)).rowcount
    ):
        return
    conn.execute(
        """UPDATE relay_assessments SET origin=CASE WHEN rule_id LIKE 'manual:%' THEN 'manual'
               WHEN legacy=1 OR item_id IN (SELECT id FROM items WHERE json_extract(payload,'$.historical')=1)
               THEN 'history' ELSE 'live' END WHERE owner=?""",
        (owner,),
    )
    _repair_missing(conn, owner, cutoff)
    for row in conn.execute(
        """SELECT DISTINCT f.item_id FROM relay_feedback f JOIN items i ON i.id=f.item_id AND i.gid=f.gid
           WHERE f.owner=? AND f.active=1 AND i.at>?""",
        (owner, cutoff),
    ).fetchall():
        hydrate_feedback(conn, owner, row["item_id"])
