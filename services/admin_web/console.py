"""Serve the separately built console and gate its requests at the server.

The preview is another view of the same authenticated admin session. No second
credential store, forwarding client or catch-all command interpreter is needed.
"""

from dataclasses import dataclass
import hashlib
import json
import stat
import os
from pathlib import Path
import re

from fastapi import Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from packages.platform.read_view import ProjectionPending, read_view

DIST = Path(__file__).with_name("console_dist")
MODULES = frozenset({"groups", "relay", "stickers", "agent", "accounts", "system"})
SESSION = frozenset({"/api/login", "/api/logout", "/api/session", "/api/session/restore"})
READ_POSTS = frozenset({"/api/workspace/models/preview","/api/workspace/find-tasks", "/api/workspace/agent/memory/search"})
READ_PATH = re.compile(
    r"/api/(?:console/(?:capabilities|workbench)|session|status|profiles/groups(?:/[0-9]+/members(?:/[0-9]+(?:/history)?)?)?"
    r"|management/(?:catalog|jobs(?:/[^/]+)?|stickers(?:/.*)?)"
    r"|sports/users(?:/.*)?|gemini-mail(?:/.*)?"
    r"|workspace/(?:home|queries|global|models(?:/(?:limits|usage))?|tasks|reminders|events|cs-directory|vision|connections|devices"
    r"|tibo(?:/[0-9]+)?"
    r"|(?:artifacts|relay|groups|reasoning|agent|top20-posters|runtime)(?:/.*)?))"
)
READ_ONLY = "当前模块处于只读预览，请在验收开放后操作。"


def assets_ready():
    """Verify the immutable web bundle once at startup, even for lazy routes."""
    try:
        manifest = DIST / "checksums.json"
        if not manifest.is_file() or manifest.is_symlink() or manifest.stat().st_size > 256_000:
            return False
        hashes = json.loads(manifest.read_bytes())
        if (
            not isinstance(hashes, dict)
            or not {"index.html", "kurisu.svg", "assets/THIRD_PARTY.txt"} <= hashes.keys()
        ):
            return False
        assets = DIST / "assets"
        if not assets.is_dir() or assets.is_symlink():
            return False
        # Only this directory is mounted as static files. Reject unlisted files too.
        files = [DIST / "index.html", DIST / "kurisu.svg", *assets.iterdir()]
        if {p.relative_to(DIST).as_posix() for p in files} != hashes.keys():
            return False
        if not all(any(p.suffix == ext for p in files) for ext in (".js", ".css")):
            return False
        for p in files:
            if p.is_symlink() or not p.is_file() or not p.stat().st_size:
                return False
            with p.open("rb") as stream:
                if (
                    hashlib.file_digest(stream, "sha256").hexdigest()
                    != hashes[p.relative_to(DIST).as_posix()]
                ):
                    return False
        return True
    except (OSError, ValueError, TypeError, RecursionError):
        return False


@dataclass(frozen=True)
class ConsolePolicy:
    writable: frozenset[str] = frozenset()
    default: bool = False

    @classmethod
    def load(cls):
        names = frozenset(
            n.strip() for n in os.environ.get("KURISU_CONSOLE_WRITE", "").split(",") if n.strip()
        )
        if not names <= MODULES:
            names = frozenset()
        return cls(names, os.environ.get("KURISU_CONSOLE_DEFAULT") == "1" and names == MODULES)

    @property
    def active(self):
        return self.default and self.writable == MODULES and (DIST / "index.html").is_file()


class ConsoleGate:
    """Read an optional operator-owned rollout file, never writable from HTTP.

    An atomic rename allows verifying one module at a time without breaking
    login sessions. Invalid controls fail closed, leaving the classic site up.
    """

    def __init__(self, root: Path):
        self.path = Path(root) / "secrets" / "kurisu-console" / "rollout.json"
        self.fallback = ConsolePolicy.load()
        self.ready = assets_ready()

    def snapshot(self):
        if not self.ready:
            return ConsolePolicy()
        try:
            path = self.path
            if path.is_symlink() or path.parent.is_symlink() or path.parent.parent.is_symlink():
                return ConsolePolicy()
            with path.open("rb") as f:
                st = os.fstat(f.fileno())
                if (
                    not stat.S_ISREG(st.st_mode)
                    or st.st_size > 1024
                    or st.st_uid != os.getuid()
                    or st.st_mode & 0o077
                    or st.st_nlink != 1
                ):
                    return ConsolePolicy()
                config = json.load(f)
            if (
                not isinstance(config, dict)
                or set(config) != {"writable", "default"}
                or not isinstance(config["writable"], list)
                or type(config["default"]) is not bool
            ):
                return ConsolePolicy()
            names = frozenset(config["writable"])
            if names <= MODULES and (not config["default"] or names == MODULES):
                return ConsolePolicy(names, config["default"])
        except FileNotFoundError:
            return self.fallback
        except (OSError, ValueError, TypeError, RecursionError):
            pass
        return ConsolePolicy()

    @property
    def writable(self):
        return self.snapshot().writable

    @property
    def active(self):
        return self.snapshot().active


