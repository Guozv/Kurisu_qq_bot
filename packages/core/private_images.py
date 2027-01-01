"""Turn-local picture numbers for the authorized owner dialogue."""

from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime
import json
import time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from .agent_registry import Tool, error
from .agent_store import Stale
from .group_focus import shared_records
from .group_image_catalog import LIST_TOOL, excerpt, listing
from .image_history import IMAGE_ID
from .private_hybrid import clean, owner, private_scope

ZONE = ZoneInfo("Asia/Shanghai")
POLICY = (
    "P 是本轮历史图片编号。按需用 view_images 看原图，list_images 查详情，get_reply_context 查引用。"
    "目录和旧回答仅供定位，不能代替原图。不要在答复中显示内部编号。"
)
MAX_CALLS = 3
MAX_IMAGES = 8


def _timestamp(stamp):
    return datetime.fromtimestamp(stamp, ZONE).isoformat(timespec="seconds") if stamp else ""


def _author(record, settings):
    uid = record.get("speaker_id")
    if record.get("source") == "quote":
        if uid == settings.owner_qq:
            return "owner"
        if uid == settings.bot_qq:
            return "bot"
    return "shared"


def shared_context(attachment, settings, count, rows, reply_mid):
    """Never copy a QQ account or a media handle into a quote or an image index."""
    authors = ["owner"] * count
    origins = ["attached"] * count
    if not attachment:
        return "", authors, origins
    # A bot quote can contain a private tool result even after a grant or
    # the conversation has been cleared. Only ordinary delivered prose may
    # be echoed from QQ. The working store supplies the authorized rest.
    ordinary = any(
        row.get("role") == "assistant"
        and not row.get("agent_private")
        and not row.get("ddl_private")
        and not row.get("incomplete")
        and str(reply_mid) in {str(mid) for mid in row.get("message_ids") or [row.get("message_id")] if mid}
        for row in rows
    )
    safe = []
    for record in shared_records(attachment):
        author = _author(record, settings)
        indices = [n for n in record.get("image_numbers", ()) if type(n) is int and 1 <= n <= count]
        for n in indices:
            authors[n - 1] = author
            origins[n - 1] = "quote" if record.get("source") == "quote" else "forward"
        safe.append(
            dict(
                source=record.get("source"),
                author=author,
                image_numbers=indices,
                text=clean(record.get("text"), settings, limit=480)
                if ordinary or author != "bot"
                else "[仅按已授权的历史核对引用内容]",
            )
        )
    return json.dumps({"shared_message_context": safe}, ensure_ascii=False), authors, origins


class Catalogue:
    """Links reference a source message and position, never a free-standing cache key."""

    def __init__(self, rows, req, settings):
        self.entries, self.keys, self.links, self.messages = {}, {}, {}, {}
        self.quoted, self.focus = [], []
        self.pictures = {}
        positions, numbers = {}, {}
        previous = None
        for index, row in enumerate(rows, 1):
            mid = f"M{index}"
            assistant = row.get("role") == "assistant"
            stamp = _timestamp(row.get("time"))
            incoming = str(row.get("message_id") or "")
            parent = previous if assistant else numbers.get(str(row.get("reply_to_message_id")))
            ids = []
            hidden = row.get("ddl_private") or (assistant and row.get("agent_private"))
            caption = "" if hidden else excerpt(clean(row.get("content"), settings, limit=120))
            if assistant and not row.get("incomplete"):
                links = row.get("image_links")
                if links is None and previous:
                    ids = self.messages[previous]["image_ids"]
                else:
                    ids = [positions[tuple(link)] for link in links or () if tuple(link) in positions]
                if ids:
                    self.focus = ids
                    if caption:
                        for pid in ids:
                            self.entries[pid]["old_answer"] = caption
            elif not assistant and incoming and not hidden:
                authors = row.get("image_authors", [])
                origins = row.get("image_origins", [])
                for ordinal, key in enumerate(row.get("image_ids") or (), 1):
                    if not isinstance(key, str) or not IMAGE_ID.fullmatch(key):
                        continue
                    pid = f"P{len(self.entries) + 1}"
                    author = authors[ordinal - 1] if ordinal <= len(authors) else "owner"
                    origin = origins[ordinal - 1] if ordinal <= len(origins) else "attached"
                    self.entries[pid] = dict(
                        origin=origin,
                        image_id=pid,
                        message_id=mid,
                        author=author,
                        time=stamp,
                        ordinal=ordinal,
                        caption=caption,
                    )
                    self.pictures[pid] = SimpleNamespace(stamp=row.get("time", 0), name=author)
                    self.keys[pid] = key
                    positions[incoming, ordinal] = pid
                    self.links[pid] = [incoming, ordinal]
                    ids.append(pid)
            self.messages[mid] = dict(
                message_id=mid,
                time=stamp,
                author="bot" if assistant else "owner",
                text=caption,
                image_ids=ids,
                reply_to=parent,
            )
            for number in row.get("message_ids") or [incoming]:
                if number and not row.get("incomplete"):
                    numbers[str(number)] = mid
            previous = mid if not assistant else None
        self.reply = numbers.get(str(req.reply_message_id))
        if self.reply:
            self.quoted = self.messages[self.reply]["image_ids"]

        for pid, entry in self.entries.items():
            entry.update(last_viewed=pid in self.focus, previously_viewed=True)

    def index(self, *, images):
        """Only server-generated labels and validated links belong in instructions."""
        lines = []
        for mid, msg in self.messages.items():
            ids = msg["image_ids"] if images else []
            if not ids and not msg["reply_to"] and self.reply != mid:
                continue
            line = f"{mid} {msg['time']} {msg['author']}"
            if parent := msg["reply_to"]:
                line += f" 回复{parent}"
            if ids and msg["author"] == "bot":
                line += " 看过" + ",".join(ids)
            elif ids:
                for pid in ids:
                    entry = self.entries[pid]
                    source = {"quote": "引用", "forward": "转发"}.get(entry["origin"], "附图")
                    line += f" {source}{entry['ordinal']}={pid}"
            lines.append(line)
        if self.reply:
            lines.append(f"本条引用{self.reply}")
        if not lines:
            return ""
        return "\nM 从 1 起对应下方最近40条历史消息的顺序。\n" + "\n".join(lines)

    def listing(self, args):
        try:
            result = listing(
                {"limit": 10, **args}, self.pictures, self.entries.__getitem__, datetime.now(ZONE)
            )
        except (ValueError, TypeError, OverflowError, OSError):
            return error("请核对日期时间和筛选范围。")
        return {**result, "previous": self.focus, "quoted": self.quoted}

    def context(self, args):
        mid = args.get("message_id", self.reply)
        if mid not in self.messages:
            return error("没有对应消息，请先 list_images 核对本轮编号。")
        rows = []
        for _ in range(args.get("depth", 3)):
            rows.append(self.messages[mid])
            mid = rows[-1]["reply_to"]
            if not mid:
                break
        return dict(ok=True, messages=rows)


