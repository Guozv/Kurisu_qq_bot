"""Live HLTV lookups (world ranking, player search) through the browser solver."""

import asyncio
import re
import time
from dataclasses import dataclass
from urllib.parse import quote_plus, urlsplit

from bs4 import BeautifulSoup

from packages.core.cs_hltv import HltvClient, HltvError, _clean, _text

RANKING_URL = "https://www.hltv.org/ranking/teams"
SEARCH_URL = "https://www.hltv.org/search?query={query}"
RANKING_CACHE = 600
SEARCH_CACHE = 300
RANKING_LIMIT = 30
SEARCH_LIMIT = 5
MAX_QUERY = 60
_RANK = re.compile(r"#?([0-9]{1,4})\Z")
_POINTS = re.compile(r"([0-9]{2,6})")
_PLAYER_PATH = re.compile(r"/player/([1-9][0-9]{0,9})(?:/[a-z0-9_-]{1,80})?/?\Z", re.I)


class LiveUnavailable(RuntimeError):
    """The browser service is missing, backing off, or refused this page."""

    def __init__(self, code="unavailable"):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class RankedTeam:
    position: int
    name: str
    points: int | None


@dataclass(frozen=True, slots=True)
class PlayerHit:
    player_id: int
    name: str
    url: str


def parse_ranking(html: bytes | str, limit: int = 10) -> tuple[RankedTeam, ...]:
    soup = BeautifulSoup(html, "html.parser")
    rows = []
    for node in soup.select(".ranked-team"):
        position = node.select_one(".position")
        name = node.select_one(".name")
        if position is None or name is None:
            continue
        rank = _RANK.fullmatch(_clean(position.get_text(" ", strip=True), 8))
        label = _clean(name.get_text(" ", strip=True), 60)
        if rank is None or not label:
            continue
        points = node.select_one(".points")
        found = _POINTS.search(_clean(points.get_text(" ", strip=True), 40)) if points else None
        rows.append(RankedTeam(int(rank[1]), label, int(found[1]) if found else None))
        if len(rows) >= limit:
            break
    return tuple(rows)


def parse_player_search(html: bytes | str, limit: int = SEARCH_LIMIT) -> tuple[PlayerHit, ...]:
    soup = BeautifulSoup(html, "html.parser")
    rows, seen = [], set()
    for anchor in soup.select('table a[href^="/player/"]'):
        href = anchor.get("href")
        if not isinstance(href, str):
            continue
        match = _PLAYER_PATH.fullmatch(urlsplit(href).path)
        if match is None:
            continue
        player_id = int(match[1])
        if player_id in seen:
            continue
        name = _text(anchor, 80)
        if not name:
            continue
        rows.append(PlayerHit(player_id, name, f"https://www.hltv.org/player/{player_id}/{href.rsplit('/', 1)[-1]}"))
        seen.add(player_id)
        if len(rows) >= limit:
            break
    return tuple(rows)


class LiveHltv:
    """Small cached reader over HLTV pages that only the solver can reach."""

    def __init__(self, settings=None, *, client=None, clock=time.monotonic):
        self._client = client if client is not None else HltvClient(settings)
        self._clock = clock
        self._cache = {}
        self._retry = {}
        self._lock = asyncio.Lock()

    @property
    def configured(self) -> bool:
        return bool(getattr(self._client, "solver", ""))

    async def _page(self, url: str) -> bytes:
        if not self.configured:
            raise LiveUnavailable("unconfigured")
        try:
            return await self._client.fetch(url)
        except HltvError as exc:
            raise LiveUnavailable(exc.code) from None

    async def _cached(self, key, url: str, seconds: float, parser, *args):
        now = self._clock()
        hit = self._cache.get(key)
        if hit is not None and hit[0] > now:
            return hit[1]
        if now < self._retry.get(key, 0):
            raise LiveUnavailable("backoff")
        async with self._lock:
            now = self._clock()
            hit = self._cache.get(key)
            if hit is not None and hit[0] > now:
                return hit[1]
            if now < self._retry.get(key, 0):
                raise LiveUnavailable("backoff")
            try:
                html = await self._page(url)
                value = await asyncio.to_thread(parser, html, *args)
            except LiveUnavailable as exc:
                self._retry[key] = now + (1800 if exc.code == "blocked" else 120)
                raise
            except (ValueError, TypeError, KeyError, IndexError):
                self._retry[key] = now + 120
                raise LiveUnavailable("invalid") from None
            self._cache[key] = (now + seconds, value)
            return value

    async def ranking(self, limit: int = 10) -> tuple[RankedTeam, ...]:
        limit = max(1, min(RANKING_LIMIT, int(limit)))
        rows = await self._cached("ranking", RANKING_URL, RANKING_CACHE,
                                  parse_ranking, RANKING_LIMIT)
        return rows[:limit]

    async def players(self, query: str) -> tuple[PlayerHit, ...]:
        value = " ".join(str(query).split())[:MAX_QUERY]
        if not value:
            raise LiveUnavailable("invalid")
        key = ("search", value.casefold())
        return await self._cached(key, SEARCH_URL.format(query=quote_plus(value)),
                                  SEARCH_CACHE, parse_player_search)
