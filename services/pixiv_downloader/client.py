"""Cookie-isolated Pixiv website access, ugoira archives and novel text retrieval."""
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
from bs4 import BeautifulSoup
from PIL import Image

from packages.core.media import _resolve_public_host
from packages.core.pixiv import PixivError

HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.pixiv.net/"}


def clean_text(value, limit):
    return re.sub(r"[\x00-\x1f\x7f]", " ", str(value))[:limit]


def work_metadata(body, pid, *, allow_review=False):
    if not isinstance(body, dict) or str(body.get("id")) != pid:
        raise PixivError("unavailable")
    rating = body.get("xRestrict")
    if type(rating) is not int or rating not in {0, 1, 2}:
        raise PixivError("unknown_rating")
    if rating == 2:
        raise PixivError("restricted")
    r18 = rating == 1
    tags = body.get("tags", {}).get("tags") if isinstance(body.get("tags"), dict) else None
    if not isinstance(tags, list) or any(not isinstance(tag, dict) or not isinstance(tag.get("tag"), str) for tag in tags):
        raise PixivError("unknown_rating")
    for tag in tags:
        normalized = unicodedata.normalize("NFKC", tag["tag"]).upper()
        normalized = re.sub(r"[\s_\-‐‑‒–—−]", "", normalized)
        if re.search(r"(?<![A-Z0-9])R18G(?![A-Z0-9])", normalized):
            raise PixivError("restricted")
        r18 |= bool(re.search(r"(?<![A-Z0-9])R18(?![A-Z0-9])", normalized))
    if r18 and not allow_review:
        raise PixivError("restricted")
    if type(body.get("restrict")) is not int or body["restrict"] != 0:
        raise PixivError("nonpublic")
    if type(body.get("illustType")) is not int or body["illustType"] not in {0, 1, 2}:
        raise PixivError("unsupported")
    if type(body.get("pageCount")) is not int or not 1 <= body["pageCount"] <= 10000:
        raise PixivError("unavailable")
    kind = "ugoira" if body["illustType"] == 2 else "illust"
    # Animated works stay ordinary-rated: obfuscating frames is not supported.
    if kind == "ugoira" and r18:
        raise PixivError("restricted")
    if kind == "ugoira" and body["pageCount"] != 1:
        raise PixivError("unavailable")
    return {**body, "_requires_review": r18, "_kind": kind}


def ordinary_metadata(body, pid, *, allow_review=False):
    metadata = work_metadata(body, pid, allow_review=allow_review)
    if metadata["_kind"] != "illust":
        raise PixivError("unsupported")
    return metadata


def novel_metadata(body, novel_id):
    if not isinstance(body, dict) or str(body.get("id")) != novel_id:
        raise PixivError("unavailable")
    rating = body.get("xRestrict")
    if type(rating) is not int or rating not in {0, 1, 2}:
        raise PixivError("unknown_rating")
    if rating != 0:
        raise PixivError("restricted")
    tags = body.get("tags", {}).get("tags") if isinstance(body.get("tags"), dict) else None
    if not isinstance(tags, list) or any(not isinstance(tag, dict) or not isinstance(tag.get("tag"), str) for tag in tags):
        raise PixivError("unknown_rating")
    for tag in tags:
        normalized = unicodedata.normalize("NFKC", tag["tag"]).upper()
        normalized = re.sub(r"[\s_\-‐‑‒–—−]", "", normalized)
        if re.search(r"(?<![A-Z0-9])R18", normalized):
            raise PixivError("restricted")
    content = body.get("content")
    if content is not None and not isinstance(content, str):
        raise PixivError("unavailable")
    restrict = body.get("restrict")
    if restrict is not None and restrict != 0:
        raise PixivError("nonpublic")
    metadata = {"title": clean_text(body.get("title") or f"Novel {novel_id}", 200),
                "author": clean_text(body.get("userName") or "未知作者", 100),
                "pid": novel_id, "kind": "novel", "requires_obfuscation": False}
    return metadata, content or ""


