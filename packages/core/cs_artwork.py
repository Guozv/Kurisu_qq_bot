"""Optional, bounded HLTV raster artwork for a stored CS scorecard."""
from __future__ import annotations

import asyncio
import base64
import binascii
import io
import re
from collections.abc import Iterable
from itertools import islice
from urllib.parse import parse_qsl, urlsplit

import httpx
from PIL import Image


_LOGO_ORIGIN = "img-cdn.hltv.org"
_FLAGS_ORIGIN = "www.hltv.org"
_LOGO_PATH = re.compile(r"/teamlogo/[A-Za-z0-9_-]{1,120}\.(?:png|jpe?g|webp|gif)\Z", re.ASCII)
_COUNTRY = re.compile(r"[A-Z]{2}\Z", re.ASCII)
_QUERY = {
    "ixlib": re.compile(r"[A-Za-z0-9_.-]{1,40}\Z", re.ASCII),
    "s": re.compile(r"[A-Fa-f0-9]{32,64}\Z", re.ASCII),
    "w": re.compile(r"[1-9][0-9]{0,3}\Z", re.ASCII),
    "h": re.compile(r"[1-9][0-9]{0,3}\Z", re.ASCII),
    "q": re.compile(r"(?:[1-9][0-9]?|100)\Z", re.ASCII),
    "dpr": re.compile(r"[1-4](?:\.[0-9]{1,2})?\Z", re.ASCII),
    "auto": re.compile(r"(?:compress|format|compress,format)\Z", re.ASCII),
    "fm": re.compile(r"(?:png|jpe?g|gif|webp)\Z", re.ASCII),
    "fit": re.compile(r"(?:clip|crop|fill|max|min|scale)\Z", re.ASCII),
}
_FORMATS = {"image/png": "PNG", "image/jpeg": "JPEG", "image/gif": "GIF", "image/webp": "WEBP"}
_MAX_DOWNLOAD = 192 * 1024
_MAX_STORED = 96 * 1024
_MAX_PIXELS = 512 * 512
_MAX_COUNTRIES = 20
_PARALLEL = 3
_DEADLINE = 5


def official_team_logo_url(value: object) -> str | None:
    """Permit only an HLTV team logo with known image-transformation parameters."""
    if (not isinstance(value, str) or not 1 <= len(value) <= 640 or not value.isascii()
            or any(ord(char) < 33 or ord(char) == 127 or char == "\\" for char in value)):
        return None
    try:
        parts = urlsplit(value)
        if (parts.scheme != "https" or parts.netloc != _LOGO_ORIGIN or "#" in value
                or not _LOGO_PATH.fullmatch(parts.path)):
            return None
        query = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True, max_num_fields=len(_QUERY))
    except ValueError:
        return None
    if len({key for key, _ in query}) != len(query):
        return None
    if any(key not in _QUERY or not _QUERY[key].fullmatch(option) for key, option in query):
        return None
    # The CDN signature depends on the original URL; do not rewrite the query.
    return value


def _country_code(value: object) -> str | None:
    if not isinstance(value, str) or len(value) != 2 or not value.isascii():
        return None
    code = value.upper()
    return code if _COUNTRY.fullmatch(code) else None


