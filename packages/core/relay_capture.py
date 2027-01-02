"""Passive QQ intake and authorized pre-save image checks. No message sending."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import re
import secrets
import tempfile
import unicodedata
from collections import Counter
from collections.abc import Mapping
from contextlib import closing, nullcontext
from types import SimpleNamespace

from nonebot.adapters.onebot.v11 import Message
from PIL import Image

from . import qwen_text, relay_cache, relay_prescreen_queue as prescreen_queue
from .group_history import _timestamp
from .link_intent import LinkIntentError, _decoded_component, _strip_link_end, normalize_link_url
from .media import MediaTooLarge, extract_media
from .memory_privacy import PRIVATE_LINK_PLACEHOLDER, _PRIVACY_URL_RE, contains_private_link, safe_display_name
from .message_images import (
    MAX_DEPTH, MAX_LOOKUPS, MAX_SEGMENTS, _PRIVATE_RESULT, _forward_id, _integer,
    _message_id, _same_scope, _segment, _segments,
)
from .model_center.pins import freeze
from .napcat import NapCatClient
from .private_hybrid import clean
from .relay_cache import TTL
from .relay_compression import MAX_OUTPUT, MAX_SOURCE, Options, RelayMedia, compress
from .relay_prescreen_queue import Retry
from .relay_state import source_text_policy
from .relay_topics import GAME_SHARE, MAX_NODES, eligible
from .share_cards import MAX_CARD_BYTES, SHARE_CARD_TYPES, parse_share_card

logger = logging.getLogger(__name__)
_PRIVATE = re.compile(
    r"提取码|登录|登入|登陆|支付|收款|付款|转账|银行卡|扫码|账号|帐号|凭据|"
    r"家庭地址|手机号|联系电话|联系方式|微信号|学号|工号|邮箱|二维码|加我|"
    r"(?:微信|微鑫|vx|v信|qq|扣扣|群号|电话|手机|电邮)\s*[:=号]?\s*[a-z0-9_\-]{3,}|"
    r"(?<!\d)\d(?:[\s.()-]?\d){4,}(?!\d)|@[\w.\-]+|"
    r"(?<![a-z])(?:password|passwd|token|cookie|secret|api[_ -]?key|login|session[_ -]?id)(?![a-z])|"
    r"(?:file|javascript|data|ftp|mqqapi|weixin|alipays?|tg|intent):|\[cq:", re.I,
)
_PRIVATE_URL = re.compile(
    r"(?:qpic\.cn|multimedia\.nt\.qq\.com|qun\.qq\.com|qm\.qq\.com|wx\.tenpay\.com|qr\.alipay\.com)/|"
    r"[?&#;](?:rkey|authkey|skey|pskey|access_key|uin|cookie)=|"
    r"/(?:login|sign[-_]?in|auth|sso|pay|payment|checkout|account)(?:[/?#]|$)", re.I,
)
_COMMAND = re.compile(r"^\s*(?:[#/]|-help\b)", re.I)
_REPLY_NAME = re.compile(r"^\s*@([A-Za-z\u3400-\u4dbf\u4e00-\u9fff]{1,32})(?=\s)")
_NERONET_NESTED_ID = re.compile(
    r"[A-Za-z0-9+/]{62}(?:[A-Za-z0-9+/]{2}|[A-Za-z0-9+/]=|==)"
    r"@[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
)
_IMAGE_BYTES = MAX_OUTPUT
_FORWARD_BYTES = 4 * 1024**2
MAX_TEXT = 16_000


class _Skip(Exception):
    pass


class _Unavailable(_Skip):
    pass


def _clean(text):
    return "".join(c for c in text if c in "\n\t" or not unicodedata.category(c).startswith("C"))


def _sensitive(text, settings):
    value = unicodedata.normalize("NFKC", _clean(text))
    if _PRIVATE_RESULT.search(value):
        return True
    for match in _PRIVACY_URL_RE.finditer(value):
        url = _strip_link_end(match[0])
        try:
            normalize_link_url(url)
            if contains_private_link(url) or _PRIVATE_URL.search(_decoded_component(url)):
                return True
        except LinkIntentError:
            return True
    # Public article paths often contain long numeric IDs.
    plain = _PRIVACY_URL_RE.sub("", value).strip()
    return bool(plain and (_PRIVATE.search(plain) or not clean(plain, settings, for_model=True)))


_CONTACT = re.compile(
    r"(?i)[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?<!\d)\+?\d(?:[\s.()-]?\d){4,}(?!\d)"
    r"|(?:QQ号?|微信号?|微鑫|v信|vx|群号|手机(?:号)?|电话|联系方式|邮箱)\s*[:：=]?\s*[a-z0-9._-]*"
    r"|@[\w.-]+"
)
_NON_WEB = re.compile(r"(?:file|javascript|data|ftp|mqqapi|weixin|alipays?|tg|intent):|\[cq:", re.I)


def _forward_text(text, settings):
    """Separate Qwen's input from what may reach the spool or a different group."""
    normal = unicodedata.normalize("NFKC", text)
    if _PRIVATE_RESULT.search(normal) or _NON_WEB.search(normal):
        raise _Skip
    original = qwen_text.plain_text(text, settings)
    original = _PRIVACY_URL_RE.sub(
        lambda m: PRIVATE_LINK_PLACEHOLDER if _sensitive(m[0], settings) else m[0], original,
    )
    if not _sensitive(original, settings):
        return original, original
    # Keep existing restrictions for stored and delivered text. Only the model
    # may see the additional contact fields. Protocol labels are not secrets.
    public = _CONTACT.sub("[…]", original)
    if _sensitive(public, settings):
        public = qwen_text.hide_labels(public)
    if _sensitive(public, settings):
        raise _Skip
    return public, original


