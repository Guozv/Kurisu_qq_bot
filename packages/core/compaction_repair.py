"""Repair one candidate under the same group lease as normal compaction."""

import json
import uuid
from contextlib import closing

from . import chat_runtime, compaction_protocol, compaction_queue, memory_candidates
from .compaction_source import Source


async def repair(archive, gid):
    bot, now = archive.bot, archive.clock()
    scope = bot, gid
    lease = uuid.uuid4().hex

    def enabled(conn):
        return (
            archive._archive_enabled(conn)
            and archive._ltm_enabled(conn)
            and gid in archive._allowed_groups(conn)
            and memory_candidates.enabled(conn, bot, gid)
        )

    with archive.db.transaction() as conn:
        if not enabled(conn):
            return False
        row = archive._archive_row(conn, gid)
        if not row or row["lease_until"] > now:
            return False
        quiet = chat_runtime.controls(archive.db, bot, gid)["quiet_memory"]
        job = conn.execute(
            "SELECT * FROM group_memory_candidates WHERE bot=? AND gid=? AND due<=? AND expires>? "
            "AND (quiet=0 OR ?) ORDER BY expires,due,slot LIMIT 1",
            (*scope, now, now, quiet),
        ).fetchone()
        if not job:
            return False
        batch = job["batch"]
        key = (*scope, batch, job["slot"])
        rows = conn.execute(
            "SELECT b.* FROM group_context_buffer b JOIN group_memory_processing p USING(bot,gid,message_id) "
            "WHERE b.bot=? AND b.gid=? AND p.batch=? AND b.epoch=? AND b.at>? ORDER BY b.at,b.message_id",
            (*scope, batch, row["epoch"], now - min(86400, archive.short_ttl_seconds)),
        ).fetchall()
        if len(rows) != job["size"] or job["attempts"] >= memory_candidates.MAX_ATTEMPTS:
            conn.execute(
                "DELETE FROM group_memory_candidates WHERE bot=? AND gid=? AND batch=? AND slot=?", key
            )
            memory_candidates.release(conn, *scope, batch)
            memory_candidates.count(conn, *scope, now, "exhausted")
            return False
        epoch = archive.memory_store.get_epoch(gid, conn=conn)
        # Reserve before leaving SQLite. A crashed worker cannot reset the attempt budget.
        conn.execute(
            "UPDATE group_memory_candidates SET attempts=attempts+1,due=? "
            "WHERE bot=? AND gid=? AND batch=? AND slot=?",
            (now + 120, *key),
        )
        conn.execute(
            "UPDATE group_context_archives SET lease=?,lease_until=? WHERE bot=? AND gid=?",
            (lease, now + 120, *scope),
        )
        memory_candidates.count(conn, *scope, now, "repair_attempts")

    def valid(conn):
        check = archive._archive_row(conn, gid)
        return (
            check
            and check["lease"] == lease
            and check["epoch"] == row["epoch"]
            and check["version"] == row["version"]
            and job["expires"] > archive.clock()
            and enabled(conn)
            and archive.memory_store.get_epoch(gid, conn=conn) == epoch
            and (not job["quiet"] or chat_runtime.controls(archive.db, bot, gid)["quiet_memory"])
            and conn.execute(
                "SELECT 1 FROM group_memory_candidates WHERE bot=? AND gid=? AND batch=? AND slot=?", key
            ).fetchone()
            is not None
        )

    def allowed():
        with closing(archive.db.connect()) as conn:
            return bool(valid(conn))

    def reserve_fallback():
        # An attempted Qwen request and its original-provider fallback count separately.
        with archive.db.transaction() as conn:
            if (
                not valid(conn)
                or not conn.execute(
                    "UPDATE group_memory_candidates SET attempts=attempts+1 "
                    "WHERE bot=? AND gid=? AND batch=? AND slot=? AND attempts<?",
                    (*key, memory_candidates.MAX_ATTEMPTS),
                ).rowcount
            ):
                raise ValueError("retry_budget")
            memory_candidates.count(conn, *scope, archive.clock(), "repair_attempts")

    source = Source(archive, gid, rows, [{"speakers": json.loads(job["speakers"])}])
    payload = {
        "messages": source.transcript,
        "recent_segments": [],
        "extract_long_term": True,
        "repair_topic": job["topic"],
    }
    entries = []
    reason = "missing_human_evidence"
    try:
        _, _, items, _ = await archive._invoke_compaction_llm(
            payload,
            gid=gid,
            allowed=allowed,
            known_ids=source.known_ids,
            retry_reason=job["reason"],
            before_fallback=reserve_fallback,
            **source.routing,
        )
        archive._provider_result("")
        if len(items) == 1:
            item = items[0]
            if isinstance(item, compaction_protocol.Rejected):
                reason = item.reason
            elif item["topic"].strip() == job["topic"]:
                humans = {
                    seq
                    for seq, alias in source.routing["speaker_aliases"].items()
                    if alias != "机器人" and source.transcript[seq - 1]["text"]
                }
                compaction_protocol.validate_entry(item, True, source.known_ids, humans, len(rows))
                entries, _ = source.resolve(items, bool(job["quiet"]), [])
                if entries:
                    entries[0]["speakers"] = json.loads(job["speakers"])
                    entries[0]["source_segments"] = json.loads(job["segments"])
    except Exception as exc:
        reason = compaction_queue.reason(exc)
        archive._provider_result(reason)
    with archive.db.transaction() as conn:
        current = archive.clock()
        if valid(conn):
            saved = entries and archive.memory_store.upsert_memories(
                gid, entries, epoch=row["epoch"], expected_epoch=epoch, conn=conn
            )
            memory_candidates.finish(conn, job, current, bool(saved), reason)
            conn.execute(
                "UPDATE group_context_archives SET error=? WHERE bot=? AND gid=?",
                ("" if saved else reason, *scope),
            )
        conn.execute(
            "UPDATE group_context_archives SET lease='',lease_until=0 WHERE bot=? AND gid=? AND lease=?",
            (*scope, lease),
        )
        memory_candidates.expire(conn, bot, current, gid)
    return True
