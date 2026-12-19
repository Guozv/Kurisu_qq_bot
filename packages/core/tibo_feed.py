"""Read Tibo's public posts from bounded, explicitly identified timeline sources."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
from xml.etree import ElementTree

import httpx
from bs4 import BeautifulSoup

from packages.core.link_reader import LinkReadUnavailable, LinkReader, _body, _content_type

HANDLE = "thsottiaux"
SOURCES = (
    ("nitter.cf", "https://nitter.cf/thsottiaux/rss", "rss"),
    ("nitter.gq", "https://nitter.gq/thsottiaux/rss", "rss"),
    ("codexreset.live", "https://codexreset.live/tibo/x", "archive"),
)
MAX_BYTES = 1024 * 1024
MAX_POSTS = 120
_STATUS = re.compile(r"/([A-Za-z0-9_]{1,15})/status/([1-9][0-9]{16,19})/?\Z")


class TiboSourceUnavailable(Exception):
    pass


@dataclass(frozen=True)
class TiboPost:
    id: str
    text: str
    published_at: float
    quoted_text: str = ""
    truncated: bool = False

    @property
    def url(self):
        return f"https://x.com/{HANDLE}/status/{self.id}"


@dataclass(frozen=True)
class Timeline:
    posts: tuple[TiboPost, ...]
    source: str


def _post_id(link):
    if not isinstance(link, str):
        return None
    try:
        parsed = urlsplit(link)
    except ValueError:
        return None
    if parsed.scheme not in {"https", "http"} or parsed.username or parsed.password:
        return None
    if parsed.hostname not in {"x.com", "twitter.com", "www.twitter.com", "nitter.cf", "nitter.gq"}:
        return None
    match = _STATUS.fullmatch(parsed.path)
    return match[2] if match and match[1].lower() == HANDLE else None


def _timestamp(value, *, rss=False):
    try:
        stamp = parsedate_to_datetime(value) if rss else datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp.timestamp() if stamp.tzinfo is not None else None
    except (ValueError, TypeError, AttributeError, OverflowError):
        return None


def _post(identifier, text, stamp, quote=""):
    if not identifier or not text or stamp is None:
        return None
    # Snowflake creation time corroborates the source's date without relying
    # on the server's local timezone or an archive's day heading.
    expected = ((int(identifier) >> 22) + 1288834974657) / 1000
    if abs(expected - stamp) > 300:
        return None
    return TiboPost(identifier, text[:6000], expected, quote[:1600], len(text) > 6000 or len(quote) > 1600)


def _unique(posts):
    return tuple(sorted({post.id: post for post in posts if post is not None}.values(), key=lambda post: int(post.id)))[-MAX_POSTS:]


def parse_rss(payload: bytes) -> tuple[TiboPost, ...]:
    if len(payload) > MAX_BYTES or re.search(br"<!\s*(?:DOCTYPE|ENTITY)\b", payload, re.I):
        raise TiboSourceUnavailable("invalid_feed")
    try:
        root = ElementTree.fromstring(payload)
    except (ElementTree.ParseError, ValueError, RecursionError):
        raise TiboSourceUnavailable("invalid_feed") from None
    channel = root.find("channel")
    if channel is None or HANDLE not in (channel.findtext("title") or "").lower():
        raise TiboSourceUnavailable("wrong_account")
    posts = []
    for item in channel.findall("item")[:MAX_POSTS]:
        author = (item.findtext("{http://purl.org/dc/elements/1.1/}creator") or "").strip().lower().lstrip("@")
        if author != HANDLE or (item.findtext("title") or "").startswith("RT by @"):
            continue
        identifier = _post_id(item.findtext("link"))
        soup = BeautifulSoup(item.findtext("description") or "", "html.parser")
        quotes = [node.get_text(" ", strip=True) for node in soup.find_all("blockquote")]
        for node in soup.select("blockquote, script, style"):
            node.decompose()
        text = soup.get_text("\n", strip=True) or (item.findtext("title") or "")
        posts.append(_post(identifier, text, _timestamp(item.findtext("pubDate"), rss=True), "\n".join(quotes)))
    return _unique(posts)


def parse_archive(payload: bytes) -> tuple[TiboPost, ...]:
    if len(payload) > MAX_BYTES:
        raise TiboSourceUnavailable("invalid_archive")
    soup = BeautifulSoup(payload, "html.parser")
    posts = []
    for article in soup.select("article.tibo-post")[:MAX_POSTS]:
        link = article.select_one("a.tibo-source[href]")
        stamp = article.find("time", datetime=True)
        own = [p.get_text("\n", strip=True) for p in article.find_all("p", recursive=False)]
        if link is not None and stamp is not None:
            posts.append(_post(_post_id(link["href"]), "\n".join(own), _timestamp(stamp["datetime"])))
    return _unique(posts)


class TiboFeed:
    def __init__(self, settings, *, transport=None):
        self.reader = LinkReader(settings, transport=transport)
        self.transport = transport

    async def fetch(self):
        for source, url, kind in SOURCES:
            try:
                async with asyncio.timeout(12), httpx.AsyncClient(
                    transport=self.transport, trust_env=False, follow_redirects=False,
                    timeout=httpx.Timeout(8, connect=4),
                    headers={"User-Agent": "Kurisu Tibo Monitor/1.0", "Accept-Encoding": "identity", "Connection": "close"},
                ) as client:
                    response = await self.reader._fetch(client, httpx.URL(url), accept="application/rss+xml, application/xml, text/xml, text/html")
                    try:
                        if response.status_code != 200:
                            continue
                        allowed = {"application/rss+xml", "application/xml", "text/xml"} if kind == "rss" else {"text/html"}
                        if _content_type(response) not in allowed:
                            continue
                        payload = await _body(response, MAX_BYTES)
                    finally:
                        await response.aclose()
                posts = await asyncio.to_thread(parse_rss if kind == "rss" else parse_archive, payload)
                if posts:
                    return Timeline(posts, source)
            except (TiboSourceUnavailable, LinkReadUnavailable, httpx.HTTPError, TimeoutError, OSError, ValueError):
                continue
        raise TiboSourceUnavailable("all_sources_unavailable")
