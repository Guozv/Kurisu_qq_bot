"""Dedicated control/read Unix sockets. Never process arbitrary browser commands."""

import asyncio
import base64
import contextlib
import hmac
import json
import logging
import os
from pathlib import Path
import secrets
import time

from cryptography.fernet import Fernet, InvalidToken
from playwright.async_api import async_playwright

from packages.core.xhs_url import resolve
from . import ERRORS, KEY, Rejected
from .browser import browser, minimal_state, phase, replay
from .network import SETTINGS


def handle(value):
    if not isinstance(value, str) or not KEY.fullmatch(value):
        raise Rejected("blocked")
    return value


class Vault:
    def __init__(self, path, key):
        self.path = path
        self.box = Fernet(key)
        self.scope_key = hmac.digest(key, b"kurisu.xhs.subject.v1", "sha256")

    def fingerprint(self, subject):
        return hmac.digest(self.scope_key, subject.encode(), "sha256").hex()

    def save(self, state, subject):
        credential = secrets.token_hex(16)
        record = dict(credential=credential, state=state, subject=self.fingerprint(subject))
        encrypted = self.box.encrypt(json.dumps(record).encode())
        path = self.path / credential
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as out:
                out.write(encrypted)
                out.flush()
                os.fsync(out.fileno())
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return credential

    def get(self, credential):
        path = self.path / handle(credential)
        if path.is_symlink():
            raise Rejected("blocked")
        try:
            record = json.loads(self.box.decrypt(path.read_bytes()))
        except (FileNotFoundError, InvalidToken):
            raise Rejected("expired") from None
        if record["credential"] != credential:
            raise Rejected("blocked")
        return record

    def revoke(self, credential):
        (self.path / handle(credential)).unlink(missing_ok=True)


def fields(request, *expected):
    if request.keys() != {"op", *expected}:
        raise Rejected("blocked")


def sanitized(data, record, *, images):
    """Keep the extractor's public schema only. Never carry login state in a read response."""
    status = data.get("status")
    if status != "ok":
        if status == "login":
            status = "expired"
        return {"status": status if status in ERRORS else "unavailable"}
    result = {key: data[key] for key in ("title", "author", "published", "text", "truncated", "video")}
    if not all(isinstance(result[k], str) for k in ("title", "author", "published", "text")):
        raise Rejected("changed")
    if not all(type(result[k]) is bool for k in ("truncated", "video")):
        raise Rejected("changed")
    comments = []
    for row in data["comments"][:30]:
        if (
            not isinstance(row["text"], str)
            or type(row["likes"]) is not int
            or type(row["reply"]) is not bool
            or type(row["author"]) is not bool
        ):
            raise Rejected("changed")
        comments.append({k: row[k] for k in ("text", "likes", "author", "reply")})
    result["comments"] = comments
    result["images"] = data["images"][:4] if images else []
    if not isinstance(result["images"], list) or sum(map(len, result["images"])) > 3 << 20:
        raise Rejected("changed")
    for item in result["images"]:
        if not isinstance(item, str):
            raise Rejected("changed")
        raw = base64.b64decode(item, validate=True)
        if not raw.startswith(b"\xff\xd8\xff") or not raw.endswith(b"\xff\xd9"):
            raise Rejected("changed")
    public = json.dumps(result, ensure_ascii=False)
    private = [record["credential"], *(c["value"] for c in record["state"]["cookies"])]
    if any(len(v) >= 8 and v in public for v in private):
        raise Rejected("blocked")
    return dict(result, status="ok")


