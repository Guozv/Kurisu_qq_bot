"""One adaptive goal lease at a time. No reads on unapproved goals."""

from . import owner_tools
from .goal_store import current, ddl_deadlines


async def tick(app):
    service = app.goals
    goal = service.claim()
    if not goal:
        return
    with app.db.transaction() as c:
        now = service.clock()
        if not current(c, app.settings, goal, now):
            return
        due = ddl_deadlines(c, goal, now)
        results = []
        for i, src in enumerate(goal["spec"]["sources"]):
            if src["kind"] == "health":
                status = owner_tools._workload(app.settings, app.db)
                note = "待处理投递 " + str(status["backlog"]["delivery"]) + " 项"
            else:
                note = "已有临近截止时间" if due else "暂无未到期提醒"
            results.append(note)
            c.execute(
                "INSERT OR REPLACE INTO agent_steps VALUES(?,?,?,?,?,?)",
                (goal["id"], goal["version"], goal["run"], "source:" + str(i), now, note),
            )
            c.execute("UPDATE agent_goal_sources SET checked=? WHERE goal=? AND idx=?", (now, goal["id"], i))
        c.execute(
            "UPDATE agent_goal_runs SET tools=? WHERE goal=? AND run=?",
            (len(results), goal["id"], goal["run"]),
        )
        service.finish(c, goal, now, due, "，".join(results))
