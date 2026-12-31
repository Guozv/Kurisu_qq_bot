"""Loopback-only management API with independent authentication and CSRF checks."""
from __future__ import annotations

import asyncio
import hmac
import os
import sqlite3
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.qq_probe import supervisor_status
from services.qq_supervisor.controller import safe_code
from services.qq_supervisor.login_qr import LoginQRProvider
from services.qq_supervisor.mail import QrUnavailable
from services.qq_supervisor.probes import SCAN_IN_PROGRESS, HostProbe, can_manually_recover, sample_after_network_check

from . import console
from .auth import BrowserSessions, LoginBudget, valid_password_hash, verify_password
from .recovery import ManualRecovery
from .neronet_qr import NeroNetQR

COOKIE_NAME = "__Host-kurisu_admin"
_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
STATIC = Path(__file__).with_name("static")
PUBLIC_INFO = Path(__file__).with_name("public_info")
NERONET_RECOVERY_NOTE = "NeroNet 不支持从管理页重启 QQ。"
NERONET_QR_RETRY = "QQ 未显示可扫码的二维码。请稍后重试，必要时通过 SSH 隧道检查 QQ 窗口。"
NERONET_QR_STALE = "未确认 QQ 正在等待扫码，已暂停取码。"


@dataclass(frozen=True)
class AdminConfig:
    public_url: str
    password_hash: str = field(repr=False)
    port: int = 16100

    def __post_init__(self):
        parsed = urlsplit(self.public_url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.path not in {"", "/"} or parsed.query or parsed.fragment
                or self.public_url.rstrip("/") != f"https://{parsed.netloc}"
                or not valid_password_hash(self.password_hash) or not 1024 <= self.port <= 65535):
            raise ValueError("Invalid admin configuration")


def load_config(path):
    path = Path(path).absolute()
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise ValueError("Unsafe admin configuration path")
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > 16384):
            raise ValueError("Unsafe admin configuration permissions")
        with os.fdopen(descriptor, encoding="utf-8") as stream:
            descriptor = None
            values = dotenv_values(stream=stream, interpolate=False)
    finally:
        if descriptor is not None:
            os.close(descriptor)
    return AdminConfig(values.get("ADMIN_PUBLIC_URL", ""), values.get("ADMIN_PASSWORD_HASH", ""),
                       int(values.get("ADMIN_PORT", "16100")))


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: SecretStr = Field(min_length=1, max_length=256)
    remember: bool = Field(False, strict=True)


