"""Owner- and session-bound HUB QR authentication. No page controls or arbitrary navigation."""

import asyncio
from contextlib import closing, suppress
from hashlib import sha256
from pathlib import Path
import re
import secrets
import time

from fastapi import Depends, HTTPException, Request
from packages.core import hub_archive as archive
from packages.core import site_reader as site
from packages.core.personal_delivery import put, route, state
from packages.core.private_hybrid import configured, private_scope
from .console import require_module
from .profiles import read_body

SOCKET = Path.home() / ".config/kurisu-site-reader/control/admin.sock"
FIELDS = {
    "start": {"targets", "approved"},
    "refresh": {"targets", "approved", "flow"},
    "poll": {"flow"},
    "verify": {"flow", "target", "prior"},
    "close": {"flow"},
    "revoke": {"account"},
    "check": {"account"},
    "archive": {"account", "day"},
}


def _key(value):
    return isinstance(value, str) and site.KEY.fullmatch(value)


def _phase(result, flow):
    phase = result.get("phase")
    if phase not in ("waiting", "confirm", "verified", "expired", "challenge"):
        raise HTTPException(409, "扫码状态无效，请重新开始。")
    response = {"phase": phase, "flow": flow}
    if phase == "waiting":
        qr = result.get("qr", "")
        if not isinstance(qr, str) or not re.fullmatch(r"iVBORw0KGgo[A-Za-z0-9+/]{1,180000}={0,2}", qr):
            raise HTTPException(409, "二维码无法读取，请刷新。")
        response["qr"] = qr
    return response


def _credential(record):
    return record.get("credential", record["account"])


def _archive_target(record):
    targets = record.get("targets", [])
    if record.get("status") in ("active", "expired") and len(targets) == 1 and targets[0] in archive.TARGETS:
        return targets[0]
    return None


def _archive_line(row):
    if isinstance(row, str):
        return row
    # Only return display fields, never source URLs or internal course identifiers.
    return " · ".join(dict.fromkeys(v for v in (row.get("date"), row["title"], row["text"]) if v))