def _image_kind(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if data.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "GIF"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "WEBP"
    return None


def _rgba(data: bytes, size: tuple[int, int], kind: str) -> Image.Image | None:
    try:
        with Image.open(io.BytesIO(data), formats=[kind]) as source:
            width, height = source.size
            if not 0 < width * height <= _MAX_PIXELS or max(width, height) > 1024:
                return None
            # A logo or flag is a still image. Do not decode animation frames.
            image = source.convert("RGBA")
        image.thumbnail(size, Image.Resampling.LANCZOS)
        clean = Image.new("RGBA", image.size)
        clean.paste(image)
        return clean
    except (OSError, ValueError, OverflowError, Image.DecompressionBombError):
        return None


def decode_cs_art(data: object, max_size: tuple[int, int] | int) -> Image.Image | None:
    """Read only a bounded, normalized PNG payload from a stored CS report."""
    if type(max_size) is int:
        max_size = (max_size, max_size)
    if (not isinstance(max_size, tuple) or len(max_size) != 2
            or any(type(size) is not int or not 1 <= size <= 512 for size in max_size)
            or not isinstance(data, str) or not 1 <= len(data) <= ((_MAX_STORED + 2) // 3) * 4):
        return None
    try:
        raw = base64.b64decode(data, validate=True)
    except (ValueError, binascii.Error):
        return None
    if len(raw) > _MAX_STORED or _image_kind(raw) != "PNG":
        return None
    return _rgba(raw, max_size, "PNG")


def _encode(raw: bytes, size: tuple[int, int], kind: str) -> str | None:
    image = _rgba(raw, size, kind)
    if image is None:
        return None
    buffer = io.BytesIO()
    image.save(buffer, "PNG", compress_level=6)
    body = buffer.getvalue()
    return base64.b64encode(body).decode("ascii") if len(body) <= _MAX_STORED else None


def _take(values: object, limit: int):
    return tuple(islice(values, limit)) if isinstance(values, Iterable) and not isinstance(values, (str, bytes)) else ()


async def fetch_cs_artwork(team_urls, countries, *, transport=None) -> dict:
    """Best-effort official logos/flags; returns partial results without retrying failures."""
    logos = [official_team_logo_url(value) for value in _take(team_urls, 2)]
    logos.extend([None] * (2 - len(logos)))
    codes = tuple(dict.fromkeys(
        code for value in _take(countries, _MAX_COUNTRIES * 2) if (code := _country_code(value))
    ))[:_MAX_COUNTRIES]
    assets = {url: (112, 112) for url in logos if url is not None}
    flags = {code: f"https://{_FLAGS_ORIGIN}/img/static/flags/30x20/{code}.gif" for code in codes}
    assets.update({url: (30, 20) for url in flags.values()})
    if not assets:
        return {"logos": [None, None], "flags": {}}

    semaphore = asyncio.Semaphore(_PARALLEL)
    results: dict[str, str] = {}
    blocked_hosts: set[str] = set()

    async def read(client: httpx.AsyncClient, url: str, size: tuple[int, int]):
        host = urlsplit(url).netloc
        async with semaphore:
            if host in blocked_hosts:
                return
            # Construct the request directly so other responses cannot supply cookies.
            request = httpx.Request("GET", url, headers={
                "Accept": "image/png,image/jpeg,image/gif,image/webp", "Accept-Encoding": "identity",
            })
            try:
                response = await client.send(request, stream=True, follow_redirects=False)
                try:
                    if response.status_code in (401, 403, 429):
                        blocked_hosts.add(host)
                    mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
                    kind = _FORMATS.get(mime)
                    encoding = response.headers.get("content-encoding", "identity").strip().lower()
                    if response.status_code != 200 or kind is None or encoding not in {"", "identity"}:
                        return
                    length = response.headers.get("content-length")
                    if length is not None and (not re.fullmatch(r"[0-9]{1,8}", length) or int(length) > _MAX_DOWNLOAD):
                        return
                    raw = bytearray()
                    async for chunk in response.aiter_bytes(16 * 1024):
                        if len(raw) + len(chunk) > _MAX_DOWNLOAD:
                            return
                        raw.extend(chunk)
                finally:
                    await response.aclose()
                payload = bytes(raw)
                if _image_kind(payload) == kind and (encoded := await asyncio.to_thread(_encode, payload, size, kind)):
                    results[url] = encoded
            except (httpx.HTTPError, OSError, ValueError):
                return

    async with httpx.AsyncClient(transport=transport, trust_env=False, follow_redirects=False,
                                 timeout=httpx.Timeout(3, connect=2), limits=httpx.Limits(max_connections=_PARALLEL)) as client:
        try:
            async with asyncio.timeout(_DEADLINE):
                await asyncio.gather(*(read(client, url, size) for url, size in assets.items()))
        except TimeoutError:
            pass
    return {"logos": [results.get(url) for url in logos],
            "flags": {code: results[url] for code, url in flags.items() if url in results}}
