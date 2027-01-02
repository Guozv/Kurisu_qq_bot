"""Share one transcript across due siblings. Budgets and receipts stay per candidate."""

from __future__ import annotations

import json
import uuid
from contextlib import closing

from packages.core.model_center import pins
from . import chat_runtime, compaction_protocol, compaction_queue, memory_candidates, memory_topics
from .compaction_source import Source


def _key(job):
    return tuple(job[field] for field in ("bot", "gid", "batch", "slot"))


def _claim(conn, bot, gid, now, quiet):
    # Only identical due source batches with equal budgets may share a provider call.
    first = conn.execute(
        "SELECT * FROM group_memory_candidates WHERE bot=? AND gid=? AND due<=? AND expires>? "
        "AND (quiet=0 OR ?) ORDER BY expires,due,slot LIMIT 1",
        (bot, gid, now, now, quiet),
    ).fetchone()
    if not first:
        return []
    return conn.execute(
        "SELECT * FROM group_memory_candidates WHERE bot=? AND gid=? AND batch=? AND due<=? "
        "AND expires=? AND quiet=? AND attempts=? ORDER BY slot LIMIT 3",
        (bot, gid, first["batch"], now, first["expires"], first["quiet"], first["attempts"]),
    ).fetchall()


def _reserve(conn, jobs, now):
    for job in jobs:
        if not conn.execute(
            "UPDATE group_memory_candidates SET attempts=attempts+1,due=? "
            "WHERE bot=? AND gid=? AND batch=? AND slot=? AND attempts<?",
            (now + 120, *_key(job), memory_candidates.MAX_ATTEMPTS),
        ).rowcount:
            raise ValueError("retry_budget")
    memory_candidates.count(conn, jobs[0]["bot"], jobs[0]["gid"], now, "repair_attempts")


