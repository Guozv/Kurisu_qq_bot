"""Rolling short-term archive for group chat messages beyond the 40-message window."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from contextlib import closing
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from packages.core.model_center import pins
from packages.core.model_center.runtime import bind, identity
from packages.core import chat_runtime, compaction_protocol, compaction_queue, compaction_repair, compaction_schedule, memory_candidates
from packages.core import memory_events, memory_evidence, memory_topics, memory_trace
from packages.core.compaction_source import Source
from packages.core.group_context import normalize_group_reply, suspect_summary
from packages.core.group_memory_store import CATEGORY_SET, GroupMemoryStore
from packages.core.hybrid import LocalCall, auxiliary
from packages.core.llm import capture_usage
from packages.core.memory_privacy import redact_private_links, redact_privacy, safe_display_name
from packages.core.qq_commands import split_command

logger = logging.getLogger(__name__)
SCHEMA = """
CREATE TABLE IF NOT EXISTS group_context_buffer (
 bot INTEGER NOT NULL,
 gid INTEGER NOT NULL,
 message_id TEXT NOT NULL,
 speaker_id INTEGER NOT NULL,
 speaker_name TEXT NOT NULL,
 role TEXT NOT NULL,
 text TEXT NOT NULL,
 at REAL NOT NULL,
 epoch INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(bot, gid, message_id)
);
CREATE TRIGGER IF NOT EXISTS release_compaction_pin AFTER DELETE ON group_context_buffer
BEGIN
 DELETE FROM model_pins WHERE bot=OLD.bot AND kind='compaction' AND ident=OLD.gid || ':' || OLD.message_id;
