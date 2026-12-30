"""Scheduling outside the recent-message window. Work is still claimed under SQLite leases."""

from dataclasses import dataclass


def interval(pending):
    if pending > 100:
        return 15
    if pending > 40:
        return 30
    if pending > 10:
        return 60
    return 120


@dataclass
class Work:
    gid: int
    pending: int = 0
    first: float = float("inf")
    fresh: bool = False
    retry: bool = False
    candidate: float = float("inf")


def plan(conn, bot, now, window, quiet_age, lifetime):
    groups = {}
    # Use the same deterministic boundary as _compact_group, including same-second messages.
    for row in conn.execute(
        """
        WITH queue AS (
          SELECT b.gid,b.at,b.role,q.message_id AS inspected,r.chunk,r.retry_at,
                 row_number() OVER (PARTITION BY b.gid ORDER BY b.at DESC,b.message_id DESC) pos,
                 count(*) OVER (PARTITION BY b.gid) size
          FROM group_context_buffer b
          LEFT JOIN group_quiet_extracted q USING(bot,gid,message_id)
          LEFT JOIN group_compaction_retry r USING(bot,gid,message_id)
          LEFT JOIN group_memory_processing p USING(bot,gid,message_id)
          WHERE b.bot=? AND coalesce(p.held,0)=0)
        SELECT gid,sum(pos>?),min(CASE WHEN coalesce(retry_at,0)<=? THEN at END),max(chunk IS NULL),max(chunk IS NOT NULL AND retry_at<=?)
        FROM queue WHERE pos>? OR (size<=? AND inspected IS NULL AND role='user' AND at<=?)
        GROUP BY gid""",
        (bot, window, now, now, window, window, now - quiet_age),
    ):
        gid, pending, first, fresh, retry = row
        groups[gid] = Work(
            gid, pending, first + lifetime if first is not None else float("inf"), fresh, retry
        )
    for gid, expiry in conn.execute(
        "SELECT gid,min(expires) FROM group_memory_candidates WHERE bot=? AND due<=? GROUP BY gid", (bot, now)
    ):
        groups.setdefault(gid, Work(gid)).candidate = expiry
    return sorted(groups.values(), key=lambda task: min(task.first, task.candidate))


def choose(task, now, fresh_turns):
    has_claim = task.candidate != float("inf")
    urgent = min(task.first, task.candidate) - now <= 7200
    retry = not task.fresh or fresh_turns >= (1 if urgent else 3)
    if urgent:
        candidate_first = has_claim and (task.candidate <= task.first or (retry and not task.retry))
    else:
        candidate_first = has_claim and retry and (not task.retry or task.candidate <= task.first)
    prefer_retry = task.retry and retry
    return candidate_first, prefer_retry
