"""Rule management and cached previews; Gmail credentials remain in its worker."""

import re
import time
from contextlib import closing
from fastapi import Depends, HTTPException, Request
from packages.core.gemini_mail import GeminiMail, config, save_config, SCHEMA
from packages.core.profile_memory import ProfileError
from .profiles import read_body


def install(app, settings, db, authenticated):
    db.execute_script(SCHEMA)
    owner = settings.owner_qq

    @app.get("/api/gemini-mail", dependencies=[Depends(authenticated)])
    async def status():
        with closing(db.connect()) as c:
            messages = [
                dict(r)
                for r in c.execute(
                    "SELECT id,sender,subject,stamp,images,warnings FROM gemini_mail_messages WHERE owner=? ORDER BY stamp DESC LIMIT 30",
                    (owner,),
                )
            ]
            jobs = [
                dict(r)
                for r in c.execute(
                    "SELECT id,state,error,at FROM gemini_mail_requests WHERE owner=? ORDER BY at DESC LIMIT 10",
                    (owner,),
                )
            ]
            deliveries = [
                dict(r)
                for r in c.execute(
                    "SELECT id,status,created_at,last_error,dedupe_key FROM outbox WHERE dedupe_key LIKE ? ORDER BY id DESC LIMIT 100",
                    (f"geminimail:{owner}:%",),
                )
            ]
        return {
            "config": config(db, owner),
            "health": db.get_state("health", "gemini_mail", {}),
            "gmail_health": db.get_state("health", "gmail", {}),
            "messages": messages,
            "requests": jobs,
            "deliveries": deliveries,
        }

    @app.get("/api/gemini-mail/messages/{mid}", dependencies=[Depends(authenticated)])
    async def preview(mid: str):
        with closing(db.connect()) as c:
            row = c.execute(
                "SELECT * FROM gemini_mail_messages WHERE owner=? AND id=?", (owner, mid)
            ).fetchone()
        if not row:
            raise HTTPException(404, "邮件尚未读取。")
        return dict(row)

    @app.post("/api/gemini-mail/config", dependencies=[Depends(authenticated)])
    async def save(request: Request):
        try:
            return save_config(db, owner, await read_body(request))
        except ProfileError as exc:
            raise HTTPException(exc.status, str(exc)) from None

    @app.post("/api/gemini-mail/refresh", dependencies=[Depends(authenticated)])
    async def refresh(request: Request):
        body = await read_body(request)
        if (
            set(body) != {"id"}
            or not isinstance(body["id"], str)
            or not re.fullmatch("[a-zA-Z0-9-]{8,80}", body["id"])
        ):
            raise HTTPException(422)
        with db.transaction() as c:
            if (
                c.execute(
                    "SELECT count(*) FROM gemini_mail_requests WHERE owner=? AND state IN ('queued','running')",
                    (owner,),
                ).fetchone()[0]
                >= 3
            ):
                raise HTTPException(429, "正在读取邮件，请稍后刷新状态。")
            c.execute(
                "INSERT OR IGNORE INTO gemini_mail_requests(owner,id,kind,state,at) VALUES(?,?,'samples','queued',?)",
                (owner, body["id"], time.time()),
            )
        return {"state": "queued"}

    @app.post("/api/gemini-mail/messages/{mid}/send", dependencies=[Depends(authenticated)])
    async def send(mid: str, request: Request):
        if (await read_body(request)) != {"confirmed": True}:
            raise HTTPException(409, "请确认发给主人 QQ。")
        try:
            GeminiMail(settings, db, None).enqueue(mid, manual=True)
        except ProfileError as exc:
            raise HTTPException(exc.status, str(exc)) from None
        return {
            "message": "已处理补发：仅新增未投递邮件或重试明确失败的分段，已发送与待核对部分不会重复发送。"
        }