def _image_hash(body):
    """64-bit difference hash of the first frame. Keep the exact original bytes for delivery."""
    with Image.open(io.BytesIO(body), formats=("JPEG", "PNG", "WEBP", "GIF")) as image:
        if image.width * image.height > 20_000_000:
            raise ValueError("image dimensions")
        pixels = image.convert("L").resize((9, 8), Image.Resampling.LANCZOS).tobytes()
        bits = sum((pixels[y*9+x] > pixels[y*9+x+1]) << (y*8+x) for y in range(8) for x in range(8))
        return f"{bits:016x}"


def _sender(row):
    sender = row.get("sender")
    sender = sender if isinstance(sender, dict) else {}
    uid = _integer(sender.get("user_id", row.get("user_id", row.get("uin"))))
    if uid is None or not 0 < uid < 2**63 or ("user_id" in row and _integer(row["user_id"]) != uid):
        return None
    return uid


def _json_card(data):
    raw = data.get("data")
    try:
        if isinstance(raw, str):
            if len(raw) > MAX_CARD_BYTES or len(raw.encode()) > MAX_CARD_BYTES:
                return None
            raw = json.loads(raw)
        elif isinstance(raw, dict) and len(json.dumps(raw, ensure_ascii=False).encode()) > MAX_CARD_BYTES:
            return None
    except (ValueError, TypeError, RecursionError):
        return None
    return raw if isinstance(raw, dict) else None


def _multimsg(raw):
    # Only QQ's native package resource is authoritative. Never use a card's preview text.
    if not raw or raw.get("app") != "com.tencent.multimsg":
        return None
    meta = raw.get("meta")
    detail = meta.get("detail") if isinstance(meta, dict) else None
    return _forward_id(detail.get("resid")) if isinstance(detail, dict) else None


def _image(data):
    # Custom memes and GIFs can have sub_type=1 too. Only exclude explicit market faces.
    return (data.get("type") != "flash" and not any(data.get(k) for k in
            ("emoji_id", "emojiId", "emoji_package_id", "emojiPackageId", "key"))
            and "商城表情" not in str(data.get("summary", ""))
            and any(data.get(k) for k in ("file", "file_id", "url")))


def _large_image_set(body):
    """Only pure image lists can exceed the normal segment budget. Inspect the entire input."""
    remaining = _FORWARD_BYTES
    quoted = found = False
    for segment in body:
        kind, data = _segment(segment)
        if kind == "image" and _image(data):
            found = True
        elif kind == "reply" and not found and not quoted and _message_id(data.get("id")):
            quoted = True
        elif kind != "text" or not isinstance(data.get("text"), str) or data["text"].strip():
            return False
        try:
            raw = segment if isinstance(segment, dict) else {"type": kind, "data": data}
            remaining -= len(json.dumps(raw, ensure_ascii=False).encode()) + 1
        except (ValueError, TypeError, RecursionError):
            return False
        if remaining < 0:
            return False
    return found


def _bounded_segments(body):
    # Never let the ordinary chat helper truncate a trailing caption or unsupported segment.
    if isinstance(body, str):
        if len(body) > 64_000:
            return ()
        body = Message(body)
    if isinstance(body, (list, tuple)) and len(body) > MAX_SEGMENTS:
        return body if _large_image_set(body) else ()
    return _segments(body)