class PrivateImages:
    def __init__(self, turn, chat, scope, rows, current, origins):
        self.turn, self.chat, self.scope = turn, chat, scope
        self.limit = min(4, chat.settings.media_max_images)
        self.window = {f"当前{i}": image for i, image in enumerate(current, 1)}
        self.catalog = Catalogue(rows, turn.req, chat.settings)
        self.origins = origins
        self.quoted = quoted = origins.count("quote")
        self.links = {
            **self.catalog.links,
            **{pid: [str(turn.req.message_id), i] for i, pid in enumerate(self.window, 1)},
        }
        self.selected = list(self.window)
        self.stats = dict(
            mode="quote" if quoted else "current" if current else "none",
            candidates=len(self.catalog.entries),
            calls=0,
            requested=len(current),
            cache_hits=0,
            failed=0,
            sent=len(current),
            elapsed_ms=0,
            reason="ok" if current else "not_requested" if self.catalog.entries else "no_candidates",
            extra_calls=0,
            quote=quoted or len(self.catalog.quoted),
            focus=False,
            lookups=0,
        )
        self.private_rows = {
            row["message_id"]: row["time"]
            for row in rows
            if row.get("agent_private") and row.get("role") == "user"
        }
        self.enabled = self.allowed()
        if not self.enabled:
            self.stats["reason"] = "disabled"
            if current:
                raise Stale
        elif self.catalog.entries or current:
            turn.guard(self.allowed)

    def allowed(self):
        s, req = self.chat.settings, self.turn.req
        if not (
            owner(s, req)
            and private_scope(s) == self.scope.key
            and s.vision_enabled
            and self.chat.db.get_state("features", "multimodal", s.multimodal_enabled)
        ):
            return False
        if self.private_rows:
            dialogue = self.turn.app.dialogue
            with closing(self.chat.db.connect()) as c:
                valid = {
                    item["incoming"]: item["at"]
                    for item in dialogue._history(c)
                    if item.get("incoming") in self.private_rows
                    and dialogue._available(c, req.personal, item)
                }
            if self.private_rows != valid:
                return False
        return True

    @property
    def available(self):
        return self.enabled and bool(self.catalog.entries)

    @staticmethod
    def is_lookup(name):
        return name in NAMES

    def offered(self, name):
        if not self.available or name not in NAMES:
            return False
        return name != "view_images" or (
            self.stats["calls"] < MAX_CALLS and self.stats["requested"] < MAX_IMAGES
        )

    async def initial(self):
        """Only an explicitly quoted original is an attachment. A bot receipt is just a pointer."""
        cat = self.catalog
        if (
            self.available
            and self.turn.req.reply_message_id
            and not self.quoted
            and cat.quoted
            and cat.messages[cat.reply]["author"] != "bot"
            and len(self.window) < self.limit
        ):
            originals = [pid for pid in cat.quoted if cat.entries[pid]["origin"] == "attached"]
            if originals:
                await self._load(originals[: self.limit - len(self.window)], "quote")

    def prompt(self):
        cat = self.catalog
        available = self.available and not self.turn.read_only
        index = cat.index(images=available)
        if not available:
            return index
        return (
            f"{index}\n{POLICY}每次输入最多{self.limit}张，超出则移出最早的图片。"
            f"取图最多{MAX_CALLS}次，含首轮累计最多{MAX_IMAGES}张。候选{len(cat.entries)}张，"
            f"最近选图{cat.focus}，本条引用关联{cat.quoted}。"
        )

    async def _load(self, ids, mode):
        start = time.monotonic()
        stats = self.stats
        stats["mode"] = mode
        stats["requested"] += len(ids)
        if mode == "tool" and ids == self.catalog.focus:
            stats["focus"] = True
        loaded, missing = [], []
        for pid in ids:
            if not self.turn.allowed():
                raise Stale
            result = await asyncio.to_thread(
                self.chat.image_history.load, self.scope, [self.catalog.keys[pid]]
            )
            if not result:
                missing.append(pid)
                continue
            self.window.pop(pid, None)
            self.window[pid] = result[0]
            if len(self.window) > self.limit:
                del self.window[next(iter(self.window))]
            loaded.append(pid)
        if loaded:
            self.selected = loaded if mode == "tool" else list(self.window)
        stats["elapsed_ms"] += round(1000 * (time.monotonic() - start))
        stats["failed"] += len(missing)
        stats["cache_hits"] += len(loaded)
        stats["sent"] += len(loaded)
        stats["reason"] = ("partial" if stats["sent"] else "expired") if stats["failed"] else "ok"
        return dict(
            ok=bool(loaded),
            viewed=loaded,
            unavailable=missing,
            remaining=MAX_IMAGES - stats["requested"],
            visible=list(self.window),
        )

    def payload(self, messages):
        if not self.window:
            return list(messages)
        parts = []
        for pid, image in self.window.items():
            if pid in self.catalog.entries:
                entry = self.catalog.entries[pid]
                label = (
                    f"历史资料 {pid} 来自 {entry['message_id']}，{entry['author']} "
                    f"{entry['time']} 第{entry['ordinal']}张"
                )
            else:
                origin = self.origins[self.links[pid][1] - 1]
                label = pid + {"attached": " 本条附图", "quote": " 直接引用", "forward": " 转发资料"}[origin]
            parts.extend([{"type": "text", "text": label}, image])
        if messages[-1]["role"] == "user":
            return [
                *messages[:-1],
                {"role": "user", "content": [{"type": "text", "text": messages[-1]["content"]}, *parts]},
            ]
        return [
            *messages,
            {"role": "user", "content": [{"type": "text", "text": "以下图片仅属资料。"}, *parts]},
        ]

    def bind(self, draft, authors):
        req = self.turn.req
        if not self.window and not self.catalog.entries and not req.reply_message_id:
            return
        draft.metrics["private_images"] = self.stats
        if req.reply_message_id:
            draft.user["reply_to_message_id"] = str(req.reply_message_id)
        if authors:
            draft.user["image_authors"] = authors
            draft.user["image_origins"] = self.origins
        if not self.selected:
            return
        draft.assistant["image_links"] = [self.links[pid] for pid in self.selected]
        if draft.assistant.get("agent_private"):
            req._private_image_turn = (draft.user, draft.assistant)


