"""Read-only owner projections for project workspaces and decisions.

All controls use the authoritative, versioned write endpoints of their original
feature. We never copy files, message bodies or task step outputs into this view.
"""

from __future__ import annotations

import json
import time
from contextlib import closing, contextmanager

from fastapi import Depends, HTTPException, Query

from packages.core import mail_queue
from packages.core.agent_store import LABELS, describe
from packages.core.personal_delivery import route, state
from packages.core.private_hybrid import configured, options, private_scope

PAGE = 8


def _projects(c, scope):
    return [
        dict(r)
        for r in c.execute(
            "SELECT id,name,status FROM private_projects WHERE scope=? AND status IN ('active','archived') "
            "ORDER BY status,updated DESC,id",
            (scope,),
        )
    ]


def _page(c, columns, source, order, args, offset):
    # All SQL fragments come from the fixed queries below. Request values are bound.
    total = c.execute("SELECT count(*) FROM " + source, args).fetchone()[0]
    rows = c.execute(
        f"SELECT {columns} FROM {source} ORDER BY {order} LIMIT ? OFFSET ?", (*args, PAGE, offset)
    )
    return {"total": total, "items": [dict(row) for row in rows]}


def _job_labels(rows):
    for row in rows:
        row["expired"] = row["state"] == "awaiting" and time.time() - row["updated"] > 86400
        row["label"] = LABELS.get(row["state"], "未知状态")
        row["schedule"] = describe(json.loads(row.pop("spec")))


def _pending(c, settings, scope, identity, offset):
    now = time.time()
    jobs = _page(
        c,
        "id,title,state,spec,version,project_id,updated",
        "agent_jobs WHERE bot=? AND owner=? AND state='awaiting'",
        "updated DESC,id",
        identity,
        offset,
    )
    _job_labels(jobs["items"])
    projects = _page(
        c,
        "id,name,keywords,version",
        "private_projects WHERE scope=? AND status='pending'",
        "updated DESC,id",
        (scope,),
        offset,
    )
    for p in projects["items"]:
        p["keywords"] = json.loads(p["keywords"])
    facts = _page(
        c,
        "m.id,m.version,m.text,m.project,m.status,f.attribute,f.subject",
        """private_memories m LEFT JOIN private_facts f ON m.id=f.memory
             WHERE m.scope=? AND m.status IN ('candidate','pending') AND (m.expires IS NULL OR m.expires>?)
             AND (m.project=0 OR EXISTS (SELECT 1 FROM private_projects WHERE scope=m.scope
             AND id=m.project AND status='active'))""",
        "m.status='pending' DESC,m.updated DESC,m.id",
        (scope, now),
        offset,
    )
    for fact in facts["items"]:
        previous = c.execute(
            """SELECT m.text FROM private_memories m JOIN private_facts f ON m.id=f.memory
                     WHERE m.scope=? AND m.project=? AND lower(f.subject)=lower(?) AND f.attribute=?
                     AND m.status='active' AND (m.expires IS NULL OR m.expires>?) ORDER BY m.updated DESC LIMIT 1""",
            (scope, fact["project"], fact["subject"], fact["attribute"], now),
        ).fetchone()
        fact["previous"] = previous[0] if previous else None
    drafts = {"total": 0, "items": []}
    availability = {}
    evidence = c.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='personal_draft_evidence'"
    ).fetchone()
    # A draft can outlive a mailbox rebind or an opt-out. Filter before counting.
    for row in c.execute(
        """SELECT d.id,d.title,d.due,d.reminder,d.mail,m.subject FROM personal_mail_drafts d
                          JOIN personal_mail m ON d.mail=m.id WHERE m.bot=? AND m.owner=? AND m.account=?
                          AND d.status='pending' AND d.due>? ORDER BY d.due,d.id""",
        (*identity, mail_queue.account_for(c, settings), now),
    ):
        mid = row["mail"]
        if mid not in availability:
            availability[mid] = mail_queue.available(c, settings, mid)
        if not availability[mid]:
            continue
        if offset <= drafts["total"] < offset + PAGE:
            item = dict(row)
            if evidence:
                detail = c.execute(
                    "SELECT project,old_due FROM personal_draft_evidence WHERE draft=?", (row["id"],)
                ).fetchone()
                if detail:
                    item.update(detail)
            drafts["items"].append(item)
        drafts["total"] += 1
    parts = dict(approvals=jobs, proposals=projects, records=facts, drafts=drafts)
    return dict(**parts, total=sum(item["total"] for item in parts.values()))


