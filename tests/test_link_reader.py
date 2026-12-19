import asyncio
import socket
from types import SimpleNamespace

import httpx
import pytest

from packages.core.link_reader import LinkReader, LinkReadUnavailable, _extract

EXAMPLE_IP = "93.184.215.14"


def test_publication_metadata_uses_published_date_not_updated_date():
    html = b'<html><head><title>News</title><meta property="article:published_time" content="2031-01-04T10:00:00Z"><meta property="article:modified_time" content="2031-01-05T10:00:00Z"></head><article>Original article.</article></html>'
    page = _extract(httpx.URL("https://example.org/news/one"),"text/html",html,"utf-8")
    assert page.published_at == "2031-01-04T10:00:00Z"
    updated_only = b'<html><head><meta property="article:modified_time" content="2031-01-05"></head><article><time itemprop="dateModified" datetime="2031-01-05">Updated</time>Old article.</article></html>'
    assert _extract(httpx.URL("https://example.org/news/old"),"text/html",updated_only,"utf-8").published_at == ""


def test_jsonld_publication_date_must_belong_to_the_current_article():
    html = b'''<html><head><script type="application/ld+json">{"@graph":[
        {"@type":"NewsArticle","url":"https://example.org/related","datePublished":"2031-01-05"},
        {"@type":"NewsArticle","url":"https://example.org/current","datePublished":"2031-01-04"}
    ]}</script></head><article>Current article.</article></html>'''
    assert _extract(httpx.URL("https://example.org/current"),"text/html",html,"utf-8").published_at == "2031-01-04"
    assert _extract(httpx.URL("https://example.org/unknown"),"text/html",html,"utf-8").published_at == ""


def set_dns(monkeypatch, records):
    async def resolve(host, port, **_):
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM,
                 socket.IPPROTO_TCP, "", (ip, port)) for ip in records[host]]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)


def make_reader(handler, **settings):
    return LinkReader(SimpleNamespace(**settings), transport=httpx.MockTransport(handler))


async def test_page_connects_to_validated_ip_and_extracts_visible_text(monkeypatch):
    set_dns(monkeypatch, {"article.example": [EXAMPLE_IP]})

    def callback(request):
        assert request.method == "GET"
        assert str(request.url) == f"https://{EXAMPLE_IP}/post?topic=codex"
        assert request.headers["host"] == "article.example"
        assert request.extensions["sni_hostname"] == "article.example"
        assert request.headers["Accept-Encoding"] == "identity"
        assert "authorization" not in request.headers and "cookie" not in request.headers
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, text="""
            <title>  网页 标题 </title><style>style hidden</style><nav>菜单</nav>
            <main><h1>内容</h1><script>ignored()</script><p>第一段 <a href="https://other.example/">链接</a></p>
            <p hidden>hidden text</p><aside>aside</aside><p>第二段</p><img src="/remote.png"></main>
        """)

    result = await make_reader(callback).read("https://article.example/post?topic=codex#fragment")
    assert result.url == "https://article.example/post?topic=codex"
    assert result.title == "网页 标题"
    assert result.text == "内容\n第一段\n链接\n第二段"


@pytest.mark.parametrize("game", ["gameTypeStr=2", "game=csgo"])
async def test_wmpvp_public_news_reads_real_article_without_app_credentials(monkeypatch, game):
    set_dns(monkeypatch, {"appactivity.wmpvp.com": [EXAMPLE_IP]})
    calls = []

    def callback(request):
        calls.append(request)
        assert request.url.host == EXAMPLE_IP and request.headers["host"] == "appactivity.wmpvp.com"
        assert request.extensions["sni_hostname"] == "appactivity.wmpvp.com"
        assert request.headers["accept"] == "application/json"
        assert not {"authorization", "cookie", "accesstoken", "device"} & set(request.headers)
        assert request.url.path == "/steamcn/app/news/getAppNewsById"
        assert dict(request.url.params) == {"gameType":"2", "newsId":"1001", "darkType":"0"}
        return httpx.Response(200, json={"code":1,"result":{"news":{
            "newsId":1001,"title":"公开新闻 <测试>","summary":"这只是卡片预览",
            "content":"<p>真正的第一段。</p><p>正文中的细节。</p><script>private-script</script>",
            "communityUserItem":{"token":"synthetic-secret"},
        }}})

    url = "https://news.wmpvp.com/news.html?id=1001&" + game + "&from=qq"
    page = await make_reader(callback).read(url)
    assert len(calls) == 1 and page.url == url and page.title == "公开新闻 <测试>"
    assert page.text == "真正的第一段。\n正文中的细节。"
    assert "这只是卡片预览" not in page.text and "synthetic-secret" not in page.text


