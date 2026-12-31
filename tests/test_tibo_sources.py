import asyncio
import base64
import io
import json
import socket
from dataclasses import replace
from datetime import datetime, timezone
from email.utils import format_datetime

import httpx
import pytest
from PIL import Image

from packages.core.config import Settings
from packages.core.tibo_feed import (
    HANDLE,
    TiboFeed,
    TiboPost,
    parse_archive,
    parse_rss,
    post_meta,
    restore_post,
    richer_post,
)

STAMP = datetime(2030, 1, 2, 6, tzinfo=timezone.utc).timestamp()
PHOTO = "https://pbs.twimg.com/media/photo.jpg"
PAGE = "https://openai.com/index/release/"


def post(offset=0, text="Now live.", **kwargs):
    stamp = STAMP + offset
    return TiboPost(str((int(stamp * 1000) - 1288834974657) << 22), text, stamp, **kwargs)


def status(author="OpenAIDevs", offset=-1):
    return f"https://x.com/{author}/status/{post(offset).id}"


def rss(body, title="Now live.", extra=""):
    return f"""<rss xmlns:dc="http://purl.org/dc/elements/1.1/"><channel><title>Tibo / @thsottiaux</title>
    <item><title>{title}</title><dc:creator>@thsottiaux</dc:creator>
    <link>{post().url}</link><pubDate>{format_datetime(datetime.fromtimestamp(STAMP, timezone.utc))}</pubDate>
    <description><![CDATA[{body}]]></description>{extra}</item></channel></rss>""".encode()


def quote(author="OpenAIDevs", url=None, body="New tools available."):
    url = url or status()
    return f'''<blockquote><b>Developers (@{author})</b><p>{body}</p>
    <footer>— <cite><a href="{url}">{url}</a></cite></footer></blockquote>'''


def response(body, mime="application/rss+xml"):
    return httpx.Response(200, headers={"Content-Type": mime}, content=body)


@pytest.fixture
async def mock_feed(tmp_path, monkeypatch):
    async def dns(host, port, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.215.14", port))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", dns)

    def build(callback):
        def respond(request):
            assert request.url.host == "93.184.215.14" and request.url.scheme == "https"
            assert not {"authorization", "cookie", "proxy-authorization"} & set(request.headers)
            return callback(request.headers["host"], request.url.path)

        return TiboFeed(Settings(_env_file=None, data_dir=tmp_path), transport=httpx.MockTransport(respond))

    return build


def test_rss_separates_attribution_media_preview_and_community_note():
    body = f'''<p>Look <a href="{PAGE}">here</a>.</p><img src="https://nitter.cf/pic/media%2Fphoto.jpg"/>
    <img src="https://pbs.twimg.com/profile_images/avatar.jpg"><hr><b>Link</b><p>Card says something else.</p>
    <p><b>Community note:</b> This is a note.</p><hr>'''
    quoted = '<img src="https://pbs.twimg.com/media/another.png"/>Try the update.'
    (item,) = parse_rss(rss(body + quote(body=quoted, url=status().replace("x.com", "nitter.gq") + "#m")))
    assert item.text == "Look here." and item.links == (PAGE,) and item.images == (PHOTO,)
    assert item.quoted_text == "Try the update."
    assert item.quoted_author == "OpenAIDevs" and item.quote_url == status()
    assert item.quote_images == ("https://pbs.twimg.com/media/another.png",)
    row = dict(post_id=item.id, text=item.text, published_at=STAMP, quoted_text=item.quoted_text, truncated=0)
    assert restore_post(row, json.loads(json.dumps(post_meta(item)))) == item


def test_archive_distinguishes_reply_from_quote_and_tracks_truncation():
    data = f'''<article class="tibo-post"><time datetime="2030-01-02T06:00:00Z">label</time>
    <a class="tibo-reply" href="{post(-3).url}">Reply to Tibo</a>
    <p>New feature…</p><p>{PAGE}</p><img src="{PHOTO}"/>{quote(body="An announcement…")}
    <a class="tibo-source" href="{post().url}">Source</a></article>'''.encode()
    (item,) = parse_archive(data)
    assert item.reply_url == post(-3).url and item.reply_author == HANDLE
    assert item.quoted_author == "OpenAIDevs" and item.quote_url == status()
    assert item.images == (PHOTO,) and item.links == (PAGE,)
    assert item.text == "New feature…\n" + PAGE and item.truncated


