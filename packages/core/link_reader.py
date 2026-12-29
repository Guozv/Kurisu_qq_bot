"""Fetch the visible text of one public page over a bounded, pinned connection."""

import asyncio
import ipaddress
import json
import re
import socket
from dataclasses import dataclass, field
from datetime import date, datetime
from html import escape
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from packages.core.link_intent import LinkIntentError, normalize_link_url
from packages.core.network import destination_allowed
from packages.core.search_evidence import page_passages

MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_TEXT_CHARS = 14_000
MAX_TITLE_CHARS = 300
MAX_REDIRECTS = 3
TOTAL_TIMEOUT = 12
WEB_TYPES = {"text/html", "application/xhtml+xml", "text/plain", "text/markdown"}
REDIRECT_CODES = {301, 302, 303, 307, 308}
DOH_URL = "https://1.1.1.1/dns-query"
DOH_HOST = "cloudflare-dns.com"
IPV6_TRANSITION_NETWORKS = tuple(ipaddress.ip_network(network) for network in (
    "64:ff9b::/96", "64:ff9b:1::/48", "2001::/32", "2002::/16",
))
OMIT_ELEMENTS = (
    "script", "style", "noscript", "iframe", "frame", "template", "nav", "footer", "aside", "form", "button",
    "svg", "canvas", "video", "audio", "select", "textarea", "head",
)
UNSAFE_ADDRESS = "这个链接无法安全读取，请使用公开的 HTTP 或 HTTPS 网页地址。"
UNREACHABLE = "网页暂时无法访问，请检查链接是否可以公开打开。"
TOO_LARGE = "网页正文太大，暂时无法读取。"
UNSUPPORTED = "目前只支持读取公开的 HTML 网页和纯文本链接。"
WECHAT_VERIFICATION = "微信要求在浏览器中完成安全验证，暂时读不到这篇文章。可以复制正文过来，或发正文截图。"
PAGE_ACCEPT = "text/html, application/xhtml+xml;q=0.9, text/plain;q=0.8, text/markdown;q=0.8"
WMPVP_UNAVAILABLE = "完美世界电竞的新闻正文暂时无法读取，文章可能已下架或需要授权。"


class LinkReadUnavailable(Exception):
    """A safe error message that does not contain a URL or response content."""


@dataclass(frozen=True, slots=True)
class Page:
    url: str = field(repr=False)
    title: str
    text: str = field(repr=False)
    truncated: bool = False
    published_at: str = ""
    links: tuple[tuple[str, str], ...] = field(default=(), repr=False, compare=False)


def _public_address(value: str) -> bool:
    if not destination_allowed(value):
        return False
    ip = ipaddress.ip_address(value)
    if isinstance(ip, ipaddress.IPv6Address):
        # Do not dial addresses that encode an IPv4 route below the IPv6 layer.
        return not ip.scope_id and all(ip not in network for network in IPV6_TRANSITION_NETWORKS)
    return True


def _address_order(value: str) -> bool:
    # Prefer IPv4 when the host also has IPv6, since containers may lack an IPv6 route.
    return ipaddress.ip_address(value).version == 6


def _validate_url(value: str) -> httpx.URL:
    try:
        return httpx.URL(normalize_link_url(value))
    except (LinkIntentError, httpx.InvalidURL, ValueError):
        raise LinkReadUnavailable(UNSAFE_ADDRESS) from None


def _is_wechat_verification(source: httpx.URL, destination: str) -> bool:
    if source.host != "mp.weixin.qq.com":
        return False
    target = urlsplit(destination)
    return (target.scheme == "https" and target.netloc.lower() in {"mp.weixin.qq.com", "mp.weixin.qq.com:443"}
            and target.path == "/mp/wappoc_appmsgcaptcha")


def _content_type(response: httpx.Response) -> str:
    return response.headers.get("content-type", "").partition(";")[0].strip().lower()


