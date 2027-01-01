"""Read Tibo's public posts from bounded, explicitly identified timeline sources."""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, replace
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree

import httpx
from bs4 import BeautifulSoup

from packages.core.link_intent import normalize_link_url
from packages.core.link_reader import LinkReadUnavailable, LinkReader, _body, _content_type

HANDLE = "thsottiaux"
SOURCES = (
    ("nitter.cf", "https://nitter.cf/thsottiaux/rss", "rss"),
    ("nitter.gq", "https://nitter.gq/thsottiaux/rss", "rss"),
    ("tiboreset.com", "https://tiboreset.com/X-posts", "posts"),
    ("www.codexreset-news.com", "https://www.codexreset-news.com/api/v1/tibo/history?limit=30", "history"),
    ("codexreset.live", "https://codexreset.live/tibo/x", "archive"),
)
TRUSTED = {name.lower(): name for name in (HANDLE, "OpenAI", "OpenAIDevs", "ChatGPT")}
MAX_BYTES = 1024 * 1024
MAX_POSTS = 120
_STATUS = re.compile(r"/([A-Za-z0-9_]{1,15})/status/([1-9][0-9]{16,19})/?\Z")
_STATUS_HOSTS = {"x.com", "www.x.com", "twitter.com", "www.twitter.com", "nitter.cf", "nitter.gq"}
_URL = re.compile(r'https?://[^\s<>"\']+')
_CUT = re.compile(r"(?:…|\.{3}|\[\s*(?:…|\.{3}|truncated)\s*\]|\b(?:show|read) more)\s*$", re.I)
_ERRORS = (LinkReadUnavailable, httpx.HTTPError, TimeoutError, OSError, ValueError, RecursionError)


class TiboSourceUnavailable(Exception):
    def __init__(self, code, *, sources=()):
        super().__init__(code)
        self.sources = tuple(sources)


class _Blocked(LinkReadUnavailable):
    pass


@dataclass(frozen=True)
class TiboPost:
    id: str
    text: str
    published_at: float
    quoted_text: str = ""
    truncated: bool = False
    quoted_author: str = ""
    quote_url: str = ""
    reply_url: str = ""
    links: tuple[str, ...] = ()
    images: tuple[str, ...] = ()
    quote_links: tuple[str, ...] = ()
    quote_images: tuple[str, ...] = ()
    reply_author: str = ""

    @property
    def url(self):
        return f"https://x.com/{HANDLE}/status/{self.id}"


@dataclass(frozen=True)
class Timeline:
    posts: tuple[TiboPost, ...]
    source: str
    sources: tuple[dict, ...] = ()
    stale: bool = False
    detail_ids: frozenset[str] | None = None


def _status(value):
    """Canonical status URL only. A display name or mention is never an identity."""
    if not isinstance(value, str):
        return ""
    if value.startswith("/") and not value.startswith("//"):
        value = "https://x.com" + value
    try:
        parsed = urlsplit(normalize_link_url(value))
    except ValueError:
        return ""
    match = _STATUS.fullmatch(parsed.path)
    if parsed.hostname not in _STATUS_HOSTS or not match:
        return ""
    handle = TRUSTED.get(match[1].lower(), match[1])
    return f"https://x.com/{handle}/status/{match[2]}"


def _author(url):
    return url.split("/")[3] if url else ""


def _post_id(link):
    url = _status(link)
    return url.rsplit("/", 1)[1] if _author(url) == HANDLE else None


def _link(value):
    try:
        value = normalize_link_url(value)
    except ValueError:
        return ""
    if re.fullmatch(r"https://nitter\.(?:cf|gq)/t\.co/\w+", value):
        return "https://t.co/" + value.rsplit("/", 1)[1]
    if urlsplit(value).hostname in _STATUS_HOSTS:
        return _status(value)
    return value if value.startswith("https://") else ""


def _asset(value):
    """Map Nitter's encoded image path back to the public photo CDN only."""
    if not isinstance(value, str) or len(value) > 2048:
        return ""
    value = re.sub(r"^(?:https://nitter\.(?:cf|gq))?/pic/", "", value)
    value = unquote(value)
    if value.startswith("media/"):
        value = "https://pbs.twimg.com/" + value
    if re.fullmatch(
        r"https://pbs\.twimg\.com/media/[\w-]{1,128}(?:\.(?:png|webp|jpe?g))?"
        r"(?:\?(?:format=(?:jpe?g|png|webp)|name=[a-z0-9]+)(?:&(?:format=(?:jpe?g|png|webp)|name=[a-z0-9]+))?)?",
        value,
        re.ASCII | re.I,
    ):
        return value
    return ""


