"""Exercise original-table capture and scope selection in real Chromium."""
from io import BytesIO

from PIL import Image
import pytest

from packages.core.cs_screenshots import _panels

MATCH = "https://www.hltv.org/matches/123/test"
ORIGIN = "https://www.hltv.org"
MAP = "/stats/matches/mapstatsid/456/test"
SERIES = "/stats/matches/789/test"


def tables(color):
    table = (f'<table class="stats-table totalstats" style="--team-color:{color}">'
             '<tr><td>Player</td><td>18</td></tr></table>')
    return table * 2


@pytest.mark.parametrize("series,blocked", [(True, False), (False, False), (False, True)])
async def test_selected_original_tables(series, blocked):
    api = pytest.importorskip("playwright.async_api")
    css = '<link rel="stylesheet" href="/styles.css">'
    match_html = (css + f'<a href="{SERIES}">Detailed stats</a>'
                  f'<div class="mapholder"><span class="mapname">Dust2</span>'
                  f'<a class="results-stats" href="{MAP}">Stats</a></div>'
                  f'<div id="all-content">{tables("red")}</div>'
                  f'<div class="stats-content" id="d2-content" style="display:none">{tables("blue")}</div>')
    detail_url = ORIGIN + (SERIES if series else MAP)

    async def fixture(route):
        url = route.request.url
        if url == ORIGIN + "/styles.css":
            await route.fulfill(content_type="text/css", body="table{width:480px;height:80px;background:white}"
                                ":root.night-theme table{background:var(--team-color)}")
        elif url == MATCH:
            await route.fulfill(content_type="text/html", body=match_html)
        elif url == detail_url and not blocked:
            await route.fulfill(content_type="text/html", body=css + f'<a class="match-page-link" href="{MATCH}">Match</a>'
                                + tables("green"))
        else:
            await route.fulfill(status=403, body="Verification")

    async with api.async_playwright() as runtime:
        browser = await runtime.chromium.launch()
        page = await browser.new_page()
        await page.route("**/*", fixture)
        panels = []
        await _panels(page, {"kind": "series" if series else "map", "match_id": 123,
                             "maps": [{"number": 1, "name": "Dust2"}]}, MATCH, panels)
        await browser.close()
    assert [url for _, url, _ in panels] == ([MATCH] if blocked else [MATCH, detail_url])
    im = Image.open(BytesIO(panels[0][2]))
    assert im.size == (480, 160)
    assert im.getpixel((400, 40)) == ((255, 0, 0) if series else (0, 0, 255))
    if not blocked:
        detail = Image.open(BytesIO(panels[1][2]))
        assert detail.getpixel((400, 40)) == (0, 128, 0)
