"""All page, DNS, image and transport responses here are local fixtures."""

import asyncio
import base64
import io
import json
import logging
import socket
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from packages.core import xhs_content as content
from packages.core import xhs_url as links

NID = "1234567890abcdef01234567"
URL = links.ORIGIN + "/explore/" + NID
TOKEN = "shareVALUE"
SIGNED = URL + "?xsec_source=pc_share&xsec_token=" + TOKEN
SHORT = "https://xhslink.com/a/abcdef"
RED = URL.replace(links.ORIGIN, links.REDNOTE)
CDN = "https://sns-webpic-qc.xhscdn.com/sample/image!nd_dft_wlteh_webp"
SETTINGS = SimpleNamespace()
IP = "93.184.215.14"


def note(*, comments=None, **values):
    data = {
        "noteId": NID,
        "title": "山茶",
        "desc": "花开 undefined",
        "time": 1704067200000,
        "user": {"userId": "noteAuthor", "nickname": "小茶"},
        **values,
    }
    state = {
        "note": {"noteDetailMap": {NID: {"note": data, "comments": comments or {}}}},
        "user": {"userInfo": {"nickname": "ACCOUNT_NAME", "phone": "13800000000", "token": "COOKIE"}},
        "other": None,
    }
    return (
        "<script>window.__INITIAL_STATE__ = " + json.dumps(state).replace("null", "undefined") + ";</script>"
    )


def mock_http(monkeypatch, handler, addresses=(IP,)):
    async def dns(host, port, **kwargs):
        assert port == 443
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port)) for ip in addresses]

    async def handle(self, request):
        assert request.method == "GET" and request.url.scheme == "https" and request.url.host == IP
        assert request.extensions["sni_hostname"] == request.headers["host"]
        assert not {"cookie", "authorization", "referer", "proxy-authorization"} & set(request.headers)
        assert request.headers["accept-encoding"] == "identity"
        logging.getLogger("httpcore.http11").debug("private fixture %s", request.url)
        return handler(request)

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", dns)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)


class Page:
    def __init__(self, html, url=URL, next_url=None):
        self.html = html
        self.url = url
        self.next_url = next_url

    async def content(self):
        self.url = self.next_url or self.url
        return self.html


async def parsed(html, *, logged_in=False, images=False, url=URL):
    return await content.extract_page(Page(html, url), url, SETTINGS, authenticated=logged_in, images=images)


def test_minimal_urls_only_keep_note_evidence():
    mixed = URL + "?appuid=uuid&xsec_token=abc%3D&track_id=test&xsec_source=pc_share#private"
    assert links.candidate(mixed) == URL + "?xsec_source=pc_share&xsec_token=abc%3D"
    assert links.public_url(mixed) == URL
    assert links.candidate(SHORT + "?xsec_token=secret") == SHORT
    assert links.candidate(SHORT.replace("https", "http")) == SHORT
    assert links.candidate(URL.replace("https", "http")) == URL
    assert links.note_id(mixed.replace("/explore/", "/discovery/item/")) == NID
    assert not links.public_url(SHORT) and not links.note_id(SHORT)
    assert links.same_note_redirect(SIGNED, SIGNED.replace(links.ORIGIN, links.REDNOTE))
    assert links.same_note_redirect(SIGNED, URL + "?xsec_token=shareVALUE&xsec_source=pc_share")
    assert not links.same_note_redirect(RED, URL)


@pytest.mark.parametrize(
    "raw",
    [
        RED,
        URL.replace("www.", "evil."),
        URL.replace("www.", "a@www."),
        URL.replace(".com/", ".com.evil/"),
        URL.replace(".com/", ".com:443/"),
        URL.replace("explore", "user/profile"),
        URL + "z",
        URL[:-1],
        URL + "/../",
        URL + "/#x",
        URL + "\\",
        URL + "\n",
        URL + "?xsec_token=a&xsec_token=b",
        URL + "?xsec_token=%0D%0Ainjected",
        URL + "?xsec_source=hello%26xsec_token%3Dfoo",
        URL + "?xsec_token=a&%78sec_token=b",
        "javascript:" + URL,
        "https://xhslink.com/other/untrusted",
    ],
)
async def test_reject_before_io(monkeypatch, raw):
    mock_http(monkeypatch, lambda req: pytest.fail("unexpected network"))
    assert not links.candidate(raw)
    with pytest.raises(ValueError, match="无法识别"):
        await links.resolve(raw, SETTINGS)


