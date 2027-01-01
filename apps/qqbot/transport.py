"""Send one generated reply, with independent acknowledgements for body and decoration."""
import asyncio
import logging

from nonebot.adapters.onebot.v11.exception import ActionFailed

from packages.core.message_images import _message_id
from apps.qqbot.help import parse_help
from packages.core.qq_commands import split_command
from packages.core.napcat import SendRejected, SendUncertain, rejected_forward
from packages.core.personal_delivery import excerpt, nodes
from packages.core.outbound_media import outbound_plan, rejected_image_fallback

logger = logging.getLogger(__name__)


class OfflineBeforeSend(SendRejected):
    """No OneBot connection existed. The adapter has not received this body."""


def _failure(exc):
    rejected = isinstance(exc, SendRejected) or (
        isinstance(exc, ActionFailed) and exc.info.get("status") == "failed"
        and type(exc.info.get("retcode")) is int and exc.info["retcode"] != 0)
    return "failed" if rejected else "uncertain"


async def send_reply(log, scope, req, answer, send, permitted, *, metrics=None, on_confirm=None, quote_reply: bool = True, after_text=None, schedule=None, retry_text=False, retry_current=None):
    parts = outbound_plan(answer)
    forward = vars(send).get("forward") if hasattr(send, "__dict__") else None
    article = ""
    # A command response can contain literal syntax, IDs, or links needed for the next action.
    # One-shot #gpt answers, like other prepared chat turns, have a history confirmation hook.
    question = getattr(req, "text", "")
    if (callable(forward) and isinstance(answer, str) and len(answer) > 800
            and (on_confirm is not None or (not split_command(question)[0] and parse_help(question) is None))
            and all(
                p.body and not p.media and all(s.type == "text" for s in p.message) for p in parts)):
        article = "".join(p.message.extract_plain_text() for p in parts)
        pieces = nodes(article)
        if len(pieces) > 49:
            pieces = nodes(article, size=3400)
        if len(pieces) <= 49:
            parts = outbound_plan(excerpt(article) + "\n\n完整内容见下一条。")
        else:
            article = ""
    allow_after_text = bool(not article and after_text and parts and all(p.body and not p.media and all(s.type=="text" for s in p.message) for p in parts))
    report = log.begin(scope, req, [*parts, *parts] if article else parts, metrics)
    if report is None:
        return  # Another handler already claimed the same incoming message.
    quoted = False
    has_body = any(p.body for p in parts)
    if not parts:
        report.state = "failed"
        report.error = "EmptyReply"
    try:
        while parts:
            part = parts.pop(0)
            quote = quote_reply and scope.kind == "group" and not quoted and (part.body or not has_body)
            if not permitted():
                if part.optional and report.state == "sent":
                    report.optional_state = "skipped"
                else:
                    report.state = "failed"
                    if part.optional:
                        report.optional_state = "skipped"
                report.error = "AccessRevoked"
                break
            # Some adapters mutate message segments when inserting mentions.
            body = part.message.extract_plain_text() if part.body else ""
            try:
                async with asyncio.timeout(30):
                    available = vars(send).get("available") if hasattr(send, "__dict__") else None
                    if callable(available) and not available():
                        if (retry_text and not article and not report.parts_sent and not report.retried
                                and part.body and not part.optional and not part.media
                                and all(seg.type == "text" for seg in part.message)):
                            await asyncio.sleep(0.75)
                            if not permitted() or (retry_current and not retry_current()):
                                report.state, report.error = "failed", "AccessRevoked"
                                break
                            report.retried = True
                        if not report.retried or not available():
                            raise OfflineBeforeSend("QQ offline before submission")
                    receipt = await send(part.message, reply_message=quote, at_sender=quote)
                mid = _message_id(receipt.get("message_id")) if isinstance(receipt, dict) else None
                if not mid:
                    raise SendUncertain("Missing QQ receipt")
            except (Exception, asyncio.CancelledError) as exc:
                fallback = rejected_image_fallback(answer, part, exc)
                if fallback:
                    report.total += len(fallback) - 1
                    report.parts_total += len(fallback) - 1
                    parts[:0] = fallback
                    continue
                report.error = type(exc).__name__
                if part.optional:
                    report.optional_state = _failure(exc)
                else:
                    report.state = _failure(exc)
                if isinstance(exc, asyncio.CancelledError):
                    raise
                logger.warning("QQ %s send failed: %s", "sticker" if part.optional else "body", report.error)
                if part.optional:
                    continue
                break
            quoted |= quote
            report.parts_sent += 1
            if part.optional:
                report.optional_state = "sent"
            else:
                report.receipts.append(mid)
                report.text += body
                if len(report.receipts) == report.total:
                    report.state = "sent"
                # Retain an acknowledged prefix even if the next part is interrupted.
                log.record(report)
        if article and report.parts_sent == 1:
            await _article(log, scope, article, pieces, forward, send, permitted, report)
        if not schedule and allow_after_text and report.state == "sent" and permitted():
            await _sticker(after_text, report, send, permitted, lambda: True)
    finally:
        if report.state == "generated":
            report.state = "failed"
        if any(part.optional for part in parts) and report.optional_state == "none":
            report.optional_state = "skipped"
        log.record(report)
        if report.text and on_confirm:
            await on_confirm(report)
    if schedule and allow_after_text and report.state == "sent" and permitted():
        async def deliver(current):
            if not current() or not permitted():
                return
            try:
                await _sticker(after_text, report, send, permitted, current)
            finally:
                log.record(report)
            return report
        report.decoration = schedule(deliver)
    return report