def _standalone(body):
    """Return a package or pure images and an explicit reply flag, never a quote payload."""
    segments = []
    padding = 0
    for segment in _bounded_segments(body):
        kind, data = _segment(segment)
        if kind == "text":
            text = data.get("text")
            if not isinstance(text, str) or text.strip():
                return None
            padding += len(text)
            if padding > MAX_TEXT:
                return None
            continue
        segments.append(segment)
    if not segments:
        return None
    parsed = [_segment(s) for s in segments]
    if parsed[0][0] == "reply":
        # Keep only images. Do not cache any quote payload or fetch a parent here.
        if not _message_id(parsed[0][1].get("id")) or len(parsed) < 2:
            return None
        return (segments[1:], True) if all(k == "image" and _image(d) for k, d in parsed[1:]) else None
    if all(kind == "image" and _image(data) for kind, data in parsed):
        return segments, False
    if len(parsed) <= MAX_NODES and all(kind == "node" and (data.get("content") or data.get("message"))
                                       for kind, data in parsed):
        return segments, False
    if len(parsed) == 1:
        kind, data = parsed[0]
        if kind == "forward" and (_forward_id(data.get("id")) or data.get("content") or data.get("messages")):
            return segments, False
        if kind == "json" and (rid := _multimsg(_json_card(data))):
            return [{"type": "forward", "data": {"id": rid}}], False
    return None


async def _stage_io(fn, *args, **kwargs):
    # Cancellation cannot stop a running thread. Finish any file access before closing the spool.
    work = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        await asyncio.gather(work, return_exceptions=True)
        raise


class _StagedImages(Mapping):
    """Let the cache read one original at a time while preserving QQ order."""

    def __init__(self, stream, policy=None, *, limit=MAX_OUTPUT):
        self.stream = stream
        self.entries = {}
        self.policy = policy if policy is not None else Options(False)
        self.limit = limit
        self.changes = []
        self.source_hashes = []

    def add(self, key, body, mime):
        compressed, mime, details = compress(body, mime, self.policy, limit=self.limit)
        if details:
            self.source_hashes.append(hashlib.sha256(body).hexdigest())
            self.changes.append(dict(details, index=len(self.entries)+1))
        body = compressed
        offset = self.stream.tell()
        if offset + len(body) > relay_cache.MAX_BYTES:
            raise _Skip
        digest = _image_hash(body)
        self.stream.write(body)
        self.entries[key] = offset, len(body), mime, digest

    def __len__(self):
        return len(self.entries)

    def __iter__(self):
        return iter(self.entries)

    def __getitem__(self, key):
        offset, size, mime, digest = self.entries[key]
        self.stream.seek(offset)
        body = self.stream.read(size)
        if len(body) != size:
            raise _Skip
        return body, mime, digest


