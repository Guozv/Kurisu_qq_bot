"""Search one public picture and download it only through Brave's image proxy."""

from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from urllib.parse import urljoin, urlsplit

import httpx

from packages.core.media import MediaUnavailable, _image_type, _resolve_public_host
from packages.core.outbound_media import MAX_IMAGE_BYTES, MediaReply, normalize_image
from packages.core.vision_query import _safe_query
from packages.core.websearch import SearchUnavailable, _safe_url, _secret, _validate_scope

API_HOST = "api.search.brave.com"
API_URL = f"https://{API_HOST}/res/v1/images/search"
THUMBNAIL_HOST = "imgs.search.brave.com"
RESULT_LIMIT = 5
DOWNLOAD_LIMIT = 3
REDIRECT_LIMIT = 2
MAX_RESPONSE_BYTES = 128 * 1024
IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
REDIRECT_CODES = {301, 302, 303, 307, 308}

ERRORS = {
    "disabled": "搜图功能已关闭。",
    "not_configured": "搜图尚未配置 Brave Images API 密钥。",
    "invalid_scope": "当前会话无法使用搜图。",
    "invalid_query": "请提供不超过 128 字的公开搜索词，例如 /搜图 小熊猫。不要包含账号、密钥或链接。",
    "unauthorized": "搜图服务授权失败，请检查 Brave API 密钥和图片搜索权限。",
    "balance": "搜图服务额度不足，请检查 Brave API 账户。",
    "busy": "搜图服务请求过多，请稍后再试。",
    "timeout": "搜图超时，请稍后再试。",
    "unavailable": "搜图暂时不可用，请稍后再试。",
    "no_results": "没有找到合适的图片，请换个公开关键词。",
    "no_image": "找到了图片结果，但缩略图暂时无法读取，请换个关键词或稍后再试。",
}

# Keep ordinary questions, image analysis and third-person statements on the chat path.
_PREFIX = r"(?:请\s*)?(?:帮我\s*)?(?:(?:上网|网上|联网)\s*)?"
_IMPERATIVE_QUERY = re.compile(_PREFIX + r"(?:搜图|找图|搜索图片)(?:\s+|\s*[:：]\s*)(?P<query>.+)")
_IMAGE_ITEM = r"(?P<query>.+?)(?:的\s*)?(?:图片|照片|相片|图像|图)"
_REQUEST_PICTURE = re.compile(
    _PREFIX + r"(?:搜索|搜|找|查找)\s*(?:一下\s*)?(?:[一1]?\s*张|[一1]?\s*幅)\s*"
    + _IMAGE_ITEM + r"(?:\s*(?:并|然后)?\s*(?:发过来|发来|发给我(?:看)?|给我看|给我))?"
)
_REQUEST_SEND = re.compile(
    _PREFIX + r"(?:搜索|搜|找|查找)\s*(?:一下\s*)?"
    + _IMAGE_ITEM + r"\s*(?:并|然后)?\s*(?:发过来|发来|发给我(?:看)?|给我看)"
)
_SEND_FIRST = re.compile(_PREFIX + r"(?:给我发|发给我|发我|发)\s*(?:[一1]?\s*张|[一1]?\s*幅)\s*" + _IMAGE_ITEM)
_UPLOADED_REFERENCE = re.compile(
    r"^(?:(?:刚才|前面|上面|下面|前一条|上一条|引用)\s*)?(?:这|那)(?:个|张|幅|些|里的)|"
    r"^(?:刚发|原来|之前发|刚上传|引用|原图|(?:图|截图|照片|图片)(?:里|中|上))"
)
_NO_SEARCH = re.compile(r"(?:不要|不用|无需|别|不需要)\s*(?:联网|上网|搜索|搜图|找图|搜|查)")


def extract_image_query(text: str) -> str | None:
    """Return the current explicit public-image intent, without reading chat context."""
    if not isinstance(text, str) or not 1 <= len(text) <= 512:
        return None
    text = text.strip().rstrip("。！？?!~～").rstrip()
    if _NO_SEARCH.search(text):
        return None
    text = re.sub(r"(?:可以吗|好不好|谢谢|行吗|吧|嘛|吗)$", "", text).rstrip("，, ")
    for pattern in (_IMPERATIVE_QUERY, _REQUEST_PICTURE, _REQUEST_SEND, _SEND_FIRST):
        if match := pattern.fullmatch(text):
            query = match["query"].strip()
            if query and not _UPLOADED_REFERENCE.match(query):
                return query
    return None


def _public_query(query: str) -> str | None:
    if not isinstance(query, str) or len(query) > 128 or any(unicodedata.category(c) in {"Cc", "Cf"} for c in query):
        return None
    return _safe_query(unicodedata.normalize("NFKC", query))


def _thumbnail_url(value) -> bool:
    if not _safe_url(value):
        return False
    url = urlsplit(value)
    return url.scheme == "https" and url.hostname == THUMBNAIL_HOST and url.port in {None, 443} and not url.fragment


def _source_url(value) -> bool:
    if not _safe_url(value):
        return False
    url = urlsplit(value)
    return url.scheme == "https" and url.port in {None, 443}


