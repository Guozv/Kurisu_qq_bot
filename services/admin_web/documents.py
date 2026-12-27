"""Authenticated project workspace. Files are parsed by the bot in a disposable process."""

from __future__ import annotations

import asyncio
import base64
from contextlib import closing
from urllib.parse import quote

from fastapi import Depends, HTTPException, Request, Query
from fastapi.responses import Response

from packages.core.document_text import MAX_SIZE
from packages.core.profile_memory import ProfileError, state


def install(app, settings, db, authenticated, memory):
    library = memory.library
    base = "/api/workspace/agent/documents"

    def authorized():
        try:
            memory._require()
        except ProfileError as e:
            raise HTTPException(e.status, str(e)) from None
        with closing(db.connect()) as c:
            cfg = state(c, "personal_delivery", "active", {})
            if cfg and (cfg.get("bot"), cfg.get("owner")) != (settings.bot_qq, settings.owner_qq):
                raise HTTPException(403, "当前主人身份已变更。")

    guards = [Depends(authenticated), Depends(authorized)]

    def call(fn, *args, **kw):
        try:
            return fn(*args, **kw)
        except ProfileError as e:
            raise HTTPException(e.status, str(e)) from None

    @app.get(base, dependencies=guards)
    def overview(project: int = Query(0, ge=0, lt=2**63), offset: int = Query(0, ge=0, le=1_000_000)):
        result = call(library.list, project, offset, manage=True)
        with closing(db.connect()) as c:
            c.execute("BEGIN")

            def rows(query, *params):
                return [dict(r) for r in c.execute(query, params)]

            result["projects"] = rows(
                "SELECT id,name,status FROM private_projects WHERE scope=? AND status!='pending' ORDER BY updated DESC",
                memory.scope,
            )
            result["facts"] = rows(
                """SELECT f.memory,f.category,f.subject,f.attribute,f.value,f.confidence,f.since,f.until_at,f.successor,
                     m.origin,m.status,m.version,m.text FROM private_facts f JOIN private_memories m ON m.id=f.memory
                     WHERE m.scope=? AND m.project=? AND (m.expires IS NULL OR m.expires>?)
                     ORDER BY m.status='pending' DESC,m.updated DESC LIMIT 150""",
                memory.scope,
                project,
                memory.clock(),
            )
            result["memories"] = rows(
                """SELECT id,text FROM private_memories WHERE scope=? AND project=? AND status='active'
                     AND (expires IS NULL OR expires>?) ORDER BY updated DESC LIMIT 5""",
                memory.scope,
                project,
                memory.clock(),
            )
            result["jobs"], result["reports"] = [], []
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_jobs'").fetchone():
                args = (settings.bot_qq, settings.owner_qq, project)
                result["jobs"] = rows(
                    "SELECT id,title,state FROM agent_jobs WHERE bot=? AND owner=? AND project_id=? ORDER BY updated DESC LIMIT 5",
                    *args,
                )
                result["reports"] = rows(
                    "SELECT id,title FROM agent_reports WHERE bot=? AND owner=? AND project_id=? ORDER BY created DESC LIMIT 5",
                    *args,
                )
        authorized()
        return result

    @app.post(base + "/upload", dependencies=guards)
    async def upload(req: Request):
        if req.headers.get("content-type") != "application/octet-stream":
            raise HTTPException(415, "请选择原始文件。")
        try:
            name = base64.b64decode(req.headers["x-filename-b64"], validate=True).decode("utf8")
            project = int(req.headers.get("x-project", "0"))
            mode = req.headers.get("x-retention", "temporary")
            if mode not in ("temporary", "save") or not 0 <= project < 2**63:
                raise ValueError
        except (KeyError, ValueError, UnicodeError):
            raise HTTPException(422, "文件名或保存方式无效。") from None
        data = bytearray()
        async for chunk in req.stream():
            if len(data) + len(chunk) > MAX_SIZE:
                raise HTTPException(413, "文件超过 20 MiB。")
            data.extend(chunk)
        authorized()
        return await asyncio.to_thread(
            call, library.add, name, bytes(data), project=project, permanent=mode == "save"
        )

    @app.post(base + "/search", dependencies=guards)
    async def search(body: dict):
        query = body.get("query")
        if (
            set(body) != {"project", "query"}
            or not isinstance(query, str)
            or not 1 <= len(query.strip()) <= 300
        ):
            raise HTTPException(422, "请输入不超过 300 个字的查询。")
        try:
            hits = await library.search(query.strip(), body["project"])
            authorized()
            if not library.valid(hits):
                raise HTTPException(409, "检索期间资料已变化。")
            return {"items": hits}
        except ProfileError as e:
            raise HTTPException(e.status, str(e)) from None

    @app.get(base + "/{doc}/preview", dependencies=guards)
    def preview(doc: int, version: int, offset: int = Query(0, ge=0, le=3000)):
        return call(library.preview, doc, version, offset)

    @app.get(base + "/{doc}/download", dependencies=guards)
    def download(doc: int, version: int):
        name, data = call(library.raw, doc, version)
        return Response(
            data,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": "attachment; filename*=UTF-8''" + quote(name, safe=""),
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
            },
        )

    @app.post(base + "/{doc}", dependencies=guards)
    def mutate(doc: int, body: dict):
        if set(body) - {"version", "action", "project", "confirmed"} or body.get("action") not in (
            "save",
            "move",
            "parse",
            "delete",
        ):
            raise HTTPException(422, "文件操作无效。")
        if body["action"] == "delete" and body.get("confirmed") is not True:
            raise HTTPException(409, "请确认删除原文件和索引。")
        return {"file": call(library.change, doc, body.get("version"), body["action"], body.get("project"))}
