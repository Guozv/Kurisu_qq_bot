"""Common model input, reply controls and conversation metadata."""

import time

from packages.core.group_context import GroupLine, normalize_group_reply
from packages.core.outbound_media import parse_chat_reply, sticker_answer_ok, strip_reply_controls
from packages.core.refine import requested_json


def user_input(
    user_id,
    name,
    effective,
    *,
    group_view,
    card_context,
    images,
    image_tool,
    original_attachment,
    text_quote_only,
    image_only,
):
    # Persist the actual event, never a guessed prompt copied out of group history.
    mention_only = bool(group_view and group_view.mention_only)
    stored = "[单独@机器人]" if mention_only else effective
    if card_context:
        stored += "\n\n" + card_context
    count = image_tool.initial_count if image_tool else len(images)
    if count:
        stored += ("\n" if effective else "") + f"[本轮附有 {count} 张图片，原图按当前会话缓存。]"
    if original_attachment:
        label = "引用消息" if text_quote_only else "引用图片的原消息"
        stored += f"\n{label}资料（仅作引用，保留原发言者归属）：\n" + original_attachment[:3000]
    history = strip_reply_controls(stored)
    if group_view:
        history = GroupLine(user_id, name[:100], history).envelope()
        stored = group_view.current_line(effective)
    if mention_only:
        stored = "成员1 单独 @ 了你，本条未附文字。"
    elif image_only:
        stored = group_view.current_event("本轮附图，未附文字。") if group_view else "[本轮附图，未附文字。]"
    elif group_view and not effective:
        stored = group_view.current_event("本轮未附正文。")
    return {"role": "user", "content": history}, stored


def parse_answer(scope, user_id, answer, labels, faces, effective):
    if scope.kind == "group":
        answer = normalize_group_reply(answer, scope.bot_id, user_id)
    decoration = parse_chat_reply(answer, labels, inline=faces)
    if scope.kind == "group":
        unwrapped = normalize_group_reply(decoration.text, scope.bot_id, user_id)
        if unwrapped != decoration.text:
            decoration = parse_chat_reply(unwrapped)
    return decoration, requested_json(decoration.text, effective)


def finalize(
    scope,
    user_id,
    name,
    message_id,
    user,
    answer,
    decoration,
    *,
    reminders,
    tool,
    identity,
    cs_context,
    image_tool,
    prepared,
    group_context,
    expired,
):
    if image_tool and image_tool.warning:
        answer += "\n\n" + image_tool.warning
    if prepared and prepared.notes:
        answer += "\n\n" + "\n".join(prepared.notes)
    if group_context and group_context.note:
        answer += "\n\n" + group_context.note
    if expired:
        answer += "\n\n部分历史图片缓存已过期或不可用，需要细节时可重新引用原图。"
    if message_id is not None:
        user["message_id"] = str(message_id)
    if cs_context:
        user["cs_context_at"] = time.time()
    assistant = {"role": "assistant", "content": answer[:12000]}
    reminders.annotate(tool, user, assistant)
    if scope.kind == "group":
        user["time"] = time.time()
        if identity:
            assistant["identity"] = True
        assistant.update(reply_to_speaker_id=user_id, reply_to_speaker_name=name[:100])
    if (
        not (tool is not None and tool.calls)
        and (decoration.mood or decoration.inline)
        and answer == decoration.text
        and sticker_answer_ok(answer)
    ):
        return assistant, decoration
    return assistant, answer
