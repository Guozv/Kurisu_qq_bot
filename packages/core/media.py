"""Read only addressed QQ attachments; do not expose CDN tokens or local files."""
from __future__ import annotations

import asyncio
import base64
import binascii
import ipaddress
import re
import socket
import time
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx

from packages.core.model_center.runtime import track
from packages.core.napcat import NapCatClient
from packages.core.network import destination_allowed


class MediaUnavailable(Exception):
    """A fixed, user-facing attachment error without source URLs or response bodies."""


    def __init__(self, *args, reason="unavailable"):
        super().__init__(*args)
        self.reason = reason


class MediaDownloadUnavailable(MediaUnavailable):
    """A QQ CDN link failed, so an authenticated media-ID lookup may help."""


class MediaTooLarge(MediaUnavailable):
    """A declared or observed payload exceeds the local byte limit."""


@dataclass(frozen=True)
class MediaRef:
    kind: str
    file_id: str = field(default="", repr=False)
    url: str = field(default="", repr=False)
    # Presentation metadata must not change attachment identity or image numbering.
    sticker_hint: bool = field(default=False, compare=False, repr=False)
    ephemeral: bool = field(default=False, compare=False, repr=False)


@dataclass(frozen=True)
class PreparedMedia:
    images: tuple[dict, ...] = field(default=(), repr=False)
    transcript: str = field(default="", repr=False)
    notes: tuple[str, ...] = ()
    text_quote_only: bool = False
    image_ms: int = field(default=0, compare=False, repr=False, kw_only=True)
    sticker_positions: tuple[int, ...] = field(default=(), repr=False)


_MARKET_ID = re.compile(r"[a-fA-F0-9]{32}\Z")
_STICKER_SUMMARY = re.compile(r"[\[【（(](?:动画表情|原创表情|商城表情|自定义表情|表情包|表情)[\]】）)]")


def qq_sticker_info(kind, data):
    """Return a transport hint and optional public market URL, never QQ's caption or key."""
    emoji = data.get("emoji_id") or data.get("emojiId")
    if isinstance(emoji, str) and _MARKET_ID.fullmatch(emoji):
        emoji = emoji.lower()
        return True, f"https://gxh.vip.qq.com/club/item/parcel/item/{emoji[:2]}/{emoji}/raw200.gif"
    summary = data.get("summary")
    return (
        kind == "mface" or str(data.get("sub_type", data.get("subType"))) == "1"
        or bool(isinstance(summary, str) and len(summary) <= 120 and _STICKER_SUMMARY.search(summary))
    ), ""


def extract_media(message, *, include_market=False) -> tuple[MediaRef, ...]:
    """Extract references only. Permission checks must precede prepare()."""
    result = []
    for segment in message:
        kind = segment.get("type") if isinstance(segment, dict) else getattr(segment, "type", None)
        data = segment.get("data", {}) if isinstance(segment, dict) else getattr(segment, "data", {})
        if kind == "video":
            result.append(MediaRef("video"))
            continue
        if not isinstance(data, dict):
            continue
        market = kind == "mface" and include_market and data.get("type") != "flash"
        if kind not in {"image", "record"} and not market:
            continue
        file_id = data.get("file") or (data.get("file_id") if market or (include_market and kind == "image") else "")
        url = data.get("url", "")
        file_id = file_id if isinstance(file_id, str) else ""
        url = url if isinstance(url, str) else ""
        if not url and file_id.startswith(("https://", "http://")):
            url, file_id = file_id, ""
        if kind == "record":
            result.append(MediaRef("audio", file_id, url))
            continue
        hint, fallback = qq_sticker_info(kind, data)
        if include_market and not url and fallback:
            url = fallback
        if market and not (url or file_id):
            continue
        result.append(MediaRef("image", file_id, url, sticker_hint=hint, ephemeral=data.get("type") == "flash"))
    return tuple(result)