def _wmpvp_api(url: httpx.URL) -> httpx.URL | None:
    """The public news page loads its article from this same publisher's API."""
    if url.host != "news.wmpvp.com" or url.path != "/news.html":
        return None
    if "1" in url.params.get_list("preview"):
        raise LinkReadUnavailable("新闻预览链接需要发布者授权，请提供已公开发布的文章链接。")
    if any(len(url.params.get_list(key)) > 1 for key in ("id", "game", "gameTypeStr")):
        raise LinkReadUnavailable("新闻链接包含重复的文章编号或游戏类型。")
    article_id = url.params.get("id", "")
    game = (url.params.get("game") or url.params.get("gameTypeStr") or "").lower()
    game = {"dota2": "1", "csgo": "2", "deadlock": "3"}.get(game, game)
    if not re.fullmatch(r"[0-9]{1,18}", article_id) or int(article_id) < 1 or game not in {"1", "2", "3"}:
        raise LinkReadUnavailable("新闻链接缺少有效的文章编号或游戏类型。")
    return httpx.URL("https://appactivity.wmpvp.com/steamcn/app/news/getAppNewsById", params={
        "gameType": game, "newsId": str(int(article_id)), "darkType": "0",
    })


async def _body(response: httpx.Response, limit: int) -> bytes:
    if response.headers.get("content-encoding", "identity").strip().lower() not in {"", "identity"}:
        raise LinkReadUnavailable("网页使用了暂不支持的压缩格式。")
    declared = response.headers.get("content-length")
    if declared is not None:
        if not declared.isascii() or not declared.isdecimal() or len(declared) > 12:
            raise LinkReadUnavailable(UNREACHABLE)
        if int(declared) > limit:
            raise LinkReadUnavailable(TOO_LARGE)
    data = bytearray()
    async for chunk in response.aiter_bytes():
        if len(data) + len(chunk) > limit:
            raise LinkReadUnavailable(TOO_LARGE)
        data.extend(chunk)
    return bytes(data)


def _compact_text(value: str) -> str:
    value = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b\u202a-\u202e\u2066-\u2069]", "", value)
    return "\n".join(line for raw in value.splitlines() if (line := " ".join(raw.split())))


def _publication_date(soup, url):
    """Publication metadata only; modification/crawl dates are not news dates."""
    def valid(value):
        if not isinstance(value,str) or len(value) > 80:
            return ""
        value = value.strip()
        if re.fullmatch(r"\d{4}/\d{2}/\d{2}",value):
            value = value.replace("/","-")
        try:
            date.fromisoformat(value) if len(value) == 10 else datetime.fromisoformat(value.replace("Z","+00:00"))
        except ValueError:
            return ""
        return value
    keys = {"article:published_time","datepublished","pubdate","parsely-pub-date","citation_date","dc.date.issued"}
    for tag in soup.find_all("meta"):
        key = str(tag.get("property") or tag.get("name") or tag.get("itemprop") or "").casefold()
        if key in keys and (stamp := valid(tag.get("content"))):
            return stamp
    def identity(value):
        if not isinstance(value,str) or len(value) > 2048:
            return None
        try:
            parsed = urlsplit(urljoin(str(url),value))
            return parsed.netloc.casefold(), parsed.path.rstrip("/"), parsed.query
        except ValueError:
            return None
    identities = {identity(str(url))}
    canonical = soup.select_one('link[rel="canonical"][href]')
    if canonical:
        identities.add(identity(canonical["href"]))
    identities.discard(None)
    anonymous = []
    articles = 0
    for tag in soup.find_all("script",type="application/ld+json")[:8]:
        raw = tag.get_text()
        if len(raw) > 200_000:
            continue
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        pending = data if isinstance(data,list) else [data]
        for _ in range(3):
            children = []
            for item in pending[:40]:
                if not isinstance(item,dict):
                    continue
                types = item.get("@type")
                types = types if isinstance(types,list) else [types]
                if any(kind in {"NewsArticle","BlogPosting","Article","TechArticle","ScholarlyArticle"} for kind in types if isinstance(kind,str)):
                    if stamp := valid(item.get("datePublished")):
                        articles += 1
                        address = item.get("url") or item.get("mainEntityOfPage") or item.get("@id")
                        if isinstance(address,dict):
                            address = address.get("@id") or address.get("url")
                        if identity(address) in identities:
                            return stamp
                        if not address:
                            anonymous.append(stamp)
                graph = item.get("@graph")
                if isinstance(graph,list):
                    children.extend(graph[:40])
            pending = children
    if articles == 1 and len(anonymous) == 1:
        return anonymous[0]
    area = soup.find("article") or soup.find("main")
    times = area.find_all("time",datetime=True) if area else []
    published = [tag for tag in times if tag.get("itemprop") == "datePublished"]
    if len(published) == 1:
        return valid(published[0].get("datetime"))
    return ""


