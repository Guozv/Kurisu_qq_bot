"""Independent personal sports accounts and strictly separate admin grants."""
import asyncio
import hmac
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from fastapi import Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from packages.core.hustrun import HustStore, HustError
from packages.core.hustrun_web import SportsWebAuth, WebAuthError, SESSION_SECONDS, qq_number
from .auth import LoginBudget

COOKIE = "kurisu_sports"


def install(app, root, config, settings, db, *, admin_auth=None):
    store = HustStore(settings, db)
    web = SportsWebAuth(store)
    budget = LoginBudget(maximum=30)
    static = Path(__file__).with_name("sports_static")

    async def body(request, allowed):
        data = bytearray()
        try:
            async with asyncio.timeout(5):
                async for chunk in request.stream():
                    data.extend(chunk)
                    if len(data) > 4096:
                        raise HTTPException(413, "内容过长。")
            value = json.loads(data)
            if not isinstance(value, dict) or set(value) - set(allowed):
                raise ValueError()
            return value
        except (ValueError, TypeError):
            raise WebAuthError("invalid_input", "请求格式或参数不正确。") from None
        except TimeoutError:
            raise HTTPException(408, "读取请求超时。") from None

    def auth(request, *, write=False, enabled=False):
        try:
            entry = store.session(request.cookies.get(COOKIE, ""))
        except HustError:
            raise WebAuthError("web_session_expired", "网页会话已失效，请使用QQ号和网页密码重新登录。", 401) from None
        csrf = request.headers.get("x-csrf-token", "")
        if write and (not csrf.isascii() or not hmac.compare_digest(csrf, json.loads(entry["payload"])["csrf"])):
            raise WebAuthError("csrf", "页面验证已失效，请刷新页面。", 403)
        if enabled and not store.enabled():
            if store.maintenance():
                raise WebAuthError("maintenance", "校园跑正在更新，请稍后操作。", 503)
            raise WebAuthError("feature_disabled", "校园跑功能暂时关闭，请联系管理员。", 403)
        return entry

    def session_response(token, age=SESSION_SECONDS):
        response = JSONResponse({"ok": True})
        response.set_cookie(COOKIE, token, secure=True, httponly=True, samesite="strict", max_age=age, path="/sports/")
        return response

    def clear_response():
        response = JSONResponse({"ok": True, "relogin": True})
        response.delete_cookie(COOKIE, path="/sports/", secure=True, httponly=True, samesite="strict")
        return response

    def login_budget():
        if not budget.take():
            raise WebAuthError("login_rate", "尝试过于频繁，请稍后再试。", 429)

    @app.exception_handler(WebAuthError)
    async def web_error(request, exc):
        return JSONResponse({"code": exc.code, "detail": str(exc)}, exc.status)

    @app.exception_handler(HustError)
    async def error(request, exc):
        return JSONResponse({"code": "sports_operation_failed", "detail": str(exc)}, 400)

    @app.get("/sports/")
    async def index():
        return FileResponse(static / "index.html")

    @app.post("/sports/api/exchange")
    async def exchange(request: Request):
        login_budget()
        data = await body(request, {"token"})
        return session_response(store.exchange(data.get("token", "")), 1800)

    @app.post("/sports/api/auth/login")
    async def password_login(request: Request):
        login_budget()
        data = await body(request, {"qq", "password"})
        token = await asyncio.to_thread(web.login, data.get("qq"), data.get("password"))
        return session_response(token)

    @app.post("/sports/api/auth/setup/info")
    async def setup_info(request: Request):
        login_budget()
        data = await body(request, {"token"})
        return web.setup_info(data.get("token", ""))

    @app.post("/sports/api/auth/setup")
    async def setup_password(request: Request):
        login_budget()
        data = await body(request, {"token", "password"})
        token = await asyncio.to_thread(web.setup_password, data.get("token", ""), data.get("password"))
        return session_response(token)

    @app.post("/sports/api/auth/password")
    async def change_password(request: Request):
        auth(request, write=True)
        data = await body(request, {"old_password", "password"})
        await asyncio.to_thread(web.change_password, request.cookies.get(COOKIE, ""), data.get("old_password"), data.get("password"))
        return clear_response()

    @app.post("/sports/api/auth/logout")
    async def logout(request: Request):
        if request.cookies.get(COOKIE):
            try:
                auth(request, write=True)
            except WebAuthError as exc:
                if exc.code != "web_session_expired":
                    raise
            web.logout(request.cookies.get(COOKIE))
        return clear_response()

    @app.get("/sports/api/me")
    async def me(request: Request):
        entry = auth(request)
        user = store.user(entry["qq"])
        page = store.jobs_page(entry["qq"])
        day = datetime.fromtimestamp(store.clock(), ZoneInfo("Asia/Shanghai")).date().isoformat()
        with db.transaction() as c:
            credential = web.credential(entry["qq"], c)
            occupied = c.execute("SELECT id,state FROM hust_jobs WHERE bot=? AND account=? AND day=? AND state IN ('queued','running','accepted','invalid','uncertain','sensor_failed') LIMIT 1", (store.bot, user["account"], day)).fetchone()
        health = db.get_state("health", "hustrun", {})
        return {"qq": entry["qq"], "csrf": json.loads(entry["payload"])["csrf"], "session_expires": entry["expires"],
                "enabled": store.enabled(), "maintenance": store.maintenance(), "has_password": bool(credential and credential["password_hash"] and credential["revision"] == user["revision"]),
                "profile": {k: user[k] for k in ("name", "route", "distance", "masked", "configured", "token_exp", "auto", "clock")},
                "jobs": page["jobs"], "jobs_pages": page["pages"], "jobs_total": page["total"], "schedule": store.schedule_info(entry["qq"], allow_disabled=True),
                "today": {"day": day, "occupied": bool(occupied), "job": dict(occupied) if occupied else None},
                "backend": {"status": health.get("status", "unknown"), "fresh": store.clock() - health.get("at", 0) < 60}}

    async def route_response(qq, job_id=None, *, image=False):
        from packages.core.hustrun_routes import route_view, render_route
        view = await asyncio.to_thread(route_view, store, qq, job_id)
        if image:
            png = await asyncio.to_thread(render_route, view)
            await asyncio.to_thread(route_view, store, qq, job_id)
            return Response(png, media_type="image/png", headers={"Cache-Control":"private, no-store"})
        return JSONResponse(view.metadata(), headers={"Cache-Control":"private, no-store"})

    @app.get("/sports/api/route")
    async def current_route(request: Request):
        entry = auth(request)
        result = await route_response(entry["qq"])
        auth(request)
        return result

    @app.get("/sports/api/route/image")
    async def current_route_image(request: Request):
        entry = auth(request)
        result = await route_response(entry["qq"], image=True)
        auth(request)
        return result

    @app.get("/sports/api/jobs/{job_id}/route")
    async def job_route(job_id: int, request: Request):
        entry = auth(request)
        result = await route_response(entry["qq"], job_id)
        auth(request)
        return result

    @app.get("/sports/api/jobs/{job_id}/route/image")
    async def job_route_image(job_id: int, request: Request):
        entry = auth(request)
        result = await route_response(entry["qq"], job_id, image=True)
        auth(request)
        return result

    @app.post("/sports/api/profile")
    async def profile(request: Request):
        entry = auth(request, write=True, enabled=True)
        data = await body(request, {"name", "route", "distance"})
        store.profile(entry["qq"], data.get("name"), data.get("route"), data.get("distance"))
        return {"ok": True}

    @app.post("/sports/api/schedule")
    async def schedule(request: Request):
        entry = auth(request, write=True, enabled=True)
        data = await body(request, {"enabled", "clock"})
        return {"ok": True, "schedule": store.set_schedule(entry["qq"], data.get("enabled"), data.get("clock"))}

    @app.get("/sports/api/jobs")
    async def jobs(request: Request):
        entry = auth(request)
        try:
            page = int(request.query_params.get("page", "1"))
        except ValueError:
            raise WebAuthError("page", "页码无效。") from None
        return store.jobs_page(entry["qq"], page)

    @app.get("/sports/api/jobs/{job_id}")
    async def job(job_id: int, request: Request):
        entry = auth(request)
        value = store.job(entry["qq"], job_id)
        if value is None:
            raise WebAuthError("not_found", "任务不存在。", 404)
        return value

    @app.post("/sports/api/jobs/{job_id}/cancel")
    async def cancel(job_id: int, request: Request):
        entry = auth(request, write=True, enabled=True)
        await body(request, set())
        if store.job(entry["qq"], job_id) is None:
            raise WebAuthError("not_found", "任务不存在。", 404)
        if not store.cancel_job(entry["qq"], job_id):
            raise WebAuthError("already_submitting", "任务已提交或进入不可取消阶段。", 409)
        return {"ok": True}

    @app.post("/sports/api/uploads/preview")
    async def preview(request: Request):
        entry = auth(request, write=True, enabled=True)
        data = await body(request, {"end_time"})
        end = data.get("end_time", "")
        if not isinstance(end, str) or len(end) > 32:
            raise WebAuthError("end_time", "运动结束时间格式不正确。")
        user = store.user(entry["qq"])
        if not user["configured"]:
            raise WebAuthError("profile_required", "请先保存个人参数。", 409)
        if user["token_exp"] <= store.clock():
            raise WebAuthError("campus_login_required", "校园认证已失效，请重新登录校园账号。", 409)
        return store.preview_upload(entry["qq"], end, session=request.cookies.get(COOKIE))

    @app.post("/sports/api/uploads/confirm")
    async def confirm(request: Request):
        entry = auth(request, write=True, enabled=True)
        data = await body(request, {"confirmation"})
        try:
            job_id = store.confirm_upload(entry["qq"], data.get("confirmation", ""), session=request.cookies.get(COOKIE))
        except HustError as exc:
            raise WebAuthError("confirmation_invalid", str(exc), 409) from None
        return {"ok": True, "job_id": job_id, "state": "queued"}

    async def forward(request, path, allowed):
        auth(request, write=True, enabled=True)
        data = await body(request, allowed)
        data["session"] = request.cookies.get(COOKIE, "")
        try:
            token = (Path(root) / "secrets/hustrun/service-token").read_text().strip()
            async with httpx.AsyncClient(timeout=75 if path in {"/check", "/records", "/reviews", "/availability"} else 10, trust_env=False) as client:
                response = await client.post("http://127.0.0.1:16420" + path, json=data, headers={"Authorization": "Bearer " + token})
            auth(request, write=True, enabled=True)
            value = response.json()
            if response.status_code == 401 and value.get("code") == "auth":
                return JSONResponse({**value, "code": "campus_login_required"}, 409)
            if response.status_code == 401:
                return JSONResponse({"code": "web_session_expired", "detail": "网页会话已失效，请重新登录。"}, 401)
            return JSONResponse(value, status_code=response.status_code)
        except WebAuthError:
            raise
        except (OSError, httpx.HTTPError, ValueError):
            raise HTTPException(503, "校园跑后台暂不可用，请稍后。") from None

    @app.post("/sports/api/login")
    async def login(request: Request):
        return await forward(request, "/login", {"username", "password"})

    @app.post("/sports/api/login/state")
    async def login_state(request: Request):
        return await forward(request, "/login/state", {"id", "answer"})

    @app.post("/sports/api/check")
    async def check(request: Request):
        return await forward(request, "/check", set())

    @app.post("/sports/api/records")
    async def school_records(request: Request):
        return await forward(request, "/records", {"page", "refresh"})

    @app.post("/sports/api/availability")
    async def availability(request: Request):
        return await forward(request, "/availability", {"record_day"})

    @app.post("/sports/api/reviews")
    async def pending_reviews(request: Request):
        return await forward(request, "/reviews", set())

    if admin_auth is not None:
        def admin_writable():
            if store.maintenance():
                raise WebAuthError("maintenance", "校园跑正在更新，请稍后管理账户。", 503)

        @app.get("/api/sports/users", dependencies=[Depends(admin_auth)])
        async def admin_users():
            return {"users": web.users(), "enabled": store.enabled(), "maintenance": store.maintenance(), "portal": settings.hustrun_public_url.rstrip("/") + "/sports/"}

        @app.get("/api/sports/users/{qq}/route", dependencies=[Depends(admin_auth)])
        async def admin_route(qq: int, request: Request):
            return await route_response(qq)

        @app.get("/api/sports/users/{qq}/route/image", dependencies=[Depends(admin_auth)])
        async def admin_route_image(qq: int, request: Request):
            result = await route_response(qq, image=True)
            admin_auth(request)
            return result

        @app.get("/api/sports/users/{qq}/routes", dependencies=[Depends(admin_auth)])
        async def admin_routes(qq: int, page: int = 1):
            store.require(qq)
            rows = store.jobs_page(qq, page)
            return {"jobs":[{"id":j["id"],"day":j.get("record_day") or j["day"],"state":j["state"]} for j in rows["jobs"]],
                    "pages":rows["pages"],"page":rows["page"]}

        @app.get("/api/sports/users/{qq}/jobs/{job_id}/route/image", dependencies=[Depends(admin_auth)])
        async def admin_history_image(qq: int, job_id: int, request: Request):
            result = await route_response(qq, job_id, image=True)
            admin_auth(request)
            return result

        @app.post("/api/sports/users/setup", dependencies=[Depends(admin_auth)])
        async def admin_setup(request: Request):
            admin_writable()
            data = await body(request, {"qq", "label"})
            return web.setup_link(data.get("qq"), data.get("label", ""))

        @app.post("/api/sports/users/reset", dependencies=[Depends(admin_auth)])
        async def admin_reset(request: Request):
            admin_writable()
            data = await body(request, {"qq"})
            return web.setup_link(data.get("qq"), reset=True)

        @app.post("/api/sports/users/revoke", dependencies=[Depends(admin_auth)])
        async def admin_revoke(request: Request):
            admin_writable()
            qq = qq_number((await body(request, {"qq"})).get("qq"))
            if qq == settings.owner_qq:
                raise WebAuthError("owner", "不能从管理页撤销主人本人。")
            store.revoke(qq)
            return {"ok": True}

        @app.post("/api/sports/feature", dependencies=[Depends(admin_auth)])
        async def admin_feature(request: Request):
            admin_writable()
            enabled = (await body(request, {"enabled"})).get("enabled")
            if type(enabled) is not bool:
                raise WebAuthError("invalid_input", "开关值不正确。")
            db.set_state("features", "hustrun", enabled)
            return {"ok": True, "enabled": enabled}

    app.mount("/sports/static", StaticFiles(directory=static), name="sports-static")
