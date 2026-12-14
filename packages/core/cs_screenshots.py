"""Capture HLTV's classic and detailed scoreboards for the played map and series."""
import asyncio
from dataclasses import dataclass
from io import BytesIO
import logging
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from PIL import Image

from packages.core.cs_hltv import HltvError, _MAP_SLUGS, _map_key, _source_link
from packages.core.cs_presentation import MAX_IMAGE_BYTES, prepare_cs_package

log = logging.getLogger(__name__)


@dataclass
class _Scoreboard:
    label: str
    keys: set[str]
    detail_url: str | None
    classic: bytes | None = None
    detailed: bytes | None = None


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


async def _detail_link(anchors, kind):
    links = await anchors.evaluate_all("as => as.map(a => a.href)")
    detail = {_source_link(url, kind, relative=False) for url in links} - {None}
    return detail.pop() if len(detail) == 1 else None


async def _map_scope(page, game):
    # HLTV also lists veto simulations and unplayed maps after a sweep.
    holder = page.locator(".mapholder:not(.simulated-map)").nth(game["number"] - 1)
    names = await holder.locator(".mapname").all_text_contents()
    name = _map_key(game["name"])
    if not name or len(names) != 1 or _map_key(names[0]) != name:
        return None
    detail = await _detail_link(holder.locator("a.results-stats[href]"), "map")
    keys = {name}
    if detail:
        keys.add(str(detail[0]))
    return _Scoreboard(f"图 {game['number']} · {game['name']}", keys, detail[1] if detail else None)


async def _scoreboards(page, report):
    maps = report["maps"]
    game = await _map_scope(page, maps[-1]) if maps else None
    if report["kind"] == "map":
        return [game] if game else []

    anchors = page.get_by_role("link", name="Detailed stats", exact=True)
    detail = await _detail_link(anchors, "series_stats")
    series = _Scoreboard("全场", {"all"}, detail[1] if detail else None)
    if game and len(maps) > 1:
        return [game, series]
    if game:
        # A BO1 has only one set of results. Either tab/link may be present.
        series.keys.update(game.keys)
        series.detail_url = series.detail_url or game.detail_url
    return [series]


async def _classic_image(page, scope_keys):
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
            return image


async def _detail_image(page, url, match_id):
    if not await _load(page, url):
        return
    parent = page.locator("a.match-page-link, .match-page-link a")
    backlinks = await parent.evaluate_all("as => as.map(a => a.href)")
    matches = [_source_link(link, "match") for link in backlinks]
    if not any(match and match[0] == match_id for match in matches):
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
    return await _tables_image(tables)


async def _panels(page, report, source, panels):
    from playwright.async_api import Error

    if not await _load(page, source):
        return
    boards = await _scoreboards(page, report)
    # Collect both classic tables before leaving the match page. Keep each pair
    # together in the forward even if a later detail request times out.
    try:
        for board in boards:
            try:
                board.classic = await _classic_image(page, board.keys)
            except Error:
                log.info("HLTV classic scoreboard unavailable for %s", board.label)
        for board in boards:
            if not board.detail_url:
                continue
            try:
                board.detailed = await _detail_image(page, board.detail_url, report["match_id"])
            except Error:
                log.info("HLTV detailed scoreboard unavailable for %s", board.label)
    finally:
        for board in boards:
            if board.classic:
                panels.append((f"{board.label} · 经典战绩", source, board.classic))
            if board.detailed:
                panels.append((f"{board.label} · 详细战绩", board.detail_url, board.detailed))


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
