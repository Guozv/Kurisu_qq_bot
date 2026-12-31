"""Render a bounded group timeline without attributing past lines to a new request."""

from datetime import datetime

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
    timeline_items: list[tuple[bool, str]] = []
    quoted_line = ""
    direct_bot_reply = ""

    for m in raw_recent:
        text = m.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        uid = m.get("speaker_id")
        is_bot = m.get("role") == "assistant" or uid == scope.bot_id
        target = m.get("reply_to_speaker_id")
        mid = str(m.get("message_id") or "")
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
            if image_only and is_bot and target == user_id:
                direct_bot_reply = row_obj.text[:1000]
        if mid:
            seen_mids.add(mid)
        seen_pairs.add((row_obj.speaker, row_obj.text))
        prefix = _format_stamp(m.get("time"), now.tzinfo)
        rendered = prefix + group_view.line(row_obj, 500) + (" (本轮直接引用)" if is_quoted else "")
        timeline_items.append((is_quoted, rendered))

    earlier_items: list[str] = []
    previous = None
    for m in history_projection(history)[-16:]:
        role = m.get("role")
        if role == "user":
            row_obj = GroupLine.stored_user(m)
            previous = row_obj.speaker
            if has_image(m):
                continue
            group_view.remember(row_obj)
        elif role == "assistant" and not m.get("identity"):
            target = m.get("reply_to_speaker_id") or previous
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
        earlier_items.append(prefix + group_view.line(row_obj, 400))
    earlier_items = earlier_items[-12:]

    timeline_chars = sum(len(line) + 1 for _, line in timeline_items)
    while timeline_chars > max_chars and len(timeline_items) > 1:
        drop_idx = next((i for i, (q, _) in enumerate(timeline_items) if not q), None)
        if drop_idx is None:
            break
        _, removed = timeline_items.pop(drop_idx)
        timeline_chars -= len(removed) + 1

    remaining_chars = max(0, max_chars - timeline_chars)
    earlier_chars = sum(len(line) + 1 for line in earlier_items)
    while earlier_items and earlier_chars > remaining_chars:
        removed = earlier_items.pop(0)
        earlier_chars -= len(removed) + 1

    earlier_block = (
        "此前保存的群聊问答（仅作背景）\n" + "\n".join(earlier_items)
        if earlier_items
        else ""
    )
    timeline_block = (
        "近期群聊记录（按时间从早到晚，供联系上下文）\n" + "\n".join(line for _, line in timeline_items)
        if timeline_items
        else ""
    )
    quoted_block = (
        f"本轮成员1直接引用的消息：\n{quoted_line}"
        if (quoted_line and not attachment_context)
        else ""
    )
    return earlier_block, timeline_block, quoted_block, direct_bot_reply
