"""Local follow-ups share a goal's reads. They never carry tool arguments or a separate lease."""

from __future__ import annotations

import json

from .goal_schedule import WINDOW

LIMIT = 20
SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_goal_tasks(
 id INTEGER PRIMARY KEY, goal TEXT NOT NULL REFERENCES agent_goals(id) ON DELETE CASCADE,
 goal_version INTEGER NOT NULL, event TEXT NOT NULL REFERENCES agent_events(id) ON DELETE CASCADE,
 version INTEGER NOT NULL, action TEXT NOT NULL, parent INTEGER REFERENCES agent_goal_tasks(id) ON DELETE CASCADE,
 state TEXT NOT NULL CHECK(state IN ('pending','waiting','paused','done','cancelled','expired','stale')),
 created REAL NOT NULL, updated REAL NOT NULL,
 CHECK((parent IS NULL AND action IN ('watch','compare','resolve'))
    OR (parent IS NOT NULL AND action IN ('window','draft'))),
 UNIQUE(event,version,action));
CREATE INDEX IF NOT EXISTS goal_task_status ON agent_goal_tasks(goal,goal_version,state);
CREATE INDEX IF NOT EXISTS goal_task_children ON agent_goal_tasks(parent);
"""
_LABELS = {
    "watch": "跟踪后续变化",
    "window": "截止前 48 小时加密巡查",
    "compare": "核对私人 DDL",
    "draft": "确认提醒草稿",
    "resolve": "核对来源分歧",
}
_STATUS = {
    "pending": "持续跟进",
    "waiting": "待主人确认",
    "paused": "已暂停",
    "done": "已完成",
    "cancelled": "已终止",
    "expired": "已到期",
    "stale": "已失效",
}
_OPEN = {"pending", "waiting", "paused"}


def _current(c, g, now):
    # The runner checks live grants before planning and again before each read.
    # Reject stale or expanded snapshots even if a caller has retained a previous lease.
    row = c.execute("SELECT * FROM agent_goals WHERE id=?", (g["id"],)).fetchone()
    return (
        row
        and row["state"] in {"queued", "running"}
        and row["starts"] <= now < row["ends"]
        and (not row["lease"] or row["until_at"] > now)
        and all(
            row[k] == g[k]
            for k in ("bot", "owner", "version", "epoch", "state", "run", "lease", "starts", "ends")
        )
        and json.loads(row["spec"]) == g["spec"]
    )


def stop(c, g, dest, now):
    state = {"paused": "paused", "expired": "expired", "done": "cancelled", "cancelled": "cancelled"}.get(
        dest, "stale"
    )
    c.execute(
        """UPDATE agent_goal_tasks SET state=?,updated=? WHERE goal=? AND goal_version=?
        AND state IN ('pending','waiting','paused')""",
        (state, now, g["id"], g["version"]),
    )


def _plans(event, ddl, g, now):
    if event["status"] == "conflict":
        yield "resolve", "waiting", None
        return
    due = event["due"]
    if ddl and (event["draft"] or event["reminder_id"]):
        yield "compare", "done", None
        if event["draft"]:
            status = {"confirmed": "done", "ignored": "cancelled", "stale": "stale"}.get(
                event["draft"], "waiting" if due > now else "expired"
            )
            yield "draft", status, "compare"
    # One registration deadline passing must not stop watching for supplementary rounds.
    yield "watch", "pending", None
    if (
        due > event["updated"]
        and due - WINDOW < g["ends"]
        and g["spec"]["fast_minutes"] < g["spec"]["normal_minutes"]
    ):
        # The end of a window does not prove an authorized read succeeded.
        yield "window", "pending" if due > now else "expired", "watch"


def sync(c, g, now, *, blocked=()):
    """Reconcile in the same transaction as evidence, a draft decision or a resume."""
    if not _current(c, g, now):
        return ""
    key = g["id"], g["version"]
    c.execute(
        """UPDATE agent_goal_tasks AS t SET state='stale',updated=?
        WHERE goal=? AND goal_version=? AND state IN ('pending','waiting','paused')
        AND NOT EXISTS (SELECT 1 FROM agent_events WHERE id=t.event AND version=t.version)""",
        (now, *key),
    )
    rows = c.execute(
        """SELECT e.id,e.version,e.status,e.due,e.updated,e.reminder_id,d.status AS draft
        FROM agent_events e LEFT JOIN agent_goal_drafts d ON d.event=e.id AND d.version=e.version
        AND d.goal=e.goal AND d.goal_version=e.goal_version
        WHERE e.goal=? AND e.goal_version=? AND e.status IN ('verified','conflict')
        AND e.id NOT IN (SELECT value FROM json_each(?))
        ORDER BY e.due<=?,e.due,e.updated DESC,e.id""",
        (*key, json.dumps(list(blocked)), now),
    )
    ddl = any(s["kind"] == "ddl" for s in g["spec"]["sources"])
    tasks = {
        (r["event"], r["version"], r["action"]): r
        for r in c.execute(
            """SELECT t.* FROM agent_goal_tasks t JOIN agent_events e ON e.id=t.event AND e.version=t.version
            WHERE t.goal=? AND t.goal_version=?""",
            key,
        )
    }
    # Reconcile existing tasks first. Replaying a round cannot reopen a terminal task
    # or displace an earlier follow-up when the limit is reached.
    count = sum(t["state"] in _OPEN for t in tasks.values())
    new = []
    for event in rows:
        for action, state, parent in _plans(event, ddl, g, now):
            identity = event["id"], event["version"], action
            task = tasks.get(identity)
            if not task:
                new.append((identity, state, parent))
            elif task["state"] in _OPEN and state != task["state"]:
                c.execute(
                    "UPDATE agent_goal_tasks SET state=?,updated=? WHERE id=?", (state, now, task["id"])
                )
                count -= int(state not in _OPEN)
    limited = False
    for identity, state, parent in new:
        parent_task = tasks.get((*identity[:2], parent)) if parent else None
        if (state in _OPEN and count >= LIMIT) or (parent and not parent_task):
            limited = True
            continue
        result = c.execute(
            """INSERT INTO agent_goal_tasks(goal,goal_version,event,version,action,state,parent,created,updated)
            VALUES(?,?,?,?,?,?,?,?,?)""",
            (*key, *identity, state, parent_task["id"] if parent else None, now, now),
        )
        tasks[identity] = {"id": result.lastrowid}
        count += int(state in _OPEN)
    count -= sum(t["state"] in _OPEN for k, t in tasks.items() if k[0] in blocked)
    if not count:
        return ""
    return f"跟进中 {count} 项" + ("，已达上限，余项待补" if limited else "")


def priorities(c, g, now, *, blocked=()) -> list[int]:
    """Rank the already authorized source reads. Never append a read to the parent's plan."""
    if not _current(c, g, now):
        return []
    run = c.execute("SELECT * FROM agent_goal_runs WHERE goal=? AND run=?", (g["id"], g["run"])).fetchone()
    remaining = len(g["spec"]["sources"])
    if run:
        charged = max(0, now - run["charged_at"]) if run["charged_at"] else 0
        if run["elapsed"] + charged >= 1800 or run["finished"] or run["inflight"] or run["replans"] > 3:
            return []
        remaining = max(0, 20 - run["tools"])
    sources = g["spec"]["sources"]
    # Resolving a conflict selects existing evidence. There is no new proof in
    # that event version, so retain only the selected citation and deadline.
    rows = c.execute(
        """SELECT p.source,p.kind FROM agent_goal_tasks t
        JOIN agent_events e ON e.id=t.event AND e.version=t.version AND e.goal=t.goal
          AND e.goal_version=t.goal_version AND e.status='verified'
        JOIN agent_event_evidence p ON p.event=e.id AND p.goal=t.goal AND p.status='verified'
          AND (p.version=e.version OR (p.version<e.version AND e.due>0 AND p.due=e.due AND p.url=e.url
              AND NOT EXISTS (SELECT 1 FROM agent_event_evidence cur WHERE cur.event=e.id
                              AND cur.version=e.version AND cur.status='verified')))
        WHERE t.goal=? AND t.goal_version=? AND t.state='pending'
          AND t.event NOT IN (SELECT value FROM json_each(?))
          AND (t.action='watch' OR (t.action='window' AND e.due>? AND e.due<=?))
        ORDER BY t.action='window' DESC,e.due<=?,e.due,t.id,p.source""",
        (g["id"], g["version"], json.dumps(list(blocked)), now, now + WINDOW, now),
    )
    order = dict.fromkeys(i for i, kind in rows if 0 <= i < len(sources) and sources[i]["kind"] == kind)
    return list(order)[:remaining]