class _Material:
    """An ephemeral parse tree. Only sanitized nodes and opaque image IDs reach SQLite."""

    def __init__(self, capture, gid, allowed, *, policy=None):
        self.capture, self.gid, self.allowed = capture, gid, allowed
        self.policy = policy
        self.qwen_inputs = {}
        self.prefix = secrets.token_hex(6)
        self.nodes = []
        self.refs = {}
        self.visited = set()
        self.speakers = {}
        self.lookups = self.scanned = self.chars = 0
        self.forward = False

    def _append(self, speaker, parts, images):
        text = "".join(parts).strip()
        if not text and not images:
            return
        if len(self.nodes) >= MAX_NODES:
            raise _Skip
        self.chars += len(text)
        if self.chars > MAX_TEXT:
            raise _Skip
        if self.policy and str(speaker).startswith("f:") and text:
            text, original = _forward_text(text, self.capture.settings)
            if text != original:
                self.qwen_inputs[len(self.nodes)] = (text, original)
        elif _sensitive(text, self.capture.settings):
            raise _Skip
        self.nodes.append({"speaker": speaker, "text": text, "images": images})

    async def parse(self, body, speaker, depth=0):
        segments = _bounded_segments(body)
        if not segments:
            raise _Skip
        parsed = [_segment(s) for s in segments]
        raw = "".join(d["text"] for kind, d in parsed
                      if kind == "text" and isinstance(d.get("text"), str))
        if len(raw) > MAX_TEXT:
            raise _Skip
        parts, images = [], []
        # Some native forwards spell the reply mention as text. Check the remaining
        # text without the marker, so a command or private value stays detectable.
        # Embedded replies can lack a resolvable ID. Never look up their parent.
        if (depth and len(parsed) >= 2 and parsed[0][0] == "reply"
                and parsed[1][0] == "text" and not any(k == "reply" for k, _ in parsed[1:])):
            text = parsed[1][1].get("text")
            if isinstance(text, str) and text.lstrip().startswith("@"):
                mention = _REPLY_NAME.match(text)
                if not mention or _sensitive(mention[1], self.capture.settings):
                    raise _Skip
                parsed[1] = "text", {"text": text[mention.end():]}
                raw = raw[mention.end():]
                parts.append("[提及群友]")
        normalized = unicodedata.normalize("NFKC", _clean(raw))
        if _COMMAND.search(normalized) or _PRIVATE_RESULT.search(normalized):
            raise _Skip
        if _sensitive(raw, self.capture.settings) or qwen_text.has_credential(raw, self.capture.settings):
            if not (depth and self.policy):
                raise _Skip
            # Adjacent text segments are joined by _append before masking.
            # Never allow a credential split across node or media boundaries.
            indexes = [i for i, (k, d) in enumerate(parsed) if k == "text" and d.get("text")]
            if indexes and any(k != "text" for k, _ in parsed[indexes[0]:indexes[-1]]):
                raise _Skip
        for segment, (kind, data) in zip(segments, parsed, strict=True):
            if kind == "reply":
                continue
            if kind == "json":
                card_data = _json_card(data)
                if not card_data:
                    raise _Skip
                if card_data.get("app") == "com.tencent.gamecenter.qqsy":
                    meta = card_data.get("meta")
                    share = meta.get("shareData") if isinstance(meta, dict) else None
                    if not depth or not isinstance(share, dict) or not share:
                        raise _Skip
                    # Neither the game payload nor any alternate link is part of the record.
                    self._append(speaker, parts, images)
                    self._append(speaker, [GAME_SHARE], [])
                    parts, images = [], []
                    continue
                if rid := _multimsg(card_data):
                    kind, data = "forward", {"id": rid}
            if kind in ("forward", "node"):
                self._append(speaker, parts, images)
                parts, images = [], []
                await self._forward(kind, data, depth + 1)
                continue
            if kind == "image":
                if not _image(data):
                    raise _Skip
                refs = extract_media([segment], include_market=True)
                if not refs:
                    raise _Skip
                key = secrets.token_hex(8)
                images.append(key)
                self.refs[key] = refs[0]
                continue
            if kind == "text" and isinstance(data.get("text"), str):
                part = _clean(data["text"])
            elif kind == "at":
                part = "[提及群友]"
            elif kind == "face":
                part = "[表情]"
            elif kind in SHARE_CARD_TYPES:
                targets = []
                card = parse_share_card(segment, capture=targets.append)
                if not card or not card.url or any(_sensitive(url, self.capture.settings) for url in targets):
                    raise _Skip
                part = "\n" + card.url + "\n"
            else:
                raise _Skip
            if images and part.strip():
                self._append(speaker, parts, images)
                parts, images = [], []
            parts.append(part)
        self._append(speaker, parts, images)

    async def _forward(self, kind, data, depth):
        self.forward = True
        if depth > MAX_DEPTH or self.scanned >= MAX_NODES:
            raise _Skip
        nodes = [data] if kind == "node" else data.get("content") or data.get("messages")
        if not nodes:
            resource = data.get("id")
            identifier = _forward_id(resource)
            if (kind == "forward" and depth == 2 and self.capture.settings.qq_protocol_backend == "neronet"
                    and isinstance(resource, str) and _NERONET_NESTED_ID.fullmatch(resource)):
                identifier = resource
            if not identifier or identifier in self.visited or self.lookups >= MAX_LOOKUPS:
                raise _Skip
            if not self.allowed():
                raise _Skip
            self.visited.add(identifier)
            self.lookups += 1
            response = await self.capture.napcat.call("get_forward_msg", {"message_id": identifier},
                                                      timeout=10, max_response_bytes=_FORWARD_BYTES)
            nodes = response.get("messages") if isinstance(response, dict) else None
            if not nodes:
                raise _Unavailable
        if not nodes or not isinstance(nodes, list):
            raise _Skip
        for node in nodes:
            if self.scanned >= MAX_NODES:
                raise _Skip
            self.scanned += 1
            if isinstance(node, dict) and node.get("type") == "node":
                node = node.get("data")
            if not isinstance(node, dict):
                raise _Skip
            uid = _sender(node)
            if uid:
                self.capture.check_sender(self.gid, uid)
            elif "user_id" in node or "uin" in node or node.get("sender"):
                raise _Skip
            speaker = self.speakers.setdefault(uid or -self.scanned, f"f:{self.prefix}:{len(self.speakers)+1}")
            body = node.get("message") or node.get("content")
            if not body:
                raise _Skip
            prior = len(self.nodes)
            await self.parse(body, speaker, depth)
            if len(self.nodes) == prior:
                raise _Skip

    async def download(self, images):
        # Sequential reads bound decoded memory and preserve the order of every original.
        for key, ref in self.refs.items():
            if not self.allowed():
                raise _Skip
            try:
                limit = MAX_SOURCE if images.policy.enabled else _IMAGE_BYTES
                body, mime = await self.capture.media._image_bytes(ref, limit=limit, fallback_to_file=True)
            except MediaTooLarge:
                raise
            except Exception:
                raise _Unavailable from None
            try:
                async with self.capture.encode_slot:
                    if not self.allowed():
                        raise _Skip
                    await _stage_io(images.add, key, body, mime)
                del body
            except (_Skip, MediaTooLarge):
                raise
            except Exception:
                raise _Unavailable from None


