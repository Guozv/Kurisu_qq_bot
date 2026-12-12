"""Capture the two official scoreboards in their original page styles."""
import asyncio
from io import BytesIO
import logging
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from PIL import Image

from packages.core.cs_hltv import HltvError, _MAP_SLUGS, _map_key, _source_link
from packages.core.cs_presentation import MAX_IMAGE_BYTES, prepare_cs_package

log = logging.getLogger(__name__)


def _report_document(html):
    # Keep the original DOM and CSS. Skip scripts and media outside the scoreboard.
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.select("script, iframe, video, source, #onetrust-consent-sdk, link[rel=preload], link[rel=prefetch]"):
        tag.decompose()
    for img in soup.select("img"):
        if not img.find_parent("table"):
            img.decompose()
    return str(soup)


async def _assets(route, reader=None, asset_reader=None):
    request = route.request
    url = urlsplit(request.url)
    if request.resource_type == "document" and reader is not None:
        try:
            html = await reader(request.url)
        except HltvError:
            await route.fulfill(status=503, body="")
        else:
            await route.fulfill(content_type="text/html; charset=utf-8",
                                body=await asyncio.to_thread(_report_document, html))
        return
    if (url.scheme == "https" and url.hostname in {"www.hltv.org", "hltv.org", "static.hltv.org",
                                                   "img-cdn.hltv.org", "resources.hltv.org"}
            and request.resource_type in {"document", "image", "stylesheet", "font"}):
        if asset_reader and request.resource_type != "document":
            try:
                mime, content = await asset_reader(request.url, request.resource_type)
            except HltvError:
                await route.abort()
            else:
                await route.fulfill(content_type=mime, body=content)
        else:
            await route.continue_()
    else:
        await route.abort()


async def _tables_image(tables):
    # Crop each team separately so ads and controls between the tables stay out.
    if await tables.count() != 2:
        return None
    strips = []
    for table in await tables.all():
        if not await table.locator("tr td").count():
            return None
        box = await table.bounding_box()
        if not box or not 150 <= box["width"] <= 1600 or not 40 <= box["height"] <= 1200:
            return None
        await table.evaluate("t => t.setAttribute('data-capture-table', '')")
        crop = await table.screenshot(style="""
            body * { visibility: hidden !important }
            [data-capture-table], [data-capture-table] * { visibility: visible !important }
        """)
        await table.evaluate("t => t.removeAttribute('data-capture-table')")
        strips.append(Image.open(BytesIO(crop)).convert("RGB"))
    canvas = Image.new("RGB", (max(im.width for im in strips), sum(im.height for im in strips)))
    canvas.paste(strips[0])
    canvas.paste(strips[1], (0, strips[0].height))
    out = BytesIO()
    canvas.save(out, format="PNG")
    return out.getvalue() if out.tell() <= MAX_IMAGE_BYTES else None


async def _load(page, url):
    response = await page.goto(url, wait_until="load", timeout=125000)
    if not response or response.status != 200 or page.url.rstrip("/") != url.rstrip("/"):
        return False
    # HLTV uses a root class for its night palette and alternate team logos.
    await page.evaluate("document.documentElement.classList.add('night-theme')")
    return await page.evaluate("Array.from(document.styleSheets).some(s => s.href)")


async def _panels(page, report, source, panels):
    if not await _load(page, source):
        return
    series = report["kind"] == "series"
    name = "all" if series else _map_key(report["maps"][-1]["name"])
    scope = "全场" if series else report["maps"][-1]["name"]
    if series:
        anchors = page.get_by_role("link", name="Detailed stats", exact=True)
        kind = "series_stats"
    else:
        holders = page.locator(".mapholder:not(.simulated-map)")
        holder = holders.nth(report["maps"][-1]["number"] - 1)
        if not await holder.count() or _map_key(await holder.locator(".mapname").inner_text()) != name:
            return
        anchors = holder.locator("a.results-stats[href]")
        kind = "map"
    links = await anchors.evaluate_all("as => as.map(a => a.href)")
    detail = {_source_link(url, kind, relative=False) for url in links} - {None}
    scope_keys = {name}
    if not series and len(detail) == 1:
        scope_keys.add(str(next(iter(detail))[0]))
    for section in await page.locator(".stats-content, #all-content").all():
        key = await section.get_attribute("data-map") or await section.get_attribute("id") or ""
        key = _map_key(key.removesuffix("-content"))
        if _MAP_SLUGS.get(key, key) not in scope_keys:
            continue
        # Map tabs are server-rendered. Reveal only the requested original panel.
        await section.evaluate("s => s.style.setProperty('display','block','important')")
        tables = section.locator("table.totalstats:visible")
        if not await tables.count():
            tables = section.locator("table.stats-table:visible")
        if image := await _tables_image(tables):
            panels.append((f"{scope} · 经典战绩", source, image))
        break
    if len(detail) != 1:
        return
    _, url = detail.pop()
    if not await _load(page, url):
        return
    parent = page.locator("a.match-page-link, .match-page-link a")
    backlinks = await parent.evaluate_all("as => as.map(a => a.href)")
    matches = [_source_link(link, "match") for link in backlinks]
    if not any(match and match[0] == report["match_id"] for match in matches):
        return
    tables = page.locator("table.stats-table.totalstats:visible")
    if not await tables.count():
        tables = page.locator("table.stats-table:visible")
    # The narrow site column truncates numeric values on desktop. Fit the
    # original table to its cells before taking the crop.
    for table in await tables.all():
        await table.evaluate("""t => {
            t.style.setProperty('width', '1050px', 'important');
            t.style.setProperty('table-layout', 'auto', 'important');
        }""")
    if image := await _tables_image(tables):
        panels.append((f"{scope} · 详细战绩", url, image))


async def original_cs_package(report, timezone, reader=None, asset_reader=None):
    summary, _, source, _ = prepare_cs_package(report, timezone, render_cards=False)
    panels = []
    try:
        from playwright.async_api import Error, async_playwright
    except ImportError:
        log.warning("HLTV screenshot browser dependency is missing")
        return summary, [], source, []
    try:
        async with asyncio.timeout(150), async_playwright() as runtime:
            browser = await runtime.chromium.launch()
            try:
                page = await browser.new_page(viewport={"width": 1920, "height": 980},
                                              service_workers="block")
                page.set_default_timeout(3000)
                async def resources(route):
                    await _assets(route, reader, asset_reader)

                await page.route("**/*", resources)
                await _panels(page, report, source, panels)
            finally:
                await browser.close()
    except (Error, TimeoutError) as exc:
        log.info("HLTV scoreboard capture unavailable (%s)", type(exc).__name__)
    return summary, [image for _, _, image in panels], source, [f"{name}\n{url}" for name, url, _ in panels]
