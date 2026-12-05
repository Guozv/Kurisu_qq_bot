"""Cover the live HLTV ranking/search readers and their plugin output."""

import asyncio
from types import SimpleNamespace

import pytest

from apps.qqbot.plugins import hltv as plugin
from packages.core.cs_hltv import HltvError
from packages.core.hltv_live import (
    LiveHltv, LiveUnavailable, PlayerHit, RankedTeam, parse_player_search, parse_ranking,
)

RANKING_HTML = """
<div class="ranking">
  <div class="ranked-team standard-box"><div class="ranking-header">
    <span class="position wide-position">#1</span>
    <span class="team-logo"><img alt="FURIA"/></span>
    <span class="name">FURIA</span><span class="points">(1000 HLTV points)</span>
  </div></div>
  <div class="ranked-team standard-box"><div class="ranking-header">
    <span class="position wide-position">#2</span>
    <span class="name">MOUZ</span><span class="points">(829 HLTV points)</span>
  </div></div>
  <div class="ranked-team standard-box"><div class="ranking-header">
    <span class="position wide-position">#3</span>
    <span class="name">Spirit</span><span class="points">(718 HLTV points)</span>
  </div></div>
</div>
"""
SEARCH_HTML = """
<table>
  <tr><td>Player</td></tr>
  <tr><td><a href="/player/21167/donk">Danil 'donk' Kryshkovets</a></td></tr>
  <tr><td><a href="/player/21167/donk#tab-faceitBox">Danil 'donk' Kryshkovets</a></td></tr>
  <tr><td><a href="/player/17402/bedonka">Harry 'bedonka' Hayes</a></td></tr>
</table>
<table><tr><td><a href="/news/1/story">Article</a></td></tr></table>
"""


def test_parse_ranking_reads_position_name_and_points():
    rows = parse_ranking(RANKING_HTML, limit=2)
    assert rows == (RankedTeam(1, "FURIA", 1000), RankedTeam(2, "MOUZ", 829))


def test_parse_player_search_dedupes_and_keeps_official_url():
    hits = parse_player_search(SEARCH_HTML)
    assert hits == (PlayerHit(21167, "Danil 'donk' Kryshkovets", "https://www.hltv.org/player/21167/donk"),
                    PlayerHit(17402, "Harry 'bedonka' Hayes", "https://www.hltv.org/player/17402/bedonka"))


class FakeClient:
    solver = "http://solver:8191"

    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    async def fetch(self, url):
        self.calls.append(url)
        page = self.pages.get(url)
        if isinstance(page, Exception):
            raise page
        return page


async def test_live_ranking_is_cached_and_blocked_pages_back_off():
    client = FakeClient({"https://www.hltv.org/ranking/teams": RANKING_HTML.encode()})
    live = LiveHltv(client=client, clock=lambda: 1000.0)
    assert (await live.ranking(3))[0].name == "FURIA"
    assert (await live.ranking(3))[1].name == "MOUZ"
    assert len(await live.ranking(2)) == 2  # a smaller request is served from the same cache
    assert client.calls == ["https://www.hltv.org/ranking/teams"]

    blocked = FakeClient({"https://www.hltv.org/ranking/teams": HltvError("blocked")})
    live = LiveHltv(client=blocked, clock=lambda: 1000.0)
    with pytest.raises(LiveUnavailable):
        await live.ranking()
    with pytest.raises(LiveUnavailable):
        await live.ranking()
    assert blocked.calls == ["https://www.hltv.org/ranking/teams"]


async def test_live_search_quotes_the_query_and_requires_a_solver():
    client = FakeClient({"https://www.hltv.org/search?query=donk": SEARCH_HTML.encode()})
    live = LiveHltv(client=client)
    assert (await live.players(" donk "))[0].player_id == 21167
    assert client.calls == ["https://www.hltv.org/search?query=donk"]

    class NoSolver:
        solver = ""

    with pytest.raises(LiveUnavailable):
        await LiveHltv(client=NoSolver()).ranking()


def _ctx(router):
    return SimpleNamespace(router=router, settings=SimpleNamespace(timezone="Asia/Hong_Kong"),
                           kind="group", request=SimpleNamespace(target_id=301, bot_id=1),
                           allowed_groups=[301], user_id=901)


async def test_plugin_renders_ranking_and_player_search():
    class Live:
        async def ranking(self, limit):
            return (RankedTeam(1, "FURIA", 1000), RankedTeam(2, "MOUZ", 829))

        async def players(self, query):
            return (PlayerHit(21167, "Danil 'donk' Kryshkovets",
                              "https://www.hltv.org/player/21167/donk"),)

    ctx = _ctx(SimpleNamespace(_hltv_live=Live(), cs=None))
    ranking = await plugin.handle(ctx, "hltv", "排名 2")
    assert "HLTV 世界排名" in ranking and "#1 FURIA  1000" in ranking and "MOUZ" in ranking
    players = await plugin.handle(ctx, "hltv", "选手 donk")
    assert "Danil 'donk' Kryshkovets" in players and "https://www.hltv.org/player/21167/donk" in players