def _collect(values, validate, limit):
    if not isinstance(values, (tuple, list)):
        return ()
    return tuple(dict.fromkeys(result for value in values[:64] if (result := validate(value))))[:limit]


def _text_links(text):
    return [link.rstrip(".,:;!?)]。…") for link in _URL.findall(text)]


def _attachments(container, text, exclude=()):
    urls = [a["href"] for a in container.select("a[href]")[:40]]
    images = [img["src"] for img in container.select("img[src]")[:16]]
    links = _collect(urls + _text_links(text), _link, 16)
    return tuple(link for link in links if link not in exclude)[:8], _collect(images, _asset, 4)


def _quote_identity(author, link):
    url = _status(link)
    if not url or not isinstance(author, str) or _author(url).lower() != author.lower().lstrip("@"):
        return "", ""
    return _author(url), url


def _legacy_quote(text):
    # Older rows flattened the Nitter heading and footer into the quote.
    heading = re.match(r"^[^@\n]{1,100}\(@([A-Za-z0-9_]{1,15})\)\s", text)
    footer = re.search(r"\s—\s+(https://\S+)\s*$", text)
    if heading and footer and heading[1].lower() in TRUSTED and text.count("— https://") == 1:
        return _quote_identity(heading[1], footer[1])
    return "", ""


def post_meta(post):
    result = {}
    for key in (
        "quoted_author",
        "quote_url",
        "reply_url",
        "reply_author",
        "links",
        "images",
        "quote_links",
        "quote_images",
    ):
        value = getattr(post, key)
        if value:
            result[key] = list(value) if isinstance(value, tuple) else value
    return result


def restore_post(row, meta):
    meta = meta if isinstance(meta, dict) else {}
    text, quote = row["text"], row["quoted_text"] or ""
    author, url = _quote_identity(meta.get("quoted_author"), meta.get("quote_url"))
    if not meta:
        author, url = _legacy_quote(quote)
    reply = _status(meta.get("reply_url"))
    reply_author = meta.get("reply_author")
    return TiboPost(
        str(row["post_id"]),
        text,
        row["published_at"],
        quote,
        bool(row["truncated"]),
        author,
        url,
        reply,
        _collect(meta.get("links", _text_links(text)), _link, 8),
        _collect(meta.get("images"), _asset, 4),
        _collect(meta.get("quote_links", _text_links(quote)), _link, 8),
        _collect(meta.get("quote_images"), _asset, 4),
        _author(reply)
        or (reply_author if isinstance(reply_author, str) and reply_author.lower() in TRUSTED else ""),
    )


def _extends(short, long):
    prefix = " ".join(_CUT.sub("", short).split())
    return " ".join(long.split()).startswith(prefix)


def _same_body(left, right):
    # Some providers strip the platform's leading reply addresses. Only
    # accept an exact remainder, never use @text as a reply or author ID.
    if _extends(left, right) or _extends(right, left):
        return True

    def strip_addresses(value):
        return re.sub(r"^(?:@[a-zA-Z0-9_]{1,15}\s+)+", "", value).strip()

    return bool(left and right) and (strip_addresses(left) == right or strip_addresses(right) == left)


def same_post(old, new):
    return (
        old.id == new.id
        and not (old.quote_url and new.quote_url and old.quote_url != new.quote_url)
        and _same_body(old.text, new.text)
    )


def richer_post(old, new):
    """Merge observations of one status without transferring attribution between quotes."""
    if not same_post(old, new):
        return old

    # Keep the quotation, the handle, and the URL from the same observation.
    # In particular, don't attach a verified byline to a longer unverified text.
    quote = old
    if not old.quoted_text or (
        new.quoted_text
        and _extends(old.quoted_text, new.quoted_text)
        and (new.quote_url or not old.quote_url)
        and (old.truncated or (new.quote_url and not old.quote_url))
    ):
        quote = new if new.quoted_text or not old.quote_url else old
    clipped_quote = bool(
        quote.quoted_text
        and (_CUT.search(quote.quoted_text) or (quote.truncated and len(quote.quoted_text) >= 1600))
    )
    recovered = old.truncated and not new.truncated and _extends(old.text, new.text)
    if old.quote_url and old.truncated and not new.quoted_text and not _CUT.search(old.text):
        recovered = False
    primary = new if recovered else old
    same_quote = old.quote_url and old.quote_url == new.quote_url
    return replace(
        primary,
        quoted_text=quote.quoted_text,
        quoted_author=quote.quoted_author,
        quote_url=quote.quote_url,
        quote_links=tuple(dict.fromkeys(old.quote_links + new.quote_links))[:8]
        if same_quote
        else quote.quote_links,
        quote_images=tuple(dict.fromkeys(old.quote_images + new.quote_images))[:4]
        if same_quote
        else quote.quote_images,
        reply_url=old.reply_url or new.reply_url,
        reply_author=old.reply_author or new.reply_author,
        links=tuple(dict.fromkeys(old.links + new.links))[:8],
        images=tuple(dict.fromkeys(old.images + new.images))[:4],
        truncated=primary.truncated or clipped_quote,
    )