async def _resolve_public_host(host: str, port: int, settings=None) -> bool:
    try:
        addresses = await asyncio.to_thread(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
        return bool(addresses) and all(destination_allowed(item[4][0], settings) for item in addresses)
    except (OSError, ValueError, TypeError):
        return False


def _url_host(value):
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").lower().rstrip(".")
        valid_host = any(host == suffix or host.endswith("." + suffix)
                         for suffix in ("qpic.cn", "qq.com", "qq.com.cn", "gtimg.cn", "qlogo.cn"))
        if (not isinstance(value, str) or len(value) > 8192 or parsed.scheme not in {"http", "https"}
                or not valid_host or parsed.username or parsed.password or parsed.fragment
                or parsed.port not in {None, 80, 443} or any(ord(c) < 33 or ord(c) == 127 for c in value)):
            raise ValueError
        return host, parsed.port or (443 if parsed.scheme == "https" else 80)
    except (ValueError, TypeError, AttributeError):
        raise MediaUnavailable("附件地址无法安全读取，请重新发送原图或语音。") from None


def _file_identifier(value):
    if (not isinstance(value, str) or not value or len(value) > 4096
            or value.startswith(("/", "\\", ".", "~")) or "\\" in value
            or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", value)
            or "../" in value or any(ord(c) < 33 or ord(c) == 127 for c in value)):
        raise MediaUnavailable("附件标识无法读取，请重新发送原图或语音。")
    return value


def _decode_base64(value, limit):
    if not isinstance(value, str):
        raise MediaUnavailable("附件数据无效，请重新发送。")
    if value.startswith("base64://"):
        value = value[9:]
    elif value.startswith("data:"):
        header, separator, value = value.partition(",")
        if not separator or not header.endswith(";base64"):
            raise MediaUnavailable("附件数据无效，请重新发送。")
    if len(value) > ((limit + 2) // 3) * 4:
        raise MediaTooLarge("附件过大，请压缩或分段后再发送。")
    try:
        decoded = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        raise MediaUnavailable("附件数据无效，请重新发送。") from None
    if len(decoded) > limit:
        raise MediaTooLarge("附件为空或过大，请重新发送。")
    if not decoded:
        raise MediaUnavailable("附件为空或过大，请重新发送。")
    return decoded


def _image_type(data):
    if len(data) >= 24 and data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR":
        width, height = int.from_bytes(data[16:20]), int.from_bytes(data[20:24])
        if width * height > 40_000_000:
            raise MediaTooLarge("图片尺寸过大或无效，请缩小后再发送。")
        if not width or not height:
            raise MediaUnavailable("图片尺寸过大或无效，请缩小后再发送。")
        return "image/png"
    if len(data) >= 4 and data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 10 and data[:6] in {b"GIF87a", b"GIF89a"}:
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    raise MediaUnavailable("暂时只支持 PNG、JPEG、GIF 和 WebP 图片，请重新发送原图。")


def _audio_type(data):
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav", "wav"
    if data.startswith(b"ID3") or (len(data) >= 2 and data[0] == 255 and data[1] & 224 == 224):
        return "audio/mpeg", "mp3"
    if data.startswith(b"OggS"):
        return "audio/ogg", "ogg"
    if data.startswith(b"fLaC"):
        return "audio/flac", "flac"
    if data.startswith((b"#!SILK_V3", b"\x02#!SILK_V3")):
        return "audio/silk", "silk"
    if data.startswith(b"#!AMR"):
        return "audio/amr", "amr"
    raise MediaUnavailable("语音格式无法识别，请重新录制并发送。")


class MediaService:
    def __init__(self, settings, napcat=None, speech=None, transport=None):
        self.settings = settings
        self.napcat = napcat or NapCatClient(settings)
        self.speech = speech
        self.transport = transport

    @property
    def timeout(self):
        return getattr(self.settings, "media_timeout_seconds", 15)

    async def _validate_url(self, url):
        host, port = _url_host(url)
        if getattr(self.settings, "network_fake_ip_ranges", ""):
            allowed = await _resolve_public_host(host, port, self.settings)
        else:
            allowed = await _resolve_public_host(host, port)
        if not allowed:
            raise MediaUnavailable("附件地址无法安全读取，请重新发送原图或语音。")

    @staticmethod
    async def _download_body(response, limit):
        if not response.is_success:
            raise MediaDownloadUnavailable("附件暂时无法下载，请重新发送原图或语音。")
        if response.headers.get("content-encoding", "identity").lower() not in {"", "identity"}:
            raise MediaUnavailable("附件响应格式无法读取，请重新发送。")
        declared = response.headers.get("content-length")
        if declared is not None:
            try:
                if int(declared) > limit:
                    raise MediaTooLarge("附件过大，请压缩或分段后再发送。")
                if int(declared) < 0:
                    raise MediaUnavailable("附件过大，请压缩或分段后再发送。")
            except ValueError:
                raise MediaUnavailable("附件响应无效，请重新发送。") from None
        body = bytearray()
        async for chunk in response.aiter_bytes(64 * 1024):
            if len(body) + len(chunk) > limit:
                raise MediaTooLarge("附件过大，请压缩或分段后再发送。")
            body.extend(chunk)
        if not body:
            raise MediaUnavailable("附件为空，请重新发送。")
        return bytes(body), response.headers.get("content-type", "").split(";", 1)[0].lower().strip()

    async def private_file(self, url, limit):
        """Only for URLs obtained from the owner-only get_private_file_url action."""
        try:
            if (not isinstance(url, str) or len(url) > 8192 or "#" in url
                    or any(ord(ch) <= 32 or ord(ch) == 127 for ch in url)):
                raise ValueError
            parsed = urlsplit(url)
            host = parsed.hostname or ""
            if parsed.scheme not in {"http", "https"} or parsed.username is not None:
                raise ValueError
            try:
                address = ipaddress.IPv4Address(host)
            except ipaddress.AddressValueError:
                # _fetch also validates the original domain and every redirect.
                if parsed.scheme == "http":
                    host, _ = _url_host(url)
                    url = parsed._replace(scheme="https", netloc=host).geturl()
                return await self._fetch(url, limit, https_only=True)

            # NeroNet may return a signed FTN URL with a numeric edge address.
            # Use that edge and Host, but authenticate TLS as QQ's file service.
            # Never permit a caller-selected TLS identity or follow redirects.
            port = 80 if parsed.scheme == "http" else 443
            params = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=32)
            if (not destination_allowed(str(address)) or address.is_reserved
                    or parsed.netloc not in {host, f"{host}:{port}"}
                    or parsed.path != "/asn.com/qqdownloadftnv5"
                    or params.get("openid") != [str(self.settings.bot_qq)]
                    or len(params.get("rkey", [])) != 1 or not params["rkey"][0].strip()):
                raise ValueError
            target = parsed._replace(scheme="https", netloc=host).geturl()
        except ValueError:
            raise MediaUnavailable("QQ 未提供有效的安全文件地址。") from None

        async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport, trust_env=False,
                                     follow_redirects=False, headers={"Accept-Encoding": "identity"}) as client:
            async with client.stream("GET", target, extensions={"sni_hostname": "multimedia.qfile.qq.com"}) as response:
                if response.status_code != 200:
                    raise MediaDownloadUnavailable("QQ 文件链接已失效或下载服务不可用。")
                return await self._download_body(response, limit)

    async def _fetch(self, url, limit, *, https_only=False):
        async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport, trust_env=False,
                                     follow_redirects=False, headers={"Accept-Encoding": "identity"}) as client:
            current = url
            for redirect in range(4):
                if https_only and urlsplit(current).scheme != "https":
                    raise MediaUnavailable("私人附件需要 HTTPS。")
                await self._validate_url(current)
                async with client.stream("GET", current) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location")
                        if not location or redirect == 3:
                            raise MediaUnavailable("附件下载跳转异常，请重新发送。")
                        current = urljoin(current, location)
                        continue
                    return await self._download_body(response, limit)
        raise MediaUnavailable("附件暂时无法下载，请重新发送。")

    async def _api_data(self, ref, action, limit, *, audio=False, bounded=False):
        source = ref.file_id or ref.url
        if source.startswith(("base64://", "data:")):
            return _decode_base64(source, limit), ""
        if source.startswith(("http://", "https://")):
            await self._validate_url(source)
        else:
            source = _file_identifier(source)
        parameters = {"file": source}
        if audio:
            parameters["out_format"] = "wav"
        kwargs = {"max_response_bytes": 4 * ((limit + 2) // 3) + 16_384} if bounded else {}
        data = await self.napcat.call(action, parameters, **kwargs)
        if not isinstance(data, dict):
            raise MediaUnavailable("附件读取失败，请重新发送。")
        declared = data.get("file_size")
        if declared is not None:
            try:
                if int(declared) > limit:
                    raise MediaTooLarge("附件过大，请压缩或分段后再发送。")
            except (ValueError, TypeError):
                pass
        if data.get("base64"):
            return _decode_base64(data["base64"], limit), ""
        file_value = data.get("file")
        if (action == "get_image" and getattr(self.settings, "qq_protocol_backend", "napcat") == "neronet"
                and isinstance(file_value, str) and file_value.startswith("base64://")):
            # NeroNet returns image bytes inline under `file`, never open a path.
            return _decode_base64(file_value, limit), ""
        for key in ("url", "file"):
            candidate = data.get(key)
            if isinstance(candidate, str) and candidate.startswith(("http://", "https://")):
                return await self._fetch(candidate, limit)
        # Returned container paths are never opened on the bot or host.
        raise MediaUnavailable("附件没有可读取的数据，请重新发送原图或语音。")

    async def _image_bytes(self, ref, *, limit=None, fallback_to_file=False):
        configured_limit = getattr(self.settings, "media_max_image_bytes", 8 * 1024 * 1024)
        bounded = limit is not None
        limit = min(limit, configured_limit) if bounded else configured_limit
        return await self._read_image(ref, limit=limit, bounded=bounded, fallback_to_file=fallback_to_file)

    async def _read_image(self, ref, *, limit, bounded, fallback_to_file):
        # Passive collection does not pass paths (including relative paths) or
        # URLs to an adapter as a file ID. NeroNet indexes received filenames.
        local_id = bool(re.fullmatch(r"[-A-Za-z0-9_+={}.]{1,512}", ref.file_id)
                        and not ref.file_id.startswith("."))
        async with asyncio.timeout(self.timeout):
            if ref.url.startswith(("http://", "https://")):
                try:
                    data, declared_type = await self._fetch(ref.url, limit)
                except (MediaDownloadUnavailable, httpx.HTTPError):
                    if not fallback_to_file or not local_id:
                        raise
                    data, declared_type = await self._api_data(MediaRef("image", ref.file_id), "get_image",
                                                              limit, bounded=bounded)
            else:
                if bounded and not local_id:
                    raise MediaUnavailable("附件标识无法读取，请重新发送原图或语音。")
                data, declared_type = await self._api_data(ref, "get_image", limit, bounded=bounded)
            mime = _image_type(data)
            aliases = {"image/jpg": "image/jpeg", "image/pjpeg": "image/jpeg", "image/x-png": "image/png"}
            declared_type = aliases.get(declared_type, declared_type)
            if declared_type not in {"", "application/octet-stream", "binary/octet-stream", mime}:
                raise MediaUnavailable("图片类型与内容不符，请重新发送原图。")
            return data, mime

    async def _image(self, ref):
        data, mime = await self._image_bytes(ref)
        return {"type": "image_url", "image_url": {"url": f"data:{mime};base64," + base64.b64encode(data).decode("ascii")}}

    async def _voice(self, ref):
        limit = getattr(self.settings, "media_max_audio_bytes", 10 * 1024 * 1024)
        async with asyncio.timeout(self.timeout):
            data, _ = await self._api_data(ref, "get_record", limit, audio=True)
            mime, extension = _audio_type(data)
        if self.speech is None:
            from packages.core.speech import SpeechClient
            self.speech = SpeechClient(self.settings)
        from services.speech_recognizer.model import MODEL_ID

        with track("local.speech", "global", "speech", MODEL_ID):
            text = await self.speech.transcribe(data, filename="qq-voice." + extension, mime_type=mime)
        if not isinstance(text, str) or not text.strip():
            raise MediaUnavailable("这条语音没有识别到文字，请重新录制或发送文字。")
        if len(text) > 6000:
            raise MediaUnavailable("语音内容过长，请分段发送。")
        return text.strip()

    async def prepare(self, scope, refs: tuple[MediaRef, ...]) -> PreparedMedia:
        # Resolve the shared scope type's validation; the scope is never sent to CDN or ASR.
        if not scope.key:
            raise ValueError("A conversation scope is required")
        refs = tuple(refs)
        count = sum(ref.kind == "image" for ref in refs)
        if count > getattr(self.settings, "media_max_images", 4):
            raise MediaUnavailable("一次图片过多，请分批发送。", reason="limit")
        if sum(ref.kind == "audio" for ref in refs) > 1:
            raise MediaUnavailable("一次请只发送一条语音。")
        if count and not getattr(self.settings, "vision_enabled", True):
            raise MediaUnavailable("图片理解功能已关闭。")
        if any(ref.kind == "audio" for ref in refs) and not getattr(self.settings, "speech_enabled", True):
            raise MediaUnavailable("语音识别功能已关闭。")
        images, notes, transcript = [], [], ""
        sticker_positions = []
        elapsed = 0.0
        for ref in refs:
            try:
                if ref.kind == "image":
                    started = time.monotonic()
                    images.append(await self._image(ref))
                    elapsed += time.monotonic() - started
                    if ref.sticker_hint and scope.kind == "group":
                        sticker_positions.append(len(images))
                elif ref.kind == "audio":
                    transcript = await self._voice(ref)
                elif ref.kind == "video" and not notes:
                    notes.append("暂不支持视频，请发送截图或语音。")
            except MediaUnavailable:
                raise
            except Exception:
                message = "语音暂时无法读取或识别，请稍后重试。" if ref.kind == "audio" else "图片暂时无法读取，请重新发送原图。"
                raise MediaUnavailable(message) from None
        return PreparedMedia(tuple(images), transcript, tuple(notes), sticker_positions=tuple(sticker_positions),
                             image_ms=round(elapsed * 1000))