@pytest.mark.parametrize(
    "target",
    [
        RED + "?tracking=X",
        RED + "?xsec_token=X",
        RED.replace("explore", "discovery/item"),
        RED[:-1] + "a",
        RED + "#x",
        RED.replace("https", "http"),
        RED.replace("www", "ad"),
        "https://127.0.0.1/",
    ],
)
async def test_unsafe_redirect_stops_before_leaking_token(monkeypatch, target):
    seen = []

    def handler(req):
        seen.append(req.url.raw_path)
        return httpx.Response(302, headers={"Location": target})

    mock_http(monkeypatch, handler)
    assert not links.same_note_redirect(URL, target)
    assert await content.read_public(SIGNED, SETTINGS) == {"status": "unverified"}
    assert seen == [("/explore/" + NID).encode()]


async def test_pinned_short_anonymous_first_minimal_then_official_redirect(monkeypatch, caplog):
    requests = []
    caplog.set_level(logging.DEBUG)
    # Worker startup configures the httpcore parent at WARNING. Exercise the
    # actual child logger even when the worker suite ran first in this process.
    caplog.set_level(logging.DEBUG, logger="httpcore.http11")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:12345")

    def handler(req):
        requests.append("https://" + req.headers["host"] + req.url.raw_path.decode())
        if len(requests) == 1:
            return httpx.Response(302, headers={"Location": SIGNED + "&shareUserId=hidden"})
        if len(requests) == 2:
            return httpx.Response(401, headers={"Set-Cookie": "sid=secret"})
        if len(requests) == 3:
            return httpx.Response(302, headers={"Location": SIGNED.replace(links.ORIGIN, links.REDNOTE)})
        return httpx.Response(200, headers={"Content-Type": "text/html"}, text=note(isPublic=True))

    mock_http(monkeypatch, handler)
    data = await content.read_public(SHORT, SETTINGS)
    assert requests == [SHORT, URL, SIGNED, SIGNED.replace(links.ORIGIN, links.REDNOTE)]
    assert data["status"] == "ok" and data["text"] == "花开 undefined"
    assert TOKEN not in str(data) + caplog.text and "abcdef" not in caplog.text
    assert "private fixture" not in caplog.text
    logging.getLogger("httpcore.http11").debug("other request")
    assert "other request" in caplog.text


@pytest.mark.parametrize(
    "html, status",
    [
        (note(desc="未确认公开", imageList=[{"urlDefault": CDN}]), "unverified"),
        (note(canShare=True), "unverified"),
        (note(isPublic=False), "restricted"),
        ("<div class='login-modal'>登录后查看</div>", "login"),
        ("请完成验证", "challenge"),
    ],
)
async def test_share_retry_cannot_prove_public_access_or_expire_login(monkeypatch, html, status):
    requests = []

    def handler(req):
        requests.append("https://" + req.headers["host"] + req.url.raw_path.decode())
        if len(requests) == 1:
            return httpx.Response(401)
        if len(requests) > 2:
            pytest.fail("a non-public response must not trigger image requests")
        return httpx.Response(200, headers={"Content-Type": "text/html"}, text=html)

    mock_http(monkeypatch, handler)
    assert await content.read_public(SIGNED, SETTINGS) == {"status": status}
    assert requests == [URL, SIGNED]


@pytest.mark.parametrize("link", [URL + "?xsec_token=abc", URL + "?xsec_source=pc_share"])
async def test_share_parameters_require_public_marker_even_without_cookies(link):
    assert await parsed(note(), url=link) == {"status": "unverified"}
    assert (await parsed(note(visibility="public"), url=link))["status"] == "ok"


async def test_anonymous_success_does_not_retry_with_share_token(monkeypatch):
    def handler(req):
        assert not req.url.query
        return httpx.Response(200, text=note(), headers={"Content-Type": "text/html"})

    mock_http(monkeypatch, handler)
    assert (await content.read_public(SIGNED, SETTINGS))["status"] == "ok"


async def test_private_or_mixed_address_never_dialed(monkeypatch):
    mock_http(monkeypatch, lambda req: pytest.fail("unexpected I/O"), addresses=(IP, "127.0.0.1"))
    with pytest.raises(ValueError):
        await links.resolve(SHORT, SETTINGS)
    assert await content.read_public(URL, SETTINGS) == {"status": "unavailable"}


