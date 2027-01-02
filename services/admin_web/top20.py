"""Authenticated Top 20 poster archive."""

import asyncio
import hashlib
import json
from contextlib import closing
from pathlib import Path
from fastapi import Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from packages.core.cs_top20 import CsTop20Service
from packages.core.model_center import pins
from packages.core import top20_posters as cards

MAX_BACKGROUND_BYTES = 12 * 1024 * 1024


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
    expected_groups: list[int] | None = None
    operation_id: str = Field("", pattern=r"^[0-9a-fA-F-]{0,64}$")


def _broadcast_groups(service, c) -> list[int]:
    allowed = service._allowed_groups(c)
    rows = c.execute("SELECT group_id FROM cs_top20_subscriptions ORDER BY group_id").fetchall()
    return [r[0] for r in rows if r[0] in allowed and cards.enabled(c, r[0])]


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
                broadcast_groups=_broadcast_groups(service, c),
                prompt=cards.art.PROMPT,
                prompt_version=cards.art.VERSION,
                has_api_key=(Path(settings.chatgpt_search_dir) / "top20-image.key").is_file(),
                entries=[{**dict(r), "info": json.loads(r["info"] or "{}")} for r in rows],
            )

    @app.get(path + "/{year}/{rank}/{kind}", dependencies=deps)
    def picture(year: int, rank: int, kind: str, download: bool = False):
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

        im = Image.open(BytesIO(row[0]))
        mime = im.get_format_mimetype()
        headers = {"Cache-Control": "private, no-store"}
        if download:
            ext = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp", "AVIF": "avif"}.get(im.format, "bin")
            headers["Content-Disposition"] = f'attachment; filename="hltv-top20-{year}-{rank}-{kind}.{ext}"'
        return Response(row[0], media_type=mime, headers=headers)

    def delivery(c, op, result=None):
        """A confirmed console send and its receipt commit in the same transaction."""
        if len(op.operation_id) < 16:
            raise HTTPException(422, "请提供有效的操作编号。")
        action = "ui.top20." + op.action
        identity = settings.bot_qq, op.operation_id
        fingerprint = hashlib.sha256(op.model_dump_json().encode()).hexdigest()
        if result is None:
            prior = c.execute("SELECT owner,action,fingerprint,result_data FROM admin_jobs WHERE bot=? AND id=?",
                              identity).fetchone()
            if not prior:
                return None
            if (prior["owner"], prior["action"], prior["fingerprint"]) != (settings.owner_qq, action, fingerprint):
                raise HTTPException(409, "操作编号已用于其他内容。")
            return json.loads(prior["result_data"])
        at = service.clock()
        c.execute("""INSERT INTO admin_jobs(bot,id,owner,action,params,fingerprint,state,created_at,started_at,
                      finished_at,result,result_data) VALUES(?,?,?,?,'{}',?,'done',?,?,?,?,?)""",
                  (*identity, settings.owner_qq, action, fingerprint, at, at, at,
                   f"已将 {op.year} 年第 {op.rank} 名海报加入 {len(result['groups'])} 个群的队列。",
                   json.dumps(result)))
        return result

    @app.post(path, dependencies=deps)
    def update(op: Action, request: Request):
        pair = (op.year, op.rank)
        with db.transaction() as c:
            if op.group not in service._allowed_groups(c):
                raise HTTPException(403, "群未授权")
            tracked = request.scope.get("kurisu.console") and op.action in ("send", "broadcast")
            if tracked and (prior := delivery(c, op)):
                return prior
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
                if tracked:
                    return delivery(c, op, {"ok": True, "queued": 1, "groups": [op.group]})
            elif op.action == "broadcast":
                if op.kind not in ("", "fan") or not row or not row["fan"]:
                    raise HTTPException(400, "请先生成偷谱榜海报")
                if not service._enabled(c):
                    raise HTTPException(409, "CS 赛事功能总开关已关闭")
                targets = _broadcast_groups(service, c)
                if request.scope.get("kurisu.console") and op.expected_groups != targets:
                    raise HTTPException(409, "订阅群已变化，请刷新并重新核对目标。")
                if not targets:
                    raise HTTPException(409, "当前没有已订阅且开启海报的群")
                queued = [gid for gid in targets if cards.queue(service, c, *pair, gid, "fan", manual=True)]
                if not queued:
                    raise HTTPException(409, "请检查海报和订阅群开关")
                result = {"ok": True, "queued": len(queued), "groups": queued}
                return delivery(c, op, result) if tracked else result
            elif op.action == "retry":
                if row and row["state"] in ("fetch", "manual"):
                    raise HTTPException(409, "任务正在进行")
                c.execute(
                    """INSERT INTO top20_cards(year,rank) VALUES(?,?) ON CONFLICT(year,rank)
                    DO UPDATE SET state=CASE WHEN original IS NULL THEN 'fetch' ELSE 'manual' END,
                    error='',due=0,attempts=0,version=version+1""",
                    pair,
                )
                if not row or row["original"] is None:
                    # This confirmed action creates a new acquisition, distinct from an automatic retry.
                    ident = f"{op.year}:{op.rank}"
                    pins.forget(c, settings.bot_qq, "top20_inspect", ident)
                    pins.remember(c, settings.bot_qq, "top20_inspect", ident)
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
                c.execute(
                    """UPDATE top20_sends SET version=?
                    WHERE year=? AND rank=? AND kind='fan' AND manual=0 AND version=?
                      AND key IN (SELECT dedupe_key FROM outbox WHERE status='pending')""",
                    (op.version + 1, *pair, op.version),
                )
        return {"ok": True}

    @app.post(path + "/{year}/{rank}/background", dependencies=deps)
    async def upload_background(year: int, rank: int, group: int, request: Request, version: int = 0):
        if not (2000 <= year <= 2100 and 1 <= rank <= 20):
            raise HTTPException(422, "年份或名次无效")
        pair = (year, rank)
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > MAX_BACKGROUND_BYTES:
                raise HTTPException(413, "图片不能超过 12 MiB。")
        if not raw:
            raise HTTPException(400, "请选择要上传的底图文件。")
        with closing(db.connect()) as c:
            if group not in service._allowed_groups(c):
                raise HTTPException(403, "群未授权")
            if not c.execute("SELECT 1 FROM cs_top20_entries WHERE year=? AND rank=?", pair).fetchone():
                raise HTTPException(404, "无此排名")
            row = c.execute("SELECT * FROM top20_cards WHERE year=? AND rank=?", pair).fetchone()
            if not row or not row["original"]:
                raise HTTPException(409, "请先抓取 HLTV 官方原图")
            if version != row["version"]:
                raise HTTPException(409, "海报已更新，请刷新")
            if row["state"] in ("generate", "manual") and row["due"] > service.clock():
                raise HTTPException(409, "正在生图，请稍后上传")
            info = json.loads(row["info"] or "{}")
            if (
                info.get("layout") != "left65"
                or not isinstance(info.get("alias"), str)
                or not info["alias"].strip()
                or not isinstance(info.get("comment"), str)
                or not info["comment"].strip()
            ):
                raise HTTPException(422, "该官方图版式暂不支持自动合成，或缺少外号与点评")
            original = row["original"]
        from PIL import Image

        try:
            background = await asyncio.to_thread(lambda: cards.art.jpeg(cards.art.decode(bytes(raw))))
        except (OSError, ValueError, Image.DecompressionBombError):
            raise HTTPException(
                422, "请选择有效的 PNG、JPEG、WebP 或 AVIF 图片（边长不少于 450px，不超过 1600 万像素）。"
            ) from None
        try:
            fan = await asyncio.to_thread(cards.art.compose, background, info, original)
        except ValueError:
            raise HTTPException(422, "该官方图版式暂不支持自动合成") from None
        with db.transaction() as c:
            if not c.execute(
                """UPDATE top20_cards SET art=?,fan=?,model='manual-upload',prompt_version=?,
                version=version+1,state='preview',error='',attempts=0,due=0
                WHERE year=? AND rank=? AND version=?""",
                (background, fan, cards.art.VERSION, *pair, version),
            ).rowcount:
                raise HTTPException(409, "海报已更新，请刷新")
        return {"ok": True, "version": version + 1, "state": "preview"}
