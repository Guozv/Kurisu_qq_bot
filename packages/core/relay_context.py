"""Transient, same-group context for an already selected screenshot. No persistence or model calls."""

from __future__ import annotations

import asyncio
import re
import unicodedata

from .group_history import _timestamp
from .group_memory_store import _terms
from .memory_privacy import redact_privacy
from .message_images import _integer, _message_id, _segment, _segments
from .relay_capture import _COMMAND, _Skip, _clean, _sender, _sensitive, _standalone
from .relay_topics import eligible

_LINK = re.compile(r"(?i)://|www\.|[a-z0-9-]+\.[a-z]{2,}\b|[a-z0-9-]+\.(?:com|cn|net|org|io)|@")
_CAPTION = re.compile(
    r"截图|如图|这[张幅]?图|图[中上里]|看[下看]?这[个张]|看图|配图|发[个张]图|聊天记录|上图|下图"
)
_SHIFT = re.compile(r"换个话题|另外问|无关|借楼|跑题|题外话|顺便问|先不说|私聊|私信|私下")
_WINDOW = 120
# A two-character match is sufficient only for an explicit subject in a verified reply.
_TOPIC = re.compile(r"重置|额度|限额|用量|配额|判决|裁定|原告|被告|诽谤|侵权|维权|诉讼|tibo", re.I)


def _reply(parts):
    refs = [_message_id(data.get("id")) for kind, data in parts if kind == "reply"]
    if not refs:
        return ""
    return refs[0] if len(refs) == 1 else None


def _plain(parts, capture, ids, names):
    if any(kind not in ("text", "reply", "at") for kind, _ in parts):
        return ""
    if any(kind == "at" for kind, _ in parts) and not _reply(parts):
        return ""
    text = "".join(
        data["text"] for kind, data in parts if kind == "text" and isinstance(data.get("text"), str)
    )
    if len(text) > 350:
        return ""
    text = unicodedata.normalize("NFKC", _clean(text)).strip()
    if (
        not text
        or _COMMAND.search(text)
        or _LINK.search(text)
        or _SHIFT.search(text)
        or _sensitive(text, capture.settings)
    ):
        return ""
    text = redact_privacy(text, known_ids=ids)
    if names:
        text = names.sub("某群友", text)
    return text if any(ch.isalnum() for ch in text) else ""


