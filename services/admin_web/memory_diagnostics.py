"""Content-free processing counters and bounded, group-scoped operator requests."""

from collections import Counter

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from packages.core import memory_candidates
from packages.core.compaction_queue import ERRORS
from packages.core.profile_memory import packed


class Retry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ticket: str = Field(pattern=r"^[a-f0-9]{64}\.[012]\.[01]$")


def expedite(conn, bot, gid, ticket, now):
    batch, slot, attempts = ticket.split(".")
    if not memory_candidates.enabled(conn, bot, gid):
        raise HTTPException(409, "请先恢复本群的记忆处理。")
    changed = conn.execute(
        "UPDATE group_memory_candidates SET due=? WHERE bot=? AND gid=? AND batch=? AND slot=? "
        "AND expires>? AND attempts=? AND attempts<? AND due>? AND NOT EXISTS "
        "(SELECT 1 FROM group_context_archives WHERE bot=? AND gid=? AND lease_until>?)",
        (
            now,
            bot,
            gid,
            batch,
            int(slot),
            now,
            int(attempts),
            memory_candidates.MAX_ATTEMPTS,
            now,
            bot,
            gid,
            now,
        ),
    ).rowcount
    if not changed:
        raise HTTPException(409, "该候选已到期、正在处理或状态已变化，请刷新。")
    return {"queued": True}


def _percent(value, total):
    return round(value * 100 / total, 1) if total else None


def report(conn, bot, groups, now, days, single):
    params = (bot, packed(groups))
    day = int((now + 28800) // 86400)
    counts = Counter(
        dict(
            conn.execute(
                "SELECT metric,sum(n) FROM group_memory_metrics_daily "
                "WHERE bot=? AND gid IN (SELECT value FROM json_each(?)) AND day BETWEEN ? AND ? GROUP BY metric",
                (*params, day - days + 1, day),
            )
        )
    )
    pending, urgent, oldest = conn.execute(
        "SELECT count(*),coalesce(sum(expires<=?),0),min(created) FROM group_memory_candidates "
        "WHERE bot=? AND gid IN (SELECT value FROM json_each(?)) AND expires>?",
        (now + 7200, *params, now),
    ).fetchone()
    jobs = []
    if single and pending:
        for row in conn.execute(
            "SELECT batch,slot,attempts,reason,created,due,expires FROM group_memory_candidates "
            "WHERE bot=? AND gid=? AND expires>? ORDER BY expires,created,slot LIMIT 20",
            (bot, groups[0], now),
        ):
            batch, slot, attempts, reason, created, due, expires = row
            jobs.append(
                {
                    "ticket": f"{batch}.{slot}.{attempts}"
                    if attempts < memory_candidates.MAX_ATTEMPTS
                    else None,
                    "reason": reason if reason in ERRORS else "other",
                    "attempts": attempts,
                    "created": created,
                    "expires": expires,
                    "due": due,
                }
            )
    resolved = counts["recovered"] + counts["exhausted"] + counts["expired"] + counts["discarded"]
    return {
        "pending": pending,
        "urgent": urgent,
        "jobs": jobs,
        "max_attempts": memory_candidates.MAX_ATTEMPTS,
        "oldest_seconds": max(0, int(now - oldest)) if oldest is not None else None,
        "reasons": {k: counts["reason." + k] for k in ERRORS if counts["reason." + k]},
        "short_rate": _percent(counts["short_success"], counts["short_success"] + counts["short_failure"]),
        "first_rate": _percent(counts["accepted"], counts["proposed"]),
        "recovery_rate": _percent(counts["recovered"], resolved),
        **{
            key: counts[key]
            for key in (
                "proposed",
                "accepted",
                "rejected",
                "unrepairable",
                "repair_attempts",
                "recovered",
                "exhausted",
                "expired",
                "realigned",
                "placeholder_messages",
                "discarded",
            )
        },
    }
