"""Adapters for attributed, public X mirrors. Never import predictions or third-party labels."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from packages.core.tibo_feed import (
    HANDLE,
    MAX_BYTES,
    MAX_POSTS,
    TRUSTED,
    TiboPost,
    TiboSourceUnavailable,
    _CUT,
    _ERRORS,
    _asset,
    _author,
    _collect,
    _link,
    _snowflake,
    _status,
    _text_links,
    _timestamp,
    _unique,
    _visible,
)


def _checked_url(raw, post_id, author, stamp):
    if not isinstance(post_id, str) or not re.fullmatch(r"[1-9][0-9]{16,19}", post_id):
        return ""
    if not isinstance(author, str) or author.lower() not in TRUSTED:
        return ""
    if not isinstance(raw, str) or not raw.startswith(("https://x.com/", "https://twitter.com/")):
        return ""
    expected = f"https://x.com/{TRUSTED[author.lower()]}/status/{post_id}"
    if _status(raw) != expected or type(stamp) not in (int, float) or not 0 < stamp < 253402214400:
        return ""
    return expected if abs(_snowflake(post_id) - stamp) <= 300 else ""


def _plain(identifier, text):
    if not isinstance(text, str) or not text.strip() or "\x00" in text:
        return None
    text = text.strip()
    try:
        text.encode("utf-8")
    except UnicodeError:
        return None
    return TiboPost(
        identifier,
        text[:6000],
        _snowflake(identifier),
        links=_collect(_text_links(text), _link, 8),
        truncated=len(text) > 6000 or bool(_CUT.search(text)),
    )


def parse_tibo_reset(body: bytes):
    """Only the text node of a matching byline, original permalink, ID and UTC date."""
    if len(body) > MAX_BYTES:
        raise TiboSourceUnavailable("invalid_mirror")
    soup = BeautifulSoup(body.decode("utf-8"), "html.parser")
    posts = []
    parents = {}
    for row in soup.select("article.xp-row[data-id]")[:MAX_POSTS]:
        who = row.select_one(".xp-who")
        anchor = row.select_one("a.log-item-link[href]")
        stamp = row.select_one("time[datetime]")
        node = row.select_one("p.xp-text")
        if not (who and anchor and stamp and node) or row.select_one("article"):
            continue
        identifier = row["data-id"]
        if who.get_text(" ", strip=True).split()[-1:] != ["@" + HANDLE]:
            continue
        if not _checked_url(anchor["href"], identifier, HANDLE, _timestamp(stamp["datetime"])):
            continue
        for tag in node.select("script,style,[hidden],blockquote"):
            tag.decompose()
        if (post := _plain(identifier, _visible(node))) is None:
            continue
        posts.append(post)
        # /i/status/<id> doesn't establish authorship. Bind it only if the
        # parent is independently present on the same verified timeline.
        parent = row.select_one(".xp-replying a[href]")
        if parent and (url := _status(parent["href"])):
            parents[identifier] = url.rsplit("/", 1)[1]
    by_id = {p.id: p for p in posts}
    result = []
    for post in posts:
        parent = by_id.get(parents.get(post.id))
        if parent and int(parent.id) < int(post.id):
            post = replace(post, reply_author=HANDLE, reply_url=parent.url)
        result.append(post)
    return _unique(result)


def parse_news_history(body: bytes):
    """Public Codex Reset News v1 history. A stale cache is not a successful check."""
    if len(body) > MAX_BYTES:
        raise TiboSourceUnavailable("invalid_history")
    data = json.loads(body)
    if not (
        isinstance(data, dict)
        and data.get("api_version") == "v1"
        and data.get("available") is True
        and data.get("handle") == HANDLE
        and isinstance(data.get("items"), list)
        and type(data.get("stale")) is bool
    ):
        raise TiboSourceUnavailable("wrong_account")
    posts = []
    for row in data["items"][:MAX_POSTS]:
        if not isinstance(row, dict) or row.get("source_channel") != "x":
            continue
        if row.get("source") != f"https://x.com/{HANDLE}":
            continue
        if not _checked_url(row.get("url"), row.get("id"), HANDLE, _timestamp(row.get("published_at"))):
            continue
        post = _plain(row["id"], row.get("text"))
        if post:
            posts.append((post, row.get("stale", False) is not False))
    stale = data["stale"] or data.get("partial_stale", False) is not False
    current = [post for post, cached in posts if not cached]
    return _unique(current or [post for post, _ in posts]), bool(stale or (posts and not current))


def _verified_item(data):
    if not isinstance(data, dict) or data.get("reposted_by"):
        return ""
    account = data.get("author")
    if not isinstance(account, dict):
        return ""
    return _checked_url(
        data.get("url"), data.get("id"), account.get("screen_name"), data.get("created_timestamp")
    )


def _photos(item):
    media = item.get("media")
    if not isinstance(media, dict) or not isinstance(media.get("photos"), list):
        return ()
    return _collect([p.get("url") for p in media["photos"][:8] if isinstance(p, dict)], _asset, 4)


def parse_status(payload, url):
    """One public FxTwitter status. Validate the target and the quotation independently."""
    data = json.loads(payload)
    if not isinstance(data, dict) or data.get("code") != 200 or not url:
        return None
    item = data.get("tweet")
    if _verified_item(item) != url:
        return None
    post = _plain(item["id"], item.get("text"))
    if not post:
        return None
    post = replace(post, images=_photos(item))
    quote = item.get("quote")
    quote_url = _verified_item(quote)
    if quote_url and int(quote["id"]) < int(post.id) and (q := _plain(quote["id"], quote.get("text"))):
        post = replace(
            post,
            quoted_author=_author(quote_url),
            quote_url=quote_url,
            quoted_text=q.text[:1600],
            quote_images=_photos(quote),
            quote_links=q.links,
            truncated=post.truncated or q.truncated or len(q.text) > 1600,
        )
    author, mid = item.get("replying_to"), item.get("replying_to_status")
    if (
        isinstance(author, str)
        and author.lower() in TRUSTED
        and isinstance(mid, str)
        and re.fullmatch(r"[1-9][0-9]{16,19}", mid)
        and int(mid) < int(post.id)
    ):
        parent = TRUSTED[author.lower()]
        post = replace(post, reply_author=parent, reply_url=f"https://x.com/{parent}/status/{mid}")
    return post


async def public_status(feed, url):
    url = _status(url)
    if not url or _author(url).lower() not in TRUSTED:
        return None
    try:
        raw = await feed._request(
            "https://api.fxtwitter.com" + urlsplit(url).path, ("application/json",), 512 * 1024
        )
        return parse_status(raw, url)
    except (TiboSourceUnavailable, OverflowError, *_ERRORS):
        return None