def _workspace(c, scope, identity, project, offset):
    now = time.time()
    docs = _page(
        c,
        "id,version,name,status,expires,size,progress",
        "private_documents WHERE scope=? AND project=? AND (expires IS NULL OR expires>?)",
        "uploaded DESC,id",
        (scope, project, now),
        offset,
    )
    jobs = _page(
        c,
        "id,title,state,spec,version,updated,next_at",
        "agent_jobs WHERE bot=? AND owner=? AND project_id=? AND kind!='goal'",
        "state='running' DESC,updated DESC,id",
        (*identity, project),
        offset,
    )
    _job_labels(jobs["items"])
    reports = _page(
        c,
        "id,title,created",
        "agent_reports WHERE bot=? AND owner=? AND project_id=?",
        "created DESC,id",
        (*identity, project),
        offset,
    )
    active = "m.scope=? AND m.project=? AND m.status='active' AND (m.expires IS NULL OR m.expires>?)"
    entities = _page(
        c,
        "m.id,m.version,f.category,f.subject,f.attribute,f.value,f.confidence,f.since",
        "private_memories m JOIN private_facts f ON f.memory=m.id WHERE " + active,
        "f.since DESC,m.id",
        (scope, project, now),
        offset,
    )
    memories = _page(
        c,
        "m.id,m.version,m.kind,m.origin,m.text,m.updated",
        "private_memories m WHERE "
        + active
        + " AND NOT EXISTS(SELECT 1 FROM private_facts f WHERE f.memory=m.id)",
        "m.updated DESC,m.id",
        (scope, project, now),
        offset,
    )
    return dict(files=docs, jobs=jobs, reports=reports, entities=entities, memories=memories)


def install(app, settings, db, authenticated):
    if not configured(settings):
        return
    scope = private_scope(settings)
    identity = (settings.bot_qq, settings.owner_qq)
    base = "/api/workspace/agent/projects"
    auth = [Depends(authenticated)]

    def require(c):
        if (
            not configured(settings)
            or (settings.bot_qq, settings.owner_qq) != identity
            or not route(c, settings)
        ):
            raise HTTPException(403, "此私人助手未启动或账号已变更。")

    @contextmanager
    def read():
        with closing(db.connect()) as c:
            c.execute("BEGIN")
            require(c)
            yield c
            c.rollback()
            require(c)

    @app.get(base + "/attention", dependencies=auth)
    def pending(offset: int = Query(0, ge=0, le=1_000_000)):
        with read() as c:
            return dict(
                **_pending(c, settings, scope, identity, offset),
                offset=offset,
                page_size=PAGE,
                choices=[p for p in _projects(c, scope) if p["status"] == "active"],
            )

    @app.get(base, dependencies=auth)
    def view(project: int | None = Query(None, ge=0, lt=2**63), offset: int = Query(0, ge=0, le=1_000_000)):
        with read() as c:
            cfg = options(c, settings)
            projects = _projects(c, scope)
            active = (
                cfg["active"]
                if any(p["id"] == cfg["active"] and p["status"] == "active" for p in projects)
                else 0
            )
            pid = active if project is None else project
            if pid and not any(p["id"] == pid for p in projects):
                raise HTTPException(404, "项目不可用，请返回项目工作区。")
            return dict(
                **_workspace(c, scope, identity, pid, offset),
                current=active,
                selected=pid,
                projects=projects,
                offset=offset,
                page_size=PAGE,
                documents_enabled=bool(cfg["documents"] and state(c, "features", "personal_agent", True)),
            )