@pytest.mark.parametrize("data", [
    {"code":4006,"result":{"news":{"newsId":1001,"content":"not-public"}}},
    {"code":True,"result":{"news":{"newsId":1001,"content":"invalid"}}},
    {"code":1,"result":{"news":{"newsId":1002,"content":"wrong article"}}},
    {"code":1,"result":{"news":{"newsId":1001,"summary":"预览不能冒充全文"}}},
    {"code":1,"result":[]}, [],
])
async def test_wmpvp_missing_or_wrong_article_fails_without_using_preview(monkeypatch, data):
    set_dns(monkeypatch, {"appactivity.wmpvp.com": [EXAMPLE_IP]})
    with pytest.raises(LinkReadUnavailable):
        await make_reader(lambda _: httpx.Response(200,json=data)).read("https://news.wmpvp.com/news.html?id=1001&gameTypeStr=2")


@pytest.mark.parametrize("query", [
    "id=1001&gameTypeStr=2&preview=1", "id=1001&id=1002&gameTypeStr=2",
    "id=1001&gameTypeStr=2&gameTypeStr=1", "id=-1&gameTypeStr=2", "id=1001", "id=1001&gameTypeStr=99",
])
async def test_wmpvp_invalid_and_private_preview_urls_never_make_requests(query):
    def unexpected(_):
        pytest.fail("Invalid or preview URL reached the network")
    with pytest.raises(LinkReadUnavailable):
        await make_reader(unexpected).read("https://news.wmpvp.com/news.html?" + query)


async def test_wmpvp_api_dns_uses_existing_private_address_guard(monkeypatch):
    set_dns(monkeypatch, {"appactivity.wmpvp.com": ["127.0.0.1"]})
    def unexpected(_):
        pytest.fail("Private API destination reached the network")
    with pytest.raises(LinkReadUnavailable, match="安全"):
        await make_reader(unexpected).read("https://news.wmpvp.com/news.html?id=1001&gameTypeStr=2")


async def test_public_short_link_can_redirect_to_wmpvp_article(monkeypatch):
    set_dns(monkeypatch, {"short.example": [EXAMPLE_IP], "appactivity.wmpvp.com": [EXAMPLE_IP]})
    url = "https://news.wmpvp.com/news.html?id=1001&gameTypeStr=2"
    def callback(request):
        if request.headers["host"] == "short.example":
            return httpx.Response(302,headers={"location":url})
        return httpx.Response(200,json={"code":1,"result":{"news":{"newsId":1001,"title":"标题","content":"<p>正文。</p>"}}})
    assert (await make_reader(callback).read("https://short.example/news")).url == url


async def test_redirect_uses_new_validated_authority_and_never_sends_cookie_or_referer(monkeypatch):
    set_dns(monkeypatch, {"article.example": [EXAMPLE_IP], "next.example": [EXAMPLE_IP]})
    hosts = []

    def callback(request):
        hosts.append(request.headers["host"])
        assert request.extensions["sni_hostname"] == request.headers["host"]
        assert request.url.host == EXAMPLE_IP and "cookie" not in request.headers and "referer" not in request.headers
        if request.headers["host"] == "article.example":
            return httpx.Response(302, headers={"location": "https://next.example/final", "set-cookie": "secret=no"})
        return httpx.Response(200, headers={"content-type": "text/plain"}, text="   Public  text\n\n details ")

    result = await make_reader(callback).read("https://article.example/start")
    assert hosts == ["article.example", "next.example"]
    assert result.url == "https://next.example/final" and result.text == "Public text\ndetails"


@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "http://127.0.0.1/", "http://[::1]/", "http://service.internal/",
    "https://public.example:8443/", "http://user:password@public.example/",
    "https://public.example/?access_token=secret", "http://2130706433/", "https://example.org\\@other.org/",
])
async def test_unsafe_urls_are_rejected_before_request(url):
    def unexpected(_):
        pytest.fail("unsafe address reached transport")

    with pytest.raises(LinkReadUnavailable, match="安全"):
        await make_reader(unexpected).read(url)


