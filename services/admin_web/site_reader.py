"""Browser-control socket is only available to the authenticated admin host."""

from contextlib import closing
from hashlib import sha256
from pathlib import Path
import secrets

from fastapi import Depends, HTTPException, Request
from packages.core import site_reader as site
from packages.core.personal_delivery import put, route, state
from packages.core.private_hybrid import configured, private_scope
from .profiles import read_body

SOCKET = Path.home() / ".config/kurisu-site-reader/control/admin.sock"


def install(app, settings, db, authenticated):
    if not configured(settings):
        return
    base = "/api/workspace/agent/sites"
    scope = private_scope(settings)

    def require(c, admin=False):
        if private_scope(settings) != scope or not route(c, settings):
            raise HTTPException(403, "主人授权已变化。")
        if not admin and not state(c, "features", "personal_agent", True):
            raise HTTPException(403, "请先开启个人助手。")

    @app.get(base, dependencies=[Depends(authenticated)])
    async def overview():
        with closing(db.connect()) as c:
            require(c, True)
        return {"accounts": site.accounts(settings, db), "available": SOCKET.is_socket()}

    session_auth = Depends(authenticated)

    @app.post(base)
    async def action(request: Request, session=session_auth):
        # Manual parsing prevents the framework returning sensitive input on validation errors.
        data = await read_body(request, 4096)
        if not isinstance(data, dict) or not isinstance(data.get("action"), str):
            raise HTTPException(422, "输入无效。")
        act = data.pop("action")
        fields = {
            "start": {"target", "approved"},
            "click": {"x", "y"},
            "key": {"key"},
            "type": {"text"},
            "wheel": {"delta"},
            "close": set(),
            "screen": set(),
            "save": {"target", "approved"},
            "revoke": {"account"},
            "check": {"account"},
        }
        if act not in fields or set(data) != fields[act]:
            raise HTTPException(422, "请选择页面提供的操作。")
        if act in ("start", "save") and (
            data["approved"] is not True
            or not isinstance(data["target"], str)
            or data["target"] not in site.TARGETS
        ):
            raise HTTPException(422, "请明确授权要读取的栏目。")
        key = sha256(session.csrf_token.encode()).hexdigest()
        guard = db.transaction if act in ("save", "revoke", "check") else lambda: closing(db.connect())
        with guard() as c:
            require(c, act in ("revoke", "close"))
            rows = state(c, site.NS, scope, {})
            if act in ("revoke", "check"):
                aid = data["account"]
                if not isinstance(aid, str) or aid not in rows:
                    raise HTTPException(404, "授权不存在。")
                if act == "revoke":
                    # Deny immediately, even when the reader process is down.
                    rows[aid]["status"] = "revoked"
                    put(c, site.NS, scope, rows)
                elif rows[aid]["status"] != "active":
                    raise HTTPException(409, "请重新授权。")
            if act == "save":
                if len(rows) >= 20:
                    raise HTTPException(409, "请先删除不用的授权。")
                aid = data["account"] = secrets.token_hex(16)
                # If the process stops between browser persistence and DB
                # activation, the owner can still revoke the orphan by ID.
                rows[aid] = dict(account=aid, targets=[data["target"]], status="revoked", last_read=0)
                put(c, site.NS, scope, rows)
        try:
            result = await site.rpc(SOCKET, dict(scope=scope, session=key, action=act, **data))
        except site.SiteExpired:
            if act == "check":
                with db.transaction() as c:
                    rows = state(c, site.NS, scope, {})
                    if aid in rows and rows[aid]["status"] == "active":
                        rows[aid]["status"] = "expired"
                        put(c, site.NS, scope, rows)
            raise HTTPException(409, "登录已过期，请重新登录。") from None
        except site.SiteUnavailable as exc:
            if act == "save":
                try:
                    await site.rpc(SOCKET, dict(scope=scope, session=key, action="revoke", account=aid))
                except site.SiteUnavailable:
                    pass
                else:
                    with db.transaction() as c:
                        rows = state(c, site.NS, scope, {})
                        rows.pop(aid, None)
                        put(c, site.NS, scope, rows)
            raise HTTPException(409, str(exc)) from None
        # Check that the session still exists after a potentially slow read.
        authenticated(request)
        with guard() as c:
            require(c, act in ("revoke", "close"))
            rows = state(c, site.NS, scope, {})
            if act == "save":
                aid = data["account"]
                if aid not in rows:
                    raise HTTPException(409, "该授权已被移除。")
                rows[aid] = dict(account=aid, targets=[data["target"]], status="active", last_read=0)
            elif act == "revoke":
                rows.pop(aid, None)
            elif act == "check":
                if aid not in rows or rows[aid]["status"] != "active":
                    raise HTTPException(409, "授权已变化。")
                rows[aid]["last_read"] = result["at"]
            if act in ("save", "revoke", "check"):
                put(c, site.NS, scope, rows)
        return {k: result[k] for k in ("frame", "origin", "count", "at", "rows") if k in result}
