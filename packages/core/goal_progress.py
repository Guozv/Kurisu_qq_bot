"""Local goal summaries for the existing morning and evening owner digests."""

from __future__ import annotations

from . import goal_store, goal_tools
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
          OR (state IN ('running','queued') AND starts<=? AND ends>? AND changes>0))
        ORDER BY updated DESC LIMIT 30""",
        (s.bot_qq, s.owner_qq, now - DAY, now, now),
    ):
        goal = goal_store.decode(row)
        if not goal_store.authorized(c, s, goal) or not all(
            goal_tools.allowed(c, s, src) for src in goal["spec"]["sources"]
        ):
            continue
        status = {"done": "已结束", "expired": "已到期"}.get(goal["state"], "跟进中")
        key = (goal["id"], goal["version"], goal["changes"], status)
        objective = goal_tools.safe_text(goal["spec"]["objective"], s, 36) or "#" + goal["id"]
        verified, open_issues = c.execute(
            """SELECT count(*) FILTER(WHERE status='verified'),
            count(*) FILTER(WHERE status IN ('unclear','conflict'))
            FROM agent_events WHERE goal=? AND goal_version=?""",
            (goal["id"], goal["version"]),
        ).fetchone()
        parts = [f"长期目标 · {objective} · {status}", f"已核实 {verified} 项"]
        if open_issues:
            parts.append(f"待核对 {open_issues} 项")
        if goal["state"] in goal_store.ACTIVE:
            pending = c.execute(
                """SELECT count(*) FROM agent_goal_drafts WHERE goal=? AND goal_version=?
                AND status='pending' AND due>?""",
                (goal["id"], goal["version"], now),
            ).fetchone()[0]
            if pending:
                parts.append(f"待确认提醒 {pending} 项")
        # Priority 2 participates only in morning and evening collections.
        yield key, 2, "goal", goal["updated"], "，".join(parts)