def _notice_label(tag, label):
    """Keep the full visible notice title and its list date, never the attached abstract."""
    heading = tag.find(["h1", "h2", "h3", "h4", "h5", "h6"])
    if heading:
        label = heading.get_text(" ", strip=True)[:160]
    full = " ".join(tag.get("title", "").split())[:160]
    if full and (full.startswith(label.rstrip(".… ")) or label.startswith(full)):
        label = full
    elif not heading and tag.find(["div", "p", "br"]):
        label = next((s for s in tag.stripped_strings if not re.fullmatch(r"[\d./ -]+", s)), "")[:160]
    item = tag.find_parent("li") or tag.parent
    if label and len(item.find_all("a", href=True, limit=2)) == 1:
        # Dates embedded in a preview may describe deadlines rather than publication.
        outside = item.get_text(" ", strip=True).replace(tag.get_text(" ", strip=True), " ")
        stamp = re.search(r"20\d\d[-./年]\d{1,2}[-./月]\d{1,2}日?", outside)
        if stamp and stamp[0] not in label:
            label += " · " + stamp[0]
    return label


def _article_links(content, url, *, notice_paths=None):
    """Bound follow-up choices to visible same-origin anchors. Never use page-supplied base URLs."""
    from packages.core.memory_privacy import is_private_link_url

    seen = {str(url)}
    # Filter notice columns before the cap: some school sites repeat hundreds of navigation anchors.
    for tag in content.find_all("a", href=notice_paths or True, limit=160):
        href = tag["href"].strip()
        if not href or href.startswith("#") or len(href) > 2048 or tag.has_attr("download"):
            continue
        try:
            resolved = urljoin(str(url), href)
            address = normalize_link_url(resolved)
            target = httpx.URL(address)
        except (ValueError, httpx.InvalidURL):
            continue
        if (target.scheme, target.netloc) != (url.scheme, url.netloc):
            continue
        if address in seen or is_private_link_url(resolved):
            continue
        label = " ".join(tag.get_text(" ", strip=True).split())[:160]
        if notice_paths and label:
            label = _notice_label(tag, label)
        if label:
            seen.add(address)
            yield label, address
            if len(seen) > 64:
                break


def _extract(
    url: httpx.URL, mime: str, body: bytes, charset: str | None, query: str = "", *, links=False, notice_paths=None
) -> Page:
    anchors = ()
    omitted_examples = False
    title = url.host
    published_at = ""
    if mime in {"text/html", "application/xhtml+xml"}:
        soup = BeautifulSoup(body, "html.parser", from_encoding=charset)
        published_at = _publication_date(soup, url)
        if soup.title:
            title = soup.title.get_text(" ", strip=True) or title
        if notice_paths and notice_paths.fullmatch(url.path):
            # VSB sites may wrap the public article in a form. Isolate the visible body
            # before dropping forms, controls and navigation, including adjacent news.
            for item in soup.select('[hidden], [aria-hidden="true"], input, button, select, textarea'):
                if item.parent is not None:
                    item.decompose()
            soup = soup.select_one("#vsb_content, #vsb_content_2, .v_news_content") or soup.find("article")
            if not soup:
                raise LinkReadUnavailable("未取得可核验的公告正文。")
        for item in soup.find_all(OMIT_ELEMENTS):
            if item.parent is not None:
                item.decompose()
        for item in soup.select('[hidden], [aria-hidden="true"]'):
            if item.parent is not None:
                item.decompose()
        content = soup.find("main") or soup.find("article") or soup.body or soup
        if links:
            # An unsafe example must not make the surrounding manual unreadable.
            # Drop entire self-contained blocks before flattening syntax-highlighted spans.
            # The owner reader still validates the final text against actual credentials.
            from packages.core.private_hybrid import clean
            for block in content.find_all("pre", limit=256):
                if block.parent is None:
                    continue
                sample = block.get_text().strip()
                if sample and not clean(sample, None, limit=1, for_model=True):
                    block.decompose()
                    omitted_examples = True
            anchors = tuple(_article_links(content, url, notice_paths=notice_paths))
        text = content.get_text("\n", strip=True)
    else:
        try:
            text = body.decode(charset or "utf-8-sig", errors="replace")
        except (LookupError, UnicodeError):
            text = body.decode("utf-8-sig", errors="replace")
    text = _compact_text(text)
    truncated = omitted_examples or len(text) > MAX_TEXT_CHARS
    # Search terms are applied locally, never added to the HTTP request.
    # Select from the entire bounded body before truncating long documentation.
    text = (page_passages(text, query, MAX_TEXT_CHARS) if query else text[:MAX_TEXT_CHARS]).rstrip()
    if not text or not any(char.isalnum() for char in text):
        raise LinkReadUnavailable("这个页面没有可读正文，可能需要登录或由网页脚本加载。")
    title = " ".join(_compact_text(title).split())[:MAX_TITLE_CHARS] or url.host
    return Page(str(url), title, text, truncated=truncated, published_at=published_at, links=anchors)


