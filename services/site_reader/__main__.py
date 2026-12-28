"""Run inside the dedicated reader container. No HTTP port, shared app DB, or model access."""

import asyncio
import contextlib
import hmac
import json
import os
from pathlib import Path
import secrets
import time

from cryptography.fernet import Fernet
from playwright.async_api import async_playwright

from packages.core.site_reader import KEY, TARGETS
from .hub import APP, HEIGHT, SSO, WIDTH, HOME, Rejected, address, browser, inspect_page, replay


class Vault:
    def __init__(self, path, key):
        self.path = path
        self.box = Fernet(key)

    def get(self, scope, account):
        if not KEY.fullmatch(account):
            raise Rejected("blocked")
        try:
            value = json.loads(self.box.decrypt((self.path / account).read_bytes()))
        except FileNotFoundError:
            raise Rejected("expired") from None
        if value["scope"] != scope or value["account"] != account:
            raise Rejected("blocked")
        return value

    def save(self, record):
        if not KEY.fullmatch(record["account"]):
            raise Rejected("blocked")
        path = self.path / record["account"]
        sealed = self.box.encrypt(json.dumps(record).encode())
        with path.open("xb") as out:
            out.write(sealed)

    def revoke(self, scope, account):
        try:
            self.get(scope, account)
        except Rejected as exc:
            if exc.args[0] == "expired":
                return
            raise
        (self.path / account).unlink()


class Service:
    def __init__(self, pw, vault, token):
        self.pw = pw
        self.vault = vault
        self.token = token
        self.lock = asyncio.Lock()
        self.login = None
        self.until = 0
        self.bound = None

    async def close(self):
        login = self.login
        self.login = None
        self.bound = None
        if login:
            await login.__aexit__(None, None, None)

    async def start(self, d):
        if self.login:
            raise Rejected("busy")
        if d["target"] not in TARGETS or d["approved"] is not True:
            raise Rejected("blocked")
        self.bound = (d["scope"], d["session"])
        self.target = d["target"]
        self.until = time.monotonic() + 600
        self.login = browser(self.pw)
        try:
            self.ctx, page, self.observed, _ = await self.login.__aenter__()
            response = await page.goto(HOME + "login", wait_until="domcontentloaded", timeout=15000)
            if not response or not response.ok or address(page.url).netloc not in APP | SSO:
                raise Rejected("network")
        except BaseException:
            await self.close()
            raise

    async def save(self, page, d):
        if self.target != d["target"] or d["approved"] is not True:
            raise Rejected("blocked")
        url = page.url
        base = url.split("#", 1)[0]
        host = address(url).netloc
        if base not in self.observed or host not in APP:
            raise Rejected("page")
        cookies = [
            item
            for item in (await self.ctx.cookies([url]))
            if item["domain"].lstrip(".") == host
            and item["name"].lower() not in ("password", "pass", "username")
        ]
        if not cookies:
            raise Rejected("page")
        record = dict(
            scope=d["scope"],
            account=d["account"],
            target=self.target,
            salt=secrets.token_hex(32),
            state={"cookies": cookies, "origins": []},
            url=url,
            host=host,
            allowed=sorted(u for u in self.observed if address(u).netloc == host),
        )
        try:
            before = await inspect_page(page, self.target, bytes.fromhex(record["salt"]), False)
            after = await replay(self.pw, record)
            if before != after:
                raise Rejected("page")
        except Exception:
            raise Rejected("page") from None
        await self.close()
        self.vault.save(record)
        return {"count": len(before)}

    async def handle(self, d, admin):
        scope = d["scope"]
        if not admin:
            if not self.token or not hmac.compare_digest(d.get("token", ""), self.token):
                raise Rejected("blocked")
            record = self.vault.get(scope, d["account"])
            if d["target"] != record["target"]:
                raise Rejected("blocked")
            local = d.get("local") is True
            if local and record["target"] not in ("grade", "credit"):
                raise Rejected("blocked")
            return {"rows": await replay(self.pw, record, local=local)}
        act = d["action"]
        if act == "revoke":
            self.vault.revoke(scope, d["account"])
            return {}
        if act == "check":
            rows = await replay(self.pw, self.vault.get(scope, d["account"]), local=True)
            return dict(at=time.time(), count=len(rows), rows=rows)
        if self.login and time.monotonic() > self.until:
            await self.close()
        if act == "start":
            await self.start(d)
        if self.bound != (scope, d["session"]) or not self.login:
            raise Rejected("closed")
        if act == "close":
            await self.close()
            return {}
        if not self.ctx.pages:
            await self.close()
            raise Rejected("closed")
        page = self.ctx.pages[-1]
        origin = address(page.url).netloc
        if act == "save":
            return await self.save(page, d)
        if (
            act == "click"
            and type(d["x"]) is int
            and type(d["y"]) is int
            and 0 <= d["x"] < WIDTH
            and 0 <= d["y"] < HEIGHT
        ):
            await page.mouse.click(d["x"], d["y"])
        elif act == "wheel" and d["delta"] in (-450, 450):
            await page.mouse.wheel(0, d["delta"])
        elif act == "type" and origin in SSO and isinstance(d["text"], str) and 0 < len(d["text"]) <= 256:
            await page.keyboard.insert_text(d["text"])
        elif act == "key" and d["key"] in ("Enter", "Tab", "Backspace", "Control+A", "Escape"):
            await page.keyboard.press(d["key"])
        elif act in ("start", "screen"):
            import base64

            frame = await page.screenshot(
                type="jpeg", quality=77, timeout=3500, mask=[page.locator("input[type=password]")]
            )
            return dict(origin=origin, frame=base64.b64encode(frame).decode())
        else:
            raise Rejected("blocked")
        return {}

    async def serve(self, reader, writer, admin):
        try:
            async with asyncio.timeout(43):
                request = json.loads(await asyncio.wait_for(reader.readline(), 2))
                async with self.lock:
                    result = await self.handle(request, admin)
        except Rejected as exc:
            result = {"error": exc.args[0]}
        except Exception:
            result = {"error": "network"}
        try:
            writer.write(json.dumps(result, ensure_ascii=False).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()


async def run():
    os.umask(0o077)
    vault = Vault(Path("/vault"), Path("/keys/reader").read_bytes())
    token = Path("/keys/client").read_text().strip()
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
                await asyncio.sleep(5)
                async with service.lock:
                    if service.login and time.monotonic() > service.until:
                        await service.close()
        finally:
            await service.close()


if __name__ == "__main__":
    asyncio.run(run())
