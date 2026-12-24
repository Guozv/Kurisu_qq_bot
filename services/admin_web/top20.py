"""Authenticated Top 20 poster archive."""

import json
from contextlib import closing
from fastapi import Depends, HTTPException, Response
from pydantic import BaseModel, Field
from packages.core.cs_top20 import CsTop20Service
from packages.core import top20_posters as cards


class Action(BaseModel):
    action: str
    group: int
    year: int = Field(2026, ge=2000, le=2100)
    rank: int = Field(20, ge=1, le=20)
    version: int = 0
    value: bool | None = None
    alias: str = Field("", max_length=10)
    comment: str = Field("", max_length=40)
    kind: str = ""


def install(app, settings, db, auth):
    service = CsTop20Service(settings, db, source=None)
    path = "/api/workspace/top20-posters"
    deps = [Depends(auth)]

    @app.get(path, dependencies=deps)
    def archive(group: int):
        with closing(db.connect()) as c:
            if group not in service._allowed_groups(c):
                raise HTTPException(403, "群未授权")
            rows = c.execute("""SELECT e.year,e.rank,e.player,a.version,a.state,a.error,a.info,
                a.original IS NOT NULL AS original,a.fan IS NOT NULL AS fan,a.model,a.prompt_version
                FROM cs_top20_entries e LEFT JOIN top20_cards a USING(year,rank)
                ORDER BY year DESC,rank ASC""")
            return dict(
                auto=cards.enabled(c, "auto"),
                group=cards.enabled(c, group),
                entries=[{**dict(r), "info": json.loads(r["info"] or "{}")} for r in rows],
            )

    @app.get(path + "/{year}/{rank}/{kind}", dependencies=deps)
    def picture(year: int, rank: int, kind: str):
        if kind not in ("original", "fan"):
            raise HTTPException(404)
        with closing(db.connect()) as c:
            row = c.execute(
                f"SELECT {kind} FROM top20_cards WHERE year=? AND rank=?", (year, rank)
            ).fetchone()
        if not row or not row[0]:
            raise HTTPException(404)
        from PIL import Image
        from io import BytesIO

        return Response(
            row[0],
            media_type=Image.open(BytesIO(row[0])).get_format_mimetype(),
            headers={"Cache-Control": "private, no-store"},
        )

    @app.post(path, dependencies=deps)
    def update(op: Action):
        pair = (op.year, op.rank)
        with db.transaction() as c:
            if op.group not in service._allowed_groups(c):
                raise HTTPException(403, "群未授权")
            if op.action in ("auto", "group") and op.value is not None:
                key = "auto" if op.action == "auto" else str(op.group)
                c.execute(
                    "INSERT OR REPLACE INTO state VALUES('top20_cards',?,?)", (key, json.dumps(op.value))
                )
                return {"ok": True}
            if not c.execute("SELECT 1 FROM cs_top20_entries WHERE year=? AND rank=?", pair).fetchone():
                raise HTTPException(404, "无此排名")
            row = c.execute("SELECT * FROM top20_cards WHERE year=? AND rank=?", pair).fetchone()
            if (row and op.version != row["version"]) or (not row and op.version):
                raise HTTPException(409, "海报已更新，请刷新")
            if (
                row
                and row["state"] in ("generate", "manual")
                and row["due"] > service.clock()
                and op.action != "send"
            ):
                raise HTTPException(409, "正在生图，请稍后编辑")
            if op.action == "send":
                if not cards.queue(service, c, *pair, op.group, op.kind, manual=True):
                    raise HTTPException(409, "请检查海报和本群订阅开关")
            elif op.action == "retry":
                if row and row["state"] in ("fetch", "manual"):
                    raise HTTPException(409, "任务正在进行")
                c.execute(
                    """INSERT INTO top20_cards(year,rank) VALUES(?,?) ON CONFLICT(year,rank)
                    DO UPDATE SET state=CASE WHEN original IS NULL THEN 'fetch' ELSE 'manual' END,
                    error='',due=0,attempts=0,version=version+1""",
                    pair,
                )
            elif op.action == "edit" and row and row["art"] and op.alias.strip() and op.comment.strip():
                info = dict(json.loads(row["info"]), alias=op.alias.strip(), comment=op.comment.strip())
                background = row["art"]
            else:
                raise HTTPException(400, "请检查海报、外号和点评")
        if op.action == "edit":
            image = cards.art.compose(background, info, row["original"])
            with db.transaction() as c:
                if not c.execute(
                    """UPDATE top20_cards SET info=?,fan=?,version=version+1
                    WHERE year=? AND rank=? AND version=?""",
                    (json.dumps(info, ensure_ascii=False), image, *pair, op.version),
                ).rowcount:
                    raise HTTPException(409, "海报已更新，请刷新")
        return {"ok": True}
