"""Session-bound login requests. API clients cannot supply credentials, commands or destinations."""

import asyncio
from contextlib import closing

from fastapi import Depends, HTTPException, Request

from packages.core.account_links import FILES, Grants, Invalid, digest
from packages.core.personal_delivery import route
from packages.core.private_hybrid import configured
from scripts.account_link import local_action
from services.admin_web.profiles import read_body


def install(app, root, settings, db, authenticated, clock):
    store = Grants(root, clock)
    if not configured(settings):
        return store
    # Only the admin process owns browser sessions. Invalidate unfinished
    # requests at its restart, never on the SSH helper's connection.
    if store.path.exists():
        with store.transaction() as c:
            c.execute("""UPDATE requests SET status=CASE WHEN status='checking' THEN 'uncertain'
                       ELSE 'cancelled' END WHERE status IN ('waiting','opening','browser','checking')""")
    base = "/api/workspace/connections"
    scope = (settings.bot_qq, settings.owner_qq)

    def owner(session):
        with closing(db.connect()) as c:
            if (settings.bot_qq, settings.owner_qq) != scope or not route(c, settings):
                raise HTTPException(403, "机器人或主人已变更，请检查当前账号。")
        return digest(session.csrf_token)

    @app.get(base)
    def overview(session=Depends(authenticated)):
        try:
            return dict(services=store.overview(owner(session)))
        except (OSError, Invalid):
            raise HTTPException(503, "账号目录暂不可用。") from None

    @app.post(base)
    async def act(request: Request, session=Depends(authenticated)):
        data = await read_body(request, 4096)
        session = authenticated(request)
        who = owner(session)
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("provider"), str)
            or data["provider"] not in FILES
        ):
            raise HTTPException(422, "请指定支持的服务。")
        p, op = data["provider"], data.get("action")
        try:
            if op == "login" and set(data) == {"provider", "action"}:
                ticket = store.begin(who, p, expires_at=session.expires_at)
                return dict(link=f"kurisu-auth://connect/{p}/{ticket}")
            if (
                op == "cancel"
                and set(data) == {"provider", "action", "stamp"}
                and type(data["stamp"]) in (int, float)
            ):
                store.cancel(p, who, data["stamp"])
                return {"ok": True}
            if (
                op not in ("check", "disconnect")
                or set(data) != {"provider", "action", "revision", "confirmed"}
                or not isinstance(data["revision"], str)
                or data["confirmed"] is not True
            ):
                raise HTTPException(422, "请核对操作和当前连接。")
            key = store.begin(who, p, op, expected=data["revision"], expires_at=session.expires_at)
            try:
                result = await asyncio.to_thread(local_action, store, p, op, data["revision"])
            except Exception:
                result = "failed" if op == "check" else "uncertain"
            store.transition(key, p, ["checking"], result)
            return dict(status=result)
        except Invalid:
            raise HTTPException(409, "连接状态已变化或正在授权，请刷新后重试。") from None
        except OSError:
            raise HTTPException(503, "账号目录暂不可用。") from None

    return store