class RelayCapture:
    def __init__(self, app, cache, source, *, intake_policy=None, on_saved=None, on_paused_saved=None,
                 prescreen_policy=None, prescreen=None, prescreen_wait=None, prescreen_turn=nullcontext,
                 compression_policy=None):
        self.settings, self.blacklist = app.settings, app.blacklist
        self.db = getattr(app, "db", None)
        self.cache, self.source = cache, source
        self.intake_policy = intake_policy
        self.prescreen_policy, self.prescreen = prescreen_policy, prescreen
        self.prescreen_wait = prescreen_wait
        self.prescreen_turn = prescreen_turn
        self.on_saved = on_saved
        self.on_paused_saved = on_paused_saved
        self.queue = asyncio.Queue(maxsize=256)
        self.napcat = NapCatClient(self.settings)
        self.media = RelayMedia(self.settings, napcat=self.napcat)
        self.compression_policy = compression_policy
        self.encode_slot = asyncio.Semaphore(1)

    def _model_revision(self):
        if self.db is None:
            return 0
        with closing(self.db.connect()) as conn:
            return freeze(conn, self.settings.bot_qq)

    def _revision(self, gid):
        if self.prescreen_policy and self.cache.owner != str(self.settings.owner_qq or ""):
            return None
        row = self.source(gid)
        if row and row["enabled"] and str(row["gid"]) == str(gid):
            return row["rev"]

    def _input_policy(self, gid, revision, first_seen):
        if not (self.db and self.intake_policy and self.settings.hybrid_enabled):
            return None
        if not self.db.get_state("hybrid", str(self.settings.bot_qq), {}).get("enabled", True):
            return None
        source = source_text_policy(self.db, self.settings, gid)
        if (source and source.source_rev == revision and source.allows_plain({"first_seen": first_seen})
                and self.intake_policy(str(gid)).get("model") == "qwen"):
            return source
        return None

    def check_sender(self, gid, uid):
        if not uid or uid == self.settings.bot_qq or self.blacklist.blocked(gid, uid, respect_feature=False):
            raise _Skip

    def offer(self, event):
        """Called once from the QQ handler. A full queue must never delay the handler."""
        if event.self_id != self.settings.bot_qq or event.user_id == event.self_id:
            return
        gid = event.group_id
        segments, quoted = _standalone(event.original_message) or (None, False)
        if not segments or (getattr(event, "reply", None) and _segment(segments[0])[0] != "image"):
            return
        revision = self._revision(gid)
        if revision is None:
            return
        row = dict(message_type="group", group_id=gid, self_id=event.self_id, message_id=event.message_id,
                   time=event.time, user_id=event.user_id, message=segments, _first_seen=self.cache.clock(),
                   _model_revision=self._model_revision(),
                   reply=bool(getattr(event, "reply", None) or quoted),
                   sender=dict(user_id=event.sender.user_id or event.user_id, card=event.sender.card,
                               nickname=event.sender.nickname))
        try:
            self.queue.put_nowait((gid, revision, row))
        except asyncio.QueueFull:
            logger.warning("Relay capture queue full")

    async def recall(self, event, *, registered=False):
        if event.self_id != self.settings.bot_qq or event.notice_type != "group_recall":
            return
        mid, gid = _message_id(event.message_id), _integer(event.group_id)
        if mid and gid and gid > 0:
            await asyncio.to_thread(self.cache.recall, gid, mid, active=registered or self._revision(gid) is not None)

    async def _worker(self):
        while True:
            gid, revision, row = await self.queue.get()
            try:
                await self.capture(gid, revision, row, _snapshot=row["_model_revision"])
            except Exception as exc:
                logger.warning("Relay intake error: %s", type(exc).__name__)
            finally:
                self.queue.task_done()
                del row

    async def run(self):
        async with asyncio.TaskGroup() as group:
            for _ in range(2):
                group.create_task(self._worker())
            if self.prescreen_policy:
                group.create_task(self._prescreen_worker())
            while True:
                try:
                    await asyncio.to_thread(self.cache.prune)
                except Exception as exc:
                    logger.warning("Relay prune error: %s", type(exc).__name__)
                await asyncio.sleep(60)

    async def close(self):
        await self.napcat.close()

    def _same_group(self, row, gid):
        scope = SimpleNamespace(kind="group", target_id=gid, bot_id=self.settings.bot_qq)
        return _same_scope(row, scope)

    async def _prescreen_worker(self):
        while True:
            try:
                if await self.retry_prescreen():
                    continue
            except Exception as exc:
                logger.warning("Relay prescreen queue deferred (%s)", type(exc).__name__)
            await asyncio.sleep(5)

    async def _leased(self, gid, mid, token, work):
        # Graceful cancellation releases the lease as a wait, including when
        # interrupted between the two votes. Never consume a failure on shutdown.
        outcome = Retry()
        try:
            outcome = await work
        except _Unavailable:
            outcome = Retry("media_failed")
        except _Skip:
            outcome = "skipped"
        except Exception as exc:
            logger.warning("Relay prescreen deferred (%s)", type(exc).__name__)
            outcome = Retry("media_failed")
        finally:
            # Successful save/discard consumes the lease in its own transaction.
            if outcome != "saved":
                await _stage_io(prescreen_queue.finish, self.cache, gid, mid, token,
                                retry=outcome if isinstance(outcome, Retry) else None)
        return "deferred" if isinstance(outcome, Retry) else outcome

    def _wait(self):
        reason = self.prescreen_wait and self.prescreen_wait()
        if reason:
            return reason if isinstance(reason, Retry) else Retry()
        return None

    async def retry_prescreen(self):
        if not self.cache.owner or self.cache.owner != str(self.settings.owner_qq):
            return False
        job = await asyncio.to_thread(prescreen_queue.claim, self.cache, TTL)
        if not job:
            return False
        await self._leased(job["gid"], job["mid"], job["token"], self._refetch(job))
        return True

    async def _refetch(self, job):
        # An ongoing audit is not a model failure. Wait before fetching QQ
        # media, then revalidate the lease, permissions and retry deadline.
        async with self.prescreen_turn():
            return await self._refetch_ready(job)

    async def _refetch_ready(self, job):
        gid, mid, rev = int(job["gid"]), job["mid"], job["rev"]
        historical = bool(job["historical"])
        self.check_sender(gid, int(job["uid"]))
        if not await asyncio.to_thread(prescreen_queue.current, self.cache, gid, mid, job["token"]):
            return "skipped"
        policy = self.prescreen_policy(gid, rev, historical)
        if not policy or job["at"] <= self.cache.clock() - TTL:
            return "skipped"
        if policy == "paused":
            return Retry(retry_at=self.cache.clock() + 30)
        if wait := self._wait():
            return wait
        async with asyncio.timeout(20):
            row = await self.napcat.call("get_msg", {"message_id": int(mid)},
                                         timeout=15, max_response_bytes=_FORWARD_BYTES)
        if not isinstance(row, dict) or not row:
            return Retry("media_failed")
        if (not self._same_group(row, gid) or _message_id(row.get("message_id")) != mid
                or str(_sender(row)) != job["uid"] or _timestamp(row.get("time")) != job["at"]):
            return "skipped"
        return await self.capture(gid, rev, row, historical=historical, _job=job)

    async def capture(self, gid, revision, row, *, historical=False, _job=None, _defer=False, _snapshot=None):
        if (revision is None or not self._same_group(row, gid)
                or any(row.get(key) for key in ("recalled", "is_recalled", "deleted", "is_deleted"))):
            return "skipped"
        if _job and not row.get("message"):
            return Retry("media_failed")
        segments, quoted = _standalone(row.get("message")) or (None, False)
        if not segments or (row.get("reply") and _segment(segments[0])[0] != "image"):
            return "skipped"
        uid, mid, at = _sender(row), _message_id(row.get("message_id")), _timestamp(row.get("time"))
        now = self.cache.clock()
        if not uid or not mid or at is None or not now - TTL < at <= now + 60:
            return "skipped"

        def allowed():
            return revision == self._revision(gid)

        if not allowed():
            return "skipped"
        # QQ message fields cannot select a configuration revision. Only the
        # in-process queue and our own persistent lease are trusted.
        if _job:
            _snapshot = _job.get("model_revision", 0)
        elif _snapshot is None:
            _snapshot = self._model_revision()
        token = _job["token"] if _job else None
        if not await asyncio.to_thread(prescreen_queue.current, self.cache, gid, mid, token):
            return "duplicate"
        try:
            self.check_sender(gid, uid)
            first_seen = _job["first_seen"] if _job else min(now, row.get("_first_seen", now))
            policy = None
            if not _job and _segment(segments[0])[0] != "image":
                policy = self._input_policy(gid, revision, first_seen)
            material = _Material(self, gid, allowed, policy=policy)
            async with asyncio.timeout(60):
                await material.parse(segments, str(uid))
                kind = "forward" if material.forward else "image"
                if not eligible({"kind": kind, "nodes": material.nodes}):
                    return "skipped"
                if policy and not material.refs and not any(
                    qwen_text.has_content(n["text"].replace("[…]", "")) for n in material.nodes
                ):
                    return "skipped"
            sender = row.get("sender") if isinstance(row.get("sender"), dict) else {}
            name = safe_display_name(sender.get("card") or sender.get("nickname"), uid, known_ids=(gid,))
            item = dict(gid=str(gid), mid=mid, uid=str(uid), at=min(at, now), first_seen=first_seen,
                        name="" if _sensitive(name, self.settings) else name,
                        reply="", kind=kind, nodes=material.nodes,
                        historical=historical, incomplete=False)
            if _snapshot:
                item["model_revision"] = _snapshot
            if kind == "image" and (row.get("reply") or quoted):
                item["reply_hint"] = True
            pure = bool(material.refs) and not any(node["text"].strip() for node in material.nodes)
            if _job and (not pure or kind != _job["kind"] or len(material.refs) != _job["image_count"]):
                return "skipped"

            def policy_state():
                if pure and self.prescreen_policy:
                    return self.prescreen_policy(gid, revision, historical)

            state = policy_state()
            if _job:
                if not state:
                    return "skipped"
                if state == "paused":
                    return Retry(retry_at=self.cache.clock() + 30)
            elif state:
                token = await _stage_io(prescreen_queue.reserve, self.cache, item, revision, at,
                                        len(material.refs), policy_state, defer=_defer)
                if token is None:
                    return "duplicate" if policy_state() else "skipped"
                if not token:
                    return "deferred"
                return await self._leased(gid, mid, token, self._persist(
                    material, item, now, token, policy_state, allowed))
            return await self._persist(material, item, now, token, policy_state, allowed,
                                       qwen_inputs=(policy, material.qwen_inputs) if policy and material.qwen_inputs else None,
                                       reaction_seen=bool(_job and _job["reaction_seen"]))
        except _Unavailable:
            if _job:
                raise
            return "skipped"
        except _Skip:
            return "skipped"

    async def _persist(self, material, item, now, token, policy_state, allowed, *, reaction_seen=False, qwen_inputs=None):
        gid, mid, uid = int(item["gid"]), item["mid"], int(item["uid"])
        historical = item["historical"]

        def check_senders():
            self.check_sender(gid, uid)
            for forwarded in material.speakers:
                if forwarded > 0:
                    self.check_sender(gid, forwarded)

        def save_allowed():
            try:
                check_senders()
            except _Skip:
                return False
            if qwen_inputs and qwen_inputs[0] != self._input_policy(gid, self._revision(gid), item["first_seen"]):
                return False
            return (allowed() and item["at"] > self.cache.clock() - TTL
                    and policy_state() == ("qwen" if token else None))

        if token and (wait := self._wait()):
            return wait
        # Roll larger bundles to a private temporary file, closed on every exit path.
        with tempfile.SpooledTemporaryFile(max_size=_IMAGE_BYTES, dir=self.cache.path.parent) as stream:
            compression = self.compression_policy() if self.compression_policy and material.refs else Options(False)
            images = _StagedImages(stream, compression, limit=getattr(self.settings, "media_max_image_bytes", MAX_OUTPUT))
            # MediaService still enforces the configured per-image deadline.
            try:
                async with asyncio.timeout(min(900, max(60, len(material.refs) * self.media.timeout))):
                    await material.download(images)
            except MediaTooLarge:
                # Backoff cannot make an oversized original pass the same local cap.
                return Retry("oversized", item["at"] + TTL) if token else "skipped"
            check_senders()
            if images.changes:
                item.update(compression=images.changes, source_hashes=images.source_hashes)
            if token:
                screen_allowed = prescreen_queue.Lease(self.cache, gid, mid, token, save_allowed,
                                                       reaction_seen=reaction_seen)
                if not screen_allowed():
                    return Retry() if policy_state() == "paused" else "skipped"
                try:
                    verdict = await self.prescreen(item, images, screen_allowed)
                except Exception as exc:
                    logger.warning("Relay prescreen model deferred (%s)", type(exc).__name__)
                    return Retry("model_failed")
                if not screen_allowed():
                    return Retry() if policy_state() == "paused" else "skipped"
                if verdict == "reaction":
                    await _stage_io(self.cache.discard_prescreen, gid, mid, token)
                    return "skipped"
                if verdict == "skipped":
                    return "skipped"
                if verdict not in ("standalone", "disputed"):
                    return screen_allowed.retry
                item["purpose_gate"] = verdict
            policy = self.intake_policy(str(gid)) if self.intake_policy else None
            enqueue_intake = bool(policy and policy.get("enqueue"))
            if token and (not enqueue_intake or policy.get("model") != "qwen"):
                return Retry()
            outcome = await _stage_io(
                self.cache.save,
                item,
                images,
                save_allowed,
                collected=now,
                enqueue_intake=enqueue_intake,
                intake_model=(policy or {}).get("model", "qwen"),
                config_version=int((policy or {}).get("config_version", 1)),
                priority_tier=3 if historical else 1,
                source_kind="history" if historical else "live",
                prescreen_token=token,
                qwen_inputs=qwen_inputs,
            )
            if token and outcome == "skipped" and policy_state() == "paused":
                return Retry()
            if outcome == "saved":
                if enqueue_intake and self.on_saved:
                    self.on_saved(str(gid), historical=historical)
                elif policy and policy.get("paused") and self.on_paused_saved:
                    # Scene B fix: persist backfill marker after commit so even if the
                    # source resumed & finished scanning before save(), this item is caught.
                    self.on_paused_saved(str(gid))
            return outcome

    async def backfill(self, gid: int, count: int):
        if type(count) is not int or not 50 <= count <= 500:
            raise ValueError("历史消息数量应在 50 至 500 条之间。")
        revision = self._revision(gid)
        if revision is None:
            return "来源未启用，未读取历史。"
        snapshot = self._model_revision()
        neronet = self.settings.qq_protocol_backend == "neronet"
        cursor, seen, stats = None, set(), Counter()
        reason = ""
        for _ in range(20):
            if revision != self._revision(gid):
                reason = "来源授权已变更"
                break
            remaining = count - len(seen)
            if remaining <= 0:
                break
            params = dict(group_id=str(gid), count=min(100, remaining + bool(cursor)), reverse_order=True)
            if not neronet:
                params.update(parse_mult_msg=False, quick_reply=True)
            if cursor:
                if neronet and not 0 < int(cursor) <= 2_147_483_647:
                    reason = "协议无法使用该历史游标"
                    break
                params["message_id" if neronet else "message_seq"] = int(cursor) if neronet else cursor
            try:
                async with asyncio.timeout(20):
                    data = await self.napcat.call("get_group_msg_history", params,
                                                  timeout=15, max_response_bytes=8*1024**2)
                rows = data.get("messages") if isinstance(data, dict) else None
                if not isinstance(rows, list):
                    raise ValueError("invalid history")
                page = [row for row in rows if self._same_group(row, gid) and _message_id(row.get("message_id"))
                        and _timestamp(row.get("time"))]
                page.sort(key=lambda row: (_timestamp(row["time"]), _integer(row.get("real_seq")) or 0))
            except Exception:
                reason = "QQ 历史接口读取失败"
                break
            fresh = []
            for row in reversed(page):
                mid = _message_id(row["message_id"])
                if mid not in seen and len(seen) < count:
                    seen.add(mid)
                    fresh.append(row)
            if not fresh:
                reason = "QQ 未返回更早的可用消息"
                break
            cursor = _message_id(fresh[-1]["message_id"])
            for row in reversed(fresh):
                if revision != self._revision(gid):
                    return "来源授权已变更，补拉已中止。"
                try:
                    stats[await self.capture(gid, revision, row, historical=True, _defer=True, _snapshot=snapshot)] += 1
                except Exception:
                    stats["failed"] += 1
            if _timestamp(fresh[-1]["time"]) <= self.cache.clock() - TTL:
                reason = "已到 72 小时保留边界"
                break
        gap = count - len(seen)
        suffix = f"缺口 {gap} 条（{reason or '分页已达上限'}）。" if gap else ""
        return (f"已读取 {len(seen)}/{count} 条，新增 {stats['saved']} 条，重复或撤回 {stats['duplicate']} 条，"
                f"待预判 {stats['deferred']} 条，过滤 {stats['skipped']} 条，失败 {stats['failed']} 条。{suffix}补拉素材不会自动发送。")