def _results(items, source, jobs):
    known = {job["topic"] for job in jobs}
    by_topic = {}
    for item in items:
        topic = item.topic if isinstance(item, compaction_protocol.Rejected) else item["topic"].strip()
        if topic in known:
            by_topic.setdefault(topic, []).append(item)
    humans = {
        seq
        for seq, alias in source.routing["speaker_aliases"].items()
        if alias != "机器人" and source.transcript[seq - 1]["text"]
    }
    decisions = {}
    seen = set()
    for job in jobs:
        topic, slot = job["topic"], job["slot"]
        matches = by_topic.get(topic, [])
        if topic in seen:
            decisions[slot] = ([], "duplicate_claim")
            continue
        seen.add(topic)
        if not matches:
            # Empty list is an explicit answer. A malformed response is handled by the parser.
            decisions[slot] = ([], "no_support" if not items or by_topic else "invalid_ltm_entry")
            continue
        if len(matches) != 1:
            decisions[slot] = ([], "invalid_ltm_entry")
            continue
        item = matches[0]
        if isinstance(item, compaction_protocol.Rejected):
            decisions[slot] = ([], item.reason)
            continue
        try:
            compaction_protocol.validate_entry(item, True, source.known_ids, humans, len(source.rows))
            entries, _ = source.resolve([item], bool(job["quiet"]), [])
            if entries:
                entries[0]["speakers"] = json.loads(job["speakers"])
                entries[0]["source_segments"] = json.loads(job["segments"])
            decisions[slot] = (entries, "superseded" if entries else "no_support")
        except (TypeError, ValueError) as exc:
            decisions[slot] = ([], compaction_queue.reason(exc))
    return decisions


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
        jobs = _claim(conn, bot, gid, now, chat_runtime.controls(archive.db, bot, gid)["quiet_memory"])
        if not jobs:
            return False
        first = jobs[0]
        batch = first["batch"]
        rows = conn.execute(
            "SELECT b.*,t.parent AS topic_parent FROM group_context_buffer b JOIN group_memory_processing p USING(bot,gid,message_id) "
            "LEFT JOIN group_topic_edges t USING(bot,gid,message_id) "
            "WHERE b.bot=? AND b.gid=? AND p.batch=? AND b.epoch=? AND b.at>? ORDER BY b.at,b.message_id",
            (*scope, batch, row["epoch"], now - min(86400, archive.short_ttl_seconds)),
        ).fetchall()
        if not rows or any(len(rows) != job["size"] or job["attempts"] >= memory_candidates.MAX_ATTEMPTS for job in jobs):
            conn.executemany(
                "DELETE FROM group_memory_candidates WHERE bot=? AND gid=? AND batch=? AND slot=?",
                [_key(job) for job in jobs],
            )
            memory_candidates.release(conn, *scope, batch)
            memory_candidates.count(conn, *scope, now, "exhausted", len(jobs))
            return False
        revision = pins.recall(conn, bot, "compaction", f"{gid}:{rows[0]['message_id']}")
        epoch = archive.memory_store.get_epoch(gid, conn=conn)
        _reserve(conn, jobs, now)
        conn.execute(
            "UPDATE group_context_archives SET lease=?,lease_until=? WHERE bot=? AND gid=?",
            (lease, now + 120, *scope),
        )

    def valid(conn):
        check = archive._archive_row(conn, gid)
        return (
            check
            and check["lease"] == lease
            and check["epoch"] == row["epoch"]
            and check["version"] == row["version"]
            and first["expires"] > archive.clock()
            and enabled(conn)
            and archive.memory_store.get_epoch(gid, conn=conn) == epoch
            and (not first["quiet"] or chat_runtime.controls(archive.db, bot, gid)["quiet_memory"])
            and all(
                conn.execute(
                    "SELECT 1 FROM group_memory_candidates WHERE bot=? AND gid=? AND batch=? AND slot=?",
                    _key(job),
                ).fetchone()
                for job in jobs
            )
        )

    def allowed():
        with closing(archive.db.connect()) as conn:
            return bool(valid(conn))

    def reserve_fallback():
        with archive.db.transaction() as conn:
            if not valid(conn):
                raise ValueError("retry_budget")
            _reserve(conn, jobs, archive.clock())

    source = Source(archive, gid, [dict(r) for r in rows], [{"speakers": json.loads(first["speakers"])}])
    payload = {"messages": source.transcript, "recent_segments": [], "extract_long_term": True}
    if len(jobs) == 1:
        payload["repair_topic"] = first["topic"]
    else:
        payload["repair_topics"] = list(dict.fromkeys(j["topic"] for j in jobs))
    try:
        if chat_runtime.controls(archive.db,bot,gid)["topics"]:
            await memory_topics.cluster(source)
        _, _, items, _ = await archive._invoke_compaction_llm(
            payload,
            gid=gid,
            allowed=allowed,
            known_ids=source.known_ids,
            retry_reason=first["reason"],
            model_revision=revision,
            before_fallback=reserve_fallback,
            **source.routing,
        )
        decisions = _results(items, source, jobs)
    except Exception as exc:
        decisions = {j["slot"]: ([], compaction_queue.reason(exc)) for j in jobs}
    with archive.db.transaction() as conn:
        current = archive.clock()
        if valid(conn):
            failures = []
            for job in jobs:
                entries, reason = decisions[job["slot"]]
                saved = entries and archive.memory_store.upsert_memories(
                    gid, entries, epoch=row["epoch"], expected_epoch=epoch, conn=conn
                )
                if not saved:
                    failures.append(reason)
                memory_candidates.finish(conn, job, current, bool(saved), reason)
            conn.execute(
                "UPDATE group_context_archives SET error=? WHERE bot=? AND gid=?",
                (failures[0] if failures else "", *scope),
            )
        conn.execute(
            "UPDATE group_context_archives SET lease='',lease_until=0 WHERE bot=? AND gid=? AND lease=?",
            (*scope, lease),
        )
        memory_candidates.expire(conn, bot, current, gid)
    return True
