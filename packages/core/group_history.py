"""Read bounded recent discussion from the explicitly triggered QQ group."""
from __future__ import annotations

import asyncio
import json
import math
import time
from dataclasses import dataclass, field
from datetime import datetime
from itertools import pairwise
from typing import Callable
from zoneinfo import ZoneInfo

import httpx

from packages.core import group_refs
from packages.core.search_evidence import observe
from packages.core.chat_delivery import DeliveryLog
from packages.core.group_context import GroupLine
from packages.core.group_focus import has_image
from packages.core.group_image_recall import withdrawn
from packages.core.media import extract_media
from packages.core.message_images import _integer, _message_id, _same_scope, _segment, _segments
from packages.core.group_view import GroupView
from packages.core.memory_privacy import redact_private_links
from packages.core.napcat import NapCatClient, SendRejected
from packages.core.qq_commands import split_command
from packages.core.share_cards import parse_share_card, render_share_cards



@dataclass(frozen=True)
class GroupContext:
    scope_key: str
    messages: tuple[dict, ...] = field(default=(), repr=False)
    note: str = ""
    as_of: float | None = None
    verify_earlier: Callable | None = field(default=None, repr=False, compare=False)
    recent_images: tuple[dict, ...] = field(default=(), repr=False)
    earlier_summary: str = ""
    recent_posts: tuple = field(default=(), repr=False, compare=False)
    background: str = field(default="", repr=False, compare=False)
    image_messages: tuple[dict, ...] = field(default=(), repr=False, compare=False)
    after_trigger: str = field(default="", repr=False, compare=False)
    expanded: dict = field(default_factory=dict, repr=False, compare=False)
    later_rows: tuple[dict, ...] = field(default=(), repr=False, compare=False)

    def validate(self, scope):
        if scope.kind != "group" or self.scope_key != scope.key:
            raise ValueError("Group context must belong to the current conversation")

    def context(self):
        bot_id = int(self.scope_key.split(":", 1)[0])
        return GroupView(bot_id, None).recent([], self.messages, "")


