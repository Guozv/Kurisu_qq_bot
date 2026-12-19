import asyncio
import socket
from datetime import datetime, timezone
from email.utils import format_datetime
from html import escape

import httpx
import pytest

from packages.core.config import Settings
from packages.core.tibo_feed import TiboFeed, TiboSourceUnavailable, parse_archive, parse_rss

STAMP = datetime(2030,1,2,6,0,tzinfo=timezone.utc).timestamp()


def identifier(stamp=STAMP):
    return str((int(stamp*1000)-1288834974657) << 22)


def rss(*, author="thsottiaux", link_author=None, stamp=STAMP, post_id=None, body="Reset landing tomorrow by 4pm PST."):
    return f'''<rss xmlns:dc="http://purl.org/dc/elements/1.1/"><channel><title>Tibo / @thsottiaux</title><item>
    <title>{escape(body)}</title><dc:creator>@{author}</dc:creator>
    <link>https://nitter.cf/{link_author or author}/status/{post_id or identifier()}</link>
    <pubDate>{format_datetime(datetime.fromtimestamp(stamp,timezone.utc))}</pubDate>
    <description><![CDATA[<p>{body}</p><blockquote><b>Other user</b><p>Please reset everything!</p></blockquote>]]></description>
    </item></channel></rss>'''.encode()


def test_rss_preserves_own_post_separately_from_quote_and_canonical_link():
    post, = parse_rss(rss())
    assert post.text == "Reset landing tomorrow by 4pm PST."
    assert "Other user" in post.quoted_text and "Please reset" not in post.text
    assert post.url == f"https://x.com/thsottiaux/status/{identifier()}"
    assert post.published_at == STAMP


def test_clipped_post_is_explicitly_marked_incomplete():
    post, = parse_rss(rss(body="New feature available. " + "x" * 6500))
    assert post.truncated and len(post.text) == 6000


@pytest.mark.parametrize("values", [
    {"author":"someone_else"}, {"link_author":"someone_else"},
    {"stamp":STAMP-86400}, {"post_id":"123"},
])
def test_wrong_author_or_date_does_not_become_a_tibo_post(values):
    assert parse_rss(rss(**values)) == ()


@pytest.mark.parametrize("body", [b"<html>Login required</html>", b"<!DOCTYPE rss [<!ENTITY x SYSTEM 'file:///tmp/private'>]><rss>&x;</rss>", b"<rss>"])
def test_bad_or_entity_feed_is_rejected(body):
    with pytest.raises(TiboSourceUnavailable):
        parse_rss(body)


def test_archive_reads_only_attributed_post_text_and_timestamp():
    content = f'''<article class="tibo-post"><time datetime="2030-01-02T06:00:00Z">label</time>
    <p>New feature is now available.</p><a class="tibo-source" href="https://x.com/thsottiaux/status/{identifier()}">Read original</a></article>'''.encode()
    post, = parse_archive(content)
    assert post.text == "New feature is now available." and post.published_at == STAMP


async def test_feed_uses_pinned_public_requests_and_falls_back_without_auth(tmp_path, monkeypatch):
    async def dns(host, port, **kwargs):
        return [(socket.AF_INET,socket.SOCK_STREAM,socket.IPPROTO_TCP,"",("93.184.215.14",port))]
    monkeypatch.setattr(asyncio.get_running_loop(),"getaddrinfo",dns)
    calls = []
    def response(request):
        calls.append(request.headers["host"])
        assert request.url.host == "93.184.215.14"
        assert not {"authorization","cookie"} & set(request.headers)
        if request.headers["host"] == "nitter.cf":
            return httpx.Response(503)
        return httpx.Response(200,headers={"content-type":"application/rss+xml"},content=rss())
    result = await TiboFeed(Settings(_env_file=None,data_dir=tmp_path),transport=httpx.MockTransport(response)).fetch()
    assert result.source == "nitter.gq" and len(result.posts) == 1
    assert calls == ["nitter.cf","nitter.gq"]


async def test_html_loading_page_never_counts_as_successful_empty_baseline(tmp_path, monkeypatch):
    async def dns(host, port, **kwargs):
        return [(socket.AF_INET,socket.SOCK_STREAM,socket.IPPROTO_TCP,"",("93.184.215.14",port))]
    monkeypatch.setattr(asyncio.get_running_loop(),"getaddrinfo",dns)
    def response(request):
        return httpx.Response(200,headers={"content-type":"text/html"},text="<html>Please log in</html>")
    with pytest.raises(TiboSourceUnavailable):
        await TiboFeed(Settings(_env_file=None,data_dir=tmp_path),transport=httpx.MockTransport(response)).fetch()
