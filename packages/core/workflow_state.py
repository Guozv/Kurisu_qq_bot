"""Short-lived owner grants and evidence, separate from durable, content-free job history."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from contextlib import closing

from packages.core import owner_tools
from packages.core.agent_mode import enabled, current
from packages.core.agent_store import Stale, packed
from packages.core.personal_delivery import package, route, state

DAY = 86400
TABLE = """
CREATE TABLE IF NOT EXISTS workflow_inputs(
 job TEXT PRIMARY KEY REFERENCES agent_jobs(id) ON DELETE CASCADE,
 expires REAL NOT NULL, plan TEXT NOT NULL, cache TEXT NOT NULL DEFAULT '{}',
 result TEXT NOT NULL DEFAULT '{}');
CREATE INDEX IF NOT EXISTS workflow_expiry ON workflow_inputs(expires);
"""


@dataclass(frozen=True)
class Grant:
    key: str
    title: str
    target: object = None


@dataclass(frozen=True)
class TaskPlan:
    objective: str
    deliverable: str
    tools: list[Grant]
    checks: list[str]
    revision: int
    deadline: float
    generation: int

    @classmethod
    def unpack(cls, text):
        value = json.loads(text)
        value["tools"] = [Grant(**item) for item in value["tools"]]
        return cls(**value)

    def bind(self, c, identifier):
        c.execute(
            "INSERT INTO workflow_inputs(job,expires,plan) VALUES(?,?,?)",
            (identifier, self.deadline, packed(asdict(self))),
        )

    def summary(self):
        return {
            "title": self.deliverable,
            "kind": "workflow",
            "minutes": 0,
            "daily": "",
            "parent_report": "",
            "checks": self.checks,
            "tools": [tool.title for tool in self.tools],
        }

    def valid(self, c, s):
        if (
            self.deadline <= time.time()
            or not route(c, s)
            or not state(c, "features", "personal_agent", True)
        ):
            return False
        mode = current(c, s)
        if not mode["enabled"] or mode["revision"] != self.generation:
            return False
        if owner_tools.policy(c, s)["revision"] != self.revision:
            return False
        for tool in self.tools:
            if tool.key in owner_tools.TOOLS:
                if not owner_tools._enabled(c, s, tool.key, self.revision):
                    return False
            if tool.key in ("search", "read"):
                if not state(c, "features", "linkreader", s.linkreader_enabled):
                    return False
                if tool.key == "search" and not state(c, "features", "websearch", s.websearch_enabled):
                    return False
        return True


def load(c, s, task):
    row = c.execute("SELECT * FROM workflow_inputs WHERE job=? AND expires>?", (task, time.time())).fetchone()
    if row:
        plan = TaskPlan.unpack(row["plan"])
        if plan.valid(c, s):
            return plan, json.loads(row["cache"]), json.loads(row["result"])


def get_plan(app, job):
    with closing(app.db.connect()) as c:
        data = load(c, app.settings, job["id"])
        if not data or not enabled(app.settings, app.db):
            raise Stale
        return data[0], data[1]


def outcome(c, s, db, job, key, result):
    # Only a token and opaque references enter the durable queue.
    data = load(c, s, job["id"])
    if not data or not enabled(s, db):
        raise Stale
    plan = data[0]
    c.execute("UPDATE workflow_inputs SET result=?,cache='{}' WHERE job=?", (packed(result), job["id"]))
    token = package(
        s,
        db,
        c,
        key=key,
        kind="workflow",
        title=plan.deliverable,
        source=job["id"],
        version=job["version"],
        summary="",
        expires=plan.deadline,
    )
    if not token:
        raise Stale


def render(c, s, pkg):
    data = load(c, s, pkg["source"])
    if (
        not data
        or not data[2]
        or not c.execute(
            "SELECT 1 FROM agent_jobs WHERE bot=? AND owner=? AND id=? AND version=? AND state='done'",
            (s.bot_qq, s.owner_qq, pkg["source"], pkg["version"]),
        ).fetchone()
    ):
        return None
    return dict(pkg, brief=data[2]["body"])


def detail(c, s, row):
    task = row["id"]
    spec = json.loads(row["spec"])
    data = load(c, s, task)
    steps = [
        json.loads(r[0])
        for r in c.execute(
            "SELECT result FROM agent_steps WHERE job=? AND version=? ORDER BY at", (task, row["version"])
        )
    ]
    team = state(c, "agent_team", f"{s.bot_qq}:{s.owner_qq}", {})
    per = state(c, "agent_limits", f"{s.bot_qq}:{s.owner_qq}", {}).get("per_run", 0)
    return dict(
        objective=data[0].objective if data else "资料已失效",
        deliverable=spec["title"],
        checks=spec["checks"],
        tools=spec["tools"],
        steps=steps,
        budget=min(team.get("limit", 6), per or 6, 6),
        outcome=row["state"],
        result=data[2].get("detail", "") if data and row["state"] == "done" else "",
    )