@pytest.mark.parametrize(
    "target",
    [RED, SHORT, "https://example.org/", "http://127.0.0.1/", "http://www.xiaohongshu.com/explore/" + NID],
)
async def test_short_link_only_expands_to_original_https_origin(monkeypatch, target):
    mock_http(monkeypatch, lambda _: httpx.Response(302, headers={"Location": target}))
    with pytest.raises(ValueError):
        await links.resolve(SHORT, SETTINGS)


async def test_real_note_ssr_and_comments_are_scoped_sanitized_and_bounded():
    rows = [
        {"content": f"问题{index}", "likeCount": "2.3万", "userInfo": {"nickname": "DO_NOT_INCLUDE"}}
        for index in range(22)
    ]
    rows[0]["subComments"] = [{"content": f"回复{index}", "likeCount": index} for index in range(20)] + [
        {"userInfo": {"userId": "noteAuthor"}, "content": "作者回答"}
    ]
    html = note(
        isPublic=True,
        desc="花开 undefined\n联系 138-0000-0000\n" + TOKEN + "\nxsec_token=foo\nhttps://some.example/path",
        comments={"list": [{"noteId": "wrong", "content": "unrelated"}, *rows], "hasMore": True},
    )
    result = await parsed(html, logged_in=True, url=SIGNED)
    assert result["status"] == "ok" and result["truncated"] and result["author"] == "小茶"
    assert result["text"] == "花开 undefined\n联系 [已隐藏]"
    assert result["published"] == "2024-01-01T08:00+08:00"
    assert len(result["comments"]) == 30
    assert result["comments"][0] == {"text": "问题0", "author": False, "reply": False, "likes": 23000}
    assert result["comments"][20] == {"text": "作者回答", "author": True, "reply": True, "likes": 0}
    assert result["comments"][21]["text"] == "回复19"
    assert not any(
        value in str(result)
        for value in ("unrelated", "COOKIE", "ACCOUNT_NAME", "DO_NOT_INCLUDE", TOKEN, "https:")
    )


@pytest.mark.parametrize(
    "extra,status",
    [
        ({}, "unverified"),
        ({"canShare": True}, "unverified"),
        ({"isPrivate": False}, "unverified"),
        ({"visibility": 0}, "unverified"),
        ({"isPublic": False}, "restricted"),
        ({"visibility": "private", "isPublic": True}, "restricted"),
        ({"visibility": "public", "isPaid": True}, "restricted"),
        ({"isPublic": True, "privacy": "uncertain"}, "unverified"),
    ],
)
async def test_authenticated_requires_unambiguous_platform_evidence(extra, status):
    assert await parsed(note(**extra) + "<button>公开分享</button>", logged_in=True) == {"status": status}


@pytest.mark.parametrize(
    "message,status",
    [
        ("仅好友可见", "restricted"),
        ("仅自己可见", "restricted"),
        ("付费阅读", "restricted"),
        ("请完成验证", "challenge"),
        ("登录后查看", "expired"),
    ],
)
async def test_dom_denial_overrides_positive_state(message, status):
    assert await parsed(note(isPublic=True) + message, logged_in=True) == {"status": status}


async def test_public_meta_is_only_partial_and_must_match_exact_note():
    html = f'''<head><meta property="og:title" content="山茶 - 小红书">
        <meta property="og:description" content="预览文字"><meta property="og:url" content="{URL}"></head>'''
    result = await parsed(html)
    assert result["status"] == "ok" and result["text"] == "预览文字" and result["truncated"]
    assert result["preview_only"] is True
    assert await parsed(html, url=SIGNED) == {"status": "unverified"}
    assert (await parsed(html + note()))["preview_only"] is False
    assert (await parsed(html.replace(URL, URL[:-1] + "f")))["status"] != "ok"
    assert (await parsed(html.replace(URL, "")))["status"] != "ok"
    assert (await parsed(html, logged_in=True))["status"] != "ok"
    assert (await parsed("<h1>分享卡片</h1><p>看起来很真实的预览</p>"))["status"] != "ok"
    assert (await parsed(note(noteId="wrong")))["status"] != "ok"


