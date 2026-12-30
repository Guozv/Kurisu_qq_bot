"""Short-lived, content-free measurements of image selection and reading."""

import asyncio
import time
from contextlib import closing

from packages.core.profile_memory import state

DAY = 86400
MODES = {"none", "direct", "tool", "quote", "current", "focus"}
REASONS = {
    "ok", "no_candidates", "not_requested", "no_match", "disabled", "expired",
    "unavailable", "invalid", "limit", "timeout", "failed", "partial", "blocked",
    "cancelled", "other",
}
COUNTERS = (
    "candidates", "quote", "requested", "sent", "cache_hits", "failed",
    "lookups", "calls", "extra_calls", "elapsed_ms",
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS vision_diagnostics (
    at REAL NOT NULL, bot INTEGER NOT NULL, kind TEXT NOT NULL, target INTEGER NOT NULL,
    auto_reply INTEGER NOT NULL, mode TEXT NOT NULL, reason TEXT NOT NULL, focus INTEGER NOT NULL,
    candidates INTEGER NOT NULL, quote INTEGER NOT NULL, requested INTEGER NOT NULL, sent INTEGER NOT NULL,
    cache_hits INTEGER NOT NULL, failed INTEGER NOT NULL, lookups INTEGER NOT NULL, calls INTEGER NOT NULL,
    extra_calls INTEGER NOT NULL, elapsed_ms INTEGER NOT NULL, model_calls INTEGER
);
CREATE INDEX IF NOT EXISTS vision_diagnostics_time ON vision_diagnostics(at);
"""


def purge(conn, now):
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='vision_diagnostics'").fetchone():
        conn.execute("DELETE FROM vision_diagnostics WHERE at < ?", (now - 7 * DAY,))


def _count(value, default=0):
    return value if type(value) is int and 0 <= value <= 2**31 - 1 else default


def _enum(value, allowed, default):
    return value if type(value) is str and value in allowed else default


def record(db, scope, metrics, *, auto_reply=False):
    """Best effort only. Never persist the original metrics dictionary, sender, or media references."""
    try:
        bot, kind, target = scope.bot_id, scope.kind, scope.target_id
        if kind not in ("group", "private") or any(type(n) is not int or n <= 0 for n in (bot, target)):
            return
        counts = {k: _count(metrics.get(k)) for k in COUNTERS}
        if counts["failed"]:
            default = "partial" if counts["sent"] else "failed"
        else:
            default = "ok" if counts["sent"] else "not_requested"
        counts.update(
            at=time.time(), bot=bot, kind=kind, target=target, auto_reply=auto_reply is True,
            mode=_enum(metrics.get("mode"), MODES, "none"),
            reason=_enum(metrics.get("reason", default), REASONS, "other"),
            focus=metrics.get("focus") is True, model_calls=_count(metrics.get("model_calls"), None),
        )
        with closing(db.connect()) as conn:
            # Avoid waiting behind other writers on the reply path.
            conn.execute("PRAGMA busy_timeout=30")
            conn.executescript(SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
            if kind == "group":
                allowed = state(conn, "access", "groups")
                if allowed is not None and target not in allowed:
                    return
            purge(conn, counts["at"])
            conn.execute(
                "INSERT INTO vision_diagnostics VALUES ("
                ":at,:bot,:kind,:target,:auto_reply,:mode,:reason,:focus,:candidates,:quote,:requested,"
                ":sent,:cache_hits,:failed,:lookups,:calls,:extra_calls,:elapsed_ms,:model_calls)",
                counts,
            )
            conn.commit()
    except Exception:
        # A telemetry failure must never affect the delivery or log a payload.
        return


def forget(conn, scope):
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='vision_diagnostics'").fetchone():
        conn.execute(
            "DELETE FROM vision_diagnostics WHERE bot=? AND kind=? AND target=?",
            (scope.bot_id, scope.kind, scope.target_id),
        )


async def failed(db, scope, reason, *, mode="none", auto_reply=False, stats=None, elapsed_ms=0):
    details = dict(stats or {})
    details.update(mode=details.get("mode", mode), sent=0, model_calls=0)
    details.setdefault("elapsed_ms", elapsed_ms)
    if details.get("reason") not in {"timeout", "blocked", "disabled", "expired", "limit", "unavailable"}:
        details["reason"] = reason
    if details["reason"] == "unavailable" and not details.get("failed"):
        details["failed"] = details["requested"] = 1
    await asyncio.to_thread(record, db, scope, details, auto_reply=auto_reply)


async def completed(db, draft, question, *, auto_reply=False, prepared=None, quoted=False, enabled=True):
    """Record actual image activity, including an available but unused catalogue."""
    from packages.core.group_focus import PICTURE

    metrics = draft.metrics
    image = dict(metrics.get("group_images") or metrics.get("private_images") or {})
    count = len(draft.images)
    if count and not image.get("sent"):
        image.update(mode="quote" if quoted else "current", sent=count, requested=count,
                     quote=count if quoted else 0, reason="ok")
    if not (count or image.get("candidates") or image.get("lookups") or PICTURE.search(question)):
        return
    if not enabled and not count:
        image["reason"] = "disabled"
    elif not any(image.get(k) for k in ("candidates", "sent", "failed")):
        image["reason"] = "no_match" if quoted else "no_candidates"
    if prepared:
        image["elapsed_ms"] = image.get("elapsed_ms", 0) + getattr(prepared, "image_ms", 0)
    if "model_calls" in metrics:
        image["model_calls"] = metrics["model_calls"]
    await asyncio.to_thread(record, db, draft.scope, image, auto_reply=auto_reply)