def _timestamp(value, *, rss=False):
    try:
        stamp = parsedate_to_datetime(value) if rss else datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp.timestamp() if stamp.tzinfo is not None else None
    except (ValueError, TypeError, AttributeError, OverflowError, OSError):
        return None


def _snowflake(identifier):
    return ((int(identifier) >> 22) + 1288834974657) / 1000


def _visible(node):
    for br in node.find_all("br"):
        br.replace_with("\n")
    for paragraph in node.find_all("p"):
        paragraph.insert_after("\n")
    return "\n".join(line.strip() for line in node.get_text().splitlines() if line.strip())


def _quote(node):
    for child in node.select("blockquote, .quote, .tibo-quote"):
        child.decompose()
    heading = node.select_one("b, strong, .username, .quote-author")
    label = heading.get_text(" ", strip=True) if heading else ""
    handle = re.search(r"@([A-Za-z0-9_]{1,15})\)?$", label)
    link = node.select_one(
        "footer a[href], cite a[href], a.quote-link[href], a.tibo-quote-source[href], .tweet-date a[href]"
    )
    url = _status(node.get("cite") or (link and link["href"]))
    author, url = _quote_identity(handle[1] if handle else node.get("data-author"), url)
    if author and heading:
        heading.decompose()
    for child in node.select("footer, cite, .quote-link, .tibo-quote-source"):
        child.decompose()
    # Quoted posts have their own link cards too. Their preview copy and media
    # must not become evidence attributed to the quoted account.
    if rule := node.find("hr"):
        for sibling in list(rule.next_siblings):
            sibling.extract()
    text = _visible(node)
    links, images = _attachments(node, text, (url,))
    return text, author, url, links, images


def _parse_post(identifier, stamp, body, *, archive=False, title="", reply=""):
    # Snowflake creation time corroborates the source's date independently.
    if not identifier or stamp is None or abs(_snowflake(identifier) - stamp) > 300:
        return None
    for node in body.select("script, style, [hidden], .tibo-source, .community-note"):
        node.decompose()
    for node in body.select("p > b:first-child"):
        if node.parent and node.get_text(strip=True).lower().startswith("community note:"):
            node.parent.decompose()
    marked = body.select_one(".truncated, .show-more, [data-truncated=true]") is not None
    quote = body.select_one("blockquote, .quote, .tibo-quote")
    quoted, author, url, qlinks, qimages = _quote(quote) if quote else ("", "", "", (), ())
    for node in body.select("blockquote, .quote, .tibo-quote"):
        node.decompose()
    for node in body.select(".replying-to, .tibo-reply, .reply-to, [rel~=in-reply-to]"):
        if node.parent is None:
            continue
        anchor = node if node.has_attr("href") else node.select_one("a[href]")
        reply = reply or _status(anchor and anchor["href"])
        node.decompose()
    reply = reply or _status(body.get("data-reply-url"))
    reply_handle = re.match(r"R to @([A-Za-z0-9_]{1,15}):", title, re.I)
    parent = _author(reply) or (TRUSTED.get(reply_handle[1].lower(), "") if reply_handle else "")
    own_url = f"https://x.com/{HANDLE}/status/{identifier}"
    # Nitter places link previews and polls after a rule. Keep their URL, not the card copy.
    anchors = [a["href"] for a in body.select("a[href]")[:40]]
    rule = body.find("hr")
    if rule:
        for sibling in list(rule.next_siblings):
            sibling.extract()
    if archive:
        text = "\n".join(_visible(p) for p in body.find_all("p", recursive=False)).strip()
    else:
        text = _visible(body) or re.sub(r"^(?:R to @\w+:|Pinned:)\s*", "", title)
    links, images = _attachments(body, text, (own_url, reply, url))
    links = tuple(x for x in _collect([*links, *anchors], _link, 16) if x not in (own_url, reply, url))[:8]
    if not text and not images and not quoted:
        return None
    clipped = (
        len(text) > 6000
        or len(quoted) > 1600
        or _CUT.search(text)
        or _CUT.search(quoted)
        or marked
        or body.get("data-truncated") == "true"
        or (quote is not None and not (quoted or qimages))
    )
    return TiboPost(
        identifier,
        text[:6000],
        _snowflake(identifier),
        quoted[:1600],
        bool(clipped),
        author,
        url,
        reply,
        links,
        images,
        qlinks,
        qimages,
        parent,
    )