class Service:
    def __init__(self, pw, vault, token):
        self.pw, self.vault, self.token = pw, vault, token
        self.lock = asyncio.Lock()
        self.flow = self.login = self.terminal = None
        self.until = 0

    async def finish(self, result=None):
        login, self.login = self.login, None
        self.ctx = self.page = self.boundary = None
        self.terminal = result
        if result is None:
            self.flow = None
        if login:
            await login.__aexit__(None, None, None)
        return result

    async def scan(self, opening):
        if self.terminal:
            return self.terminal
        try:
            if opening:
                manager = browser(self.pw)
                self.ctx, self.page, self.boundary = await manager.__aenter__()
                self.login = manager
            result = await phase(self.page, self.boundary, opening=opening)
            if result["phase"] == "expired":
                return await self.finish(result)
            if result["phase"] == "verified":
                subject = self.boundary.subject
                state = await minimal_state(self.ctx, self.boundary.origin)
                self.boundary.check()
                await replay(self.pw, state, expected=lambda current: current == subject)
                self.boundary.check()
                # Close the interactive browser before committing the new grant.
                # No awaits between the disk write and the repeatable poll result.
                await self.finish({"phase": "closed"})
                if time.monotonic() >= self.until:
                    raise Rejected("closed")
                credential = self.vault.save(state, subject)
                self.terminal = dict(phase="verified", credential=credential)
                return self.terminal
            return result
        except Rejected as exc:
            if exc.args[0] in {"challenge", "expired"}:
                return await self.finish({"phase": exc.args[0]})
            await self.finish()
            raise
        except BaseException:
            await self.finish()
            raise

    async def handle(self, request, admin):
        if not isinstance(request, dict):
            raise Rejected("blocked")
        op = request.get("op")
        if not admin:
            token = request.get("token")
            if (
                op != "read"
                or not self.token
                or not isinstance(token, str)
                or not hmac.compare_digest(token.encode(), self.token.encode())
            ):
                raise Rejected("blocked")
            request = {k: v for k, v in request.items() if k != "token"}
        if self.flow and time.monotonic() >= self.until:
            await self.finish()
        if op in {"read", "check", "revoke"}:
            if op == "read":
                fields(request, "credential", "url", "images")
                if type(request["images"]) is not bool:
                    raise Rejected("blocked")
            else:
                fields(request, "credential")
            credential = handle(request["credential"])
            if op == "revoke":
                self.vault.revoke(credential)
                if self.terminal and self.terminal.get("credential") == credential:
                    await self.finish()
                return {"ok": True}
            record = self.vault.get(credential)

            def expected(subject):
                return hmac.compare_digest(self.vault.fingerprint(subject), record["subject"])

            if op == "check":
                return await replay(self.pw, record["state"], expected=expected)
            try:
                note = await resolve(request["url"], SETTINGS)
            except ValueError:
                raise Rejected("blocked") from None
            data = await replay(
                self.pw,
                record["state"],
                note=note,
                images=request["images"],
                expected=expected,
            )
            return sanitized(data, record, images=request["images"])
        opening = op in {"start", "refresh"}
        if opening:
            fields(request, "approved", "flow")
            if request["approved"] is not True:
                raise Rejected("blocked")
        elif op in {"close", "poll"}:
            fields(request, "flow")
        else:
            raise Rejected("blocked")
        flow = handle(request["flow"])
        if op == "start":
            if self.flow:
                raise Rejected("busy")
            self.flow, self.until = flow, time.monotonic() + 600
        elif flow != self.flow:
            raise Rejected("closed")
        elif op == "close":
            await self.finish()
            return {"ok": True}
        elif op == "refresh":
            if self.terminal and self.terminal["phase"] == "verified":
                raise Rejected("closed")
            await self.finish()
            self.flow = flow  # Refresh never extends the original ten-minute deadline.
        async with asyncio.timeout(max(0, self.until - time.monotonic())):
            return await self.scan(opening)

    async def serve(self, reader, writer, admin):
        try:
            async with asyncio.timeout(44):
                request = json.loads(await asyncio.wait_for(reader.readline(), 2))
                async with self.lock:
                    result = await self.handle(request, admin)
                payload = json.dumps(result, ensure_ascii=False).encode()
                if len(payload) >= 6 << 20:
                    raise Rejected("unavailable")
        except Rejected as exc:
            code = exc.args[0]
            payload = json.dumps({"error": code if code in ERRORS else "unavailable"}).encode()
        except Exception:
            payload = b'{"error":"unavailable"}'
        try:
            writer.write(payload + b"\n")
            await asyncio.wait_for(writer.drain(), 4)
        except (OSError, TimeoutError):
            pass
        finally:
            writer.close()


async def run():
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    for name in ("DEBUG", "PWDEBUG", "NODE_DEBUG"):
        os.environ.pop(name, None)
    vault = Vault(Path("/vault"), Path("/keys/reader").read_bytes())
    token = Path("/keys/client").read_text().strip()
    if len(token) != 44:
        raise ValueError("Invalid client key")
    async with async_playwright() as pw, contextlib.AsyncExitStack() as stack:
        service = Service(pw, vault, token)
        for path, admin in [(Path("/control/admin.sock"), True), (Path("/read/read.sock"), False)]:
            if path.is_socket():
                path.unlink()
            server = await asyncio.start_unix_server(
                lambda r, w, a=admin: service.serve(r, w, a), path=str(path), limit=8192
            )
            await stack.enter_async_context(server)
        try:
            while True:
                await asyncio.sleep(1)
                async with service.lock:
                    if service.flow and time.monotonic() >= service.until:
                        await service.finish()
        finally:
            await service.finish()


if __name__ == "__main__":
    asyncio.run(run())
