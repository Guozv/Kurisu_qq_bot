"""Local goal summaries for the existing morning and evening owner digests."""

from __future__ import annotations

from . import goal_events, goal_store, goal_tools
from .personal_delivery import DAY


def observations(c, s, cfg, now):
    # The morning briefing worker has no BOT_QQ. Reuse only the published owner route.
    if not getattr(s, "bot_qq", None):
        if not hasattr(s, "model_copy"):
            return
        s = s.model_copy(update={"bot_qq": cfg["bot"]})
    if (s.bot_qq, s.owner_qq) != (cfg["bot"], cfg["owner"]):
        return
    for row in c.execute(
        """SELECT * FROM agent_goals WHERE bot=? AND owner=? AND updated>?
        AND (state IN ('done','expired')
          OR (state IN ('running','queued') AND starts<=? AND ends>? AND
              (changes>0 OR (last_check-created>=604800 AND changes=0))))
        ORDER BY updated DESC LIMIT 30""",
        (s.bot_qq, s.owner_qq, now - DAY, now, now),
    ):
        goal = goal_store.decode(row)
        if "仅推送有原文证据的新赛事" in goal["spec"].get("condition", ""):
            continue
        if not goal_store.authorized(c, s, goal, allow_expired=True):
            continue
        blocked = goal_store.blocked_events(c, s, goal)
        counts = goal_events.counts(c, goal, now, blocked)
        if blocked and not counts["total"]:
            continue
        status = {"done": "已结束", "expired": "已到期"}.get(goal["state"], "跟进中")
        dormant=goal["state"] in goal_store.ACTIVE and not goal["changes"]
        key = (goal["id"], goal["version"], goal["changes"], status)
        if dormant:
            key += ("quiet-week",int((goal["last_check"]-goal["created"])//(7*DAY)))
        objective = goal_tools.safe_text(goal["spec"]["objective"], s, 36) or "#" + goal["id"]
        parts = [f"长期目标 · {objective} · {status}", f"已核实 {counts['verified']} 项"]
        if dormant:
            parts.append("连续一周未取得新进展，可复核来源或查询条件")
        if counts["open_issues"]:
            parts.append(f"待核对 {counts['open_issues']} 项")
        if goal["state"] in goal_store.ACTIVE:
            pending = counts["pending"]
            if pending:
                parts.append(f"待确认提醒 {pending} 项")
        if goal["state"] in goal_store.ACTIVE and c.execute(
            "SELECT 1 FROM agent_goal_sources WHERE goal=? AND failures>=3 LIMIT 1",(goal["id"],)
        ).fetchone():
            parts.append("部分来源连续读取失败，建议在目标详情核对或更换来源")
        # Priority 2 participates only in morning and evening collections.
        yield key, 2, "goal", goal["updated"], "，".join(parts)
