"""Typed operational counters. No message text, filenames, private requests or answers."""

from __future__ import annotations

import json
import time

from packages.core.private_hybrid import private_scope
from packages.core.profile_memory import packed
from packages.core.personal_delivery import route, state

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_pdf_checks(
 artifact TEXT PRIMARY KEY REFERENCES owner_pdf_exports(artifact) ON DELETE CASCADE,
 duration INTEGER NOT NULL, requests INTEGER NOT NULL, retries INTEGER NOT NULL,
 tools TEXT NOT NULL, source_pages INTEGER NOT NULL, toc TEXT NOT NULL, delivery INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS agent_task_votes(
 scope TEXT NOT NULL,kind TEXT NOT NULL,ref TEXT NOT NULL,choice TEXT NOT NULL,stamp REAL NOT NULL,
 PRIMARY KEY(scope,kind,ref)
);
"""
TOOLS = {
    "inspect_document",
    "get_document_outline",
    "read_document_pages",
    "render_document_page",
    "search_document",
    "find_document_sections",
    "extract_pdf_pages",
    "verify_artifact",
    "deliver_artifact",
}
VOTES = {"ok", "wrong_scope", "incomplete", "incorrect", "delivery"}


def record(c, aid, context):
    report = context.get("audit")
    if report is not None:
        c.execute(
            "INSERT INTO agent_pdf_checks(artifact,duration,requests,retries,tools,source_pages,toc) VALUES(?,?,?,?,?,?,?)",
            (
                aid,
                report["elapsed"],
                report["requests"],
                report["retries"],
                packed([s for s in report["tools"] if s["name"] in TOOLS]),
                report["count"],
                packed(report["toc"]),
            ),
        )


def files(c, s, lib):
    if not route(c, s) or not state(c, "features", "personal_agent", True):
        return []
    from packages.core.document_agent import ranges

    rows = c.execute(
        """
        SELECT a.id, a.name, a.docs, a.expires, e.pages, o.status, o.attempts, a.created,
               p.duration,p.requests,p.retries,p.tools,p.source_pages,p.toc
        FROM owner_artifacts a JOIN owner_pdf_exports e ON e.artifact=a.id
        JOIN outbox o ON o.dedupe_key='personal:'||e.token||':artifact'
        LEFT JOIN agent_pdf_checks p ON p.artifact=a.id
        WHERE a.scope=? AND a.expires>? ORDER BY a.created DESC LIMIT 20""",
        (private_scope(s), time.time()),
    )
    result = []
    for r in rows:
        docs = json.loads(r["docs"])
        if not lib.check(c, docs):
            continue
        pages = json.loads(r["pages"])
        result.append(
            dict(
                id=r["id"],
                name=r["name"],
                source=docs[0]["id"],
                pages=ranges(pages),
                count=len(pages),
                status=r["status"],
                created=r["created"],
                expires=r["expires"],
                attempts=r["attempts"],
                duration=r["duration"],
                requests=r["requests"],
                retries=r["retries"],
                total=r["source_pages"],
                toc=json.loads(r["toc"] or "[]"),
                tools=json.loads(r["tools"] or "[]"),
            )
        )
    return result


def summary(c, s, days):
    first = time.time() - days * 86400
    scope = (s.bot_qq, s.owner_qq)
    counts = dict(
        c.execute(
            """SELECT o.status,count(*) FROM personal_packages p JOIN outbox o ON o.body=p.token
        WHERE p.bot=? AND p.owner=? AND p.kind IN ('pdf','workflow') AND p.created>? GROUP BY o.status""",
            (*scope, first),
        )
    )
    steps = [
        dict(r)
        for r in c.execute(
            """SELECT st.step,st.result FROM agent_steps st JOIN agent_jobs j ON j.id=st.job
        WHERE j.bot=? AND j.owner=? AND j.kind='workflow' AND st.at>?""",
            (*scope, first),
        )
    ]
    tallies = dict(
        c.execute(
            "SELECT choice,count(*) FROM agent_task_votes WHERE scope=? AND stamp>? GROUP BY choice",
            (private_scope(s), first),
        )
    )
    retries = sum(1 for r in steps if r["step"].startswith("plan-") and r["step"] != "plan-0")
    pdf = c.execute(
        """SELECT coalesce(sum(p.requests),0),coalesce(sum(p.retries),0) FROM agent_pdf_checks p
        JOIN owner_artifacts a ON a.id=p.artifact WHERE a.scope=? AND a.created>?""",
        (private_scope(s), first),
    ).fetchone()
    return dict(
        deliveries=counts,
        feedback=tallies,
        plans=sum(r["step"].startswith("plan-") for r in steps),
        workflow_tools=sum(not r["step"].startswith(("plan-", "check-", "draft-")) for r in steps),
        checks=sum(r["step"].startswith("check-") for r in steps),
        replans=retries,
        active_pdf_requests=pdf[0],
        active_pdf_corrections=pdf[1],
    )
