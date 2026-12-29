"""HUST's own WeCom QR and narrowly scoped, read-only HUB menu navigation."""

from __future__ import annotations

import asyncio
import base64
import re
from urllib.parse import parse_qs, unquote

from . import academic
from .hub import APP, BLOCK, HOME, LOGIN, SSO, Rejected, address

# Labels only. Never execute JavaScript, URLs or selectors supplied by a caller.
LINKS = {
    "notice": ("教务通知", "教务公告", "通知公告", "教学通知"),
    "timetable": ("个人课表", "我的课表", "学生课表", "课表查询", "个人课表查询", "学生课表查询"),
    "exam": ("考试安排", "我的考试", "考试查询", "考试安排查询", "个人考试安排", "考试信息查询"),
    "grade": ("成绩", "成绩查询", "我的成绩", "学生成绩查询", "课程成绩查询", "个人成绩"),
    "credit": ("学分", "学分查询", "学分统计", "学分完成情况", "学分情况", "学分修读情况"),
}
EXPECTED_SERVICE = HOME + "cas/login"
EXTRA = re.compile(r"额外验证|二次认证|动态口令|安全验证|身份核验|扫码失败|重新验证")
EXPIRED = re.compile(r"二维码.{0,6}(?:失效|过期|超时)|扫码超时|登录取消|已取消")


def _sso(url):
    u = address(url)
    return (
        u.netloc in SSO and u.path == "/cas/login" and parse_qs(u.query).get("service") == [EXPECTED_SERVICE]
    )


async def open_page(page):
    response = await page.goto(HOME + "login", wait_until="domcontentloaded", timeout=12000)
    if not response or not response.ok:
        raise Rejected("network")
    if not _sso(page.url):
        # HUB's public entry page contains a single CAS launch button.
        u = address(page.url)
        if u.netloc not in APP or u.path != "/login" or await page.locator("input[type=password]").count():
            raise Rejected("page")
        await page.get_by_role("button", name="登录", exact=True).click(timeout=5000)
        await page.wait_for_url("https://pass.hust.edu.cn/cas/login?*", timeout=6000)
    if not _sso(page.url):
        raise Rejected("blocked")
    await page.locator("#qrcode > img").wait_for(state="visible", timeout=7500)


async def status(page):
    """Expose just the official QR bitmap. No screenshots or CAS callback URLs."""
    u = address(page.url)
    if u.netloc in APP:
        if u.path == "/login":
            return {"phase": "expired"}
        if LOGIN.search(u.path):
            return {"phase": "confirm"}
        return {"phase": "verified"}
    if not _sso(page.url):
        return {"phase": "challenge"}
    text = (await page.locator("body").inner_text(timeout=2000))[:1800]
    if EXPIRED.search(text):
        return {"phase": "expired"}
    if EXTRA.search(text):
        return {"phase": "challenge"}
    if re.search(r"扫码成功|在手机上确认|已扫码|等待确认", text):
        return {"phase": "confirm"}
    if "企业微信" not in text or "HUB" not in text.upper():
        raise Rejected("page")
    img = page.locator("#qrcode > img:visible")
    if await img.count() != 1:
        return {"phase": "confirm"}
    data = await img.evaluate("""i=>i.complete && i.naturalWidth>=120 && i.naturalWidth<=768 &&
        i.naturalHeight===i.naturalWidth && i.src.length<180000 ? i.src : ''""")
    if not data.startswith("data:image/png;base64,"):
        raise Rejected("page")
    encoded = data.split(",", 1)[1]
    png = base64.b64decode(encoded, validate=True)
    if not png.startswith(b"\x89PNG\r\n\x1a\n"):
        raise Rejected("page")
    return {"phase": "waiting", "qr": encoded}


async def subject(page):
    """An explicit, single student identifier is required for an automatic renewal.

    No attempt to match a name, printed QR, classmate, teacher, or table entry.
    No identifiers leave the isolated browser service.
    """
    if address(page.url).netloc not in APP:
        raise Rejected("expired")
    values = await page.evaluate(r"""() => {
      const values = new Set();
      for (const n of document.querySelectorAll(
          'header,nav,.user-info,.userInfo,.user-detail,.user-name,.student-info,.personal-info,'+
          '.userInfoBox,.topbar,.el-header,[data-current-student]')) {
        if(!n.getClientRects().length || n.closest('table'))continue;
        const raw=(n.innerText||'').slice(0,1000);
        for(const m of raw.matchAll(/(?:学号|人员编号|学生编号)\s*[:：]?\s*([a-zA-Z]?\d{6,14})(?!\d)/g))
          values.add(m[1].toUpperCase());
        for(const m of raw.matchAll(/\b([uUdDmM]\d{8,12})\b/g))values.add(m[1].toUpperCase());
      }
      return Array.from(values);
    }""")
    return values[0] if len(values) == 1 else ""


async def filters(page):
    """Do not silently transfer a prior rule to a different selected term/filter."""
    return await page.evaluate("""()=>Array.from(document.querySelectorAll(
        'select,.el-select input,[role=combobox],[role=tab][aria-selected=true]'))
        .filter(n=>n.getClientRects().length).slice(0,32)
        .map(n=>[n.name||'',(n.value||n.innerText||'').trim().slice(0,120)])""")


def eligible_url(url):
    u = address(url)
    if (
        u.netloc not in APP
        or LOGIN.search(u.path)
        or re.search(r"(?:^|[?&#])(?:ticket|token|password|session|code)=", unquote(url), re.I)
        or BLOCK.search(unquote(url))
    ):
        raise Rejected("page")
    return u.netloc