@pytest.mark.parametrize(
    "author,url",
    [
        ("impostor", status()),
        ("OpenAIDevs", status("impostor")),
        ("OpenAIDevs", status().replace("x.com", "x.com.example.net")),
    ],
)
def test_mismatched_quote_is_never_an_official_source(author, url):
    (item,) = parse_rss(rss("<p>Look</p>" + quote(author, url)))
    assert item.quoted_text and not item.quoted_author and not item.quote_url
    assert item.text == "Look"


def test_legacy_footer_requires_matching_trusted_header_and_url():
    def restore(label, link):
        row = dict(
            post_id=post().id,
            text="Look",
            published_at=STAMP,
            truncated=0,
            quoted_text=f"Name (@{label}) Content — {link}",
        )
        return restore_post(row, {})

    item = restore("openaiDEVS", status().replace("x.com", "nitter.cf"))
    assert (item.quoted_author, item.quote_url) == ("OpenAIDevs", status())
    assert not restore("OpenAI", status()).quote_url
    assert not restore("other", status("other")).quote_url
    assert not restore("OpenAIDevs", status().replace("x.com", "fake.net")).quote_url


async def test_feed_recovers_partial_post_but_preserves_primary_baseline(mock_feed):
    calls = []

    def answer(host, path):
        calls.append(host)
        return response(rss("<p>Now li…</p>") if len(calls) == 1 else rss("<p>Now live.</p>" + quote()))

    timeline = await mock_feed(answer).fetch()
    assert calls == ["nitter.cf", "nitter.gq"] and timeline.source == "nitter.cf"
    (item,) = timeline.posts
    assert item.text == "Now live." and not item.truncated and item.quoted_author == "OpenAIDevs"
    assert richer_post(item, post(text="Unrelated claim", images=(PHOTO,))) == item
    assert richer_post(item, post(-1)) == item


async def test_feed_recovers_missing_quote_with_explicit_status_link(mock_feed):
    calls = []

    def answer(host, path):
        calls.append(host)
        body = f"<p>Now live. {status()}</p>" if len(calls) == 1 else "<p>Now live.</p>" + quote()
        return response(rss(body))

    (item,) = (await mock_feed(answer).fetch()).posts
    assert len(calls) == 2 and item.quote_url == status() and item.quoted_text == "New tools available."


async def test_enrich_plain_post_or_third_party_never_fetches(mock_feed):
    feed = mock_feed(lambda *_: pytest.fail("unnecessary request"))
    assert await feed.enrich(post(), history=(post(-1),)) == []
    (item,) = parse_rss(rss("<p>Look!</p>" + quote("other", status("other"), f'{PAGE} <img src="{PHOTO}">')))
    assert item.quoted_author == "other"
    assert await feed.enrich(item) == []
    unsafe = post(
        links=(
            "https://127.0.0.1/",
            "https://community.openai.com/t/example",
            "https://openai.com.evil.org/",
            "http://openai.com/",
            PAGE + "?token=private",
            "https://user@openai.com/index/",
            status("other"),
        ),
        images=(PHOTO + "?token=abc",),
    )
    assert await feed.enrich(unsafe) == []


async def test_related_uses_explicit_history_only_stops_after_three_and_omits_quote(mock_feed):
    feed = mock_feed(lambda *_: pytest.fail("history is sufficient"))
    history = tuple(post(-i, str(i), reply_url=post(-i - 1).url) for i in range(1, 6))
    item = post(
        reply_url=post(-1).url,
        quoted_author="OpenAIDevs",
        quote_url=status(offset=-8),
        quoted_text="Known.",
        links=(status(offset=-8),),
    )
    sources = await feed.enrich(item, history=history)
    assert [s["text"] for s in sources] == ["1", "2", "3"]
    assert [s["id"] for s in sources] == ["ref1", "ref2", "ref3"]


def tweet(offset, handle=HANDLE):
    return f"""<div class="timeline-item"><div class="tweet-header"><a class="username">@{handle}</a>
    <span class="tweet-date"><a href="/{handle}/status/{post(offset).id}#m">date</a></span></div>
    <div class="tweet-content">Context {offset}</div></div>"""