class LinkReader:
    def __init__(self, settings, *, transport=None, private_documents=False, links=False, notice_paths=None):
        self.links = links
        self.notice_paths = notice_paths
        self.private_documents = private_documents
        self.settings = settings
        self.transport = transport
        self.slots = asyncio.Semaphore(2)

    async def read(self, url: str, *, query: str = "", url_policy=None) -> Page:
        current = _validate_url(url)
        if url_policy is not None:
            url_policy(str(current))
        try:
            async with asyncio.timeout(TOTAL_TIMEOUT):
                async with self.slots:
                    async with httpx.AsyncClient(
                        transport=self.transport, follow_redirects=False, trust_env=False,
                        limits=httpx.Limits(max_keepalive_connections=0), timeout=httpx.Timeout(6, connect=4),
                        headers={"User-Agent": "Kurisu Link Reader/1.0", "Accept-Encoding": "identity",
                                 "Connection": "close"},
                    ) as client:
                        return await self._read_redirects(client, current, query, url_policy=url_policy)
        except (TimeoutError, httpx.TimeoutException):
            raise LinkReadUnavailable("读取网页超时，请稍后再试。") from None
        except (httpx.HTTPError, OSError, ValueError, RecursionError):
            raise LinkReadUnavailable(UNREACHABLE) from None

    async def _read_redirects(self, client, current, query="", url_policy=None):
        for hop in range(MAX_REDIRECTS + 1):
            if url_policy is not None:
                url_policy(str(current))
            article_api = _wmpvp_api(current)
            if article_api is not None:
                if url_policy is not None:
                    url_policy(str(article_api))
                return await self._read_wmpvp(client, current, article_api, query)
            if self.private_documents:
                response = await self._fetch(client,current,accept=PAGE_ACCEPT+", application/pdf, application/json")
            else:
                response = await self._fetch(client, current)
            try:
                if response.status_code in REDIRECT_CODES:
                    location = response.headers.get("location")
                    if not location or hop == MAX_REDIRECTS:
                        raise LinkReadUnavailable("网页跳转次数过多或跳转地址有误。")
                    # Validate the raw Location too, since the URL parser may normalize controls and escapes.
                    if "\\" in location or any(ord(c) < 33 or ord(c) == 127 for c in location):
                        raise LinkReadUnavailable(UNSAFE_ADDRESS)
                    # urllib's reference resolution preserves authority syntax for the static guard.
                    target = urljoin(str(current), location)
                    if _is_wechat_verification(current, target):
                        raise LinkReadUnavailable(WECHAT_VERIFICATION)
                    current = _validate_url(target)
                    if url_policy is not None:
                        url_policy(str(current))
                    continue
                if not response.is_success:
                    raise LinkReadUnavailable(UNREACHABLE)
                mime = _content_type(response)
                if self.private_documents and mime == "application/pdf":
                    from packages.core.agent_documents import read_pdf
                    return await read_pdf(str(current),await _body(response,20*1024*1024))
                if self.private_documents and mime == "application/json" and current.host=="api.github.com":
                    return Page(str(current),"GitHub",(await _body(response,MAX_BODY_BYTES)).decode())
                if mime not in WEB_TYPES:
                    raise LinkReadUnavailable(UNSUPPORTED)
                body = await _body(response, MAX_BODY_BYTES)
                return await asyncio.to_thread(
                    _extract, current, mime, body, response.charset_encoding, query,
                    links=self.links, notice_paths=self.notice_paths,
                )
            finally:
                await response.aclose()
        raise LinkReadUnavailable("网页跳转次数过多或跳转地址有误。")

    async def _read_wmpvp(self, client, source, api, query):
        # No app login, cookies, device identifiers, or preview endpoint. The
        # ordinary web page uses this GET endpoint for its published articles.
        response = await self._fetch(client, api, accept="application/json")
        try:
            if not response.is_success or _content_type(response) != "application/json":
                raise LinkReadUnavailable(WMPVP_UNAVAILABLE)
            data = json.loads(await _body(response, MAX_BODY_BYTES))
        finally:
            await response.aclose()
        result = data.get("result") if isinstance(data, dict) else None
        news = result.get("news") if isinstance(result, dict) else None
        if (not isinstance(data, dict) or type(data.get("code")) is not int or data["code"] not in {0, 1}
                or not isinstance(news, dict) or str(news.get("newsId")) != api.params["newsId"]
                or not isinstance(news.get("content"), str) or not news["content"].strip()):
            raise LinkReadUnavailable(WMPVP_UNAVAILABLE)
        title = news.get("title") if isinstance(news.get("title"), str) else "完美世界电竞新闻"
        html = "<html><head><title>" + escape(title[:MAX_TITLE_CHARS]) + "</title></head><body><article>" + news["content"] + "</article></body></html>"
        return await asyncio.to_thread(_extract, source, "text/html", html.encode("utf-8"), "utf-8", query)

    async def _fetch(self, client, url, *, accept=PAGE_ACCEPT):
        host = url.raw_host.decode("ascii")
        port = 443 if url.scheme == "https" else 80
        for address in (await self._resolve(client, host, port))[:2]:
            pinned = url.copy_with(host=address)
            # Bypass cookie merging, and certify the original host instead of the numeric destination.
            request = httpx.Request(
                "GET", pinned,
                headers={**client.headers, "host": url.netloc.decode("ascii"),
                         "accept": accept},
                extensions={"sni_hostname": host},
            )
            try:
                return await client.send(request, stream=True)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                continue
        raise LinkReadUnavailable(UNREACHABLE)

    async def _resolve(self, client, host: str, port: int) -> list[str]:
        try:
            ipaddress.ip_address(host)
        except ValueError:
            records = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
            addresses = list(dict.fromkeys(record[4][0] for record in records))
        else:
            addresses = [host]
        if addresses and all(_public_address(address) for address in addresses):
            return sorted(addresses, key=_address_order)
        if addresses and all(not destination_allowed(address) and destination_allowed(address, self.settings)
                             for address in addresses):
            # A configured fake-IP DNS answer is never dialed. Resolve that hostname separately.
            return await self._resolve_doh(client, host)
        raise LinkReadUnavailable(UNSAFE_ADDRESS)

    async def _resolve_doh(self, client, host: str) -> list[str]:
        for record_type in ("A", "AAAA"):
            request = httpx.Request(
                "GET", DOH_URL, params={"name": host, "type": record_type},
                headers={**client.headers, "host": DOH_HOST, "accept": "application/dns-json"},
                extensions={"sni_hostname": DOH_HOST},
            )
            response = await client.send(request, stream=True)
            try:
                if not response.is_success or _content_type(response) != "application/dns-json":
                    raise LinkReadUnavailable(UNREACHABLE)
                data = json.loads(await _body(response, 16 * 1024))
            finally:
                await response.aclose()
            if not isinstance(data, dict) or data.get("Status") != 0 or not isinstance(data.get("Answer", []), list):
                raise LinkReadUnavailable(UNREACHABLE)
            addresses = [record.get("data") for record in data.get("Answer", [])
                         if isinstance(record, dict) and record.get("type") in (1, 28)]
            if any(not isinstance(value, str) or not _public_address(value) for value in addresses):
                raise LinkReadUnavailable(UNSAFE_ADDRESS)
            if addresses:
                return sorted(set(addresses), key=_address_order)
        raise LinkReadUnavailable(UNREACHABLE)
