"""Small persistent review queue. Work eligibility is always rechecked by TiboService."""

from __future__ import annotations

import json
from contextlib import closing

from packages.core.model_center import pins
from packages.core.tibo_feed import post_meta, restore_post, richer_post, same_post

MAX_AGE = 24 * 3600
BACKOFF = (120, 300, 900, 1800)
BATCH_SIZE = 8
SCHEMA = """
CREATE TABLE IF NOT EXISTS tibo_reviews (
 post_id TEXT PRIMARY KEY REFERENCES tibo_posts(post_id) ON DELETE CASCADE,
 status TEXT NOT NULL DEFAULT 'pending', reason TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '',
 metadata TEXT NOT NULL DEFAULT '{}', attempts INTEGER NOT NULL DEFAULT 0,
 next_attempt REAL NOT NULL DEFAULT 0, updated_at REAL NOT NULL DEFAULT 0,
 screening TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS tibo_due_reviews ON tibo_reviews(status,next_attempt);
"""
_SELECT = """SELECT p.*,r.status,r.metadata,r.attempts,r.screening,r.next_attempt
FROM tibo_posts p LEFT JOIN tibo_reviews r USING(post_id)"""


def packed(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def load(row):
    return restore_post(row, json.loads(row["metadata"] or "{}"))


# Supplementing a public post and classifying its contents are independent.
# Persist only outstanding detail work, separate from the model retry count.
DETAIL_BACKOFF = (300, 900, 1800)


def detail_plan(conn, timeline, previous, now, eligible):
    listed = {p.id: p for p in timeline.posts}
    outstanding, due = {}, []
    if not isinstance(previous, dict):
        previous = {}
    for key in timeline.detail_ids | previous.keys():
        if key in listed and key not in timeline.detail_ids:
            continue  # Full RSS evidence arrived meanwhile.
        row = by_id(conn, key)
        if row:
            if key not in previous or row["status"] not in {"pending", "waiting", "skipped", "invalid"}:
                continue
            post = listed.get(key) or load(row)
        elif key in listed:
            post = listed[key]
        else:
            continue
        if not (now - MAX_AGE < post.published_at <= now + 300 and eligible(post)):
            continue
        entry = previous.get(key, (0, 0))
        if not (
            isinstance(entry, (list, tuple))
            and len(entry) == 2
            and type(entry[0]) is int
            and 0 <= entry[0] <= len(DETAIL_BACKOFF)
            and type(entry[1]) in (int, float)
        ):
            continue
        attempts, retry_at = entry
        outstanding[key] = (attempts, retry_at)
        if now >= retry_at:
            due.append(post)
    due.sort(key=lambda p: (outstanding[p.id][0], p.published_at, p.id))
    return outstanding, due[:BATCH_SIZE]


def merge_details(posts, outstanding, batch, responses, now):
    result = {p.id: p for p in posts}
    for item in batch:
        attempts, _ = outstanding.pop(item.id)
        detail = responses.get(item.id)
        if detail and same_post(item, detail):
            improved = richer_post(item, detail)
            result[item.id] = improved
            if not improved.truncated:
                continue
        if attempts < len(DETAIL_BACKOFF):
            outstanding[item.id] = (attempts + 1, now + DETAIL_BACKOFF[attempts])
    # A retry can be older than a full page of newer posts.
    return tuple(sorted(result.values(), key=lambda post: int(post.id)))


def observe(conn, posts, now, eligible, *, detail_retry=None, bot=None):
    """Never reactivate archived v1 notices, completed posts or an initial baseline."""
    if detail_retry is not None:
        conn.execute("INSERT OR REPLACE INTO state VALUES('tibo','detail_retry',?)", (packed(detail_retry),))
    for post in posts:
        row = conn.execute(_SELECT + " WHERE p.post_id=?", (post.id,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO tibo_posts(post_id,published_at,text,quoted_text,observed_at,truncated) VALUES(?,?,?,?,?,?)",
                (post.id, post.published_at, post.text, post.quoted_text, now, int(post.truncated)),
            )
            status = "pending" if eligible(post) and post.published_at >= now - MAX_AGE else "baseline"
            conn.execute(
                "INSERT INTO tibo_reviews(post_id,status,metadata,updated_at) VALUES(?,?,?,?)",
                (post.id, status, packed(post_meta(post)), now),
            )
            if bot and status == "pending":
                pins.remember(conn, bot, "tibo", post.id)
            continue
        if row["status"] in ("expired", "ready", "archived") or (
            row["decision"] and row["status"] != "skipped"
        ):
            continue
        old = load(row)
        improved = richer_post(old, post)
        if improved == old:
            continue
        # A second source may fill a missing official quote. A mere change of
        # proxy URL must never cause an already skipped post to be reposted.
        retry = (
            row["status"] in {"waiting", "pending", "skipped", "invalid"}
            and eligible(improved)
            and now - MAX_AGE <= improved.published_at
            and (
                (old.truncated and not improved.truncated)
                or (not old.quoted_text and improved.quoted_text)
                or (not old.quoted_author and improved.quoted_author)
                or (not old.quote_url and improved.quote_url)
                or (not old.links and improved.links)
                or (not old.quote_links and improved.quote_links)
                or (not old.images and improved.images)
                or (not old.quote_images and improved.quote_images)
                or (not old.reply_url and improved.reply_url)
            )
        )
        conn.execute(
            "UPDATE tibo_posts SET text=?,quoted_text=?,truncated=? WHERE post_id=?",
            (improved.text, improved.quoted_text, int(improved.truncated), post.id),
        )
        conn.execute(
            "INSERT INTO tibo_reviews(post_id,status,metadata,updated_at) VALUES(?,'baseline',?,?) "
            "ON CONFLICT(post_id) DO UPDATE SET metadata=excluded.metadata,updated_at=excluded.updated_at",
            (post.id, packed(post_meta(improved)), now),
        )
        if retry:
            if bot and row["status"] not in {"pending", "waiting"}:
                # An improved pending item keeps its original route, including legacy revision zero.
                pins.forget(conn, bot, "tibo", post.id)
                pins.remember(conn, bot, "tibo", post.id)
            conn.execute("UPDATE tibo_posts SET decision='',classified_at=NULL WHERE post_id=?", (post.id,))
            conn.execute(
                "UPDATE tibo_reviews SET status='pending',screening='',next_attempt=0,reason='',model='' WHERE post_id=?",
                (post.id,),
            )


def recent(db, before):
    """Only prior messages. A historical preview must not see later developments."""
    with closing(db.connect()) as conn:
        rows = conn.execute(
            _SELECT + " WHERE p.published_at<=? ORDER BY p.published_at DESC,p.post_id DESC LIMIT 120",
            (before,),
        ).fetchall()
        posts = tuple(load(r) for r in reversed(rows))
        decisions = [
            dict(json.loads(r["decision"]), id=r["post_id"], published_at=r["published_at"])
            for r in reversed(rows)
            if r["decision"] and r["published_at"] >= before - 14 * 86400
        ]
    return posts, decisions


def by_id(conn, post_id):
    return conn.execute(_SELECT + " WHERE p.post_id=?", (post_id,)).fetchone()


def resume(conn, now, eligible):
    # A legacy process may have shut down after persisting a post, before
    # assigning a decision. Never queue a baseline or previously delivered row.
    for row in conn.execute(
        _SELECT + " WHERE r.post_id IS NULL AND p.decision='' AND p.published_at BETWEEN ? AND ? "
        "AND NOT EXISTS (SELECT 1 FROM tibo_deliveries d WHERE d.post_id=p.post_id)",
        (now - MAX_AGE, now + 300),
    ).fetchall():
        post = load(row)
        conn.execute(
            "INSERT OR IGNORE INTO tibo_reviews(post_id,status,metadata,updated_at) VALUES(?,?,?,?)",
            (post.id, "pending" if eligible(post) else "baseline", packed(post_meta(post)), now),
        )


def pending_groups(conn, now):
    # A private request may have covered only a subset of normal subscriptions.
    return conn.execute(
        _SELECT + " WHERE r.status='ready' AND p.published_at BETWEEN ? AND ? "
        "AND EXISTS (SELECT 1 FROM tibo_backfills b WHERE b.post_id=p.post_id) "
        "ORDER BY p.published_at,p.post_id",
        (now - MAX_AGE, now + 300),
    ).fetchall()


def due(conn, now, force):
    conn.execute(
        "UPDATE tibo_reviews SET status='expired',next_attempt=0,reason='超过 24 小时自动播报期限',updated_at=? "
        "WHERE status IN ('pending','waiting') AND post_id IN (SELECT post_id FROM tibo_posts WHERE published_at<=?)",
        (now, now - MAX_AGE),
    )
    return conn.execute(
        _SELECT + " WHERE r.status IN ('pending','waiting') AND p.decision='' "
        "AND (? OR r.next_attempt<=?) AND p.published_at BETWEEN ? AND ? "
        "ORDER BY r.attempts>0, p.published_at,p.post_id",
        (force, now, now - MAX_AGE, now + 300),
    ).fetchall()


def defer(conn, post, error, vote, now):
    row = by_id(conn, post.id)
    if not row or row["decision"] or row["status"] not in {"pending", "waiting"}:
        return
    attempts = row["attempts"]
    retry = min(post.published_at + MAX_AGE, now + BACKOFF[min(attempts, len(BACKOFF) - 1)])
    conn.execute(
        "UPDATE tibo_reviews SET status=?,reason=?,model=?,attempts=attempts+1,"
        "screening=?,next_attempt=?,updated_at=? WHERE post_id=?",
        (
            "invalid" if error.needs_review else "waiting",
            error.reason,
            error.model,
            packed(vote) if vote else "",
            0 if error.needs_review else retry,
            now,
            post.id,
        ),
    )


def is_archived(conn, identifier):
    return (
        conn.execute(
            "SELECT 1 FROM tibo_reviews WHERE post_id=? AND status='archived'", (identifier,)
        ).fetchone()
        is not None
    )


def finish(conn, post, decision, now):
    if is_archived(conn, post.id):
        return
    if not conn.execute(
        "UPDATE tibo_posts SET decision=?,classified_at=? WHERE post_id=? AND decision=''",
        (packed(decision), now, post.id),
    ).rowcount:
        return
    conn.execute(
        "INSERT INTO tibo_reviews(post_id,status,metadata,reason,model,attempts,updated_at) VALUES(?,?,?,?,?,1,?) "
        "ON CONFLICT(post_id) DO UPDATE SET status=excluded.status,reason=excluded.reason,model=excluded.model,"
        "attempts=attempts+1,updated_at=excluded.updated_at,screening='',next_attempt=0",
        (
            post.id,
            "ready" if decision["notify"] else "skipped",
            packed(post_meta(post)),
            decision.get("reason", ""),
            decision.get("model", ""),
            now,
        ),
    )


def maintenance(conn, now):
    cutoff = now - 90 * 86400
    conn.execute(
        "DELETE FROM tibo_reviews WHERE post_id IN (SELECT post_id FROM tibo_posts WHERE published_at<?)",
        (cutoff,),
    )
    conn.execute("DELETE FROM tibo_posts WHERE published_at<?", (cutoff,))
    conn.execute("DELETE FROM tibo_deliveries WHERE queued_at<?", (cutoff,))
    conn.execute("DELETE FROM tibo_backfills WHERE requested_at<?", (cutoff,))
    return conn.execute(
        "SELECT count(*),min(next_attempt) FROM tibo_reviews WHERE status IN ('waiting','pending')"
    ).fetchone()
