"""Prepare QQ attachments and validate the source of each quoted image before use."""

import json
import re
import time
from contextlib import closing
from dataclasses import dataclass, replace

from packages.core import vision_diagnostics
from packages.core.competition import match_map_question
from packages.core.group_focus import receipt_parent, shared_records
from packages.core.media import MediaUnavailable, PreparedMedia
from packages.core.outbound_media import sticker_quote_ok


def _merge(base: PreparedMedia | None, extra: PreparedMedia | None) -> PreparedMedia | None:
    if extra is None or not extra.images:
        return base
    if base is None:
        return extra
    offset = len(base.images)
    return PreparedMedia(
        images=base.images + extra.images,
        transcript=base.transcript,
        notes=base.notes + extra.notes,
        text_quote_only=False,
        sticker_positions=base.sticker_positions + tuple(pos + offset for pos in extra.sticker_positions),
        image_ms=getattr(base, "image_ms", 0) + getattr(extra, "image_ms", 0),
    )


def _automatic_quote(resolved, refs):
    """Remap only images actually prepared, preserving the order of the quote."""
    try:
        data = json.loads(resolved.context)
    except (TypeError, ValueError):
        data = {}
    ref_to_num = {ref: idx + 1 for idx, ref in enumerate(refs)}
    for record in data.get("shared_message_context", []):
        nums = []
        for old_n in record.get("image_numbers", []):
            if 1 <= old_n <= len(resolved.refs):
                ref = resolved.refs[old_n - 1]
                mapped = ref_to_num.get(ref)
                if mapped and mapped not in nums:
                    nums.append(mapped)
        record["image_numbers"] = nums
    return json.dumps(data, ensure_ascii=False)


async def prepare_automatic(app, req, scope, *, prefetched=None, include_shared=True):
    """Only current and quoted media. ChatService selects recent images after the judge."""
    if not (
        app.settings.vision_enabled
        and app.db.get_state("features", "multimodal", app.settings.multimodal_enabled)
    ):
        return None, "", ()

    max_images = max(1, app.settings.media_max_images)

    if prefetched is not None:
        prepared, context, used_refs = prefetched
        seen_refs = list(used_refs)
    else:
        prepared, context = None, ""
        current_refs = tuple(ref for ref in req.attachments if ref.kind == "image")[:max_images]
        seen_refs = list(current_refs)
        if current_refs:
            try:
                prepared = await app.chat.media.prepare(scope, current_refs)
            except MediaUnavailable:
                prepared = None
                seen_refs.clear()

    if include_shared and (req.reply_message_id is not None or req.forward_ids):
        try:
            resolved = await app.message_images.resolve(
                scope,
                req.user_id,
                reply_message_id=req.reply_message_id,
                forward_ids=req.forward_ids,
            )
        except (MediaUnavailable, TimeoutError):
            resolved = None
        if resolved is not None:
            if not app._quote_allowed(scope, resolved.context):
                return None, "", ()
            resolved_images = tuple(ref for ref in resolved.refs if ref.kind == "image")
            existing_count = len(prepared.images) if prepared else 0
            room = max(0, max_images - existing_count)
            chosen = tuple(ref for ref in resolved_images if ref not in seen_refs)[:room]
            extra_prepared = None
            if chosen:
                try:
                    extra_prepared = await app.chat.media.prepare(scope, chosen)
                except MediaUnavailable:
                    extra_prepared = None
            if extra_prepared:
                if not app._quote_allowed(scope, resolved.context):
                    return None, "", ()
                seen_refs.extend(chosen)
            prepared = _merge(prepared, extra_prepared)
            if resolved.context:
                count = len(prepared.images) if prepared else 0
                context = _automatic_quote(resolved, seen_refs[:count])

    return prepared, context, tuple(seen_refs)


