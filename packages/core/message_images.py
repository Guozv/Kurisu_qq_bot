"""Resolve explicitly quoted and shared QQ images within the authorized scope."""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field

import httpx
from nonebot.adapters.onebot.v11 import Message

from packages.core.media import MediaRef, MediaUnavailable, extract_media
from packages.core.memory_privacy import redact_private_links
from packages.core.napcat import NapCatClient, SendRejected
from packages.core.share_cards import extract_share_cards, render_share_cards

MAX_NODES = 32
MAX_LOOKUPS = 5
MAX_DEPTH = 2
MAX_SEGMENTS = 128
CHAT_SEGMENT_TYPES = frozenset({"text", "face", "at", "reply"})
# A report sent as multiple forward nodes is one private result. If any node
# contains its header, omit *all* siblings, including unlabelled continuation rows.
_PRIVATE_RESULT = re.compile(
    r"教务查询\s*·\s*(?:教务通知|个人课表|考试安排|成绩|学分)"
    r"|【(?:变化巡查|定时汇总|定时提醒)\s*#?[0-9a-f]{10}】"
)
_PRIVATE_NOTE = "引用中包含私人查询结果，已跳过。请在主人私聊中直接重新查询。"



def _message_id(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    value = str(value)
    return str(int(value)) if re.fullmatch(r"-?[0-9]{1,20}", value) and int(value) != 0 else None


def _forward_id(value):
    if not isinstance(value, str):
        return None
    return value if re.fullmatch(r"[A-Za-z0-9_+./=-]{1,256}", value) else None


def _segments(message):
    if isinstance(message, str):
        if len(message) > 64_000:
            return ()
        message = Message(message)
    if not isinstance(message, (list, tuple, Message)):
        return ()
    return message[:MAX_SEGMENTS]


def _segment(segment):
    kind = segment.get("type") if isinstance(segment, dict) else getattr(segment, "type", None)
    data = segment.get("data", {}) if isinstance(segment, dict) else getattr(segment, "data", {})
    return kind, data if isinstance(data, dict) else {}


def plain_quote_text(message):
    """A plain quoted reply has text and at most inline OneBot decorations."""
    if isinstance(message, str):
        if len(message) > 64_000:
            return ""
        message = Message(message)
    if not isinstance(message, (list, tuple, Message)) or len(message) > MAX_SEGMENTS:
        return ""
    segments = [_segment(s) for s in message]
    if any(kind not in CHAT_SEGMENT_TYPES for kind, _ in segments):
        return ""
    value = "".join(data["text"] for kind, data in segments
                    if kind == "text" and isinstance(data.get("text"), str)).strip()
    return "" if _PRIVATE_RESULT.search(value) else redact_private_links(value)


def extract_message_links(message, reply=None):
    """Read opaque references only; the caller authorizes before resolve()."""
    reply_id = _message_id(reply.get("message_id") if isinstance(reply, dict)
                           else getattr(reply, "message_id", None))
    forwards = []
    for segment in _segments(message):
        kind, data = _segment(segment)
        if kind == "reply" and reply_id is None:
            reply_id = _message_id(data.get("id"))
        if kind == "forward":
            identifier = _forward_id(data.get("id"))
            if identifier and identifier not in forwards and len(forwards) < MAX_LOOKUPS:
                forwards.append(identifier)
    return reply_id, tuple(forwards)


def _integer(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _same_scope(message, scope):
    if not isinstance(message, dict) or message.get("message_type") != scope.kind:
        return False
    if "self_id" in message and _integer(message["self_id"]) != scope.bot_id:
        return False
    if scope.kind == "group":
        return _integer(message.get("group_id")) == scope.target_id
    sender = message.get("sender")
    sender_id = _integer(sender.get("user_id")) if isinstance(sender, dict) else None
    if (sender_id is not None and "user_id" in message
            and _integer(message["user_id"]) != sender_id):
        return False
    sender_id = sender_id if sender_id is not None else _integer(message.get("user_id"))
    peer = next((message[key] for key in ("target_id", "peer_id") if key in message), None)
    if sender_id == scope.bot_id:
        return _integer(peer) == scope.target_id
    return sender_id == scope.target_id and (peer is None or _integer(peer) in {scope.target_id, scope.bot_id})


@dataclass(frozen=True)
class ResolvedMessageImages:
    refs: tuple[MediaRef, ...] = field(default=(), repr=False)
    context: str = field(default="", repr=False)
    notes: tuple[str, ...] = ()
    plain_quote: str = field(default="", repr=False)
    quote_rejected: bool = False


@dataclass
class _Collection:
    max_images: int
    include_market: bool = False
    refs: list = field(default_factory=list, repr=False)
    records: list = field(default_factory=list, repr=False)
    notes: list = field(default_factory=list)
    visited: set = field(default_factory=set, repr=False)
    nodes: int = 0
    lookups: int = 0
    protected: bool = False
    quote_rejected: bool = False


def _shared_context(records):
    def encode(rows):
        return json.dumps({"shared_message_context": rows}, ensure_ascii=False)

    if not any(record.get("share_cards") is True for record in records):
        return encode(records)
    # Stored quote context has a 3000-character window. Keep it valid JSON and
    # retain attribution instead of cutting a long card URL halfway through.
    bounded = []
    for record in records:
        skeleton = {**record, "text": "卡片资料较长，未展开，可单独引用。" if record.get("share_cards") else ""}
        if len(encode([*bounded, skeleton])) > 3000:
            break
        bounded.append(skeleton)
    for index, record in enumerate(records[:len(bounded)]):
        expanded = [*bounded[:index], record, *bounded[index + 1:]]
        if len(encode(expanded)) <= 3000:
            bounded = expanded
    return encode(bounded)


class MessageImageResolver:
    def __init__(self, settings, napcat=None):
        self.settings = settings
        self.napcat = napcat or NapCatClient(settings)

    async def _call(self, state, action, parameters):
        if state.lookups >= MAX_LOOKUPS:
            return None
        state.lookups += 1
        try:
            return await self.napcat.call(action, parameters)
        except (httpx.HTTPError, SendRejected, ValueError, TypeError, KeyError):
            state.notes.append("引用或转发记录暂时无法读取，请重新引用或转发原图。")
            return None

    async def _quote(self, state, scope, identifier):
        message = await self._call(state, "get_msg", {"message_id": identifier})
        if isinstance(message, dict) and _message_id(message.get("message_id")) != identifier:
            state.quote_rejected = True
            state.notes.append("引用消息标识已变化，请重新引用或转发原图。")
            return None
        if _same_scope(message, scope):
            if scope.kind == "group":
                sender = message.get("sender")
                uid = _integer(sender.get("user_id")) if isinstance(sender, dict) else _integer(message.get("user_id"))
                if not uid or uid <= 0 or ("user_id" in message and _integer(message["user_id"]) != uid):
                    state.quote_rejected = True
                    state.notes.append("无法确认原发言者，未读取这条引用。")
                    return None
            return message
        # NapCat get_msg omits the peer for bot-authored private messages.
        # A scoped history request can prove the peer without trusting the quote.
        if (isinstance(message, dict) and scope.kind == "private"
                and message.get("message_type") == "private"
                and _integer(message.get("user_id")) == scope.bot_id
                and not any(key in message for key in ("target_id", "peer_id"))
                and ("self_id" not in message or _integer(message["self_id"]) == scope.bot_id)):
            history = await self._call(state, "get_friend_msg_history", {
                "user_id": scope.target_id, "count": 20, "parse_mult_msg": False,
            })
            messages = history.get("messages", []) if isinstance(history, dict) else []
            for item in messages[:20] if isinstance(messages, list) else ():
                if (isinstance(item, dict) and _message_id(item.get("message_id")) == identifier
                        and item.get("message_type") == "private"
                        and ("self_id" not in item or _integer(item["self_id"]) == scope.bot_id)):
                    return item
        if message is not None:
            state.quote_rejected = True
            state.notes.append("无法确认引用消息属于当前聊天，请在这里重新转发原图。")
        return None

    async def _forward(self, state, identifier, depth):
        if state.protected or depth > MAX_DEPTH or identifier in state.visited:
            return
        state.visited.add(identifier)
        payload = await self._call(state, "get_forward_msg", {"message_id": identifier})
        nodes = payload.get("messages", []) if isinstance(payload, dict) else []
        if isinstance(nodes, list):
            await self._nodes(state, nodes, depth)

    async def _nodes(self, state, nodes, depth):
        if depth > MAX_DEPTH:
            return
        for node in nodes[:MAX_NODES]:
            if state.protected or not isinstance(node, dict) or state.nodes >= MAX_NODES:
                continue
            if node.get("type") == "node" and isinstance(node.get("data"), dict):
                node = node["data"]
            state.nodes += 1
            await self._message(state, node, "forward", depth)

    async def _message(self, state, message, source, depth):
        body = message.get("message") or message.get("content") or ()
        segments = _segments(body)
        visible = "".join(
            d["text"][:64_000] for kind, d in map(_segment, segments)
            if kind == "text" and isinstance(d.get("text"), str)
        )
        if _PRIVATE_RESULT.search(visible):
            state.protected = True
            return
        cards = extract_share_cards(segments)
        image_numbers = []
        for segment in segments:
            kind, data = _segment(segment)
            if kind == "image" or (kind == "mface" and state.include_market):
                for ref in extract_media([segment], include_market=state.include_market):
                    if ref not in state.refs and len(state.refs) < state.max_images:
                        state.refs.append(ref)
                    if ref in state.refs and state.refs.index(ref) + 1 not in image_numbers:
                        image_numbers.append(state.refs.index(ref) + 1)
            elif kind == "node" and depth < MAX_DEPTH:
                await self._nodes(state, [{"type": "node", "data": data}], depth + 1)
            elif kind == "forward" and depth < MAX_DEPTH:
                nodes = data.get("content")
                if isinstance(nodes, list):
                    await self._nodes(state, nodes, depth + 1)
                elif identifier := _forward_id(data.get("id")):
                    await self._forward(state, identifier, depth + 1)
        sender = message.get("sender")
        sender = sender if isinstance(sender, dict) else message
        speaker_id = _integer(sender.get("user_id"))
        name = sender.get("card") or sender.get("nickname") or sender.get("name") or ""
        # Inspect complete URLs across adjacent text segments before any truncation.
        caption = redact_private_links(visible)[:240]
        if cards:
            caption = (caption[:200] + "\n" + render_share_cards(cards, max_chars=2500)).strip()
        if (caption or image_numbers) and len(state.records) < 8:
            record = {"source": source, "speaker_id": speaker_id,
                      "speaker_name": redact_private_links(name)[:60],
                      "text": caption, "image_numbers": image_numbers}
            if source == "quote":
                stamp = message.get("time")
                if type(stamp) in (int, float) and 0 < stamp < 10**14:
                    record["quoted_at"] = stamp / 1000 if stamp >= 10**12 else stamp
            if cards:
                record["share_cards"] = True
            state.records.append(record)

    async def resolve(self, scope, user_id, *, reply_message_id=None, forward_ids=()):
        # The router performs allow-list and trigger checks before this call.
        _ = scope.key
        if (scope.bot_id != self.settings.bot_qq or scope.kind == "private"
                and (user_id != scope.target_id or user_id != self.settings.owner_qq)):
            raise MediaUnavailable("无法读取当前聊天范围以外的图片。")
        state = _Collection(min(4, self.settings.media_max_images), include_market=scope.kind == "group")
        quoted_text = ""
        try:
            async with asyncio.timeout(20):
                if identifier := _message_id(reply_message_id):
                    quoted = await self._quote(state, scope, identifier)
                    if quoted is not None:
                        quoted_text = plain_quote_text(quoted.get("message") or quoted.get("content"))
                        await self._message(state, quoted, "quote", 0)
                        if scope.kind == "group" and quoted_text and state.records:
                            # A confirmed text reply can refer to the last item in
                            # a list. Keep the same window as the group history.
                            state.records[0]["text"] = quoted_text[:1000]
                for value in forward_ids[:MAX_LOOKUPS]:
                    if identifier := _forward_id(value):
                        await self._forward(state, identifier, 0)
        except TimeoutError:
            state.notes.append("引用或转发记录读取超时，请稍后重试或重新发送原图。")
        if state.protected:
            return ResolvedMessageImages(notes=(_PRIVATE_NOTE,), quote_rejected=True)
        context = _shared_context(state.records) if state.records else ""
        return ResolvedMessageImages(tuple(state.refs), context, tuple(dict.fromkeys(state.notes)), quoted_text,
                                     quote_rejected=state.quote_rejected)
