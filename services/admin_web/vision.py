"""Authenticated, scope-limited statistics and recent image reading traces."""

import time
from contextlib import closing
from typing import Literal

from fastapi import Depends, HTTPException

from packages.core import vision_diagnostics as vision
from packages.platform.read_view import read_view
from packages.core.profile_memory import packed, state
from services.admin_web.chat_runtime import _groups

RECENT = 50


def _trace(row):
    return {
        "at": row["at"], "group": str(row["target"]) if row["kind"] == "group" else None,
        "auto_reply": bool(row["auto_reply"]), "focus": bool(row["focus"]),
        "mode": row["mode"] if row["mode"] in vision.MODES else "none",
        "reason": row["reason"] if row["reason"] in vision.REASONS else "other",
        **{k: row[k] for k in (*vision.COUNTERS, "model_calls")},
    }


def dashboard(settings, db, days, scene, gid):
    now = time.time()
    start = now - vision.DAY * days
    with closing(db.connect()) as conn:
        if not read_view.get() and conn.execute("SELECT 1 FROM vision_diagnostics WHERE at < ? LIMIT 1", (now - 7*vision.DAY,)).fetchone():
            vision.purge(conn, now)
        conn.execute("BEGIN")
        groups = _groups(conn, settings, gid)
        active = state(conn, "personal_delivery", "active")
        bot, owner = settings.bot_qq, settings.owner_qq
        if active is not None and (not isinstance(active, dict) or
                                   (active.get("bot"), active.get("owner")) != (bot, owner)):
            raise HTTPException(403, "当前机器人或主人身份已变化。")
        where = """
          FROM vision_diagnostics WHERE bot=? AND at BETWEEN ? AND ? AND
          ((kind='group' AND target IN (SELECT value FROM json_each(?))) OR (kind='private' AND target=?))
        """
        params = (bot, start, now, packed([gid] if gid else groups), owner)
        if gid or scene in ("group", "auto"):
            where += " AND kind='group'"
        if scene == "private":
            where += " AND kind='private'"
        if scene == "auto":
            where += " AND auto_reply=1"

        # Aggregate over the entire interval, independent of the recent list limit.
        sums = ",".join(f"coalesce(sum({key}),0) AS {key}" for key in vision.COUNTERS)
        summary = dict(conn.execute(
            f"""SELECT count(*) AS total, {sums},
                   coalesce(sum(sent>0),0) AS with_images, coalesce(sum(focus),0) AS focus,
                   coalesce(sum(quote>0),0) AS quoted,
                   coalesce(sum(calls>1),0) AS multiple_reads,
                   avg(CASE WHEN requested>0 OR elapsed_ms>0 THEN elapsed_ms END) AS avg_ms,
                   CASE WHEN count(model_calls)=count(*) THEN sum(model_calls) END AS model_calls"""
            + where, params,
        ).fetchone())
        reasons = {}
        for reason, n in conn.execute(
            "SELECT reason,count(*)" + where + " AND reason!='ok' GROUP BY reason ORDER BY count(*) DESC",
            params,
        ):
            key = reason if reason in vision.REASONS else "other"
            reasons[key] = reasons.get(key, 0) + n
        recent = [_trace(row) for row in conn.execute(
            "SELECT *" + where + " ORDER BY at DESC, rowid DESC LIMIT ?", (*params, RECENT),
        )]
    return {"start": start, "end": now, "summary": summary, "reasons": reasons, "recent": recent}


def install(app, settings, db, authenticated):
    db.execute_script(vision.SCHEMA)
    with closing(db.connect()) as conn:
        vision.purge(conn, time.time())

    @app.get("/api/workspace/vision", dependencies=[Depends(authenticated)])
    def show(days: int = 1, scene: Literal["all", "group", "private", "auto"] = "all", group: int = 0):
        if days not in (1, 7) or not 0 <= group < 2**63 or (scene == "private" and group):
            raise HTTPException(422, "请检查统计时段和会话范围。")
        return dashboard(settings, db, days, scene, group)
