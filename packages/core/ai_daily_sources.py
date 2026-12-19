"""Public inputs for the owner's AI digest. All requests go to two fixed HTTPS origins."""
import asyncio
import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, timedelta
from urllib.parse import urlsplit

import httpx
from bs4 import BeautifulSoup

from packages.core.link_intent import LinkIntentError, normalize_link_url
from packages.core.search_evidence import canonical_url

ORIGIN = "https://zizb.ai/zh"
CHANNELS = {"news": "行业", "coding-tips": "编程工具", "coding": "编程实践", "oss": "开源", "product": "产品"}
PAPERS = "https://huggingface.co/api/daily_papers"
MAX_BYTES = 2 * 1024 * 1024
WEEK = timedelta(days=6)


class FeedUnavailable(Exception):
    """Do not forward provider responses or errors to QQ."""


@dataclass(frozen=True)
class Story:
    section: str
    title: str
    text: str
    url: str
    paper_date: str = ""
    related: str = ""
    published_date: str = ""
    event_key: str = ""


@dataclass(frozen=True)
class Edition:
    day: date
    stories: tuple[Story, ...]
    channels: tuple[str, ...]
    attribution: str = "资讯选自 AI早报"

    @property
    def capacity(self):
        papers = sum(bool(s.paper_date) for s in self.stories)
        return min(12, len(self.stories) - papers + min(2, papers))


def _clean(value, limit):
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _issues(xml, today):
    if b"<!DOCTYPE" in xml.upper() or b"<!ENTITY" in xml.upper():
        raise FeedUnavailable
    try:
        root = ET.fromstring(xml)
    except (ET.ParseError, ValueError, LookupError):
        raise FeedUnavailable from None
    # Never follow a URL supplied by the feed. Reconstruct only recognized editions.
    allowed = {f"{ORIGIN}/{channel}/{day}": (day, channel)
               for day in (today, today - timedelta(days=1)) for channel in CHANNELS}
    found = {}
    for item in root.findall("./channel/item"):
        link = (item.findtext("link") or "").strip().rstrip("/")
        if link in allowed:
            day, channel = allowed[link]
            found.setdefault(day, set()).add(channel)
    return found


def _news(page, channel, day):
    soup = BeautifulSoup(page, "html.parser")
    canonical = soup.select_one('link[rel="canonical"][href]')
    if not canonical or canonical["href"].rstrip("/") != f"{ORIGIN}/{channel}/{day}":
        return []
    rows = []
    # it-t-* is the site's repeated Top 3. it-i-* contains the actual story and caveats.
    for block in soup.select('article section div[id^="it-i-"]')[:16]:
        anchor = block.select_one("h3 a[href]")
        if not anchor:
            continue
        title = _clean(anchor.get_text(" ", strip=True).removesuffix("↗"), 150)
        try:
            url = normalize_link_url(anchor["href"])
        except LinkIntentError:
            continue
        if not title or len(url) > 900 or urlsplit(url).hostname == "zizb.ai":
            continue
        related = ""
        for link in block.select("a[href]"):
            try:
                candidate = normalize_link_url(link["href"])
            except LinkIntentError:
                continue
            if len(candidate) <= 900 and canonical_url(candidate) != canonical_url(url):
                related = candidate
                break
        for tag in block.select("h3, button, svg, script, style, a"):
            tag.decompose()
        text = _clean(block.get_text(" ", strip=True).removesuffix("来源"), 1600)
        if text:
            rows.append(Story(CHANNELS[channel], title, text, url, related=related))
    return rows


def _papers(body, day):
    rows = []
    data = json.loads(body)
    for entry in data[:20] if isinstance(data, list) else ():
        paper = entry.get("paper") if isinstance(entry, dict) else None
        if not isinstance(paper, dict):
            continue
        pid = paper.get("id")
        if not isinstance(pid, str) or not re.fullmatch(r"\d{4}\.\d{4,5}(?:v\d+)?", pid):
            continue
        try:
            published = date.fromisoformat(str(paper.get("publishedAt"))[:10])
        except ValueError:
            continue
        title, text = _clean(paper.get("title"), 200), _clean(paper.get("summary"), 1800)
        if day - WEEK <= published <= day and title and text:
            rows.append(Story("论文", title, text, f"https://arxiv.org/abs/{pid}", published.isoformat()))
    return rows


async def _fetch(client, url):
    try:
        async with asyncio.timeout(15), client.stream("GET", url) as response:
            if response.status_code != 200:
                raise FeedUnavailable
            data = bytearray()
            async for chunk in response.aiter_bytes(65536):
                if len(data) + len(chunk) > MAX_BYTES:
                    raise FeedUnavailable
                data.extend(chunk)
            return bytes(data)
    except (httpx.HTTPError, OSError, TimeoutError):
        raise FeedUnavailable from None


async def collect(today, excluded=(), *, latest=False, partial=False, transport=None, previous_titles=()):
    """Wait for the current issue; only an explicit first delivery may use yesterday."""
    seen = set(excluded)
    stories = []
    channels = []
    slots = asyncio.Semaphore(3)

    async def read_channel(channel):
        async with slots:
            try:
                raw = await _fetch(client, f"{ORIGIN}/{channel}/{day}")
                return await asyncio.to_thread(_news, raw, channel, day)
            except (FeedUnavailable, ValueError, RecursionError):
                return []

    def add(rows):
        for row in rows:
            key = canonical_url(row.url)
            if key not in seen:
                seen.add(key)
                stories.append(row)

    async with httpx.AsyncClient(transport=transport, timeout=10, follow_redirects=False,
                                 trust_env=False, headers={"User-Agent": "Kurisu-AI-Daily/1.0"}) as client:
        issues = _issues(await _fetch(client, f"{ORIGIN}/rss.xml"), today)
        day = max(issues, default=today) if latest else today
        available = [c for c in CHANNELS if c in issues.get(day, ())]
        if not available or (not partial and len(available) < len(CHANNELS)):
            raise FeedUnavailable
        pages = await asyncio.gather(*(read_channel(c) for c in available))
        for channel, rows in zip(available, pages, strict=True):
            if rows:
                channels.append(channel)
                add(rows)
        if not stories or (not partial and len(channels) < len(CHANNELS)):
            raise FeedUnavailable
        news_count = len(stories)
        for age in range(7):
            try:
                raw = await _fetch(client, f"{PAPERS}?date={day - timedelta(days=age)}&limit=18")
                add(_papers(raw, day))
            except (FeedUnavailable, ValueError, RecursionError):
                break  # A paper feed outage must not cancel an otherwise useful issue.
            if len(stories) - news_count >= 6:
                break
    attribution = "资讯选自 AI早报"
    if any(story.paper_date for story in stories):
        attribution += " · 论文候选来自 Hugging Face Daily Papers"
    return Edition(day, tuple(stories[:news_count + 18]), tuple(channels), attribution)