class _ImageSearchError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(ERRORS[code])


async def _read_limited(response, limit):
    length = response.headers.get("content-length")
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise _ImageSearchError("unavailable")
    if length is not None and (not length.isascii() or not length.isdecimal()
                               or len(length) > 9 or not 0 < int(length) <= limit):
        raise _ImageSearchError("unavailable")
    data = bytearray()
    async for chunk in response.aiter_bytes():
        if len(data) + len(chunk) > limit:
            raise _ImageSearchError("unavailable")
        data.extend(chunk)
    if not data:
        raise _ImageSearchError("unavailable")
    return bytes(data)


class ImageSearchClient:
    def __init__(self, settings, transport=None):
        self.settings = settings
        self.transport = transport
        self.slots = asyncio.Semaphore(3)

    async def reply(self, scope, query) -> str | MediaReply:
        if not self.settings.imagesearch_enabled:
            return ERRORS["disabled"]
        try:
            _validate_scope(scope)
        except SearchUnavailable:
            return ERRORS["invalid_scope"]
        query = _public_query(query)
        if query is None:
            return ERRORS["invalid_query"]
        token = _secret(self.settings.brave_image_api_key).strip()
        if not token:
            return ERRORS["not_configured"]
        try:
            async with asyncio.timeout(self.settings.imagesearch_timeout_seconds), self.slots:
                async with httpx.AsyncClient(transport=self.transport, trust_env=False, follow_redirects=False,
                                             headers={"Accept-Encoding": "identity"}) as client:
                    candidates = await self._candidates(client, token, query)
                    for source, thumbnail in candidates:
                        try:
                            image = await self._download(client, thumbnail)
                        except (httpx.HTTPError, MediaUnavailable, _ImageSearchError):
                            continue
                        return MediaReply(text=f"图片来源：{source}", image=image)
                    return ERRORS["no_image" if candidates else "no_results"]
        except _ImageSearchError as error:
            return ERRORS[error.code]
        except (TimeoutError, httpx.TimeoutException):
            return ERRORS["timeout"]
        except (httpx.HTTPError, ValueError, RecursionError):
            return ERRORS["unavailable"]

    async def _candidates(self, client, token, query) -> list[tuple[str, str]]:
        if not await _resolve_public_host(API_HOST, 443, self.settings):
            raise _ImageSearchError("unavailable")
        async with client.stream("GET", API_URL,
                                 params={"q": query, "count": RESULT_LIMIT, "country": "ALL", "safesearch": "strict"},
                                 headers={"Accept": "application/json", "X-Subscription-Token": token}) as response:
            status = response.status_code
            if status in {401, 403}:
                raise _ImageSearchError("unauthorized")
            if status == 402:
                raise _ImageSearchError("balance")
            if status == 429:
                raise _ImageSearchError("busy")
            if status != 200 or _mime(response) != "application/json":
                raise _ImageSearchError("unavailable")
            data = json.loads(await _read_limited(response, MAX_RESPONSE_BYTES))

        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise _ImageSearchError("unavailable")
        query_info = data.get("query")
        if isinstance(query_info, dict) and query_info.get("show_strict_warning") is True:
            return []
        extra = data.get("extra")
        if isinstance(extra, dict) and extra.get("might_be_offensive") is True:
            return []
        candidates, seen = [], set()
        for item in data["results"][:RESULT_LIMIT]:
            if not isinstance(item, dict) or item.get("type") != "image_result":
                continue
            source = item.get("url")
            info = item.get("thumbnail")
            thumbnail = info.get("src") if isinstance(info, dict) else None
            if not _source_url(source) or not _thumbnail_url(thumbnail) or thumbnail in seen:
                continue
            candidates.append((source, thumbnail))
            seen.add(thumbnail)
            if len(candidates) >= DOWNLOAD_LIMIT:
                break
        return candidates

    async def _download(self, client, url) -> bytes:
        for hop in range(REDIRECT_LIMIT + 1):
            if not _thumbnail_url(url) or not await _resolve_public_host(THUMBNAIL_HOST, 443, self.settings):
                break
            # Never attach provider credentials or cookies to image requests.
            client.cookies.clear()
            async with client.stream("GET", url, headers={"Accept": ",".join(sorted(IMAGE_TYPES))}) as response:
                if response.status_code in REDIRECT_CODES:
                    location = response.headers.get("location", "")
                    if (hop >= REDIRECT_LIMIT or not location or len(location) > 2048 or "\\" in location
                            or any(ord(c) < 33 or ord(c) == 127 for c in location)):
                        break
                    try:
                        url = urljoin(url, location)
                    except ValueError:
                        break
                    continue
                mime = _mime(response)
                if response.status_code != 200 or mime not in IMAGE_TYPES:
                    break
                data = await _read_limited(response, MAX_IMAGE_BYTES)
            if _image_type(data) != mime:
                break
            return await asyncio.to_thread(normalize_image, data)
        raise _ImageSearchError("no_image")


def _mime(response):
    return response.headers.get("content-type", "").partition(";")[0].strip().lower()
