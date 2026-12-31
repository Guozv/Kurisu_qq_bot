"""Remembered admin devices are separate from bot state, site credentials and sports logins."""

from contextlib import closing, contextmanager
import hashlib
import hmac
from pathlib import Path
import re
import secrets
import sqlite3

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from packages.platform.read_view import read_view
from .auth import SESSION_SECONDS

DEVICE_COOKIE = "__Host-kurisu_device"
LIFETIME = 30 * 86400
COOKIE_FORMAT = re.compile("[0-9a-f]{64}")


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def label(ua):
    os = next(
        (
            title
            for item, title in (
                ("Android", "Android"),
                ("iPhone", "iPhone"),
                ("iPad", "iPad"),
                ("Windows", "Windows"),
                ("Macintosh", "macOS"),
                ("Linux", "Linux"),
            )
            if item in ua
        ),
        "其他系统",
    )
    browser = next(
        (
            v
            for key, v in (
                ("Edg/", "Edge"),
                ("Firefox/", "Firefox"),
                ("Chrome/", "Chrome"),
                ("Safari/", "Safari"),
            )
            if key in ua
        ),
        "浏览器",
    )
    return f"{os} · {browser}"


class Devices:
    def __init__(self, root, config, settings, clock):
        self.folder = Path(root).absolute() / "secrets" / "kurisu-console"
        self.path = self.folder / "devices.sqlite"
        self.clock = clock
        self.challenge = secrets.token_bytes(32)
        self.scope = _hash(
            f"{config.public_url} {settings.bot_qq} {settings.owner_qq} {config.password_hash}"
        )
        if self.path.exists():
            with self.write() as c:
                c.execute("DELETE FROM devices WHERE scope<>?", (self.scope,))

    @contextmanager
    def write(self):
        if self.folder.parent.is_symlink() or self.folder.is_symlink() or self.path.is_symlink():
            raise HTTPException(503, "登录设备目录不可用。")
        self.folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=3)) as c, c:
            self.path.chmod(0o600)
            c.row_factory = sqlite3.Row
            c.execute("BEGIN IMMEDIATE")
            c.execute("""CREATE TABLE IF NOT EXISTS devices(
                id TEXT PRIMARY KEY,scope TEXT NOT NULL,validator TEXT UNIQUE,agent TEXT,
                created REAL,last_seen REAL,expires REAL)""")
            c.execute("DELETE FROM devices WHERE expires<=?", (self.clock(),))
            yield c

    def register(self, user_agent):
        token = secrets.token_hex(32)
        device = secrets.token_hex(12)
        now = self.clock()
        with self.write() as c:
            c.execute(
                "INSERT INTO devices VALUES(?,?,?,?,?,?,?)",
                (device, self.scope, _hash(token), label(user_agent[:1024]), now, now, now + LIFETIME),
            )
            c.execute(
                "DELETE FROM devices WHERE id IN (SELECT id FROM devices WHERE scope=? ORDER BY last_seen DESC,rowid DESC LIMIT -1 OFFSET 16)",
                (self.scope,),
            )
        return device, token, LIFETIME

    def proof(self, token):
        if token and COOKIE_FORMAT.fullmatch(token):
            return hmac.digest(self.challenge, token.encode(), "sha256").hex()

    def rotate(self, token, proof):
        expected = self.proof(token)
        if not expected or not proof.isascii() or not hmac.compare_digest(proof, expected):
            return
        with self.write() as c:
            row = c.execute(
                "SELECT id,expires FROM devices WHERE scope=? AND validator=?", (self.scope, _hash(token))
            ).fetchone()
            if not row:
                return
            replacement = secrets.token_hex(32)
            now = self.clock()
            c.execute(
                "UPDATE devices SET validator=?,last_seen=? WHERE id=?", (_hash(replacement), now, row["id"])
            )
            return row["id"], replacement, max(1, int(row["expires"] - now))

    def active(self, identifier):
        if not identifier:
            return True
        if not self.path.is_file() or self.path.is_symlink():
            return False
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=3)) as c:
            row = c.execute(
                "SELECT last_seen FROM devices WHERE id=? AND scope=? AND expires>?",
                (identifier, self.scope, self.clock()),
            ).fetchone()
        if row and not read_view.get() and row[0] < self.clock() - 300:
            with self.write() as c:
                c.execute(
                    "UPDATE devices SET last_seen=? WHERE id=? AND scope=?",
                    (self.clock(), identifier, self.scope),
                )
        return bool(row)

    def forget(self, token, identifier=""):
        if not identifier and not self.proof(token):
            return
        with self.write() as c:
            c.execute(
                "DELETE FROM devices WHERE scope=? AND (id=? OR validator=?)",
                (self.scope, identifier, _hash(token or "")),
            )

    def rows(self, current):
        if self.folder.parent.is_symlink() or self.folder.is_symlink() or self.path.is_symlink():
            raise HTTPException(503, "登录设备目录不可用。")
        if not self.path.is_file():
            return []
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=3)) as c:
            c.row_factory = sqlite3.Row
            return [
                dict(row, current=current == row["id"])
                for row in c.execute(
                    "SELECT id,agent,created,last_seen,expires FROM devices WHERE scope=? AND expires>? ORDER BY last_seen DESC",
                    (self.scope, self.clock()),
                )
            ]


def clear(response, name):
    response.delete_cookie(name, path="/", secure=True, httponly=True, samesite="strict")


def signed_in(sessions, session_cookie, device=None, forget=False):
    token, session = sessions.create(device[0] if device else "")
    response = JSONResponse({"authenticated": True, "csrf_token": session.csrf_token})
    response.set_cookie(
        session_cookie,
        token,
        max_age=SESSION_SECONDS,
        path="/",
        secure=True,
        httponly=True,
        samesite="strict",
    )
    if device:
        response.set_cookie(
            DEVICE_COOKIE,
            device[1],
            max_age=device[2],
            path="/",
            secure=True,
            httponly=True,
            samesite="strict",
        )
    elif forget:
        clear(response, DEVICE_COOKIE)
    return response


def install(app, devices, sessions, authenticated, session_cookie):
    base = "/api/workspace/devices"

    @app.post("/api/session/restore")
    async def restore(request: Request):
        result = devices.rotate(request.cookies.get(DEVICE_COOKIE), request.headers.get("x-csrf-token", ""))
        if not result:
            return JSONResponse({"authenticated": False})
        sessions.revoke(request.cookies.get(session_cookie))
        return signed_in(sessions, session_cookie, result)

    @app.get(base)
    def list_devices(session=Depends(authenticated)):
        return dict(devices=devices.rows(session.device), remembered=bool(session.device))

    @app.post(base + "/revoke")
    async def revoke(body: dict, session=Depends(authenticated)):
        key = body.get("device")
        if (
            set(body) != {"device", "confirmed"}
            or body["confirmed"] is not True
            or not isinstance(key, str)
            or key != "all"
            and not re.fullmatch("[0-9a-f]{24}", key)
        ):
            raise HTTPException(422, "请核对登录设备。")
        with devices.write() as c:
            if key == "all":
                c.execute("DELETE FROM devices WHERE scope=?", (devices.scope,))
            elif not c.execute("DELETE FROM devices WHERE id=? AND scope=?", (key, devices.scope)).rowcount:
                raise HTTPException(409, "设备已退出，请刷新。")
        sessions.invalidate(key)
        current = key == "all" or key == session.device
        response = JSONResponse({"signed_out": current})
        if current:
            clear(response, session_cookie)
            clear(response, DEVICE_COOKIE)
        return response