def has_image_receipt(app, req, scope):
    if not req.reply_message_id or req.forward_ids:
        return False
    if scope.kind == "private":
        return (
            req.user_id == app.settings.owner_qq
            and getattr(req, "_autonomous_revision", None) is not None
            and app.personal.dialogue.has_image_reply(req)
        )
    with closing(app.db.connect()) as c:
        row = c.execute("SELECT messages FROM conversations WHERE scope=?", (scope.key,)).fetchone()
    source = row and receipt_parent(json.loads(row[0]), str(req.reply_message_id))
    # The linked picture will still be checked against the group's current
    # reset markers and sender restrictions in GroupImageTool.select().
    return bool(app.group_history.configured and source and source.get("image_ids"))


def quote_allowed(app, scope, context):
    """A reply may predate the last reset, even when QQ still has the file."""
    if scope.kind != "group" or not context:
        return True
    for row in shared_records(context):
        if row.get("source") != "quote" or not row.get("image_numbers"):
            continue
        uid = row.get("speaker_id")
        if type(uid) is not int or uid <= 0 or app.blacklist.blocked(scope.target_id, uid):
            return False
        boundary = max(
            app.db.get_state("group_context_reset", scope.key, {}).get("at", 0),
            app.db.get_state("group_member_reset", f"{scope.key}:{uid}", {}).get("at", 0),
        )
        if boundary and (row.get("quoted_at") or 0) <= boundary:
            return False
    return True


async def prepare_request(app, req, scope, *, allow_api=False):
    enabled = app.db.get_state("features", "multimodal", app.settings.multimodal_enabled)
    text_quote = req.reply_message_id is not None and not (
        req.attachments or req.forward_ids or req.has_nonchat_segments
    )
    web_private = req.kind == "private" and app.web_private and not allow_api
    map_reply = req.kind == "group" and match_map_question(req.text, (req.quoted_text,))
    if (
        not req.attachments
        and not (enabled and app.settings.vision_enabled)
        and (req.has_quoted_share_card or req.forward_ids)
    ):
        resolved = await app.message_images.resolve(
            scope,
            req.user_id,
            reply_message_id=req.reply_message_id,
            forward_ids=req.forward_ids,
        )
        data = json.loads(resolved.context) if resolved.context else {}
        records = data.get("shared_message_context", [])
        if resolved.notes and not resolved.refs:
            raise MediaUnavailable("\n".join(resolved.notes))
        if any(record.get("share_cards") is True for record in records):
            for record in records:
                record["image_numbers"] = []
            return PreparedMedia(text_quote_only=True, notes=resolved.notes), json.dumps(
                data, ensure_ascii=False
            )
    if text_quote and (map_reply or not re.search(r"图|照片|截图|那张|这张", req.text)):
        if web_private and req.quoted_text:
            # Browser chat only receives the current user text, as before.
            return PreparedMedia(text_quote_only=sticker_quote_ok(req.quoted_text)), ""
        if not (enabled and app.settings.vision_enabled):
            return PreparedMedia(text_quote_only=sticker_quote_ok(req.quoted_text)), ""
    if not enabled:
        raise MediaUnavailable("图片和语音聊天功能已关闭。", reason="disabled")
    if web_private and not text_quote:
        raise MediaUnavailable("图片和语音目前通过模型 API 处理，请先发送 #web off 切换聊天通道。")
    refs, context, notes = req.attachments, "", ()
    text_quote_only = False
    if req.reply_message_id is not None or req.forward_ids:
        if not app.settings.vision_enabled:
            raise MediaUnavailable("图片理解功能已关闭。", reason="disabled")
        resolved = await app.message_images.resolve(
            scope, req.user_id, reply_message_id=req.reply_message_id, forward_ids=req.forward_ids
        )
        if resolved.notes and not resolved.refs and not req.attachments:
            if not getattr(resolved, "quote_rejected", False) and app._has_image_receipt(req, scope):
                # A confirmed local answer can refer to a photo even when
                # the transport can no longer expand the quoted message.
                return PreparedMedia(), ""
            raise MediaUnavailable("\n".join(resolved.notes))
        quote = getattr(resolved, "plain_quote", "")
        plain = text_quote and bool(quote) and not (resolved.refs or resolved.notes)
        text_quote_only = plain and sticker_quote_ok(quote)
        if web_private:
            if plain:
                return PreparedMedia(text_quote_only=text_quote_only), ""
            raise MediaUnavailable("图片和语音目前通过模型 API 处理，请先发送 #web off 切换聊天通道。")
        context, notes = resolved.context, resolved.notes
        if not app._quote_allowed(scope, context):
            raise MediaUnavailable("引用图片已不可用，请重新发图。", reason="blocked")
        extra = tuple(ref for ref in resolved.refs if ref not in refs)
        room = max(0, app.settings.media_max_images - sum(ref.kind == "image" for ref in refs))
        refs += extra[:room]
        if context:
            combined_images = [ref for ref in refs if ref.kind == "image"]
            numbers = {
                i + 1: combined_images.index(ref) + 1
                for i, ref in enumerate(resolved.refs)
                if ref in combined_images
            }
            data = json.loads(context)
            for record in data.get("shared_message_context", []):
                record["image_numbers"] = [
                    numbers[n] for n in record.get("image_numbers", []) if n in numbers
                ]
            context = json.dumps(data, ensure_ascii=False)
        if len(extra) > room:
            notes += ("本轮图片较多，先读取其中四张；其余图片可分次引用询问。",)
    prepared = await app.chat.media.prepare(scope, refs) if refs else PreparedMedia()
    if not app._quote_allowed(scope, context):
        raise MediaUnavailable("引用图片已不可用，请重新发图。", reason="blocked")
    return replace(prepared, notes=prepared.notes + notes, text_quote_only=text_quote_only), context


