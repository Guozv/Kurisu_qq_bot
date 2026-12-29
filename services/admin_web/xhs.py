"""Owner-only Xiaohongshu QR login and preview approval. Never proxy a browsing session."""

import asyncio
from contextlib import closing, suppress
from dataclasses import dataclass
from hashlib import sha256
import re
import secrets

from fastapi import Depends, HTTPException, Request

from packages.core import xhs_reader as reader
from packages.core.xhs_url import candidate
from packages.core.personal_delivery import put, route, state
from packages.core.private_hybrid import configured, private_scope
from .profiles import read_body

BASE = "/api/workspace/connections/xhs"
PROOFS = "xhs_admin_preview"
PENDING = "xhs_admin_cleanup"
KEY = re.compile("[a-f0-9]{32}")
FIELDS = {
    "start": {"nonce", "approved"},
    "refresh": {"flow", "nonce", "approved"},
    "poll": {"flow", "nonce"},
    "close": {"flow"},
    "check": {"nonce"},
    "revoke": {"nonce", "confirmed"},
    "cleanup": {"nonce"},
    "preview": {"nonce", "url", "backend"},
    "accept": {"proof", "confirmed"},
    "group": {"nonce", "group", "enabled"},
}


def _key(value):
    return isinstance(value, str) and KEY.fullmatch(value)


def _digest(value):
    return sha256(value.encode()).hexdigest()


def _validate(data):
    op = data.get("action")
    if (
        not isinstance(op, str)
        or op not in FIELDS
        or data.keys() != FIELDS[op] | {"action"}
        or any(not _key(data[k]) for k in ("flow", "nonce", "proof") if k in data)
        or data.get("approved", True) is not True
        or data.get("confirmed", True) is not True
        or (op == "group" and (type(data["enabled"]) is not bool or not isinstance(data["group"], str)))
    ):
        raise HTTPException(422, "请使用页面提供的操作。")
    if op == "preview":
        url = data["url"]
        if (
            data["backend"] not in ("gpt", "deepseek")
            or not isinstance(url, str)
            or len(url) > 2048
            or (url and (not url.startswith("https://") or not candidate(url)))
        ):
            raise HTTPException(422, "请填写小红书笔记的 HTTPS 链接并选择模型。")
    return op


@dataclass
class Login:
    loop: asyncio.AbstractEventLoop
    flow: str
    revision: int
    deadline: float
    nonce: str = ""