async def test_dom_public_badge_comments_hidden_nodes_and_login_account():
    html = """<nav>ACCOUNT_NAME</nav><div id="noteContainer">
    <div id="detail-title">山茶</div><div id="detail-desc">花开<span hidden>secret</span></div>
    <div class="note-visibility">公开可见</div>
    <div class="comments-container">
      <div class="comment-item"><span class="author"><b class="username">COMMENTER</b></span>
        <span class="content">几月？</span><div class="like-wrapper"><span class="count">7</span></div></div>
      <div class="reply-container"><div class="comment-item">
        <div class="author-tag">作者</div><div class="content">三月</div></div></div>
    </div></div>"""
    data = await parsed(html, logged_in=True)
    assert data["status"] == "ok" and data["text"] == "花开" and not data["author"]
    assert data["comments"] == [
        {"text": "几月？", "likes": 7, "author": False, "reply": False},
        {"text": "三月", "likes": 0, "author": True, "reply": True},
    ]
    for replacement in ("hidden", 'style="display:none"', 'style="visibility: hidden"'):
        assert await parsed(
            html.replace('class="note-visibility"', replacement + ' class="note-visibility"'), logged_in=True
        ) == {"status": "unverified"}
    moved = html.replace('<div class="note-visibility">公开可见</div>', "").replace(
        "花开", '花开<span class="note-visibility">公开可见</span>'
    )
    assert await parsed(moved, logged_in=True) == {"status": "unverified"}


async def test_browser_navigation_change_fails_closed():
    page = Page(note(isPublic=True), next_url="https://evil.invalid")
    assert await content.extract_page(page, URL, SETTINGS, authenticated=True, images=True) == {
        "status": "unverified"
    }


async def test_approved_images_only_downscaled_metadata_removed_and_capped(monkeypatch):
    original = Image.new("RGB", (2048, 1536), "red")
    exif = Image.Exif()
    exif[270] = "SECRET_METADATA"
    data = io.BytesIO()
    original.save(data, format="JPEG", exif=exif)
    seen = []

    def handler(req):
        seen.append(req.url)
        assert req.headers["host"] == "sns-webpic-qc.xhscdn.com" and not req.url.query
        return httpx.Response(200, content=data.getvalue(), headers={"Content-Type": "image/jpeg"})

    mock_http(monkeypatch, handler)
    urls = [
        CDN.replace("https:", "http:"),
        CDN.replace(".com", ".com.evil.test"),
        CDN.replace("sns-webpic-qc", "avatar"),
        CDN + "/../bad",
        "https://127.0.0.1/",
        *[CDN + str(i) + "?tracking=secret" for i in range(6)],
    ]
    html = note(imageList=[{"urlDefault": url} for url in urls])
    result = await parsed(html, images=True)
    assert len(result["images"]) == len(seen) == 4 and result["truncated"]
    assert sum(map(len, result["images"])) <= 3 * 1024 * 1024
    for encoded in result["images"]:
        with Image.open(io.BytesIO(base64.b64decode(encoded, validate=True))) as img:
            assert img.format == "JPEG" and img.size == (1280, 960) and not img.getexif()


async def test_no_video_frame_comment_image_or_disabled_image_fetch(monkeypatch):
    mock_http(monkeypatch, lambda req: pytest.fail("unexpected I/O"))
    video = note(type="video", imageList=[{"urlDefault": CDN}])
    assert (await parsed(video, images=True))["video"]
    html = f'''<div id="noteContainer"><div id="detail-desc">文字</div>
        <div class="comment-item"><div class="swiper-slide"><img src="{CDN}"></div></div></div>'''
    assert (await parsed(html, images=True))["images"] == []
    assert (await parsed(note(imageList=[{"urlDefault": CDN}])))["images"] == []


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(302, headers={"Location": "https://localhost/"}),
        httpx.Response(200, headers={"Content-Type": "image/jpeg"}, content=b"invalid"),
        httpx.Response(
            200, headers={"Content-Type": "image/jpeg", "Content-Length": "9999999"}, content=b"x"
        ),
        httpx.Response(200, headers={"Content-Type": "image/svg+xml"}, content=b"invalid"),
    ],
)
async def test_bad_images_never_discard_genuine_body(monkeypatch, response):
    mock_http(monkeypatch, lambda req: response)
    result = await parsed(note(imageList=[{"urlDefault": CDN}]), images=True)
    assert result["status"] == "ok" and not result["images"] and result["truncated"]


