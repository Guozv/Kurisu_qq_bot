"""Chromium has no direct network. Every response comes through this fixed policy."""

import asyncio
import json
import re
from contextlib import AsyncExitStack
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx

from packages.core.link_reader import LinkReader, _body
from packages.core.xhs_url import ORIGIN, REDNOTE, _DirectClient, _fetching, note_id, same_note_redirect
from . import Rejected

SETTINGS = SimpleNamespace(network_fake_ip_ranges="198.18.0.0/15,fdfe:dcba:9876::/48")
ME = "/api/sns/web/v2/user/me"
CREATE = "/api/sns/web/v1/login/qrcode/create"
POLL = "/api/sns/web/v1/login/qrcode/status"
COMMENTS = {"/api/sns/web/v2/comment/page", "/api/sns/web/v2/comment/sub/page"}
CONFIG = "/api/sns/web/v1/system/config"
STARTUP = {
    CREATE,
    "/api/sns/web/v1/login/activate",
    "/api/sns/web/v1/config",
    "/api/redcaptcha/v2/getconfig",
}
SECURITY = {"/api/p/pj", "/api/sec/v1/scripting", "/api/sec/v1/sbtsource"}
STATIC = {"fe-static.xhscdn.com", "fe-s10.rednotecdn.com"}
ASSET = re.compile(r"/(?:formula-static/xhs-pc-web/|as/v1/)[a-zA-Z0-9_./-]+\.(?:js|css|woff2?)")
REQUEST_HEADERS = {
    "user-agent",
    "accept",
    "accept-language",
    "content-type",
    "origin",
    "cookie",
    "sec-fetch-dest",
    "sec-fetch-site",
    "sec-fetch-mode",
    "sec-ch-ua",
    "sec-ch-ua-mobile",
    "sec-ch-ua-platform",
    "access-control-request-headers",
    "access-control-request-method",
    "x-s",
    "x-t",
    "x-s-common",
    "x-b3-traceid",
    "x-xray-traceid",
}
RESPONSE_HEADERS = {
    "content-type",
    "content-security-policy",
    "x-content-type-options",
    "access-control-allow-origin",
    "access-control-allow-credentials",
    "access-control-allow-methods",
    "access-control-allow-headers",
    "access-control-expose-headers",
    "cross-origin-resource-policy",
}


def identity(data):
    """Require a successful first-party account response and an explicit non-guest identity."""
    if not isinstance(data, dict) or data.get("success") is not True or data.get("code") != 0:
        return ""
    user = data.get("data")
    if not isinstance(user, dict) or user.get("guest") not in (False, 0):
        return ""
    identifier = user.get("user_id") or user.get("userId")
    if isinstance(identifier, str) and re.fullmatch(r"[0-9a-f]{24}", identifier) and identifier != "0" * 24:
        return identifier
    return ""