async def destination(ctx, page, target):
    """Select only a unique menu item in the already authenticated account.

    Re-use the portal when it opens a separate page. If a SPA updates in place,
    the replay must still independently retrieve the selected table from its URL.
    """
    eligible_url(page.url)
    # The home page repeats favorites above the official service cards.
    # Use an exact service-card label and its independently known destination.
    if target in academic.TILES and page.url == HOME:
        tiles = page.locator("a.app-name.type-1:visible").filter(
            has_text=re.compile(r"^\s*" + re.escape(academic.TILES[target]) + r"\s*$")
        )
        if not await tiles.count() and not await page.locator("a,button").count():
            try:
                await tiles.first.wait_for(timeout=3500)
            except Exception:
                pass
        if await tiles.count() > 1:
            raise Rejected("page")
        if await tiles.count() == 1:
            entry = tiles.first
            if await entry.evaluate("n=>!!n.closest('form,table') || n.hasAttribute('download')"):
                raise Rejected("blocked")
            if target != "exam":
                dest = await ctx.new_page()
                response = await dest.goto(
                    HOME.rstrip("/") + academic.VIEWS[target], wait_until="domcontentloaded", timeout=10000
                )
                if not response or not response.ok or not academic.view(dest.url, target):
                    raise Rejected("page")
                return dest
            # Do not fire the portal's "save favorite" action. Enter the
            # read-only exam view directly in this same SSO browser context.
            dest = await ctx.new_page()
            return await open_exam(dest)
    selector = "a,[role=menuitem],.el-menu-item,button"
    pattern = re.compile(r"^\s*(?:" + "|".join(re.escape(x) for x in LINKS[target]) + r")\s*$")
    options = page.locator(selector).filter(has_text=pattern)
    try:
        await options.first.wait_for(timeout=4200, state="attached")
    except Exception:
        raise Rejected("page") from None
    # Element menus can stay collapsed after sign-in. Only expand an actual
    # ancestor of an exact approved item, never click a neighbouring link.
    if await options.count() == 1 and not await options.first.is_visible():
        parents = options.first.locator("xpath=ancestor::li[contains(@class,'el-submenu')]")
        for i in range(min(3, await parents.count())):
            title = parents.nth(i).locator(":scope > .el-submenu__title:visible")
            if await title.count() == 1 and not await options.first.is_visible():
                await title.hover(timeout=1200)
                if not await options.first.is_visible():
                    await title.click(timeout=1200)
    visible = options.filter(visible=True)
    if await visible.count() != 1:
        raise Rejected("page")
    entry = visible.first
    link = await entry.evaluate("""n=>({href:n.getAttribute('href'),url:n.href||'',
      unsafe:!!n.closest('form') || !!n.closest('table') || n.hasAttribute('download')})""")
    if link["unsafe"]:
        raise Rejected("blocked")
    before = set(ctx.pages)
    if link["href"] and link["href"] != "#":
        eligible_url(link["url"])
        dest = await ctx.new_page()
        await dest.goto(link["url"], wait_until="domcontentloaded", timeout=9000)
    else:
        await entry.click(timeout=4000)
        # A dynamic menu can navigate in place or open one new window.
        for _ in range(16):
            if set(ctx.pages) - before or await page.locator("table:visible").count():
                break
            await asyncio.sleep(0.1)
        opened = list(set(ctx.pages) - before)
        if len(opened) > 1:
            raise Rejected("page")
        dest = opened[0] if opened else page
        await dest.wait_for_load_state("domcontentloaded", timeout=6000)
    eligible_url(dest.url)
    # A same-campus iframe can be used only if its own URL is independently
    # readable and passes the same table + replay checks as any other page.
    if not await dest.locator("table:visible").count():
        frames = dest.locator("iframe:visible")
        if await frames.count() == 1:
            frame = await (await frames.first.element_handle(timeout=1200)).content_frame()
            if frame:
                await frame.wait_for_load_state("domcontentloaded", timeout=5000)
                eligible_url(frame.url)
                return frame
    return dest


async def open_exam(page):
    """The mobile exam site has a separate session, established by the school's CAS.

    Its unauthenticated landing page redirects to cleartext /login. Start instead
    at its verified HTTPS service entry, using only the owner's current, interactive
    browser context. Never copy main-site cookies or repeat a service ticket.
    """
    from urllib.parse import urlsplit

    try:
        await page.goto(academic.EXAM_LOGIN, wait_until="domcontentloaded", timeout=10000)
    except Exception:
        # Chromium may replace an HTTP destination (denied by the TLS-only
        # forwarder) with its internal error page after setting the HTTPS cookie.
        if page.url != "chrome-error://chromewebdata/":
            raise Rejected("exam_login") from None
    u = urlsplit(page.url)
    if u.hostname in SSO:
        raise Rejected("exam_login")
    if page.url != "chrome-error://chromewebdata/" and not (
        u.scheme in {"https", "http"} and u.netloc == academic.EXAM_HOST
    ):
        raise Rejected("destination")
    # Some CAS completions return a transient page before changing location.
    # A new fixed HTTPS GET is safe regardless of the final landing location.
    result = await page.goto(academic.EXAM_PAGE, wait_until="domcontentloaded", timeout=10000)
    if not result or not result.ok or not academic.view(page.url, "exam"):
        raise Rejected("exam_login")
    return page
