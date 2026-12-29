"""Validate Xiaohongshu navigation targets and fetch through the pinned public reader.

Only the current request owns a share token. Avoid urlsplit/urljoin on input
here because urllib caches parsed URLs (including query strings) globally.
"""

import asyncio
import logging
import re
from contextvars import ContextVar
from urllib.parse import parse_qsl, urlencode

import httpx

from packages.core.link_reader import REDIRECT_CODES, LinkReader, _body, _content_type

ORIGIN = "https://www.xiaohongshu.com"
REDNOTE = "https://www.rednote.com"
SHORT = "https://xhslink.com"
_NOTE = re.compile(r"/(?:explore|discovery/item)/([0-9a-fA-F]{24})")
_SHORT_PATH = re.compile(r"/(?:(?:a|o|m)/)?[a-zA-Z0-9_-]{4,64}")
_LINK = re.compile(r"(?i:https?)://([a-zA-Z0-9.]+)(/[^?#]*)(?:\?([^#]*))?(?:#.*)?")
_PARAMS = {
    "xsec_source": re.compile(r"[a-zA-Z0-9_-]{1,64}"),
    "xsec_token": re.compile(r"[a-zA-Z0-9_~+./-]{1,512}={0,2}"),
}


def _minimal(raw: str, *, redirect: bool = False) -> str:
    if not isinstance(raw, str) or not 1 <= len(raw) <= 4096 or re.search(r"[\\\s\x00-\x1f\x7f]", raw):
        return ""
    match = _LINK.fullmatch(raw)
    if not match:
        return ""
    host, path, query = match.groups()
    origin = "https://" + host.lower()
    if not redirect and origin == SHORT:
        return origin + path if _SHORT_PATH.fullmatch(path) else ""
    if origin != ORIGIN and not (redirect and origin == REDNOTE):
        return ""
    if redirect and (not raw.startswith("https://") or "#" in raw):
        return ""
    if not _NOTE.fullmatch(path):
        return ""
    try:
        pairs = parse_qsl(
            (query or "").replace("+", "%2B"), keep_blank_values=True, errors="strict", max_num_fields=64
        )
    except (ValueError, UnicodeError):
        return ""
    accepted = {}
    for key, value in pairs:
        if key not in _PARAMS:
            if redirect:
                return ""
            continue
        if key in accepted or not _PARAMS[key].fullmatch(value):
            return ""
        accepted[key] = value
    params = urlencode([(key, accepted[key]) for key in _PARAMS if key in accepted])
    return origin + path + ("?" + params if params else "")


def candidate(raw: str) -> str:
    """The minimal transient navigation URL. Never display, log or persist it."""
    return _minimal(raw)


def public_url(raw: str) -> str:
    """Only a note permalink can leave the reader. Short codes must be resolved first."""
    link = candidate(raw)
    return link.partition("?")[0] if link.startswith(ORIGIN + "/") else ""


def note_id(raw: str) -> str:
    return public_url(raw).rpartition("/")[2]


def same_note_redirect(source: str, destination: str) -> bool:
    """Allow only the original HTTPS request or its exact official Rednote equivalent."""
    start = _minimal(source, redirect=True)
    end = _minimal(destination, redirect=True)
    if not start or not end:
        return False
    return end == start or (start.startswith(ORIGIN + "/") and end == REDNOTE + start[len(ORIGIN) :])


# httpcore's DEBUG response-header trace contains Location and Set-Cookie. The
# filter affects this task only, including when other readers run concurrently.
_fetching = ContextVar("xhs_fetching", default=False)


def _outside_reader(record):
    return not _fetching.get()


for _logger in ("httpcore.http11", "httpcore.http2", "httpcore.connection"):
    logging.getLogger(_logger).addFilter(_outside_reader)


class _DirectClient:
    """LinkReader transport adapter without HTTPX request logging or a cookie jar."""

    headers = {"User-Agent": "Kurisu Link Reader/1.0", "Accept-Encoding": "identity", "Connection": "close"}

    def __init__(self, transport):
        self.transport = transport

    async def send(self, request, *, stream):
        request.extensions["timeout"] = httpx.Timeout(6, connect=4).as_dict()
        return await self.transport.handle_async_request(request)


async def _get(url: str, settings, *, allowed: set[str], limit: int) -> tuple[int, str, bytes]:
    """One uncredentialed, non-redirecting GET. The caller validates each target."""
    quiet = _fetching.set(True)
    try:
        async with asyncio.timeout(8), httpx.AsyncHTTPTransport(trust_env=False) as transport:
            reader = LinkReader(settings)
            response = await reader._fetch(
                _DirectClient(transport), httpx.URL(url), accept=", ".join(sorted(allowed)) or "text/html"
            )
            try:
                if response.status_code in REDIRECT_CODES:
                    return response.status_code, response.headers.get("location", ""), b""
                if response.status_code == 200 and _content_type(response) in allowed:
                    return 200, "", await _body(response, limit)
                return response.status_code, "", b""
            finally:
                await response.aclose()
    except (httpx.HTTPError, OSError, ValueError, TimeoutError):
        pass
    finally:
        _fetching.reset(quiet)
    raise ValueError("小红书页面暂时无法访问")


async def resolve(raw: str, settings) -> str:
    """Expand an official short link via its Location only, without visiting the note."""
    link = candidate(raw)
    if link.startswith(SHORT + "/"):
        try:
            _, location, _ = await _get(link, settings, allowed=set(), limit=0)
            link = candidate(location) if location.startswith("https://") else ""
        except Exception:
            link = ""
    if not link.startswith(ORIGIN + "/"):
        raise ValueError("无法识别小红书笔记链接")
    return link