def detail(c, g, now, *, blocked=()) -> list[dict]:
    rows = c.execute(
        """SELECT t.id,t.event,t.version,t.action,t.state,t.updated,1+(t.parent IS NOT NULL) AS depth,
        e.kind,coalesce(json_extract(e.history,'$['||(t.version-1)||'].title'),e.title) AS title,
        coalesce(json_extract(e.history,'$['||(t.version-1)||'].due'),e.due) AS due
        FROM agent_goal_tasks t JOIN agent_events e ON e.id=t.event
        WHERE t.goal=? AND t.goal_version=? AND e.goal=t.goal AND e.goal_version=t.goal_version
        AND t.event NOT IN (SELECT value FROM json_each(?))
        ORDER BY t.state IN ('pending','waiting','paused') DESC,t.updated DESC,t.id DESC LIMIT 60""",
        (g["id"], g["version"], json.dumps(list(blocked))),
    )
    result = []
    for row in rows:
        action = row["action"]
        label = _LABELS[action]
        status = _STATUS[row["state"]]
        if action == "watch" and row["kind"] == "选课":
            label = "跟进补选和时间变更"
        if action == "window" and row["state"] == "pending":
            status = "等待进入窗口" if row["due"] > now + WINDOW else "高频巡查中"
            if row["due"] <= now:
                status = "窗口已结束"
        result.append(dict(row, title=f"{label} · {row['title']}", status=status))
    return result