def job_module(action, params):
    if not isinstance(action, str) or not isinstance(params, dict):
        return None
    if action.startswith(("ui.group.", "ui.member.", "ui.cs.")):
        return "groups"
    if action.startswith("ui.sticker."):
        return "stickers"
    if action.startswith("ui.reminder."):
        return "agent"
    if action == "ui.refresh":
        return "system" if params.get("kind") == "models" else "groups"
    if action.startswith("ui.task.") or action in {"ui.query", "ui.artifact.send"}:
        return "groups" if re.fullmatch(r"[1-9][0-9]{0,18}", str(params.get("group", "0"))) else "system"
    if action == "feature" or action.startswith(
        ("ui.model.", "ui.hybrid.", "ui.daily.", "ui.tibo.", "ui.private.", "ui.blacklist.")
    ):
        return "system"
    return None


def require_job(request, action, params):
    require_module(request, job_module(action, params))


def require_module(request, module):
    if request.scope.get("kurisu.console") and module not in request.app.state.console.writable:
        raise HTTPException(403, READ_ONLY)


def write_module(path):
    if path.startswith(("/api/management/stickers/", "/api/management/uploads")):
        return "stickers"
    if path.startswith(("/api/profiles/", "/api/workspace/groups/")) or re.fullmatch(
        r"/api/workspace/reasoning/[1-9][0-9]*(?:/correction)?", path
    ):
        return "groups"
    if path.startswith("/api/workspace/relay/"):
        return "relay"
    if path.startswith(
        (
            "/api/workspace/connections",
            "/api/workspace/agent/sites",
            "/api/workspace/devices/",
            "/api/sports/",
            "/api/login-qr",
            "/api/recover-qq",
        )
    ):
        return "accounts"
    if path.startswith(
        (
            "/api/workspace/reasoning/",
            "/api/workspace/top20-posters",
            "/api/workspace/bot-management",
            "/api/workspace/runtime",
            "/api/workspace/agent/network",
            "/api/workspace/agent/quality",
            "/api/workspace/agent/team",
            "/api/workspace/agent/autonomous",
        )
    ):
        return "system"
    if path.startswith(("/api/workspace/agent/", "/api/gemini-mail/")):
        return "agent"
    return None


class ConsoleRoutes:
    """Route only local /console/api/... requests through the existing handlers."""

    def __init__(self, app, policy):
        self.app = app
        self.policy = policy

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/console/api/"):
            return await self.app(scope, receive, send)
        path = scope["path"][len("/console") :]
        method = scope["method"]
        if (
            "//" in path
            or path.endswith("/")
            or "\\" in path
            or any(part in (".", "..") for part in path.split("/"))
        ):
            return await JSONResponse({"detail": "无效路径"}, 404)(scope, receive, send)
        read = (method in ("GET", "HEAD") and READ_PATH.fullmatch(path)) or (
            method == "POST" and path in READ_POSTS
        )
        if not read and path not in SESSION:
            # One command endpoint serves multiple modules. Its handler checks
            # the validated action and scope before handing anything to the bot.
            delegated = method == "POST" and path in {
                "/api/management/jobs",
                "/api/workspace/agent/config",
                "/api/workspace/agent/sites",
            }
            if not delegated and write_module(path) not in self.policy.writable:
                return await JSONResponse({"detail": READ_ONLY}, 403, headers={"Cache-Control": "no-store"})(
                    scope, receive, send
                )
        scope = {**scope, "path": path, "raw_path": path.encode(), "kurisu.console": True}
        token = read_view.set(bool(read))
        try:
            await self.app(scope, receive, send)
        finally:
            read_view.reset(token)


def install(app, old_index, authenticated):
    policy = app.state.console
    ready = policy.ready if isinstance(policy, ConsoleGate) else assets_ready()

    @app.exception_handler(ProjectionPending)
    async def pending(request: Request, error: ProjectionPending):
        return JSONResponse({"detail": "素材库正在初始化，请稍后重新读取。"}, 503)

    @app.get("/classic/")
    async def classic():
        return FileResponse(old_index)

    @app.get("/console/")
    async def console():
        if not ready or not (DIST / "index.html").is_file():
            return RedirectResponse("/classic/", status_code=307)
        return FileResponse(DIST / "index.html")

    @app.get("/console/kurisu.svg")
    async def logo():
        if not (DIST / "kurisu.svg").is_file():
            raise HTTPException(404)
        return FileResponse(DIST / "kurisu.svg")

    @app.get("/api/console/capabilities", dependencies=[Depends(authenticated)])
    def capabilities():
        current = policy.snapshot() if isinstance(policy, ConsoleGate) else policy
        return {"writable": sorted(current.writable), "default_console": current.active, "version": "2.0"}

    if ready and (DIST / "assets").is_dir():
        app.mount("/console/assets", StaticFiles(directory=DIST / "assets"), name="console-assets")