@pytest.mark.parametrize("hosts", [
    ["10.0.0.5"], ["169.254.169.254"], [EXAMPLE_IP, "127.0.0.1"], ["64:ff9b::7f00:1"], ["2002:7f00:1::"],
    ["::ffff:10.0.0.5"], ["198.18.0.40", "192.168.1.10"],
])
async def test_private_and_mixed_dns_answers_are_blocked(monkeypatch, hosts):
    set_dns(monkeypatch, {"article.example": hosts})

    def unexpected(_):
        pytest.fail("unsafe DNS answer reached transport")

    with pytest.raises(LinkReadUnavailable, match="安全"):
        await make_reader(unexpected, network_fake_ip_ranges="198.18.0.0/15").read("https://article.example/post")


async def test_redirect_to_private_answer_is_blocked(monkeypatch):
    set_dns(monkeypatch, {"article.example": [EXAMPLE_IP], "next.example": ["192.168.1.80"]})
    calls = []

    def callback(request):
        calls.append(request.url.host)
        return httpx.Response(301, headers={"location": "//next.example/result"})

    with pytest.raises(LinkReadUnavailable, match="安全"):
        await make_reader(callback).read("https://article.example/start")
    assert calls == [EXAMPLE_IP]


@pytest.mark.parametrize(("host", "location", "error"), [
    ("mp.weixin.qq.com", "/mp/wappoc_appmsgcaptcha?poc_token=synthetic", "微信要求在浏览器中完成安全验证"),
    ("mp.weixin.qq.com", "https://mp.weixin.qq.com:443/mp/wappoc_appmsgcaptcha?poc_token=synthetic",
     "微信要求在浏览器中完成安全验证"),
    ("mp.weixin.qq.com", "https://other.example/mp/wappoc_appmsgcaptcha?poc_token=synthetic", "无法安全读取"),
    ("mp.weixin.qq.com", "/s?poc_token=synthetic", "无法安全读取"),
    ("other.example", "https://mp.weixin.qq.com/mp/wappoc_appmsgcaptcha?poc_token=synthetic", "无法安全读取"),
])
async def test_wechat_verification_is_explained_without_following_the_redirect(monkeypatch, host, location, error):
    set_dns(monkeypatch, {host: [EXAMPLE_IP]})
    requests = []

    def callback(request):
        requests.append(request.url.path)
        return httpx.Response(302, headers={"location": location})

    with pytest.raises(LinkReadUnavailable, match=error) as result:
        await make_reader(callback).read(f"https://{host}/s?mid=123")
    assert requests == ["/s"]
    assert "synthetic" not in str(result.value)


async def test_configured_fake_ip_is_never_dialed_and_public_doh_answer_is_pinned(monkeypatch):
    set_dns(monkeypatch, {"article.example": ["198.18.0.40", "fdfe:dcba:9876::88"]})
    history = []

    def callback(request):
        history.append(request.url.host)
        assert "cookie" not in request.headers
        if request.url.host == "1.1.1.1":
            assert request.headers["host"] == "cloudflare-dns.com"
            assert request.extensions["sni_hostname"] == "cloudflare-dns.com"
            assert request.url.params == httpx.QueryParams({"name": "article.example", "type": "A"})
            assert request.url.path == "/dns-query" and "private-path" not in str(request.url)
            return httpx.Response(200, headers={"content-type": "application/dns-json", "set-cookie": "ignored=yes"},
                                  json={"Status": 0, "Answer": [{"type": 1, "data": EXAMPLE_IP}]})
        assert request.headers["host"] == "article.example"
        assert request.extensions["sni_hostname"] == "article.example"
        return httpx.Response(200, headers={"content-type": "text/plain"}, text="Published result")

    result = await make_reader(callback, network_fake_ip_ranges="198.18.0.0/15,fdfe:dcba:9876::/48").read(
        "https://article.example/private-path"
    )
    assert history == ["1.1.1.1", EXAMPLE_IP] and result.text == "Published result"


