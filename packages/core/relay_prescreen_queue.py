"""Short-lived QQ references only. Neither message bodies nor media belong here."""
from __future__ import annotations

import secrets
from dataclasses import dataclass

SCHEMA = """
CREATE TABLE IF NOT EXISTS relay_prescreen_queue(
    owner TEXT NOT NULL, gid TEXT NOT NULL, mid TEXT NOT NULL, rev INTEGER NOT NULL, uid TEXT NOT NULL,
    at REAL NOT NULL, historical INTEGER NOT NULL, kind TEXT NOT NULL, image_count INTEGER NOT NULL,
    attempts INTEGER NOT NULL, due REAL NOT NULL, token TEXT NOT NULL,
    reaction_seen INTEGER NOT NULL DEFAULT 0, first_seen REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(gid,mid)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS relay_prescreen_due ON relay_prescreen_queue(owner,due);
CREATE TABLE IF NOT EXISTS relay_prescreen_models(
    gid TEXT NOT NULL, mid TEXT NOT NULL, model_revision INTEGER NOT NULL,
    PRIMARY KEY(gid,mid),
    FOREIGN KEY(gid,mid) REFERENCES relay_prescreen_queue(gid,mid) ON DELETE CASCADE
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS relay_prescreen_retry(
    gid TEXT NOT NULL, mid TEXT NOT NULL,
    reason TEXT NOT NULL CHECK(reason IN ('waiting','media_failed','model_failed')),
    failures INTEGER NOT NULL,
    PRIMARY KEY(gid,mid),
    FOREIGN KEY(gid,mid) REFERENCES relay_prescreen_queue(gid,mid) ON DELETE CASCADE
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS relay_prescreen_oversized(
    gid TEXT NOT NULL, mid TEXT NOT NULL,
    PRIMARY KEY(gid,mid),
    FOREIGN KEY(gid,mid) REFERENCES relay_prescreen_queue(gid,mid) ON DELETE CASCADE
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS relay_prescreen_totals(
    day INTEGER PRIMARY KEY, dropped INTEGER NOT NULL
);
"""
# Covers a large download (up to 900s) and two bounded vision calls. A crash
# leaves a recoverable lease, never a permanent "running" state.
_LEASE = 1800


@dataclass(frozen=True)
class Retry:
    reason: str = "waiting"
    retry_at: float = 0


def ensure_columns(conn):
    # An old queued reference with no local timestamp cannot prove that
    # the original arrived after a new intake-only authorization.
    columns = {r[1] for r in conn.execute("PRAGMA table_info(relay_prescreen_queue)")}
    if columns and "reaction_seen" not in columns:
        conn.execute("ALTER TABLE relay_prescreen_queue ADD COLUMN reaction_seen INTEGER NOT NULL DEFAULT 0")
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
    result = dict(prescreen_pending=0, prescreen_dropped=0, prescreen_waiting=0,
                  prescreen_media_failed=0, prescreen_model_failed=0, prescreen_oldest_seconds=0,
                  prescreen_oversized=0)
    columns = {r[1] for r in conn.execute("PRAGMA table_info(relay_prescreen_queue)")}
    if not columns:
        return result
    # A read-only dashboard may run before the first worker migrates the cache.
    seen = "coalesce(nullif(first_seen,0),at)" if "first_seen" in columns else "at"
    if conn.execute("PRAGMA table_info(relay_prescreen_oversized)").fetchone():
        pending_count, oldest, result["prescreen_oversized"] = conn.execute(
            f"""SELECT count(*) FILTER (WHERE o.mid IS NULL),min({seen}) FILTER (WHERE o.mid IS NULL),count(o.mid)
                FROM relay_prescreen_queue q LEFT JOIN relay_prescreen_oversized o USING(gid,mid)
                WHERE q.owner=?""", (owner,)
        ).fetchone()
    else:
        pending_count, oldest = conn.execute(
            f"SELECT count(*),min({seen}) FROM relay_prescreen_queue WHERE owner=?", (owner,)
        ).fetchone()
    result["prescreen_pending"] = pending_count
    result["prescreen_oldest_seconds"] = max(0, int(now - oldest)) if oldest is not None else 0
    if conn.execute("PRAGMA table_info(relay_prescreen_retry)").fetchone():
        for reason, count in conn.execute(
            """SELECT reason,count(*) FROM relay_prescreen_retry JOIN relay_prescreen_queue USING(gid,mid)
               WHERE owner=? GROUP BY reason""", (owner,)
        ):
            result["prescreen_" + reason] = count
    if conn.execute("PRAGMA table_info(relay_prescreen_totals)").fetchone():
        row = conn.execute("SELECT dropped FROM relay_prescreen_totals WHERE day=?", (_day(now),)).fetchone()
        result["prescreen_dropped"] = row[0] if row else 0
    return result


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
        self.retry = Retry("model_failed")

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
        if inserted and item.get("model_revision"):
            conn.execute("INSERT INTO relay_prescreen_models VALUES(?,?,?)", (gid, mid, item["model_revision"]))
        if inserted and paused:
            conn.execute("INSERT INTO relay_prescreen_retry VALUES(?,?,'waiting',0)", (gid, mid))
        return token if inserted else None