def _unique(posts):
    return tuple(
        sorted({post.id: post for post in posts if post is not None}.values(), key=lambda post: int(post.id))
    )[-MAX_POSTS:]


def parse_rss(payload: bytes) -> tuple[TiboPost, ...]:
    if (
        len(payload) > MAX_BYTES
        or b"\x00" in payload
        or re.search(rb"<!\s*(?:DOCTYPE|ENTITY)\b", payload, re.I)
    ):
        raise TiboSourceUnavailable("invalid_feed")
    try:
        root = ElementTree.fromstring(payload)
    except (ElementTree.ParseError, ValueError, RecursionError, LookupError):
        raise TiboSourceUnavailable("invalid_feed") from None
    channel = root.find("channel")
    if channel is None or HANDLE not in (channel.findtext("title") or "").lower():
        raise TiboSourceUnavailable("wrong_account")
    posts = []
    for item in channel.findall("item")[:MAX_POSTS]:
        author = (
            (item.findtext("{http://purl.org/dc/elements/1.1/}creator") or "").strip().lower().lstrip("@")
        )
        title = item.findtext("title") or ""
        if author != HANDLE or title.startswith("RT by @"):
            continue
        identifier = _post_id(item.findtext("link"))
        soup = BeautifulSoup(item.findtext("description") or "", "html.parser")
        rel = item.find("{*}in-reply-to")
        reply = _status(rel.get("href") or rel.get("ref") or rel.text) if rel is not None else ""
        post = _parse_post(
            identifier, _timestamp(item.findtext("pubDate"), rss=True), soup, title=title, reply=reply
        )
        if post:
            media = [tag.get("url") for tag in item if tag.tag.split("}")[-1] in {"enclosure", "content"}]
            posts.append(replace(post, images=_collect([*post.images, *media], _asset, 4)))
    return _unique(posts)


def parse_archive(payload: bytes) -> tuple[TiboPost, ...]:
    if len(payload) > MAX_BYTES:
        raise TiboSourceUnavailable("invalid_archive")
    soup = BeautifulSoup(payload, "html.parser")
    posts = []
    for article in soup.select("article.tibo-post")[:MAX_POSTS]:
        link = article.select_one("a.tibo-source[href]")
        stamp = article.find("time", datetime=True)
        if link is not None and stamp is not None:
            posts.append(
                _parse_post(_post_id(link["href"]), _timestamp(stamp["datetime"]), article, archive=True)
            )
    return _unique(posts)


def _partial(post):
    return (
        post.truncated
        or (post.quote_url and not post.quoted_text)
        or (
            not post.quoted_text
            and any(_status(url) or url.startswith("https://t.co/") for url in post.links)
        )
    )


_RSS_HOSTS = frozenset(name for name, _, kind in SOURCES if kind == "rss")


def _merge(readings, *, include_stale=False):
    by_id = {}
    # A delayed RSS feed can still carry a missing quote for a status
    # independently seen in a current feed. It cannot advance the cursor.
    for info, posts in sorted(readings, key=lambda r: r[0]["status"] != "ok"):
        for post in posts:
            old = by_id.get(post.id)
            if not include_stale and info["status"] != "ok" and not (old and info["name"] in _RSS_HOSTS):
                continue
            by_id[post.id] = richer_post(old, post) if old else post
    return _unique(by_id.values())


