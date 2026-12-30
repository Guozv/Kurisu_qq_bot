"""Group-scoped, local-only quality, event and delivered-source views for the owner."""

from __future__ import annotations

import json
from collections import Counter
from contextlib import closing
from typing import Literal

from fastapi import Depends, HTTPException

from packages.core import memory_curate, memory_feedback
from packages.core.group_context import suspect_summary
from packages.core.memory_privacy import redact_privacy, safe_display_name
from packages.core.profile_memory import ProfileError, state
from .chat_runtime import BYPASS

PAGE = 12
DAY = 86400
CHANNELS = {
    "automatic": "自动召回",
    "tool": "查询记忆",
    "event": "当前事件",
    "history": "查询版本",
    "timeline": "查询时间线",
}
Panel = Literal["overview", "topics", "events", "conflicts", "traces"]


def _percentage(n, total):
    return round(n * 100 / total, 1) if total else None


def _quality(conn, bot, gid, now, days):
    # Align counters and provider calls on the same Beijing calendar days.
    day = int((now + 28800) // DAY)
    first = day - days + 1
    counts = Counter(
        dict(
            conn.execute(
                "SELECT metric,sum(n) FROM group_memory_metrics_daily "
                "WHERE bot=? AND gid=? AND day BETWEEN ? AND ? GROUP BY metric",
                (bot, gid, first, day),
            )
        )
    )
    stats = Counter()
    for kind, outcome, n, size, usage in conn.execute(
        "SELECT kind,outcome,count(*),sum(input+output),count(input+output) FROM chat_events "
        "WHERE bot=? AND gid=? AND at BETWEEN ? AND ? AND kind IN ('recall','memory_call','qwen_memory') "
        "GROUP BY kind,outcome",
        (bot, gid, first * DAY - 28800, now),
    ):
        if kind == "recall":
            if outcome in ("hit", "miss"):
                stats[outcome] += n
        elif kind == "memory_call" or outcome not in BYPASS:
            stats["calls"] += n
            stats["tokens"] += size or 0
            stats["usage"] += usage
    samples = counts["processed"]
    pending, urgent = conn.execute(
        "SELECT count(*),count(*) FILTER(WHERE expires<=?) FROM group_memory_candidates "
        "WHERE bot=? AND gid=? AND expires>?",
        (now + 7200, bot, gid, now),
    ).fetchone()
    waiting = conn.execute(
        "SELECT count(*) FROM group_long_term_memories WHERE bot=? AND gid=? AND status='pending' "
        "AND (expires_at IS NULL OR expires_at>?)",
        (bot, gid, now),
    ).fetchone()[0]
    reviews = conn.execute(
        "SELECT count(*) FROM group_memory_reviews WHERE bot=? AND gid=? AND status='pending' AND at>=?",
        (bot, gid, now - 30 * DAY),
    ).fetchone()[0]
    return {
        **{
            k: counts[k]
            for k in (
                "processed",
                "new",
                "updated",
                "corrected",
                "disputed",
                "duplicate",
                "discarded",
                "expired",
                "exhausted",
                "recovered",
                "realigned",
                "feedback",
                "suggestion",
                "approved",
                "manual_edit",
                "manual_merge",
                "manual_split",
            )
        },
        "first_rate": _percentage(counts["accepted"], counts["proposed"]),
        "calls": stats["calls"],
        "usage": stats["usage"],
        "tokens": stats["tokens"] if stats["usage"] else None,
        "calls_per_100": _percentage(stats["calls"], samples),
        "tokens_per_100": (
            _percentage(stats["tokens"], samples)
            if stats["usage"] and stats["usage"] == stats["calls"]
            else None
        ),
        "hits": stats["hit"],
        "queries": stats["hit"] + stats["miss"],
        "hit_rate": _percentage(stats["hit"], stats["hit"] + stats["miss"]),
        "pending": pending,
        "urgent": urgent,
        "waiting": waiting,
        "reviews": reviews,
    }


def _safe(value, ids, limit=60):
    text = redact_privacy(value, known_ids=ids, limit=limit)
    return "" if suspect_summary(text) else text


def _topics(archive, gid):
    topics = []
    cutoff = archive.clock() - DAY
    for segment in archive.status(gid)["segments"]:
        if segment.get("start_at", segment["end_at"]) < cutoff:
            continue
        ids = archive._base_known_ids(gid, segment["speakers"])
        for thread in segment.get("threads", []):
            if not isinstance(thread, dict) or not (title := _safe(thread.get("title"), ids)):
                continue
            if not all(type(thread.get(k)) is int and thread[k] > 0 for k in ("count", "people")):
                continue
            topics.append(
                {
                    "title": title,
                    "count": thread["count"],
                    "people": thread["people"],
                    "at": thread.get("at") or segment["end_at"],
                }
            )
    return sorted(topics, key=lambda t: t["at"], reverse=True)


def _traces(conn, memory, gid, now, offset):
    scope = (memory.bot, gid, now - 7 * DAY, now)
    condition = " FROM group_memory_traces WHERE bot=? AND gid=? AND at BETWEEN ? AND ?"
    total = conn.execute("SELECT count(*)" + condition, scope).fetchone()[0]
    rows = conn.execute(
        "SELECT at,profiles,refs,short_at,members"
        + condition
        + " ORDER BY at DESC,delivery DESC LIMIT ? OFFSET ?",
        (*scope, PAGE, offset),
    ).fetchall()
    directory = state(conn, "group_profiles", gid, {}).get("members", {})
    items = []
    for row in rows:
        ids = memory._base_known_ids(gid, json.loads(row["members"]))
        profiles = []
        for uid, revision in json.loads(row["profiles"]).items():
            person = directory.get(uid) or {}
            name = safe_display_name(person.get("card") or person.get("nickname"), int(uid), known_ids=ids)
            profiles.append({"name": name or "群成员", "revision": revision})
        refs = []
        for number, (version, method) in json.loads(row["refs"]).items():
            current = memory._lookup(conn, gid, int(number))
            if not current:
                # Deleted items must disappear even from delivered source previews.
                continue
            topic = current["topic"]
            if current["version"] != version:
                record = conn.execute(
                    "SELECT snapshot FROM group_long_term_versions WHERE bot=? AND gid=? AND "
                    "item_id=? AND version=?",
                    (memory.bot, gid, int(number), version),
                ).fetchone()
                topic = json.loads(record[0]).get("topic") if record else ""
            refs.append(
                {
                    "topic": _safe(topic, ids) or "历史记忆",
                    "version": version,
                    "current": current["version"] == version,
                    "id": current["id"],
                    "method": CHANNELS.get(method, "查询记忆"),
                }
            )
        items.append({"at": row["at"], "short_at": row["short_at"], "profiles": profiles, "refs": refs})
    return items, total


def _conflicts(conn, memory, gid, now):
    result = []
    for review in conn.execute(
        "SELECT id,kind,at,memory_id,version FROM group_memory_reviews "
        "WHERE bot=? AND gid=? AND status='pending' AND at>=? ORDER BY at DESC",
        (memory.bot, gid, now - 30 * DAY),
    ):
        row = memory._lookup(conn, gid, review["memory_id"])
        if not row:
            continue
        pub = memory._public_row(row)
        result.append(
            {
                "type": "suggestion",
                "record": review["id"],
                "at": review["at"],
                "reason": memory_feedback.KINDS.get(review["kind"], ("待核实",))[0],
                "item": pub,
                "stale": pub["status"] != "active" or pub["version"] != review["version"],
            }
        )
    for row in conn.execute(
        "SELECT * FROM group_long_term_memories WHERE bot=? AND gid=? AND status='pending' "
        "AND (expires_at IS NULL OR expires_at>?) ORDER BY updated_at DESC,id DESC",
        (memory.bot, gid, now),
    ):
        original = memory._lookup(conn, gid, row["parent_id"]) if row["parent_id"] else None
        result.append(
            {
                "type": "pending",
                "at": row["updated_at"],
                "item": memory._public_row(row),
                "original": memory._public_row(original) if original else None,
            }
        )
    return sorted(result, key=lambda i: i["at"], reverse=True)


def _read(memory, archive, gid, panel, days, offset):
    now = memory.clock()
    with closing(memory.db.connect()) as conn:
        conn.execute("BEGIN")
        if panel == "overview":
            return {"quality": _quality(conn, memory.bot, gid, now, days)}
        if panel == "traces":
            items, total = _traces(conn, memory, gid, now, offset)
            return {"items": items, "total": total}
        if panel == "topics":
            rows = _topics(archive, gid)
        elif panel == "events":
            rows = [
                memory._public_row(row)
                for row in conn.execute(
                    "SELECT * FROM group_long_term_memories WHERE bot=? AND gid=? AND category IN ('event','decision') "
                    "ORDER BY updated_at DESC,id DESC",
                    (memory.bot, gid),
                )
            ]
        else:
            rows = _conflicts(conn, memory, gid, now)
        return {"items": rows[offset : offset + PAGE], "total": len(rows)}


def _write(memory, gid, payload, feedback):
    with memory.db.transaction() as conn:
        if gid not in (state(conn, "access", "groups", memory.settings.group_ids) or []):
            raise ProfileError("此群未获准。", 403)
        if not feedback:
            return memory_curate.curate(memory, conn, gid, payload)
        if (
            set(payload) != {"id", "approve"}
            or type(payload["approve"]) is not bool
            or type(payload["id"]) is not int
            or not 0 < payload["id"] < 2**63
        ):
            raise ProfileError("请选择有效的建议和处理方式。", 422)
        memory_feedback.review(conn, memory, gid, payload["id"], payload["approve"])
        return {"ok": True}


def install(app, authenticated, store, memory, archive, call, base):
    auth = [Depends(authenticated)]

    @app.get(base + "/center", dependencies=auth)
    def center(gid: str, panel: Panel = "overview", days: int = 7, offset: int = 0):
        if days not in (1, 7, 30) or not 0 <= offset <= 100000:
            raise HTTPException(422, "请选择今天、近 7 天或近 30 天。")
        group = call(store.require_group, gid)
        data = _read(memory, archive, group, panel, days, offset)
        call(store.require_group, group)
        return {"group_id": str(group), "panel": panel, "offset": offset, "size": PAGE, **data}

    @app.post(base + "/curate", dependencies=auth)
    def curate(gid: str, payload: dict):
        return call(_write, memory, call(store.require_group, gid), payload, False)

    @app.post(base + "/feedback", dependencies=auth)
    def feedback(gid: str, payload: dict):
        return call(_write, memory, call(store.require_group, gid), payload, True)
