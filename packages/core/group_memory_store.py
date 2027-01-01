"""Scoped long-term group memory storage and local hybrid keyword search."""
from __future__ import annotations

import json
import re
import time
from collections import Counter
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo

from . import memory_candidates, memory_conflicts, memory_events, memory_lifecycle, memory_ranking, memory_trace

from packages.core import group_memory_policy as policy
from packages.core.group_context import suspect_summary
from packages.core.memory_privacy import redact_list, redact_privacy, safe_display_name

CATEGORIES = ("fact", "event", "decision", "meme", "discussion", "knowledge")
CATEGORY_SET = frozenset(CATEGORIES)
CATEGORY_LABELS = {
    "fact": "事实",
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
CREATE TABLE IF NOT EXISTS group_long_term_versions (
 bot INTEGER NOT NULL, gid INTEGER NOT NULL,
 item_id INTEGER NOT NULL REFERENCES group_long_term_memories(id) ON DELETE CASCADE,
 version INTEGER NOT NULL, snapshot TEXT NOT NULL,
 PRIMARY KEY(bot, gid, item_id, version)
);
"""
# Apply the same incremental migration to empty databases and existing v1 stores.
_COLUMNS = {
    "status": "TEXT NOT NULL DEFAULT 'active'",
    "version": "INTEGER NOT NULL DEFAULT 1",
    "importance": "REAL NOT NULL DEFAULT 0.5",
    "confidence": "REAL NOT NULL DEFAULT 0.5",
    "expires_at": "REAL",
    "pinned": "INTEGER NOT NULL DEFAULT 0",
    "confirmed_at": "REAL NOT NULL DEFAULT 0",
    "last_accessed_at": "REAL",
    "access_count": "INTEGER NOT NULL DEFAULT 0",
    "support_count": "INTEGER NOT NULL DEFAULT 0",
    "evidence_ids_json": "TEXT NOT NULL DEFAULT '[]'",
    "source_segments_json": "TEXT NOT NULL DEFAULT '[]'",
    "evidence_speakers_json": "TEXT NOT NULL DEFAULT '[]'",
    "subjects_json": "TEXT NOT NULL DEFAULT '[]'",
    "direct_participants_json": "TEXT NOT NULL DEFAULT '[]'",
    "publisher": "INTEGER",
    "event_key": "TEXT NOT NULL DEFAULT ''",
    "event_json": "TEXT NOT NULL DEFAULT ''",
    "proofs_json": "TEXT NOT NULL DEFAULT '[]'",
    "origin": "TEXT NOT NULL DEFAULT 'legacy'",
    "conflict": "INTEGER NOT NULL DEFAULT 0",
    "conflict_until": "REAL",
    "parent_id": "INTEGER REFERENCES group_long_term_memories(id) ON DELETE CASCADE",
}
_RELATIONS = ("evidence_speakers", "subjects", "direct_participants")
_ACTIVE = "status='active' AND start_at<=? AND (expires_at IS NULL OR expires_at>?)"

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


def _pointers(values):
    if not isinstance(values, (list, tuple)):
        return []
    return list(dict.fromkeys(str(v) for v in values if type(v) in (str, int) and 0 < len(str(v)) <= 128))


def _same_subject(row, category, subjects, publisher):
    """A matching display name or shared batch must never merge two members' facts."""
    if "fact" not in (row["category"], category):
        return True
    if row["category"] != category:
        return False
    previous = set(_unique_ints(json.loads(row["subjects_json"])))
    if previous or subjects:
        return previous == set(subjects)
    return publisher is not None and publisher == row["publisher"]


class GroupMemoryStore:
    """Stores distilled long-term group memories for on-demand tool retrieval."""

    def __init__(self, settings, db, *, clock=time.time):
        self.settings = settings
        self.db = db
        self.clock = clock
        self.bot = int(settings.bot_qq)
        self.timezone = "Asia/Shanghai"
        db.execute_script(SCHEMA + memory_trace.SCHEMA)
        with self.db.transaction() as conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(group_long_term_meta)").fetchall()}
            if "revision" not in cols:
                conn.execute("ALTER TABLE group_long_term_meta ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")

            columns = {r[1] for r in conn.execute("PRAGMA table_info(group_long_term_memories)")}
            for name, definition in _COLUMNS.items():
                if name not in columns:
                    conn.execute(f"ALTER TABLE group_long_term_memories ADD COLUMN {name} {definition}")
            if "confirmed_at" not in columns:
                conn.execute("UPDATE group_long_term_memories SET confirmed_at=end_at")
            if "importance" not in columns:
                conn.executemany("UPDATE group_long_term_memories SET importance=? WHERE category=?",
                                 [(score, cat) for cat, score in policy.IMPORTANCE.items()])
            conn.execute("CREATE INDEX IF NOT EXISTS idx_group_ltm_parent ON group_long_term_memories(parent_id)")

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

    def availability(self, gid: int) -> tuple[bool, bool]:
        """Return active and historical availability from a single read snapshot."""
        now = self.clock()
        with closing(self.db.connect()) as conn:
            active, history = conn.execute(
                f"SELECT EXISTS(SELECT 1 FROM group_long_term_memories WHERE bot=? AND gid=? AND {_ACTIVE}),"
                " EXISTS(SELECT 1 FROM group_long_term_memories WHERE bot=? AND gid=?)",
                (self.bot, int(gid), now, now, self.bot, int(gid)),
            ).fetchone()
            return bool(active), bool(history)

    def has_memories(self, gid: int) -> bool:
        return self.availability(gid)[0]

    @staticmethod
    def is_related(row, uid: int) -> bool:
        # speakers_json intentionally includes bystanders for conservative erasure.
        return any(uid in _unique_ints(json.loads(row[field + "_json"])) for field in _RELATIONS)

    def _public_row(self, row) -> dict:
        speakers = _unique_ints(json.loads(row["speakers_json"] or "[]"))
        known_ids = self._base_known_ids(int(row["gid"]), speakers)
        topic = redact_privacy(row["topic"], known_ids=known_ids, limit=_MAX_TOPIC_LEN)
        summary = redact_privacy(row["summary"], known_ids=known_ids, limit=_MAX_SUMMARY_LEN)
        keywords = redact_list(json.loads(row["keywords_json"] or "[]"), known_ids=known_ids, limit=_MAX_KEYWORDS, item_len=32)
        names = _safe_names(json.loads(row["speaker_names_json"] or "[]"), known_ids=known_ids, limit=6, item_len=40)
        cat = row["category"] if row["category"] in CATEGORY_SET else "discussion"
        status = row["status"]
        if status == "active" and row["start_at"] > self.clock():
            status = "scheduled"
        if status != "invalid" and row["expires_at"] is not None and row["expires_at"] <= self.clock():
            status = "expired"
        conflict = bool(row["conflict"] and status in {"active", "pending"} and
                        (row["conflict_until"] is None or row["conflict_until"] > self.clock()))
        return {
            "id": int(row["id"]),
            "status": status,
            "version": row["version"],
            "pinned": bool(row["pinned"]),
            "conflict": conflict,
            "conflict_note": "待核对，存在分歧" if conflict else "",
            "parent_id": row["parent_id"],
            "importance": row["importance"],
            "confidence": row["confidence"],
            "origin": row["origin"] if row["origin"] in memory_lifecycle.ORIGINS else "legacy",
            "expires_at": row["expires_at"],
            "confirmed_at": row["confirmed_at"],
            "access_count": row["access_count"],
            "last_accessed_at": row["last_accessed_at"],
            "support_count": row["support_count"],
            "topic": topic,
            "category": cat,
            "category_label": CATEGORY_LABELS[cat],
            "event": memory_events.public(row,status,conflict),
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
            # A delayed claim with only an end timestamp must not acquire today's timestamp.
            start_at = policy.number(raw.get("start_at"), policy.number(raw.get("end_at"),now))
            end_at = policy.number(raw.get("end_at"), start_at)
            if not 0 < start_at < 253402214400:
                start_at = now
            if not 0 < end_at < 253402214400:
                end_at = start_at
            if end_at < start_at:
                start_at, end_at = end_at, start_at

            source_set = set(speakers)
            relations = {name: [uid for uid in _unique_ints(raw.get(name)) if uid in source_set and uid != self.bot]
                         for name in _RELATIONS}
            publisher = raw.get("publisher")
            if type(publisher) is not int or publisher not in relations["evidence_speakers"]:
                publisher = None
            key = redact_privacy(raw.get("event_key"), known_ids=known_ids, limit=80)
            correction = raw.get("correction") is True
            joke = raw.get("joke") is True or policy.is_joke(summary)
            if joke and cat != "meme":
                continue

            expiry = policy.number(raw.get("expires_at"), 0)
            evidence_ids = _pointers(raw.get("evidence_ids")) if relations["evidence_speakers"] else []
            segments = _pointers(raw.get("source_segments"))
            values = {
                "category": cat, "topic": topic, "summary": summary, "event_key": key,
                "keywords_json": json.dumps(keywords, ensure_ascii=False),
                "speaker_names_json": json.dumps(speaker_names, ensure_ascii=False),
                "speakers_json": json.dumps(speakers), "publisher": publisher,
                **{field + "_json": json.dumps(ids) for field, ids in relations.items()},
                "start_at": start_at, "end_at": end_at, "confirmed_at": min(now, end_at),
                "updated_at": now, "epoch": int(epoch), "expires_at": expiry if expiry > 0 else None,
                "confidence": policy.fraction(raw.get("confidence"), .75 if publisher else .55),
                "importance": policy.fraction(raw.get("importance"), policy.IMPORTANCE[cat]),
                "evidence_ids_json": json.dumps(evidence_ids),
                "source_segments_json": json.dumps(segments),
                "support_count": len(evidence_ids) or len(relations["evidence_speakers"]),
            }
            memory_lifecycle.initialize(values,raw)
            merge_window=365*86400 if cat=="meme" else _MERGE_WINDOW_SECONDS
            rows = conn.execute(
                "SELECT * FROM group_long_term_memories WHERE bot=? AND gid=? AND parent_id IS NULL "
                "AND (end_at>=? OR ?) ORDER BY end_at DESC, id DESC",
                (self.bot, gid, start_at - merge_window, correction),
            )
            uncertainty = raw.get("uncertainty") or ""
            event = (memory_events.extract(
                summary,topic,policy.number(raw.get("event_reference"),end_at),
                uncertainty=uncertainty,trusted=bool(publisher)
            ) if cat in memory_events.CATEGORIES else {})
            previous, ambiguous = memory_conflicts.select(
                rows,topic=topic,key=key,correction=correction,at=start_at,
                window=merge_window,event=event,
                match_subject=lambda r: _same_subject(r, cat, relations["subjects"], publisher))
            disputed = raw.get("conflict") is True or ambiguous
            memory_events.write(values,event)
            metric = "updated"
            if previous is None:
                if disputed or correction and not publisher:
                    values.update(status="pending", conflict=1)
                self._insert(conn, gid, values)
                metric = "disputed" if values.get("status") == "pending" else "new"
            elif previous["status"] == "invalid" or previous["end_at"] > end_at:
                # A late batch must never resurrect a superseded or invalidated decision.
                continue
            elif previous["category"] != "meme" and cat == "meme":
                continue
            else:
                owner = getattr(self.settings, "owner_qq", 0)
                authorized = publisher and publisher in (previous["publisher"], owner)
                adoption = (previous["status"]=="pending" and memory_events.load(previous).get("state")=="proposed"
                            and event.get("state")=="confirmed")
                replace = (correction or adoption) and authorized and not (joke or disputed or cat == "meme")
                conflict = (correction or disputed or previous["status"] == "pending" or
                            policy.possible_conflict(previous["summary"], summary) or
                            memory_events.conflict(previous,event,summary))
                combined = _unique_ints([*json.loads(previous["speakers_json"]), *speakers])
                values["speakers_json"] = json.dumps(combined)
                # Replaying the same edit must not create a new version. The same wording on
                # a different day ("改到明天") is a real calendar change, not a duplicate.
                identical_edit = (
                    replace and previous["status"] == "active" and not previous["conflict"]
                    and previous["summary"] == summary
                    and (not event.get("date") or event["date"] == memory_events.load(previous).get("date"))
                )
                if (not replace or identical_edit) and memory_lifecycle.duplicate(previous,values):
                    # Retain conservative erasure membership, never increase support or lifetime for echoes.
                    if len(combined)>len(json.loads(previous["speakers_json"])):
                        conn.execute("UPDATE group_long_term_memories SET speakers_json=? "
                                     "WHERE bot=? AND gid=? AND id=?",(values["speakers_json"],self.bot,gid,previous["id"]))
                    memory_candidates.count(conn,self.bot,gid,now,"duplicate")
                    continue
                known = self._base_known_ids(gid, combined)
                values["summary"] = redact_privacy(summary, known_ids=known, limit=_MAX_SUMMARY_LEN)
                values["event_key"] = previous["event_key"] or key
                expired = previous["expires_at"] is not None and previous["expires_at"] <= start_at
                renewed = (expired and not conflict and authorized and previous["summary"] == summary and
                           (values["expires_at"] is None or values["expires_at"] > now))
                if replace or renewed:
                    metric = "corrected" if replace else "updated"
                    memory_conflicts.fields(previous,values,event,preserve=True)
                    self._close_pending(conn, previous)
                    values.update(status="active", conflict=0, conflict_until=None, publisher=previous["publisher"] or publisher)
                    self._change(conn, previous, values)
                elif conflict and previous["summary"] != summary:
                    metric = "disputed"
                    memory_conflicts.fields(previous,values,event)
                    values.update(status="pending", conflict=1, parent_id=previous["id"])
                    # Never mix disputed evidence into confirmed identity or text fields.
                    pending = conn.execute(
                        "SELECT * FROM group_long_term_memories WHERE parent_id=? AND status='pending' AND summary=?",
                        (previous["id"], summary),
                    ).fetchone()
                    if pending:
                        self._change(conn, pending, values)
                    else:
                        self._insert(conn, gid, values)
                    self._change(conn, previous, {"speakers_json": values["speakers_json"],
                                                 **self._dispute_state(conn, previous["id"])})
                elif disputed or previous["status"]=="pending":
                    # Receiving an unverified duplicate must not upgrade an existing record.
                    continue
                else:
                    if event:
                        memory_events.write(values,event,previous=previous)
                    elif previous["event_json"]:
                        values["event_json"] = previous["event_json"]
                    for field, ids in relations.items():
                        column = field + "_json"
                        values[column] = json.dumps(_unique_ints([*json.loads(previous[column]), *ids]))
                    evidence_ids = _pointers([*json.loads(previous["evidence_ids_json"]), *evidence_ids])
                    segments = _pointers([*json.loads(previous["source_segments_json"]), *segments])
                    values.update(
                        evidence_ids_json=json.dumps(evidence_ids),
                        source_segments_json=json.dumps(segments),
                        topic=previous["topic"], publisher=previous["publisher"],
                        category=previous["category"] if cat == "discussion" else cat,
                        start_at=min(previous["start_at"], start_at),
                        summary=_merge_summaries(redact_privacy(previous["summary"], known_ids=known),
                                                 values["summary"]),
                        keywords_json=json.dumps(redact_list([*json.loads(previous["keywords_json"]), *keywords],
                                               known_ids=known, limit=_MAX_KEYWORDS, item_len=32), ensure_ascii=False),
                        speaker_names_json=json.dumps(_safe_names(
                            [*json.loads(previous["speaker_names_json"]), *speaker_names], known_ids=known),
                            ensure_ascii=False),
                        expires_at=previous["expires_at"] or values["expires_at"],
                        importance=max(previous["importance"], values["importance"]),
                        support_count=len(evidence_ids) or len(json.loads(values["evidence_speakers_json"])),
                    )
                    memory_lifecycle.combine(previous,values,model=raw.get("confidence"))
                    self._change(conn, previous, values)
            memory_candidates.count(conn, self.bot, gid, now, metric)
            saved += 1

        evicted = self._enforce_cap(gid, conn)
        if saved or evicted:
            self._bump_revision(gid, conn)
        return saved

    def _insert(self, conn, gid, values):
        data = {"bot": self.bot, "gid": gid, "created_at": self.clock(), **values}
        conn.execute(
            f"INSERT INTO group_long_term_memories ({','.join(data)}) VALUES({','.join('?' for _ in data)})",
            tuple(data.values()),
        )

    def _change(self, conn, row, values):
        """Snapshot the public version before any change that invalidates its derived index."""
        conn.execute(
            "INSERT INTO group_long_term_versions(bot,gid,item_id,version,snapshot) VALUES(?,?,?,?,?)",
            (self.bot, row["gid"], row["id"], row["version"], json.dumps(self._public_row(row), ensure_ascii=False)),
        )
        data = {**values, "updated_at": self.clock(), "version": row["version"] + 1}
        assignments = ",".join(f"{column}=?" for column in data)
        conn.execute(f"UPDATE group_long_term_memories SET {assignments} WHERE bot=? AND gid=? AND id=?",
                     (*data.values(), self.bot, row["gid"], row["id"]))

    def _close_pending(self, conn, row):
        conn.execute("DELETE FROM group_long_term_memories WHERE bot=? AND gid=? AND parent_id=?",
                     (self.bot, row["gid"], row["id"]))

    def _lookup(self, conn, gid, item_id):
        return conn.execute("SELECT * FROM group_long_term_memories WHERE bot=? AND gid=? AND id=?",
                            (self.bot, gid, item_id)).fetchone()

    @staticmethod
    def _dispute_state(conn, parent_id):
        total, dated, last = conn.execute(
            "SELECT count(*),count(expires_at),max(expires_at) FROM group_long_term_memories "
            "WHERE parent_id=? AND status='pending'", (parent_id,),
        ).fetchone()
        return {"conflict": int(total > 0), "conflict_until": last if total == dated else None}

    def _refresh_conflict(self, conn, row):
        if row["parent_id"] is None:
            return
        parent = self._lookup(conn, row["gid"], row["parent_id"])
        if parent and parent["status"] == "active":
            changes = self._dispute_state(conn, parent["id"])
            if any(parent[key] != value for key, value in changes.items()):
                self._change(conn, parent, changes)

    def history(self, gid: int, item_id: int) -> list[dict]:
        """Newest first, including current state. Never expose raw identity or evidence."""
        with closing(self.db.connect()) as conn:
            row = self._lookup(conn, gid, item_id)
            if not row:
                return []
            snapshots = conn.execute(
                "SELECT snapshot FROM group_long_term_versions WHERE bot=? AND gid=? AND item_id=? ORDER BY version DESC",
                (self.bot, gid, item_id),
            )
            return [self._public_row(row), *(json.loads(s[0]) for s in snapshots)]

    def manage_item(self, gid: int, item_id: int, action: str, *, expected_version: int | None = None) -> bool:
        if action not in ("confirm", "invalidate", "pin", "unpin"):
            raise ValueError("未知的长期记忆操作")
        with self.db.transaction() as conn:
            row = self._lookup(conn, gid, item_id)
            if not row:
                return False
            if expected_version is not None:
                if type(expected_version) is not int or row["version"] != expected_version:
                    return False
                access = conn.execute("SELECT value FROM state WHERE namespace='access' AND key='groups'").fetchone()
                allowed = json.loads(access[0]) if access else getattr(self.settings, "group_ids", [])
                if gid not in (allowed or []):
                    return False
            if action in ("invalidate", "confirm"):
                memory_candidates.purge(conn, self.bot, gid, topic=row["topic"])
            if action in ("pin", "unpin"):
                self._change(conn, row, {"pinned": int(action == "pin")})
            elif action == "invalidate":
                self._close_pending(conn, row)
                self._change(conn, row, {"status": "invalid", "conflict": 0})
                self._refresh_conflict(conn, row)
            else:
                values = {"status": "active", "conflict": 0, "conflict_until": None, "confidence": 1., "confirmed_at": self.clock()}
                values["origin"]="owner"
                if row["category"]=="fact" or (row["expires_at"] and row["expires_at"] <= self.clock()):
                    values["expires_at"] = None
                if data := memory_events.load(row):
                    if data["state"] in {"proposed","disputed"}:
                        data["state"]="confirmed"
                    data.update(revised=True,trusted=True)
                    values["event_json"]=json.dumps(data,ensure_ascii=False)
                if row["parent_id"]:
                    # Accept the reviewed alternative on the stable original id.
                    parent = self._lookup(conn, gid, row["parent_id"])
                    values.update({key: row[key] for key in (
                        "topic", "category", "summary", "keywords_json", "speaker_names_json",
                        "evidence_speakers_json", "subjects_json", "direct_participants_json",
                        "evidence_ids_json", "source_segments_json","proofs_json",
                        "start_at", "end_at", "importance", "support_count",
                    )})
                    values["expires_at"] = row["expires_at"] if row["category"]!="fact" and (row["expires_at"] or 0) > self.clock() else None
                    row = parent
                self._close_pending(conn, row)
                self._change(conn, row, values)
            memory_candidates.count(conn, self.bot, gid, self.clock(), "manual_" + action)
            if action in ("confirm", "invalidate"):
                self._bump_epoch(gid, conn)
            else:
                self._bump_revision(gid, conn)
            return True

    def _enforce_cap(self, gid: int, conn) -> int:
        rows = conn.execute("SELECT * FROM group_long_term_memories WHERE bot=? AND gid=?",
                            (self.bot, gid)).fetchall()
        excess = len(rows) - self.max_items
        if excess <= 0:
            return 0
        now = self.clock()
        pinned = {r["parent_id"] for r in rows if r["pinned"]}
        victims = sorted((r for r in rows if not r["pinned"] and r["id"] not in pinned),
                         key=lambda r: policy.retention(r, now))
        removed = 0
        for row in victims:
            if removed >= excess:
                break
            count = conn.execute("SELECT COUNT(*) FROM group_long_term_memories WHERE parent_id=?",
                                 (row["id"],)).fetchone()[0]
            cur = conn.execute("DELETE FROM group_long_term_memories WHERE id=? AND bot=? AND gid=?",
                               (row["id"], self.bot, gid))
            if cur.rowcount:
                removed += 1 + count
                self._refresh_conflict(conn, row)
        return removed

    def search(
        self,
        gid: int,
        query: str,
        *,
        days: int | None = None,
        category: str | None = None,
        limit: int = 5,
        record_access: bool = True,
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
        sql = f"SELECT * FROM group_long_term_memories WHERE bot=? AND gid=? AND {_ACTIVE}"
        params: list = [self.bot, gid, now, now]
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
        adjust = memory_ranking.intent(q,now)
        for row in rows:
            pub = self._public_row(row)
            summary = pub["summary"]
            topic = pub["topic"]
            if not summary or not topic or suspect_summary(summary) or suspect_summary(topic):
                continue
            topic_l = topic.casefold()
            summary_l = (summary + " " + memory_events.render(pub["event"])).casefold()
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
            modifier=adjust(pub)
            if modifier is None:
                continue
            age_days = max(0.0, (now - float(row["end_at"])) / 86400.0)
            recency_factor = 1.0 / (1.0 + age_days / 90.0)
            final_score = score * (0.66 + 0.16 * recency_factor + .18 * memory_ranking.trust(row,now) + modifier)
            scored.append((final_score, pub))

        scored.sort(key=lambda item: (-item[0], -item[1]["end_at"], -item[1]["id"]))
        selected = [item for _, item in scored[:limit]]
        if record_access and selected:
            self.record_access(gid, [(item["id"], item["version"]) for item in selected])
        return [self._search_result(item) for item in selected]

    @staticmethod
    def _search_result(pub: dict) -> dict:
        return {k: pub[k] for k in ("id", "version", "topic", "category", "category_label", "time_range", "summary",
                                     "participants", "conflict", "conflict_note", "event")}

    def record_access(self, gid: int, item_ids, *, conn=None) -> None:
        """Count a delivered item at most once and ignore stale versions."""
        if conn is None:
            with self.db.transaction() as tx:
                return self.record_access(gid, item_ids, conn=tx)
        now = self.clock()
        seen = set()
        for item in item_ids:
            item_id, version = item if isinstance(item, (list, tuple)) else (item, None)
            if item_id in seen:
                continue
            changed = conn.execute(
                "UPDATE group_long_term_memories SET access_count=access_count+1,last_accessed_at=? "
                f"WHERE bot=? AND gid=? AND id=? AND {_ACTIVE} AND (? IS NULL OR version=?)",
                (now, self.bot, int(gid), item_id, now, now, version, version),
            )
            if changed.rowcount:
                seen.add(item_id)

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

    def delete_item(self, gid: int, item_id: int, *, expected_version: int | None = None) -> bool:
        gid, item_id = int(gid), int(item_id)
        with self.db.transaction() as conn:
            row = self._lookup(conn, gid, item_id)
            access = conn.execute("SELECT value FROM state WHERE namespace='access' AND key='groups'").fetchone()
            if access and gid not in (json.loads(access[0]) or []):
                return False
            if expected_version is not None and (not row or row["version"] != expected_version):
                return False
            cur = conn.execute(
                "DELETE FROM group_long_term_memories WHERE bot=? AND gid=? AND id=?",
                (self.bot, gid, item_id),
            )
            if cur.rowcount > 0:
                memory_candidates.purge(conn, self.bot, gid, topic=row["topic"])
                self._refresh_conflict(conn, row)
                self._bump_epoch(gid, conn)
                memory_candidates.count(conn, self.bot, gid, self.clock(), "manual_delete")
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
        memory_trace.forget(conn, self.bot, int(gid))
        memory_candidates.purge(conn, self.bot, int(gid))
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
        memory_trace.forget(conn, self.bot, gid, uid)
        memory_candidates.purge(conn, self.bot, gid, uid)
        self._bump_epoch(gid, conn)
        return removed