def install(app, settings, db, authenticated, clock):
    if not configured(settings):
        return
    scope = private_scope(settings)
    active = {}
    tickets = {}
    tasks = set()

    def require():
        with closing(db.connect()) as c:
            if private_scope(settings) != scope or not route(c, settings):
                raise HTTPException(403, "主人授权已变化。")
            return sorted(str(g) for g in state(c, "access", "groups", settings.group_ids))

    async def close(flow):
        with suppress(Exception):
            await reader.rpc_admin(dict(op="close", flow=flow))

    def drop(session):
        key = _digest(session.csrf_token)
        tickets.pop(key, None)
        login = active.pop(key, None)
        if login:

            def enqueue():
                task = login.loop.create_task(close(login.flow))
                tasks.add(task)
                task.add_done_callback(tasks.discard)

            with suppress(RuntimeError):
                login.loop.call_soon_threadsafe(enqueue)

    app.state.xhs_drop = drop

    def cleanup_record(handle, add):
        # Only opaque vault IDs, never the stored login, cookie or a QR code.
        with db.transaction() as c:
            pending = set(state(c, PENDING, scope, []))
            (pending.add if add else pending.discard)(handle)
            put(c, PENDING, scope, sorted(pending))

    async def discard(handle):
        cleanup_record(handle, True)
        with suppress(Exception):
            result = await reader.rpc_admin(dict(op="revoke", credential=handle))
            if result.get("ok") is True:
                cleanup_record(handle, False)

    def snapshot(key):
        groups = require()
        info = reader.status(settings, db)
        nonce = secrets.token_hex(16)
        # Each tab may have its own one-use action nonce.
        available = tickets.setdefault(key, {})
        if len(available) >= 16:
            available.pop(next(iter(available)))
        available[nonce] = (info["revision"], clock() + 600)
        result = {k: info[k] for k in ("connected", "expired", "accepted", "revision", "updated")}
        metrics = {}
        for gid in groups:
            item = info["metrics"].get(gid, {})
            metrics[gid] = {
                k: item.get(k, 0) for k in ("attempts", "successes", "elapsed_ms", "comments", "images")
            }
            metrics[gid]["failures"] = {k: item.get("failures", {}).get(k, 0) for k in reader.ERRORS}
        return dict(
            **result,
            nonce=nonce,
            allowed=groups,
            groups=sorted(set(info["groups"]) & set(groups)),
            metrics=metrics,
            pending=bool(db.get_state(PENDING, scope, [])),
        )

    auth = Depends(authenticated)

    @app.get(BASE)
    async def overview(session=auth):
        return snapshot(_digest(session.csrf_token))

    async def qr(request, key, op, data, revision):
        login = active.get(key)
        if op == "start":
            # A browser reload may lose the close request. Replace only this session's flow.
            if login:
                active.pop(key, None)
                await close(login.flow)
                authenticated(request)
                require()
                if key in active or reader.status(settings, db)["revision"] != revision:
                    raise HTTPException(409, "登录状态已变化，请刷新。")
            login = Login(asyncio.get_running_loop(), secrets.token_hex(16), revision, clock() + 600)
            active[key] = login
        elif not login or login.flow != data["flow"]:
            raise HTTPException(409, "扫码窗口已关闭，请重新登录。")
        elif op == "close":
            active.pop(key)
            await close(login.flow)
            return {"closed": True}
        elif login.nonce != data["nonce"]:
            raise HTTPException(409, "二维码已更新，请勿重复操作。")
        login.nonce = ""
        payload = dict(op=op, flow=login.flow)
        if op != "poll":
            payload["approved"] = True
        fresh = None
        try:
            if login.deadline <= clock() or revision != login.revision:
                raise HTTPException(409, "扫码会话失效，请重新登录。")
            result = await reader.rpc_admin(payload)
            phase = result.get("phase")
            if phase == "verified" and _key(result.get("credential")):
                fresh = result["credential"]
            authenticated(request)
            require()
            if active.get(key) is not login or clock() >= login.deadline:
                raise HTTPException(409, "扫码已取消或超时。")
            if fresh and op == "poll":
                old = reader.credential(settings, db)
                reader.bind(settings, db, fresh, revision)
                active.pop(key)
                saved, fresh = fresh, None
                await close(login.flow)
                if old and saved != old:
                    await discard(old)
                authenticated(request)
                require()
                return {"phase": "verified"}
            if phase not in ("waiting", "confirm", "expired", "challenge"):
                raise HTTPException(409, "登录状态无效。")
            login.nonce = secrets.token_hex(16)
            response = dict(phase=phase, flow=login.flow, nonce=login.nonce)
            if phase == "waiting":
                code = result.get("qr")
                if not isinstance(code, str) or not re.fullmatch(
                    r"iVBORw0KGgo[A-Za-z0-9+/]{1,180000}={0,2}", code
                ):
                    raise HTTPException(409, "二维码无法读取，请重试。")
                response["qr"] = code
            return response
        except BaseException:
            if active.get(key) is login:
                active.pop(key)
            if fresh and fresh != reader.credential(settings, db):
                await discard(fresh)
            await close(login.flow)
            raise

    def proof(key, revision, groups, token=None):
        # A verified preview is useful only to its originating session, for this exact
        # grant and ACL snapshot. Retain no URL, note data, model answer or raw ticket.
        with db.transaction() as c:
            proofs = {k: v for k, v in state(c, PROOFS, scope, {}).items() if v["until"] > clock()}
            prior = proofs.pop(key, None)
            if token is None:
                token = secrets.token_hex(16)
                proofs[key] = dict(hash=_digest(token), revision=revision, groups=groups, until=clock() + 600)
            elif (
                not prior
                or prior["hash"] != _digest(token)
                or prior["revision"] != revision
                or prior["groups"] != groups
            ):
                raise HTTPException(409, "验证记录已过期或授权群有变化，请重新验证。")
            put(c, PROOFS, scope, proofs)
            return token

    async def preview(request, data, revision):
        # Cancellation runs post_preview.request's finally block to withdraw
        # its one-use ticket before the bot proceeds to another external call.
        async def check():
            if await request.is_disconnected():
                raise HTTPException(409, "管理页连接已断开，预览已取消。")
            authenticated(request)

        await check()
        task = asyncio.create_task(reader.preview(settings, db, data["url"], revision, data["backend"]))
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=0.25)
                await check()
            return task.result()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def execute(request, key, data):
        op = _validate(data)
        groups = require()
        info = reader.status(settings, db)
        revision = info["revision"]
        if op in ("poll", "refresh", "close"):
            return await qr(request, key, op, data, revision)
        if op != "accept":
            ticket = tickets.get(key, {}).pop(data["nonce"], None)
            if not ticket or ticket[0] != revision or ticket[1] <= clock():
                raise HTTPException(409, "操作已失效，请刷新后重试。")
        if op == "start":
            return await qr(request, key, op, data, revision)
        if op == "cleanup":
            for handle in db.get_state(PENDING, scope, []):
                authenticated(request)
                require()
                if _key(handle) and handle != reader.credential(settings, db):
                    await discard(handle)
        elif op == "revoke":
            handle = reader.credential(settings, db)
            reader.revoke(settings, db, revision)
            if handle:
                await discard(handle)
        elif not info["connected"] or info["expired"]:
            raise HTTPException(409, "请先扫码登录。")
        elif op == "check":
            try:
                result = await reader.rpc_admin(dict(op="check", credential=reader.credential(settings, db)))
            except reader.Expired:
                reader.expire(settings, db, revision)
                raise HTTPException(409, "登录已过期，请重新扫码。") from None
            if result.get("ok") is not True or reader.status(settings, db)["revision"] != revision:
                raise HTTPException(409, "检查失败，请刷新连接状态。")
        elif op == "preview":
            result = await preview(request, data, revision)
            authenticated(request)
            groups = require()
            if reader.status(settings, db)["revision"] != revision:
                raise HTTPException(409, "授权已变化，请检查登录。")
            public = {
                k: result[k]
                for k in (
                    "ok",
                    "status",
                    "title",
                    "chars",
                    "comments",
                    "images",
                    "truncated",
                    "answer",
                    "verified",
                )
                if k in result
            }
            if (
                not info["accepted"]
                and result.get("ok") is True
                and result.get("verified") is True
                and isinstance(result.get("answer"), str)
                and result["answer"].strip()
            ):
                public.update(proof=proof(key, revision, groups), allowed=groups)
            return public
        elif op == "accept":
            if info["accepted"]:
                raise HTTPException(409, "已完成确认，请在群设置中调整。")
            proof(key, revision, groups, data["proof"])
            reader.accept(settings, db, revision, None, expected_groups=groups)
        elif op == "group":
            gid = data["group"]
            if gid not in groups or not info["accepted"]:
                raise HTTPException(403, "请先完成验证并确认群授权。")
            enabled = set(info["groups"]) & set(groups)
            (enabled.add if data["enabled"] else enabled.discard)(gid)
            reader.accept(settings, db, revision, sorted(enabled))
        authenticated(request)
        require()
        return {"ok": True}

    @app.post(BASE)
    async def action(request: Request, session=auth):
        data = await read_body(request, 4096)
        session = authenticated(request)
        try:
            return await execute(request, _digest(session.csrf_token), data)
        except HTTPException:
            raise
        except ValueError as exc:
            detail = str(exc) if str(exc) in reader.ERRORS.values() else "操作未完成，请刷新并核对授权状态。"
            raise HTTPException(409, detail) from None
        except Exception:
            raise HTTPException(503, "小红书读取服务暂不可用。") from None
