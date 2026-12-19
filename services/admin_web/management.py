import io
import time
import uuid
from contextlib import closing

from fastapi import Depends, HTTPException, Request, Response
from PIL import Image

from packages.core.admin_management import ManagementStore
from packages.core.profile_memory import ProfileError
from .profiles import read_body


def install(app,settings,db,authenticated):
    store=ManagementStore(settings,db)

    @app.get('/api/management/catalog',dependencies=[Depends(authenticated)])
    async def catalog():
        return store.catalog()

    @app.get('/api/management/jobs',dependencies=[Depends(authenticated)])
    async def jobs():
        return {"items":store.recent()}

    @app.get('/api/management/jobs/{identifier}',dependencies=[Depends(authenticated)])
    async def job(identifier:str):
        try:
            return store.job(identifier)
        except ProfileError as exc:
            raise HTTPException(exc.status,str(exc)) from None

    @app.post('/api/management/jobs',dependencies=[Depends(authenticated)])
    async def submit(request:Request):
        body=await read_body(request)
        if set(body)-{"id","action","params","confirmed"} or not {"id","action","params"}<=set(body):
            raise HTTPException(422,"操作参数不完整。")
        try:
            return store.submit(body["id"],body["action"],body["params"],body.get("confirmed",False))
        except ProfileError as exc:
            raise HTTPException(exc.status,str(exc)) from None

    @app.post('/api/management/uploads',dependencies=[Depends(authenticated)])
    async def upload(request:Request):
        raw=bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw)>4*1024*1024:
                raise HTTPException(413,"表情图片不能超过 4 MiB。")
        try:
            with Image.open(io.BytesIO(raw),formats=("PNG","JPEG","GIF","WEBP")) as image:
                if image.width*image.height>16_000_000:
                    raise ValueError
                image.verify()
        except (OSError,ValueError,Image.DecompressionBombError):
            raise HTTPException(422,"请选择有效的 PNG、JPEG、GIF 或 WebP 图片。") from None
        identifier=uuid.uuid4().hex
        with db.transaction() as conn:
            conn.execute("DELETE FROM admin_uploads WHERE bot=? AND at<?",(settings.bot_qq,time.time()-3600))
            if conn.execute("SELECT count(*) FROM admin_uploads WHERE bot=?",(settings.bot_qq,)).fetchone()[0]>=10:
                raise HTTPException(429,"待处理图片较多，请等待已有上传完成。")
            conn.execute("INSERT INTO admin_uploads VALUES(?,?,?,?)",(settings.bot_qq,identifier,bytes(raw),time.time()))
        return {"id":identifier}

    def scopes():
        groups=db.get_state("access","groups",settings.group_ids)
        return [f"{settings.bot_qq}:global",f"{settings.bot_qq}:private:{settings.owner_qq}",
                *(f"{settings.bot_qq}:group:{gid}" for gid in groups)]

    @app.get('/api/management/stickers',dependencies=[Depends(authenticated)])
    async def stickers():
        with closing(db.connect()) as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='sticker_assets'").fetchone():
                return {"items":[]}
            allowed=scopes()
            rows=conn.execute("SELECT id,name,mood,manual,scope FROM sticker_assets WHERE image IS NOT NULL AND scope IN ("+
                              ",".join("?" for _ in allowed)+") ORDER BY id DESC LIMIT 60",allowed).fetchall()
            return {"items":[{"id":r["id"],"name":r["name"],"mood":r["mood"],"shared":r["scope"].endswith(":global"),
                              "group_id":r["scope"].split(":")[-1] if ":group:" in r["scope"] else ""} for r in rows]}

    @app.get('/api/management/stickers/{identifier}/image',dependencies=[Depends(authenticated)])
    async def sticker_image(identifier:int):
        with closing(db.connect()) as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='sticker_assets'").fetchone():
                raise HTTPException(404,"图片不存在。")
            row=conn.execute("SELECT image,scope FROM sticker_assets WHERE id=?",(identifier,)).fetchone()
            if not row or row["scope"] not in scopes() or not row["image"]:
                raise HTTPException(404,"图片不存在。")
            data=row["image"]
            with Image.open(io.BytesIO(data)) as image:
                mime=Image.MIME.get(image.format,"image/png")
            return Response(data,media_type=mime)
