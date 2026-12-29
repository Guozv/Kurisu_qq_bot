"""Goal dependencies refer only to a source index or an explicitly selected job version."""

from __future__ import annotations

import json
import time

from . import patrol
from .agent_store import Stale
from .personal_delivery import state

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_dependencies(
 goal TEXT REFERENCES agent_goals(id) ON DELETE CASCADE,version INTEGER,src TEXT,dst TEXT,trigger TEXT,
 PRIMARY KEY(goal,version,src,dst));
CREATE TABLE IF NOT EXISTS agent_goal_stage(
 goal TEXT REFERENCES agent_goals(id) ON DELETE CASCADE,run INTEGER,idx INTEGER,
 facts TEXT,checkpoint TEXT,PRIMARY KEY(goal,run,idx));
"""

_ELIGIBLE = """SELECT id,version,title,kind,spec FROM agent_jobs WHERE bot=? AND owner=? AND project_id=0 AND
 kind IN ('patrol','research','github','read','schedule','watch') AND state IN ('queued','done','running')"""


def ordered(edges):
    pending = {}
    for a, b, cond in edges:
        if cond not in {"success", "all", "change", "time", "missing"}:
            raise ValueError("依赖条件无效。")
        pending.setdefault(a, set())
        pending.setdefault(b, set()).add(a)
    if len(pending) > 20:
        raise ValueError("本轮步骤过多。")
    order = []
    while pending:
        ready = [k for k, v in pending.items() if not v]
        if not ready:
            raise ValueError("任务依赖不能形成循环。")
        for k in ready:
            del pending[k]
        for v in pending.values():
            v.difference_update(ready)
        order.extend(ready)
    return order


def can_link(c, s, db, job):
    try:
        patrol.require(c, s)
        spec = json.loads(job["spec"])
        if job["kind"] == "patrol":
            # Private inbox and site reads must have their own explicit goal filters.
            return patrol.authorized(c, s, db, spec) and not any(
                src["kind"] in ("gmail", "site") for src in spec["sources"]
            )
        if (
            spec.get("parent_report")
            and not c.execute(
                "SELECT 1 FROM agent_reports WHERE bot=? AND owner=? AND id=? AND project_id=0",
                (s.bot_qq, s.owner_qq, spec["parent_report"]),
            ).fetchone()
        ):
            return False
        return state(c, "features", "linkreader", s.linkreader_enabled) and (
            job["kind"] != "research" or state(c, "features", "websearch", s.websearch_enabled)
        )
    except (TypeError, KeyError, ValueError):
        return False


def _job(c, s, link, db=None):
    job = c.execute(
        _ELIGIBLE + " AND id=? AND version=?",
        (s.bot_qq, s.owner_qq, link["id"], link["version"]),
    ).fetchone()
    if not job or not can_link(c, s, db, job):
        raise ValueError("关联任务已停用或版本已变化，请重新确认。")
    return job


def links(c, s, inputs):
    if not isinstance(inputs, list) or len(inputs) > 4:
        raise ValueError("最多关联四个独立任务。")
    result = []
    for link in inputs:
        if (
            not isinstance(link, dict)
            or set(link) != {"id", "version"}
            or type(link["version"]) is not int
            or not 1 <= link["version"] < 2**63
            or not isinstance(link["id"], str)
            or link in result
        ):
            raise ValueError("请选择有效的独立任务。")
        _job(c, s, link)
        result.append(dict(link))
    return result


def options(c, s, db):
    rows = c.execute(_ELIGIBLE + " ORDER BY updated DESC LIMIT 100", (s.bot_qq, s.owner_qq))
    return [dict(id=r["id"], version=r["version"], title=r["title"]) for r in rows if can_link(c, s, db, r)]


def _edges(g):
    n = len(g["spec"]["sources"]) + len(g["spec"].get("links", []))
    edges = [("clock", f"source:{i}", "time") for i in range(n)]
    edges.extend((f"source:{i}", "join", "all") for i in range(n))
    edges.extend(
        [("join", "events", "success"), ("events", "compare", "change"), ("compare", "notify", "success")]
    )
    return edges


def build(c, g):
    edges = _edges(g)
    ordered(edges)
    c.executemany(
        "INSERT INTO agent_dependencies VALUES(?,?,?,?,?)", [(g["id"], g["version"], *e) for e in edges]
    )


def sequence(c, g):
    edges = [
        tuple(row)
        for row in c.execute(
            "SELECT src,dst,trigger FROM agent_dependencies WHERE goal=? AND version=? ORDER BY rowid",
            (g["id"], g["version"]),
        )
    ]
    if not edges:
        # The first release stored goals without a graph.
        build(c, g)
        edges = _edges(g)
    order = ordered(edges)
    if set(edges) != set(_edges(g)):
        raise ValueError("依赖关系与已确认的来源不符。")
    return [int(node.split(":")[1]) for node in order if node.startswith("source:")]


def linked(c, s, db, g, index, previous, *, now=None):
    offset = len(g["spec"]["sources"])
    selected = g["spec"].get("links", [])
    if type(index) is not int or not offset <= index < offset + len(selected):
        raise Stale
    link = selected[index - offset]
    # Always derive the selected link from the current approved definition. Never
    # trust another task ID supplied by a planner or an out-of-date worker.
    from .goal_store import current

    now = time.time() if now is None else now
    if not g.get("lease") or not current(c, s, g, now):
        raise Stale
    job = _job(c, s, link, db)
    if job["kind"] == "patrol":
        record = c.execute(
            """SELECT h.run AS k,h.at,coalesce(p.brief,h.detail) AS summary FROM patrol_history h
            LEFT JOIN personal_packages p ON p.token=h.token AND p.source=h.job AND p.version=h.version
            AND p.kind='patrol' AND p.bot=? AND p.owner=? AND p.expires>?
            WHERE h.job=? AND h.version=? AND h.status IN
            ('已生成','已建档','无相关变化','ok','changed','unchanged','sent','silent','success','no_change')
            ORDER BY h.run DESC LIMIT 1""",
            (s.bot_qq, s.owner_qq, now, job["id"], job["version"]),
        ).fetchone()
    else:
        record = c.execute(
            """SELECT run AS k,created AS at,summary FROM agent_reports WHERE bot=? AND owner=? AND job=? AND version=? AND project_id=0 ORDER BY created DESC LIMIT 1""",
            (s.bot_qq, s.owner_qq, job["id"], job["version"]),
        ).fetchone()
    if not record:
        raise ValueError("尚无可读取结果。")
    if record["k"] == previous.get("seen_run"):
        return [], previous
    return [
        dict(
            key=job["id"],
            kind="link",
            title=job["title"],
            text=record["summary"] or "",
            source=index,
            at=record["at"],
        )
    ], dict(seen_run=record["k"])
