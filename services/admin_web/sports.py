"""QQ-issued, user-scoped sports portal; separate from administrator sessions."""

import asyncio
import hmac
import json
from pathlib import Path

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from packages.core.hustrun import HustStore, HustError
from .auth import LoginBudget

COOKIE = "kurisu_sports"


def install(app, root, config, settings, db):
    store = HustStore(settings, db)
    budget = LoginBudget()
    static = Path(__file__).with_name("sports_static")

    async def body(request):
        data = bytearray()
        async with asyncio.timeout(5):
            async for chunk in request.stream():
                data.extend(chunk)
                if len(data) > 4096:
                    raise HTTPException(413, "内容过长。")
        try:
            value = json.loads(data)
            if not isinstance(value, dict):
                raise ValueError()
            return value
        except (ValueError, TypeError):
            raise HTTPException(400, "请求格式错误。") from None

    def auth(request, write=False):
        try:
            entry = store.session(request.cookies.get(COOKIE, ""))
            csrf = request.headers.get("x-csrf-token", "")
            if write and (
                not csrf.isascii() or not hmac.compare_digest(csrf, json.loads(entry["payload"])["csrf"])
            ):
                raise HTTPException(403, "页面验证已失效。")
            return entry
        except HustError:
            raise HTTPException(401, "请从QQ获取新的登录链接。") from None

    @app.exception_handler(HustError)
    async def error(request, exc):
        return JSONResponse({"detail": str(exc)}, 400)

    @app.get("/sports/")
    async def index():
        return FileResponse(static / "index.html")

    @app.post("/sports/api/exchange")
    async def exchange(request: Request):
        if not budget.take():
            raise HTTPException(429, "尝试过于频繁，请稍后。")
        token = store.exchange((await body(request)).get("token", ""))
        response = JSONResponse({"ok": True})
        response.set_cookie(
            COOKIE, token, secure=True, httponly=True, samesite="strict", max_age=1800, path="/sports/"
        )
        return response

    @app.get("/sports/api/me")
    async def me(request: Request):
        entry = auth(request)
        user = store.require(entry["qq"])
        return {
            "qq": entry["qq"],
            "csrf": json.loads(entry["payload"])["csrf"],
            "profile": {
                k: user[k]
                for k in ("name", "route", "distance", "masked", "configured", "token_exp", "auto", "clock")
            },
            "jobs": store.jobs(entry["qq"]),
            "schedule": store.schedule_info(entry["qq"]),
        }

    @app.post("/sports/api/profile")
    async def profile(request: Request):
        entry = auth(request, True)
        data = await body(request)
        store.profile(entry["qq"], data.get("name"), data.get("route"), data.get("distance"))
        return {"ok": True}

    async def forward(request, path):
        auth(request, True)
        data = await body(request)
        data["session"] = request.cookies.get(COOKIE, "")
        token = (Path(root) / "secrets/hustrun/service-token").read_text().strip()
        try:
            async with httpx.AsyncClient(
                timeout=75 if path in {"/check", "/records"} else 10, trust_env=False
            ) as client:
                response = await client.post(
                    "http://127.0.0.1:16420" + path, json=data, headers={"Authorization": "Bearer " + token}
                )
            return JSONResponse(response.json(), status_code=response.status_code)
        except (OSError, httpx.HTTPError, ValueError):
            raise HTTPException(503, "校园跑后台暂不可用，请稍后。") from None

    @app.post("/sports/api/login")
    async def login(request: Request):
        return await forward(request, "/login")

    @app.post("/sports/api/login/state")
    async def login_state(request: Request):
        return await forward(request, "/login/state")

    @app.post("/sports/api/check")
    async def check(request: Request):
        return await forward(request, "/check")

    @app.post("/sports/api/records")
    async def school_records(request: Request):
        return await forward(request, "/records")

    app.mount("/sports/static", StaticFiles(directory=static), name="sports-static")
