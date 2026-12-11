"""Scoped, bounded web search using the provider's authenticated Search API."""
from __future__ import annotations

import asyncio
import ipaddress
import json
import math
import re
import socket
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit

import httpx

from packages.core.network import destination_allowed
from packages.core.search_evidence import (
    VOLATILE, canonical_url, fitted_context, labeled_event_date, observe, relevant_text, stamp,
)

ERRORS = {
    "disabled": "联网搜索功能已关闭。",
    "not_configured": "联网搜索尚未配置，请检查搜索接口和 API 密钥。",
    "invalid_scope": "当前会话范围无效，无法执行搜索。",
    "invalid_query": "搜索内容格式不正确。",
    "empty_query": "请提供要搜索的内容。",
    "query_too_long": "搜索词过长，请缩短到 128 个字符以内。",
    "no_results": "本次搜索没有找到可核实的结果，请换一个关键词。",
    "unauthorized": "搜索服务授权失败，请检查 API 密钥。",
    "balance": "搜索服务余额不足，请检查 API 账户。",
    "denied": "搜索请求被服务端拒绝，请调整关键词后重试。",
    "unsupported": "当前服务不支持此搜索接口。",
    "busy": "搜索服务正忙，请稍后再试。",
    "timeout": "联网搜索超时，请稍后再试。",
    "invalid_response": "搜索服务未返回可用结果，请稍后再试。",
    "unavailable": "联网搜索暂时不可用，请稍后再试。",
}
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_TEXT_PER_RESULT = 6000
MAX_TOTAL_TEXT = 18000


class SearchUnavailable(RuntimeError):
    def __init__(self, code="unavailable"):
        self.code = code if code in ERRORS else "unavailable"
        super().__init__(ERRORS[self.code])


def _public_host(host):
    if not isinstance(host, str):
        return False
    host = host.lower().rstrip(".")
    if (not host or host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".lan", ".home"))
            or "%" in host):
        return False
    try:
        address = ipaddress.ip_address(host)
        return address.is_global and not address.is_multicast and not address.is_unspecified
    except ValueError:
        # Reject numeric aliases such as 127.1, octal IPv4, or an integer address.
        if re.fullmatch(r"[0-9.]+|0x[0-9a-f]+", host):
            return False
        return "." in host and not any(c.isspace() for c in host)


def _safe_url(value, *, api=False):
    if (not isinstance(value, str) or not 1 <= len(value) <= 2048 or "\\" in value
            or any(ord(c) < 33 or ord(c) == 127 for c in value)):
        return False
    try:
        url = urlsplit(value)
        return (url.scheme in ({"https"} if api else {"http", "https"})
                and url.username is None and url.password is None and _public_host(url.hostname)
                and (url.port is None or 1 <= url.port <= 65535)
                and (not api or not url.query and not url.fragment))
    except (ValueError, TypeError):
        return False


def _text(value, limit):
    return value.strip()[:limit] if isinstance(value, str) else ""


def _title(value):
    # Titles are untrusted; each generated source entry should contain only its own URL.
    text = re.sub(r"https?://\S+", "", _text(value, 300))
    return " ".join("".join(c for c in text if ord(c) >= 32).split())[:180] or "网页来源"


@dataclass(frozen=True)
class SearchResult:
    title: str
    url: str = field(repr=False)
    text: str = field(repr=False)
    date: str | None = None
    summary: str = field(default='', repr=False)
    authority: int = -1
    score: float = 0
    event_date: str | None = None
    truncated: bool = False
    retrieved_at: str = ''


