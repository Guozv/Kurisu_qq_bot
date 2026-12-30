"""Bounded, metadata-only queries over one verified group page."""

from __future__ import annotations

import re
from datetime import datetime, time

from packages.core.memory_privacy import redact_privacy

TOOL_NAME = "get_group_images"
IMAGE_TOOL_NAMES = frozenset({TOOL_NAME, "view_images", "list_images", "get_reply_context"})
MAX_DEPTH = 5


def _schema(name, description, properties, required=()):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "strict": False,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": list(required),
                "additionalProperties": False,
            },
        },
    }


def _view(name):
    return _schema(
        name,
        "按本轮 P 编号查看群内原图，按发送顺序返回。一次最多四张，每轮最多三次取图、共八张。",
        {"image_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 4}},
        ["image_ids"],
    )


IMAGE_TOOL = _view(TOOL_NAME)
VIEW_TOOL = _view("view_images")
LIST_TOOL = _schema(
    "list_images",
    "筛选本群近期图片，仅返回目录。时间可用本地 HH:MM[:SS] 或 ISO 日期时间。关键词匹配配文和旧回答。",
    {
        "author": {"type": "string", "description": "如成员1，或群显示名"},
        "message_id": {"type": "string", "description": "本轮 M 编号"},
        "ordinal": {"type": "integer", "minimum": 1, "description": "原消息内第几张图，从 1 开始"},
        "start_time": {"type": "string"},
        "end_time": {"type": "string"},
        "keyword": {"type": "string"},
        "last_viewed": {"type": "boolean", "description": "当前提问者上次查看的图"},
        "previously_viewed": {"type": "boolean", "description": "机器人以前看过的图"},
        "offset": {"type": "integer", "minimum": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": 40},
    },
)
REPLY_TOOL = _schema(
    "get_reply_context",
    "沿本群消息的引用向上查找图文关系。省略消息编号时从当前引用查起。",
    {
        "message_id": {"type": "string", "description": "本轮 M 编号"},
        "depth": {"type": "integer", "minimum": 1, "maximum": MAX_DEPTH},
    },
)


def excerpt(text, limit=100):
    """Keep captions and old answers short. Never copy links or credentials into metadata."""
    text = str(text or "")[:2000]
    if re.search(
        r"base64|\[CQ:|password|token|secret|cookie|api[_ -]?key|验证码|密码|密钥|教务查询|私人查询|"
        r"[a-z0-9_-]{32,}|\S+@\S+\.\S+",
        text,
        re.I,
    ):
        return ""
    return redact_privacy(re.sub(r"https?://\S+", "", text, flags=re.I), limit=limit)


def reply_chain(rows, mid, depth=MAX_DEPTH):
    """Only follow earlier, same-page QQ edges. Stop at gaps and cycles."""
    visited = set()
    for _ in range(depth):
        if mid not in rows or mid in visited:
            break
        visited.add(mid)
        yield mid
        parent = str(rows[mid].get("reply_to_message_id") or "")
        if parent not in rows or rows[parent]["offset"] >= rows[mid]["offset"]:
            break
        mid = parent


def _timestamp(raw, now):
    if raw is None:
        return None
    dt = (
        datetime.combine(now.date(), time.fromisoformat(raw))
        if ":" in raw and len(raw) <= 8
        else datetime.fromisoformat(raw)
    )
    return (dt if dt.tzinfo else dt.replace(tzinfo=now.tzinfo)).timestamp()


def listing(args, pictures, describe, now):
    props = LIST_TOOL["function"]["parameters"]["properties"]
    if not isinstance(args, dict) or not args.keys() <= props.keys():
        raise ValueError
    for k, v in args.items():
        prop = props[k]
        if prop["type"] == "integer":
            if type(v) is not int or not prop["minimum"] <= v <= prop.get("maximum", 10000):
                raise ValueError
        elif prop["type"] == "boolean":
            if type(v) is not bool:
                raise ValueError
        elif not isinstance(v, str) or not 0 < len(v.strip()) <= 100:
            raise ValueError
    start = _timestamp(args.get("start_time"), now)
    end = _timestamp(args.get("end_time"), now)
    if start is not None and end is not None and start > end:
        raise ValueError
    offset, limit = args.get("offset", 0), args.get("limit", 20)
    keyword = args.get("keyword", "").casefold()
    matches = []
    for key, p in pictures.items():
        if start is not None and p.stamp < start or end is not None and p.stamp > end:
            continue
        row = describe(key)
        if any(
            row[k] != args[k]
            for k in ("ordinal", "message_id", "last_viewed", "previously_viewed")
            if k in args
        ):
            continue
        if "author" in args and args["author"] not in (row["author"], p.name):
            continue
        if keyword and not any(keyword in row.get(k, "").casefold() for k in ("caption", "old_answer")):
            continue
        matches.append(row)
    return {"ok": True, "total": len(matches), "images": matches[offset : offset + limit]}