async def test_reply_title_requires_matching_main_and_direct_parent(mock_feed):
    (item,) = parse_rss(rss("<p>Now live.</p>", title="R to @thsottiaux: Now live."))
    assert item.reply_author == HANDLE and not item.reply_url
    for current, parent, count in [(0, HANDLE, 1), (0, "other", 0), (-3, HANDLE, 0)]:
        body = f"""<div class="before-tweet">{tweet(-1, parent)}</div>
        <div class="main-tweet">{tweet(current)}</div><aside>{tweet(-5)}</aside>"""
        sources = await mock_feed(lambda *_, page=body: response(page, "text/html")).enrich(item)
        assert len(sources) == count
        if count:
            assert sources[0]["url"] == post(-1).url and sources[0]["text"] == "Context -1"


async def test_articles_limit_redirect_guard_and_attribution(mock_feed):
    calls = []

    def answer(host, path):
        calls.append(host)
        if len(calls) == 1:
            return httpx.Response(302, headers={"Location": "https://outside.org/stolen"})
        return response("<main>Release notes</main>", "text/html")

    sources = await mock_feed(answer).enrich(
        post(links=(PAGE, "https://developers.openai.com/updates/", PAGE + "3"))
    )
    assert calls == ["openai.com", "developers.openai.com"]
    assert len(sources) == 1 and sources[0]["kind"] == "article" and sources[0]["author"] == "OpenAI"
    assert sources[0]["text"] == "Release notes"


async def test_images_limited_decoded_and_reencoded_without_credentials(mock_feed):
    raw = io.BytesIO()
    Image.new("RGBA", (1800, 80), "blue").save(raw, "PNG")
    calls = []

    def answer(host, path):
        assert host == "pbs.twimg.com"
        calls.append(path)
        if len(calls) == 1:
            return response(b"not an image", "image/jpeg")
        if len(calls) == 2:
            return httpx.Response(302, headers={"Location": "https://example.org/photo.jpg"})
        if len(calls) == 3:
            return httpx.Response(200, headers={"Content-Type": "image/png", "Content-Length": "9999999"})
        return response(raw.getvalue(), "image/png")

    photos = tuple(f"https://pbs.twimg.com/media/photo{i}.jpg" for i in range(5))
    item = post(
        images=photos[:3],
        quote_images=photos[3:],
        quoted_author="OpenAIDevs",
        quote_url=status(),
        quoted_text="Release.",
    )
    (source,) = await mock_feed(answer).enrich(item)
    assert len(calls) == 4 and source["url"] == photos[3] and source["author"] == "OpenAIDevs"
    assert source["kind"] == "image" and source["image_url"].startswith("data:image/jpeg;base64,")
    with Image.open(io.BytesIO(base64.b64decode(source["image_url"].split(",")[1]))) as image:
        assert image.format == "JPEG" and max(image.size) <= 1568


async def test_mixed_private_dns_never_connects(mock_feed, monkeypatch):
    feed = mock_feed(lambda *_: pytest.fail("private DNS must prevent connection"))

    async def dns(host, port, **kwargs):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port))
            for ip in ["93.184.215.14", "127.0.0.1"]
        ]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", dns)
    assert await feed.enrich(replace(post(), images=(PHOTO,), links=(PAGE,))) == []


def test_clipped_quote_is_not_repaired_by_an_archive_that_omits_it():
    (partial,) = parse_rss(rss("<p>Now live.</p>" + quote(body="Feature…")))
    missing = richer_post(partial, post())
    assert missing.truncated and missing.quoted_text == "Feature…"
    (recovered,) = parse_rss(rss("<p>Now live.</p>" + quote(body="Feature for teams")))
    assert richer_post(missing, recovered) == recovered


def test_verified_byline_cannot_be_transferred_to_longer_unverified_quote():
    untrusted = post(quoted_text="Available for paid users and everyone else.")
    verified = post(quoted_author="OpenAIDevs", quote_url=status(), quoted_text="Available for paid users")
    merged = richer_post(untrusted, verified)
    assert not merged.quoted_author or merged.quoted_text == verified.quoted_text
    assert richer_post(verified, untrusted) == verified


def test_markup_reply_reference_and_hidden_preview_do_not_become_tibo_text():
    (item,) = parse_rss(
        rss(
            """<p>One</p><p>Two</p><p><b>Community note:</b> Other user.</p>
                          <p hidden>Hidden</p>""",
            extra=f'<in-reply-to href="{status()}"/>',
        )
    )
    assert item.text == "One\nTwo" and item.reply_url == status()
    assert item.reply_author == "OpenAIDevs"