def install(app, settings, db, authenticated):
    if not configured(settings):
        return
    base = "/api/workspace/agent/sites"
    scope = private_scope(settings)
    # Never persist a login window or its authority across a web-server restart.
    instance = secrets.token_hex(16)
    active = {}
    closing_tasks = set()

    async def close_hub(key, flow):
        with suppress(site.SiteUnavailable):
            await site.rpc(SOCKET, dict(scope=scope, session=key, flow=flow, action="close"))

    def drop(session):
        # Login, logout and device revocation may run in different worker
        # threads. Close only the QR belonging to that exact web session.
        key = sha256(session.csrf_token.encode()).hexdigest()
        current = active.pop(key, None)
        if not current:
            return
        flow, loop = current

        def enqueue():
            task = loop.create_task(close_hub(key, flow))
            closing_tasks.add(task)
            task.add_done_callback(closing_tasks.discard)

        with suppress(RuntimeError):
            loop.call_soon_threadsafe(enqueue)

    app.state.hub_drop = drop

    def require(c, admin=False):
        if private_scope(settings) != scope or not route(c, settings):
            raise HTTPException(403, "主人授权已变化。")
        if not admin and not state(c, "features", "personal_agent", True):
            raise HTTPException(403, "请先开启个人助手。")

    @app.get(base, dependencies=[Depends(authenticated)])
    async def overview():
        with closing(db.connect()) as c:
            require(c, True)
            accounts = site.accounts(settings, db)
            for row in accounts:
                if target := _archive_target(row):
                    row["archive"] = archive.listing(c, settings, row["account"], target)
        return {"accounts": accounts, "available": SOCKET.is_socket()}

    async def discard(credential, key):
        """Make a failed cleanup recoverable even when the socket is temporarily unavailable."""
        try:
            await site.rpc(SOCKET, dict(scope=scope, session=key, action="revoke", account=credential))
        except site.SiteUnavailable:
            return False
        return True

    async def remove_orphan(credential, key):
        removed = await discard(credential, key)
        with db.transaction() as c:
            rows = state(c, site.NS, scope, {})
            if credential in rows and rows[credential]["status"] in ("pending", "revoked"):
                if removed:
                    rows.pop(credential)
                else:
                    rows[credential]["status"] = "revoked"
                put(c, site.NS, scope, rows)
        return removed

    async def verify(request, key, data):
        target = data["target"]
        prior = data["prior"]
        if (
            not isinstance(target, str)
            or target not in site.TARGETS
            or (prior is not None and not _key(prior))
        ):
            raise HTTPException(422, "请选择有效的教务栏目。")
        # A stable public grant points to a replaceable, encrypted credential. Old
        # credentials remain readable only until the new one has passed verification.
        fresh = secrets.token_hex(16)
        with db.transaction() as c:
            require(c)
            rows = state(c, site.NS, scope, {})
            if prior and (prior not in rows or rows[prior]["status"] not in ("expired", "active")):
                raise HTTPException(409, "原授权已变化，请刷新。")
            earlier = {
                _credential(row): aid
                for aid, row in rows.items()
                if row["status"] in ("active", "expired") and row["targets"] == [target]
            }
            chosen = None
            if prior:
                selected = rows[prior]
                chosen = next(
                    (
                        aid
                        for aid in earlier.values()
                        if aid == prior
                        or (selected.get("batch") and selected["batch"] == rows[aid].get("batch"))
                    ),
                    None,
                )
                if chosen:
                    earlier = {v: k for v, k in earlier.items() if k == chosen}
            if len(rows) >= 20 and not earlier:
                raise HTTPException(409, "请先删除不用的授权。")
            rows[fresh] = dict(
                account=fresh, targets=[target], status="pending", last_read=0, created=time.time()
            )
            put(c, site.NS, scope, rows)
        old = None
        try:
            result = await site.rpc(
                SOCKET,
                dict(
                    scope=scope,
                    session=key,
                    action="verify",
                    account=fresh,
                    candidates=list(earlier),
                    flow=data["flow"],
                    target=target,
                    **({"archive": True} if target in archive.TARGETS else {}),
                ),
            )
            authenticated(request)
            count = result.get("count")
            old = result.get("renew")
            if type(count) is not int or not 0 < count <= 500 or (old and old not in earlier):
                raise HTTPException(409, "教务栏目验证不完整。")
            with db.transaction() as c:
                require(c)
                rows = state(c, site.NS, scope, {})
                if rows.get(fresh, {}).get("status") != "pending":
                    raise HTTPException(409, "授权已取消。")
                for ref, aid in earlier.items():
                    row = rows.get(aid)
                    if (
                        not row
                        or row["status"] not in ("active", "expired")
                        or row["targets"] != [target]
                        or _credential(row) != ref
                    ):
                        raise HTTPException(409, "原授权已变化，本次结果已丢弃。")
                if len(rows) > 20 and not old:
                    raise HTTPException(409, "请先删除不用的授权。")
                now = time.time()
                aid = earlier[old] if old else fresh
                if not old and chosen:
                    # The user explicitly selected a previous grant but the isolated
                    # service could not establish continuity. Never inherit its jobs.
                    rows[chosen]["status"] = "expired"
                if old:
                    rows.pop(fresh)
                rows[aid] = dict(
                    account=aid,
                    targets=[target],
                    status="active",
                    last_read=now,
                    batch=(rows[aid].get("batch") if old else None)
                    or sha256(data["flow"].encode()).hexdigest(),
                    credential=fresh,
                )
                put(c, site.NS, scope, rows)
                saved = None
                if target in archive.TARGETS:
                    saved = archive.save(c, settings, aid, target, result.get("archive_rows"), now)
                resumed = site.restore(c, settings, db, aid, now) if old else 0
        except BaseException:
            await remove_orphan(fresh, key)
            raise
        if old and not await discard(old, key):
            # The old vault id can be the still-active logical account id. Use
            # a different handle for cleanup so that revocation cannot hit its replacement.
            with db.transaction() as c:
                rows = state(c, site.NS, scope, {})
                cleanup = secrets.token_hex(16)
                rows[cleanup] = dict(
                    account=cleanup, credential=old, status="revoked", targets=[target], last_read=0
                )
                put(c, site.NS, scope, rows)
        response = dict(count=count, renewed=bool(old), resumed=resumed, needs_review=bool(earlier and not old))
        if saved is not None:
            response["archived"] = saved
        return response

    session_auth = Depends(authenticated)

    @app.post(base)
    async def action(request: Request, session=session_auth):
        data = await read_body(request, 4096)
        # A logout can race request-body transfer, including a slow client.
        session = authenticated(request)
        if not isinstance(data, dict) or not isinstance(data.get("action"), str):
            raise HTTPException(422, "输入无效。")
        act = data.pop("action")
        if act != "archive":
            require_module(request, "accounts")
        if (
            act not in FIELDS
            or set(data) != FIELDS[act]
            or ("flow" in data and not _key(data["flow"]))
            or ("account" in data and not _key(data["account"]))
        ):
            raise HTTPException(422, "请选择页面提供的操作。")
        if act in ("start", "refresh") and (
            data["approved"] is not True or data["targets"] not in (list(site.TARGETS), ["exam"])
        ):
            raise HTTPException(422, "请确认本次扫码的只读栏目。")
        key = sha256(session.csrf_token.encode()).hexdigest()
        aid = data.get("account")
        with closing(db.connect()) as c:
            require(c, act in ("close", "revoke"))
            if act == "archive":
                target = _archive_target(state(c, site.NS, scope, {}).get(aid, {}))
                if not target:
                    raise HTTPException(404, "没有可查看的留档。")
                day = data["day"]
                if not isinstance(day, str) or (
                    day and (target != "timetable" or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day))
                ):
                    raise HTTPException(422, "请选择已留档的课表日期。")
                saved = archive.load(c, settings, aid, target, day)
                if not saved:
                    raise HTTPException(404, "没有可查看的留档。")
                return dict(day=saved["day"], at=saved["at"], rows=[_archive_line(r) for r in saved["rows"]])
        try:
            if act == "verify":
                return await verify(request, key, data)
            if act in ("check", "revoke"):
                with db.transaction() as c:
                    require(c, act == "revoke")
                    rows = state(c, site.NS, scope, {})
                    if aid not in rows:
                        raise HTTPException(404, "授权不存在。")
                    credential = _credential(rows[aid])
                    data["account"] = credential
                    if act == "revoke":
                        rows[aid]["status"] = "revoked"
                        put(c, site.NS, scope, rows)
                        archive.remove(c, settings, aid)
                    elif rows[aid]["status"] != "active":
                        raise HTTPException(409, "请重新授权。")
                    else:
                        target = _archive_target(rows[aid])
                        if target:
                            data["archive"] = True
            if act == "start":
                data["flow"] = secrets.token_hex(16)
            elif act == "refresh":
                data["next_flow"] = secrets.token_hex(16)
            if act in ("start", "refresh"):
                data["instance"] = instance
            result = await site.rpc(SOCKET, dict(scope=scope, session=key, action=act, **data))
        except site.SiteExpired:
            if act == "check":
                with db.transaction() as c:
                    rows = state(c, site.NS, scope, {})
                    if (
                        aid in rows
                        and rows[aid]["status"] == "active"
                        and _credential(rows[aid]) == credential
                    ):
                        rows[aid]["status"] = "expired"
                        put(c, site.NS, scope, rows)
            raise HTTPException(409, "登录已过期，请重新扫码。") from None
        except site.SiteUnavailable as exc:
            raise HTTPException(409, str(exc)) from None
        if act in ("start", "refresh", "poll"):
            flow = data.get("next_flow", data["flow"])
            if act in ("start", "refresh"):
                active[key] = (flow, asyncio.get_running_loop())
            try:
                authenticated(request)
                with closing(db.connect()) as c:
                    require(c)
                return _phase(result, flow)
            except HTTPException:
                if active.get(key, (None,))[0] == flow:
                    active.pop(key, None)
                await close_hub(key, flow)
                raise
        authenticated(request)
        if act == "close":
            if active.get(key, (None,))[0] == data["flow"]:
                active.pop(key, None)
            return {"closed": True}
        with db.transaction() as c:
            require(c, act == "revoke")
            rows = state(c, site.NS, scope, {})
            if aid not in rows or _credential(rows[aid]) != credential:
                raise HTTPException(409, "授权已变化。")
            if act == "revoke":
                rows.pop(aid)
            else:
                if rows[aid]["status"] != "active" or _archive_target(rows[aid]) != target:
                    raise HTTPException(409, "授权已变化。")
                rows[aid]["last_read"] = result["at"]
            put(c, site.NS, scope, rows)
            response = {k: result[k] for k in ("count", "at", "rows") if k in result}
            if act == "check" and target:
                response["archived"] = archive.save(
                    c, settings, aid, target, result.get("archive_rows"), result["at"]
                )
        return response
