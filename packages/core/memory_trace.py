"""Ephemeral per-generation references, retained only with a matching delivered group reply."""

from __future__ import annotations

import json
from contextlib import closing
from contextvars import ContextVar
from dataclasses import dataclass, field

SCHEMA = """
CREATE TABLE IF NOT EXISTS group_memory_traces(
 delivery TEXT PRIMARY KEY REFERENCES chat_deliveries(id) ON DELETE CASCADE,
 bot INTEGER NOT NULL, gid INTEGER NOT NULL, recipient INTEGER NOT NULL, at REAL NOT NULL,
 refs TEXT NOT NULL, profiles TEXT NOT NULL, short_at REAL NOT NULL, members TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS memory_traces_by_group ON group_memory_traces(bot,gid,at);
CREATE TABLE IF NOT EXISTS group_memory_reviews(
 id INTEGER PRIMARY KEY AUTOINCREMENT, bot INTEGER NOT NULL, gid INTEGER NOT NULL,
 mid TEXT NOT NULL, actor INTEGER NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL,
 memory_id INTEGER NOT NULL REFERENCES group_long_term_memories(id) ON DELETE CASCADE,
 version INTEGER NOT NULL, at REAL NOT NULL, UNIQUE(bot,gid,mid), UNIQUE(bot,gid,actor,memory_id,version,kind)
);
CREATE INDEX IF NOT EXISTS memory_review_group ON group_memory_reviews(bot,gid,status,at);
"""
_CURRENT = ContextVar("group_memory_sources", default=None)
WEEK = 7 * 86400


@dataclass(repr=False)
class Trace:
    bot: int
    gid: int
    refs: dict = field(default_factory=dict)
    profiles: dict = field(default_factory=dict)
    short_at: float = 0.0
    profile_epoch: int | None = None

    def valid(self, store):
        if not self.refs and not self.profiles:
            return True
        with closing(store.db.connect()) as conn:
            conn.execute("BEGIN")
            return self.check(conn, store.clock())

    def check(self, conn, now):
        if self.refs:
            if not _switch(conn, "group_long_term_memory"):
                return False
            for key, (version, usage) in self.refs.items():
                r = conn.execute(
                    "SELECT version,status,expires_at FROM group_long_term_memories "
                    "WHERE bot=? AND gid=? AND id=?",
                    (self.bot, self.gid, key),
                ).fetchone()
                if not r or r["version"] != version:
                    return False
                if usage not in ("history", "timeline") and (
                    r["status"] != "active" or r["expires_at"] is not None and r["expires_at"] <= now
                ):
                    return False
        if self.profiles:
            if not _switch(conn, "group_profiles"):
                return False
            enabled = conn.execute(
                "SELECT json_extract(value,'$.enabled') FROM state "
                "WHERE namespace='group_profiles' AND key=?",
                (str(self.gid),),
            ).fetchone()
            if not enabled or not enabled[0]:
                return False
            if self.profile_epoch is not None and _group_epoch(conn, self.bot, self.gid) != self.profile_epoch:
                return False
            current = _versions(conn, self.bot, self.gid, self.profiles)
            for uid, original in self.profiles.items():
                latest = current[uid]
                if latest == original:
                    continue
                # A later learning pass must never mask an intervening withdrawal,
                # manual edit or reset. Missing/pruned history fails closed too.
                if type(latest) is not int or latest < original:
                    return False
                safe = conn.execute(
                    "SELECT count(*) FROM profile_versions WHERE bot=? AND gid=? AND uid=? "
                    "AND revision>? AND revision<=? AND actor='learner' AND action IN ('learn','compact_history')",
                    (self.bot, self.gid, uid, original, latest),
                ).fetchone()[0]
                if safe != latest - original:
                    return False
        return True


def _switch(conn, name):
    val = conn.execute("SELECT value FROM state WHERE namespace='features' AND key=?", (name,)).fetchone()
    return not val or bool(json.loads(val[0]))


def _versions(conn, bot, gid, members):
    numbered = {int(m): 0 for m in members}
    if numbered:
        numbered.update(
            dict(
                conn.execute(
                    "SELECT uid,json_extract(value,'$.revision') FROM profile_documents "
                    "WHERE bot=? AND gid=? AND uid IN (SELECT value FROM json_each(?))",
                    (bot, gid, json.dumps(list(numbered))),
                )
            )
        )
    return numbered


def bind(turn):
    return _CURRENT.set(getattr(turn, "trace", None))