def _select(capture, item, rows, rule=None):
    excluded = set((rule or {}).get("exclude", []))
    blocked = [w.casefold() for w in (rule or {}).get("blocked", [])]
    gid, uid, mid = int(item["gid"]), int(item["uid"]), item["mid"]
    # Each blacklist check may open a SQLite connection. Keep this work off the QQ loop.
    for key, row in list(rows.items()):
        try:
            capture.check_sender(gid, _sender(row))
        except _Skip:
            del rows[key]
    if mid not in rows:
        return None
    anchor = rows[mid]
    at = _timestamp(anchor["time"])
    parts = {key: [_segment(s) for s in _segments(row.get("message"))] for key, row in rows.items()}
    images, _ = _standalone(anchor.get("message")) or (None, False)
    if (
        not images
        or len(images) != sum(len(n["images"]) for n in item["nodes"])
        or _segment(images[0])[0] != "image"
    ):
        return None
    ids = {gid, capture.settings.bot_qq, capture.settings.owner_qq}
    names = {item.get("name", "")}
    for row in rows.values():
        ids.add(_sender(row))
        sender = row.get("sender")
        if isinstance(sender, dict):
            names.update(n for n in (sender.get("card"), sender.get("nickname")) if isinstance(n, str))
    names = sorted(
        {unicodedata.normalize("NFKC", n.strip()) for n in names if n.strip()}, key=len, reverse=True
    )

    # Replace names in one pass so an alias cannot itself match a shorter
    # display name (for example, a participant named “群友”).
    names = re.compile("|".join(map(re.escape, names))) if names else None

    # Same-second messages only have a reliable ordering with a sequence or an explicit reply edge.
    def position(key):
        row = rows[key]
        return _timestamp(row["time"]), _integer(row.get("real_seq") or row.get("message_seq")) or 0

    ordered = sorted(rows, key=position)
    index = ordered.index(mid)
    valid = {}
    for key in ordered:
        body = parts[key]
        if key == mid or not 1 <= len(body) <= 12 or _reply(body) is None:
            continue
        if str(_sender(rows[key])) in excluded:
            continue
        raw = "".join(str(d.get("text", "")) for k, d in body if k == "text")
        if any(word in raw.casefold() for word in blocked):
            continue
        text = _plain(body, capture, ids, names)
        if text and not any(word in text.casefold() for word in blocked):
            valid[key] = text

    picked = {}
    parent = _reply(parts[mid])
    for _ in range(2):
        if parent not in valid or parent in picked or position(parent) > position(mid):
            break
        picked[parent] = "before"
        parent = _reply(parts[parent])

    # Adjacency alone does not make somebody's conversation part of a screenshot.
    for step, side in ((-1, "before"), (1, "after")):
        pos = index + step
        if not 0 <= pos < len(ordered):
            continue
        key = ordered[pos]
        if (
            key in valid
            and not _reply(parts[key])
            and _sender(rows[key]) == uid
            and abs(position(key)[0] - at) <= 20
            and position(key) != position(mid)
            and _CAPTION.search(valid[key])
        ):
            picked[key] = side

    frontier = {mid, *picked}
    for _ in range(2):
        replies = {
            key
            for key in valid
            if key not in picked
            and _reply(parts[key]) in frontier
            and position(key) >= position(mid)
            and position(key) >= position(_reply(parts[key]))
        }
        for key in ordered:
            if key in replies:
                picked[key] = "after"
        frontier = replies
    # The sender may explain the screenshot immediately without quoting it.
    # Require independent support from an actual reply, never just proximity.
    direct = [key for key in picked if _reply(parts[key]) == mid]
    for reply in direct:
        subjects = set(_TOPIC.findall(valid[reply].casefold()))
        if not subjects:
            continue
        for base, step in ((mid, -1), (mid, 1), (reply, 1)):
            pos = ordered.index(base) + step
            if not 0 <= pos < len(ordered):
                continue
            key = ordered[pos]
            if (
                key in valid
                and key not in picked
                and not _reply(parts[key])
                and _sender(rows[key]) == _sender(rows[base])
                and position(key) != position(base)
                and abs(position(key)[0] - position(base)[0]) <= (30 if base == mid else 10)
                and subjects.intersection(_TOPIC.findall(valid[key].casefold()))
            ):
                picked[key] = "before" if pos < index else "after"

    # A non-quoted follow-up needs both an image reference and matching subject terms.
    terms = set().union(*(_terms(valid[k]) for k in picked)) - _terms("这张图截图如图看看这个图上图里")
    if terms:
        for key in ordered[index + 1 : index + 4]:
            if key in picked:
                continue
            if (
                key not in valid
                or _reply(parts[key])
                or position(key)[0] - at > 20
                or position(key) == position(mid)
            ):
                break
            if not _CAPTION.search(valid[key]) or len(_terms(valid[key]) & terms) < 2:
                break
            picked[key] = "after"

    if not picked:
        return None
    aliases = {uid: "群友 A"}
    result = {"author": aliases[uid], "before": [], "after": []}
    for key in ordered:
        if key not in picked or len(result[picked[key]]) >= 3:
            continue
        author = _sender(rows[key])
        speaker = aliases.setdefault(author, f"群友 {chr(65 + len(aliases))}")
        result[picked[key]].append(dict(speaker=speaker, text=valid[key], mid=key))
    return result


async def related(capture, item, allowed, *, rule=None):
    """Return only verified anonymous excerpts, or None if the anchor or consent is lost."""
    if item.get("kind") != "image" or not eligible(item) or not allowed():
        return None
    gid, uid, mid = int(item["gid"]), int(item["uid"]), _message_id(item["mid"])
    revision = capture._revision(gid)
    if not mid or revision is None:
        return None
    try:
        capture.check_sender(gid, uid)
    except _Skip:
        return None

    def current():
        return allowed() and capture._revision(gid) == revision

    neronet = capture.settings.qq_protocol_backend == "neronet"
    cursor = {"message_id": int(mid)} if neronet else {"message_seq": mid}
    requests = [(True, cursor), (False, cursor), (True, {})]
    if neronet and not 0 < int(mid) <= 2_147_483_647:
        requests = requests[-1:]
    rows = {}
    for reverse, anchor in requests:
        if not anchor and mid in rows:
            break
        if not current():
            return None
        params = dict(group_id=str(gid), count=24 if anchor else 50, reverse_order=reverse, **anchor)
        if not neronet:
            params.update(parse_mult_msg=False, disable_get_url=True, quick_reply=True)
        try:
            async with asyncio.timeout(5):
                data = await capture.napcat.call(
                    "get_group_msg_history", params, timeout=4, max_response_bytes=2 * 1024**2
                )
        except Exception:
            continue
        if not current():
            return None
        page = data.get("messages") if isinstance(data, dict) else None
        if not isinstance(page, list):
            continue
        for row in page[: params["count"]]:
            if not capture._same_group(row, gid):
                continue
            key = _message_id(row.get("message_id"))
            stamp = _timestamp(row.get("time"))
            sender = _sender(row)
            if not key or not stamp or abs(stamp - item["at"]) > _WINDOW:
                continue
            if key == mid and (uid != sender or abs(stamp - item["at"]) > 1):
                return None
            if key in rows and (_sender(rows[key]) != sender or _timestamp(rows[key]["time"]) != stamp):
                return None
            rows[key] = row

    if mid not in rows or not current():
        return None
    result = await asyncio.to_thread(_select, capture, item, rows, rule)
    return result if current() else None
