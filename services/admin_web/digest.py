"""Read protected personal mail, resolve DDL proposals and inspect acknowledged delivery parts."""

import json
import time
from contextlib import closing

from fastapi import Depends, HTTPException, Request, Response

from packages.core import gemini_mail, mail_queue, personal_delivery as delivery, proactive, mail_reader
from packages.core.personal_briefing import render
from .profiles import read_body


def install(app, settings, db, authenticated):
    db.execute_script(
        delivery.SCHEMA + mail_queue.SCHEMA + gemini_mail.SCHEMA + proactive.SCHEMA + mail_reader.SCHEMA
    )
    bot, owner = settings.bot_qq, settings.owner_qq
    access = [Depends(authenticated)]
    base = "/api/workspace/agent"
    scope = f"{bot}:{owner}"

    def require(c):
        if (
            not bot
            or not owner
            or (bot, owner) != (settings.bot_qq, settings.owner_qq)
            or not delivery.route(c, settings)
        ):
            raise HTTPException(403, "此私人助手未启用或授权已经变更。")

    def attention(c, kind):
        return [
            dict(r)
            for r in c.execute(
                "SELECT o.id,o.status,o.attempts,p.title,p.kind,o.created_at,substr(o.dedupe_key,-6) AS phase "
                "FROM personal_packages p JOIN outbox o ON o.body=p.token AND o.target_id=p.owner "
                "WHERE p.bot=? AND p.owner=? AND o.target_kind='private' AND o.dedupe_key LIKE 'personal:%' "
                "AND o.status IN ('failed','uncertain') AND p.expires>? AND (p.kind='mail')=? "
                "AND (p.kind!='mail' OR EXISTS (SELECT 1 FROM personal_mail m WHERE m.id=p.source "
                "AND m.bot=p.bot AND m.owner=p.owner AND m.account=?)) "
                "AND NOT EXISTS (SELECT 1 FROM personal_receipts r WHERE r.token=p.token AND r.part='fallback') "
                "ORDER BY o.created_at DESC LIMIT 60",
                (bot, owner, time.time(), int(kind == "mail"), mail_queue.account_for(c, settings)),
            )
        ]

    @app.get(base + "/inbox", dependencies=access)
    def inbox():
        with closing(db.connect()) as c:
            c.execute("BEGIN")
            require(c)
            target = mail_reader.current(c, settings)
            recent = []
            if target:
                recent = [
                    mail_reader.output(r, summary=True)
                    for r in c.execute(
                        "SELECT id,created,expires,kind,args,status,'{}' AS result FROM mail_reads WHERE "
                        "bot=? AND owner=? AND account=? AND expires>? "
                        "AND nonce NOT LIKE 'patrol:%' AND nonce NOT LIKE 'preview:%' "
                        "AND nonce NOT LIKE 'goal:%' ORDER BY created DESC LIMIT 20",
                        (*target, time.time()),
                    )
                ]
            return {
                "enabled": delivery.preference(c, bot, owner, "mail_read"),
                "active": bool(target),
                "recent": recent,
            }

    @app.get(base + "/inbox/{key}", dependencies=access)
    def inbox_item(key: str):
        with closing(db.connect()) as c:
            c.execute("BEGIN")
            require(c)
            entry = mail_reader.read(c, settings, key)
            if not entry:
                raise HTTPException(404, mail_reader.NOTICE)
            return mail_reader.output(entry)

    @app.post(base + "/inbox", dependencies=access)
    async def enqueue(request: Request):
        body = await read_body(request)
        expected = (
            {"kind", "nonce", "query"}
            if body.get("kind") == "search"
            else {"kind", "nonce", "parent", "index"}
        )
        if set(body) != expected:
            raise HTTPException(422, "请填写搜索条件或指定邮件。")
        with closing(db.connect()) as c:
            require(c)
        try:
            return {"id": mail_reader.new(settings, db, **body)}
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.get(base + "/mail", dependencies=access)
    def mail(offset: int = 0):
        if not 0 <= offset <= 1000000:
            raise HTTPException(422)
        with closing(db.connect()) as c:
            require(c)
            items = [
                dict(r)
                for r in c.execute(
                    "SELECT id,subject,sender,stamp,gemini,summary,status FROM personal_mail WHERE bot=? AND owner=? "
                    "AND account=? ORDER BY stamp DESC,id LIMIT 31 OFFSET ?",
                    (bot, owner, mail_queue.account_for(c, settings), offset),
                )
            ]
            drafts = [
                dict(r)
                for r in c.execute(
                    """SELECT d.id,d.title,d.due,d.reminder,d.revision,d.mail,m.sender,m.subject,
                    i.project,i.old_due,substr(m.body,i.begin+1,i.stop-i.begin) AS evidence
                    FROM personal_mail_drafts d JOIN personal_mail m ON d.mail=m.id
                    LEFT JOIN personal_draft_evidence i ON i.draft=d.id """
                    "WHERE m.bot=? AND m.owner=? AND d.status='pending' AND d.due>? ORDER BY d.due LIMIT 100",
                    (bot, owner, time.time()),
                )
                if mail_queue.available(c, settings, r["mail"])
            ]
            return {
                "items": items[:30],
                "more": len(items) > 30,
                "drafts": drafts,
                "mail_analysis": delivery.preference(c, bot, owner, "mail_analysis"),
                "ordinary": delivery.state(c, "features", "gmail", settings.gmail_enabled),
                "gemini": delivery.state(c, "gemini_mail", owner, {}).get("enabled", False),
                "attention": attention(c, "mail"),
            }

    def source(c, mid):
        require(c)
        result = c.execute(
            "SELECT id,subject,sender,stamp,body,images,notes FROM personal_mail "
            "WHERE bot=? AND owner=? AND id=? AND account=?",
            (bot, owner, mid, mail_queue.account_for(c, settings)),
        ).fetchone()
        if not result:
            raise HTTPException(404, "找不到此邮件。")
        return result

    @app.get(base + "/mail/{mid}", dependencies=access)
    def preview(mid: str):
        with closing(db.connect()) as c:
            row = dict(source(c, mid))
            row["images"] = len(json.loads(row["images"]))
            row["notes"] = json.loads(row["notes"])
            return row

    @app.get(base + "/mail/{mid}/image/{index}", dependencies=access)
    def image(mid: str, index: int):
        with closing(db.connect()) as c:
            ids = json.loads(source(c, mid)["images"])
            if index < 0 or index >= len(ids):
                raise HTTPException(404)
            row = c.execute(
                "SELECT image FROM gemini_mail_assets WHERE owner=? AND id=?", (owner, ids[index])
            ).fetchone()
            if not row:
                raise HTTPException(404)
            mime = (
                "image/png"
                if row[0].startswith(b"\x89PNG")
                else "image/gif"
                if row[0].startswith(b"GIF")
                else "image/jpeg"
            )
            return Response(row[0], media_type=mime, headers={"Cache-Control": "no-store"})

    @app.post(base + "/mail/drafts/{key}", dependencies=access)
    async def review(key: str, request: Request):
        payload = await read_body(request)
        if set(payload) != {"action"}:
            raise HTTPException(422)
        with closing(db.connect()) as c:
            require(c)
        try:
            return mail_queue.review(settings, db, key, payload["action"])
        except (PermissionError, ValueError) as exc:
            raise HTTPException(409, str(exc)) from None

    @app.get(base + "/briefing", dependencies=access)
    def briefing():
        with closing(db.connect()) as c:
            require(c)
            issue = delivery.state(c, "aidaily", scope, {})
            last = delivery.state(c, "morning", scope, {})
            row = c.execute(
                "SELECT * FROM personal_packages WHERE bot=? AND owner=? AND token=? AND kind='briefing'",
                (bot, owner, last.get("token", "")),
            ).fetchone()
            item = None
            if row:
                p = dict(row)
                if render(settings, c, p):
                    item = {k: p[k] for k in ("title", "brief", "detail", "created")}
                    item["receipts"] = [
                        r[0]
                        for r in c.execute("SELECT part FROM personal_receipts WHERE token=?", (p["token"],))
                    ]
            cfg = delivery.route(c, settings)
            live = proactive.active(c, settings, cfg, time.time())
            evening = c.execute(
                "SELECT * FROM personal_packages WHERE bot=? AND owner=? AND kind='evening' "
                "ORDER BY created DESC LIMIT 1",
                (bot, owner),
            ).fetchone()
            last_evening = None
            if evening:
                snapshot = dict(evening)
                if proactive.render(c, settings, snapshot, time.time()):
                    last_evening = dict(
                        title=snapshot["title"], text=snapshot["brief"], created=snapshot["created"]
                    )
            return {
                "notices": proactive.preferences(c, cfg),
                "events": [
                    {k: r[k] for k in ("id", "text", "level", "at", "category")}
                    for r in live.values()
                    if not r.get("muted")
                ][:100],
                "evening": last_evening,
                "briefing": delivery.preference(c, bot, owner, "briefing"),
                "news_enabled": delivery.state(c, "features", "aidaily", settings.aidaily_enabled),
                "latest": item,
                "news": issue.get("forward", {}).get("nodes", []),
                "attention": attention(c, "briefing"),
            }

    @app.post(base + "/digest/events/{mark}/dismiss", dependencies=access)
    def dismiss(mark: str):
        with db.transaction() as c:
            require(c)
            cfg = delivery.route(c, settings)
            items = proactive.active(c, settings, cfg, time.time(), record=True)
            if mark not in items:
                raise HTTPException(409, "动态已变化，请刷新列表。")
            c.execute(
                "UPDATE personal_events SET muted=1 WHERE bot=? AND owner=? AND mark=?", (bot, owner, mark)
            )
        return {"ok": True}

    @app.post(base + "/digest/settings", dependencies=access)
    async def change(request: Request):
        payload = await read_body(request)
        if (
            len(payload) != 1
            or not set(payload) <= {"briefing", "mail_analysis", "mail_read", *proactive.DEFAULTS}
            or not all(
                (type(v) is int and 0 <= v <= 20) if k == "daily_limit" else type(v) is bool
                for k, v in payload.items()
            )
        ):
            raise HTTPException(422)
        with db.transaction() as c:
            require(c)
            values = delivery.state(c, "personal_delivery", scope, {})
            values.update(payload)
            delivery.put(c, "personal_delivery", scope, values)
            if payload.get("mail_read") is False:
                c.execute("DELETE FROM mail_reads WHERE bot=? AND owner=?", (bot, owner))
        return {"ok": True}

    @app.post(base + "/digest/delivery/{identifier}", dependencies=access)
    async def retry(identifier: int, request: Request):
        payload = await read_body(request)
        if (
            set(payload) not in ({"action", "confirmed"}, {"action", "confirmed", "status", "attempts"})
            or request.scope.get("kurisu.console") and not {"status", "attempts"} <= payload.keys()
            or "attempts" in payload and type(payload["attempts"]) is not int
            or payload["action"] not in ("received", "retry")
            or payload["confirmed"] is not True
        ):
            raise HTTPException(422, "请先在 QQ 中核对送达结果。")
        with db.transaction() as c:
            require(c)
            row = c.execute(
                "SELECT * FROM outbox WHERE id=? AND status IN ('failed','uncertain')", (identifier,)
            ).fetchone()
            if (
                not row
                or ("status" in payload and (row["status"], row["attempts"]) != (payload["status"], payload["attempts"]))
                or not delivery.lookup(c, settings, row)
                or c.execute(
                    "SELECT 1 FROM outbox WHERE body=? AND dedupe_key LIKE 'personal:%:fallback' "
                    "AND status IN ('pending','sending','sent','uncertain') AND id<>?",
                    (row["body"], identifier),
                ).fetchone()
            ):
                raise HTTPException(409, "该项不再允许补发，请刷新。")
            if payload["action"] == "retry":
                c.execute(
                    "UPDATE outbox SET status='pending',attempts=0,next_attempt=0,last_error=NULL WHERE id=?",
                    (identifier,),
                )
            else:
                c.execute("UPDATE outbox SET status='sent',last_error=NULL WHERE id=?", (identifier,))
                delivery.acknowledged(db, c, row, "owner-confirmed")
            return {"ok": True}