def reset(token):
    _CURRENT.reset(token)


def _group_epoch(conn, bot, gid):
    row = conn.execute(
        "SELECT json_extract(value,'$.epoch') FROM profile_documents WHERE bot=? AND gid=? AND uid=0",
        (bot, gid),
    ).fetchone()
    return row[0] if row else 0


def profile_snapshot(store, gid, conn):
    # A group reset can delete and recreate member documents with reused revisions.
    trace = _CURRENT.get()
    if trace and trace.bot == store.bot and trace.gid == gid and trace.profile_epoch is None:
        trace.profile_epoch = _group_epoch(conn, store.bot, gid)


def profile(store, gid, revisions):
    trace = _CURRENT.get()
    if not trace or trace.gid != gid or trace.bot != store.bot:
        return
    # Record the exact revision used to render the profile, including a read
    # concurrently followed by an edit. Preserve this version for feedback attribution.
    for uid, revision in revisions.items():
        trace.profiles.setdefault(uid, revision)


def earlier(context):
    trace = _CURRENT.get()
    if trace and context and context.scope_key == f"{trace.bot}:group:{trace.gid}":
        trace.short_at = context.as_of or -1


def tool(scope, name, items):
    trace = _CURRENT.get()
    if not trace or trace.gid != scope.target_id or trace.bot != scope.bot_id:
        return
    usage = {
        "get_event_history": "history",
        "search_group_timeline": "timeline",
        "get_group_event": "event",
    }.get(name, "tool")
    for item in items:
        if "id" in item and "version" in item:
            trace.refs.setdefault(item["id"], (item["version"], usage))


def save(conn, draft, delivery, store):
    if draft.scope.kind != "group" or delivery.state != "sent":
        return
    bot, gid = draft.scope.bot_id, draft.scope.target_id
    trace = getattr(draft, "memory_trace", None) or Trace(bot, gid)
    if trace.bot != bot or trace.gid != gid or not trace.check(conn, store.clock()):
        return
    access = conn.execute("SELECT value FROM state WHERE namespace='access' AND key='groups'").fetchone()
    groups = json.loads(access[0]) if access else store.settings.group_ids
    if gid not in groups:
        return
    refs = {**trace.refs}
    for key, version in draft.memory_hits:
        refs.setdefault(key, (version, "automatic"))
    if not (refs or trace.profiles or trace.short_at):
        return
    row = conn.execute(
        "SELECT created_at FROM chat_deliveries WHERE id=? AND scope=? AND sender=? AND state='sent'",
        (delivery.id, draft.scope.key, draft.sender),
    ).fetchone()
    if not row:
        return
    members = set(trace.profiles)
    for key, (version, _) in refs.items():
        r = conn.execute(
            "SELECT speakers_json FROM group_long_term_memories WHERE bot=? AND gid=? AND id=? AND version=?",
            (bot, gid, key, version),
        ).fetchone()
        if not r:
            return
        members.update(json.loads(r[0]))
    conn.execute(
        "INSERT OR IGNORE INTO group_memory_traces VALUES(?,?,?,?,?,?,?,?,?)",
        (
            delivery.id,
            bot,
            gid,
            draft.sender,
            row[0],
            json.dumps(refs),
            json.dumps(trace.profiles),
            max(0, trace.short_at or 0) or (row[0] if trace.short_at else 0),
            json.dumps(sorted(members)),
        ),
    )


def forget(conn, bot, gid, uid=None):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='group_memory_traces'").fetchone():
        return
    if uid is None:
        conn.execute("DELETE FROM group_memory_traces WHERE bot=? AND gid=?", (bot, gid))
        conn.execute("DELETE FROM group_memory_reviews WHERE bot=? AND gid=?", (bot, gid))
        return
    # A short summary can depend on every participant, including unnamed bystanders.
    conn.execute(
        "DELETE FROM group_memory_traces WHERE bot=? AND gid=? AND "
        "(short_at>0 OR recipient=? OR ? IN (SELECT value FROM json_each(members)))",
        (bot, gid, uid, uid),
    )
    conn.execute("DELETE FROM group_memory_reviews WHERE bot=? AND gid=? AND actor=?", (bot, gid, uid))


def sweep(conn, bot, now):
    conn.execute("DELETE FROM group_memory_traces WHERE bot=? AND at<?", (bot, now - WEEK))
    conn.execute("DELETE FROM group_memory_reviews WHERE bot=? AND at<?", (bot, now - 30 * 86400))