class TiboFeed:
    def __init__(self, settings, *, transport=None, known_posts=None, clock=time.time):
        self.reader = LinkReader(settings, transport=transport)
        self.transport = transport
        self.known_posts = known_posts
        self.clock = clock

    async def _request(self, url, types, limit=MAX_BYTES):
        # Only fixed timeline/status hosts and separately validated photo URLs reach here.
        async with (
            asyncio.timeout(10),
            httpx.AsyncClient(
                transport=self.transport,
                trust_env=False,
                follow_redirects=False,
                timeout=httpx.Timeout(6, connect=4),
                headers={
                    "User-Agent": "Kurisu Tibo Monitor/1.0",
                    "Accept-Encoding": "identity",
                    "Connection": "close",
                },
            ) as client,
        ):
            response = await self.reader._fetch(client, httpx.URL(url), accept=", ".join(types))
            try:
                if response.status_code in (401, 403, 429):
                    raise _Blocked("unavailable")
                if response.status_code != 200 or _content_type(response) not in types:
                    raise LinkReadUnavailable("unavailable")
                return await _body(response, limit)
            finally:
                await response.aclose()

    async def _read_source(self, source, now, latest):
        from packages.core.tibo_mirrors import parse_news_history, parse_tibo_reset

        name, url, kind = source
        info = {"name": name, "latest": None, "count": 0, "status": "error"}
        try:
            types = ("text/html",)
            cached = False
            if kind == "rss":
                types = ("application/rss+xml", "application/xml", "text/xml")
            elif kind == "history":
                types = ("application/json",)
            raw = await self._request(url, types)
            if kind == "history":
                posts, cached = await asyncio.to_thread(parse_news_history, raw)
            else:
                parser = {"rss": parse_rss, "posts": parse_tibo_reset, "archive": parse_archive}[kind]
                posts = await asyncio.to_thread(parser, raw)
        except _Blocked:
            info["status"] = "blocked"
        except (TiboSourceUnavailable, ValueError, RecursionError, OverflowError):
            info["status"] = "invalid"
        except _ERRORS:
            pass
        else:
            if now is not None:
                posts = tuple(p for p in posts if 0 < p.published_at <= now + 300)
            if not posts:
                info["status"] = "empty"
            else:
                stamp = max(p.published_at for p in posts)
                # A silent account is not itself a failure. An expired historical
                # snapshot, an explicit cache warning or a receding cursor is.
                if now is not None and kind in ("history", "archive"):
                    from packages.core.tibo_archive import MAX_AGE

                    cached = cached or stamp < now - MAX_AGE
                info.update(
                    latest=stamp, count=len(posts), status="stale" if cached or stamp < latest else "ok"
                )
                return info, posts
        return info, ()

    async def fetch(self):
        """Poll independent timelines together. Stateless reads can stop at a complete RSS page."""
        monitor = self.known_posts is not None
        now = self.clock() if monitor else None
        known = self.known_posts() if monitor else {}
        latest = max(known.values(), default=0)
        readings = []
        if monitor:
            # RSS carries full media. The public mirrors also include replies,
            # which may arrive in different orders or be missing in one feed.
            primary = [s for s in SOURCES if s[2] != "archive"]
            readings.extend(await asyncio.gather(*(self._read_source(s, now, latest) for s in primary)))
        else:
            for source in SOURCES:
                if source[2] == "archive":
                    continue
                readings.append(await self._read_source(source, now, latest))
                merged = _merge(readings)
                if merged and not any(_partial(p) for p in merged[-12:]):
                    break
        if not any(info["status"] == "ok" for info, _ in readings):
            for source in SOURCES:
                if source[2] == "archive":
                    readings.append(await self._read_source(source, now, latest))

        sources = tuple(info for info, _ in readings)
        usable = [info for info in sources if info["status"] == "ok"]
        origins = usable or [info for info in sources if info["count"]]
        if not origins:
            raise TiboSourceUnavailable("all_sources_unavailable", sources=sources)
        winner = max(origins, key=lambda info: info["latest"])
        posts = _merge(readings, include_stale=not usable)
        full = {
            p.id for info, batch in readings if info["name"] in _RSS_HOSTS for p in batch if not _partial(p)
        }
        missing = frozenset(p.id for p in posts if p.id not in full or _partial(p))
        return Timeline(posts, winner["name"], sources, not usable, missing if monitor else None)

    async def details(self, batch):
        from packages.core.tibo_mirrors import public_status

        slots = asyncio.Semaphore(2)

        async def one(item):
            async with slots:
                try:
                    async with asyncio.timeout(5):
                        return await public_status(self, item.url)
                except TimeoutError:
                    return None

        results = await asyncio.gather(*(one(p) for p in batch))
        return {p.id: p for p in results if p}

    async def enrich(self, post, *, history=()):
        from packages.core.tibo_sources import enrich

        return await enrich(self, post, history)
