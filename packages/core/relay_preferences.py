"""Personal aesthetic feedback & bounded example retrieval for Relay V2 (Part F).

No model calls are made to learn preferences. At most four examples are used,
including at most two per feedback type (<= 1000 chars total).
When source material expires after 72h, raw summary text is scrubbed while
preserving anonymous statistics, category corrections, and feedback signals.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
from itertools import pairwise

from .relay_delivery import active, available
from .relay_ratings import hydrate_feedback
from .relay_state import config
from .relay_v2 import CATEGORY_TO_PRIMARY, FEEDBACK_SIGNALS, LANE_CATEGORY, display_category

POSITIVE_SIGNALS = frozenset(("like", "top_tier"))
NEGATIVE_SIGNALS = frozenset(("dislike", "not_funny"))
MAX_PREF_CHARS = 1000


def _item_hash(owner: str, item_id: str) -> str:
    return hashlib.sha256(f"{owner}:{item_id}".encode()).hexdigest()[:24]


def _bigrams(value):
    text = "".join(value.casefold().split())
    return set(pairwise(text))


def _similarity(a, b):
    return len(a & b) / max(1, len(a | b))


@dataclass
class _Example:
    item_id: str
    primary: str
    summary: str
    line: str
    tags: set[str]
    words: set[tuple[str, str]]
    relevance: tuple[int, int, float, bool]
    disagreement: float


def _select(examples, *, balance):
    """Keep the closest match and, for intake votes, cover both known lanes."""
    balance = balance and len({e.primary for e in examples if e.primary}) > 1
    first = max(examples, key=lambda e: (balance and bool(e.primary), e.relevance))

    def other_lane(e):
        return balance and bool(e.primary) and e.primary != first.primary

    def complement(e):
        category, tags, text, _ = e.relevance
        overlap = max(_similarity(first.tags, e.tags), _similarity(first.words, e.words))
        value = (1 + tags + text + e.disagreement) * (1 - overlap)
        return other_lane(e), category, value, e.disagreement, e.relevance

    others = (e for e in examples if e.summary.casefold() != first.summary.casefold())
    second = max(others, key=complement, default=None)
    return first, second, second is not None and other_lane(second)


class RelayPreferences:
    def __init__(self, cache, *, clock=time.time, db=None, settings=None):
        self.cache = cache
        self.clock = clock
        self.db = db
        self.settings = settings

    def _authorized_ids(self, conn, gid, item_ids):
        """Check the source once and each distinct sender once per read snapshot."""
        if not item_ids or (self.db is None and self.settings is None):
            return set(item_ids)  # Standalone cache tests have no bot database.
        s = self.settings
        if self.db is None or s is None or not self.cache.owner or str(s.owner_qq) != self.cache.owner:
            return set()
        with closing(self.db.connect()) as main:
            main.execute("BEGIN")
            cfg = config(main, s)
            if not active(main, s, cfg, gid) or not cfg["v2"]["use_preferences"]:
                return set()
            src = cfg["sources"][gid]
            if not src.get("models"):
                return set()
            rows = conn.execute(
                """SELECT i.id,json_extract(i.payload,'$.uid') AS uid FROM items i
                   WHERE i.id IN (SELECT value FROM json_each(?)) AND i.gid=? AND i.excluded=0 AND i.at>?
                     AND (? OR (i.kind='forward' AND NOT EXISTS (SELECT 1 FROM images m WHERE m.item_id=i.id)
                       AND NOT EXISTS (SELECT 1 FROM json_each(i.payload,'$.nodes') n
                                       WHERE json_array_length(n.value,'$.images')>0)))
                     AND EXISTS (SELECT 1 FROM relay_feedback f WHERE f.owner=? AND f.item_id=i.id AND f.gid=i.gid
                       AND f.active=1 AND f.sample_summary!=''
                       AND (f.signal IN ('like','top_tier','dislike','not_funny') OR f.manual_score IS NOT NULL))""",
                (json.dumps(list(item_ids)), gid, self.clock() - 72 * 3600, bool(src.get("images")), self.cache.owner),
            ).fetchall()
            senders = {r["uid"] for r in rows if r["uid"]}
            permitted = {uid for uid in senders if available(main, s, gid, uid)}
            return {r["id"] for r in rows if r["uid"] in permitted}

    def examples_allowed(self, gid: str, selected_item_ids: Iterable[str]) -> bool:
        """Recheck the selected examples at the request boundary."""
        selected = set(selected_item_ids)
        if not selected:
            return True
        with self.cache._db() as conn:
            return self._authorized_ids(conn, str(gid), selected) == selected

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
        recent_batch: str | None = None,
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
            if recent_batch is not None:
                from .relay_recent import latest_batch
                from .relay_state import require

                current = latest_batch(conn, owner, recent=True)
                require(current and current["id"] == recent_batch, "重审批次已更新，请刷新。", 409)
                row = conn.execute(
                    """INSERT INTO relay_recent_votes(feedback_id,owner,batch,item_id)
                       SELECT ?,h.owner,h.batch,h.item_id FROM relay_comparison_items h JOIN items i ON h.item_id=i.id
                       WHERE h.owner=? AND h.batch=? AND h.item_id=? AND h.status='completed'
                         AND i.gid=? AND i.excluded=0 AND i.archived=0 AND i.at>?""",
                    (fid, owner, recent_batch, item_id, str(gid), now - 72 * 3600),
                )
                require(row.rowcount == 1, "重审素材已变化，请刷新。", 409)
            else:
                # The model may have finished between the initial UI read and this write.
                hydrate_feedback(conn, owner, item_id)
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
        categories: list[str] | None = None,
        tags: list[str] | None = None,
        descriptions: list[str] | None = None,
        lane: str = "",
        gid: str = "",
        exclude_item_ids: Iterable[str] = (),
        selected_item_ids: list[str] | None = None,
    ) -> str:
        """Only recent, same-source, active owner evidence belongs in a prompt."""
        targets = {c for c in [category, *(categories or [])] if c}
        primaries = {display_category(c) for c in targets}
        tag_set = {str(t).strip().casefold() for t in (tags or []) if str(t).strip()}
        words = _bigrams(" ".join(descriptions or []))
        # Bound the candidate pool by item, not by row. A score written much
        # earlier than a vote must not fall off the end of a page of feedback.
        by_item = {}
        with self.cache._db() as conn:
            rows = conn.execute(
                """WITH eligible AS (
                       SELECT f.rowid AS seq,f.updated_at,f.item_id,f.category,f.signal,f.manual_score,
                              f.tags,f.sample_summary,f.intake_score,f.outbound_score,
                              coalesce(nullif(c.corrected_category,''),f.corrected_category) AS corrected_category
                         FROM relay_feedback f JOIN items i ON i.id=f.item_id AND i.gid=f.gid
                         LEFT JOIN relay_feedback c ON c.owner=f.owner AND c.item_id=f.item_id AND c.gid=f.gid
                           AND c.active=1 AND c.signal='wrong_category'
                        WHERE f.owner=? AND f.active=1 AND f.gid=? AND i.excluded=0 AND i.at>?
                          AND (f.signal IN ('like','top_tier','dislike','not_funny') OR f.manual_score IS NOT NULL)
                          AND f.item_id NOT IN (SELECT value FROM json_each(?))
                   ), recent AS (
                       SELECT item_id FROM eligible GROUP BY item_id HAVING max(sample_summary)!=''
                       ORDER BY max(updated_at) DESC,max(seq) DESC LIMIT 200
                   )
                   SELECT * FROM eligible JOIN recent USING(item_id) ORDER BY updated_at DESC,seq DESC""",
                (self.cache.owner, str(gid or ""), self.clock() - 72 * 3600, json.dumps(list(exclude_item_ids))),
            )
            for row in rows:
                by_item.setdefault(row["item_id"], []).append(row)
            allowed = self._authorized_ids(conn, str(gid), by_item)

        groups = {"喜欢": [], "不喜欢": [], "人工": []}
        for item_id, records in by_item.items():
            if item_id not in allowed:
                continue
            # A vote and an independent score can arrive in either order. Resolve
            # them before ranking so the same item never takes two slots.
            sample = next((r for r in records if r["sample_summary"].strip()), None)
            if not sample:
                continue
            correction = next((r["corrected_category"] for r in records if r["corrected_category"]), "")
            cat = correction or next((r["category"] for r in records if r["category"]), "")
            primary = display_category(cat)
            if lane and primary != LANE_CATEGORY.get(lane):
                continue
            vote = next((r for r in records if r["signal"] in POSITIVE_SIGNALS | NEGATIVE_SIGNALS), None)
            manual = next((r["manual_score"] for r in records if r["manual_score"] is not None), None)
            signal = vote["signal"] if vote else ""
            label = "人工"
            if vote:
                label = "喜欢" if signal in POSITIVE_SIGNALS else "不喜欢"
            # Old scores only rank potential counterexamples, never supply labels.
            source = vote or records[0]
            old = source["outbound_score" if lane else "intake_score"]
            if old is None:
                old = source["intake_score" if lane else "outbound_score"]
            disagreement = 0
            if old is not None:
                if vote:
                    disagreement = (100 - old if signal in POSITIVE_SIGNALS else old) / 100
                else:
                    disagreement = abs(old - manual) / 100

            desc = " ".join(sample["sample_summary"].split())[:80]
            sample_tags = {t.casefold() for t in json.loads(sample["tags"] or "[]")}
            sample_words = _bigrams(desc)
            related = 2 if cat in targets else int(primary in primaries)
            relevance = (related, len(tag_set & sample_tags), _similarity(words, sample_words), signal == "top_tier")
            prefix = label if vote else f"人工{manual}分"
            if primary:
                prefix += f"[{primary}]"
            suffix = f"（人工{manual}分）" if vote and manual is not None else ""
            line = f"- {prefix} {desc}{suffix}"
            groups[label].append(
                _Example(item_id, primary, desc, line, sample_tags, sample_words, relevance, disagreement)
            )

        # A standalone score may occupy an existing slot, never expand a prompt
        # beyond the original four examples. Keep at least one of each kind.
        chosen, extras = [], []
        for label, group in groups.items():
            if not group:
                continue
            first, second, covers_other = _select(group, balance=not lane and label != "人工")
            chosen.append(first)
            if second:
                extras.append(((covers_other, second.relevance, second.disagreement), second))
        extras.sort(key=lambda pair: pair[0], reverse=True)
        selected = (chosen + [e for _, e in extras])[:4]
        if selected_item_ids is not None:
            selected_item_ids[:] = [e.item_id for e in selected]
        return "\n".join(e.line for e in selected)[:MAX_PREF_CHARS]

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
        rows = [dict(r, category=display_category(r["category"]),
                     corrected_category=display_category(r["corrected_category"])) for r in rows]
        by_cat: dict[str, dict] = {}
        intake_diffs, outbound_diffs = [], []
        corrections: dict[str, int] = {}
        totals = {"positive": 0, "negative": 0, "top_tier": 0, "manual_scored": 0, "wrong_category": 0, "needs_context": 0, "excluded": 0}
        corrected = {r["item_id"]: r["corrected_category"] for r in rows if r["item_id"] and r["corrected_category"]}
        for r in rows:
            cat = corrected.get(r["item_id"]) or r["corrected_category"] or r["category"]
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
                if r["category"] and r["corrected_category"] and r["category"] != r["corrected_category"]:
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
            if not b["category"]:
                continue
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
            "with_category": sum(bool(r["corrected_category"] or r["category"]) for r in rows),
            "with_intake_score": sum(r["intake_score"] is not None for r in rows),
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
