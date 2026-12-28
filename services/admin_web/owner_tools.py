"""Authenticated tool preferences and short-lived sandbox downloads."""

import json
import re
import time
from contextlib import closing
from urllib.parse import quote

from fastapi import Depends, HTTPException
from fastapi.responses import Response

from packages.core import agent_mode, pdf_delivery
from packages.core import owner_tools as tools
from packages.core.private_hybrid import configured, private_scope
from packages.core.private_memory import PrivateMemory
from packages.core.personal_delivery import put, route
from packages.core.profile_memory import packed


def install(app, settings, db, authenticated, origin):
    if not configured(settings):
        return
    memory = PrivateMemory(settings, db)
    tools.install(db)
    scope = private_scope(settings)
    with db.transaction() as c:
        put(c, "owner_tools_admin", scope, origin)
    base = "/api/workspace/agent/tools"
    auth = [Depends(authenticated)]

    def require(c):
        if not route(c, settings) or not configured(settings) or private_scope(settings) != scope:
            raise HTTPException(403, "主人授权已变化。")

    def valid(c, row):
        docs = json.loads(row["docs"])
        return not docs or (hasattr(memory, "library") and memory.library.check(c, docs))

    @app.get(base, dependencies=auth)
    async def overview():
        with closing(db.connect()) as c:
            require(c)
            visible = tools._enabled(c, settings, "health")
        metrics = await tools.status(settings, db) if visible else {}
        with closing(db.connect()) as c:
            require(c)
            prefs = tools.policy(c, settings)
            files = []
            for row in c.execute(
                "SELECT id,name,created,expires,docs,length(body) AS bytes FROM owner_artifacts WHERE scope=? AND expires>? ORDER BY created DESC,id LIMIT 60",
                (scope, time.time()),
            ):
                if valid(c, row):
                    item = {k: row[k] for k in ("id", "name", "created", "expires", "bytes")}
                    if pdf := pdf_delivery.status(c, row["id"]):
                        item["delivery"] = pdf
                    files.append(item)
            items = [
                dict(
                    key=k,
                    label=meta.title,
                    description=meta.description,
                    seconds=meta.seconds,
                    access=meta.access,
                    result=meta.result,
                    enabled=prefs[k],
                    available=tools._enabled(c, settings, k),
                )
                for k, meta in tools.TOOLS.items()
            ]
            return dict(
                execution=agent_mode.current(c, settings),
                tools=items,
                revision=prefs["revision"],
                files=files,
                health=metrics if tools._enabled(c, settings, "health") else {},
                sandbox=(settings.data_dir / "agent-sandbox" / tools.sandbox_host.SOCKET).is_socket(),
            )

    @app.post(base + "/execution", dependencies=auth)
    def execution(body: dict):
        if (
            set(body) != {"enabled", "revision"}
            or type(body["enabled"]) is not bool
            or type(body["revision"]) is not int
        ):
            raise HTTPException(422, "执行模式无效。")
        with db.transaction() as c:
            require(c)
            cfg = agent_mode.current(c, settings)
            if cfg["revision"] != body["revision"]:
                raise HTTPException(409, "执行模式已有更新，请刷新。")
            put(c, agent_mode.NS, scope, dict(enabled=body["enabled"], revision=cfg["revision"] + 1))
        return {"ok": True}

    @app.post(base, dependencies=auth)
    def toggle(body: dict):
        if (
            set(body) != {"key", "enabled", "revision"}
            or not isinstance(body["key"], str)
            or body["key"] not in tools.TOOLS
            or type(body["enabled"]) is not bool
            or type(body["revision"]) is not int
        ):
            raise HTTPException(422, "设置项无效。")
        with db.transaction() as c:
            require(c)
            prefs = tools.policy(c, settings)
            if body["revision"] != prefs["revision"]:
                raise HTTPException(409, "设置已变化，请刷新。")
            prefs.update({body["key"]: body["enabled"], "revision": prefs["revision"] + 1})
            c.execute("INSERT OR REPLACE INTO state VALUES(?,?,?)", (tools.POLICY, scope, packed(prefs)))
        return {"ok": True}

    @app.get(base + "/files/{identifier}", dependencies=auth)
    def download(identifier: str):
        with closing(db.connect()) as c:
            require(c)
            row = c.execute(
                "SELECT id,name,docs,body FROM owner_artifacts WHERE scope=? AND id=? AND expires>?",
                (scope, identifier, time.time()),
            ).fetchone()
            pdf = bool(
                row
                and row["name"].endswith(".pdf")
                and row["body"].startswith(b"%PDF-")
                and pdf_delivery.status(c, identifier)
            )
            if (
                not row
                or not valid(c, row)
                or not (pdf or tools.sandbox_host.ALLOWED_OUTPUT.fullmatch(row["name"]))
            ):
                raise HTTPException(404, "附件已过期或不可用。")
            return Response(
                row["body"],
                media_type="application/pdf" if pdf else "application/octet-stream",
                headers={
                    "Content-Disposition": "attachment; filename*=UTF-8''" + quote(row["name"], safe=""),
                    "X-Content-Type-Options": "nosniff",
                    "Cache-Control": "no-store",
                },
            )

    @app.post(base + "/files/{identifier}/delete", dependencies=auth)
    def delete(identifier: str, body: dict):
        if (
            set(body) != {"confirm"}
            or body["confirm"] is not True
            or not re.fullmatch("[a-f0-9]{24}", identifier)
        ):
            raise HTTPException(422, "请确认删除。")
        with db.transaction() as c:
            require(c)
            if not c.execute(
                "DELETE FROM owner_artifacts WHERE id=? AND scope=?", (identifier, scope)
            ).rowcount:
                raise HTTPException(404, "附件不存在。")
        return {"ok": True}
