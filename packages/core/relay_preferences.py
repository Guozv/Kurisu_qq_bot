"""Personal aesthetic feedback & bounded example retrieval for Relay V2 (Part F).

No model calls are made to learn preferences. Uses category stats and at most
2 positive + 2 negative historical examples (<= 1000 Chinese chars total).
When source material expires after 72h, raw summary text is scrubbed while
preserving anonymous statistics, category corrections, and feedback signals.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time

from .relay_v2 import CATEGORY_TO_PRIMARY, FEEDBACK_SIGNALS

POSITIVE_SIGNALS = frozenset(("like", "top_tier"))
NEGATIVE_SIGNALS = frozenset(("dislike", "not_funny"))
MAX_PREF_CHARS = 1000


def _item_hash(owner: str, item_id: str) -> str:
    return hashlib.sha256(f"{owner}:{item_id}".encode()).hexdigest()[:24]


class RelayPreferences:
    def __init__(self, cache, *, clock=time.time):
        self.cache = cache
        self.clock = clock

    def record(
        self,
        *,
        item_id: str,
        gid: str,
        signal: str,
        category: str = "",
        corrected_category: str = "",
        manual_score: int | None = None,
        note: str = "",
        tags: list[str] | None = None,
        intake_score: int | None = None,
        outbound_score: int | None = None,
        sample_summary: str = "",
    ) -> dict:
        if signal not in FEEDBACK_SIGNALS:
            raise ValueError("invalid feedback signal")
        if corrected_category and corrected_category not in CATEGORY_TO_PRIMARY:
            raise ValueError("invalid corrected_category")
        if manual_score is not None and (type(manual_score) is not int or not 0 <= manual_score <= 100):
            raise ValueError("manual_score must be an integer 0..100")
        if signal == "manual_score" and manual_score is None:
            raise ValueError("manual_score required")
        if signal == "wrong_category" and not corrected_category:
            raise ValueError("corrected_category required")
        owner = self.cache.owner
        now = self.clock()
        ihash = _item_hash(owner, item_id)
        diff = (
            (outbound_score - manual_score)
            if (outbound_score is not None and manual_score is not None)
            else ((intake_score - manual_score) if (intake_score is not None and manual_score is not None) else None)
        )
        clean_tags = [str(t).strip()[:24] for t in (tags or []) if str(t).strip()][:5]
        clean_summary = str(sample_summary or "").strip()[:120]
        clean_note = str(note or "").strip()[:100]
        fid = secrets.token_hex(10)
        with self.cache._db(write=True) as conn:
            # Replace prior active record of the same signal family for idempotency per item.
            if signal in ("like", "dislike", "top_tier", "not_funny"):
                conn.execute(
                    "UPDATE relay_feedback SET active=0, updated_at=? "
                    "WHERE owner=? AND item_id_hash=? AND signal IN ('like','dislike','top_tier','not_funny') AND active=1",
                    (now, owner, ihash),
                )
            elif signal in ("manual_score", "wrong_category", "needs_context", "exclude"):
                conn.execute(
                    "UPDATE relay_feedback SET active=0, updated_at=? "
                    "WHERE owner=? AND item_id_hash=? AND signal=? AND active=1",
                    (now, owner, ihash, signal),
                )
            conn.execute(
                """INSERT INTO relay_feedback(
                    id,item_id_hash,item_id,owner,gid,category,corrected_category,signal,
                    manual_score,note,tags,intake_score,outbound_score,model_diff,
                    sample_summary,active,created_at,updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)""",
                (
                    fid,
                    ihash,
                    item_id,
                    owner,
                    str(gid),
                    str(category or ""),
                    str(corrected_category or ""),
                    signal,
                    manual_score,
                    clean_note,
                    json.dumps(clean_tags, ensure_ascii=False, separators=(",", ":")),
                    intake_score,
                    outbound_score,
                    diff,
                    clean_summary,
                    now,
                    now,
                ),
            )
            if signal == "exclude":
                conn.execute("UPDATE items SET excluded=1 WHERE id=?", (item_id,))
        return {"id": fid, "signal": signal, "manual_score": manual_score, "corrected_category": corrected_category}

    def remove(self, feedback_id: str) -> bool:
        with self.cache._db(write=True) as conn:
            return bool(
                conn.execute(
                    "UPDATE relay_feedback SET active=0, updated_at=? WHERE id=? AND owner=?",
                    (self.clock(), feedback_id, self.cache.owner),
                ).rowcount
            )

    def retrieve_examples(
        self,
        *,
        category: str = "",
        tags: list[str] | None = None,
        gid: str = "",
    ) -> str:
        """Return bounded preference context: at most 2 positive + 2 negative examples, <= 1000 chars."""
        owner = self.cache.owner
        target_primary = CATEGORY_TO_PRIMARY.get(category, "")
        tag_set = {str(t).strip().casefold() for t in (tags or []) if str(t).strip()}
        with self.cache._db() as conn:
            # Scope to this owner and avoid leaking samples from other groups when gid is set.
            rows = conn.execute(
                """SELECT category,corrected_category,signal,manual_score,note,tags,sample_summary,gid
                   FROM relay_feedback
                   WHERE owner=? AND active=1 AND (gid=? OR sample_summary='')
                     AND signal IN ('like','top_tier','dislike','not_funny','wrong_category')
                   ORDER BY updated_at DESC LIMIT 80""",
                (owner, str(gid or "")),
            ).fetchall()

        def rank(row):
            r_cat = row["corrected_category"] or row["category"]
            r_primary = CATEGORY_TO_PRIMARY.get(r_cat, "")
            same_cat = 2 if (category and r_cat == category) else (1 if (target_primary and r_primary == target_primary) else 0)
            r_tags = {t.casefold() for t in json.loads(row["tags"] or "[]")}
            overlap = len(tag_set & r_tags)
            strong = 1 if row["signal"] == "top_tier" else 0
            has_text = 1 if (row["sample_summary"] or row["note"]) else 0
            return (has_text, same_cat, overlap, strong)

        positives, negatives = [], []
        for row in rows:
            if row["signal"] in POSITIVE_SIGNALS:
                positives.append(row)
            elif row["signal"] in NEGATIVE_SIGNALS:
                negatives.append(row)
        positives.sort(key=rank, reverse=True)
        negatives.sort(key=rank, reverse=True)

        lines = []
        stats = self.summary(gid=gid).get("by_category", [])
        if stats:
            top = stats[:4]
            stat_text = "；".join(
                f"{s['category']}:喜欢{s['positive']}/不喜欢{s['negative']}"
                for s in top
                if s["positive"] or s["negative"]
            )
            if stat_text:
                lines.append(f"主人偏好统计：{stat_text}")

        def format_example(row, label):
            cat = row["corrected_category"] or row["category"] or "未分类"
            desc = (row["sample_summary"] or row["note"] or "").strip()[:80]
            if row["manual_score"] is not None:
                desc = f"{desc}（人工{row['manual_score']}分）".strip()
            if not desc:
                return None
            return f"- {label}[{cat}] {desc}"

        for row in positives[:2]:
            line = format_example(row, "喜欢")
            if line:
                lines.append(line)
        for row in negatives[:2]:
            line = format_example(row, "不喜欢")
            if line:
                lines.append(line)

        text = "\n".join(lines).strip()
        if len(text) > MAX_PREF_CHARS:
            text = text[: MAX_PREF_CHARS - 1] + "…"
        return text

    def summary(self, *, gid: str = "") -> dict:
        owner = self.cache.owner
        where = "WHERE owner=? AND active=1"
        args: list = [owner]
        if gid:
            where += " AND gid=?"
            args.append(str(gid))
        with self.cache._db() as conn:
            rows = conn.execute(
                f"""SELECT id,item_id,gid,category,corrected_category,signal,manual_score,note,
                           intake_score,outbound_score,model_diff,updated_at
                    FROM relay_feedback {where} ORDER BY updated_at DESC LIMIT 200""",
                args,
            ).fetchall()
        by_cat: dict[str, dict] = {}
        intake_diffs, outbound_diffs = [], []
        corrections: dict[str, int] = {}
        totals = {"positive": 0, "negative": 0, "top_tier": 0, "manual_scored": 0, "wrong_category": 0, "needs_context": 0, "excluded": 0}
        for r in rows:
            cat = r["corrected_category"] or r["category"] or "未分类"
            bucket = by_cat.setdefault(
                cat,
                {"category": cat, "positive": 0, "negative": 0, "manual_count": 0, "manual_sum": 0},
            )
            sig = r["signal"]
            if sig in POSITIVE_SIGNALS:
                bucket["positive"] += 1
                totals["positive"] += 1
                if sig == "top_tier":
                    totals["top_tier"] += 1
            elif sig in NEGATIVE_SIGNALS:
                bucket["negative"] += 1
                totals["negative"] += 1
            elif sig == "wrong_category":
                totals["wrong_category"] += 1
                if r["category"] and r["corrected_category"]:
                    k = f"{r['category']} → {r['corrected_category']}"
                    corrections[k] = corrections.get(k, 0) + 1
            elif sig == "needs_context":
                totals["needs_context"] += 1
            elif sig == "exclude":
                totals["excluded"] += 1
            if r["manual_score"] is not None:
                totals["manual_scored"] += 1
                bucket["manual_count"] += 1
                bucket["manual_sum"] += r["manual_score"]
                if r["intake_score"] is not None:
                    intake_diffs.append(abs(r["intake_score"] - r["manual_score"]))
                if r["outbound_score"] is not None:
                    outbound_diffs.append(abs(r["outbound_score"] - r["manual_score"]))
        cat_rows = []
        for b in by_cat.values():
            total = b["positive"] + b["negative"]
            cat_rows.append(
                {
                    "category": b["category"],
                    "positive": b["positive"],
                    "negative": b["negative"],
                    "like_rate": round(100.0 * b["positive"] / total, 1) if total else None,
                    "manual_avg": round(b["manual_sum"] / b["manual_count"], 1) if b["manual_count"] else None,
                }
            )
        cat_rows.sort(key=lambda x: -(x["positive"] + x["negative"]))
        return {
            "total": len(rows),
            "totals": totals,
            "by_category": cat_rows,
            "intake_mae": round(sum(intake_diffs) / len(intake_diffs), 1) if intake_diffs else None,
            "outbound_mae": round(sum(outbound_diffs) / len(outbound_diffs), 1) if outbound_diffs else None,
            "corrections": [
                {"pair": k, "count": v} for k, v in sorted(corrections.items(), key=lambda kv: -kv[1])[:10]
            ],
            "recent": [
                {
                    "id": r["id"],
                    "item_id": r["item_id"],
                    "gid": r["gid"],
                    "category": r["category"],
                    "corrected_category": r["corrected_category"],
                    "signal": r["signal"],
                    "manual_score": r["manual_score"],
                    "note": r["note"],
                    "at": r["updated_at"],
                }
                for r in rows[:30]
            ],
        }