async def test_auth_guards_ignore_phrases_in_note_or_comment_and_reject_fake_snippets():
    html = """<div id="noteContainer"><span class="note-visibility">所有人可见</span>
        <div id="detail-desc">新界面出现了“登录后查看”提示。</div>
        <div class="comments-container"><div class="comment-item"><div class="content">扫码登录</div></div></div>
        </div>"""
    assert (await parsed(html, logged_in=True))["status"] == "ok"
    assert (await parsed("<pre>" + html + "</pre>", logged_in=True))["status"] != "ok"
    assert (await parsed('<div id="detail-desc">不明来源</div>'))["status"] != "ok"
    assert (await parsed(note(isPublic=True) + note(isPrivate=True), logged_in=True))["status"] != "ok"
    assert (await parsed(html + '<form><div class="captcha-container"></div></form>'))[
        "status"
    ] == "challenge"


async def test_replies_belong_to_the_visible_top_comments():
    rows = [{"content": f"问题{i}"} for i in range(21)]
    rows[-1]["subComments"] = [{"content": "超出范围", "isAuthor": True}]
    result = await parsed(note(comments={"list": rows}))
    assert len(result["comments"]) == 20 and "超出范围" not in str(result)


@pytest.mark.parametrize(
    "raw",
    [
        SIGNED,
        SIGNED.replace("xsec_token", "%78sec%5Ftoken"),
        SIGNED.replace("?", "#"),
        SHORT,
        SHORT + "?shareUserId=" + TOKEN,
        URL + "?xsec_source=pc_share",
        RED + "?xsec_token=" + TOKEN,
        "https://example.org/next?to=https%3A%2F%2Fxhslink.com%2Fa%2Fabcdef",
    ],
)
def test_generic_parsers_never_cache_or_return_transient_share_targets(raw):
    from urllib.parse import urlsplit

    from packages.core.link_intent import LinkIntentError, normalize_link_url
    from packages.core.memory_privacy import contains_private_link, is_private_link_url, redact_private_links
    from packages.core.share_cards import parse_share_card

    before = urlsplit.cache_info() if hasattr(urlsplit, "cache_info") else None
    with pytest.raises(LinkIntentError, match="私人参数"):
        normalize_link_url(raw)
    assert is_private_link_url(raw) and contains_private_link("prefix" + raw)
    assert redact_private_links("标题" + raw + "，正文") == "标题[已隐藏私密链接]，正文"
    card = parse_share_card({"type": "share", "data": {"url": raw, "title": "分享标题"}})
    assert card.title == "分享标题" and not card.url
    if before is not None:
        assert urlsplit.cache_info() == before


@pytest.mark.parametrize("raw", [SIGNED, SHORT, URL + "?xsec_token=secret%3D"])
def test_adjacent_share_text_keeps_question_without_short_code_or_token(raw):
    from packages.core.memory_privacy import redact_private_links

    assert redact_private_links("麻烦看看" + raw + "讲了什么？") == "麻烦看看[已隐藏私密链接]讲了什么？"


def test_normal_public_titles_and_unsigned_permalinks_unchanged():
    from packages.core.link_intent import normalize_link_url
    from packages.core.memory_privacy import redact_private_links
    from packages.core.share_cards import parse_share_card

    for url in (URL, "https://example.org/news?topic=xhslink.com", "https://xhslink.com.example.org/public"):
        assert normalize_link_url(url) == url and redact_private_links(url) == url
        card = parse_share_card({"type": "share", "data": {"url": url, "title": "公开标题"}})
        assert card.title == "公开标题" and card.url == url


@pytest.mark.parametrize(("text", "code"), [("付费阅读", "restricted"), ("请完成验证", "challenge")])
def test_button_restrictions_checked_before_stripping(text, code):
    html = note(isPublic=True) + f"<button>{text}</button>"
    assert content._extract(html, SIGNED, True)[0]["status"] == code


async def test_rednote_login_error_never_visits_login_or_arbitrary_redirect(monkeypatch):
    calls = []

    async def stub(url, *args, **kw):
        calls.append(url)
        if url.startswith(links.ORIGIN):
            return 302, url.replace(links.ORIGIN, links.REDNOTE), b""
        return 302, links.REDNOTE + "/website-login/error?redirectPath=ignored", b""

    monkeypatch.setattr(links, "_get", stub)
    assert (await content.read_public(SIGNED, SETTINGS))["status"] == "login"
    assert calls == [URL, RED, SIGNED, SIGNED.replace(links.ORIGIN, links.REDNOTE)]
