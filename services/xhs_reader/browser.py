"""Only the official login QR bitmap, or sanitized verified note fields, leave this browser."""

import asyncio
import base64
import io
import os
import re
from contextlib import AsyncExitStack, asynccontextmanager

from PIL import Image

from packages.core.xhs_url import same_note_redirect
from . import Rejected
from .network import Boundary, SETTINGS

EXTRA = re.compile(
    r"安全验证|安全校验|请完成验证|滑块|风险验证|访问异常|验证身份|二次验证|操作频繁|访问频繁|网络环境存在风险"
    r"|security check|verify your identity|captcha|unusual activity",
    re.I,
)
EXPIRED = re.compile(r"二维码.{0,10}(?:失效|过期|超时)|扫码超时|登录取消|已取消|QR code.{0,10}expired", re.I)
SCANNED = re.compile(r"扫码成功|已扫码|手机上确认|等待确认|已扫描|scanned|confirm on your phone", re.I)
LOGIN_COOKIES = {"web_session", "a1", "webId", "gid", "websectiga", "sec_poison_id"}


def qr_png(value):
    """Decode only a square bitmap from the fixed QR element and strip metadata."""
    if not isinstance(value, str) or len(value) > 180000 or not value.startswith("data:image/png;base64,"):
        raise Rejected("changed")
    try:
        raw = base64.b64decode(value.split(",", 1)[1], validate=True)
        with Image.open(io.BytesIO(raw), formats=["PNG"]) as image:
            if image.width != image.height or not 96 <= image.width <= 768 or image.is_animated:
                raise Rejected("changed")
            clean = image.convert("RGB")
            clean.info.clear()
            out = io.BytesIO()
            clean.save(out, format="PNG")
            if out.tell() > 130000:
                raise Rejected("changed")
            return base64.b64encode(out.getvalue()).decode("ascii")
    except (ValueError, OSError, Image.DecompressionBombError):
        raise Rejected("changed") from None


async def minimal_state(context, origin):
    base = origin.removeprefix("https://www.")
    allowed = {base, "www." + base, "edith." + base}
    cookies = []
    for item in await context.cookies([origin + "/", "https://edith." + base + "/"]):
        if (
            item["name"] in LOGIN_COOKIES
            and item["domain"].lstrip(".") in allowed
            and item["path"] == "/"
            and item["value"]
            and len(item["value"]) <= 4096
        ):
            cookie = {
                k: item[k] for k in ("name", "value", "domain", "path", "expires", "httpOnly", "sameSite")
            }
            cookies.append(dict(cookie, secure=True))
    if not any(item["name"] == "web_session" for item in cookies):
        raise Rejected("expired")
    return {"cookies": cookies, "origins": []}


@asynccontextmanager
async def browser(pw, *, state=None, note=""):
    # Unrouted traffic (including IP literals and browser-initiated redirects)
    # hits a closed loopback port. Only Boundary.guard has network access.
    async with AsyncExitStack() as stack:
        boundary = Boundary(stack, login=state is None, note=note)
        proc = await pw.chromium.launch(
            headless=True,
            env={
                k: os.environ[k] for k in ("PATH", "LANG", "TZ", "LD_LIBRARY_PATH", "HOME") if k in os.environ
            },
            args=[
                "--proxy-server=http://127.0.0.1:1",
                "--proxy-bypass-list=<-loopback>",
                "--disable-quic",
                "--disable-background-networking",
                "--disable-extensions",
                "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
            ],
        )
        try:
            ctx = await proc.new_context(
                locale="zh-CN",
                accept_downloads=False,
                storage_state=state,
                permissions=[],
                service_workers="block",
                viewport={"width": 1280, "height": 860},
            )
            await ctx.route_web_socket("**/*", lambda ws: ws.close())
            await ctx.route("**/*", boundary.guard)
            page = await ctx.new_page()
            page.set_default_timeout(3500)
            try:
                for _ in range(2):
                    await page.goto(boundary.document, wait_until="domcontentloaded", timeout=16000)
                    boundary.check()
                    if not boundary.redirect:
                        break
                    boundary.document, boundary.redirect = boundary.redirect, ""
                else:
                    raise Rejected("blocked")
                if page.url != boundary.document:
                    raise Rejected("changed")
                yield ctx, page, boundary
            except Exception:
                boundary.check()
                raise
        finally:
            await proc.close()


async def phase(page, boundary, *, opening=False):
    """No screen captures, phone number fields, password prompts or remote clicks."""
    for _ in range(45 if opening else 1):
        boundary.check()
        if page.is_closed():
            raise Rejected("closed")
        if page.url not in {boundary.origin + "/login", boundary.origin + "/explore"}:
            raise Rejected("challenge")
        text = (await page.locator("body").inner_text(timeout=2000))[:2000]
        # The login shell mounts an empty iframe before the QR appears.
        # Inspect only element attributes on the parent, never enter a frame.
        frame = await page.locator("iframe:visible").evaluate_all("""nodes=>nodes.some(n=>
            !['','about:blank'].includes((n.getAttribute('src')||'').trim()) ||
            !!(n.getAttribute('srcdoc')||'').trim() ||
            /captcha|challenge|verify|验证/i.test([n.id,n.className,n.title,n.name,n.getAttribute('aria-label')].join(' '))
        )""")
        if (
            frame
            or EXTRA.search(text)
            or await page.locator(
                ".captcha-container:visible, .verify-container:visible, #captcha:visible"
            ).count()
        ):
            raise Rejected("challenge")
        if EXPIRED.search(text):
            return {"phase": "expired"}
        if boundary.subject and boundary.qr_shown and not opening:
            return {"phase": "verified"}
        if SCANNED.search(text):
            return {"phase": "confirm"}
        if boundary.qr_created and page.url == boundary.origin + "/login":
            qr = page.locator(
                "img.qrcode-img:visible, .qrcode-img img:visible, .qrcode-box canvas:visible, "
                "canvas.qrcode-img:visible, .qrcode-wrapper img.qrcode:visible"
            )
            if await qr.count() == 1:
                value = await qr.evaluate("""n=>{
                    const width=n.naturalWidth||n.width, height=n.naturalHeight||n.height;
                    if(width<96||width>768||height!==width)return '';
                    if(n.tagName==='CANVAS')return n.toDataURL('image/png');
                    return n.complete && n.src.length<=180000 ? n.src : '';
                }""")
                if value:
                    boundary.check()
                    code = qr_png(value)
                    boundary.qr_shown = True
                    return {"phase": "waiting", "qr": code}
        if opening:
            await asyncio.sleep(0.2)
    if opening:
        raise Rejected("changed")
    return {"phase": "confirm"}


async def replay(pw, state, *, note="", images=False, expected):
    """Every check and read repeats the site's own non-guest identity test in a clean process."""
    async with browser(pw, state=state, note=note) as (_, page, boundary):
        try:
            await asyncio.wait_for(boundary.ready.wait(), 10)
        except TimeoutError:
            raise Rejected("changed") from None
        boundary.check()
        if not boundary.subject or not expected(boundary.subject):
            raise Rejected("expired")
        if not note:
            return {"ok": True}
        from packages.core.xhs_content import extract_page

        if not same_note_redirect(note, page.url):
            raise Rejected("blocked")
        data = await extract_page(page, note, SETTINGS, authenticated=True, images=images)
        boundary.check()
        if page.url != boundary.document or not same_note_redirect(note, page.url):
            raise Rejected("blocked")
        return data
