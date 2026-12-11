"""Cached public Steam metadata and Steam-only ITAD history."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import date, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import httpx
from bs4 import BeautifulSoup

from .intros import _appid, _clean, _labels
from .pricing import price_cents


class SteamDataError(RuntimeError):
    def __init__(self, code, *, http_status=None, endpoint=None):
        self.code = code
        self.http_status, self.endpoint = http_status, endpoint
        messages = {
            "timeout": "Steam 查询等待超时，请稍后重试。",
            "busy": "Steam 数据源正在限流，请稍后重试。",
            "auth": "历史价格接口授权失败，请检查 ITAD 配置。",
            "source": "Steam 数据源暂时不可用，请稍后重试。",
            "format": "Steam 数据源返回了无法确认的资料，请稍后重试。",
        }
        super().__init__(messages.get(code, messages["source"]))


class SteamRateLimitWait(httpx.HTTPError):
    def __init__(self, endpoint):
        super().__init__("ITAD rate-limit cooldown is active")
        self.http_status, self.endpoint = 429, endpoint


def retry_after_seconds(response, *, default=1, now=None):
    value = response.headers.get("Retry-After")
    if value is None:
        return default
    try:
        delay = float(value)
    except ValueError:
        try:
            stamp = parsedate_to_datetime(value)
            if stamp.tzinfo is None:
                return default
            delay = stamp.timestamp() - (time.time() if now is None else now)
        except (ValueError, TypeError, OverflowError):
            return default
    return max(0, delay) if math.isfinite(delay) else default


class QueryCache:
    def __init__(self, db, clock=time.time):
        self.db, self.clock = db, clock

    @staticmethod
    def key(kind, value):
        digest = hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        return kind + ":" + digest

    def peek(self, key):
        return self.db.get_state("steam_query_cache", key)

    def fresh(self, key, max_age=None):
        entry = self.peek(key)
        if not isinstance(entry, dict) or entry.get("expires_at", 0) <= self.clock():
            return None
        if max_age is not None and self.clock() - entry.get("stored_at", 0) >= max_age:
            return None
        return entry

    def store(self, key, value, ttl):
        self.db.set_state("steam_query_cache", key,
                          {"data": value, "expires_at": self.clock() + ttl, "stored_at": self.clock()})

    def claim(self, key, owner, seconds):
        with self.db.transaction() as conn:
            row = conn.execute("SELECT value FROM state WHERE namespace='steam_query_lease' AND key=?", (key,)).fetchone()
            lease = json.loads(row[0]) if row else {}
            if lease.get("until", 0) > self.clock():
                return False
            value = json.dumps({"owner": owner, "until": self.clock() + seconds})
            conn.execute("INSERT INTO state VALUES('steam_query_lease',?,?) "
                         "ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value", (key, value))
            return True

    def release(self, key, owner):
        with self.db.transaction() as conn:
            row = conn.execute("SELECT value FROM state WHERE namespace='steam_query_lease' AND key=?", (key,)).fetchone()
            if row and json.loads(row[0]).get("owner") == owner:
                conn.execute("DELETE FROM state WHERE namespace='steam_query_lease' AND key=?", (key,))

    def publish(self, key, owner, value, ttl):
        with self.db.transaction() as conn:
            row = conn.execute("SELECT value FROM state WHERE namespace='steam_query_lease' AND key=?", (key,)).fetchone()
            if not row or json.loads(row[0]).get("owner") != owner:
                return False
            entry = json.dumps({"data": value, "expires_at": self.clock() + ttl, "stored_at": self.clock()}, ensure_ascii=False)
            conn.execute("INSERT INTO state VALUES('steam_query_cache',?,?) "
                         "ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value", (key, entry))
            return True

    async def load(self, key, ttl, fetch, *, expires_at=None):
        owner = secrets.token_hex(16)
        while True:
            cached = self.fresh(key, ttl)
            if cached is not None:
                return cached["data"]
            if self.claim(key, owner, 45):
                try:
                    value = await fetch()
                    lifetime = min(ttl, 300) if value is None else ttl
                    if expires_at is not None:
                        lifetime = min(lifetime, max(0, expires_at(value) - self.clock()))
                    if not self.publish(key, owner, value, lifetime):
                        current = self.fresh(key)
                        return current["data"] if current is not None else value
                    return value
                finally:
                    self.release(key, owner)
            await asyncio.sleep(0.1)


def release_date(value):
    if not isinstance(value, str):
        return None
    value = _clean(value, 100)
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        pass
    match = re.fullmatch(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", value)
    if match:
        try:
            return date(*(int(part) for part in match.groups())).isoformat()
        except ValueError:
            return None
    for pattern in ("%b %d, %Y", "%d %b, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(value, pattern).date().isoformat()
        except ValueError:
            continue
    return None


def review_summary(value):
    text = _clean(value, 2000).replace("，", ",")
    percentage = re.search(r"(\d{1,3}(?:\.\d+)?)\s*%", text)
    count = re.search(r"([\d,]+)\s*(?:篇|条|user reviews)", text, re.I)
    if not percentage or not count:
        return None
    score, total = float(percentage[1]), int(count[1].replace(",", ""))
    if not 0 <= score <= 100 or total <= 0:
        return None
    return {"positive": total * score / 100, "total": total, "source": "Steam商店摘要"}


class SteamCatalog:
    def __init__(self, settings, db, client=None, *, clock=time.time):
        self.settings, self.db, self.client, self.clock = settings, db, client, clock
        self.cache = QueryCache(db, clock)

    def itad_retry_until(self):
        return self.db.get_state("steam_provider", "itad_retry_until", 0)

    @asynccontextmanager
    async def http_slot(self, *, url=None, lease_seconds=12):
        owner = secrets.token_hex(16)
        slot = None
        endpoint = urlsplit(url).path if url and urlsplit(url).hostname == "api.isthereanydeal.com" else None
        while slot is None:
            if endpoint and self.itad_retry_until() > self.clock():
                raise SteamRateLimitWait(endpoint)
            for number in range(3):
                key = f"http:{number}"
                if self.cache.claim(key, owner, lease_seconds):
                    slot = key
                    break
            if slot is None:
                await asyncio.sleep(0.05)
        try:
            yield
        finally:
            self.cache.release(slot, owner)

    def record_rate_limit(self, response):
        if response.status_code != 429 or response.request.url.host != "api.isthereanydeal.com":
            return
        now = self.clock()
        delay = retry_after_seconds(response, default=300, now=now)
        until = now + max(1, delay)
        with self.db.transaction() as conn:
            row = conn.execute("SELECT value FROM state WHERE namespace='steam_provider' AND key='itad_retry_until'").fetchone()
            previous = json.loads(row[0]) if row else 0
            conn.execute("INSERT INTO state VALUES('steam_provider','itad_retry_until',?) "
                         "ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value", (json.dumps(max(until, previous)),))
        if previous <= now:
            logging.getLogger("steam").warning("ITAD cooldown set http_status=429 retry_after_seconds=%.1f", max(1, delay))

    async def _send(self, client, url, *, method="GET", params=None, body=None, authenticated=False):
        headers = {"Accept": "application/json", "User-Agent": "Kurisu-qq-bot/0.1"}
        request = client.build_request(method, url, params=params, json=body, headers=headers, timeout=8)
        for name in ("authorization", "cookie", "itad-api-key"):
            request.headers.pop(name, None)
        if authenticated:
            request.headers["ITAD-API-Key"] = self.settings.itad_api_key.get_secret_value()
        response = await client.send(request, auth=None, follow_redirects=False, stream=True)
        try:
            response.raise_for_status()
            raw = bytearray()
            async for chunk in response.aiter_bytes():
                raw.extend(chunk)
                if len(raw) > 2 * 1024 * 1024:
                    raise SteamDataError("format")
            return json.loads(raw)
        finally:
            await response.aclose()

    async def request(self, url, **kwargs):
        for attempt in range(3):
            try:
                async with self.http_slot(url=url), asyncio.timeout(10):
                    if self.client is not None:
                        return await self._send(self.client, url, **kwargs)
                    async with httpx.AsyncClient(follow_redirects=False) as client:
                        return await self._send(client, url, **kwargs)
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                endpoint = exc.request.url.path
                self.record_rate_limit(exc.response)
                if status in {401, 403}:
                    raise SteamDataError("auth" if kwargs.get("authenticated") else "source",
                                         http_status=status, endpoint=endpoint) from None
                if status not in {408, 429} and status < 500:
                    raise SteamDataError("source", http_status=status, endpoint=endpoint) from None
                if attempt == 2:
                    raise SteamDataError("busy" if status == 429 else "source",
                                         http_status=status, endpoint=endpoint) from None
                delay = retry_after_seconds(exc.response, now=self.clock())
                if delay > 3:
                    raise SteamDataError("busy" if status == 429 else "source",
                                         http_status=status, endpoint=endpoint) from None
                await asyncio.sleep(max(0.2, min(delay, 3)))
            except SteamRateLimitWait as exc:
                raise SteamDataError("busy", http_status=429, endpoint=exc.endpoint) from None
            except (httpx.TimeoutException, TimeoutError):
                raise SteamDataError("timeout") from None
            except httpx.HTTPError:
                raise SteamDataError("source") from None
            except (ValueError, TypeError):
                raise SteamDataError("format") from None

    async def _details(self, appid):
        data = await self.request("https://store.steampowered.com/api/appdetails",
                                  params={"appids": appid, "cc": "cn", "l": "schinese"})
        entry = data.get(str(appid)) if isinstance(data, dict) else None
        if not isinstance(entry, dict):
            raise SteamDataError("format")
        if entry.get("success") is False:
            return None
        detail = entry.get("data")
        if entry.get("success") is not True or not isinstance(detail, dict) or _appid(detail.get("steam_appid")) != appid:
            raise SteamDataError("format")
        return detail

    def _price(self, appid, detail):
        now = self.clock()
        result = {"appid": appid, "price": None, "regular": None, "discount": 0,
                  "available": False, "free": False, "checked_at": now}
        if not detail or detail.get("release_date", {}).get("coming_soon"):
            return result
        price = detail.get("price_overview")
        if not price and detail.get("is_free") is True:
            return {**result, "price": 0, "regular": 0, "available": True, "free": True}
        if not isinstance(price, dict) or price.get("currency") != "CNY":
            return result
        initial, final, cut = price.get("initial"), price.get("final"), price.get("discount_percent")
        if (any(type(value) is not int for value in (initial, final, cut))
                or not 0 <= final <= initial or not 0 <= cut <= 100):
            return result
        return {**result, "price": final, "regular": initial, "discount": cut, "available": True}

    async def metadata(self, appid):
        key = self.cache.key("metadata", [appid, "CN", "schinese"])

        async def fetch():
            detail = await self._details(appid)
            self.cache.store(self.cache.key("price", [appid, "CN", "CNY"]), self._price(appid, detail),
                             self.settings.steam_price_cache_ttl)
            if detail is None:
                return None
            categories = detail.get("categories") or []
            genres = detail.get("genres") or []
            if not isinstance(categories, list) or not isinstance(genres, list):
                raise SteamDataError("format")
            category_ids = [entry["id"] for entry in categories if isinstance(entry, dict) and type(entry.get("id")) is int]
            genre_ids = [str(entry["id"]) for entry in genres if isinstance(entry, dict) and "id" in entry]
            languages = _clean(detail.get("supported_languages"), 3000)
            return {"appid": appid, "type": detail.get("type"), "title": _clean(detail.get("name"), 200),
                    "short_description": _clean(detail.get("short_description"), 2000),
                    "genres": _labels(genres, 12), "genre_ids": genre_ids,
                    "features": _labels(categories, 20), "category_ids": category_ids,
                    "chinese": "简体中文" in languages, "single": 2 in category_ids,
                    "online": bool({27, 36, 38}.intersection(category_ids)),
                    "release_date": release_date(detail.get("release_date", {}).get("date")),
                    "coming_soon": detail.get("release_date", {}).get("coming_soon") is True,
                    "early_access": "70" in genre_ids}

        metadata = await self.cache.load(key, self.settings.steam_metadata_cache_ttl, fetch)
        return metadata or {"appid": appid, "type": "unavailable", "title": f"Steam AppID {appid}"}

    async def price(self, appid):
        key = self.cache.key("price", [appid, "CN", "CNY"])

        async def fetch():
            return self._price(appid, await self._details(appid))

        return await self.cache.load(key, self.settings.steam_price_cache_ttl, fetch)

    async def mapping(self, appid):
        if not self.settings.itad_api_key.get_secret_value():
            return None

        async def fetch():
            data = await self.request("https://api.isthereanydeal.com/games/lookup/v1",
                                      params={"appid": appid}, authenticated=True)
            if not isinstance(data, dict) or type(data.get("found")) is not bool:
                raise SteamDataError("format")
            if not data["found"]:
                return None
            game = data.get("game")
            if not isinstance(game, dict) or not isinstance(game.get("id"), str) or game.get("type") != "game":
                return None
            return game["id"]

        return await self.cache.load(self.cache.key("mapping", appid), self.settings.steam_metadata_cache_ttl, fetch)

    async def info(self, identifier):
        async def fetch():
            data = await self.request("https://api.isthereanydeal.com/games/info/v2",
                                      params={"id": identifier}, authenticated=True)
            if not isinstance(data, dict) or data.get("id") != identifier:
                raise SteamDataError("format")
            return data

        return await self.cache.load(self.cache.key("itad_info", identifier), self.settings.steam_metadata_cache_ttl, fetch)

    async def history(self, identifier):
        async def fetch():
            data = await self.request("https://api.isthereanydeal.com/games/storelow/v2", method="POST",
                                      params={"country": "CN", "shops": "61"}, body=[identifier], authenticated=True)
            if not isinstance(data, list):
                raise SteamDataError("format")
            lows = []
            for game in data:
                if not isinstance(game, dict) or game.get("id") != identifier:
                    continue
                for low in game.get("lows", []):
                    if not isinstance(low, dict) or low.get("shop", {}).get("id") != 61:
                        continue
                    amount = price_cents(low.get("price"))
                    if amount is not None:
                        stamp = low.get("timestamp")
                        try:
                            parsed = datetime.fromisoformat(stamp) if isinstance(stamp, str) else None
                            stamp = parsed.isoformat() if parsed and parsed.tzinfo is not None else None
                        except ValueError:
                            stamp = None
                        lows.append({"price": amount, "timestamp": stamp})
            return min(lows, key=lambda entry: entry["price"]) if lows else None

        return await self.cache.load(self.cache.key("history", [identifier, 61, "CN", "CNY"]),
                                     self.settings.steam_price_cache_ttl, fetch)

    async def reviews(self, appid):
        async def fetch():
            try:
                data = await self.request(f"https://store.steampowered.com/appreviews/{appid}",
                                          params={"json": 1, "language": "all", "purchase_type": "steam", "num_per_page": 1})
                summary = data.get("query_summary") if isinstance(data, dict) else None
                if not isinstance(summary, dict):
                    raise SteamDataError("format")
                positive, total = summary.get("total_positive"), summary.get("total_reviews")
                if type(positive) is not int or type(total) is not int or not 0 <= positive <= total:
                    raise SteamDataError("format")
                return {"positive": positive, "total": total, "source": "Steam"}
            except SteamDataError:
                identifier = await self.mapping(appid)
                if identifier:
                    info = await self.info(identifier)
                    if _appid(info.get("appid")) == appid:
                        for item in info.get("reviews", []):
                            score, total = item.get("score"), item.get("count")
                            if (item.get("source") == "Steam" and isinstance(score, (int, float))
                                    and type(total) is int and total > 0 and 0 <= score <= 100):
                                return {"positive": total * score / 100, "total": total, "source": "ITAD汇总"}
                raise

        return await self.cache.load(self.cache.key("reviews", appid), self.settings.steam_catalog_cache_ttl, fetch)

    async def store_search(self, title, language="schinese"):
        async def fetch():
            data = await self.request("https://store.steampowered.com/api/storesearch/",
                                      params={"term": title, "cc": "cn", "l": language})
            if not isinstance(data, dict) or not isinstance(data.get("items"), list):
                raise SteamDataError("format")
            return [{"appid": appid, "title": _clean(entry.get("name"), 200)}
                    for entry in data["items"] if isinstance(entry, dict)
                    and entry.get("type") == "app" and (appid := _appid(entry.get("id")))][:5]

        return await self.cache.load(self.cache.key("search", [title.casefold(), language]), 600, fetch)

    async def search(self, title):
        ids = list(dict.fromkeys(entry["appid"] for entry in await self.store_search(title)))
        if ids or not self.settings.itad_api_key.get_secret_value():
            return ids
        data = await self.request("https://api.isthereanydeal.com/games/search/v1",
                                  params={"title": title, "results": 5}, authenticated=True)
        if not isinstance(data, list):
            raise SteamDataError("format")
        ids = []
        for entry in data[:5]:
            if isinstance(entry, dict) and entry.get("type") == "game" and isinstance(entry.get("id"), str):
                info = await self.info(entry["id"])
                appid = _appid(info.get("appid"))
                if appid and appid not in ids:
                    ids.append(appid)
        return ids

    async def candidates(self, mode):
        async def fetch():
            limit = self.settings.steam_query_candidate_limit
            result, seen, start = [], set(), 0
            for _ in range(20):
                params = {"cc": "cn", "l": "schinese", "category1": "998", "count": 50,
                          "start": start, "infinite": "1", "filter": "popularnew" if mode == "new" else "topsellers"}
                if mode != "new":
                    params["specials"] = "1"
                data = await self.request("https://store.steampowered.com/search/results/", params=params)
                if (not isinstance(data, dict) or data.get("success") not in (True, 1)
                        or not isinstance(data.get("results_html"), str)):
                    raise SteamDataError("format")
                rows = BeautifulSoup(data["results_html"], "html.parser").select("a.search_result_row")
                if not rows:
                    if not result and data.get("total_count", 0):
                        raise SteamDataError("format")
                    break
                for row in rows:
                    identifier = row.get("data-ds-appid", "")
                    if re.fullmatch(r"[1-9][0-9]{0,9}", identifier):
                        appid = int(identifier)
                        summary = row.select_one(".search_review_summary")
                        review = review_summary(summary.get("data-tooltip-html", "")) if summary else None
                        if review:
                            review_key = self.cache.key("reviews", appid)
                            cached = self.cache.fresh(review_key)
                            if cached is None or not cached["data"].get("total"):
                                self.cache.store(review_key, review, self.settings.steam_catalog_cache_ttl)
                        if appid not in seen:
                            seen.add(appid)
                            result.append({"appid": appid, "rank": len(result) + 1})
                            if len(result) >= limit:
                                return result
                start += len(rows)
                total = data.get("total_count")
                if isinstance(total, int) and start >= total:
                    break
            return result

        return await self.cache.load(self.cache.key("catalog", [mode, "CN", self.settings.steam_query_candidate_limit]),
                                     self.settings.steam_catalog_cache_ttl, fetch)
