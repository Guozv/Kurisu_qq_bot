"""Fetch the visible text of one public page over a bounded, pinned connection."""

import asyncio
import ipaddress
import json
import re
import socket
from dataclasses import dataclass, field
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


class LinkReadUnavailable(Exception):
    """A safe error message that does not contain a URL or response content."""


@dataclass(frozen=True, slots=True)
class Page:
    url: str = field(repr=False)
    title: str
    text: str = field(repr=False)
    truncated: bool = False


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


def _extract(url: httpx.URL, mime: str, body: bytes, charset: str | None, query: str = "") -> Page:
    title = url.host
    if mime in {"text/html", "application/xhtml+xml"}:
        soup = BeautifulSoup(body, "html.parser", from_encoding=charset)
        if soup.title:
            title = soup.title.get_text(" ", strip=True) or title
        for item in soup.find_all(OMIT_ELEMENTS):
            if item.parent is not None:
                item.decompose()
        for item in soup.select('[hidden], [aria-hidden="true"]'):
            if item.parent is not None:
                item.decompose()
        content = soup.find("main") or soup.find("article") or soup.body or soup
        text = content.get_text("\n", strip=True)
    else:
        try:
            text = body.decode(charset or "utf-8-sig", errors="replace")
        except (LookupError, UnicodeError):
            text = body.decode("utf-8-sig", errors="replace")
    text = _compact_text(text)
    truncated = len(text) > MAX_TEXT_CHARS
    # Search terms are applied locally, never added to the HTTP request.
    # Select from the entire bounded body before truncating long documentation.
    text = (page_passages(text, query, MAX_TEXT_CHARS) if query else text[:MAX_TEXT_CHARS]).rstrip()
    if not text or not any(char.isalnum() for char in text):
        raise LinkReadUnavailable("这个页面没有可读正文，可能需要登录或由网页脚本加载。")
    title = " ".join(_compact_text(title).split())[:MAX_TITLE_CHARS] or url.host
    return Page(str(url), title, text, truncated=truncated)


class LinkReader:
    def __init__(self, settings, *, transport=None):
        self.settings = settings
        self.transport = transport
        self.slots = asyncio.Semaphore(2)

    async def read(self, url: str, *, query: str = "") -> Page:
        current = _validate_url(url)
        try:
            async with asyncio.timeout(TOTAL_TIMEOUT):
                async with self.slots:
                    async with httpx.AsyncClient(
                        transport=self.transport, follow_redirects=False, trust_env=False,
                        limits=httpx.Limits(max_keepalive_connections=0), timeout=httpx.Timeout(6, connect=4),
                        headers={"User-Agent": "Kurisu Link Reader/1.0", "Accept-Encoding": "identity",
                                 "Connection": "close"},
                    ) as client:
                        return await self._read_redirects(client, current, query)
        except (TimeoutError, httpx.TimeoutException):
            raise LinkReadUnavailable("读取网页超时，请稍后再试。") from None
        except (httpx.HTTPError, OSError, ValueError, RecursionError):
            raise LinkReadUnavailable(UNREACHABLE) from None

    async def _read_redirects(self, client, current, query=""):
        for hop in range(MAX_REDIRECTS + 1):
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
                    continue
                if not response.is_success:
                    raise LinkReadUnavailable(UNREACHABLE)
                mime = _content_type(response)
                if mime not in WEB_TYPES:
                    raise LinkReadUnavailable(UNSUPPORTED)
                body = await _body(response, MAX_BODY_BYTES)
                return await asyncio.to_thread(_extract, current, mime, body, response.charset_encoding, query)
            finally:
                await response.aclose()
        raise LinkReadUnavailable("网页跳转次数过多或跳转地址有误。")

    async def _fetch(self, client, url):
        host = url.raw_host.decode("ascii")
        port = 443 if url.scheme == "https" else 80
        for address in (await self._resolve(client, host, port))[:2]:
            pinned = url.copy_with(host=address)
            # Bypass cookie merging, and certify the original host instead of the numeric destination.
            request = httpx.Request(
                "GET", pinned,
                headers={**client.headers, "host": url.netloc.decode("ascii"),
                         "accept": "text/html, application/xhtml+xml;q=0.9, text/plain;q=0.8, text/markdown;q=0.8"},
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
