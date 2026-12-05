"""Read the official HLTV RSS headlines without fetching article pages."""

import asyncio
import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import httpx

HLTV_RSS_URL = "https://www.hltv.org/rss/news"
HLTV_NEWS_URL = "https://www.hltv.org/news"
_ARTICLE_LINK = re.compile(r"https://www\.hltv\.org/news/([1-9][0-9]{0,10})/[a-z0-9_-]{1,230}/?\Z", re.I | re.ASCII)
_DECLARATION = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.I)
_ACCEPTED_TYPES = {"application/rss+xml", "application/xml", "text/xml"}
_MAX_BYTES = 128 * 1024
_CACHE_SECONDS = 120
_STALE_SECONDS = 3600
_MAX_HEADLINES = 5


@dataclass(frozen=True, slots=True)
class Headline:
    title: str
    url: str
    published_at: datetime


class _FeedUnavailable(Exception):
    def __init__(self, retry=60):
        self.retry = retry


def _date(value):
    if not isinstance(value, str) or len(value) > 80:
        return None
    try:
        when = parsedate_to_datetime(value)
        if when.utcoffset() is not None and 2000 <= when.year <= 2099:
            return when
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def _clean_title(title):
    # Prevent a provider headline from becoming a literal OneBot segment.
    value = " ".join("".join(c for c in title[:840] if not unicodedata.category(c).startswith("C")).split())
    return re.sub(r"\[CQ:", "［CQ:", value, flags=re.I)[:160]


def _parse(payload):
    # Decode as fixed UTF-8 so UTF-16 or another encoding cannot hide a DTD.
    try:
        document = payload.decode("utf-8-sig")
        if _DECLARATION.search(document) or "\x00" in document:
            raise _FeedUnavailable()
        root = ElementTree.fromstring(document)
    except (UnicodeError, ElementTree.ParseError):
        raise _FeedUnavailable() from None
    if root.tag != "rss" or len(channels := root.findall("channel")) != 1:
        raise _FeedUnavailable()
    channel = channels[0]
    if "hltv" not in (channel.findtext("title") or "").casefold():
        raise _FeedUnavailable()
    rows = channel.findall("item")
    headlines = {}
    for item in rows[:100]:
        title = _clean_title(item.findtext("title") or "")
        url = (item.findtext("link") or "").strip()
        link = _ARTICLE_LINK.fullmatch(url)
        when = _date(item.findtext("pubDate"))
        if title and link and when is not None:
            headlines.setdefault(link[1], Headline(title, url, when))
    if rows and not headlines:
        raise _FeedUnavailable()
    return tuple(sorted(headlines.values(), key=lambda item: item.published_at, reverse=True)[:_MAX_HEADLINES])


def _retry_after(value):
    if len(value) <= 8 and value.isascii() and value.isdecimal():
        return min(86400, max(60, int(value)))
    when = _date(value)
    return min(86400, max(60, int((when - datetime.now(timezone.utc)).total_seconds()))) if when else 60


class HltvNews:
    def __init__(self, *, timezone="Asia/Hong_Kong", transport=None, clock=time.monotonic):
        self._zone = ZoneInfo(timezone)
        self._transport = transport
        self._clock = clock
        self._lock = asyncio.Lock()
        self._loaded_at = None
        self._retry_at = None
        self._items = ()

    async def _load(self):
        try:
            async with asyncio.timeout(7), httpx.AsyncClient(
                transport=self._transport, timeout=4, follow_redirects=False, trust_env=False,
                headers={"Accept": "application/rss+xml, application/xml, text/xml", "Accept-Encoding": "identity"},
            ) as client, client.stream("GET", HLTV_RSS_URL) as response:
                if response.status_code in (401, 403) or response.headers.get("cf-mitigated", "").casefold() == "challenge":
                    raise _FeedUnavailable(1800)
                if response.status_code in (429, 503):
                    raise _FeedUnavailable(_retry_after(response.headers.get("retry-after", "")))
                kind = response.headers.get("content-type", "").partition(";")[0].strip().casefold()
                encoding = response.headers.get("content-encoding", "identity").strip().casefold()
                if response.status_code != 200 or kind not in _ACCEPTED_TYPES or encoding != "identity":
                    raise _FeedUnavailable()
                payload = bytearray()
                async for chunk in response.aiter_bytes(8192):
                    if len(payload) + len(chunk) > _MAX_BYTES:
                        raise _FeedUnavailable()
                    payload.extend(chunk)
                return _parse(payload)
        except (TimeoutError, httpx.HTTPError):
            raise _FeedUnavailable() from None

    async def reply(self) -> str:
        async with self._lock:
            now = self._clock()
            fresh = self._loaded_at is not None and now - self._loaded_at < _CACHE_SECONDS
            if not fresh and (self._retry_at is None or now >= self._retry_at):
                try:
                    self._items = await self._load()
                except _FeedUnavailable as exc:
                    self._retry_at = self._clock() + exc.retry
                else:
                    self._loaded_at = self._clock()
                    self._retry_at = None
                    fresh = True
            if fresh or (self._loaded_at is not None and self._items and now - self._loaded_at <= _STALE_SECONDS):
                items = self._items
            else:
                return f"HLTV 官方新闻暂时无法更新，请稍后再试。\n{HLTV_NEWS_URL}"

        lines = ["HLTV 官方新闻" if fresh else "HLTV 官方新闻（暂时无法更新，以下是缓存）"]
        if not items:
            return lines[0] + "\n目前没有可显示的新闻。"
        for item in items:
            when = item.published_at.astimezone(self._zone)
            lines.append(f"{when:%m-%d %H:%M}  {item.title}\n{item.url}")
        return "\n\n".join(lines)
