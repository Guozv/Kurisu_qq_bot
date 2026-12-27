"""Retry scheduling: only references live in the retry table, never copies of chat text."""
import json
import uuid

from packages.core.chat_runtime import record

SCHEMA = """
CREATE TABLE IF NOT EXISTS group_compaction_retry (
 bot INTEGER, gid INTEGER, message_id TEXT, chunk TEXT NOT NULL, depth INTEGER NOT NULL,
 attempts INTEGER NOT NULL, retry_at REAL NOT NULL, reason TEXT NOT NULL,
 PRIMARY KEY(bot,gid,message_id),
 FOREIGN KEY(bot,gid,message_id) REFERENCES group_context_buffer(bot,gid,message_id) ON DELETE CASCADE
);
"""
ERRORS = frozenset({
    "invalid_compaction_payload", "missing_compaction_fields", "invalid_compaction_field_types",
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


def pick(rows, now, *, maximum, span, lifetime, last_failed=False):
    # Give an untried batch a turn even when an older single row keeps failing.
    ready = [r for r in rows if (r["retry_at"] or 0) <= now]
    if not ready:
        return []
    # Even a stream of expiring, broken chunks must leave a turn for untried work.
    # The archive stores the previous outcome across ticks and process restarts.
    if last_failed and any(not r["attempts"] for r in ready):
        ready = [r for r in ready if not r["attempts"]]
    # A due retry near expiry must also make progress under continuous traffic.
    # Backoff still applies. Within the final ten minutes serve the oldest first.
    def priority(row):
        remaining = row["at"] + lifetime - now
        attempts = row["attempts"] or 0
        if remaining <= 600:
            return (0, remaining, attempts)
        return (2 if attempts >= 2 else 1, remaining > 7200, attempts, row["at"])
    first = min(ready, key=priority)
    return [r for r in ready if r["chunk"] == first["chunk"]
            and first["at"] <= r["at"] <= first["at"] + span][:maximum]


def defer(conn, bot, gid, batch, now, lifetime, error, *, ms=0):
    attempt = (batch[0]["attempts"] or 0) + 1
    depth = batch[0]["depth"] or 0
    urgent = now - batch[0]["at"] >= lifetime - 7200
    # Subdivide full batches immediately. Small non-urgent batches get one retry intact.
    split = len(batch) > 1 and depth < 3 and (urgent or len(batch) > 12 or attempt > 1)
    mid = (len(batch) + 1) // 2 if split else len(batch)
    delay = 120 if split or attempt == 1 else min(900 if urgent else 1800, 120 * 2 ** min(attempt, 4))
    if urgent:
        # Leave a further opportunity to recover before expiry, at the normal group cooldown or later.
        remaining = lifetime - (now - batch[0]["at"])
        delay = min(delay, max(120, (remaining - 60) / 2))
    for part in (batch[:mid], batch[mid:]):
        chunk = uuid.uuid4().hex
        for row in part:
            conn.execute(
                "INSERT OR REPLACE INTO group_compaction_retry "
                "SELECT bot,gid,message_id,?,?,?,?,? FROM group_context_buffer "
                "WHERE bot=? AND gid=? AND message_id=? AND epoch=? AND at>=?",
                (chunk, depth + int(split), attempt, now + delay, error, bot, gid, row["message_id"],
                 row["epoch"], now - lifetime))
    record(conn, bot, gid, "compression", error, n=len(batch), now=now, ms=ms)