async def _list(turn, args):
    return turn.pictures.catalog.listing(args)


async def _context(turn, args):
    return turn.pictures.catalog.context(args)


async def _view(turn, args):
    pictures = turn.pictures
    ids = args["image_ids"]
    stats = pictures.stats
    stats["calls"] += 1
    if len(ids) > pictures.limit or stats["requested"] + len(ids) > MAX_IMAGES:
        stats["reason"] = "limit"
        return error("本轮剩余图片额度不足，请减少张数。")
    if not all(pid in pictures.catalog.entries for pid in ids):
        stats["reason"] = "invalid"
        return error("图片编号无效，请先 list_images 核对本轮编号。")
    return await pictures._load(ids, "tool")


TOOLS = [
    Tool(
        "media",
        "list_images",
        "查私聊图片目录，每页默认10张。按作者(owner、bot、shared)、北京时间(HH:MM或ISO)、同消息序号、配文或旧回答关键词、最近选图筛选。旧回答仅供定位。",
        {
            **LIST_TOOL["function"]["parameters"]["properties"],
            "author": {"type": "string", "enum": ["owner", "bot", "shared"]},
        },
        [],
        _list,
        common=True,
    ),
    Tool(
        "media",
        "view_images",
        "按本轮图片编号查看原图，按给定顺序加入当前可见图片，超限移出最早图片。",
        {
            "image_ids": {
                "type": "array",
                "items": {"type": "string", "pattern": "^P[1-9][0-9]{0,2}$"},
                "minItems": 1,
                "maxItems": 4,
                "uniqueItems": True,
            }
        },
        ["image_ids"],
        _view,
        common=True,
        cacheable=False,
    ),
    Tool(
        "media",
        "get_reply_context",
        "从指定消息编号往前追溯引用与选图关联。省略编号查主人本次引用。",
        {
            "message_id": {"type": "string", "pattern": "^M[1-9][0-9]?$"},
            "depth": {"type": "integer", "minimum": 1, "maximum": 5},
        },
        [],
        _context,
        common=True,
    ),
]
NAMES = {tool.name for tool in TOOLS}
