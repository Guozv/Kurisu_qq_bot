"""Short-lived owner grants and evidence, separate from durable, content-free job history."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from contextlib import closing

from packages.core import owner_tools
from packages.core.agent_metrics import run_limit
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
CREATE TABLE IF NOT EXISTS workflow_outputs(
 job TEXT REFERENCES workflow_inputs(job) ON DELETE CASCADE, name TEXT, body BLOB, PRIMARY KEY(job,name));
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
    docs: list = field(default_factory=list)
    policy: int = -1
    pin: int = 0
    account: str = ""
    facts: list = field(default_factory=list)
    artifact: dict | None = None
    reading: dict | None = None
    due: float = 0
    original: str = ""
    combination: bool = False
    table_delivery: bool = False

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
            "due": self.due,
            "tools": [tool.title for tool in self.tools],
        }

    def valid(self, c, s):
        if (
            self.deadline <= time.time()
            or (self.combination and not state(c, "features", "workflow_combinations", True))
            or not route(c, s)
            or not state(c, "features", "chat", s.chat_enabled)
            or not state(c, "features", "personal_agent", True)
        ):
            return False
        mode = current(c, s)
        if not mode["enabled"] or mode["revision"] != self.generation:
            return False
        if owner_tools.policy(c, s)["revision"] != self.revision:
            return False
        if self.table_delivery and (
            not self.account or [tool.key for tool in self.tools] != ["mail", "python"]
        ):
            return False
        if self.reading is not None:
            from packages.core.document_workflow import valid

            if not valid(c, s, self):
                return False
        if self.artifact is not None:
            from packages.core.artifact_view import valid

            if (
                [t.key for t in self.tools] != ["python"]
                or not valid(c, s, {"artifact": self.artifact, "documents": self.docs})
                or self.artifact["format"] not in ("csv", "xlsx")
                or self.deadline > self.artifact["expires"]
                or self.facts
                or self.account
            ):
                return False
        if self.policy >= 0:
            from packages.core.private_documents import VISIBLE
            from packages.core.private_hybrid import options, private_scope
            from packages.core.mail_reader import current as mailbox

            cfg = options(c, s)
            if (cfg["revision"], cfg["active"]) != (self.policy, self.pin):
                return False
            if self.account and mailbox(c, s) != (s.bot_qq, s.owner_qq, self.account):
                return False
            if not state(c, "features", "chat", s.chat_enabled):
                return False
            for fact, version in self.facts:
                if (
                    not cfg["memory"]
                    or not c.execute(
                        "SELECT 1 FROM private_memories WHERE scope=? AND id=? AND version=? AND origin='owner' AND status='active' AND (expires IS NULL OR expires>?)",
                        (private_scope(s), fact, version, time.time()),
                    ).fetchone()
                ):
                    return False
            for ref in self.docs:
                if (
                    not cfg["documents"]
                    or not c.execute(
                        f"SELECT 1 FROM private_documents d WHERE {VISIBLE} AND d.id=? AND d.version=? AND d.status='ready'",
                        (private_scope(s), time.time(), ref["id"], ref["version"]),
                    ).fetchone()
                ):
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


def install(c):
    # Trigger installation is deliberately deferred until the document tables exist.
    for event in ("DELETE", "UPDATE OF version,scope"):
        name = "workflow_forget" if event == "DELETE" else "workflow_version"
        c.execute(f"""CREATE TRIGGER IF NOT EXISTS {name} AFTER {event} ON private_documents
            BEGIN DELETE FROM workflow_inputs WHERE EXISTS(SELECT 1 FROM json_each(plan,'$.docs')
            WHERE json_extract(value,'$.id')=OLD.id); END""")

    # Source documents authorize revocation, never a read of pages outside a copy.
    for event in ("DELETE", "UPDATE OF version,scope"):
        suffix = "drop" if event == "DELETE" else "change"
        c.execute(f"""CREATE TRIGGER IF NOT EXISTS reading_parent_{suffix} AFTER {event} ON private_documents
            BEGIN DELETE FROM workflow_inputs WHERE EXISTS(SELECT 1 FROM json_each(plan,'$.reading.copy.sources')
                WHERE json_extract(value,'$.id')=OLD.id); END""")
    for event in ("DELETE", "UPDATE"):
        c.execute(f"""CREATE TRIGGER IF NOT EXISTS reading_result_{event} AFTER {event} ON owner_artifacts
            BEGIN DELETE FROM workflow_inputs WHERE json_extract(plan,'$.reading.copy.id')=OLD.id; END""")

    # A copy can have no parent documents, so document revocation alone is insufficient.
    for event in ("DELETE", "UPDATE"):
        c.execute(f"""CREATE TRIGGER IF NOT EXISTS workflow_copy_{event} AFTER {event} ON owner_artifacts
            BEGIN DELETE FROM workflow_inputs WHERE json_extract(plan,'$.artifact.id')=OLD.id; END""")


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
        plan, cache, _ = data
        # This cache also carries in-flight markers and read receipts. Never replay them
        # under another model version or discard them to force a fresh generation.
        version = [job["run"], job.get("_model_revision", 0)]
        if cache and cache.get("_model_run", [job["run"], 0]) != version:
            raise Stale
        if version[1]:
            cache["_model_run"] = version
        return plan, cache


def outcome(c, s, db, job, key, result):
    # Only a token and opaque references enter the durable queue.
    data = load(c, s, job["id"])
    if not data or not enabled(s, db):
        raise Stale
    plan = data[0]
    if plan.reading:
        key = "reading:" + plan.reading["token"]
    if any(g.key == "python" for g in plan.tools):
        from packages.core.workflow_calculation import publish

        publish(c, s, job["id"], plan, result, data[1])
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
    if plan.table_delivery:
        from packages.core.workflow_delivery import enqueue

        enqueue(c, s, db, job, plan, result, token)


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


def references(items):
    return [{key: row.get(key, "") for key in ("title", "url", "version", "date")} for row in items[:5]]


def goals(data):
    if not data:
        return []
    plan, cache, result = data
    items = []
    for i, grant in enumerate(plan.tools, 1):
        key = f"{grant.key}_{i}"
        attempts = [cache[f"{key}-{n}"] for n in range(4) if f"{key}-{n}" in cache]
        status = (
            "done"
            if result or any(attempts)
            else "missing"
            if attempts or key in cache.get("source_missing", [])
            else "pending"
        )
        depends = ["mail_1"] if plan.account and grant.key == "python" else []
        evidence = result.get("verified", {}).get(key) or references(next((a for a in attempts if a), []))
        items.append(dict(tool=key, title=grant.title, status=status, depends_on=depends, evidence=evidence))
    return items


def render_partial(c, s, pkg):
    data = load(c, s, pkg["source"])
    job = c.execute(
        "SELECT state,reason FROM agent_jobs WHERE bot=? AND owner=? AND id=? AND version=?",
        (s.bot_qq, s.owner_qq, pkg["source"], pkg["version"]),
    ).fetchone()
    if not data or not job or data[2] or job["state"] not in ("queued", "paused", "running"):
        return
    _, cache, _ = data
    lines = []
    waiting = []
    for item in goals(data):
        if item["status"] != "done":
            waiting.append(item["title"])
            continue
        evidence = next(
            (cache.get(f"{item['tool']}-{i}") for i in range(4) if cache.get(f"{item['tool']}-{i}")), []
        )
        if evidence:
            lines.append(f"· {item['title']}，已核实 {len(evidence)} 条依据。")
            if item["tool"].startswith(("read_", "github_", "papers_", "search_")):
                lines.append(
                    " ".join(
                        filter(None, [evidence[0].get("title", "")[:70], evidence[0].get("date", "")[:24]])
                    )
                )
            if url := evidence[0].get("url"):
                lines.append(url[:350])
    if not lines:
        return
    note = (
        "请求是否完成尚不明确，已暂停，需在任务中心核实。"
        if job["reason"] in ("uncertain", "interrupted")
        else (
            "任务已暂停，请在任务中心查看原因。"
            if job["state"] == "paused"
            else "还在核对，完成后发最终结果。"
        )
    )
    if job["reason"] in ("budget", "run_limit"):
        note = "模型请求额度受限，已保留核验进度，请在任务中心查看。"
    if waiting:
        lines.append("待完成项目包括" + "、".join(waiting))
    else:
        lines.append("最终结论仍待独立复核。")
    return dict(pkg, brief="任务 #" + pkg["source"] + " · 已核实的进展\n" + "\n".join(lines) + "\n" + note)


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
    limits = state(c, "agent_limits", f"{s.bot_qq}:{s.owner_qq}", {})
    reading = None
    if data and data[0].reading:
        plan = data[0]
        names = []
        copy = plan.reading.get("copy")
        if copy:
            label = c.execute(
                "SELECT name FROM owner_artifacts WHERE id=? AND scope=?", (copy["id"], copy["scope"])
            ).fetchone()
            if label:
                names.append("副本 · " + label[0])
        for ref in plan.docs:
            name = c.execute(
                "SELECT name FROM private_documents WHERE id=? AND version=?", (ref["id"], ref["version"])
            ).fetchone()
            if name:
                names.append(f"文件 #{ref['id']} · {name[0]}")
        delivery = {"progress": "none", "final": "none"}
        for kind, status, mid in c.execute(
            """SELECT p.kind,o.status,r.mid FROM personal_packages p JOIN outbox o ON o.body=p.token
            LEFT JOIN personal_receipts r ON p.token=r.token AND r.part='brief'
            WHERE p.source=? AND p.bot=? AND p.owner=? AND p.kind IN ('reading_status','workflow')""",
            (task, s.bot_qq, s.owner_qq),
        ):
            delivery["final" if kind == "workflow" else "progress"] = "sent" if mid else status
        reading = dict(files=names, delivery=delivery)
    from .patrol_schedule import stamp

    return dict(
        **({"reading": reading} if reading else {}),
        due=spec.get("due", 0),
        data_date=stamp(spec.get("due") or row["created"])[:10],
        expected_files=["CSV / XLSX"] if data and data[0].table_delivery else [],
        objective=(data[0].original or data[0].objective) if data else "资料已失效",
        deliverable=spec["title"],
        checks=spec["checks"],
        tools=spec["tools"],
        goals=goals(data),
        steps=steps,
        budget=run_limit(limits, team),
        outcome="needs_input"
        if row["reason"] in {"attachment_many", "mail_many", "section_many", "section_conflict"}
        else row["state"],
        result=data[2].get("detail", "") if data and row["state"] == "done" else "",
    )