def plain_text(html):
    """Convert Pixiv novel HTML to bounded plain text without scripts or styles."""
    soup = BeautifulSoup(html or "", "html.parser")
    for tag in soup(["script", "style", "iframe", "object", "embed", "noscript"]):
        tag.decompose()
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for tag in soup.find_all(["p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "tr"]):
        tag.append("\n")
    text = soup.get_text().replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def source_hash(url):
    return hashlib.sha256(url.encode()).hexdigest()


def validate_image(path, *, allow_animated=False):
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path) as image:
                if image.width * image.height > 40_000_000 or image.width <= 0 or image.height <= 0:
                    raise PixivError("invalid_image")
                if getattr(image, "is_animated", False) and not allow_animated:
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
        body = work_metadata(await self._json("/ajax/illust/" + pid), pid,
                             allow_review=self.settings.pixiv_r18_review_enabled)
        if body["_kind"] == "ugoira":
            if selected_page not in {0, 1}:
                raise PixivError("page")
            meta = await self._json(f"/ajax/illust/{pid}/ugoira_meta")
            if not isinstance(meta, dict):
                raise PixivError("unavailable")
            url = meta.get("originalSrc") or meta.get("src")
            self._image_url(url)
            frames = meta.get("frames")
            if not isinstance(frames, list) or not 1 <= len(frames) <= self.settings.pixiv_ugoira_max_frames:
                raise PixivError("many_frames" if isinstance(frames, list) else "invalid_image")
            if any(not isinstance(frame, dict) or not isinstance(frame.get("file"), str)
                   or type(frame.get("delay")) is not int or not 0 <= frame["delay"] <= 60000 for frame in frames):
                raise PixivError("invalid_image")
            metadata = {"title": clean_text(body.get("illustTitle") or body.get("title") or pid, 200),
                        "author": clean_text(body.get("userName") or "未知作者", 100), "pid": pid,
                        "kind": "ugoira", "page_count": 1, "pages": [1], "frame_count": len(frames),
                        "requires_obfuscation": False}
            return metadata, [{"page": 1, "url": url, "source_hash": source_hash(url),
                               "frames": [{"file": frame["file"], "delay": frame["delay"]} for frame in frames]}]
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
        metadata = {"title": clean_text(body.get("illustTitle") or body.get("title") or pid, 200),
                    "author": clean_text(body.get("userName") or "未知作者", 100), "pid": pid,
                    "kind": "illust",
                    "page_count": count, "pages": selected,
                    "requires_review": body["_requires_review"]}
        return metadata, originals

    async def novel(self, novel_id):
        await self.ensure_login()
        body = await self._json("/ajax/novel/" + novel_id)
        metadata, content = novel_metadata(body, novel_id)
        raw = content or (body.get("text") if isinstance(body.get("text"), str) else "")
        if not raw.strip():
            for endpoint in (f"/ajax/novel/{novel_id}/text", f"/ajax/novel/{novel_id}/content"):
                try:
                    extra = await self._json(endpoint)
                except PixivError as exc:
                    if exc.code == "auth":
                        raise
                    continue
                if isinstance(extra, dict):
                    raw = extra.get("text") or extra.get("content") or ""
                elif isinstance(extra, str):
                    raw = extra
                if raw.strip():
                    break
        text = plain_text(raw)
        if not text:
            raise PixivError("unavailable")
        if len(text) > self.settings.pixiv_novel_max_chars:
            raise PixivError("novel_too_long")
        metadata.update(chars=len(text), requires_obfuscation=False)
        return metadata, text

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

    async def download(self, entry, destination, heartbeat, *, limit=None):
        current = entry["url"]
        limit = limit or self.settings.pixiv_max_image_bytes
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
                                if size > limit:
                                    raise PixivError("too_large")
                                output.write(block)
                                digest.update(block)
                        if not size:
                            raise PixivError("invalid_image")
                        return size, digest.hexdigest()
            raise PixivError("unavailable")
        except httpx.HTTPError:
            raise PixivError("network") from None
