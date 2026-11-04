"""Cookie-isolated Pixiv website access and bounded original-image downloads."""
from __future__ import annotations

import hashlib
import http.cookiejar
import json
import re
import time
import unicodedata
import warnings
from urllib.parse import urljoin, urlsplit

import httpx
from PIL import Image

from packages.core.media import _resolve_public_host
from packages.core.pixiv import PixivError

HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.pixiv.net/"}


def ordinary_metadata(body, pid, *, allow_review=False):
    if not isinstance(body, dict) or str(body.get("id")) != pid:
        raise PixivError("unavailable")
    rating = body.get("xRestrict")
    if type(rating) is not int or rating not in {0, 1, 2}:
        raise PixivError("unknown_rating")
    if rating == 2:
        raise PixivError("restricted")
    needs_review = rating == 1
    tags = body.get("tags", {}).get("tags") if isinstance(body.get("tags"), dict) else None
    if not isinstance(tags, list) or any(not isinstance(tag, dict) or not isinstance(tag.get("tag"), str) for tag in tags):
        raise PixivError("unknown_rating")
    for tag in tags:
        normalized = unicodedata.normalize("NFKC", tag["tag"]).upper()
        normalized = re.sub(r"[\s_\-‐‑‒–—−]", "", normalized)
        if re.search(r"(?<![A-Z0-9])R18G(?![A-Z0-9])", normalized):
            raise PixivError("restricted")
        needs_review |= bool(re.search(r"(?<![A-Z0-9])R18(?![A-Z0-9])", normalized))
    if needs_review and not allow_review:
        raise PixivError("restricted")
    if type(body.get("restrict")) is not int or body["restrict"] != 0:
        raise PixivError("nonpublic")
    if type(body.get("illustType")) is not int or body["illustType"] not in {0, 1}:
        raise PixivError("unsupported")
    if type(body.get("pageCount")) is not int or not 1 <= body["pageCount"] <= 10000:
        raise PixivError("unavailable")
    return {**body, "_requires_review": needs_review}


def source_hash(url):
    return hashlib.sha256(url.encode()).hexdigest()


def validate_image(path):
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path) as image:
                if image.width * image.height > 40_000_000 or image.width <= 0 or image.height <= 0:
                    raise PixivError("invalid_image")
                if getattr(image, "is_animated", False):
                    raise PixivError("unsupported")
                formats = {"JPEG": ("jpg", "image/jpeg"), "PNG": ("png", "image/png"),
                           "WEBP": ("webp", "image/webp"), "GIF": ("gif", "image/gif")}
                if image.format not in formats:
                    raise PixivError("invalid_image")
                result = formats[image.format]
                image.verify()
                return result
    except PixivError:
        raise
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombWarning, Image.DecompressionBombError):
        raise PixivError("invalid_image") from None


