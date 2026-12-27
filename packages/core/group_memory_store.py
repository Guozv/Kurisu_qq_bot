"""Scoped long-term group memory storage and local hybrid keyword search."""
from __future__ import annotations

import json
import re
import time
from collections import Counter
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo

from packages.core.group_context import suspect_summary
from packages.core.memory_privacy import redact_list, redact_privacy, safe_display_name

CATEGORIES = ("event", "decision", "meme", "discussion", "knowledge")
CATEGORY_SET = frozenset(CATEGORIES)
CATEGORY_LABELS = {
    "event": "事件",
    "decision": "约定决定",
    "meme": "群内老梗",
    "discussion": "专题讨论",
    "knowledge": "群内共识",
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS group_long_term_memories (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 bot INTEGER NOT NULL,
 gid INTEGER NOT NULL,
 topic TEXT NOT NULL,
 category TEXT NOT NULL,
 summary TEXT NOT NULL,
 keywords_json TEXT NOT NULL DEFAULT '[]',
 speakers_json TEXT NOT NULL DEFAULT '[]',
 speaker_names_json TEXT NOT NULL DEFAULT '[]',
 start_at REAL NOT NULL,
 end_at REAL NOT NULL,
 created_at REAL NOT NULL,
 updated_at REAL NOT NULL,
 epoch INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_group_ltm_scope ON group_long_term_memories(bot, gid, updated_at DESC);
CREATE TABLE IF NOT EXISTS group_long_term_meta (
 bot INTEGER NOT NULL,
 gid INTEGER NOT NULL,
 epoch INTEGER NOT NULL DEFAULT 0,
 revision INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(bot, gid)
);
"""
_CJK_RE = re.compile(r"[\u3400-\u9fff]+")
_ALNUM_RE = re.compile(r"[a-z0-9][a-z0-9._+-]*")
_CLAUSE_SPLIT_RE = re.compile(r"[。；;]+")
_MERGE_WINDOW_SECONDS = 7 * 86400
_MAX_TOPIC_LEN = 60
_MAX_SUMMARY_LEN = 360
_MAX_KEYWORDS = 12
_MAX_NAMES = 12
_DEFAULT_TZ = "Asia/Shanghai"


def _clean_text(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value.replace("\x00", "").split()).strip()
    return text[:limit]


def _merge_summaries(old_summary: str, new_summary: str, limit: int = _MAX_SUMMARY_LEN) -> str:
    old_clean = _clean_text(old_summary, limit)
    new_clean = _clean_text(new_summary, limit)
    if not old_clean:
        return new_clean
    if not new_clean:
        return old_clean
    if old_clean in new_clean:
        return new_clean[:limit]
    if new_clean in old_clean:
        return old_clean[:limit]
    clauses: list[str] = []
    seen: set[str] = set()
    for part in (*_CLAUSE_SPLIT_RE.split(old_clean), *_CLAUSE_SPLIT_RE.split(new_clean)):
        seg = part.strip()
        if not seg:
            continue
        key = seg.casefold()
        if key in seen:
            continue
        seen.add(key)
        clauses.append(seg)
    combined = "；".join(clauses)
    if len(combined) <= limit:
        return combined
    # Preserve both historical context and the latest update within the budget.
    old_budget = max(40, limit // 2 - 1)
    new_budget = max(40, limit - old_budget - 1)
    return f"{old_clean[:old_budget]}；{new_clean[-new_budget:]}"[:limit]


def _terms(text: str) -> set[str]:
    lowered = text.casefold()
    result: set[str] = set()
    for part in lowered.split():
        if len(part) >= 2:
            result.add(part)
    for token in _ALNUM_RE.findall(lowered):
        if len(token) >= 2:
            result.add(token)
    for block in _CJK_RE.findall(lowered):
        if len(block) == 1:
            continue
        if len(block) == 2:
            result.add(block)
        else:
            for i in range(len(block) - 1):
                result.add(block[i : i + 2])
    return result


def _format_time_range(start_at: float, end_at: float, tz_name: str = _DEFAULT_TZ) -> str:
    zone = ZoneInfo(tz_name or _DEFAULT_TZ)
    s_dt = datetime.fromtimestamp(start_at, tz=zone)
    e_dt = datetime.fromtimestamp(end_at, tz=zone)
    if s_dt.date() == e_dt.date():
        if s_dt.strftime("%H:%M") == e_dt.strftime("%H:%M"):
            return s_dt.strftime("%Y-%m-%d %H:%M")
        return f"{s_dt.strftime('%Y-%m-%d %H:%M')} ~ {e_dt.strftime('%H:%M')}"
    return f"{s_dt.strftime('%Y-%m-%d %H:%M')} ~ {e_dt.strftime('%Y-%m-%d %H:%M')}"


def _safe_names(values: object, *, known_ids=(), limit: int = _MAX_NAMES, item_len: int = 40) -> list[str]:
    if not isinstance(values, (list, tuple, set)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in values:
        item = safe_display_name(raw, known_ids=known_ids, limit=item_len)
        if not item:
            continue
        key = item.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
        if limit > 0 and len(out) >= limit:
            break
    return out


def _unique_ints(values: object, limit: int | None = None) -> list[int]:
    if not isinstance(values, (list, tuple, set)):
        return []
    out: list[int] = []
    seen: set[int] = set()
    for raw in values:
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            continue
        if raw in seen:
            continue
        seen.add(raw)
        out.append(raw)
        if limit is not None and len(out) >= limit:
            break
    return out


class GroupMemoryStore:
    """Stores distilled long-term group memories for on-demand tool retrieval."""

    def __init__(self, settings, db, *, clock=time.time):
        self.settings = settings
        self.db = db
        self.clock = clock
        self.bot = int(settings.bot_qq)
        self.timezone = "Asia/Shanghai"
        db.execute_script(SCHEMA)
        with self.db.transaction() as conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(group_long_term_meta)").fetchall()}
            if "revision" not in cols:
                conn.execute("ALTER TABLE group_long_term_meta ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")

    @property
    def max_items(self) -> int:
        return int(getattr(self.settings, "group_long_term_memory_max_items", 500))

    def _base_known_ids(self, gid: int, speakers: list[int]) -> tuple[int, ...]:
        owner_qq = int(getattr(self.settings, "owner_qq", 0) or 0)
        return tuple({int(gid), self.bot, owner_qq, *speakers} - {0})

    def get_epoch(self, gid: int, *, conn=None) -> int:
        if conn is None:
            with closing(self.db.connect()) as connection:
                return self.get_epoch(gid, conn=connection)
        row = conn.execute(
            "SELECT epoch FROM group_long_term_meta WHERE bot=? AND gid=?",
            (self.bot, int(gid)),
        ).fetchone()
        return int(row[0]) if row else 0

    def _bump_epoch(self, gid: int, conn) -> None:
        conn.execute(
            "INSERT INTO group_long_term_meta(bot,gid,epoch,revision) VALUES(?,?,1,1) "
            "ON CONFLICT(bot,gid) DO UPDATE SET epoch=epoch+1,revision=revision+1",
            (self.bot, int(gid)),
        )

    def get_revision(self, gid: int, *, conn=None) -> int:
        if conn is None:
            with closing(self.db.connect()) as connection:
                return self.get_revision(gid, conn=connection)
        row = conn.execute(
            "SELECT revision FROM group_long_term_meta WHERE bot=? AND gid=?",
            (self.bot, int(gid)),
        ).fetchone()
        return int(row[0]) if row else 0

    def _bump_revision(self, gid: int, conn) -> None:
        conn.execute(
            "INSERT INTO group_long_term_meta(bot,gid,epoch,revision) VALUES(?,?,0,1) "
            "ON CONFLICT(bot,gid) DO UPDATE SET revision=revision+1",
            (self.bot, int(gid)),
        )

    def has_memories(self, gid: int) -> bool:
        with closing(self.db.connect()) as conn:
            row = conn.execute(
                "SELECT 1 FROM group_long_term_memories WHERE bot=? AND gid=? LIMIT 1",
                (self.bot, int(gid)),
            ).fetchone()
            return row is not None

    def _public_row(self, row) -> dict:
        speakers = _unique_ints(json.loads(row["speakers_json"] or "[]"))
        known_ids = self._base_known_ids(int(row["gid"]), speakers)
        topic = redact_privacy(row["topic"], known_ids=known_ids, limit=_MAX_TOPIC_LEN)
        summary = redact_privacy(row["summary"], known_ids=known_ids, limit=_MAX_SUMMARY_LEN)
        keywords = redact_list(json.loads(row["keywords_json"] or "[]"), known_ids=known_ids, limit=_MAX_KEYWORDS, item_len=32)
        names = _safe_names(json.loads(row["speaker_names_json"] or "[]"), known_ids=known_ids, limit=6, item_len=40)
        cat = row["category"] if row["category"] in CATEGORY_SET else "discussion"
        return {
            "id": int(row["id"]),
            "topic": topic,
            "category": cat,
            "category_label": CATEGORY_LABELS[cat],
            "summary": summary,
            "keywords": keywords,
            "participants": names,
            "time_range": _format_time_range(row["start_at"], row["end_at"], self.timezone),
            "start_at": row["start_at"],
            "end_at": row["end_at"],
            "updated_at": row["updated_at"],
        }

    def upsert_memories(
        self,
        gid: int,
        entries: list[dict],
        *,
        epoch: int = 0,
        expected_epoch: int | None = None,
        conn=None,
    ) -> int:
        if conn is None:
            with self.db.transaction() as tx:
                return self.upsert_memories(gid, entries, epoch=epoch, expected_epoch=expected_epoch, conn=tx)
        gid = int(gid)
        if expected_epoch is not None and self.get_epoch(gid, conn=conn) != int(expected_epoch):
            return 0
        now = self.clock()
        saved = 0
        for raw in entries or ():
            if not isinstance(raw, dict):
                continue
            speakers = _unique_ints(raw.get("speakers"), limit=None)
            known_ids = self._base_known_ids(gid, speakers)
            topic = redact_privacy(raw.get("topic"), known_ids=known_ids, limit=_MAX_TOPIC_LEN)
            summary = redact_privacy(raw.get("summary"), known_ids=known_ids, limit=_MAX_SUMMARY_LEN)
            if not topic or not summary or suspect_summary(topic) or suspect_summary(summary):
                continue
            cat = str(raw.get("category") or "discussion").strip().casefold()
            if cat not in CATEGORY_SET:
                cat = "discussion"
            keywords = redact_list(raw.get("keywords"), known_ids=known_ids, limit=_MAX_KEYWORDS, item_len=32)
            speaker_names = _safe_names(raw.get("speaker_names"), known_ids=known_ids, limit=_MAX_NAMES, item_len=40)
            start_at = raw.get("start_at")
            end_at = raw.get("end_at")
            start_at = float(start_at) if isinstance(start_at, (int, float)) and not isinstance(start_at, bool) and start_at > 0 else now
            end_at = float(end_at) if isinstance(end_at, (int, float)) and not isinstance(end_at, bool) and end_at > 0 else start_at
            if end_at < start_at:
                start_at, end_at = end_at, start_at

            # Merge into an existing exact-topic entry within the last 7 days.
            recent_rows = conn.execute(
                "SELECT * FROM group_long_term_memories WHERE bot=? AND gid=? AND end_at>=? ORDER BY updated_at DESC",
                (self.bot, gid, now - _MERGE_WINDOW_SECONDS),
            ).fetchall()
            t_key = topic.casefold()
            existing = next((r for r in recent_rows if r["topic"].casefold() == t_key), None)
            if existing is not None:
                merged_speakers = _unique_ints(
                    [*json.loads(existing["speakers_json"] or "[]"), *speakers],
                    limit=None,
                )
                merged_known = self._base_known_ids(gid, merged_speakers)
                merged_keywords = redact_list(
                    [*json.loads(existing["keywords_json"] or "[]"), *keywords],
                    known_ids=merged_known,
                    limit=_MAX_KEYWORDS,
                    item_len=32,
                )
                merged_names = _safe_names(
                    [*json.loads(existing["speaker_names_json"] or "[]"), *speaker_names],
                    known_ids=merged_known,
                    limit=_MAX_NAMES,
                    item_len=40,
                )
                old_summary = redact_privacy(existing["summary"], known_ids=merged_known, limit=_MAX_SUMMARY_LEN)
                merged_summary = _merge_summaries(old_summary, summary, limit=_MAX_SUMMARY_LEN)
                conn.execute(
                    "UPDATE group_long_term_memories SET category=?,summary=?,keywords_json=?,speakers_json=?,"
                    "speaker_names_json=?,start_at=?,end_at=?,updated_at=?,epoch=? WHERE id=? AND bot=? AND gid=?",
                    (
                        existing["category"] if cat == "discussion" and existing["category"] != "discussion" else cat,
                        merged_summary,
                        json.dumps(merged_keywords, ensure_ascii=False),
                        json.dumps(merged_speakers),
                        json.dumps(merged_names, ensure_ascii=False),
                        min(float(existing["start_at"]), start_at),
                        max(float(existing["end_at"]), end_at),
                        now,
                        int(epoch),
                        int(existing["id"]),
                        self.bot,
                        gid,
                    ),
                )
            else:
                conn.execute(
                    "INSERT INTO group_long_term_memories"
                    "(bot,gid,topic,category,summary,keywords_json,speakers_json,speaker_names_json,"
                    "start_at,end_at,created_at,updated_at,epoch) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        self.bot,
                        gid,
                        topic,
                        cat,
                        summary,
                        json.dumps(keywords, ensure_ascii=False),
                        json.dumps(speakers),
                        json.dumps(speaker_names, ensure_ascii=False),
                        start_at,
                        end_at,
                        now,
                        now,
                        int(epoch),
                    ),
                )
            saved += 1

        self._enforce_cap(gid, conn)
        if saved > 0:
            self._bump_revision(gid, conn)
        return saved

    def _enforce_cap(self, gid: int, conn) -> None:
        cap = self.max_items
        total = conn.execute(
            "SELECT COUNT(*) FROM group_long_term_memories WHERE bot=? AND gid=?",
            (self.bot, gid),
        ).fetchone()[0]
        if total <= cap:
            return
        excess = total - cap
        victims = conn.execute(
            "SELECT id FROM group_long_term_memories WHERE bot=? AND gid=? "
            "ORDER BY CASE WHEN category='discussion' THEN 0 ELSE 1 END, updated_at ASC, id ASC LIMIT ?",
            (self.bot, gid, excess),
        ).fetchall()
        for row in victims:
            conn.execute("DELETE FROM group_long_term_memories WHERE id=? AND bot=? AND gid=?", (row[0], self.bot, gid))

    def search(
        self,
        gid: int,
        query: str,
        *,
        days: int | None = None,
        category: str | None = None,
        limit: int = 5,
    ) -> list[dict]:
        gid = int(gid)
        q = _clean_text(query, 120)
        if not q:
            return []
        limit = max(1, min(8, int(limit)))
        cat = str(category).strip().casefold() if category else ""
        if cat and cat not in CATEGORY_SET:
            cat = ""
        now = self.clock()
        sql = "SELECT * FROM group_long_term_memories WHERE bot=? AND gid=?"
        params: list = [self.bot, gid]
        if days is not None:
            safe_days = max(1, min(365, int(days)))
            sql += " AND end_at>=?"
            params.append(now - safe_days * 86400)
        if cat:
            sql += " AND category=?"
            params.append(cat)
        with closing(self.db.connect()) as conn:
            rows = conn.execute(sql, params).fetchall()

        q_lower = q.casefold()
        q_terms = _terms(q_lower)
        scored: list[tuple[float, dict]] = []
        for row in rows:
            pub = self._public_row(row)
            summary = pub["summary"]
            topic = pub["topic"]
            if not summary or not topic or suspect_summary(summary) or suspect_summary(topic):
                continue
            topic_l = topic.casefold()
            summary_l = summary.casefold()
            kw_l = [str(k).casefold() for k in pub["keywords"]]
            name_l = [str(n).casefold() for n in pub["participants"]]

            score = 0.0
            if q_lower in topic_l:
                score += 10.0
            if q_lower in summary_l:
                score += 4.0
            if any(q_lower in k or k in q_lower for k in kw_l if k):
                score += 6.0
            if any(q_lower == n or q_lower in n for n in name_l if n):
                score += 5.0

            if q_terms:
                topic_terms = _terms(topic_l)
                summary_terms = _terms(summary_l)
                kw_terms = set().union(*(_terms(k) for k in kw_l)) if kw_l else set()
                name_terms = set().union(*(_terms(n) for n in name_l)) if name_l else set()
                score += 4.0 * len(q_terms & topic_terms)
                score += 3.0 * len(q_terms & kw_terms)
                score += 3.0 * len(q_terms & name_terms)
                score += 2.0 * len(q_terms & summary_terms)

            if score <= 0:
                continue
            age_days = max(0.0, (now - float(row["end_at"])) / 86400.0)
            recency_factor = 1.0 / (1.0 + age_days / 90.0)
            final_score = score * (0.75 + 0.25 * recency_factor)
            scored.append((final_score, pub))

        scored.sort(key=lambda item: (-item[0], -item[1]["end_at"], -item[1]["id"]))
        return [
            {
                "id": item["id"],
                "topic": item["topic"],
                "category": item["category"],
                "category_label": item["category_label"],
                "time_range": item["time_range"],
                "summary": item["summary"],
                "participants": item["participants"],
            }
            for _, item in scored[:limit]
        ]

    def source_counts(self, gid: int) -> Counter[int]:
        """Count distinct shared entries per source member, never by display name."""
        counts = Counter()
        with closing(self.db.connect()) as conn:
            for row in conn.execute(
                "SELECT speakers_json FROM group_long_term_memories WHERE bot=? AND gid=?", (self.bot, int(gid))
            ):
                counts.update(_unique_ints(json.loads(row[0] or "[]")))
        return counts

    def list_items(
        self, gid: int, *, query: str = "", category: str = "", offset: int = 0,
        limit: int = 30, member_id: int | None = None,
    ) -> dict:
        gid = int(gid)
        q = _clean_text(query, 80).casefold()
        cat = str(category or "").strip().casefold()
        if cat and cat not in CATEGORY_SET:
            cat = ""
        offset = max(0, int(offset))
        limit = max(1, min(100, int(limit)))
        sql = "SELECT * FROM group_long_term_memories WHERE bot=? AND gid=?"
        params: list = [self.bot, gid]
        if cat:
            sql += " AND category=?"
            params.append(cat)
        sql += " ORDER BY updated_at DESC, id DESC"
        with closing(self.db.connect()) as conn:
            rows = conn.execute(sql, params).fetchall()
        items = []
        for row in rows:
            # Provenance covers the contributing batches, including earlier
            # segments. The separate names list is only for display.
            if member_id is not None and member_id not in _unique_ints(json.loads(row["speakers_json"] or "[]")):
                continue
            pub = self._public_row(row)
            if q:
                haystack = " ".join([pub["topic"], pub["summary"], *pub["keywords"], *pub["participants"]]).casefold()
                if q not in haystack:
                    continue
            items.append(pub)
        return {"items": items[offset : offset + limit], "total": len(items), "max_items": self.max_items}

    def delete_item(self, gid: int, item_id: int) -> bool:
        gid, item_id = int(gid), int(item_id)
        with self.db.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM group_long_term_memories WHERE bot=? AND gid=? AND id=?",
                (self.bot, gid, item_id),
            )
            if cur.rowcount > 0:
                self._bump_revision(gid, conn)
                return True
            return False

    def reset_group(self, gid: int, *, conn=None) -> int:
        if conn is None:
            with self.db.transaction() as tx:
                return self.reset_group(gid, conn=tx)
        cur = conn.execute(
            "DELETE FROM group_long_term_memories WHERE bot=? AND gid=?",
            (self.bot, int(gid)),
        )
        self._bump_epoch(int(gid), conn)
        return cur.rowcount

    def reset_member(self, gid: int, uid: int, *, conn=None) -> int:
        if conn is None:
            with self.db.transaction() as tx:
                return self.reset_member(gid, uid, conn=tx)
        gid, uid = int(gid), int(uid)
        rows = conn.execute(
            "SELECT id, speakers_json FROM group_long_term_memories WHERE bot=? AND gid=?",
            (self.bot, gid),
        ).fetchall()
        removed = 0
        for row in rows:
            speakers = json.loads(row["speakers_json"] or "[]")
            if uid in speakers:
                conn.execute(
                    "DELETE FROM group_long_term_memories WHERE id=? AND bot=? AND gid=?",
                    (row["id"], self.bot, gid),
                )
                removed += 1
        self._bump_epoch(gid, conn)
        return removed
