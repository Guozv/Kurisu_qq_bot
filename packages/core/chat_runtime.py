"""Shared per-group feature gates and content-free chat measurements."""
from __future__ import annotations

import json
import time
from contextlib import closing

FLAGS = ("progress", "topics", "freshness", "recall", "relations", "feedback", "quiet_memory", "memory_processing")
DEFAULTS = dict.fromkeys(FLAGS, True)
DEFAULTS.update({"private_delay": 15, "group_delay": 30, "judge_seconds": 10, "sticker_seconds": 20,
                 "url_seconds": 15, "judge_input": 3000, "sticker_input": 2500, "url_input": 12000,
                 "judge_output": 64, "sticker_output": 64, "url_output": 800,
                 "context": 8192, "thinking": "auto"})
RANGES = {"private_delay": (5, 180), "group_delay": (5, 180), "judge_seconds": (1, 10),
          "sticker_seconds": (1, 20), "url_seconds": (1, 15), "judge_input": (300, 3000),
          "sticker_input": (400, 2500), "url_input": (500, 16000), "judge_output": (8, 128),
          "sticker_output": (8, 128), "url_output": (128, 1000)}
SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_events (
 bot INTEGER NOT NULL,gid INTEGER NOT NULL,at REAL NOT NULL,kind TEXT NOT NULL,
 outcome TEXT NOT NULL,ms INTEGER NOT NULL,first_ms INTEGER,input INTEGER,output INTEGER,n INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS chat_events_time ON chat_events(bot,at);
CREATE INDEX IF NOT EXISTS chat_events_group ON chat_events(bot,gid,at);
CREATE TABLE IF NOT EXISTS chat_progress (
 bot INTEGER, scope TEXT, sender INTEGER, incoming TEXT, created REAL, receipt TEXT DEFAULT '',
 PRIMARY KEY(bot,scope,sender,incoming)
);
"""
def controls(db, bot, gid=0):
    return {**DEFAULTS, **db.get_state("chat_controls", str(bot), {}),
            **(db.get_state("chat_controls", f"{bot}:group:{gid}", {}) if gid else {})}


def record(conn, bot, gid, kind, outcome, *, ms=0, first_ms=None, usage=None, n=1, now=None):
    tokens = usage or (None, None)
    conn.execute("INSERT INTO chat_events VALUES(?,?,?,?,?,?,?,?,?,?)",
                 (bot, gid, time.time() if now is None else now, kind, outcome, round(ms), first_ms, *tokens, n))


def event(db, bot, gid, kind, outcome, **fields):
    events(db, bot, gid, [(kind, outcome, fields)])


def events(db, bot, gid, entries):
    try:
        with db.transaction() as conn:
            if gid:
                row = conn.execute("SELECT value FROM state WHERE namespace='access' AND key='groups'").fetchone()
                if row and gid not in json.loads(row[0]):
                    return
            for kind, outcome, fields in entries:
                record(conn, bot, gid, kind, outcome, **fields)
    except Exception:
        # Telemetry must never cause retries or interfere with user delivery.
        return


def counts(db, bot, gid, since):
    with closing(db.connect()) as conn:
        return [dict(row) for row in conn.execute(
            "SELECT kind,outcome,ms,first_ms,input,output,n FROM chat_events WHERE bot=? AND at>=?"
            + (" AND gid=?" if gid else ""), (bot, since, gid) if gid else (bot, since))]
PROGRESS_TEXT = "还在处理这条问题，等我一下。"
