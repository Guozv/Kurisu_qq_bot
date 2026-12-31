"""Short-lived QQ references only. Neither message bodies nor media belong here."""
from __future__ import annotations

import secrets

SCHEMA = """
CREATE TABLE IF NOT EXISTS relay_prescreen_queue(
    owner TEXT NOT NULL, gid TEXT NOT NULL, mid TEXT NOT NULL, rev INTEGER NOT NULL, uid TEXT NOT NULL,
    at REAL NOT NULL, historical INTEGER NOT NULL, kind TEXT NOT NULL, image_count INTEGER NOT NULL,
    attempts INTEGER NOT NULL, due REAL NOT NULL, token TEXT NOT NULL,
    reaction_seen INTEGER NOT NULL DEFAULT 0, first_seen REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(gid,mid)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS relay_prescreen_due ON relay_prescreen_queue(owner,due);
CREATE TABLE IF NOT EXISTS relay_prescreen_totals(
    day INTEGER PRIMARY KEY, dropped INTEGER NOT NULL
);
"""
# Covers a large download (up to 900s) and two bounded vision calls. A crash
# leaves a recoverable lease, never a permanent "running" state.
_LEASE = 1800


def ensure_columns(conn):
    # An old queued reference with no local timestamp cannot prove that
    # the original arrived after a new intake-only authorization.
    columns = {r[1] for r in conn.execute("PRAGMA table_info(relay_prescreen_queue)")}
    if columns and "first_seen" not in columns:
        conn.execute("ALTER TABLE relay_prescreen_queue ADD COLUMN first_seen REAL NOT NULL DEFAULT 0")


def prune(conn, cutoff):
    conn.execute("DELETE FROM relay_prescreen_queue WHERE at<=?", (cutoff,))
    conn.execute("DELETE FROM relay_prescreen_totals WHERE day<?", (_day(cutoff),))


def _day(timestamp):
    return int((timestamp + 8 * 3600) // 86400)


def count_discard(conn, now):
    conn.execute(
        "INSERT INTO relay_prescreen_totals VALUES(?,1) ON CONFLICT(day) DO UPDATE SET dropped=dropped+1",
        (_day(now),),
    )


def counts(conn, now, owner):
    if not conn.execute("PRAGMA table_info(relay_prescreen_totals)").fetchone():
        return {"prescreen_pending": 0, "prescreen_dropped": 0}
    row = conn.execute("SELECT dropped FROM relay_prescreen_totals WHERE day=?", (_day(now),)).fetchone()
    return {
        "prescreen_pending": conn.execute(
            "SELECT count(*) FROM relay_prescreen_queue WHERE owner=?", (owner,)
        ).fetchone()[0],
        "prescreen_dropped": row[0] if row else 0,
    }


def cancel(conn, gid, mid=None):
    if mid is None:
        conn.execute("DELETE FROM relay_prescreen_queue WHERE gid=?", (str(gid),))
    else:
        conn.execute("DELETE FROM relay_prescreen_queue WHERE gid=? AND mid=?", (str(gid), str(mid)))


def pending(conn, gid, mid, token=None, *, owner=None):
    row = conn.execute(
        "SELECT token,owner FROM relay_prescreen_queue WHERE gid=? AND mid=?", (str(gid), str(mid))
    ).fetchone()
    return row is not None and (token is None or row[0] == token) and (owner is None or row[1] == owner)


def current(cache, gid, mid, token=None):
    """Fresh captures must not overtake queued history or bypass a pending decision."""
    with cache._db() as conn:
        if cache._known(conn, gid, mid):
            return False
        # A QQ message can only enter this bot's cache once, but only its
        # original owner may resume the corresponding prescreen lease.
        return pending(conn, gid, mid, token, owner=cache.owner) if token else not pending(conn, gid, mid)


class Lease:
    """Authorize staged model calls and checkpoint a first vote outside model input."""

    def __init__(self, cache, gid, mid, token, allowed, *, reaction_seen=False):
        self.cache, self.gid, self.mid = cache, gid, mid
        self.token, self.allowed = token, allowed
        self.reaction_seen = reaction_seen

    def __call__(self):
        return self.allowed() and current(self.cache, self.gid, self.mid, self.token)

    def remember_reaction(self):
        with self.cache._db(write=True) as conn:
            return bool(conn.execute(
                """UPDATE relay_prescreen_queue SET reaction_seen=1
                   WHERE owner=? AND gid=? AND mid=? AND token=? AND token!='' AND due>?""",
                (self.cache.owner, self.gid, self.mid, self.token, self.cache.clock()),
            ).rowcount)


def reserve(cache, item, rev, at, count, policy_state, *, defer=False):
    """Claim once across workers. Keep the original history flag even on redelivery."""
    gid, mid = item["gid"], item["mid"]
    with cache._db(write=True) as conn:
        state = policy_state()
        if not state or cache._known(conn, gid, mid):
            return None
        paused = state == "paused"
        token = "" if defer or paused else secrets.token_hex(12)
        due = cache.clock() + (30 if paused else 0 if defer else _LEASE)
        inserted = conn.execute(
            """INSERT OR IGNORE INTO relay_prescreen_queue
               (owner,gid,mid,rev,uid,at,historical,kind,image_count,attempts,due,token,first_seen)
               VALUES (?,?,?,?,?,?,?,?,?,0,?,?,?)""",
            (cache.owner, gid, mid, rev, item["uid"], at, int(item["historical"]),
             item["kind"], count, due, token, item.get("first_seen", cache.clock())),
        ).rowcount
        return token if inserted else None


def claim(cache, ttl):
    """Lease just one due message, giving live retries priority over backfills."""
    now = cache.clock()
    with cache._db() as conn:
        if not conn.execute(
            "SELECT 1 FROM relay_prescreen_queue WHERE owner=? AND due<=? AND at>?", (cache.owner, now, now - ttl)
        ).fetchone():
            return None
    with cache._db(write=True) as conn:
        row = conn.execute(
            """SELECT * FROM relay_prescreen_queue WHERE owner=? AND due<=? AND at>?
               ORDER BY historical,due LIMIT 1""", (cache.owner, now, now - ttl)
        ).fetchone()
        if row is None:
            return None
        token = secrets.token_hex(12)
        conn.execute(
            "UPDATE relay_prescreen_queue SET token=?,due=? WHERE owner=? AND gid=? AND mid=?",
            (token, now + _LEASE, cache.owner, row["gid"], row["mid"]),
        )
        return dict(row, token=token)


def finish(cache, gid, mid, token, *, retry):
    """Only change our own lease. A recall, clear or successful save wins."""
    with cache._db(write=True) as conn:
        if retry:
            conn.execute(
                """UPDATE relay_prescreen_queue
                   SET due=? + min(900, 15 << min(attempts,6)), attempts=attempts+1, token=''
                   WHERE owner=? AND gid=? AND mid=? AND token=?""",
                (cache.clock(), cache.owner, gid, mid, token),
            )
        else:
            conn.execute(
                "DELETE FROM relay_prescreen_queue WHERE owner=? AND gid=? AND mid=? AND token=?",
                (cache.owner, gid, mid, token),
            )