@dataclass(frozen=True)
class SearchBundle:
    query: str = field(repr=False)
    results: tuple[SearchResult, ...] = field(repr=False)

    retrieved_at: str = field(default_factory=stamp)
    state: str = 'grounded'
    topic: str = ''
    support: tuple = ()
    complex_request: bool = False
    verified_fact: str = ''

    def _numbered(self):
        seen = set()
        results = []
        for result in self.results:
            if not _safe_url(result.url) or result.url in seen:
                continue
            seen.add(result.url)
            results.append(result)
            if len(results) >= 5:
                break
        return enumerate(results, start=1)

    def context(self, *, include_source_ids=True):
        # Internal evidence IDs are independent of presentation.
        return fitted_context(self, self._numbered(), self.complex_request)

    def sources_text(self, used=None):
        entries = [f"[{number}] {_title(result.title)}\n{result.url}" for number, result in self._numbered()
                   if used is None or number in used][:2]
        return "\n\n来源：\n" + "\n".join(entries) if entries else ""


def _secret(value):
    return value.get_secret_value() if hasattr(value, "get_secret_value") else value if isinstance(value, str) else ""


def _validate_scope(scope):
    try:
        key, bot, kind, target = scope.key, scope.bot_id, scope.kind, scope.target_id
    except Exception:
        raise SearchUnavailable("invalid_scope") from None
    if (not isinstance(bot, int) or isinstance(bot, bool) or bot <= 0
            or not isinstance(target, int) or isinstance(target, bool) or target <= 0
            or kind not in {"private", "group"} or key != f"{bot}:{kind}:{target}"):
        raise SearchUnavailable("invalid_scope")