class PixivAPI:
    def __init__(self, settings, transport=None):
        self.settings, self.transport = settings, transport
        self.login_until = 0
        self.cookie_stamp = None

    def cookies(self):
        path = self.settings.pixiv_cookie_file
        try:
            info = path.stat()
            if (any(parent.is_symlink() for parent in (path, *path.parents)) or not path.is_file()
                    or info.st_size > 256 * 1024 or info.st_mode & 0o077):
                raise PixivError("auth")
            jar = http.cookiejar.MozillaCookieJar(str(path))
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                jar.load(ignore_discard=True, ignore_expires=True)
            allowed = http.cookiejar.CookieJar()
            for cookie in jar:
                if cookie.expires == 0:
                    cookie.expires, cookie.discard = None, True
                if cookie.domain in {".pixiv.net", "pixiv.net", "www.pixiv.net"} and not cookie.is_expired():
                    allowed.set_cookie(cookie)
            if not any(cookie.name == "PHPSESSID" and cookie.value for cookie in allowed):
                raise PixivError("auth")
            return allowed, (info.st_mtime_ns, info.st_size, info.st_ino)
        except (OSError, ValueError, http.cookiejar.LoadError):
            raise PixivError("auth") from None

    async def _json(self, endpoint, *, auth_check=False):
        cookies, _ = self.cookies()
        if not await _resolve_public_host("www.pixiv.net", 443, self.settings):
            raise PixivError("network")
        try:
            async with httpx.AsyncClient(cookies=cookies, headers=HEADERS, timeout=10, follow_redirects=False,
                                         trust_env=False, transport=self.transport) as client:
                async with client.stream("GET", "https://www.pixiv.net" + endpoint) as response:
                    if response.status_code in {429, 500, 502, 503, 504}:
                        raise PixivError("network")
                    if response.status_code == 401 or auth_check and response.status_code in {400, 403}:
                        self.login_until = 0
                        raise PixivError("auth")
                    if response.status_code != 200:
                        raise PixivError("unavailable")
                    data = bytearray()
                    async for block in response.aiter_bytes(65536):
                        data.extend(block)
                        if len(data) > 4 * 1024 * 1024:
                            raise PixivError("unavailable")
            payload = json.loads(data)
            if not isinstance(payload, dict) or payload.get("error") is not False:
                if auth_check:
                    self.login_until = 0
                raise PixivError("auth" if auth_check else "unavailable")
            return payload.get("body")
        except httpx.HTTPError:
            raise PixivError("network") from None
        except (ValueError, TypeError) as exc:
            if isinstance(exc, PixivError):
                raise
            raise PixivError("unavailable") from None

    async def ensure_login(self):
        _, stamp = self.cookies()
        if stamp == self.cookie_stamp and time.time() < self.login_until:
            return
        body = await self._json("/ajax/user/extra", auth_check=True)
        if not isinstance(body, dict) or "following" not in body:
            raise PixivError("auth")
        self.cookie_stamp, self.login_until = stamp, time.time() + 30

    async def work(self, pid, selected_page):
        await self.ensure_login()
        body = ordinary_metadata(await self._json("/ajax/illust/" + pid), pid,
                                 allow_review=self.settings.pixiv_r18_review_enabled)
        count = body["pageCount"]
        if selected_page > count:
            raise PixivError("page")
        if not selected_page and count > self.settings.pixiv_max_pages:
            raise PixivError("many_pages")
        selected = [selected_page] if selected_page else list(range(1, count + 1))
        if count == 1:
            pages = [{"urls": body.get("urls")}]
        else:
            pages = await self._json(f"/ajax/illust/{pid}/pages")
        if not isinstance(pages, list) or len(pages) != count:
            raise PixivError("unavailable")
        originals = []
        for number in selected:
            entry = pages[number - 1]
            url = entry.get("urls", {}).get("original") if isinstance(entry, dict) and isinstance(entry.get("urls"), dict) else None
            self._image_url(url)
            originals.append({"page": number, "url": url, "source_hash": source_hash(url)})
        def clean(text, limit):
            return re.sub(r"[\x00-\x1f\x7f]", " ", str(text))[:limit]
        metadata = {"title": clean(body.get("illustTitle") or body.get("title") or pid, 200),
                    "author": clean(body.get("userName") or "未知作者", 100), "pid": pid,
                    "page_count": count, "rating": int(body["_requires_review"]), "pages": selected,
                    "requires_review": body["_requires_review"]}
        return metadata, originals

    def _image_url(self, url):
        try:
            parsed = urlsplit(url) if isinstance(url, str) else None
            if (not parsed or parsed.scheme != "https" or not parsed.hostname
                    or not (parsed.hostname == "pximg.net" or parsed.hostname.endswith(".pximg.net"))
                    or parsed.username or parsed.password or parsed.port not in {None, 443}
                    or parsed.fragment or len(url) > 8192):
                raise PixivError("unavailable")
            return parsed.hostname
        except ValueError as exc:
            if isinstance(exc, PixivError):
                raise
            raise PixivError("unavailable") from None

    async def download(self, entry, destination, heartbeat):
        current = entry["url"]
        try:
            async with httpx.AsyncClient(headers=HEADERS, timeout=10, follow_redirects=False,
                                         trust_env=False, transport=self.transport) as client:
                for _ in range(4):
                    host = self._image_url(current)
                    if not await _resolve_public_host(host, 443, self.settings):
                        raise PixivError("network")
                    async with client.stream("GET", current) as response:
                        if response.status_code in {301, 302, 303, 307, 308}:
                            current = urljoin(current, response.headers.get("location", ""))
                            continue
                        if response.status_code in {429, 500, 502, 503, 504}:
                            raise PixivError("network")
                        if response.status_code != 200:
                            raise PixivError("unavailable")
                        size, last_heartbeat = 0, 0
                        digest = hashlib.sha256()
                        with destination.open("xb") as output:
                            async for block in response.aiter_bytes(65536):
                                if time.monotonic() - last_heartbeat > 2:
                                    heartbeat()
                                    last_heartbeat = time.monotonic()
                                size += len(block)
                                if size > self.settings.pixiv_max_image_bytes:
                                    raise PixivError("too_large")
                                output.write(block)
                                digest.update(block)
                        if not size:
                            raise PixivError("invalid_image")
                        return size, digest.hexdigest()
            raise PixivError("unavailable")
        except httpx.HTTPError:
            raise PixivError("network") from None
