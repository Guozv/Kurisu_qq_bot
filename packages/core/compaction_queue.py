"""Retry scheduling: only references live in the retry table, never copies of chat text."""
import hashlib
import json
import uuid

from packages.core.chat_runtime import record
from .memory_evidence import TERMINAL

SCHEMA = """
CREATE TABLE IF NOT EXISTS group_compaction_retry (
 bot INTEGER, gid INTEGER, message_id TEXT, chunk TEXT NOT NULL, depth INTEGER NOT NULL,
 attempts INTEGER NOT NULL, retry_at REAL NOT NULL, reason TEXT NOT NULL,
 PRIMARY KEY(bot,gid,message_id),
 FOREIGN KEY(bot,gid,message_id) REFERENCES group_context_buffer(bot,gid,message_id) ON DELETE CASCADE
);
CREATE TRIGGER IF NOT EXISTS evict_compaction_stage AFTER DELETE ON group_compaction_retry
BEGIN
 DELETE FROM group_compaction_stages WHERE bot=OLD.bot AND gid=OLD.gid AND chunk=OLD.chunk;
END;
"""
ERRORS = TERMINAL | frozenset({
    "invalid_compaction_payload", "missing_compaction_fields", "invalid_compaction_field_types",
    "missing_human_evidence", "invalid_evidence_index", "nonhuman_evidence",
    "ambiguous_quote", "unmatched_quote",
    "invalid_ignorable_flag", "invalid_ltm_entry", "suspect_ltm_entry", "empty_ltm_fields",
    "suspect_compaction_summary", "contradictory_ignorable_payload", "empty_compaction_summary",
})


def reason(exc):
    if isinstance(exc, json.JSONDecodeError):
        return "invalid_json"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if type(exc) is ValueError and str(exc) in ERRORS:
        return str(exc)
    return "invalid_response" if isinstance(exc, (ValueError, TypeError)) else "provider_error"


def pick(rows, now, *, maximum, span, lifetime, last_failed=False, prefer_retry=False):
    # Give an untried batch a turn even when an older single row keeps failing.
    ready = [r for r in rows if (r["retry_at"] or 0) <= now]
    if not ready:
        return []
    # Even a stream of expiring, broken chunks must leave a turn for untried work.
    # The archive stores the previous outcome across ticks and process restarts.
    if prefer_retry and any(r["chunk"] for r in ready):
        ready = [r for r in ready if r["chunk"]]
    elif last_failed and any(not r["chunk"] for r in ready):
        ready = [r for r in ready if not r["chunk"]]
    # A due retry near expiry must also make progress under continuous traffic.
    # Backoff still applies. Within the final ten minutes serve the oldest first.
    def priority(row):
        remaining = row["at"] + lifetime - now
        attempts = row["attempts"] or 0
        if remaining <= 600 or (prefer_retry and remaining <= 7200):
            return (0, remaining, attempts)
        return (2 if attempts >= 2 else 1, remaining > 7200, attempts, row["at"])
    first = min(ready, key=priority)
    return [r for r in ready if r["chunk"] == first["chunk"]
            and first["at"] <= r["at"] <= first["at"] + span][:maximum]


def signature(rows, version, ltm_epoch, extract, *, route=""):
    # Cache only a validated, source-isolated summary, never the raw transcript or provider response.
    source = [(r["message_id"], r["speaker_id"], r["text"], r["at"], r["epoch"]) for r in rows]
    fields = [source, version, ltm_epoch, extract]
    if route:
        fields.append(route)
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def discard(conn, bot, gid, rows, now, cause):
    if not rows:
        return
    counts = {}
    for row in rows:
        if row["reason"] == "exhausted":
            key = "already_counted"
        elif row["extracted"]:
            key = "extracted"
        elif row["role"] == "assistant":
            key = "bot"
        else:
            key = "unprocessed"
        counts[key] = counts.get(key, 0) + 1
    for key, n in counts.items():
        record(conn, bot, gid, cause, key, n=n, now=now)
    conn.executemany("DELETE FROM group_context_buffer WHERE bot=? AND gid=? AND message_id=?",
                     [(bot, gid, row["message_id"]) for row in rows])


def expire(conn, bot, cutoff, now, gid=None):
    for group, in conn.execute("SELECT DISTINCT gid FROM group_context_buffer WHERE bot=? AND at<?"
                               + (" AND gid=?" if gid is not None else ""),
                               (bot, cutoff) if gid is None else (bot, cutoff, gid)).fetchall():
        rows = conn.execute("SELECT b.message_id,b.role,r.reason,r.attempts,q.message_id IS NOT NULL AS extracted "
                            "FROM group_context_buffer b LEFT JOIN group_quiet_extracted q USING(bot,gid,message_id) "
                            "LEFT JOIN group_compaction_retry r USING(bot,gid,message_id) "
                            "WHERE b.bot=? AND b.gid=? AND b.at<?", (bot, group, cutoff)).fetchall()
        discard(conn, bot, group, rows, now, "expiry")


def defer(conn, bot, gid, batch, now, lifetime, error, *, ms=0, checkpoint=None, quiet=False):
    attempt = (batch[0]["attempts"] or 0) + 1
    depth = batch[0]["depth"] or 0
    urgent = now - batch[0]["at"] >= lifetime - 7200
    record(conn, bot, gid, "compression", error, n=len(batch), now=now, ms=ms)
    if batch[0]["chunk"]:
        conn.execute("DELETE FROM group_compaction_stages WHERE bot=? AND gid=? AND chunk=?",
                     (bot, gid, batch[0]["chunk"]))
    # Never replay an isolated segment when only the merge failed. Each child has its own budget.
    split = len(batch) > 1 and depth < 3 and (
        attempt >= 3 or (not checkpoint and (urgent or len(batch) > 12 or attempt > 1)))
    if attempt >= 3 and not split:
        if not quiet:
            discard(conn, bot, gid, batch, now, "exhausted")
        else:
            # Leave the active chat window intact. Retire these IDs until ordinary expiry.
            record(conn, bot, gid, "exhausted", "unprocessed", n=len(batch), now=now)
            conn.executemany("UPDATE group_compaction_retry SET reason='exhausted',retry_at=1e15 "
                             "WHERE bot=? AND gid=? AND message_id=?",
                             [(bot, gid, r["message_id"]) for r in batch])
        return
    mid = (len(batch) + 1) // 2 if split else len(batch)
    delay = 120 if split or attempt == 1 else min(900 if urgent else 1800, 120 * 2 ** min(attempt, 4))
    if urgent:
        # Leave a further opportunity to recover before expiry, at the normal group cooldown or later.
        remaining = lifetime - (now - batch[0]["at"])
        delay = min(delay, max(120, (remaining - 60) / 2))
    for part in (batch[:mid], batch[mid:]):
        if not part:
            continue
        chunk = uuid.uuid4().hex
        for row in part:
            conn.execute(
                "INSERT OR REPLACE INTO group_compaction_retry "
                "SELECT bot,gid,message_id,?,?,?,?,? FROM group_context_buffer "
                "WHERE bot=? AND gid=? AND message_id=? AND epoch=? AND at>=?",
                (chunk, depth + int(split), 0 if split else attempt, now + delay, error, bot, gid, row["message_id"],
                 row["epoch"], now - lifetime))
        if checkpoint and not split and conn.execute(
            "SELECT count(*) FROM group_compaction_retry WHERE bot=? AND gid=? AND chunk=?",
            (bot, gid, chunk)).fetchone()[0] == len(batch):
            conn.execute("INSERT INTO group_compaction_stages VALUES(?,?,?,?,?)", (bot, gid, chunk, *checkpoint))
