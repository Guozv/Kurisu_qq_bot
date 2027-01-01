"""Render a bounded group timeline without attributing past lines to a new request."""

from datetime import datetime

from packages.core import group_refs
from packages.core.group_view import quoted
from packages.core.memory_privacy import redact_private_links
from packages.core.group_context import GroupLine, normalize_group_reply
from packages.core.group_focus import has_image
from packages.core.search_evidence import history_projection


def _format_stamp(stamp, tzinfo) -> str:
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and stamp > 0:
        ts = stamp / 1000 if stamp >= 1_000_000_000_000 else stamp
        return f"[{datetime.fromtimestamp(ts, tz=tzinfo).strftime('%H:%M')}] "
    return ""


def build_group_timeline(
    scope,
    group_view,
    group_context,
    history,
    reply_message_id,
    user_id,
    now,
    *,
    attachment_context: str = "",
    image_only: bool = False,
    max_chars: int = 8000,
):
    raw_recent = tuple(group_context.messages) if group_context and group_context.messages else ()
    reply_mid = str(reply_message_id) if reply_message_id is not None else ""
    seen_mids: set[str] = set()
    seen_pairs: set[tuple[object, str]] = set()
    if not group_view.handles:
        group_view.bind(group_context, group_view.mentions, reply_message_id)
    labels = group_view.handles
    sources = []
    parents = {}
    quoted_line = ""
    direct_bot_reply = ""

    for m in raw_recent:
        text = m.get("text")
        if not isinstance(text, str):
            continue
        if not text.strip():
            if not m.get("mentioned_speaker_ids") and not m.get("reply_to_message_id"):
                continue
            text = "[未附正文]"
        uid = m.get("speaker_id")
        is_bot = m.get("role") == "assistant" or uid == scope.bot_id
        target = group_refs.target(m, group_context)
        mid = str(m.get("message_id") or "")
        if mid and mid in seen_mids:
            continue
        if is_bot:
            clean_text = normalize_group_reply(text, scope.bot_id, target).strip()
            if not clean_text:
                continue
            row_obj = GroupLine(scope.bot_id, "", clean_text, target, mid, True)
        else:
            mentions = tuple(m.get("mentioned_speaker_ids") or ())
            row_obj = GroupLine(
                uid,
                str(m.get("speaker_name") or ""),
                text.strip(),
                target,
                mid,
                False,
                mentions,
            )
            group_view.remember(row_obj)
        is_quoted = bool(reply_mid and mid == reply_mid)
        if is_quoted:
            quoted_line = group_view.line(row_obj, 1000)
            if (image_only and uid == scope.bot_id and target == user_id
                    and parents.get(str(m.get("reply_to_message_id"))) == user_id):
                direct_bot_reply = redact_private_links(row_obj.text)[:1000]
        if not is_bot and mid:
            parents[mid] = uid
        if mid:
            seen_mids.add(mid)
        seen_pairs.add((row_obj.speaker, row_obj.text))
        key = labels.get(mid)
        prefix = (key + " " if key else "") + _format_stamp(m.get("time"), now.tzinfo)
        if parent := m.get("reply_to_message_id"):
            prefix += "回复" + labels.get(str(parent), "未列消息") + " "
        prefix += group_view.attribution(row_obj)
        suffix = " (本轮直接引用)" if is_quoted else ""
        source = redact_private_links(row_obj.text)
        if is_quoted and direct_bot_reply:
            source = "[正文见下方机器人原话]"
        elif key and (full := getattr(group_context, "expanded", {}).get(mid)):
            group_view.original_lines[key] = prefix + quoted(redact_private_links(full)[:1000]) + suffix
        sources.append((key, prefix, source, suffix))

    # Reserve speaker/edge metadata first. A long recent message must not erase
    # someone else's earlier turn. Shorten only the text and mark each omission.
    available = max_chars - sum(len(prefix) + len(suffix) + 3 for _, prefix, _, suffix in sources)
    limits = group_refs.text_limits([len(quoted(text)) - 2 for _, _, text, _ in sources], available)
    timeline_items = []
    for (key, prefix, source, suffix), limit in zip(sources, limits, strict=True):
        text = group_refs.clip(source, limit)
        length = len(quoted(text)) - 2
        while length > limit:
            text = group_refs.clip(source, len(text) * limit // length)
            length = len(quoted(text)) - 2
        if key and text != source and key not in group_view.original_lines:
            group_view.original_lines[key] = prefix + quoted(source) + suffix
        timeline_items.append(prefix + quoted(text) + suffix)

    earlier_items = []
    previous = None
    image_source = False
    for m in history_projection(history)[-16:]:
        role = m.get("role")
        if role == "user":
            row_obj = GroupLine.stored_user(m)
            previous = row_obj.speaker
            image_source = has_image(m)
            if image_source:
                continue
        elif role == "assistant" and not (m.get("identity") or m.get("incomplete")):
            target = group_refs.target(m, group_context) or previous
            if not previous or (image_source and (
                previous != user_id or target != user_id or not m.get("message_id")
            )):
                continue
            clean_text = normalize_group_reply(str(m.get("content") or ""), scope.bot_id, target).strip()
            if not clean_text:
                continue
            row_obj = GroupLine(scope.bot_id, "", clean_text, target, str(m.get("message_id") or ""), True)
        else:
            continue
        if not row_obj.text:
            continue
        if row_obj.mid and row_obj.mid in seen_mids:
            continue
        if (row_obj.speaker, row_obj.text) in seen_pairs:
            continue
        if row_obj.mid:
            seen_mids.add(row_obj.mid)
        seen_pairs.add((row_obj.speaker, row_obj.text))
        prefix = _format_stamp(m.get("time"), now.tzinfo)
        earlier_items.append((row_obj, prefix + group_view.line(row_obj, 400)))
    earlier_items = earlier_items[-12:]

    timeline_chars = sum(len(line) + 1 for line in timeline_items)
    remaining_chars = max(0, max_chars - timeline_chars)
    earlier_chars = sum(len(line) + 1 for _, line in earlier_items)
    while earlier_items and earlier_chars > remaining_chars:
        _, removed = earlier_items.pop(0)
        earlier_chars -= len(removed) + 1

    current_names = group_view.names.copy()
    for row, _ in earlier_items:
        if not row.reply:
            group_view.remember(row)
    group_view.names.update(current_names)
    earlier_block = (
        "此前保存的群聊问答（仅作背景）\n" + "\n".join(line for _, line in earlier_items)
        if earlier_items
        else ""
    )
    timeline_block = (
        "近期群聊记录（按时间从早到晚，供联系上下文）\n" + "\n".join(timeline_items)
        if timeline_items
        else ""
    )
    quoted_block = (
        f"本轮成员1直接引用的消息：{labels[reply_mid]}" if quoted_line and reply_mid in labels and not attachment_context else
        f"本轮成员1直接引用的消息：\n{quoted_line}"
        if (quoted_line and not attachment_context)
        else ""
    )
    return earlier_block, timeline_block, quoted_block, direct_bot_reply
