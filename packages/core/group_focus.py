"""Resolve the current reply chain before reading any group image originals."""

from __future__ import annotations

import json
from dataclasses import dataclass
from itertools import pairwise

from packages.core.group_context import GroupLine


def shared_records(context):
    if not context:
        return ()
    try:
        records = json.loads(context).get("shared_message_context")
    except (ValueError, TypeError, AttributeError):
        return ()
    return tuple(r for r in records[:8] if isinstance(r, dict)) if isinstance(records, list) else ()


def has_image(message):
    return bool(message.get("image_ids") or "[本轮附有" in str(message.get("content", "")))


@dataclass(frozen=True, repr=False)
class GroupFocus:
    anchors: tuple[str, ...]
    parent_id: str
    pictures: tuple[dict, ...]
    archive: GroupLine | None
    explicit: bool
    bot_reply: tuple[str, ...] = ()
    resolved: bool = False
    linked_id: str = ""


def receipt_parent(history, mid):
    """Resolve media only with a delivery receipt, never a guessed caption match."""
    if not mid:
        return None
    parents = [
        m
        for m, answer in pairwise(history)
        if m.get("role") == "user"
        and answer.get("role") == "assistant"
        and (mid == str(answer.get("message_id") or "") or mid in map(str, answer.get("message_ids", ())))
    ]
    return parents[0] if len(parents) == 1 else None


def _quoted_turn(history, users, recent, mid, attachment, bot_id):
    """Prefer a resolved quote and its actual parent to the last ambient speaker."""
    records = shared_records(attachment)
    quotes = [r["text"] for r in records if r.get("source") == "quote" and isinstance(r.get("text"), str)]
    target = next((r for r in recent if mid and str(r.get("message_id")) == mid), None)
    if target and target.get("text"):
        if not quotes or not target["text"].startswith(quotes[0]):
            quotes.append(target["text"])
        else:
            quotes[0] = target["text"]
    if not quotes:
        quotes = [r["text"] for r in records if isinstance(r.get("text"), str)]
    parent = str(target.get("reply_to_message_id") or "") if target else ""
    bot_quote = next(
        (r.get("text") for r in records if r.get("source") == "quote" and r.get("speaker_id") == bot_id),
        "",
    )
    if target:
        bot_quote = target.get("text", "") if target.get("speaker_id") == bot_id else ""
    bot_quote = bot_quote.strip() if isinstance(bot_quote, str) else ""
    speaker = (
        target.get("speaker_id")
        if target
        else next((r.get("speaker_id") for r in records if r.get("source") == "quote"), None)
    )
    receipt = receipt_parent(history, mid) if speaker in (None, bot_id) else None
    if receipt and not parent:
        parent = str(receipt.get("message_id") or "")
    linked_id = parent if speaker == bot_id or receipt else mid
    linked = [
        (m, r)
        for m, r in users
        if r.mid and r.mid == linked_id and (r.mid != mid or speaker in (None, r.speaker))
    ]
    linked = linked[0] if len(linked) == 1 else None
    if parent:
        original = next((r for r in recent if str(r.get("message_id")) == parent), None)
        if original and original.get("text"):
            quotes.append(original["text"])
    if linked:
        quotes.append(linked[1].text)
    if not quotes and attachment and not attachment.lstrip().startswith(("{", "[")):
        quotes.append(attachment[:500])
    bot_reply = ()
    if bot_quote:
        prompt = (
            linked[1].text
            if linked
            else next(
                (
                    r["text"]
                    for r in recent
                    if parent
                    and str(r.get("message_id")) == parent
                    and r.get("role") == "user"
                    and r.get("text")
                ),
                "",
            )
        )
        bot_reply = (prompt, bot_quote)
    return (
        tuple(dict.fromkeys(q for q in quotes if q)),
        parent,
        linked,
        bot_reply,
        bool(target or parent or linked),
    )


def group_focus(
    history, recent, question, reply_id, attachment, *, current_images, user_id, bot_id, active_history=None
):
    """Project only transport edges and receipts. The model resolves implicit references."""
    mid = str(reply_id) if reply_id is not None else ""
    if not mid and not attachment:
        # Legacy DeepSeek lookup authorization uses the speaker's own text if present,
        # or the public page for a new speaker. Never infer an image or topic from it.
        visible = [r for r in recent if r.get("role") == "user" and r.get("text")]
        own = [r for r in visible if r.get("speaker_id") == user_id]
        return GroupFocus(tuple(r["text"] for r in own or visible), "", (), None, False)
    users = [(m, GroupLine.stored_user(m)) for m in history if m.get("role") == "user"]
    anchors, parent, linked, bot_reply, resolved = _quoted_turn(
        history, users, recent, mid, attachment, bot_id
    )
    archive = linked[1] if linked and linked[1].mid == mid and not current_images else None
    linked_id = linked[1].mid if linked and linked[1].speaker == user_id and mid else ""
    return GroupFocus(anchors, parent, (), archive, True, bot_reply, resolved, linked_id)
