"""One private receipt per goal event revision. Recheck grants and quiet hours at dispatch."""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta

from . import goal_store, goal_tools, personal_delivery
from .agent_metrics import ZONE

SCHEMA = (
    personal_delivery.SCHEMA
    + """
CREATE TABLE IF NOT EXISTS agent_goal_notices(
 token TEXT PRIMARY KEY REFERENCES personal_packages(token) ON DELETE CASCADE,
 goal TEXT NOT NULL REFERENCES agent_goals(id) ON DELETE CASCADE,
 goal_version INTEGER NOT NULL, epoch INTEGER NOT NULL,
 event TEXT NOT NULL, version INTEGER NOT NULL, draft TEXT NOT NULL,
 UNIQUE(goal,goal_version,event,version));
CREATE INDEX IF NOT EXISTS personal_reply_mid ON personal_receipts(mid);
"""
)


def _event(c, ref):
    return c.execute(
        """SELECT e.due,e.status,e.kind,e.reminder_id,
        EXISTS(SELECT 1 FROM agent_event_evidence p WHERE p.event=e.id AND p.version=e.version
          AND p.status='verified' AND p.due=e.due) AS proof
        FROM agent_events e WHERE id=? AND goal=? AND goal_version=? AND version=?""",
        (ref["event"], ref["goal"], ref["goal_version"], ref["version"]),
    ).fetchone()


def _later(c, s, ref, now):
    clock = datetime.fromtimestamp(now, ZONE)
    if 8 <= clock.hour < 23:
        return 0
    morning = clock.replace(hour=8, minute=0, second=0, microsecond=0)
    if clock.hour >= 23:
        morning += timedelta(days=1)
    wake = morning.timestamp()
    event = _event(c, ref)
    if (
        event
        and event["status"] == "verified"
        and event["proof"]
        and event["due"] > now
        and (ref["draft"] or (not event["reminder_id"] and event["kind"] != "进展"))
        and personal_delivery.preference(c, s.bot_qq, s.owner_qq, "urgent")
    ):
        # Wake just inside the last hour if this deadline would pass before breakfast.
        wake = min(wake, event["due"] - 3599)
    return wake if wake > now else 0


def enqueue(c, app, g, notices, now):
    s = app.settings
    if not notices or not goal_store.current(c, s, g, now):
        return
    for note in notices:
        ref = dict(
            goal=g["id"],
            goal_version=g["version"],
            epoch=g["epoch"],
            event=note["event"],
            version=note["version"],
            draft=note["draft"],
        )
        if ref["event"] == "fault":
            text = (
                "来源登录已失效，请在管理页重新登录。"
                if "登录" in note["text"]
                else "部分来源检查失败，请到管理页核对。"
            )
            ref["draft"] = ""
        elif _event(c, ref):
            text = note["text"]
        else:
            continue
        token = personal_delivery.package(
            s,
            app.db,
            c,
            kind="goal",
            key=[g["id"], g["version"], ref["event"], ref["version"]],
            title="长期目标",
            source=g["id"],
            version=g["version"],
            summary=f"【长期目标 #{g['id']}】\n{text[:3300]}",
            created=now,
            expires=g["ends"],
        )
        if not token:
            continue
        c.execute(
            """INSERT INTO agent_goal_notices(token,goal,goal_version,epoch,event,version,draft)
            VALUES(:token,:goal,:goal_version,:epoch,:event,:version,:draft)""",
            dict(ref, token=token),
        )
        wake = _later(c, s, ref, now)
        if wake:
            c.execute(
                "UPDATE outbox SET next_attempt=? WHERE dedupe_key=?", (wake, f"personal:{token}:brief")
            )


def _valid(c, s, pkg, now):
    ref = c.execute(
        """SELECT * FROM agent_goal_notices WHERE token=? AND goal=? AND goal_version=?""",
        (pkg["token"], pkg["source"], pkg["version"]),
    ).fetchone()
    if not ref or not goal_store.current(
        c, s, dict(id=ref["goal"], version=ref["goal_version"], epoch=ref["epoch"]), now
    ):
        return None
    if ref["event"] == "fault":
        return ref
    spec = c.execute("SELECT spec FROM agent_goals WHERE id=?", (ref["goal"],)).fetchone()
    if not spec or not all(goal_tools.allowed(c, s, source) for source in json.loads(spec[0])["sources"]):
        return None
    if not _event(c, ref):
        return None
    if (
        ref["draft"]
        and not c.execute(
            """SELECT 1 FROM agent_goal_drafts WHERE id=? AND goal=? AND goal_version=?
        AND event=? AND version=? AND status='pending' AND due>?""",
            (ref["draft"], ref["goal"], ref["goal_version"], ref["event"], ref["version"], now),
        ).fetchone()
    ):
        return None
    return ref


def render(c, s, pkg, now):
    ref = _valid(c, s, pkg, now)
    if not ref or _later(c, s, ref, now):
        return None
    if ref["draft"]:
        pkg["brief"] += "\n引用本条回复“确认”或“忽略”。"
    return pkg


def defer(c, s, row, now, *, claimed=False):
    """A retry or a dispatch wait may cross 23:00 after the original enqueue."""
    if not row["dedupe_key"].startswith("personal:") or 8 <= datetime.fromtimestamp(now, ZONE).hour < 23:
        return False
    pkg = c.execute(
        "SELECT * FROM personal_packages WHERE token=? AND bot=? AND owner=? AND kind='goal'",
        (row["body"], s.bot_qq, s.owner_qq),
    ).fetchone()
    if not pkg or not (ref := _valid(c, s, pkg, now)):
        return False
    if not (wake := _later(c, s, ref, now)):
        return False
    c.execute(
        """UPDATE outbox SET status='pending',next_attempt=?,attempts=attempts-?
        WHERE id=? AND status=?""",
        (wake, int(claimed), row["id"], "sending" if claimed else "pending"),
    )
    return True


def quoted(c, s, mid):
    if not re.fullmatch(r"-?[1-9][0-9]*", str(mid)) or not personal_delivery.route(c, s):
        return None
    # Ambiguous reused IDs are never an approval, including collisions with other personal notices.
    rows = c.execute(
        """SELECT p.*,r.part FROM personal_receipts r JOIN personal_packages p ON p.token=r.token
        WHERE r.mid=? AND p.bot=? AND p.owner=? LIMIT 2""",
        (str(mid), s.bot_qq, s.owner_qq),
    ).fetchall()
    if len(rows) != 1:
        return None
    pkg = rows[0]
    now = time.time()
    if pkg["kind"] != "goal" or pkg["part"] != "brief" or pkg["expires"] <= now:
        return None
    ref = _valid(c, s, pkg, now)
    if ref and ref["draft"]:
        return ref["goal"], ref["goal_version"], ref["draft"]
    return None