async def test_private_doh_result_never_reaches_web_fetch(monkeypatch):
    set_dns(monkeypatch, {"article.example": ["198.18.0.40"]})
    calls = []

    def callback(request):
        calls.append(str(request.url.host))
        return httpx.Response(200, headers={"content-type": "application/dns-json"},
                              json={"Status": 0, "Answer": [{"type": 1, "data": "192.168.1.1"}]})

    with pytest.raises(LinkReadUnavailable, match="安全"):
        await make_reader(callback, network_fake_ip_ranges="198.18.0.0/15").read("https://article.example/post")
    assert calls == ["1.1.1.1"]


async def test_body_limits_mime_and_compression_are_enforced(monkeypatch):
    monkeypatch.setattr("packages.core.link_reader.MAX_BODY_BYTES", 20)
    set_dns(monkeypatch, {"article.example": [EXAMPLE_IP]})
    responses = [
        (httpx.Response(200, headers={"content-type": "application/pdf"}, content=b"abc"), "HTML"),
        (httpx.Response(200, headers={"content-type": "text/plain", "content-length": "40"}, content=b"abc"), "太大"),
        (httpx.Response(200, headers={"content-type": "text/plain"}, content=b"one " * 8), "太大"),
        (httpx.Response(200, headers={"content-type": "text/plain", "content-encoding": "br"}), "压缩"),
        (httpx.Response(200, headers={"content-type": "text/html"}, text="<script>x</script>"), "没有可读正文"),
    ]
    for response, message in responses:
        def callback(_request, response=response):
            return response

        with pytest.raises(LinkReadUnavailable, match=message):
            await make_reader(callback).read("https://article.example/post")


async def test_streaming_limit_does_not_rely_on_content_length(monkeypatch):
    class OverlongStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"Unbounded " * 3
            pytest.fail("reader consumed more data after exceeding the cap")

    monkeypatch.setattr("packages.core.link_reader.MAX_BODY_BYTES", 20)
    set_dns(monkeypatch, {"article.example": [EXAMPLE_IP]})
    response = httpx.Response(200, headers={"content-type": "text/plain"}, stream=OverlongStream())
    with pytest.raises(LinkReadUnavailable, match="太大"):
        await make_reader(lambda _: response).read("https://article.example/post")


async def test_visible_text_is_bounded_and_exposes_truncation(monkeypatch):
    monkeypatch.setattr("packages.core.link_reader.MAX_TEXT_CHARS", 15)
    set_dns(monkeypatch, {"article.example": [EXAMPLE_IP]})
    response = httpx.Response(200, headers={"content-type": "text/plain"}, text="Something long and public")
    page = await make_reader(lambda _: response).read("https://article.example/post")
    assert page.text == "Something long" and page.truncated is True
    assert "https://" not in repr(page) and "Something long" not in repr(page)


async def test_timeout_includes_dns(monkeypatch):
    monkeypatch.setattr("packages.core.link_reader.TOTAL_TIMEOUT", 0.01)

    async def slow(*_args, **_kwargs):
        await asyncio.sleep(1)

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", slow)
    with pytest.raises(LinkReadUnavailable, match="超时"):
        await make_reader(lambda _: pytest.fail("DNS timed out")).read("https://article.example/post")


async def test_research_can_locate_a_passage_beyond_the_normal_page_preview_without_exporting_the_query(monkeypatch):
    set_dns(monkeypatch, {"article.example": [EXAMPLE_IP]})
    body = ("old details " * 2700) + "Asterion numeric comparison " + ("appendix " * 1800)
    requests = []
    def respond(request):
        requests.append(request)
        return httpx.Response(200, text=body, headers={"Content-Type": "text/plain"})
    reader = make_reader(respond)
    direct = await reader.read("https://article.example/guide")
    found = await reader.read("https://article.example/guide", query="Asterion")
    assert direct.truncated and found.truncated
    assert "Asterion" not in direct.text and "Asterion" in found.text
    assert len(found.text) <= 14000
    assert all("Asterion" not in str(r.url) + str(r.headers) and not r.content for r in requests)


def test_long_document_selection_is_bounded_and_keeps_neighbouring_conditions():
    from packages.core.search_evidence import page_passages
    text = "通用章节说明" * 2510 + "资料开放申请，只有登记读者可以申请。本月开放到周五。" + "通用章节说明"*2600
    snippet = page_passages(text, "读者申请开放时间", 1600)
    assert "登记读者可以申请。本月开放到周五" in snippet
    assert len(snippet) <= 1600