async def _article(log, scope, article, pieces, forward, send, permitted, report):
    # Only an acknowledged detail replaces the brief in history. An explicit
    # rejection can safely fall back to literal text, a lost receipt cannot.
    target = "user_id" if scope.kind == "private" else "group_id"
    payload = [{"type": "node", "data": {"name": "Kurisu", "uin": str(scope.bot_id),
                                          "content": [{"type": "text", "data": {"text": item}}]}}
               for item in ["Kurisu · 完整回复", *pieces]]
    if not permitted():
        report.state, report.error = "failed", "AccessRevoked"
        return
    try:
        try:
            async with asyncio.timeout(30):
                ack = await forward("send_"+scope.kind+"_forward_msg", **{target: scope.target_id}, messages=payload)
        except (ActionFailed, SendRejected) as exc:
            if isinstance(exc, ActionFailed) and not rejected_forward(exc.info):
                raise SendUncertain("Unconfirmed article receipt") from None
            fallback = outbound_plan(article)
            report.total = report.parts_total = 1 + len(fallback)
            for part in fallback:
                if not permitted():
                    report.state, report.error = "failed", "AccessRevoked"
                    return
                async with asyncio.timeout(30):
                    ack = await send(part.message, reply_message=False, at_sender=False)
                mid = _message_id(ack.get("message_id")) if isinstance(ack, dict) else None
                if not mid:
                    raise SendUncertain("Missing article receipt") from None
                report.receipts.append(mid)
                report.parts_sent += 1
                log.record(report)
        else:
            mid = _message_id(ack.get("message_id")) if isinstance(ack, dict) else None
            if not mid:
                raise SendUncertain("Missing article receipt")
            report.receipts.append(mid)
            report.parts_sent += 1
        report.state, report.text = "sent", article
    except (Exception, asyncio.CancelledError) as exc:
        report.state, report.error = _failure(exc), type(exc).__name__
        if isinstance(exc, asyncio.CancelledError):
            raise


async def _sticker(after_text, report, send, permitted, current):
    choice=None
    try:
        if choose_current := getattr(after_text, "choose_current", None):
            choice=await choose_current(report.text, report.id, lambda: current() and permitted())
        else:
            choice=await after_text.choose(report.text,report.id)
        if choice is not None:
            if not current() or not permitted() or not after_text.current(choice):
                after_text.finish(choice,"skipped")
                report.optional_state="skipped"
            else:
                optional=outbound_plan(choice.reply())
                if len(optional)!=1 or not optional[0].media or optional[0].body:
                    raise ValueError("Invalid optional sticker")
                report.parts_total+=1
                async with asyncio.timeout(30):
                    receipt=await send(optional[0].message,reply_message=False,at_sender=False)
                mid=_message_id(receipt.get("message_id")) if isinstance(receipt,dict) else None
                if not mid:
                    raise SendUncertain("Missing sticker receipt")
                report.optional_state="sent"
                report.parts_sent+=1
                after_text.finish(choice,"sent",mid)
    except (Exception,asyncio.CancelledError) as exc:
        report.optional_state=_failure(exc) if choice is not None else "skipped"
        if choice is not None:
            after_text.finish(choice,report.optional_state)
        logger.warning("Optional sticker unavailable: %s",type(exc).__name__)
        if isinstance(exc,asyncio.CancelledError):
            raise