class SearchClient:
    def __init__(self, settings, transport=None):
        self.settings, self.transport = settings, transport
        self._cache = OrderedDict()
        self._bytes = 0
        self._generation = 0

    def invalidate(self, scope=None):
        self._generation += 1
        for key in list(self._cache):
            if scope is None or key[0] == scope.key:
                self._bytes -= self._cache.pop(key)[1]

    @property
    def api_url(self):
        return getattr(self.settings, "websearch_api_url", "https://api.deepseek.com/v1/tools/search")

    def _key(self):
        explicit = _secret(getattr(self.settings, "websearch_api_key", ""))
        if explicit:
            return explicit
        try:
            llm = urlsplit(self.settings.llm_base_url)
            search = urlsplit(self.api_url)
            if (llm.scheme == search.scheme == "https" and llm.hostname == search.hostname == "api.deepseek.com"
                    and llm.username is None and llm.password is None
                    and llm.port in {None, 443} and search.port in {None, 443}):
                return _secret(self.settings.llm_api_key)
        except (ValueError, AttributeError, TypeError):
            pass
        return ""

    @property
    def configured(self):
        return bool(getattr(self.settings, "websearch_enabled", True) and _safe_url(self.api_url, api=True) and self._key())

    async def _verify_provider_host(self):
        if self.transport is not None:
            return
        url = urlsplit(self.api_url)
        try:
            addresses = await asyncio.to_thread(socket.getaddrinfo, url.hostname, url.port or 443,
                                                0, socket.SOCK_STREAM)
        except OSError:
            raise SearchUnavailable("unavailable") from None
        if not addresses or any(not destination_allowed(item[4][0], self.settings) for item in addresses):
            raise SearchUnavailable("not_configured")

    async def search(self, scope, query, *, refresh=False, volatile=None, retry=True):
        _validate_scope(scope)
        if not isinstance(query, str):
            raise SearchUnavailable("invalid_query")
        query = query.strip()
        if not query:
            raise SearchUnavailable("empty_query")
        if len(query) > 128:
            raise SearchUnavailable("query_too_long")
        if not getattr(self.settings, "websearch_enabled", True):
            raise SearchUnavailable("disabled")
        if not self.configured:
            raise SearchUnavailable("not_configured")
        try:
            timeout = float(getattr(self.settings, "websearch_timeout_seconds", 20))
            maximum = max(1, min(5, int(getattr(self.settings, "websearch_max_results", 5))))
            if not math.isfinite(timeout) or timeout <= 0:
                raise ValueError
        except (TypeError, ValueError):
            raise SearchUnavailable("not_configured") from None
        normalized = " ".join(query.split())
        sensitive_to_time = bool(volatile or VOLATILE.search(query))
        date_window = (datetime.now(ZoneInfo(getattr(self.settings, "timezone", "UTC"))).date().isoformat()
                       if sensitive_to_time else "")
        key = (scope.key, self.api_url, maximum, normalized, date_window)
        generation = self._generation
        entry = self._cache.get(key)
        now = time.monotonic()
        if entry:
            if not refresh and entry[0] > now:
                self._cache.move_to_end(key)
                observe("cache_hit")
                return entry[2]
            self._bytes -= self._cache.pop(key)[1]
        try:
            async with asyncio.timeout(timeout):
                await self._verify_provider_host()
                async with httpx.AsyncClient(timeout=timeout, transport=self.transport, follow_redirects=False,
                                             trust_env=False) as client:
                    for attempt in range(2 if retry else 1):
                        async with client.stream("POST", self.api_url, headers={"Authorization": "Bearer " + self._key()},
                                                 json={"query": query, "count": maximum, "need_content": True}) as response:
                            status = response.status_code
                            if status == 200:
                                raw = bytearray()
                                async for chunk in response.aiter_bytes():
                                    raw.extend(chunk)
                                    if len(raw) > MAX_RESPONSE_BYTES:
                                        raise SearchUnavailable("invalid_response")
                                try:
                                    data = json.loads(raw)
                                except (ValueError, TypeError):
                                    raise SearchUnavailable("invalid_response") from None
                                bundle = self._bundle(query, data, maximum)
                                from packages.core.vision_query import _safe_query
                                if generation == self._generation and _safe_query(query):
                                    lifetime = 300 if sensitive_to_time else 1800
                                    size = sum(len((r.url + r.text + r.title + r.summary).encode())
                                               for r in bundle.results) + len(query.encode()) + 512
                                    if key in self._cache:
                                        self._bytes -= self._cache.pop(key)[1]
                                    self._cache[key] = (time.monotonic() + lifetime, size, bundle)
                                    self._bytes += size
                                    while len(self._cache) > 128 or self._bytes > 4 * 1024 * 1024:
                                        self._bytes -= self._cache.popitem(last=False)[1][1]
                                observe("search_ok", time.monotonic() - now)
                                return bundle
                        if status in {408, 429} or status >= 500:
                            if retry and attempt == 0:
                                await asyncio.sleep(0.3)
                                continue
                            raise SearchUnavailable("timeout" if status in {408, 504} else "busy" if status == 429 else "unavailable")
                        code = {400: "denied", 401: "unauthorized", 402: "balance", 403: "denied", 404: "unsupported"}
                        raise SearchUnavailable(code.get(status, "unavailable"))
        except (TimeoutError, httpx.TimeoutException):
            raise SearchUnavailable("timeout") from None
        except httpx.HTTPError:
            raise SearchUnavailable("unavailable") from None

    @staticmethod
    def _bundle(query, data, maximum):
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise SearchUnavailable("invalid_response")
        results, seen = [], set()
        fetched = stamp()
        for item in data["results"]:
            if not isinstance(item, dict):
                continue
            url = _text(item.get("url"), 2049)
            if not _safe_url(url) or canonical_url(url) in seen:
                continue
            text = next((_text(item.get(key), 60000)
                         for key in ("content", "summary", "snippet") if _text(item.get(key), 1)), "")
            if not text:
                continue
            seen.add(canonical_url(url))
            date = item.get("date")
            if not isinstance(date, str) or len(date) > 80:
                date = None
            authority = item.get("authority", -1)
            score = item.get("rerank_score", 0)
            results.append(SearchResult(_title(item.get("title")), url, relevant_text(text, query, 5000), date,
                                        _text(item.get("summary") or item.get("snippet"), 1600),
                                        authority if type(authority) is int and -1 <= authority <= 4 else -1,
                                        score if type(score) in (int, float) and 0 <= score <= 3 else 0,
                                        labeled_event_date(text), len(text) > 5000, fetched))
            if len(results) >= maximum:
                break
        if not results:
            raise SearchUnavailable("no_results")
        return SearchBundle(query, tuple(results))
