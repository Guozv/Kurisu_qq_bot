"""Additional goal grants. Each call reuses only the owner-confirmed query or project."""

from __future__ import annotations

import asyncio
from contextlib import closing
import re

from . import academic_review, goal_tools, owner_tools, patrol_public
from .agent_store import Stale
from .personal_delivery import state
from .private_hybrid import clean, options, private_scope

_PUBLIC = {"web", "search", "github", "papers"}


def bind(c, s, src):
    kind = src.get("kind")
    if kind == "project":
        if set(src) != {"kind", "target", "keyword"} or not re.fullmatch(r"[1-9]\d{0,17}", src["target"]):
            raise ValueError("请明确选择一个私人项目。")
        keyword = src["keyword"].strip()
        if not 1 <= len(keyword) <= 120 or not clean(keyword, s, limit=120, for_model=True):
            raise ValueError("请填写项目检索词并移除敏感信息。")
        policy = options(c, s)
        project = c.execute(
            "SELECT version FROM private_projects WHERE scope=? AND id=? AND status='active'",
            (private_scope(s), int(src["target"])),
        ).fetchone()
        if not policy["documents"] or not project:
            raise ValueError("请选择可用的私人知识库项目。")
        return dict(src, keyword=keyword, project_version=project[0], revision=policy["revision"])
    if kind not in _PUBLIC:
        raise ValueError("所选工具、栏目或附加参数不在可授权范围内。")
    item = patrol_public.validate(src)
    if not all(clean(v, s, for_model=True, limit=2048) for v in item.values()):
        raise ValueError("公开查询中不能包含私密信息。")
    if not state(c, "features", "linkreader", s.linkreader_enabled):
        raise ValueError("网页读取未开启。")
    item.update(
        revision=owner_tools.policy(c, s)["revision"],
        access=goal_tools._generation(c, "features", "linkreader"),
    )
    if kind != "web":
        if not state(c, "features", "websearch", s.websearch_enabled) or (
            kind in {"papers", "github"} and not owner_tools._enabled(c, s, kind)
        ):
            raise ValueError("所需公开检索工具未开启。")
        item["search_access"] = goal_tools._generation(c, "features", "websearch")
    return item


def _documents(app, project, hits):
    library = app.memory.library
    rows = []
    with closing(app.db.connect()) as c:
        c.execute("BEGIN")
        for hit in hits:
            doc = library._get(c, hit["id"], hit["version"])
            if doc["project"] != project or hit["project"] != project:
                raise Stale
            if academic_review.protected_input(c, doc):
                continue
            body = goal_tools.safe_text(hit["body"], app.settings, 6000)
            if not body:
                continue
            title = goal_tools.safe_text(doc["name"], app.settings, 100) or "私人项目资料"
            rows.append(
                dict(
                    key=f"doc:{doc['id']}:{hit['chunk']}",
                    title=f"{title} · 资料 #{doc['id']}",
                    text=body,
                    at=doc["uploaded"],
                    date=goal_tools._stamp(doc["uploaded"]),
                    url="",
                )
            )
    return rows


async def collect(app, source, current, ask, *, goal=None):
    if not current():
        raise Stale
    kind = source["kind"]
    if kind == "project":
        if app.memory.library.scope != private_scope(app.settings):
            raise Stale
        project = int(source["target"])
        hits = await app.memory.library.search(source["keyword"], project)
        if not current():
            raise Stale
        rows = await asyncio.to_thread(_documents, app, project, hits)
    elif kind in _PUBLIC:
        src = goal_tools.inputs([source])[0]
        if kind == "web":
            # Constrain redirects to this origin. Never follow links from the fetched document.
            batch = patrol_public._Pages(app, current, kind)
            await batch.add([src["target"]], follow=True)
            if not batch.rows:
                raise ValueError("指定网页暂不可读，请核对原文地址。")
            records = batch.rows.values()
        else:
            records = await patrol_public.collect(app, src, allowed=current, ask=ask)
            if kind=="search" and isinstance(records,patrol_public.SearchRecords):
                from packages.agent.initiative import follow
                await follow(app,goal,records.pages,src["target"],current,ask)
                records = records.pages.rows.values()
        keyword = source.get("keyword", "").casefold()
        rows = []
        for row in records:
            if keyword and keyword not in (row["title"] + " " + row["text"]).casefold():
                continue
            at = goal_tools._publication(row.get("date"))
            rows.append(
                dict(
                    key=row["key"],
                    truncated=bool(row.get("truncated")),
                    title=row["title"],
                    text=row["text"],
                    url=row["url"],
                    at=at,
                    date=goal_tools._stamp(at) if at else "",
                )
            )
    else:
        raise Stale
    if not current():
        raise Stale
    return rows