class Boundary:
    """A single fresh browser for login, identity replay, or one note. No generic proxy."""

    def __init__(self, stack: AsyncExitStack, *, login=False, note=""):
        self.stack = stack
        self.login = login
        self.note = note
        self.document = note or ORIGIN + ("/login" if login else "/explore")
        self.redirect = ""
        self.subject = ""
        self.qr_created = False
        self.qr_shown = False
        self.failure = ""
        self.ready = asyncio.Event()
        self.requests = 360
        self.remaining = 36 << 20
        self.hosts = {}
        self.locks = {}

    def reject(self, reason):
        if not self.failure:
            self.failure = reason
        self.ready.set()

    def check(self):
        if self.failure:
            raise Rejected(self.failure)

    @property
    def origin(self):
        return REDNOTE if self.document.startswith(REDNOTE + "/") else ORIGIN

    def allowed(self, req, url):
        """Permit only browser-generated QR operations, or GETs bound to the current document."""
        kind, method = req.resource_type, req.method
        if url.scheme != "https" or url.userinfo or url.port or url.fragment or len(req.url) > 4096:
            return False
        if kind == "document":
            if method != "GET" or req.frame.parent_frame is not None:
                return False
            return req.url == self.document or (
                self.login and self.qr_created and req.url == self.origin + "/explore"
            )
        path = url.raw_path.partition(b"?")[0].decode("ascii")
        if kind in {"script", "stylesheet", "font"} and url.host in STATIC:
            return method == "GET" and bool(ASSET.fullmatch(path)) and ".." not in path
        if url.host in {"as.xiaohongshu.com", "as.rednote.com"}:
            if kind == "script" and method == "GET" and path == "/api/sec/v1/ds":
                return True
            return self.login and kind in {"fetch", "xhr"} and method == "POST" and path in SECURITY
        if kind not in {"fetch", "xhr"} or url.host != "edith." + self.origin.removeprefix("https://www."):
            return False
        if method == "GET":
            if path in {ME, CONFIG}:
                return not url.query
            if self.note and path in COMMENTS:
                params = parse_qs(url.query.decode("ascii"), keep_blank_values=True, max_num_fields=15)
                return params.get("note_id") == [note_id(self.note)]
            return self.login and path == POLL and self.qr_created
        return self.login and method == "POST" and path in STARTUP and not url.query

    def redirect_to(self, location):
        """Never give Chromium an HTTP redirect. It may skip routing on the next hop."""
        if location.startswith("/") and not location.startswith("//"):
            location = self.origin + location
        if location == self.document:
            raise Rejected("changed")
        if self.note:
            if same_note_redirect(self.document, location):
                return location
        elif self.origin == ORIGIN and location == self.document.replace(ORIGIN, REDNOTE, 1):
            return location
        if location.partition("?")[0] in {ORIGIN + "/login", REDNOTE + "/login"}:
            raise Rejected("expired")
        raise Rejected("challenge" if self.login else "restricted")

    async def transport(self, host):
        # Pin a public address once per host. Never pool TLS connections across
        # origins even when the CDN gives them the same IP address.
        async with self.locks.setdefault(host, asyncio.Lock()):
            if host not in self.hosts:
                transport = await self.stack.enter_async_context(httpx.AsyncHTTPTransport(trust_env=False))
                client = _DirectClient(transport)
                addresses = await LinkReader(SETTINGS)._resolve(client, host, 443)
                self.hosts[host] = (client, addresses[0])
            return self.hosts[host]

    async def fetch(self, req, url):
        headers = {k: v for k, v in (await req.all_headers()).items() if k in REQUEST_HEADERS}
        if url.host in STATIC:
            headers.pop("cookie", None)
        headers.update({"host": url.host, "accept-encoding": "identity", "referer": self.origin + "/"})
        payload = req.post_data_buffer or b""
        if len(payload) > 65536 or (payload and req.method != "POST"):
            raise Rejected("blocked")
        quiet = _fetching.set(True)
        try:
            client, address = await self.transport(url.host)
            request = httpx.Request(
                req.method,
                url.copy_with(host=address),
                headers=headers,
                content=payload,
                extensions={"sni_hostname": url.host},
            )
            res = await client.send(request, stream=True)
            try:
                limit = min(6 << 20, self.remaining)
                if limit <= 0:
                    raise Rejected("unavailable")
                body = await _body(res, limit)
                self.remaining -= len(body)
                return res.status_code, res.headers, body
            finally:
                await res.aclose()
        finally:
            _fetching.reset(quiet)

    def observe(self, path, status, body):
        if status in {403, 429, 451, 461, 471}:
            raise Rejected("challenge")
        if status == 401:
            raise Rejected("expired")
        if path not in {ME, CREATE, POLL}:
            return
        if status != 200 or len(body) > 256 * 1024:
            raise Rejected("unavailable")
        obj = json.loads(body)
        if path == ME:
            subject = identity(obj)
            if subject:
                if self.subject and subject != self.subject:
                    raise Rejected("changed")
                self.subject = subject
                self.ready.set()
            elif not self.login or self.subject:
                raise Rejected("expired")
        elif path == CREATE:
            if self.qr_created or obj.get("success") is not True or obj.get("code") != 0:
                raise Rejected("challenge")
            self.qr_created = True

    async def guard(self, route):
        req = route.request
        important = req.resource_type in {"document", "xhr", "fetch"}
        try:
            url = httpx.URL(req.url)
            self.requests -= 1
            if self.failure or self.requests < 0 or not self.allowed(req, url):
                if req.resource_type == "document":
                    path = url.path
                    if path.startswith("/login"):
                        self.reject("expired")
                    else:
                        self.reject("challenge" if self.login else "restricted")
                await route.abort()
                return
            async with asyncio.timeout(10):
                status, headers, body = await self.fetch(req, url)
            output = {k: v for k, v in headers.items() if k in RESPONSE_HEADERS}
            if url.host not in STATIC:
                cookies = headers.get_list("set-cookie")
                if cookies:
                    output["set-cookie"] = "\n".join(cookies)
            if important:
                self.observe(url.path, status, body)
            if 300 <= status < 400:
                if req.resource_type != "document" or req.url != self.document:
                    raise Rejected("blocked")
                self.redirect = self.redirect_to(headers.get("location", ""))
                # The browser starts a separate, fully checked navigation.
                status, body = 200, b""
                output["content-type"] = "text/html"
            if req.resource_type == "document" and (
                status != 200 or output.get("content-type", "").split(";")[0].lower() != "text/html"
            ):
                raise Rejected("unavailable")
            await route.fulfill(status=status, headers=output, body=body)
            return
        except Rejected as exc:
            if important:
                self.reject(exc.args[0])
        except Exception:
            if important:
                self.reject("unavailable")
        try:
            await route.abort()
        except Exception:
            pass  # The owning page may already have closed.
