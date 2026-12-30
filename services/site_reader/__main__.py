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
from playwright.async_api import async_playwright, TimeoutError as BrowserTimeout

from packages.core.site_reader import KEY, TARGETS
from . import academic, qr
from .callback import ReturnToHub
from .portal import Shape
from .hub import SCHEDULE, Rejected, address, browser, inspect_page, replay


class Vault:
    def __init__(self, path, key):
        self.path = path
        self.box = Fernet(key)
        self._scope_key = hmac.digest(key, b"kurisu.hub.scope.v1", "sha256")

    def fingerprint(self, scope, *parts):
        data = json.dumps([scope, *parts], ensure_ascii=False, separators=(",", ":"))
        return hmac.digest(self._scope_key, data.encode(), "sha256").hex()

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
        self.portal = None
        self.finished = set()
        self.instance = None
        self.targets = tuple(TARGETS)
        self.shape = Shape()
        self.callback = ReturnToHub()

    async def close(self):
        login = self.login
        self.login = None
        self.bound = None
        self.ctx = self.page = self.portal = None
        if login:
            await login.__aexit__(None, None, None)

    async def start(self, d):
        if (
            d.get("targets") not in (list(TARGETS), ["exam"])
            or d.get("approved") is not True
            or not KEY.fullmatch(d.get("flow", ""))
        ):
            raise Rejected("blocked")
        instance = d.get("instance", "")
        if self.login:
            # Only the private admin socket supplies the application generation.
            # After restart the previous in-memory session is no longer usable.
            if not KEY.fullmatch(instance) or instance == self.instance:
                raise Rejected("busy")
            await self.close()
        self.targets = tuple(d["targets"])
        self.instance = instance
        self.bound = (d["scope"], d["session"], d["flow"])
        self.until = time.monotonic() + 600
        self.login = browser(self.pw)
        self.portal = None
        self.finished = set()
        started = time.monotonic()
        try:
            self.ctx, self.page, self.observed, _ = await self.login.__aenter__()
            try:
                await qr.open_page(self.page)
            except (BrowserTimeout, TimeoutError):
                # The initial QR has never been exposed. Retry only that read;
                # never refresh a visible code or repeat a verification.
                remaining = 37 - (time.monotonic() - started)
                if remaining < 6:
                    raise
                async with asyncio.timeout(remaining):
                    await qr.open_page(self.page)
            result = await qr.status(self.page)
            self.callback = ReturnToHub()
            self.shape = Shape()
            if self.ctx is not None:
                self.callback.observe(self.page)
                self.shape.observe(self.page)
            return result
        except BaseException:
            await self.close()
            raise

    async def prepare(self, d):
        target = d.get("target")
        if not self.portal or target not in self.targets or target in self.finished:
            raise Rejected("closed")
        if not KEY.fullmatch(d.get("account", "")):
            raise Rejected("blocked")
        # Begin from the signed-in portal on each attempt. Never send the
        # browser an arbitrary navigation target, key, click or text.
        before = list(self.ctx.pages)
        try:
            if self.page.url != self.portal:
                await self.page.goto(self.portal, wait_until="domcontentloaded", timeout=9000)
            if self.page.url != self.portal:
                raise Rejected("changed")
            qr.eligible_url(self.page.url)
            self.shape.targets[target] = "menu"
            await self.shape.portal(self.page)
            student = await qr.subject(self.page)
            try:
                page = await qr.destination(self.ctx, self.page, target)
            except Rejected as exc:
                if (
                    target == "notice"
                    and exc.args == ("page",)
                    and self.shape.info.get("matches")
                    and not self.shape.info["matches"].get("notice")
                ):
                    raise Rejected("no_notice") from None
                raise
            if not student and self.page.url == self.portal:
                student = await qr.subject(self.page)
            return await self.save(page, d, student)
        finally:
            for opened in list(self.ctx.pages):
                if opened not in before:
                    with contextlib.suppress(Exception):
                        await opened.close()

    async def save(self, page, d, student):
        target, scope = d["target"], d["scope"]
        self.shape.targets[target] = "address"
        url = page.url
        base = url.split("#", 1)[0]
        host = qr.eligible_url(url)
        if base not in self.observed:
            raise Rejected("page")
        self.shape.targets[target] = "session"
        cookies = [
            item
            for item in (await self.ctx.cookies([url]))
            if item["domain"].lstrip(".") == host
            and item["name"].lower() not in ("password", "pass", "username")
        ]
        if not cookies:
            raise Rejected("page")
        self.shape.targets[target] = "table"
        await academic.load(page, target)
        if academic.view(page.url, "timetable"):
            await page.locator(".el-table__body-wrapper tbody tr:visible").first.wait_for(timeout=6500)
        elif not academic.view(page.url, "exam"):
            await page.wait_for_selector("table tr", timeout=5500)
        subject = await qr.subject(page)
        if student and subject and subject != student:
            raise Rejected("changed")
        identity = student or subject
        marker = self.vault.fingerprint(scope, identity) if identity else ""
        selected = await qr.filters(page)
        selection = self.vault.fingerprint(scope, target, url, selected)
        candidates = []
        if marker:
            for old in d.get("candidates", []):
                try:
                    prior = self.vault.get(scope, old)
                except Rejected as exc:
                    if exc.args[0] != "expired":
                        raise
                    continue
                if (
                    prior["target"] == target
                    and prior.get("subject") == marker
                    and prior.get("selection") == selection
                ):
                    candidates.append(prior)
        same = candidates[0] if len(candidates) == 1 else None
        record = dict(
            scope=scope,
            account=d["account"],
            target=target,
            subject=marker,
            selection=selection,
            salt=same["salt"] if same else secrets.token_hex(32),
            state={"cookies": cookies, "origins": []},
            url=url,
            host=host,
            allowed=sorted(u for u in self.observed if address(u).netloc == host),
        )
        archive = d.get("archive") is True
        archive_rows = [] if archive and target == "credit" else None
        try:
            self.shape.targets[target] = "fields"
            before = await inspect_page(
                page, target, bytes.fromhex(record["salt"]), False, credit_rows=archive_rows
            )
            if page.url != url or await qr.filters(page) != selected:
                raise Rejected("changed")
            # Async data reads may only have completed while inspecting the live table.
            record["allowed"] = sorted(u for u in self.observed if address(u).netloc == host)
            self.shape.targets[target] = "replay"
            if archive and target in SCHEDULE:
                archive_rows = await replay(self.pw, record, include_day=True)
                # Only replay can attest the daily request. Compare the original
                # table evidence exactly, before adding that separate date.
                after = (
                    [dict(row, date="") for row in archive_rows] if target == "timetable" else archive_rows
                )
            else:
                after = await replay(self.pw, record)
            self.shape.targets[target] = "compare"
            if before != after:
                raise Rejected("changed")
        except Exception:
            raise Rejected("page") from None
        if time.monotonic() >= self.until:
            raise Rejected("closed")
        self.vault.save(record)
        self.shape.targets[target] = "ok"
        self.finished.add(target)
        result = {"count": len(before), "renew": same["account"] if same else ""}
        if archive_rows is not None:
            result["archive_rows"] = archive_rows
        return result

    async def handle(self, d, admin):
        if admin and d == {"action": "layout"}:
            return self.shape.report()
        if admin and d == {"action": "diagnosis"}:
            return {
                "stage": self.callback.stage,
                "failure": self.callback.failed,
                "recovery": self.callback.recovered,
                "open": self.login is not None,
            }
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
            return {"rows": await replay(self.pw, record, local=local, include_day=True)}
        act = d["action"]
        if act == "revoke":
            self.vault.revoke(scope, d["account"])
            return {}
        if act == "check":
            record = self.vault.get(scope, d["account"])
            target = record["target"]
            if target in SCHEDULE:
                data = await replay(self.pw, record, include_day=True)
                rows = [row["title"] + (" · " + row["text"] if row["text"] else "") for row in data]
            else:
                rows = data = await replay(self.pw, record, local=True)
            result = dict(at=time.time(), count=len(rows), rows=rows)
            if d.get("archive") is True and (target in SCHEDULE or target == "credit"):
                result["archive_rows"] = data
            return result
        if self.login and time.monotonic() >= self.until:
            await self.close()
        if act == "start":
            return await self.start(d)
        if self.bound != (scope, d["session"], d.get("flow")) or not self.login:
            raise Rejected("closed")
        if act == "close":
            await self.close()
            return {}
        if act == "refresh":
            if d.get("targets") != list(self.targets):
                raise Rejected("blocked")
            await self.close()
            return await self.start({**d, "flow": d["next_flow"]})
        if self.page.is_closed():
            await self.close()
            raise Rejected("closed")
        if act == "poll":
            state = await self.callback.poll(self.page)
            if state["phase"] == "verified" and self.portal is None:
                qr.eligible_url(self.page.url)
                self.portal = self.page.url
            return state
        if act == "verify":
            return await self.prepare(d)
        raise Rejected("blocked")

    async def serve(self, reader, writer, admin):
        try:
            async with asyncio.timeout(43):
                request = json.loads(await asyncio.wait_for(reader.readline(), 2))
                async with self.lock:
                    result = await self.handle(request, admin)
        except Rejected as exc:
            code = exc.args[0]
            if admin and isinstance(request, dict) and request.get("action") == "verify" and code == "page":
                stage = self.shape.targets.get(request.get("target"))
                if stage in {"menu", "address", "session", "fields", "replay", "compare"}:
                    code = "column_" + stage
            result = {"error": code}
        except BrowserTimeout:
            result = {
                "error": "column_timeout"
                if admin and isinstance(request, dict) and request.get("action") == "verify"
                else "network"
            }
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