@dataclass(frozen=True, repr=False)
class TurnMedia:
    prepared: PreparedMedia | None
    context: str
    text: str
    intent_text: str


async def for_turn(
    app, req, scope, text, *, auto_reply, prefetched_media, forced_backend
) -> TurnMedia | str | None:
    """Silent skips return None. A direct attachment failure returns a user-facing explanation."""
    prepared, attachment_context = None, ""
    intent_text = text
    if auto_reply:
        if not app.db.get_state("features", "chat", app.settings.chat_enabled):
            return None
        prepared, attachment_context, _ = prefetched_media or (None, "", ())
        if (prepared or attachment_context) and (
            not app.settings.vision_enabled
            or not app.db.get_state("features", "multimodal", app.settings.multimodal_enabled)
            or not app._quote_allowed(scope, attachment_context)
        ):
            return None
        if (not text or any(ref.kind == "image" for ref in req.attachments)) and not (
            prepared and prepared.images
        ):
            return None
    elif req.attachments or req.reply_message_id is not None or req.forward_ids:
        media_started = time.monotonic()
        try:
            if forced_backend:
                prepared, attachment_context = await app.prepare_request_media(req, scope, allow_api=True)
            else:
                prepared, attachment_context = await app.prepare_request_media(req, scope)
        except MediaUnavailable as exc:
            if req.reply_message_id or any(ref.kind == "image" for ref in req.attachments):
                await vision_diagnostics.failed(
                    app.db,
                    scope,
                    getattr(exc, "reason", "unavailable"),
                    mode="quote" if req.reply_message_id else "current",
                    elapsed_ms=round(1000 * (time.monotonic() - media_started)),
                )
            return str(exc)
        if prepared.transcript:
            intent_text = (text + "\n\n语音转写：" + prepared.transcript) if text else prepared.transcript
        if not text.strip() and attachment_context:
            records = json.loads(attachment_context).get("shared_message_context", [])
            if any(record.get("share_cards") is True for record in records):
                text = intent_text = "看看引用或转发的分享卡片。"
    return TurnMedia(prepared, attachment_context, text, intent_text)
