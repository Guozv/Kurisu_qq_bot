"""Exercise original-table capture and scope selection in real Chromium."""
from io import BytesIO

from PIL import Image
import pytest

from packages.core import cs_screenshots
from packages.core.cs_hltv import HltvError
from packages.core.cs_screenshots import _panels, original_cs_package

MATCH = "https://www.hltv.org/matches/123/test"
ORIGIN = "https://www.hltv.org"
MAP = "/stats/matches/mapstatsid/456/test"
SERIES = "/stats/matches/789/test"


def tables(color):
    table = (f'<table class="stats-table totalstats" style="--team-color:{color}">'
             '<tr><td>Player</td><td>18</td></tr></table>')
    return table * 2


@pytest.mark.parametrize("series,blocked,map_only", [
    (True, False, False), (True, False, True), (False, False, False), (False, True, False),
])
async def test_selected_original_tables(series, blocked, map_only):
    api = pytest.importorskip("playwright.async_api")
    css = '<link rel="stylesheet" href="/styles.css">'
    aggregate = "" if map_only else f'<a href="{SERIES}">Detailed stats</a><div id="all-content">{tables("red")}</div>'
    match_html = (css + aggregate +
                  f'<div class="mapholder"><span class="mapname">Dust2</span>'
                  f'<a class="results-stats" href="{MAP}">Stats</a></div>'
                  f'<div class="stats-content" id="d2-content" style="display:none">{tables("blue")}</div>')
    detail_url = ORIGIN + (SERIES if series and not map_only else MAP)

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
    assert im.getpixel((400, 40)) == ((255, 0, 0) if series and not map_only else (0, 0, 255))
    if not blocked:
        detail = Image.open(BytesIO(panels[1][2]))
        assert detail.getpixel((400, 40)) == (0, 128, 0)


@pytest.mark.parametrize("last, problem", [
    (2, ""), (3, ""), (2, "map_blocked"), (3, "wrong_match"), (2, "wrong_map"), (3, "series_blocked"),
    (2, "match_blocked"), (3, "timeout"),
])
async def test_finished_match_captures_last_played_map_then_series(last, problem, monkeypatch):
    pytest.importorskip("playwright.async_api")

    names = ["Cache", "Dust2", "Mirage"]
    games = [{"number": n, "name": name, "score": [9, 13] if n == 2 and last == 3 else [13, 9]}
             for n, name in enumerate(names[:last], 1)]
    report = {"kind": "series", "match_id": 123, "source_url": MATCH, "maps": games,
              "team_ids": [1, 2], "team_names": ["A", "B"], "event_name": "Cup", "series_score": [2, last - 2]}
    css = '<link rel="stylesheet" href="/styles.css">'
    holders = '<div class="mapholder simulated-map"></div>'
    for n, name in enumerate(names, 1):
        if n == last and problem == "wrong_map":
            name = "Ancient"
        href = MAP if n == last else f"/stats/matches/mapstatsid/{n}/earlier"
        link = f'<a class="results-stats" href="{href}">Stats</a>' if n <= last else ""
        holders += f'<div class="mapholder"><span class="mapname">{name}</span>{link}</div>'
    html = (css + holders + f'<a href="{SERIES}">Detailed stats</a>'
            f'<div id="all-content">{tables("red")}</div>'
            f'<div class="stats-content" id="1-content">{tables("black")}</div>'
            f'<div class="stats-content" id="456-content" style="display:none">{tables("blue")}</div>')
    pages = []

    async def reader(url):
        pages.append(url)
        if url == MATCH:
            if problem == "match_blocked":
                raise HltvError("blocked")
            return html.encode()
        if (url == ORIGIN + MAP and problem == "map_blocked"
                or url == ORIGIN + SERIES and problem == "series_blocked"):
            raise HltvError("blocked")
        parent = MATCH
        if url == ORIGIN + MAP and problem == "wrong_match":
            parent = ORIGIN + "/matches/999/other"
        return (css + f'<a class="match-page-link" href="{parent}">Match</a>'
                + tables("green" if url == ORIGIN + MAP else "yellow")).encode()

    async def assets(url, kind):
        return "text/css", b"table{width:480px;height:80px;background:var(--team-color)}"

    if problem == "timeout":
        async def timeout(*args):
            raise TimeoutError

        monkeypatch.setattr(cs_screenshots, "_detail_image", timeout)

    summary, images, source, captions = await original_cs_package(report, "Asia/Hong_Kong", reader, assets)
    assert f"图 {last} · " in summary and "A 13-9 B" in summary and source == MATCH
    if problem == "match_blocked":
        assert pages == [MATCH] and images == captions == []
        return
    scope = f"图 {last} · {names[last - 1]}"
    expected = []
    if problem != "wrong_map":
        expected.append((f"{scope} · 经典战绩\n{MATCH}", (0, 0, 255)))
        if problem not in {"map_blocked", "wrong_match", "timeout"}:
            expected.append((f"{scope} · 详细战绩\n{ORIGIN}{MAP}", (0, 128, 0)))
    expected.append((f"全场 · 经典战绩\n{MATCH}", (255, 0, 0)))
    if problem not in {"series_blocked", "timeout"}:
        expected.append((f"全场 · 详细战绩\n{ORIGIN}{SERIES}", (255, 255, 0)))
    colors = [Image.open(BytesIO(b)).getpixel((400, 40)) for b in images]
    assert list(zip(captions, colors, strict=True)) == expected
    if problem == "timeout":
        assert pages == [MATCH]
    else:
        assert pages == [MATCH, *([] if problem == "wrong_map" else [ORIGIN + MAP]), ORIGIN + SERIES]