class AdminBackend:
    def __init__(self, root, settings, db, *, probe=None, qr_provider=None, neronet_qr=None, clock=time.time):
        self.root, self.settings, self.db, self.clock = Path(root), settings, db, clock
        self.neronet_mode = getattr(settings, "qq_protocol_backend", "napcat") == "neronet"
        self.probe = probe or HostProbe(self.root, db, settings)
        self.qr_provider = None if self.neronet_mode else (qr_provider or LoginQRProvider(self.root, db, settings))
        self.neronet_qr = (neronet_qr or NeroNetQR()) if self.neronet_mode else None
        self.status_lock, self.qr_lock = asyncio.Lock(), asyncio.Lock()
        self.cached_status, self.checked_at = None, 0
        self.qr, self.last_qr_attempt = None, 0
        self.last_neronet_refresh = float("-inf")
        self.recovery = None if self.neronet_mode else ManualRecovery(db, self.probe, self.status, clock)

    def _manual_status(self):
        return self.recovery.status() if self.recovery is not None else {}

    async def status(self):
        async with self.status_lock:
            now = self.clock()
            if self.cached_status and 0 <= now - self.checked_at < 5:
                return {**self.cached_status, 'manual_recovery': self._manual_status()}
            sample = await sample_after_network_check(self.probe)
            sup = supervisor_status(self.db)
            if now - sup.get("at", 0) > 60:
                sup = {"status": "stale", "reason": "supervisor_stale", "at": sup.get("at")}
            conn = self.db.connect()
            try:
                rows = conn.execute("SELECT started_at,closed_at,status,reason FROM qq_incidents "
                                    "ORDER BY started_at DESC LIMIT 8").fetchall()
                incidents = [{**dict(row), "status": safe_code(row["status"]), "reason": safe_code(row["reason"])}
                             for row in rows]
            except sqlite3.OperationalError:
                incidents = []
            finally:
                conn.close()
            self.cached_status = {
                "status": sample.kind, "reason": safe_code(sample.reason), "ready": sample.kind == "online",
                "protocol_backend": "neronet" if self.neronet_mode else "napcat",
                "bot_qq": self.settings.bot_qq, "updated_at": now,
                "heartbeat_age_seconds": sample.details.get("heartbeat_age_seconds"),
                "supervisor": sup, "incidents": incidents,
                "features": {"vision": self.settings.multimodal_enabled and self.settings.vision_enabled
                             and self.db.get_state("features", "multimodal", True),
                             "websearch": self.db.get_state("features", "websearch", self.settings.websearch_enabled),
                             "speech": self.settings.speech_enabled},
            }
            phase = sample.details.get("login_phase")
            if self.neronet_mode:
                # A failed transport probe alone is never evidence of a login prompt.
                phase = "waiting_qrcode" if (
                    sample.kind not in {"online", "wrong_account"}
                    and sample.details.get("account_matches") is None
                    and await self.neronet_qr.waiting()
                ) else None
            self.cached_status["recovery_available"] = not self.neronet_mode and can_manually_recover(sample.kind, phase)
            self.cached_status["qr_available"] = (phase == "waiting_qrcode" if self.neronet_mode else
                                                   sample.kind not in {"online", "wrong_account"}
                                                   and sample.details.get("qq_native_login") is not True
                                                   and phase not in SCAN_IN_PROGRESS)
            self.cached_status["login_phase"] = phase if phase in {
                "ready", "offline", "waiting_qrcode", "generating_qrcode", "qrcode_scanned",
                "reconnecting", "quick_login", "quick_logging_in", "logging_in", "initializing",
            } else "unknown"
            self.checked_at = now
            if sample.kind == "online":
                self.qr = None
            return {**self.cached_status, 'manual_recovery': self._manual_status()}

    async def neronet_qr_image(self, *, refresh=False):
        async with self.qr_lock:
            current = await self.status()
            if not current["qr_available"]:
                raise HTTPException(409 if refresh else 404, NERONET_QR_STALE)
            if refresh:
                now = self.clock()
                if now - self.last_neronet_refresh < 10:
                    raise HTTPException(429, "请稍等十秒再刷新二维码。")
                self.last_neronet_refresh = now
            try:
                # A second live guard runs inside the helper before capture or click.
                return await self.neronet_qr.capture(refresh=refresh)
            except QrUnavailable as exc:
                detail = NERONET_QR_STALE if exc.reason == "qr_stale" else NERONET_QR_RETRY
                raise HTTPException(409 if refresh else 404, detail) from None

    async def refresh_qr(self):
        async with self.qr_lock:
            now = self.clock()
            if now - self.last_qr_attempt < 10:
                raise HTTPException(429, "请稍等十秒再刷新二维码。")
            self.last_qr_attempt = now
            self.qr = None
            try:
                self.qr = await self.qr_provider()
            except QrUnavailable as exc:
                if exc.reason == "already_online":
                    current = await self.status()
                    if current["recovery_available"]:
                        raise HTTPException(409, "QQ 本地仍标记为已登录，但实际消息连接未就绪；可点击“恢复 QQ 连接端”，恢复后再按提示扫码。此时不能重新生成登录二维码。") from None
                    if not current["ready"]:
                        if current["login_phase"] in SCAN_IN_PROGRESS:
                            detail = "手机登录确认正在进行，请等待完成。"
                        elif current["status"] == "transport_down":
                            detail = "QQ 仍已登录，机器人消息连接暂未就绪，请等待连接状态更新。"
                        else:
                            detail = "QQ 仍标记为已登录，暂时无法获取二维码。请等待页面确认连接状态。"
                        raise HTTPException(409, detail) from None
                messages = {"already_online": "机器人已登录，正在更新连接状态。",
                            "qr_wrong_account": "当前 QQ 账号与机器人账号不符，请检查服务器配置。",
                            "qr_stale": "登录状态已变化，请稍后重新刷新。",
                            "qr_generating": "QQ 登录端正在生成二维码，请等待后重试；若长期不变，说明登录端卡住，需要恢复连接端。",
                            "qr_timeout": "等待 QQ 登录端生成二维码超时，请稍后重试。",
                            "qr_refresh_failed": "QQ 登录端未返回新的二维码，请稍后重试。",
                            "qr_unauthorized": "登录管理连接失败，请检查服务器配置。"}
                raise HTTPException(409, messages.get(exc.reason, "暂时无法获取二维码，请稍后刷新。")) from None
            return {"ok": True, "generated_at": self.qr.generated_at, "expires_at": self.qr.generated_at + 120}

    def qr_image(self):
        if self.qr is None or not 0 <= self.clock() - self.qr.generated_at < 120:
            self.qr = None
            raise HTTPException(404, "请先刷新登录二维码。")
        return self.qr.png


