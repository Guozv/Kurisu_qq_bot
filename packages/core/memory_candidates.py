"""Failed individual claims retain references to the original, TTL-bounded buffer only."""

import json

from . import chat_runtime, memory_evidence

MAX_ATTEMPTS = 2


def enabled(conn, bot, gid):
    for scope in (f"{bot}:group:{gid}", str(bot)):
        row = conn.execute(
            "SELECT value FROM state WHERE namespace='chat_controls' AND key=?", (scope,)
        ).fetchone()
        if row and type(value := json.loads(row[0]).get("memory_processing")) is bool:
            return value
    return True


def count(conn, bot, gid, now, metric, n=1):
    if n:
        conn.execute(
            "INSERT INTO group_memory_metrics_daily VALUES(?,?,?,?,?) "
            "ON CONFLICT(bot,gid,day,metric) DO UPDATE SET n=n+excluded.n",
            (bot, gid, int((now + 28800) // 86400), metric, n),
        )


def seen(conn, bot, gid, mid, now):
    return conn.execute(
        "SELECT 1 FROM group_memory_processing WHERE bot=? AND gid=? AND message_id=? AND expires>?",
        (bot, gid, str(mid), now),
    ).fetchone()


def retain(conn, bot, gid, rows, batch, now, lifetime, *, quiet, rejected, speakers, segments):
    """Quiet sources stay in the window. Hold ordinary overflow only until the last retry ends."""
    scope = bot, gid
    expires = min([rows[0]["at"], *(s.get("start_at", s["end_at"]) for s in segments)]) + lifetime
    keys = [(bot, gid, r["message_id"]) for r in rows]
    conn.executemany("DELETE FROM group_compaction_retry WHERE bot=? AND gid=? AND message_id=?", keys)
    processed = conn.executemany(
        "INSERT OR IGNORE INTO group_memory_processing VALUES(?,?,?,?,0,?)",
        [(*key, batch, row["at"] + lifetime) for key, row in zip(keys, rows)],
    )
    # The same message can first be seen in a quiet window, then slide out later.
    count(conn, *scope, now, "processed", processed.rowcount)
    if rejected and expires > now:
        deps = json.dumps([s["last_id"] for s in segments if s.get("last_id")])
        for failure in rejected:
            count(conn, *scope, now, "reason." + failure.reason)
            if failure.reason in memory_evidence.TERMINAL:
                count(conn, *scope, now, "discarded")
                continue
            if not failure.topic:
                count(conn, *scope, now, "unrepairable")
                continue
            conn.execute(
                "INSERT OR IGNORE INTO group_memory_candidates VALUES(?,?,?,?,?,?,0,?,?,?,?,?,?,?)",
                (
                    *scope,
                    batch,
                    failure.slot,
                    failure.topic,
                    failure.reason,
                    now + min(120, (expires - now) / 3),
                    expires,
                    json.dumps(speakers),
                    deps,
                    int(quiet),
                    len(rows),
                    now,
                ),
            )
        conn.execute(
            "UPDATE group_context_archives SET error=? WHERE bot=? AND gid=?", (rejected[0].reason, *scope)
        )
    if quiet:
        conn.executemany("INSERT OR IGNORE INTO group_quiet_extracted VALUES(?,?,?)", keys)
        return
    # A quiet source can subsequently slide out of the live window while a repair is pending.
    conn.executemany(
        "UPDATE group_memory_processing AS p SET held=1 WHERE bot=? AND gid=? AND message_id=? "
        "AND EXISTS(SELECT 1 FROM group_memory_candidates c WHERE c.bot=p.bot AND c.gid=p.gid AND c.batch=p.batch)",
        keys,
    )
    conn.executemany(
        "DELETE FROM group_context_buffer AS b WHERE bot=? AND gid=? AND message_id=? AND NOT EXISTS "
        "(SELECT 1 FROM group_memory_processing p WHERE p.bot=b.bot AND p.gid=b.gid "
        "AND p.message_id=b.message_id AND p.held=1)",
        keys,
    )


def release(conn, bot, gid, batch):
    scope = bot, gid, batch
    if conn.execute(
        "SELECT 1 FROM group_memory_candidates WHERE bot=? AND gid=? AND batch=?", scope
    ).fetchone():
        return
    conn.execute(
        "DELETE FROM group_context_buffer WHERE bot=? AND gid=? AND message_id IN "
        "(SELECT message_id FROM group_memory_processing WHERE bot=? AND gid=? AND batch=? AND held=1)",
        (bot, gid, *scope),
    )
    conn.execute("UPDATE group_memory_processing SET held=0 WHERE bot=? AND gid=? AND batch=?", scope)


def purge(conn, bot, gid, uid=None, *, topic=None):
    args = (bot, gid) if uid is None else (bot, gid, uid)
    where = "bot=? AND gid=?"
    if uid is not None:
        where += " AND ? IN (SELECT value FROM json_each(speakers))"
    if topic is not None:
        where += " AND lower(topic)=lower(?)"
        args = (*args, topic)
    batches = conn.execute(
        "SELECT DISTINCT batch FROM group_memory_candidates WHERE " + where, args
    ).fetchall()
    conn.execute("DELETE FROM group_memory_candidates WHERE " + where, args)
    for (batch,) in batches:
        release(conn, bot, gid, batch)


def expire(conn, bot, now, gid=None):
    cond = "bot=? AND expires<=?" + (" AND gid=?" if gid is not None else "")
    args = (bot, now) if gid is None else (bot, now, gid)
    rows = conn.execute(
        "SELECT gid,batch,count(*) FROM group_memory_candidates WHERE " + cond + " GROUP BY gid,batch", args
    ).fetchall()
    if rows:
        conn.execute("DELETE FROM group_memory_candidates WHERE " + cond, args)
        for group, batch, n in rows:
            count(conn, bot, group, now, "expired", n)
            release(conn, bot, group, batch)
    conn.execute("DELETE FROM group_memory_processing WHERE " + cond, args)


def finish(conn, job, now, success, reason):
    bot, gid, batch, slot = (job[key] for key in ("bot", "gid", "batch", "slot"))
    key = bot, gid, batch, slot
    chat_runtime.record(conn, bot, gid, "compression_retry", "recovered" if success else "failed", now=now)
    if not success:
        count(conn, bot, gid, now, "reason." + reason)
    attempts = conn.execute(
        "SELECT attempts FROM group_memory_candidates WHERE bot=? AND gid=? AND batch=? AND slot=?", key
    ).fetchone()[0]
    terminal = reason in memory_evidence.TERMINAL
    if success or terminal or attempts >= MAX_ATTEMPTS:
        count(conn, bot, gid, now, "recovered" if success else "discarded" if terminal else "exhausted")
        conn.execute("DELETE FROM group_memory_candidates WHERE bot=? AND gid=? AND batch=? AND slot=?", key)
        release(conn, bot, gid, batch)
    else:
        conn.execute(
            "UPDATE group_memory_candidates SET reason=?,due=? WHERE bot=? AND gid=? AND batch=? AND slot=?",
            (reason, now + min(120 if reason in {"timeout", "provider_error"} else 480, (job["expires"] - now) / 2), *key),
        )