async def test_real_jpeg_with_metadata_and_oversized_dimensions(mock_feed):
    def picture(size):
        raw = io.BytesIO()
        Image.new("RGB", size, "black").save(raw, "JPEG", comment=b"not-for-output")
        return raw.getvalue()

    image = picture((24, 24))
    (source,) = await mock_feed(lambda *_: response(image, "image/jpeg")).enrich(post(images=(PHOTO,)))
    assert b"not-for-output" not in base64.b64decode(source["image_url"].split(",")[1])
    enormous = picture((8200, 10))
    assert await mock_feed(lambda *_: response(enormous, "image/jpeg")).enrich(post(images=(PHOTO,))) == []


def test_quote_card_is_not_official_copy_and_missing_media_can_be_recovered():
    body = 'Actual statement.<hr><b>Link</b><p>Unverified card.</p><img src="' + PHOTO + '">'
    (item,) = parse_rss(rss("<p>Now live.</p>" + quote(body=body)))
    assert item.quoted_text == "Actual statement." and not item.quote_images
    complete = replace(item, quote_images=(PHOTO,))
    assert richer_post(item, complete) == complete


async def test_short_link_is_only_a_redirect_and_does_not_transfer_trust(mock_feed):
    calls = []

    def respond(host, path):
        calls.append((host, path))
        if host == "t.co":
            return httpx.Response(
                301, headers={"Location": PAGE if path == "/Safe123" else "https://example.test/other"}
            )
        return response("<main>Introducing GPT‑5.2</main>", "text/html")

    (item,) = parse_rss(rss("<p>https://nitter.cf/t.co/Safe123 https://t.co/Reject123</p>"))
    assert item.links == ("https://t.co/Safe123", "https://t.co/Reject123")
    (result,) = await mock_feed(respond).enrich(item)
    assert result["url"] == PAGE and result["direct"] and result["kind"] == "article"
    assert calls == [("t.co", "/Safe123"), ("openai.com", "/index/release/"), ("t.co", "/Reject123")]


async def test_shortener_html_and_noncanonical_links_are_never_official_evidence(mock_feed):
    calls = []

    def respond(host, path):
        calls.append((host, path))
        return response("<main>Not an announcement</main>", "text/html")

    item = post(
        links=(
            "https://t.co/NoJump1",
            "https://t.co/Not/Allowed",
            "https://t.co/Test?token=x",
            "http://t.co/http",
            "https://t.co.example.org/jump",
        )
    )
    assert await mock_feed(respond).enrich(item) == []
    assert calls == [("t.co", "/NoJump1")]


async def test_linked_release_is_citable_but_same_article_and_same_model_are_not_new_events(mock_feed):
    from packages.core.tibo_facts import InvalidFacts, prior_events, sources_for, validate

    content = "Introducing GPT‑5.2 Cyber."

    async def get(item):
        feed = mock_feed(
            lambda h, p: (
                httpx.Response(301, headers={"Location": PAGE + "?utm_source=post"})
                if h == "t.co"
                else response("<main>" + content + "</main>", "text/html")
            )
        )
        return await feed.enrich(item)

    def checked(item, extras, prior, where="ref1"):
        event = dict(
            headline="GPT-5.2 Cyber 已发布",
            event_type="feature_release",
            phase="live",
            evidence=[dict(source=where, quote=content)],
        )
        return validate(
            item, dict(id=item.id, notify=True, events=[event]), sources_for(item, extras), prior, "offline"
        )

    a = post(links=(PAGE,), text=PAGE)
    first = checked(a, await get(a), [])
    assert first["notify"]
    b = post(100, links=("https://t.co/Release1",), text="https://t.co/Release1")
    related = await get(b)
    assert not checked(b, related, prior_events([dict(first, id=a.id, published_at=a.published_at)]))[
        "notify"
    ]
    with pytest.raises(InvalidFacts):
        checked(b, [dict(related[0], direct=False)], [])
    earlier = post(
        -100, text="Released!", quoted_text=content, quoted_author="OpenAI", quote_url=status("OpenAI", -200)
    )
    quote = checked(earlier, [], [], "quote")
    history = prior_events([dict(quote, id=earlier.id, published_at=earlier.published_at)])
    assert not checked(b, related, history)["notify"]