def create_app(root, config, *, settings=None, backend=None, clock=time.time, console_policy=None):
    settings = settings or Settings()
    neronet_mode = getattr(settings, "qq_protocol_backend", "napcat") == "neronet"
    backend = backend or AdminBackend(root, settings, Database(settings.database_path))
    sessions, budget = BrowserSessions(clock=clock), LoginBudget()
    origin = config.public_url.rstrip("/")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[urlsplit(origin).hostname, "127.0.0.1", "localhost"])
    app.state.sessions, app.state.backend = sessions, backend
    app.state.console = console_policy or console.ConsoleGate(root)
    from . import devices
    from packages.core.account_links import digest
    trusted = devices.Devices(root, config, settings, clock)
    sessions.device_active = trusted.active

    @app.middleware("http")
    async def protect(request, call_next):
        if request.headers.get("x-forwarded-proto") == "http":
            target = origin + ("/console" if request.scope.get("kurisu.console") else "") + request.url.path
            if request.url.query:
                target += "?" + request.url.query
            return RedirectResponse(target, status_code=308, headers={"Cache-Control": "no-store"})
        if request.method in _UNSAFE_METHODS and request.headers.get("origin") != origin:
            return JSONResponse({"detail": "请求来源校验失败，请从管理页重新操作。"}, 403)
        try:
            length = int(request.headers.get("content-length", "0"))
        except ValueError:
            return JSONResponse({"detail": "请求格式错误。"}, 400)
        body_limit = 16384 if request.url.path.startswith(("/api/profiles/","/api/workspace/relay/","/api/management/","/api/workspace/agent/patrol/","/api/workspace/agent/goals/")) else 4096
        if request.url.path=="/api/workspace/agent/documents/upload":
            body_limit=20*1024*1024
        if request.url.path=="/api/management/uploads":
            body_limit=4*1024*1024
        if request.url.path.startswith("/api/workspace/top20-posters/") and request.url.path.endswith("/background"):
            body_limit=12*1024*1024
        if length < 0 or length > body_limit:
            return JSONResponse({"detail": "请求内容过长。"}, 413)
        response = await call_next(request)
        response.headers.update({
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer", "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
            "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; "
                                       "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
                                       "base-uri 'none'; form-action 'self'",
            "Strict-Transport-Security": "max-age=31536000",
        })
        return response

    def authenticated(request: Request):
        session = sessions.get(request.cookies.get(COOKIE_NAME))
        if session is None:
            raise HTTPException(401, "请先登录管理页。")
        if request.method in _UNSAFE_METHODS:
            csrf = request.headers.get("x-csrf-token", "")
            if not csrf.isascii() or not hmac.compare_digest(csrf, session.csrf_token):
                raise HTTPException(403, "页面验证已失效，请重新登录。")
        return session


    use_neronet = neronet_mode or getattr(backend, "neronet_mode", False)

    @app.get("/healthz")
    async def health():
        return {"ok": True}

    @app.get("/")
    async def index():
        return FileResponse((console.DIST if app.state.console.active else STATIC) / "index.html")

    @app.get("/api/session")
    async def session_info(request: Request):
        session = sessions.get(request.cookies.get(COOKIE_NAME))
        if session:
            return {"authenticated": True, "csrf_token": session.csrf_token}
        proof = trusted.proof(request.cookies.get(devices.DEVICE_COOKIE))
        return {"authenticated": False, **({"restore": proof} if proof else {})}

    @app.post("/api/login")
    async def login(request: Request):
        if not budget.take():
            raise HTTPException(429, "尝试次数较多，请一分钟后再登录。")
        payload = bytearray()
        try:
            async with asyncio.timeout(5):
                async for chunk in request.stream():
                    payload.extend(chunk)
                    if len(payload) > 4096:
                        raise HTTPException(413, "请求内容过长。")
            body = LoginBody.model_validate_json(payload)
        except TimeoutError:
            raise HTTPException(408, "请求超时，请重试。") from None
        except ValidationError:
            raise HTTPException(422, "请提供有效的管理密码。") from None
        valid = await asyncio.to_thread(verify_password, body.password.get_secret_value(), config.password_hash)
        if not valid:
            raise HTTPException(401, "管理密码不正确。")
        previous = sessions.get(request.cookies.get(COOKIE_NAME))
        saved = request.cookies.get(devices.DEVICE_COOKIE)
        trusted.forget(saved, previous.device if previous else "")
        sessions.revoke(request.cookies.get(COOKIE_NAME))
        device = trusted.register(request.headers.get("user-agent", "")) if body.remember else None
        return devices.signed_in(sessions, COOKIE_NAME, device, forget=bool(saved))

    @app.post("/api/logout")
    async def logout(request: Request, session=Depends(authenticated)):
        trusted.forget(request.cookies.get(devices.DEVICE_COOKIE), session.device)
        sessions.revoke(request.cookies.get(COOKIE_NAME))
        response = JSONResponse({"ok": True})
        devices.clear(response, COOKIE_NAME)
        if session.device or request.cookies.get(devices.DEVICE_COOKIE):
            devices.clear(response, devices.DEVICE_COOKIE)
        return response

    @app.get("/api/status", dependencies=[Depends(authenticated)])
    async def status():
        return await backend.status()

    @app.post("/api/login-qr", dependencies=[Depends(authenticated)])
    async def login_qr():
        if use_neronet:
            return Response(await backend.neronet_qr_image(refresh=True), media_type="image/png")
        return await backend.refresh_qr()

    @app.post('/api/recover-qq', dependencies=[Depends(authenticated)])
    async def recover_qq():
        if use_neronet:
            raise HTTPException(409, NERONET_RECOVERY_NOTE)
        backend.checked_at = 0
        result = await backend.recovery.begin()
        backend.qr = None
        backend.checked_at = 0
        return result

    @app.get("/api/login-qr.png", dependencies=[Depends(authenticated)])
    async def login_qr_image():
        png = await backend.neronet_qr_image() if use_neronet else backend.qr_image()
        return Response(png, media_type="image/png")

    from .connections import install as install_connections
    shared_db=getattr(backend,"db",None) or Database(settings.database_path)
    connections = install_connections(app, root, settings, shared_db, authenticated, clock)
    def drop(entry):
        connections.close_session(digest(entry.csrf_token))
        getattr(app.state, "hub_drop", lambda _: None)(entry)
    sessions.on_drop = drop
    devices.install(app, trusted, sessions, authenticated, COOKIE_NAME)
    from .sports import install
    install(app, root, config, settings, getattr(backend, "db", None) or Database(settings.database_path), admin_auth=authenticated)
    from .profiles import install as install_profiles
    from .management import install as install_management
    from .workspace import install as install_workspace
    install_profiles(app,settings,shared_db,authenticated)
    install_management(app,settings,shared_db,authenticated)
    install_workspace(app,settings,shared_db,authenticated)
    from .interaction import install as install_interaction
    from .chat_runtime import install as install_runtime
    install_interaction(app, settings, shared_db, authenticated)
    install_runtime(app, settings, shared_db, authenticated)
    from .vision import install as install_vision
    install_vision(app, settings, shared_db, authenticated)
    from .reasoning import install as install_reasoning
    install_reasoning(app, settings, shared_db, authenticated)
    from .private_memory import install as install_private_memory
    from .digest import install as install_digest
    install_private_memory(app, settings, shared_db, authenticated)
    install_digest(app, settings, shared_db, authenticated)
    from .project_hub import install as install_project_hub
    install_project_hub(app, settings, shared_db, authenticated)
    from .agent import install as install_agent
    install_agent(app, settings, shared_db, authenticated)
    from .site_reader import install as install_sites
    install_sites(app, settings, shared_db, authenticated)
    from .quality import install as install_quality
    install_quality(app,settings,shared_db,authenticated)
    from .owner_tools import install as install_owner_tools
    install_owner_tools(app,settings,shared_db,authenticated,origin)
    from .top20 import install as install_top20
    install_top20(app,settings,shared_db,authenticated)
    from .gemini_mail import install as install_gemini_mail
    install_gemini_mail(app,settings,shared_db,authenticated)
    console.install(app, STATIC / "index.html", authenticated)
    app.add_middleware(console.ConsoleRoutes, policy=app.state.console)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    app.mount("/app", StaticFiles(directory=PUBLIC_INFO, html=True), name="public_info")
    return app
