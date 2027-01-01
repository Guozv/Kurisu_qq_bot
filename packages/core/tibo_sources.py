"""Optional, bounded context for an already-attributed Tibo post."""

from __future__ import annotations

import asyncio
import base64
import io
import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from PIL import Image, ImageOps

from packages.core.link_reader import LinkReadUnavailable
from packages.core.tibo_feed import (
    HANDLE,
    TRUSTED,
    _ERRORS,
    _asset,
    _attachments,
    _author,
    _link,
    _quote_identity,
    _snowflake,
    _status,
    _timestamp,
    _visible,
)

_PUBLISHERS = {
    "openai.com",
    "www.openai.com",
    "developers.openai.com",
    "platform.openai.com",
    "help.openai.com",
    "status.openai.com",
    "cookbook.openai.com",
}
_PHOTO_TYPES = ("image/jpeg", "image/png", "image/webp")


def _official(value):
    url = _link(value)
    if url and urlsplit(url).hostname in _PUBLISHERS:
        return url
    return ""


_SHORT = re.compile(r"https://t\.co/[A-Za-z0-9]{1,32}")


def _article_policy(start):
    # The exact t.co URL may be the initial hop. It can never serve as an
    # authority; all other hops must be approved before DNS/HTTP.
    def check(value):
        if value == start and _SHORT.fullmatch(start):
            return
        if not _official(value):
            raise LinkReadUnavailable("untrusted_publisher")

    return check


def _trusted(value):
    url = _status(value)
    return url if _author(url).lower() in TRUSTED else ""


def _jpeg(payload):
    with Image.open(io.BytesIO(payload), formats=("JPEG", "PNG", "WEBP")) as source:
        if (
            source.width * source.height > 16_000_000
            or max(source.size) > 8192
            or getattr(source, "is_animated", False)
        ):
            return ""
        source.load()
        source.thumbnail((1568, 1568), Image.Resampling.LANCZOS)
        rgb = ImageOps.exif_transpose(source).convert("RGB")
        rgb.info.clear()
        output = io.BytesIO()
        rgb.save(output, "JPEG", quality=85)
        return "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode("ascii")


def _tweet(node):
    """Require both the mirror's byline and its permalink. Ignore suggested replies."""
    if not node:
        return None
    name = node.select_one(".tweet-header .username")
    anchor = node.select_one(".tweet-header .tweet-date a[href]")
    content = node.select_one(".tweet-content")
    if not name or not anchor or not content:
        return None
    url = _trusted(anchor["href"])
    if not url or name.get_text(strip=True).lower() != "@" + _author(url).lower():
        return None
    text = _visible(content)
    links, _ = _attachments(content, text, (url,))
    photos = tuple(
        img["src"] for img in node.select(".attachments img[src]")[:4] if not img.find_parent(class_="quote")
    )
    quote = node.select_one(".quote .quote-link[href]")
    if quote and (target := _trusted(quote["href"])):
        links += (target,)
    return url, text[:6000], links, photos


def _thread(payload, url):
    soup = BeautifulSoup(payload, "html.parser")
    main = _tweet(soup.select_one(".main-tweet"))
    if not main or main[0] != url:
        return None, None
    ancestors = soup.select(".before-tweet .timeline-item")
    return main, _tweet(ancestors[-1]) if ancestors else None


async def _status_page(feed, url):
    # Never request a feed-supplied hostname. The path has passed _trusted().
    for host in ("nitter.cf", "nitter.gq"):
        try:
            body = await feed._request(f"https://{host}{urlsplit(url).path}", ("text/html",))
            main, parent = await asyncio.to_thread(_thread, body, url)
            if main:
                return main, parent
        except _ERRORS:
            continue
    # A verified public JSON status can still provide a quoted announcement
    # when both HTML timeline providers are unavailable.
    from packages.core.tibo_mirrors import public_status

    item = await public_status(feed, url)
    if item:
        links = list(item.links)
        if item.quote_url:
            links.append(item.quote_url)
        return (url, item.text, tuple(links), item.images), None
    return None, None


async def enrich(feed, post, history):
    results, articles, photos, pending = [], {}, {}, []
    history = {item.url: item for item in history[-120:]}
    seen = {post.url}

    def add(kind, author, url, text, stamp, **extra):
        results.append(
            dict(
                id=f"ref{len(results) + 1}",
                kind=kind,
                author=author,
                url=url,
                text=text,
                published_at=stamp,
                **extra,
            )
        )

    def collect(author, links, images, stamp):
        for value in links[:8]:
            if target := _trusted(value):
                pending.append(target)
            elif len(articles) < 2 and (_official(value) or _SHORT.fullmatch(value)):
                articles[value] = value in post.links
        for value in images[:4]:
            if len(photos) < 4 and (image := _asset(value)):
                photos.setdefault(image, (author, stamp))

    def discover(item):
        if parent := _trusted(item.reply_url):
            pending.append(parent)
        collect(HANDLE, item.links, item.images, item.published_at)
        author, url = _quote_identity(item.quoted_author, item.quote_url)
        if url and _trusted(url):
            if item is post and item.quoted_text:
                seen.add(url)
            else:
                pending.append(url)
            collect(author, item.quote_links, item.quote_images, _snowflake(url.split("/")[-1]))

    discover(post)
    try:
        async with asyncio.timeout(20):
            cached = {}
            if post.reply_author.lower() in TRUSTED and not post.reply_url and _trusted(post.url):
                _, parent = await _status_page(feed, post.url)
                if parent and _author(parent[0]).lower() == post.reply_author.lower():
                    cached[parent[0]] = parent
                    pending.insert(0, parent[0])

            # At most three references total, including failed lookups. Only an
            # explicit link, quoted status or verified parent can extend the chain.
            remaining = 3
            while pending and remaining:
                url = pending.pop(0)
                if url in seen:
                    continue
                seen.add(url)
                remaining -= 1
                author = _author(url)
                stamp = _snowflake(url.split("/")[-1])
                if stamp > post.published_at:
                    continue
                if url in history and not history[url].truncated:
                    item = history[url]
                    add("related", author, url, item.text, item.published_at)
                    discover(item)
                    continue
                main = cached.get(url)
                if not main:
                    main, parent = await _status_page(feed, url)
                    if parent:
                        cached[parent[0]] = parent
                        pending.append(parent[0])
                if main:
                    _, text, links, images = main
                    add("related", author, url, text, stamp)
                    collect(author, links, images, stamp)

            for url, direct in articles.items():
                try:
                    page = await feed.reader.read(url, url_policy=_article_policy(url))
                    if page.url not in seen and _official(page.url):
                        seen.add(page.url)
                        add(
                            "article",
                            "OpenAI",
                            page.url,
                            page.text[:6000],
                            _timestamp(page.published_at),
                            direct=direct,
                        )
                except _ERRORS:
                    continue

            for url, (author, stamp) in photos.items():
                try:
                    payload = await feed._request(url, _PHOTO_TYPES, 5 * 1024 * 1024)
                    jpeg = await asyncio.to_thread(_jpeg, payload)
                    if jpeg:
                        add("image", author, url, "", stamp, image_url=jpeg)
                except (*_ERRORS, Image.DecompressionBombError, SyntaxError, EOFError):
                    continue
    except TimeoutError:
        pass
    return results
