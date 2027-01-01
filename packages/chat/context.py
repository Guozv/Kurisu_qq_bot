"""Conversation history projection and inputs shared by both backends."""

from contextlib import closing
from dataclasses import dataclass
import time
import json
import re
from packages.core.group_focus import group_focus
from packages.core.group_view import live_window
from packages.core.search_evidence import CURRENT_TIME, VOLATILE, history_projection
from packages.core.agent_dialogue import recent_messages
from packages.chat.reminders import ReminderContext


@dataclass(repr=False, kw_only=True)
class ModelContext:
    scope: object
    user_id: int
    name: str
    effective: str
    attachments: object
    prepared: object
    images: object
    transcript: str
    text_quote_only: bool
    group_images: bool
    image_only: bool
    attachment_context: str
    message_id: object
    group_context: object
    sticker_labels: object
    inline_faces: bool
    reply_message_id: object
    authorize_tools: object
    defer_commit: bool
    row: object
    summary: str
    history: list
    view: list
    focus: object
    recent: object
    active: object
    recall: bool
    fresh: bool
    display_sources: bool
    group_view: object
    rendered_history: list
    missing_history: bool
    available_images: tuple
    image_question: bool
    cs_context: str
    coverage: object
    names: list
    media_policy: str
    auto_reply: bool
    card_context: str
    owner_text: str
    image_tool: object
    original_attachment: object
    reminder_context: ReminderContext
    post_tool: object = None


def load_history(
    chat, scope, user_id, message_id, effective, group_context, reply_message_id, attachment_context, images,
    *, autonomous=False,
):
    with closing(chat.db.connect()) as conn:
        row = conn.execute("SELECT * FROM conversations WHERE scope=?", (scope.key,)).fetchone()
    summary = row["summary"] if row else ""
    history = json.loads(row["messages"]) if row else []
    if scope.kind == "private":
        # Personal context must be reauthorized from its own versioned store on each turn.
        history = [m for m in history if not m.get("agent_private")]
        if chat._owner_agent(scope, user_id):
            history = recent_messages(history, message_id)
            if autonomous:
                # Only trusted tool results may restore a private reminder.
                view = [
                    {**m, "content": "[先前私人提醒已隐藏]"} if m.get("ddl_private") else m
                    for m in history
                ]
                return row, summary, history, False, False, view, None, (), history
    recall = scope.kind == "private" and bool(re.search(r"(?:复述|回忆|当时|上次).{0,15}(?:说|回答|提到)|只问当时", effective))
    recall = recall and not CURRENT_TIME.search(effective)
    fresh = scope.kind == "private" and bool(VOLATILE.search(effective) and not recall)
    view = history_projection(history, recall=recall, fresh=fresh)
    if scope.kind == "private" and not fresh:
        view = [
            original if (original.get("evidence_meta") or {}).get("freshness") == "historical" else projected
            for original, projected in zip(history, view, strict=True)
        ]
    focus = None
    recent = group_context.messages if group_context else ()
    active = history
    if scope.kind == "group":
        archive = recent
        active, recent = live_window(
            history, recent, time.time(), row["updated_at"] if row else 0,
            as_of=group_context.as_of if group_context else None,
        )
        lookup = archive if reply_message_id is not None or attachment_context else recent
        focus = group_focus(
            history,
            lookup,
            effective,
            reply_message_id,
            attachment_context,
            current_images=bool(images),
            user_id=user_id,
            bot_id=scope.bot_id,
            active_history=active,
        )
        if focus.resolved:
            recent = archive
    return row, summary, history, recall, fresh, view, focus, recent, active
