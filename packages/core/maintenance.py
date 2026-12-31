import asyncio
from contextlib import closing
import os
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

from packages.core import compaction_queue, memory_candidates, memory_trace, vision_diagnostics
from packages.core.config import Settings
from packages.core.worker import serve


def backup(db, directory, day):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"bot-{day}.sqlite3"
    tmp = path.with_suffix(".tmp")
    source = db.connect()
    try:
        with closing(sqlite3.connect(tmp)) as target:
            source.backup(target)
            # The final snapshot must not depend on a WAL named after the staging file.
            target.execute("PRAGMA journal_mode=DELETE")
            # Temporary imports are deliberately absent from daily snapshots.
            target.execute("PRAGMA foreign_keys=ON")
            tables = {r[0] for r in target.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            removed = 0
            if "state" in tables:
                removed = target.execute(
                    "DELETE FROM state WHERE namespace IN ('private_file_focus','private_action_previews','agent_work_index','agent_work_methods')"
                ).rowcount
            for table in ("mail_reads", "owner_artifacts", "workflow_inputs", "patrol_requests", "patrol_pending_events",
                          "vision_diagnostics", "group_summary_pending", "group_compaction_stages",
                          "group_memory_candidates", "group_memory_processing", "group_topic_edges",
                          "group_memory_traces", "group_memory_reviews", "group_context_buffer"):
                if table in tables:
                    removed += target.execute(f"DELETE FROM {table}").rowcount
            if "private_documents" in tables:
                if target.execute("DELETE FROM private_documents WHERE expires IS NOT NULL").rowcount:
                    target.execute("INSERT INTO private_passage_fts(private_passage_fts) VALUES('rebuild')")
                    removed += 1
            target.commit()
            if removed:
                target.execute("VACUUM")
        os.chmod(tmp, 0o600)
        tmp.replace(path)
    finally:
        source.close()
    for old in sorted(directory.glob("bot-*.sqlite3"), reverse=True)[7:]:
        old.unlink()
    return path


def task(settings, db):
    async def tick():
        local = datetime.now(ZoneInfo(settings.timezone))
        day = local.date().isoformat()
        with db.transaction() as c:
            vision_diagnostics.purge(c, local.timestamp())
            tables = {row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "group_context_buffer" in tables:
                now = local.timestamp()
                memory_candidates.expire(c, settings.bot_qq, now)
                if {"chat_events", "group_compaction_retry", "group_quiet_extracted"} <= tables:
                    ttl = min(24, getattr(settings, "group_context_short_ttl_hours", 24)) * 3600
                    compaction_queue.expire(c, settings.bot_qq, now - ttl, now)
            if {"group_memory_traces", "group_memory_reviews"} <= tables:
                memory_trace.sweep(c, settings.bot_qq, local.timestamp())
            # Also enforce the queue lifetime when the QQ summary worker is disabled.
            c.execute("DELETE FROM group_summary_pending WHERE queued_at<=?", (local.timestamp()-86400,))
            c.execute(
                """DELETE FROM state WHERE namespace='private_action_previews'
                   AND NOT EXISTS (SELECT 1 FROM json_each(state.value)
                       WHERE json_extract(json_each.value, '$.expires')>?)""",
                (local.timestamp(),),
            )
        if db.get_state("maintenance", "backup_day") != day:
            backup(db, settings.data_dir / "backups", day)
            db.set_state("maintenance", "backup_day", day)
        return "ok"

    return tick, 300, 600


async def main():
    await serve({"maintenance": task}, Settings())


if __name__ == "__main__":
    asyncio.run(main())