END;
CREATE INDEX IF NOT EXISTS idx_gcb_order ON group_context_buffer(bot, gid, at, message_id);
CREATE TABLE IF NOT EXISTS group_quiet_extracted (
 bot INTEGER NOT NULL, gid INTEGER NOT NULL, message_id TEXT NOT NULL,
 PRIMARY KEY(bot,gid,message_id),
 FOREIGN KEY(bot,gid,message_id) REFERENCES group_context_buffer(bot,gid,message_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS group_context_archives (
 bot INTEGER NOT NULL,
 gid INTEGER NOT NULL,
 summary TEXT NOT NULL DEFAULT '',
 segments_json TEXT NOT NULL DEFAULT '[]',
 cutoff_at REAL NOT NULL DEFAULT 0,
 cutoff_message_id TEXT NOT NULL DEFAULT '',
 epoch INTEGER NOT NULL DEFAULT 0,
 version INTEGER NOT NULL DEFAULT 0,
 updated_at REAL NOT NULL DEFAULT 0,
 lease TEXT NOT NULL DEFAULT '',
 lease_until REAL NOT NULL DEFAULT 0,
 last_attempt REAL NOT NULL DEFAULT 0,
 error TEXT NOT NULL DEFAULT '',
 PRIMARY KEY(bot, gid)
);
"""
MAX_BUFFER_ITEMS = 400
BUFFER_TTL_SECONDS = 24 * 3600
MAX_SEGMENTS = 10
MAX_SEGMENT_LEN = 180
BATCH_MIN_OVERFLOW = 10
BATCH_WAIT_SECONDS = 120
BATCH_MAX_SIZE = 60
MAX_SEGMENT_SPAN_SECONDS = 3600
QUIET_MEMORY_AGE = 18 * 3600

def _label_mentioned(label_key: str, audit_text: str) -> bool:
    if not label_key or not audit_text:
        return False
    if len(label_key) >= 2:
        return label_key in audit_text
    if label_key.isascii() and label_key.isalnum():
        return re.search(rf"(?<![a-z0-9]){re.escape(label_key)}(?![a-z0-9])", audit_text) is not None
    return label_key in audit_text


def _state_value(conn, namespace: str, key: str, default=None):
    row = conn.execute("SELECT value FROM state WHERE namespace=? AND key=?", (namespace, str(key))).fetchone()
    return json.loads(row[0]) if row else default


def _clean_line(value: str, limit: int = 500) -> str:
    return " ".join(str(value or "").replace("\x00", "").split()).strip()[:limit]


class GroupContextArchive:
    """Buffers group chatter and asynchronously compacts overflow (>40 msgs)."""

    def __init__(self, settings, db, llm=None, *, memory_store: GroupMemoryStore | None = None, clock=time.time):
        self.settings = settings
        self.db = db
        self.llm = llm
        self.clock = clock
        self.bot = int(settings.bot_qq)
        self.memory_store = memory_store or GroupMemoryStore(settings, db, clock=clock)
        self.lock = asyncio.Lock()
        self.wakeup = asyncio.Event()
        self.next_delay = 60
        self.foreground = lambda: False
        self._fresh_turns = {}
        self._model_failures = 0
        self._retry_after = 0.0
        self._deferred_since = None
        db.execute_script(SCHEMA + compaction_queue.SCHEMA + chat_runtime.SCHEMA + memory_topics.SCHEMA)
        with self.db.transaction() as conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(group_context_archives)").fetchall()}
            if "version" not in cols:
                conn.execute("ALTER TABLE group_context_archives ADD COLUMN version INTEGER NOT NULL DEFAULT 0")

    def _scope_key(self, gid: int) -> str:
        return f"{self.bot}:group:{int(gid)}"

    def _allowed_groups(self, conn) -> list[int]:
        return _state_value(conn, "access", "groups", self.settings.group_ids) or []

    def _base_known_ids(self, gid: int, extra_ids=()) -> tuple[int, ...]:
        owner_qq = int(getattr(self.settings, "owner_qq", 0) or 0)
        return tuple({int(gid), self.bot, owner_qq, *extra_ids} - {0})

    async def _invoke_compaction_llm(
        self,
        payload: dict,
        *,
        known_ids: tuple[int, ...],
        gid: int,
        allowed,
        speaker_aliases: dict[int, str],
        speaker_names: dict[str, str],
        require_segment_summary: bool = True,
        retry_reason: str = "",
        before_fallback=None,
        issues_out=None,
        model_revision=0,
    ) -> tuple[str, str, list, bool]:
        stage = "quiet" if payload.get("quiet_memory") else ("segment" if require_segment_summary else "merge")
        if "repair_topic" in payload or "repair_topics" in payload:
            stage = "repair"
        segment_only = payload.get("segment_only", False)
        extract = payload["extract_long_term"] and not segment_only
        human_seqs = {r["seq"] for r in payload["messages"] if r["text"] and speaker_aliases[r["seq"]] != "机器人"}
        prompt = compaction_protocol.instructions(stage, extract, retry_reason, human_seqs)

        if any("thread" in row for row in payload["messages"]):
            prompt += "\nthread 仅为本批话题线索。reply_to 表示引用，优先看原文。不得跨话题移用人物、时间或证据。related_threads 为历史摘要可能关联的本批话题。"

        if segment_only:
            prompt += "\n本阶段只生成独立短摘要，extract_long_term 仅为整批权限，不在本阶段提取或输出长期记忆。"

        def parse(raw, messages):
            eligible = {r["seq"] for r in messages if r["text"] and r["seq"] in human_seqs}
            return compaction_protocol.parse(
                raw, stage, extract, known_ids, MAX_SEGMENT_LEN, self.short_max_chars,
                eligible, len(messages), isolate=True, messages=messages, segment_only=segment_only, issues_out=issues_out,
            )

        async def original():
            if not allowed():
                raise ValueError("revoked")
            if self._retry_after > self.clock():
                raise TimeoutError("primary_provider_paused")
            begin = time.monotonic()
            outcome = "failed"
            with capture_usage() as usage:
                try:
                    raw = await bind(self.llm, "memory.compaction", gid=gid).complete(
                        [
                            {"role": "system", "content": prompt},
                            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
                        ],
                        model=getattr(self.settings, "llm_summary_model", None) or None,
                        max_tokens=1200,
                        temperature=0.2,
                        thinking="disabled",
                    )
                    outcome = "success"
                    self._provider_result("")
                except Exception as exc:
                    self._provider_result(compaction_queue.reason(exc))
                    raise
                finally:
                    chat_runtime.event(self.db, self.bot, gid, "memory_call", outcome, now=self.clock(),
                                       ms=(time.monotonic()-begin)*1000, usage=usage[0] if usage else None)
            return parse(raw, payload["messages"])

        def prepare(privacy):
            privacy.ids.update(known_ids)
            privacy.add(None, *speaker_names.values())
            messages = [
                {"seq": row["seq"], "id": row["id"], "speaker": speaker_aliases[row["seq"]],
                 **{k:row[k] for k in ("thread","reply_to") if k in row},
                 "text": privacy.text(row["text"], 500)}
                for row in payload["messages"]
            ]
            if not any(row["text"] for row in messages):
                raise ValueError("empty redacted segment")
            projected = {
                "messages": messages,
                "extract_long_term": extract,
                "recent_segments": [
                    {"summary": privacy.text(seg["summary"], MAX_SEGMENT_LEN),
                     **({"related_threads":seg["related_threads"]} if "related_threads" in seg else {})}
                    for seg in payload["recent_segments"]
                ],
            }

            if "repair_topics" in payload:
                projected["repair_topics"] = [privacy.required(t,60) for t in payload["repair_topics"]]
            elif stage == "repair":
                projected["repair_topic"] = privacy.text(payload["repair_topic"], 60)

            def decode(raw):
                parsed = parse(raw, messages)
                segment, rolling, entries, ignorable = parsed
                if (entries and not extract) or len(entries) > 3:
                    raise ValueError("invalid memory count")
                if not require_segment_summary and ignorable and not payload.get("quiet_memory"):
                    raise ValueError("invalid synthesis")
                def check_item(item):
                    seqs = item.get("evidence_seqs")
                    if not isinstance(seqs, list) or not seqs or not all(
                        type(seq) is int and seq in human_seqs and messages[seq-1]["text"] for seq in seqs
                    ):
                        raise ValueError("invalid source")
                    for field in ("participants", "subjects"):
                        who = item.get(field, [])
                        if not isinstance(who, list) or any(alias not in speaker_aliases.values() for alias in who):
                            raise ValueError("unknown participant")
                        item[field] = [speaker_names[a] for a in who if a in speaker_names]
                    if not isinstance(item.get("category"), str) or item["category"] not in CATEGORY_SET:
                        raise ValueError("invalid category")
                    if (not isinstance(item.get("keywords", []), list)
                            or not all(isinstance(k, str) for k in item.get("keywords", []))):
                        raise ValueError("invalid keywords")

                for slot, item in enumerate(entries):
                    if isinstance(item, compaction_protocol.Rejected):
                        continue
                    try:
                        check_item(item)
                    except (ValueError, TypeError):
                        # Keep the existing fallback for malformed single legacy replies.
                        if len(entries) == 1:
                            raise
                        entries[slot] = compaction_protocol.rejected(item, known_ids, "invalid_ltm_entry", slot)
                return segment, rolling, entries, ignorable

            return LocalCall(prompt, projected, 1200, decode, .2, before_fallback=fallback)

        def fallback():
            if self._retry_after > self.clock():
                raise TimeoutError("primary_provider_paused")
            if before_fallback:
                before_fallback()

        with pins.pinned(model_revision):
            async with asyncio.timeout(30):
                return await auxiliary(getattr(self, "hybrid", None), gid, "memory", original, prepare, allowed)

    def _archive_enabled(self, conn=None) -> bool:
        if not (
            getattr(self.settings, "group_context_enabled", True)
            and getattr(self.settings, "group_context_archive_enabled", True)
        ):
            return False
        default = bool(getattr(self.settings, "group_context_archive_enabled", True))
        if conn is None:
            return bool(self.db.get_state("features", "group_context_archive", default))
        return bool(_state_value(conn, "features", "group_context_archive", default))

    def _ltm_enabled(self, conn=None) -> bool:
        if not getattr(self.settings, "group_long_term_memory_enabled", True):
            return False
        default = bool(getattr(self.settings, "group_long_term_memory_enabled", True))
        if conn is None:
            return bool(self.db.get_state("features", "group_long_term_memory", default))
        return bool(_state_value(conn, "features", "group_long_term_memory", default))

    def _archive_row(self, conn, gid: int) -> dict:
        row = conn.execute(
            "SELECT * FROM group_context_archives WHERE bot=? AND gid=?",
            (self.bot, int(gid)),
        ).fetchone()
        if not row:
            return {
                "bot": self.bot,
                "gid": int(gid),
                "summary": "",
                "segments_json": "[]",
                "cutoff_at": 0.0,
                "cutoff_message_id": "",
                "epoch": 0,
                "version": 0,
                "updated_at": 0.0,
                "lease": "",
                "lease_until": 0.0,
                "last_attempt": 0.0,
                "error": "",
            }
        return dict(row)

    @property
    def short_ttl_seconds(self) -> float:
        return float(getattr(self.settings, "group_context_short_ttl_hours", 24)) * 3600.0

    @property
    def short_max_chars(self) -> int:
        return int(getattr(self.settings, "group_context_short_max_chars", 700))

    @property
    def enabled(self) -> bool:
        return self._archive_enabled()

    def _filter_segments(
        self,
        segments: list[dict],
        *,
        now: float,
        before_at: float | None = None,
        reset_at: float = 0.0,
        gid: int = 0,
    ) -> list[dict]:
        cutoff = now - self.short_ttl_seconds
        has_before = isinstance(before_at, (int, float)) and not isinstance(before_at, bool) and before_at > 0
        kept = []
        for seg in segments:
            if not isinstance(seg, dict):
                continue
            end_at = seg.get("end_at")
            if isinstance(end_at, bool) or not isinstance(end_at, (int, float)):
                continue
            start_at = seg.get("start_at", end_at)
            if isinstance(start_at, bool) or not isinstance(start_at, (int, float)):
                continue
            if start_at < cutoff or end_at < cutoff:
                continue
            if reset_at and end_at <= reset_at:
                continue
            if has_before and end_at >= float(before_at):
                continue
            speakers = [uid for uid in (seg.get("speakers") or []) if isinstance(uid, int) and not isinstance(uid, bool) and uid > 0]
            known_ids = self._base_known_ids(gid, speakers) if gid else self._base_known_ids(0, speakers)
            text = redact_privacy(seg.get("text", ""), known_ids=known_ids, limit=MAX_SEGMENT_LEN)
            if not text or suspect_summary(text):
                continue
            kept.append({**seg, "text": text, "speakers": speakers})
        return kept[-MAX_SEGMENTS:]

    def _rebuild_summary(self, segments: list[dict]) -> str:
        if not segments:
            return ""
        zone = ZoneInfo("Asia/Shanghai")
        lines = []
        for seg in segments:
            stamp = datetime.fromtimestamp(float(seg.get("end_at") or seg.get("start_at") or 0), tz=zone).strftime("%m-%d %H:%M")
            lines.append(f"[{stamp}] {seg['text']}")
        joined = "\n".join(lines)
        if len(joined) > self.short_max_chars:
            joined = joined[-self.short_max_chars :]
        return joined if not suspect_summary(joined) else ""

    def offer(self, req) -> None:
        if req.kind != "group" or req.bot_id != self.bot or req.user_id == self.bot or req.message_id is None:
            return
        raw_text = redact_private_links((req.text or "").strip())
        if raw_text and (split_command(raw_text)[0] or raw_text.startswith("/")):
            return
        parts = []
        if raw_text:
            parts.append(raw_text)
        if getattr(req, "share_cards", ()):
            card_title = _clean_line(getattr(req.share_cards[0], "title", ""), 80)
            parts.append(f"[分享卡片] {card_title}".strip())
        elif not raw_text and any(getattr(ref, "kind", None) == "image" for ref in getattr(req, "attachments", ())):
            parts.append("[图片]")
        body = _clean_line(" ".join(parts), 500)
        if not body:
            return
        gid = int(req.target_id)
        now = self.clock()
        at = float(req.message_time) if isinstance(req.message_time, (int, float)) and not isinstance(req.message_time, bool) else now
        if at <= 0 or at > now + 60:
            at = now
        if at < now - BUFFER_TTL_SECONDS:
            return
        scope_key = self._scope_key(gid)
        known_ids = self._base_known_ids(gid, (int(req.user_id),))
        safe_name = safe_display_name(req.nickname, int(req.user_id), known_ids=known_ids, limit=60)
        with self.db.transaction() as conn:
            if not self._archive_enabled(conn):
                return
            if gid not in self._allowed_groups(conn):
                return
            group_reset = _state_value(conn, "group_context_reset", scope_key, {}) or {}
            if group_reset.get("at") and at <= float(group_reset["at"]):
                return
            member_reset = _state_value(conn, "group_member_reset", f"{scope_key}:{int(req.user_id)}", {}) or {}
            if member_reset.get("at") and at <= float(member_reset["at"]):
                return
            if memory_candidates.seen(conn, self.bot, gid, req.message_id, now):
                return
            archive = self._archive_row(conn, gid)
            inserted = conn.execute(
                "INSERT OR IGNORE INTO group_context_buffer"
                "(bot,gid,message_id,speaker_id,speaker_name,role,text,at,epoch) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    self.bot,
                    gid,
                    str(req.message_id),
                    int(req.user_id),
                    safe_name,
                    "user",
                    body,
                    at,
                    int(archive["epoch"]),
                ),
            )
            if inserted.rowcount:
                pins.remember(conn, self.bot, "compaction", f"{gid}:{req.message_id}")
            parent = getattr(req,"reply_message_id",None)
            if inserted.rowcount and parent and chat_runtime.controls(self.db,self.bot,gid)["topics"]:
                conn.execute("INSERT OR IGNORE INTO group_topic_edges VALUES(?,?,?,?)",
                             (self.bot,gid,str(req.message_id),memory_topics.fingerprint(parent)))
            self._trim_buffer(conn, gid, now)

    def offer_bot_reply(self, scope, message_id, text: str, *, at: float | None = None) -> None:
        if scope.kind != "group" or scope.bot_id != self.bot or not message_id:
            return
        clean = _clean_line(redact_private_links(normalize_group_reply(text or "", scope.bot_id, None)), 500)
        if not clean:
            return
        gid = int(scope.target_id)
        now = self.clock()
        stamp = float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) and at > 0 else now
        with self.db.transaction() as conn:
            if not self._archive_enabled(conn):
                return
            if gid not in self._allowed_groups(conn):
                return
            if memory_candidates.seen(conn, self.bot, gid, message_id, now):
                return
            archive = self._archive_row(conn, gid)
            inserted = conn.execute(
                "INSERT OR IGNORE INTO group_context_buffer"
                "(bot,gid,message_id,speaker_id,speaker_name,role,text,at,epoch) VALUES(?,?,?,?,?,?,?,?,?)",
                (self.bot, gid, str(message_id), self.bot, "机器人", "assistant", clean, stamp, int(archive["epoch"])),
            )
            if inserted.rowcount:
                pins.remember(conn, self.bot, "compaction", f"{gid}:{message_id}")
            self._trim_buffer(conn, gid, now)

    def _trim_buffer(self, conn, gid: int, now: float) -> None:
        memory_candidates.expire(conn, self.bot, now, gid)
        compaction_queue.expire(conn, self.bot, now - min(self.short_ttl_seconds, BUFFER_TTL_SECONDS), now, gid)
        overflow = conn.execute(
            "SELECT b.message_id,b.role,r.reason,r.attempts,q.message_id IS NOT NULL AS extracted "
            "FROM (SELECT b.* FROM group_context_buffer b LEFT JOIN group_memory_processing p USING(bot,gid,message_id) "
            "WHERE b.bot=? AND b.gid=? AND coalesce(p.held,0)=0 "
            "ORDER BY at DESC,message_id DESC LIMIT -1 OFFSET ?) b "
            "LEFT JOIN group_compaction_retry r USING(bot,gid,message_id) "
            "LEFT JOIN group_quiet_extracted q USING(bot,gid,message_id) WHERE r.chunk IS NULL",
            (self.bot, gid, MAX_BUFFER_ITEMS),
        ).fetchall()
        compaction_queue.discard(conn, self.bot, gid, overflow, now, "capacity")
        if conn.execute("SELECT 1 FROM group_context_buffer b LEFT JOIN group_memory_processing p "
                        "USING(bot,gid,message_id) WHERE b.bot=? AND b.gid=? AND coalesce(p.held,0)=0 "
                        "LIMIT 1 OFFSET ?", (self.bot, gid, self.settings.group_context_messages)).fetchone():
            self.wakeup.set()

    def get_summary(self, gid: int, *, before_at: float | None = None) -> str:
        now = self.clock()
        gid = int(gid)
        scope_key = self._scope_key(gid)
        with closing(self.db.connect()) as conn:
            if not self._archive_enabled(conn):
                return ""
            if gid not in self._allowed_groups(conn):
                return ""
            row = conn.execute(
                "SELECT summary, segments_json, cutoff_at FROM group_context_archives WHERE bot=? AND gid=?",
                (self.bot, gid),
            ).fetchone()
            corrections = memory_events.rules(conn, self.bot, gid, now=self.clock())
            group_reset = _state_value(conn, "group_context_reset", scope_key, {}) or {}
        if not row:
            return ""
        try:
            raw_segments = json.loads(row["segments_json"] or "[]")
        except (TypeError, ValueError):
            raw_segments = []
        reset_at = float(group_reset["at"]) if group_reset.get("at") else 0.0
        valid_segments = self._filter_segments(raw_segments, now=now, before_at=before_at, reset_at=reset_at, gid=gid)
        valid_segments = memory_events.filter_segments(valid_segments,corrections)
        if not valid_segments:
            return ""
        has_before = isinstance(before_at, (int, float)) and not isinstance(before_at, bool) and before_at > 0
        cutoff_overlaps = has_before and float(row["cutoff_at"] or 0) >= float(before_at)
        summary = memory_events.scrub((row["summary"] or "").strip(),corrections)
        if len(valid_segments) != len(raw_segments) or cutoff_overlaps or not summary:
            summary = self._rebuild_summary(valid_segments)
        all_speakers = [uid for seg in valid_segments for uid in (seg.get("speakers") or [])]
        summary = redact_privacy(summary, known_ids=self._base_known_ids(gid, all_speakers), limit=self.short_max_chars)
        if not summary or suspect_summary(summary):
            return ""
        return summary

    def status(self, gid: int) -> dict:
        now = self.clock()
        gid = int(gid)
        with closing(self.db.connect()) as conn:
            row = conn.execute(
                "SELECT * FROM group_context_archives WHERE bot=? AND gid=?",
                (self.bot, gid),
            ).fetchone()
            buffered = conn.execute(
                "SELECT COUNT(*) FROM group_context_buffer WHERE bot=? AND gid=?",
                (self.bot, gid),
            ).fetchone()[0]
            corrections = memory_events.rules(conn, self.bot, gid, now=self.clock())
            group_reset = _state_value(conn, "group_context_reset", self._scope_key(gid), {}) or {}
        if not row:
            return {"summary": "", "segments": [], "cutoff_at": 0, "updated_at": 0, "buffered_count": int(buffered), "error": ""}
        try:
            raw_segments = json.loads(row["segments_json"] or "[]")
        except (TypeError, ValueError):
            raw_segments = []
        reset_at = float(group_reset["at"]) if group_reset.get("at") else 0.0
        valid = memory_events.filter_segments(self._filter_segments(raw_segments, now=now, reset_at=reset_at, gid=gid),corrections)
        summary = memory_events.scrub((row["summary"] or "").strip(),corrections)
        if not valid:
            summary = ""
        elif len(valid) != len(raw_segments) or not summary:
            summary = self._rebuild_summary(valid)
        all_speakers = [uid for seg in valid for uid in (seg.get("speakers") or [])]
        summary = redact_privacy(summary, known_ids=self._base_known_ids(gid, all_speakers), limit=self.short_max_chars)
        return {
            "summary": summary if summary and not suspect_summary(summary) else "",
            "segments": [{k:v for k,v in s.items() if k!="topic_refs"} for s in valid],
            "cutoff_at": float(row["cutoff_at"] or 0),
            "updated_at": float(row["updated_at"] or 0),
            "buffered_count": int(buffered),
            "error": row["error"] or "",
        }

    async def wait_next(self):
        # Coalesce bursts. A periodic sweep still handles expiry and quiet extraction.
        try:
            await asyncio.wait_for(self.wakeup.wait(), self.next_delay)
        except TimeoutError:
            return
        await asyncio.sleep(2)

    def _provider_result(self, reason):
        if not reason:
            self._model_failures = 0
            self._retry_after = 0
        elif reason in {"timeout", "provider_error"}:
            self._model_failures = min(5, self._model_failures + 1)
            if self._model_failures >= 2:
                self._retry_after = self.clock() + 15 * 2 ** (self._model_failures-2)

    async def tick(self) -> None:
        if self.lock.locked():
            return
        async with self.lock:
            self.wakeup.clear()
            self.next_delay = 60
            now = self.clock()
            lifetime = min(BUFFER_TTL_SECONDS, self.short_ttl_seconds)
            with self.db.transaction() as conn:
                memory_candidates.expire(conn, self.bot, now)
                memory_trace.sweep(conn, self.bot, now)
                compaction_queue.expire(conn, self.bot, now - lifetime, now)
                conn.execute("DELETE FROM chat_events WHERE bot=? AND at<?", (self.bot, now - 30 * 86400))
                conn.execute("DELETE FROM chat_progress WHERE bot=? AND created<?", (self.bot, now - 7 * 86400))
                conn.execute("DELETE FROM group_memory_metrics_daily WHERE bot=? AND day<?",
                             (self.bot, int((now + 28800) // 86400) - 29))
                if not self._archive_enabled(conn):
                    return
            if not getattr(self.llm, "configured", False):
                return
            with closing(self.db.connect()) as conn:
                groups = compaction_schedule.plan(conn, self.bot, now, self.settings.group_context_messages,
                                                  QUIET_MEMORY_AGE, lifetime)
            self.next_delay = min([60, *(compaction_schedule.interval(g.pending) for g in groups)])
            if not groups or not self.foreground():
                self._deferred_since = None
            elif self._deferred_since is None:
                self._deferred_since = now
            slots = asyncio.Semaphore(2)

            async def run(work):
                async with slots:
                    # Give priority to interactive work but avoid permanent starvation in busy groups.
                    yielding = self.foreground() and (
                        self._deferred_since is None or self.clock() - self._deferred_since < 120)
                    # Qwen already maintains a separate task circuit. A primary outage must
                    # not suspend a healthy, explicitly authorized auxiliary route.
                    hybrid = getattr(self,"hybrid",None)
                    paused = self._retry_after > self.clock()
                    if paused and hybrid and getattr(hybrid.settings,"hybrid_enabled",False):
                        paused = not hybrid.store.ticket(work.gid,"memory") or bool(hybrid._bypass("memory"))
                    if yielding or paused:
                        self.next_delay = 15
                        return
                    if self._deferred_since is not None:
                        self._deferred_since = self.clock()
                    gid = work.gid
                    try:
                        candidate, prefer_retry = compaction_schedule.choose(
                            work, self.clock(), self._fresh_turns.get(gid, 0))
                        if candidate and await compaction_repair.repair(self, gid):
                            self._fresh_turns[gid] = 0
                            return
                        waiting = work.retry or work.candidate != float("inf")
                        await self._compact_group(gid, prefer_retry=prefer_retry, waiting=waiting)
                    except Exception as exc:
                        logger.warning("Group compression aborted: %s", type(exc).__name__)

            await asyncio.gather(*(run(work) for work in groups))

    async def _compact_group(self, gid: int, *, prefer_retry=False, waiting=False) -> None:
        now = self.clock()
        window = int(getattr(self.settings, "group_context_messages", 40))
        scope_key = self._scope_key(gid)
        with self.db.transaction() as conn:
            if not self._archive_enabled(conn):
                return
            if gid not in self._allowed_groups(conn):
                conn.execute("DELETE FROM group_context_buffer WHERE bot=? AND gid=?", (self.bot, gid))
                return
            conn.execute("INSERT OR IGNORE INTO group_context_archives(bot,gid) VALUES(?,?)", (self.bot, gid))
            archive = self._archive_row(conn, gid)
            if float(archive["lease_until"]) > now or not memory_candidates.enabled(conn, self.bot, gid):
                return
            lifetime = min(BUFFER_TTL_SECONDS, self.short_ttl_seconds)
            compaction_queue.expire(conn, self.bot, now - lifetime, now, gid)
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT b.*,r.chunk,r.depth,r.attempts,r.retry_at,r.reason,t.parent AS topic_parent,q.message_id IS NOT NULL AS extracted "
                    "FROM group_context_buffer b LEFT JOIN group_quiet_extracted q USING(bot,gid,message_id) "
                    "LEFT JOIN group_compaction_retry r USING(bot,gid,message_id) "
                    "LEFT JOIN group_topic_edges t USING(bot,gid,message_id) "
                    "LEFT JOIN group_memory_processing p USING(bot,gid,message_id) "
                    "WHERE b.bot=? AND b.gid=? AND coalesce(p.held,0)=0 ORDER BY b.at ASC,b.message_id ASC",
                    (self.bot, gid),
                ).fetchall()
            ]
            # Exhausted quiet extractions never shorten the live history window.
            retired = [r for r in rows[:-window] if r["reason"] == "exhausted"]
            if retired:
                conn.executemany("DELETE FROM group_context_buffer WHERE bot=? AND gid=? AND message_id=?",
                                 [(self.bot, gid, r["message_id"]) for r in retired])
                rows = [r for r in rows[:-window] if r["reason"] != "exhausted"] + rows[-window:]
            quiet = len(rows) <= window
            if quiet:
                if not self._ltm_enabled(conn) or not chat_runtime.controls(self.db, self.bot, gid)["quiet_memory"]:
                    return
                overflow = [r for r in rows[-40:] if not r["extracted"] and r["at"] <= now - QUIET_MEMORY_AGE]
                if not any(r["role"] == "user" for r in overflow):
                    return
            else:
                overflow = rows[:-window]
            cooldown = compaction_schedule.interval(0 if quiet else len(overflow))
            if float(archive["last_attempt"]) > now - cooldown:
                return
            if not quiet and len(overflow) < BATCH_MIN_OVERFLOW and (now - float(overflow[0]["at"])) < BATCH_WAIT_SECONDS:
                return
            batch = compaction_queue.pick(overflow, now, maximum=BATCH_MAX_SIZE,
                                          span=MAX_SEGMENT_SPAN_SECONDS, lifetime=lifetime,
                                          last_failed=bool(archive["error"]), prefer_retry=prefer_retry)
            if not batch:
                return
            # A later overflow still needs the short summary for previously extracted messages.
            # Keep those separate so that no evidence is learned twice, even after a restart.
            batch = [r for r in batch if r["extracted"] == batch[0]["extracted"]]
            revision = pins.recall(conn, self.bot, "compaction", f"{gid}:{batch[0]['message_id']}")
            for index, row in enumerate(batch[1:], 1):
                if pins.recall(conn, self.bot, "compaction", f"{gid}:{row['message_id']}") != revision:
                    batch = batch[:index]
                    break
            # Approximate when the oldest selected row left the live window, not its original age.
            eligible_at = rows[rows.index(batch[0])+window]["at"] if not quiet else None
            group_epoch = int(archive["epoch"])
            archive_version = int(archive["version"])
            ltm_epoch = self.memory_store.get_epoch(gid, conn=conn)
            extract_ltm = self._ltm_enabled(conn) and not batch[0]["extracted"]
            group_reset = _state_value(conn, "group_context_reset", scope_key, {}) or {}
            member_resets = {
                int(k.rsplit(":", 1)[1]): json.loads(v)
                for k, v in conn.execute(
                    "SELECT key, value FROM state WHERE namespace='group_member_reset' AND key LIKE ?",
                    (scope_key + ":%",),
                ).fetchall()
            }
            usable = []
            for row in batch:
                if int(row["epoch"]) != group_epoch:
                    continue
                if group_reset.get("at") and float(row["at"]) <= float(group_reset["at"]):
                    continue
                mreset = member_resets.get(int(row["speaker_id"]))
                if mreset and mreset.get("at") and float(row["at"]) <= float(mreset["at"]):
                    continue
                if split_command(row["text"])[0]:
                    continue
                usable.append(row)
            if not usable:
                if quiet:
                    return
                for row in batch:
                    conn.execute(
                        "DELETE FROM group_context_buffer WHERE bot=? AND gid=? AND message_id=?",
                        (self.bot, gid, row["message_id"]),
                    )
                return
            self._fresh_turns[gid] = self._fresh_turns.get(gid, 0) + 1 if waiting and not batch[0]["chunk"] else 0
            lease = uuid.uuid4().hex
            conn.execute(
                "UPDATE group_context_archives SET last_attempt=?, lease_until=?, lease=?, error='' WHERE bot=? AND gid=?",
                (now, now + 120, lease, self.bot, gid),
            )
            try:
                old_segments = json.loads(archive["segments_json"] or "[]")
            except (TypeError, ValueError):
                old_segments = []
            reset_at = float(group_reset["at"]) if group_reset.get("at") else 0.0
            valid_old = [] if quiet else self._filter_segments(old_segments, now=now, reset_at=reset_at, gid=gid)
            valid_old = memory_events.filter_segments(valid_old,memory_events.rules(conn, self.bot, gid, now=self.clock()))
            with pins.pinned(revision):
                route = identity("memory.compaction", scope=f"group:{gid}")
            signature = compaction_queue.signature(usable, archive_version, ltm_epoch, extract_ltm, route=route)
            saved = conn.execute(
                "SELECT segment FROM group_compaction_stages WHERE bot=? AND gid=? AND chunk=? AND signature=?",
                (self.bot, gid, batch[0]["chunk"], signature),
            ).fetchone() if batch[0]["chunk"] else None

        source = Source(self, gid, usable, valid_old)
        known_ids, transcript = source.known_ids, source.transcript
        batch_speakers, batch_names = source.speakers, source.names
        zone = ZoneInfo("Asia/Shanghai")
        # Strict TTL + MAX_SEGMENTS bound: only pass surviving segments that will stay in window.
        first_key = (usable[0]["at"], usable[0]["message_id"])
        valid_old = [seg for seg in valid_old if (seg["end_at"], seg.get("last_id", "")) < first_key]
        surviving_old = valid_old[-(MAX_SEGMENTS - 1) :] if MAX_SEGMENTS > 1 else []
        synthesis_old: list[dict] = []

        def current_batch():
            with closing(self.db.connect()) as conn:
                row = conn.execute(
                    "SELECT lease,epoch,version FROM group_context_archives WHERE bot=? AND gid=?",
                    (self.bot, gid),
                ).fetchone()
                return (self._archive_enabled(conn) and gid in self._allowed_groups(conn)
                        and memory_candidates.enabled(conn, self.bot, gid)
                        and (not quiet or chat_runtime.controls(self.db, self.bot, gid)["quiet_memory"])
                        and row and row["lease"] == lease and row["epoch"] == group_epoch
                        and row["version"] == archive_version
                        and (not extract_ltm or (self._ltm_enabled(conn)
                             and self.memory_store.get_epoch(gid, conn=conn) == ltm_epoch)))

        issues = []
        routing = {
            "issues_out": issues, "model_revision": revision,
            "gid": gid, "allowed": current_batch, "retry_reason": batch[0]["reason"] or "",
            **source.routing,
        }
        started = time.monotonic()
        checkpoint = None
        is_retry = bool(batch[0]["chunk"])
        threads = []
        try:
            if chat_runtime.controls(self.db,self.bot,gid)["topics"]:
                semantic = None if self.foreground() else getattr(self,"semantic",None)
                threads = await memory_topics.cluster(source, semantic)
            if not any(row["text"] for row in transcript):
                segment_summary, rolling_summary, raw_ltm = "", "", []
            elif not surviving_old:
                payload = {
                    "extract_long_term": extract_ltm,
                    "recent_segments": [],
                    "messages": transcript,
                }
                if quiet:
                    payload["quiet_memory"] = True
                segment_summary, rolling_summary, raw_ltm, _ = await self._invoke_compaction_llm(
                    payload, **routing,
                    known_ids=known_ids, require_segment_summary=not quiet,
                )
            else:
                # Call 1 (source-isolated): omit `recent_segments` physically so `segment_summary`
                # cannot inherit members or topics from earlier batches.
                seg_payload = {
                    "extract_long_term": extract_ltm,
                    "recent_segments": [],
                    "messages": transcript,
                }
                # In the last model-timeout window a second pass might outlive an older source.
                # Extract now for that case, as for previously extracted quiet material.
                stable_history = all(seg.get("start_at", seg["end_at"]) + lifetime > now + 60
                                     for seg in surviving_old)
                may_reuse = stable_history and not any(seg.get("quiet_extracted") for seg in surviving_old)
                seg_payload["segment_only"] = may_reuse
                if saved and may_reuse and not suspect_summary(saved[0]):
                    segment_summary = redact_privacy(saved[0], known_ids=known_ids, limit=MAX_SEGMENT_LEN)
                    if not segment_summary:
                        raise ValueError("empty_compaction_summary")
                    seg_rolling_summary, seg_raw_ltm, seg_ignorable = "", [], False
                else:
                    segment_summary, seg_rolling_summary, seg_raw_ltm, seg_ignorable = await self._invoke_compaction_llm(
                        seg_payload, **routing, known_ids=known_ids,
                    )
                if seg_ignorable:
                    rolling_summary = ""
                    raw_ltm = []
                else:
                    # Re-check permissions, LTM switch, lease, epoch, version, and TTL before Call 2.
                    with closing(self.db.connect()) as conn:
                        enabled_now = self._archive_enabled(conn) and memory_candidates.enabled(conn, self.bot, gid)
                        extract_ltm = extract_ltm and self._ltm_enabled(conn)
                        allowed_now = gid in self._allowed_groups(conn)
                        current = conn.execute(
                            "SELECT lease, epoch, version FROM group_context_archives WHERE bot=? AND gid=?",
                            (self.bot, gid),
                        ).fetchone()
                        cur_reset = _state_value(conn, "group_context_reset", scope_key, {}) or {}
                    if (
                        not enabled_now
                        or not allowed_now
                        or not current
                        or current["lease"] != lease
                        or int(current["epoch"]) != group_epoch
                        or int(current["version"]) != archive_version
                    ):
                        with self.db.transaction() as conn:
                            conn.execute(
                                "UPDATE group_context_archives SET lease='', lease_until=0 WHERE bot=? AND gid=? AND lease=?",
                                (self.bot, gid, lease),
                            )
                        return
                    cur_reset_at = float(cur_reset["at"]) if cur_reset.get("at") else 0.0
                    still_valid_old = self._filter_segments(
                        surviving_old,
                        now=self.clock(),
                        reset_at=cur_reset_at,
                        gid=gid,
                    )
                    synthesis_old = list(still_valid_old)
                    if not synthesis_old and not (may_reuse and extract_ltm):
                        # The isolated pass already performed any necessary extraction.
                        rolling_summary = seg_rolling_summary
                        raw_ltm = seg_raw_ltm
                    else:
                        synth_recent = [
                            {
                                "time": datetime.fromtimestamp(float(seg.get("end_at") or seg.get("start_at") or 0), tz=zone).strftime("%m-%d %H:%M"),
                                "summary": redact_privacy(seg.get("text", ""), known_ids=known_ids, limit=MAX_SEGMENT_LEN),
                                **memory_topics.annotate(source,threads,seg),
                            }
                            for seg in synthesis_old
                        ]
                        # Previously inspected messages belong in the short summary only.
                        # Use the isolated result for long-term extraction if an old segment
                        # contains them, even when a provider ignores extract_long_term.
                        previously_extracted = not may_reuse
                        synth_payload = {
                            "extract_long_term": extract_ltm and not previously_extracted,
                            "recent_segments": synth_recent,
                            "messages": transcript,
                        }
                        if may_reuse:
                            checkpoint = (signature, segment_summary)
                        _, rolling_summary, raw_ltm, synth_ignorable = await self._invoke_compaction_llm(
                            synth_payload, **routing,
                            known_ids=known_ids,
                            require_segment_summary=False,
                        )
                        if previously_extracted:
                            raw_ltm = seg_raw_ltm
                            synthesis_old = []
                        if synth_ignorable:
                            raise ValueError("contradictory_ignorable_payload")
            # An isolated segment can contain a false assertion found only during synthesis.
            segment_summary = memory_evidence.neutralize(segment_summary,issues)
            rolling_summary = memory_evidence.neutralize(rolling_summary,issues)
            ltm_raw = raw_ltm if extract_ltm else []
        except Exception as exc:
            error = compaction_queue.reason(exc)
            logger.warning("Group context compaction failed: %s", error)
            with self.db.transaction() as conn:
                if conn.execute(
                    "UPDATE group_context_archives SET lease_until=0, lease='', error=? WHERE bot=? AND gid=? AND lease=? AND epoch=? AND version=?",
                    (error, self.bot, gid, lease, group_epoch, archive_version),
                ).rowcount and self._archive_enabled(conn) and gid in self._allowed_groups(conn):
                    if not quiet:
                        memory_candidates.count(conn, self.bot, gid, self.clock(), "short_failure")
                    if is_retry:
                        chat_runtime.record(conn, self.bot, gid, "compression_retry", "failed", now=self.clock())
                    compaction_queue.defer(conn, self.bot, gid, batch, self.clock(), lifetime, error,
                                           checkpoint=checkpoint, quiet=quiet,
                                           ms=(time.monotonic() - started) * 1000)
            return

        start_at = float(usable[0]["at"])
        end_at = float(usable[-1]["at"])
        cutoff_mid = str(usable[-1]["message_id"])
        rejected = [e for e in ltm_raw if isinstance(e, compaction_protocol.Rejected)]
        ltm_entries, dependencies = source.resolve(ltm_raw, quiet, synthesis_old)

        def persist(conn, now):
            may_save = (self._ltm_enabled(conn) and extract_ltm and
                        self.memory_store.get_epoch(gid, conn=conn) == ltm_epoch)
            written = 0
            if not any(row["text"] for row in transcript):
                memory_candidates.count(conn, self.bot, gid, now, "placeholder_messages", len(usable))
            if may_save:
                written = self.memory_store.upsert_memories(
                    gid, ltm_entries, epoch=group_epoch, expected_epoch=ltm_epoch, conn=conn)
                fixed = sum(isinstance(item, dict) and item.get("_realigned", False) for item in ltm_raw)
                memory_candidates.count(conn, self.bot, gid, now, "realigned", fixed)
                for metric, n in (("proposed", len(ltm_raw)), ("accepted", written), ("rejected", len(rejected))):
                    memory_candidates.count(conn, self.bot, gid, now, metric, n)
            memory_candidates.retain(conn, self.bot, gid, usable, signature, now, lifetime,
                                     quiet=quiet, rejected=rejected if may_save else [],
                                     speakers=dependencies, segments=synthesis_old)
            return written

        with self.db.transaction() as conn:
            if not self._archive_enabled(conn) or not memory_candidates.enabled(conn, self.bot, gid):
                conn.execute(
                    "UPDATE group_context_archives SET lease='', lease_until=0 WHERE bot=? AND gid=? AND lease=?",
                    (self.bot, gid, lease),
                )
                return
            current = conn.execute(
                "SELECT lease, epoch, version, segments_json, cutoff_at, cutoff_message_id FROM group_context_archives WHERE bot=? AND gid=?",
                (self.bot, gid),
            ).fetchone()
            if (
                not current
                or current["lease"] != lease
                or int(current["epoch"]) != group_epoch
                or int(current["version"]) != archive_version
                or gid not in self._allowed_groups(conn)
            ):
                return
            try:
                cur_segments = json.loads(current["segments_json"] or "[]")
            except (TypeError, ValueError):
                cur_segments = []
            commit_now = self.clock()
            commit_cutoff = commit_now - lifetime
            if start_at < commit_cutoff or not all(conn.execute(
                "SELECT 1 FROM group_context_buffer WHERE bot=? AND gid=? AND message_id=? AND at=? AND epoch=?",
                (self.bot, gid, r["message_id"], r["at"], group_epoch)).fetchone() for r in usable):
                conn.execute("UPDATE group_context_archives SET lease='',lease_until=0 WHERE bot=? AND gid=? AND lease=?",
                             (self.bot, gid, lease))
                return
            if quiet:
                # Success marks each source in the same transaction as its memory. The buffer,
                # short summary, segment order and cutoff are left intact.
                conn.execute("UPDATE group_context_archives SET lease='',lease_until=0 WHERE bot=? AND gid=? AND lease=?",
                             (self.bot, gid, lease))
                if (not self._ltm_enabled(conn) or not chat_runtime.controls(self.db, self.bot, gid)["quiet_memory"]
                        or self.memory_store.get_epoch(gid, conn=conn) != ltm_epoch):
                    return
                if is_retry:
                    chat_runtime.record(conn, self.bot, gid, "compression_retry", "recovered", now=commit_now)
                saved = persist(conn, commit_now)
                chat_runtime.record(conn, self.bot, gid, "compression", "quiet_saved" if saved else "quiet_ignored",
                                    n=len(usable), now=commit_now, ms=(time.monotonic() - started) * 1000)
                return
            if is_retry:
                chat_runtime.record(conn, self.bot, gid, "compression_retry", "recovered", now=commit_now)
            cur_reset = _state_value(conn, "group_context_reset", scope_key, {}) or {}
            cur_reset_at = float(cur_reset["at"]) if cur_reset.get("at") else 0.0
            segments = self._filter_segments(cur_segments, now=commit_now, reset_at=cur_reset_at, gid=gid)
            segments = memory_events.filter_segments(segments,memory_events.rules(conn, self.bot, gid, now=self.clock()))
            new_seg_valid = bool(segment_summary) and start_at >= commit_cutoff and end_at >= commit_cutoff
            expected_old_window = (
                (segments[-(MAX_SEGMENTS - 1):] if MAX_SEGMENTS > 1 else [])
                if new_seg_valid
                else segments[-MAX_SEGMENTS:]
            )

            def _seg_sig(segs: list[dict[str, Any]]) -> list[tuple[Any, Any, Any]]:
                return [(s.get("start_at"), s.get("end_at"), s.get("text")) for s in segs]

            surviving_still_valid = self._filter_segments(surviving_old, now=commit_now, reset_at=cur_reset_at, gid=gid)
            sources_expired = len(surviving_still_valid) != len(surviving_old)
            sources_changed = sources_expired or (_seg_sig(expected_old_window) != _seg_sig(surviving_old))
            if new_seg_valid:
                segments.append(
                    {
                        "start_at": start_at,
                        "end_at": end_at,
                        "text": segment_summary, "last_id": cutoff_mid,
                        **memory_topics.metadata(source,threads,ltm_raw),
                        **({"quiet_extracted": True} if batch[0]["extracted"] else {}),
                        "speakers": list(batch_speakers),
                        "speaker_names": batch_names[:10],
                    }
                )
                segments.sort(key=lambda seg: (seg["end_at"], seg.get("last_id", "")))
                segments = segments[-MAX_SEGMENTS:]
            if sources_changed or (segment_summary and not new_seg_valid) or not rolling_summary:
                final_summary = self._rebuild_summary(segments)
            else:
                final_summary = rolling_summary
            conn.execute(
                "UPDATE group_context_archives SET summary=?, segments_json=?, cutoff_at=?, cutoff_message_id=?,"
                "updated_at=?, lease='', lease_until=0, error='' WHERE bot=? AND gid=? AND lease=?",
                (
                    redact_privacy(final_summary, known_ids=known_ids, limit=self.short_max_chars),
                    json.dumps(segments, ensure_ascii=False),
                    max(current["cutoff_at"], end_at),
                    max((end_at, cutoff_mid), (current["cutoff_at"], current["cutoff_message_id"]))[1],
                    commit_now,
                    self.bot,
                    gid,
                    lease,
                ),
            )
            chat_runtime.record(conn, self.bot, gid, "compression", "done" if segment_summary else "ignored",
                                n=len(batch), now=commit_now, ms=(time.monotonic() - started) * 1000)
            persist(conn, commit_now)
            memory_candidates.count(conn, self.bot, gid, commit_now, "short_success")
            chat_runtime.record(conn, self.bot, gid, "memory_wait", "done", now=commit_now,
                                ms=max(0, commit_now-eligible_at)*1000)
            used = {row["message_id"] for row in usable}
            conn.executemany("DELETE FROM group_context_buffer WHERE bot=? AND gid=? AND message_id=?",
                             [(self.bot, gid, r["message_id"]) for r in batch if r["message_id"] not in used])

    def reset_group(self, gid: int, *, conn=None, clear_long_term: bool = True) -> None:
        if conn is None:
            with self.db.transaction() as tx:
                return self.reset_group(gid, conn=tx, clear_long_term=clear_long_term)
        gid = int(gid)
        memory_candidates.purge(conn, self.bot, gid)
        conn.execute("DELETE FROM group_memory_processing WHERE bot=? AND gid=?", (self.bot, gid))
        conn.execute("DELETE FROM group_context_buffer WHERE bot=? AND gid=?", (self.bot, gid))
        conn.execute("INSERT OR IGNORE INTO group_context_archives(bot,gid) VALUES(?,?)", (self.bot, gid))
        conn.execute(
            "UPDATE group_context_archives SET summary='', segments_json='[]', cutoff_at=0, cutoff_message_id='',"
            "epoch=epoch+1, version=version+1, updated_at=?, lease='', lease_until=0, error='' WHERE bot=? AND gid=?",
            (self.clock(), self.bot, gid),
        )
        if not clear_long_term:
            conn.execute("DELETE FROM group_memory_traces WHERE bot=? AND gid=? AND short_at>0",(self.bot,gid))
        if clear_long_term:
            self.memory_store.reset_group(gid, conn=conn)

    def clear_short(self, gid: int) -> None:
        self.reset_group(gid, clear_long_term=False)

    def reset_member(self, gid: int, uid: int, *, conn=None) -> None:
        if conn is None:
            with self.db.transaction() as tx:
                return self.reset_member(gid, uid, conn=tx)
        gid, uid = int(gid), int(uid)
        conn.execute(
            "DELETE FROM group_context_buffer WHERE bot=? AND gid=? AND speaker_id=?",
            (self.bot, gid, uid),
        )
        conn.execute("INSERT OR IGNORE INTO group_context_archives(bot,gid) VALUES(?,?)", (self.bot, gid))
        row = conn.execute(
            "SELECT segments_json FROM group_context_archives WHERE bot=? AND gid=?",
            (self.bot, gid),
        ).fetchone()
        try:
            segments = json.loads(row["segments_json"] or "[]") if row else []
        except (TypeError, ValueError):
            segments = []
        remaining = [
            seg
            for seg in segments
            if isinstance(seg, dict) and uid not in (seg.get("speakers") or [])
        ]
        valid = self._filter_segments(remaining, now=self.clock(), gid=gid)
        rebuilt = self._rebuild_summary(valid)
        # Bump version (invalidates in-flight compaction) WITHOUT bumping epoch (keeps other members' buffer rows valid).
        conn.execute(
            "UPDATE group_context_archives SET summary=?, segments_json=?, version=version+1,"
            "updated_at=?, lease='', lease_until=0 WHERE bot=? AND gid=?",
            (rebuilt, json.dumps(valid, ensure_ascii=False), self.clock(), self.bot, gid),
        )
        self.memory_store.reset_member(gid, uid, conn=conn)

    def clear_group(self, gid: int) -> None:
        gid = int(gid)
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM group_context_buffer WHERE bot=? AND gid=?", (self.bot, gid))
            conn.execute("DELETE FROM group_context_archives WHERE bot=? AND gid=?", (self.bot, gid))
            conn.execute("DELETE FROM group_memory_processing WHERE bot=? AND gid=?", (self.bot, gid))
            conn.execute("DELETE FROM group_memory_metrics_daily WHERE bot=? AND gid=?", (self.bot, gid))
            self.memory_store.reset_group(gid, conn=conn)