def _timestamp(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        return None
    return value / 1000 if value >= 1_000_000_000_000 else value


def _text(message):
    parts, mentioned = [], []
    card_count = 0
    labels = {"image": "图片", "record": "语音", "video": "视频", "forward": "合并转发", "file": "文件"}
    reply_id = None
    pending = []
    for segment in _segments(message):
        kind, data = _segment(segment)
        if kind == "text" and isinstance(data.get("text"), str):
            pending.append(data["text"][:64_000])
            continue
        if pending:
            parts.append(redact_private_links("".join(pending))[:1000])
            pending.clear()
        if kind == "at":
            target = _integer(data.get("qq"))
            if target and target > 0 and target not in mentioned:
                mentioned.append(target)
        elif kind == "reply":
            reply_id = _message_id(data.get("id"))
        elif kind in labels:
            parts.append("[" + labels[kind] + "]")
        elif card_count < 3 and (card := parse_share_card(segment)) is not None:
            remaining = 1000 - sum(len(part) + 1 for part in parts)
            if remaining >= 150:
                parts.append(render_share_cards((card,), max_chars=min(450, remaining)))
                card_count += 1
    if pending:
        parts.append(redact_private_links("".join(pending))[:1000])
    return redact_private_links(" ".join(parts).strip())[:1000], mentioned[:20], reply_id


class GroupHistoryClient:
    def __init__(self, settings, db, *, napcat=None, clock=time.time, archive=None, hidden=None, blacklist=None):
        self.settings, self.db, self.clock = settings, db, clock
        self.napcat = napcat or NapCatClient(settings)
        self.archive = archive
        self.hidden = hidden
        self.blacklist = blacklist

    @property
    def configured(self):
        return bool(self.settings.group_context_enabled and self.settings.napcat_http_url
                    and self.settings.onebot_access_token.get_secret_value())

    def _after_member_resets(self, scope, messages):
        """Do not re-import forgotten turns from QQ, including the bot's direct replies."""
        conn = self.db.connect()
        try:
            hidden = withdrawn(conn, scope.key, (r["message_id"] for r in messages))
            markers = {int(key.rsplit(":", 1)[1]): json.loads(value) for key, value in conn.execute(
                "SELECT key,value FROM state WHERE namespace='group_member_reset' AND key LIKE ?",
                (scope.key + ":%",))}
        finally:
            conn.close()
        positions = {m["message_id"]: i for i, m in enumerate(messages)}

        def forgotten(member, i, stamp):
            marker = markers.get(member)
            if not marker:
                return False
            pos = positions.get(marker["message_id"])
            return i <= pos if pos is not None else stamp <= marker["at"]

        blocked = set()
        if self.blacklist and self.db.get_state("features", "blacklist", True):
            blocked = {r["user_id"] for r in self.blacklist.entries(scope.target_id)}
        for i, message in enumerate(messages):
            command = split_command(message["text"])[0]
            if (message["speaker_id"] in blocked or command in {"reset", "清空记忆", "memory"}
                    or (self.hidden and self.hidden(scope.target_id, message))
                    or forgotten(message["speaker_id"], i, message["time"])):
                hidden.add(message["message_id"])
            elif message["role"] == "assistant" and any(
                    forgotten(uid, i, message["time"]) for uid in message["mentioned_speaker_ids"]):
                hidden.add(message["message_id"])
        return [m for m in messages if m["message_id"] not in hidden and not (
            m["role"] == "assistant" and m["reply_to_message_id"] in hidden)]

    async def fetch(self, scope, *, message_id=None, message_time=None, include_posts=False):
        if scope.kind != "group" or scope.bot_id != self.settings.bot_qq or not scope.key:
            raise ValueError("A current-bot group scope is required")
        if not self.configured:
            return GroupContext(scope.key)
        neronet = getattr(self.settings, "qq_protocol_backend", "napcat") == "neronet"
        limit = self.settings.group_context_messages
        parameters = {"group_id": str(scope.target_id), "count": limit + 1, "reverse_order": True}
        if not neronet:
            parameters.update(disable_get_url=True, parse_mult_msg=False, quick_reply=True)
        current_id = _message_id(message_id)
        anchor = "message_id" if neronet else "message_seq"
        if current_id and (not neronet or 0 < int(current_id) <= 2_147_483_647):
            parameters[anchor] = int(current_id) if neronet else current_id
        started = time.monotonic()
        try:
            async with asyncio.timeout(8):
                try:
                    data = await self.napcat.call("get_group_msg_history", parameters)
                except SendRejected:
                    if anchor not in parameters:
                        raise
                    parameters.pop(anchor)
                    data = await self.napcat.call("get_group_msg_history", parameters)
            raw = data.get("messages") if isinstance(data, dict) else None
            if not isinstance(raw, list):
                raise ValueError("Invalid group history response")
            cutoff = _timestamp(message_time) or self.clock()
            posts = [] if include_posts else None
            image_messages = []
            expanded = {}
            messages, recent_images = self._parse_with_images(
                scope, raw, current_id, cutoff, posts=posts, image_messages=image_messages, expanded=expanded,
                unanchored_neronet=neronet and anchor not in parameters,
            )
            oldest_live = min((m["time"] for m in messages if m.get("time")), default=cutoff)
            earlier_summary = self.archive.get_summary(scope.target_id, before_at=oldest_live) if self.archive is not None else ""
            return GroupContext(scope.key, tuple(messages), as_of=cutoff,
                                verify_earlier=self.verify_earlier if neronet else None,
                                recent_images=recent_images, image_messages=tuple(image_messages),
                                earlier_summary=earlier_summary, recent_posts=tuple(posts or ()), expanded=expanded)
        except (TimeoutError, httpx.HTTPError, SendRejected, ValueError, TypeError, KeyError):
            cutoff = _timestamp(message_time) or self.clock()
            earlier_summary = self.archive.get_summary(scope.target_id, before_at=cutoff) if self.archive is not None else ""
            return GroupContext(scope.key, note="本群近期消息暂时无法读取，本轮使用此前保存的群聊问答。",
                                as_of=cutoff, earlier_summary=earlier_summary)
        finally:
            observe("group_history", time.monotonic() - started)

    async def verify_earlier(self, scope, sender, history, page, at, allowed):
        """Corroborate same-day legacy answers without importing additional QQ discussion.

        Old versions wrote answers before sending and did not have receipts. Only
        the exact same author -> incoming ID -> bot reply -> body can prove one.
        The returned history is for selection only, never written back to the DB.
        """
        if (not self.configured or self.settings.qq_protocol_backend != "neronet"
                or scope.kind != "group" or scope.bot_id != self.settings.bot_qq or not page):
            return history
        zone = ZoneInfo(self.settings.timezone)
        start = datetime.fromtimestamp(at,zone).replace(hour=0,minute=0,second=0,microsecond=0).timestamp()
        oldest = min((m["time"] for m in page if _timestamp(m.get("time"))), default=start)
        pending = {}
        for i, (user, answer) in enumerate(pairwise(history),1):
            mid, stamp = _message_id(user.get("message_id")), _timestamp(user.get("time"))
            if (user.get("role") != "user" or answer.get("role") != "assistant" or not mid
                    or not 0 < int(mid) <= 2_147_483_647 or not stamp or not start <= stamp < oldest
                    or answer.get("message_id") or answer.get("incomplete") or answer.get("identity")
                    or answer.get("reply_to_speaker_id") != sender or has_image(user)
                    or not 0 < len(answer.get("content","").strip()) < 1000
                    or GroupLine.stored_user(user).speaker != sender):
                continue
            pending[mid] = (i,stamp,answer["content"].strip())
        if not pending:
            return history
        result = list(history)
        try:
            async with asyncio.timeout(4):
                for _ in range(2):
                    if not pending or (allowed and not allowed()):
                        break
                    newest = max(stamp for _,stamp,_ in pending.values())
                    anchor = min((mid for mid,(_,stamp,_) in pending.items() if newest-stamp <= 180),
                                 key=lambda m:pending[m][1])
                    data = await self.napcat.call("get_group_msg_history", {
                        "group_id":str(scope.target_id),"message_id":int(anchor),"count":12,"reverse_order":False})
                    rows = data.get("messages") if isinstance(data,dict) else None
                    if not isinstance(rows,list) or (allowed and not allowed()):
                        break
                    matches = _verified_answers(scope,sender,rows[:12],pending,start,at)
                    for mid, receipt in matches.items():
                        index = pending.pop(mid)[0]
                        result[index] = {**history[index],"message_id":receipt}
                    pending.pop(anchor,None)
        except (TimeoutError, httpx.HTTPError, SendRejected, ValueError, TypeError, KeyError):
            pass
        return result

    def _parse(self, scope, raw, current_id, cutoff_time, *, unanchored_neronet=False):
        return self._parse_with_images(
            scope, raw, current_id, cutoff_time, unanchored_neronet=unanchored_neronet
        )[0]

    def _parse_with_images(self, scope, raw, current_id, cutoff_time, *, unanchored_neronet=False, posts=None, image_messages=None, expanded=None):
        post_segments = {}
        candidates = []
        seen = set()
        image_refs_by_id: dict[str, tuple] = {}
        # Count is also checked locally when a backend ignores the requested limit.
        for message in raw[-201:]:
            if not _same_scope(message, scope):
                continue
            identifier = _message_id(message.get("message_id"))
            sender = message.get("sender")
            speaker_id = _integer(sender.get("user_id")) if isinstance(sender, dict) else None
            stamp = _timestamp(message.get("time"))
            if not identifier or identifier in seen or not speaker_id or speaker_id <= 0 or stamp is None:
                continue
            if "user_id" in message and _integer(message["user_id"]) != speaker_id:
                continue
            seen.add(identifier)
            raw_segments = _segments(message.get("message"))
            if posts is not None:
                post_segments[identifier] = raw_segments
            text, mentioned, reply_id = _text(raw_segments)
            from packages.core.chat_runtime import PROGRESS_TEXT
            if speaker_id == scope.bot_id and text.strip() == PROGRESS_TEXT:
                continue
            image_refs = tuple(
                ref for ref in extract_media(raw_segments, include_market=True) if ref.kind == "image"
            )
            ephemeral = any(_segment(seg)[1].get("type") == "flash" for seg in raw_segments)
            if image_refs and not ephemeral:
                image_refs_by_id[identifier] = image_refs
            name = sender.get("card") or sender.get("nickname") or str(speaker_id)
            candidates.append({"message_id": identifier, "time": stamp, "speaker_id": speaker_id,
                               "speaker_name": str(name)[:100], "role": "assistant" if speaker_id == scope.bot_id else "user",
                               "text": text, "mentioned_speaker_ids": mentioned, "reply_to_message_id": reply_id,
                               "sequence": _integer(message.get("real_seq")) or 0})
            if not ephemeral and any(_segment(seg)[0] == "forward" for seg in raw_segments):
                candidates[-1]["forward_attachment"] = True
        candidates.sort(key=lambda message: (message["time"], message["sequence"]))
        current_index = next((index for index, item in enumerate(candidates) if item["message_id"] == current_id), None)
        if current_index is not None:
            candidates = candidates[:current_index]
        elif unanchored_neronet:
            # This backend omits sequence metadata. An unanchored result can
            # include later messages with an identical whole-second timestamp.
            candidates = [item for item in candidates if int(item["time"]) < int(cutoff_time)]
        candidates = [item for item in candidates if item["time"] <= cutoff_time]
        reset = self.db.get_state("group_context_reset", scope.key, {})
        reset_index = next((index for index, item in enumerate(candidates)
                            if item["message_id"] == reset.get("message_id")), None)
        if reset_index is not None:
            candidates = candidates[reset_index + 1:]
        elif reset.get("at"):
            candidates = [item for item in candidates if item["time"] > reset["at"]]
        candidates = self._after_member_resets(scope, candidates)
        DeliveryLog.reconcile(self.db, scope, candidates)
        authors = {item["message_id"]: item["speaker_id"] for item in candidates}
        # Keep the scoped media index independent of the (much smaller) text budget.
        # Offsets count intervening turns even if their text does not fit in the prompt.
        window = candidates[-self.settings.group_context_messages:]
        if posts is not None:
            from .shared_posts import candidates
            for index, row in enumerate(window):
                if row["role"] == "user":
                    posts.extend(candidates(post_segments[row["message_id"]], row, index-len(window)))
        recent_images = tuple(
            {
                "message_id": item["message_id"],
                "time": item["time"],
                "speaker_id": item["speaker_id"],
                "speaker_name": item["speaker_name"],
                "text": item["text"][:160],
                "offset": i - len(window),
                "refs": image_refs_by_id[item["message_id"]],
            }
            for i, item in enumerate(window)
            if item["role"] == "user" and item["message_id"] in image_refs_by_id
        )
        if image_messages is not None and recent_images:
            # The text budget may cut a reply edge or hide its target. Keep this metadata
            # local to the image tools, with the same reset and scope checks as the page.
            image_messages.extend(
                {**row, "text": row["text"][:160], "offset": i - len(window)}
                for i, row in enumerate(window) if i >= len(window) - 40
            )
        retained = [row for row in window if row["text"] or row["mentioned_speaker_ids"] or row["reply_to_message_id"]]
        limits = group_refs.text_limits([len(m["text"]) for m in retained], self.settings.group_context_max_chars)
        for message, limit in zip(retained, limits, strict=True):
            if expanded is not None and limit < len(message["text"]):
                expanded[message["message_id"]] = message["text"]
            message["text"] = group_refs.clip(message["text"], limit)
            message.pop("sequence")
            message["reply_to_speaker_id"] = authors.get(message["reply_to_message_id"])
        return retained, recent_images


def _verified_answers(scope, sender, rows, pending, start, at):
    prompts, replies = {}, {}
    for row in rows:
        if not _same_scope(row, scope):
            continue
        mid = _message_id(row.get("message_id"))
        sent = _timestamp(row.get("time"))
        actor = row.get("sender")
        uid = _integer(actor.get("user_id")) if isinstance(actor,dict) else None
        if (not mid or not sent or not start <= sent <= at
                or ("user_id" in row and _integer(row["user_id"]) != uid)):
            continue
        if uid == sender and mid in pending:
            prompts[mid] = sent
        if uid == scope.bot_id:
            body, _, parent = _text(row.get("message"))
            if parent in pending and body == pending[parent][2] and abs(sent-pending[parent][1]) <= 300:
                replies.setdefault(parent,[]).append((mid,sent))
    return {parent: hits[0][0] for parent,hits in replies.items()
            if parent in prompts and len(hits)==1 and prompts[parent] <= hits[0][1]}
