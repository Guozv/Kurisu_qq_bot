"""Private, owner-bound HTTP boundary for the headed ChatGPT browser."""
from __future__ import annotations

import asyncio
import logging
import re
import secrets
from contextlib import asynccontextmanager
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from packages.core.config import Settings
from packages.core.db import Database

LOGGER = logging.getLogger(__name__)
REQUEST_ID = r"^[A-Za-z0-9_-]{1,128}$"
CONVERSATION_PATH = re.compile(r"/c/[A-Za-z0-9_-]{8,128}/?")
BRIDGE_STATUSES = {
    "ready", "login_required", "verification_required", "unavailable", "busy",
    "bound", "new", "completed", "uncertain", "error",
}


def conversation_url(value: str) -> str:
    """Only ordinary ChatGPT conversations can be selected through this API."""
    try:
        parsed = urlsplit(value)
    except (ValueError, TypeError) as exc:
        raise ValueError("invalid_conversation_url") from exc
    if (
        parsed.scheme != "https"
        or parsed.netloc.lower() != "chatgpt.com"
        or parsed.query
        or parsed.fragment
        or not CONVERSATION_PATH.fullmatch(parsed.path)
    ):
        raise ValueError("invalid_conversation_url")
    return "https://chatgpt.com" + parsed.path.rstrip("/")


class OwnerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    owner_id: StrictInt
    scope: str = Field(min_length=1, max_length=32)


class BindRequest(OwnerRequest):
    url: str = Field(min_length=1, max_length=512)


class ChatRequest(OwnerRequest):
    text: str = Field(min_length=1, max_length=6000)
    request_id: str = Field(pattern=REQUEST_ID)


class ResultRequest(OwnerRequest):
    request_id: str = Field(pattern=REQUEST_ID)


def safe_result(value: Any) -> dict[str, Any]:
    """Do not expose incidental page internals or exception details from adapters."""
    if not isinstance(value, dict) or not isinstance(value.get("status"), str) or value["status"] not in BRIDGE_STATUSES:
        return {"status": "error", "error_code": "invalid_bridge_response"}
    result: dict[str, Any] = {"status": value["status"]}
    if isinstance(value.get("request_id"), str) and re.fullmatch(REQUEST_ID, value["request_id"]):
        result["request_id"] = value["request_id"]
    if isinstance(value.get("conversation_url"), str):
        try:
            result["conversation_url"] = conversation_url(value["conversation_url"])
        except ValueError:
            pass
    elif value.get("conversation_url") is None and "conversation_url" in value:
        result["conversation_url"] = None
    # Replies are available to the authenticated owner only after completion.
    if value["status"] == "completed" and isinstance(value.get("reply"), str):
        result["reply"] = value["reply"]
    code = value.get("error_code")
    if isinstance(code, str) and re.fullmatch(r"[a-zA-Z0-9_]{1,80}", code):
        result["error_code"] = code
    return result


def create_app(settings: Settings | None = None, db: Database | None = None, bridge: Any = None) -> FastAPI:
    settings = settings if settings is not None else Settings()
    db = db if db is not None else Database(settings.database_path)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        current = bridge
        try:
            if current is None:
                from services.chatgpt_web.browser import BrowserBridge

                current = BrowserBridge(settings, db)
            app.state.bridge = current
            await current.start()
            app.state.browser_started = bool(getattr(current, "started", True))
        except Exception as exc:
            # Browser exception messages may contain login URLs or page content.
            app.state.browser_started = False
            LOGGER.warning("Browser startup failed (%s)", type(exc).__name__)
        try:
            yield
        finally:
            app.state.browser_started = False
            if current is not None:
                try:
                    await current.close()
                except Exception as exc:
                    LOGGER.warning("Browser shutdown failed (%s)", type(exc).__name__)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.bridge = bridge
    app.state.browser_started = False
    operations = asyncio.Lock()

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request, _exc):
        # FastAPI's normal validation body includes the invalid input value.
        return JSONResponse(status_code=422, content={"status": "error", "error_code": "invalid_request"})

    @app.exception_handler(HTTPException)
    async def http_error(_request, exc):
        return JSONResponse(status_code=exc.status_code, content={"status": "error", "error_code": exc.detail})

    async def authenticate(authorization: Annotated[str | None, Header()] = None):
        configured = settings.chatgpt_web_token.get_secret_value()
        scheme, _, supplied = (authorization or "").partition(" ")
        if not configured or scheme.lower() != "bearer" or not secrets.compare_digest(
            supplied.encode("utf-8"), configured.encode("utf-8")
        ):
            raise HTTPException(status_code=401, detail="unauthorized")

    def authorize(payload: OwnerRequest):
        if settings.owner_qq <= 0 or payload.owner_id != settings.owner_qq or payload.scope != "private":
            raise HTTPException(status_code=403, detail="owner_private_only")

    def available(require_browser=True):
        if app.state.bridge is None or (require_browser and (
            not app.state.browser_started or not getattr(app.state.bridge, "started", True)
        )):
            raise HTTPException(status_code=503, detail="browser_unavailable")
        return app.state.bridge

    async def invoke(method: str, *args, mutate: bool = False):
        # Receipts live in SQLite and remain retrievable if Chromium has closed
        # or failed to restart. Querying one never interacts with the browser.
        current = available(require_browser=method != "result")

        async def execute():
            try:
                return safe_result(await getattr(current, method)(*args))
            except ValueError:
                return JSONResponse(status_code=422, content={"status": "error", "error_code": "invalid_request"})
            except Exception as exc:
                LOGGER.warning("Browser operation failed (%s)", type(exc).__name__)
                return JSONResponse(status_code=500, content={"status": "error", "error_code": "bridge_error"})

        if mutate:
            if operations.locked():
                return JSONResponse(status_code=409, content={"status": "busy", "error_code": "request_in_progress"})
            async with operations:
                return await execute()
        return await execute()

    @app.get("/healthz")
    async def health():
        started = app.state.browser_started and bool(getattr(app.state.bridge, "started", True))
        return JSONResponse(status_code=200 if started else 503,
                            content={"status": "running" if started else "unavailable", "browser_started": started})

    @app.post("/status", dependencies=[Depends(authenticate)])
    async def status(payload: OwnerRequest):
        authorize(payload)
        return await invoke("status")

    @app.post("/bind", dependencies=[Depends(authenticate)])
    async def bind(payload: BindRequest):
        authorize(payload)
        try:
            selected = conversation_url(payload.url)
        except ValueError:
            raise HTTPException(status_code=422, detail="invalid_conversation_url") from None
        return await invoke("bind", selected, mutate=True)

    @app.post("/new", dependencies=[Depends(authenticate)])
    async def new(payload: OwnerRequest):
        authorize(payload)
        return await invoke("new", mutate=True)

    @app.post("/chat", dependencies=[Depends(authenticate)])
    async def chat(payload: ChatRequest):
        authorize(payload)
        if not payload.text.strip():
            raise HTTPException(status_code=422, detail="empty_message")
        return await invoke("send", payload.text, payload.request_id, mutate=True)

    @app.post("/result", dependencies=[Depends(authenticate)])
    async def result(payload: ResultRequest):
        authorize(payload)
        return await invoke("result", payload.request_id)

    return app