def claim(cache, ttl):
    """Lease just one due message, giving live retries priority over backfills."""
    now = cache.clock()
    due = """FROM relay_prescreen_queue q WHERE owner=? AND due<=? AND at>?
             AND NOT EXISTS (SELECT 1 FROM relay_prescreen_oversized o WHERE o.gid=q.gid AND o.mid=q.mid)"""
    with cache._db() as conn:
        if not conn.execute(
            "SELECT 1 " + due, (cache.owner, now, now - ttl)
        ).fetchone():
            return None
    with cache._db(write=True) as conn:
        row = conn.execute(
            "SELECT * " + due + " ORDER BY historical,due LIMIT 1", (cache.owner, now, now - ttl)
        ).fetchone()
        if row is None:
            return None
        token = secrets.token_hex(12)
        conn.execute(
            "UPDATE relay_prescreen_queue SET token=?,due=? WHERE owner=? AND gid=? AND mid=?",
            (token, now + _LEASE, cache.owner, row["gid"], row["mid"]),
        )
        pin = conn.execute(
            "SELECT model_revision FROM relay_prescreen_models WHERE gid=? AND mid=?", (row["gid"], row["mid"])
        ).fetchone()
        return dict(row, token=token, model_revision=pin[0] if pin else 0)


def finish(cache, gid, mid, token, *, retry):
    """Only change our own lease. A recall, clear or successful save wins."""
    if not token:
        return
    with cache._db(write=True) as conn:
        args = cache.owner, gid, mid, token
        if not retry:
            conn.execute(
                "DELETE FROM relay_prescreen_queue WHERE owner=? AND gid=? AND mid=? AND token=?", args,
            )
            return
        if not pending(conn, gid, mid, token, owner=cache.owner):
            return
        if isinstance(retry, Retry) and retry.reason == "oversized":
            # Keep the owner, original age, historical flag and checkpoint. The
            # existing TTL and recall cleanup also apply to this terminal state.
            conn.execute("DELETE FROM relay_prescreen_retry WHERE gid=? AND mid=?", (gid, mid))
            conn.execute("INSERT OR IGNORE INTO relay_prescreen_oversized VALUES(?,?)", (gid, mid))
            conn.execute(
                """UPDATE relay_prescreen_queue SET due=?,token=''
                   WHERE owner=? AND gid=? AND mid=? AND token=?""", (retry.retry_at, *args)
            )
            return
        # Legacy attempts also counted every resource wait. Keep the old counter
        # for continuity, but only use observed failures for exponential backoff.
        if retry is True:
            retry = Retry("model_failed")
        failed = int(retry.reason != "waiting")
        failures = conn.execute(
            """INSERT INTO relay_prescreen_retry VALUES(?,?,?,?)
               ON CONFLICT(gid,mid) DO UPDATE SET
                 reason=excluded.reason, failures=failures+excluded.failures RETURNING failures""",
            (gid, mid, retry.reason, failed),
        ).fetchone()[0]
        delay = min(900, 15 << min(failures - 1, 6)) if failed else 5
        conn.execute(
            """UPDATE relay_prescreen_queue SET due=?,attempts=attempts+?,token=''
               WHERE owner=? AND gid=? AND mid=? AND token=?""",
            (max(cache.clock() + delay, retry.retry_at), failed, *args),
        )
