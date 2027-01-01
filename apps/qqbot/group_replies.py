"""Coordinate speculative group replies, through the handoff to serialized delivery."""

import asyncio
import logging
import time
from functools import partial

from apps.qqbot.plugins import quiz
from packages.chat.routing import select
from packages.core import chat_runtime, reasoning_turn
from packages.core.agent_metrics import span
from packages.core.chat import ConversationScope, PreparedTurn
from packages.core.hybrid import Revoked
from packages.core.qq_commands import retired_search_command
from packages.core.search_evidence import observe, turn_deadline
from packages.core.url_auto_summary import has_private_link, is_pure_link_message


async def observe_group(app, req):
    if req.observed or req.kind != "group" or quiz.argument(app, req) is not None:
        return
    req.observed = True
    if (
        req.bot_id != app.settings.bot_qq
        or req.user_id == req.bot_id
        or req.target_id not in app.groups
        or app.blacklist.blocked(req.target_id, req.user_id)
        or has_private_link(req)
    ):
        return
    if ((req.reply_message_id is not None or req.addressed and req.explicit_at)
            and not req.text.lstrip().startswith(("#", "/"))
            and select(req).help_topic is None
            and app.db.get_state("features", "chat", app.settings.chat_enabled)):
        from packages.core import memory_feedback

        if req.addressed:
            app._supersede_check(f"{req.bot_id}:group:{req.target_id}")
        try:
            if req.addressed:
                # A normal reply already has a model turn. Only verify a requested
                # correction after that model explicitly selects the tool.
                prepared = memory_feedback.prepare(app.chat, req)
                if isinstance(prepared, str):
                    req.feedback = prepared
                elif prepared:
                    req.feedback_targets = prepared
                    return
            else:
                # Unaddressed replies have no guaranteed writer. Only an exact,
                # delivered bot receipt can start this feedback-only check.
                req.feedback = await memory_feedback.receive(app.chat, req)
        except Exception as exc:
            logging.getLogger(__name__).warning("Feedback skipped: %s", type(exc).__name__)
        if req.feedback:
            req.addressed = True
            return
    # A queued direct question has its own turn. It must not cancel an
    # automatic answer already being written via the topic freshness check.
    if not req.addressed:
        app.turns.observe(req)
    if not req.feedback_unverified:
        app.chat.interactions.observe(req)


def eligible(app, req) -> bool:
    if req.bot_id != app.settings.bot_qq or req.user_id == req.bot_id:
        return False
    if req.kind != "group" or req.addressed or req.target_id not in app.groups:
        return False
    if app.blacklist.blocked(req.target_id, req.user_id):
        return False
    if app.chat.profiles.is_bot(req.target_id, req.user_id):
        return False
    if has_private_link(req):
        return False
    if not app.db.get_state("features", "chat", app.settings.chat_enabled):
        return False
    if not app.db.get_state("features", "autoreply", getattr(app.settings, "autoreply_enabled", True)):
        return False
    if not app.autoreply.enabled(req.target_id):
        return False
    stripped = req.text.strip()
    if len(stripped) > 2000:
        return False
    if not stripped:
        if req.share_cards:
            return True
        has_image = any(ref.kind == "image" for ref in req.attachments)
        vision_on = bool(
            app.settings.vision_enabled
            and app.db.get_state("features", "multimodal", app.settings.multimodal_enabled)
        )
        return has_image and vision_on
    selection = select(req)
    if (
        selection.command
        or stripped.startswith("/")
        or selection.help_topic is not None
        or retired_search_command(stripped)
    ):
        return False
    return True


async def route(app, req, *, send):
    """An unaddressed message can qualify for a link summary, a chat reply or neither."""
    url_group_active = app._url_auto_permitted(req)
    url_eligible = app._url_auto_eligible(req)
    is_auto = app._auto_reply_eligible(req)
    if not url_group_active and not is_auto:
        return None
    scope = ConversationScope(req.bot_id, req.kind, req.target_id)
    if url_eligible:
        try:
            url_res = await app._handle_url_auto_summary(req, scope, send=send)
        except Revoked:
            # Mixed text + link must not start an auto-reply after the request was withdrawn.
            return None
        if url_res is not None:
            return url_res
    if url_group_active and (is_pure_link_message(req) or has_private_link(req)):
        # Never fall through to ordinary auto-reply / GPT for pure links or private links.
        return None
    if not is_auto:
        return None
    lock = app.request_locks.setdefault(scope.key, asyncio.Lock())
    return await app._handle_auto_reply(req, scope, lock, send=send)


def supersede(app, key):
    # Leave the slot occupied until cleanup. A provider may suppress cancellation
    # or have finished before the handler gets a chance to resume.
    if check := app._auto_checks.get(key):
        app._auto_checks[key] = None
        check.cancel()


async def judge(app, req, scope, *, decide):
    def current():
        return (
            app._auto_checks.get(scope.key) is not None
            and app.turns.valid(req)
            and app._auto_reply_eligible(req)
        )

    group_context = (
        await app.group_history.fetch(scope, message_id=req.message_id, message_time=req.message_time)
        if app.group_history.configured
        else None
    )
    if not current():
        return None
    prefetched_media = (None, "", ())
    judge_images = ()
    if any(ref.kind == "image" for ref in req.attachments):
        pre_prepared, pre_ctx, pre_refs = await app._prepare_auto_reply_media(
            req, scope, include_shared=False
        )
        if not current() or (not req.text.strip() and (pre_prepared is None or not pre_prepared.images)):
            return None
        if pre_prepared and pre_prepared.images:
            if not app.db.get_state("features", "multimodal", app.settings.multimodal_enabled):
                return None
            prefetched_media = (pre_prepared, pre_ctx, pre_refs)
            judge_images = pre_prepared.images
    level = app.autoreply.config(req.target_id)["level"]
    if app.chat.interactions.restrained(req.target_id):
        level = "low"
    options = {}
    if app.settings.hybrid_enabled and not judge_images:
        options = {"hybrid": app.hybrid, "allowed": current}
    with span("judge"):
        passed = await decide(
            app.chat, scope, req, group_context=group_context, level=level, images=judge_images, **options
        )
    if not current():
        return None
    chat_runtime.event(app.db, req.bot_id, req.target_id, "auto", "judge_pass" if passed else "judge_skip")
    if not passed:
        return None
    # Quoted images are for the answer only. Resolve them after the judge but
    # before entering the execution lock, rechecking their source at use.
    if req.reply_message_id is not None or req.forward_ids:
        prefetched_media = await app._prepare_auto_reply_media(req, scope, prefetched=prefetched_media)
    return group_context, prefetched_media


async def handle(app, req, scope, lock, *, send, deliver):
    if (
        scope.key in app._auto_checks
        or lock.locked()
        or not app._auto_reply_eligible(req)
        or not app.autoreply.can_check(req.target_id)
        or (send and app.chat.deliveries.seen(scope, req))
    ):
        return None
    app.autoreply.mark_checked(req.target_id)
    app.turns.start(scope, req)
    check = app._auto_checks[scope.key] = asyncio.create_task(app._judge_auto_reply(req, scope))
    try:
        result = await check
        # Providers may swallow the cancellation forwarded by the parent task.
        if asyncio.current_task().cancelling():
            raise asyncio.CancelledError
        if not result or app._auto_checks[scope.key] is None or lock.locked():
            return None
        # Keep the check revocable until the lock has actually been handed over.
        await lock.acquire()
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling() or app._auto_checks[scope.key] is not None:
            raise
        return None
    finally:
        current = app._auto_checks.pop(scope.key)
    try:
        group_context, prefetched_media = result
        if (
            current is None
            or not app.turns.valid(req)
            or not app._auto_reply_eligible(req)
            or not app.autoreply.can_check(req.target_id, in_flight=True)
            or (send and app.chat.deliveries.seen(scope, req))
        ):
            return None
        return await _respond(app, req, scope, group_context, prefetched_media, send=send, deliver=deliver)
    finally:
        lock.release()


async def _respond(app, req, scope, group_context, prefetched_media, *, send, deliver):
    """Hold the execution lock through generation, freshness review and QQ receipt."""
    app.reply_tasks.advance(scope.key)
    started = time.monotonic()
    seconds = app._turn_timeout(req, automatic=True)
    try:
        with turn_deadline(seconds), reasoning_turn.track(app.settings, app.db, scope, automatic=True):
            async with asyncio.timeout(seconds):
                for attempt in range(2):
                    answer = await app._chat_turn(
                        req,
                        text=req.text.strip(),
                        defer_commit=True,
                        auto_reply=True,
                        prefetched_group_context=group_context,
                        prefetched_media=prefetched_media,
                    )
                    if not answer or not app.turns.valid(req):
                        return None
                    outcome = await app.turns.review(
                        req, group_context, answer, lambda: app._auto_reply_eligible(req), retried=bool(attempt)
                    )
                    if outcome == "keep":
                        break
                    chat_runtime.event(app.db, req.bot_id, req.target_id, "auto", outcome)
                    if outcome == "cancel" or not app._auto_reply_eligible(req):
                        return None
                    group_context = app.turns.updated_context(scope, req, group_context)
    except TimeoutError:
        return None
    finally:
        observe("turn", time.monotonic() - started)
    if not answer or not app._auto_reply_eligible(req):
        return None
    if not send:
        if isinstance(answer, PreparedTurn):
            async with app.chat.lock(scope):
                if not app.turns.valid(req) or not app._auto_reply_eligible(req):
                    return None
                await app.chat._save(answer)
            answer = answer.answer
        app.autoreply.mark_replied(req.target_id)
        return answer
    draft = answer if isinstance(answer, PreparedTurn) else None
    if draft:
        answer = draft.answer
        draft.metrics["elapsed_ms"] = round((time.monotonic() - started) * 1000)
    report = await deliver(
        app.chat.deliveries,
        scope,
        req,
        answer,
        send,
        lambda: app._auto_reply_eligible(req) and app.turns.valid(req),
        metrics=draft.metrics if draft else None,
        on_confirm=partial(app.chat.confirm, draft) if draft else None,
        quote_reply=False,
        schedule=app.reply_tasks.scheduler(scope, req),
        after_text=app._after_text_sticker(req),
    )
    if report is not None and (report.parts_sent > 0 or report.state == "sent"):
        app.autoreply.mark_replied(req.target_id)
        chat_runtime.event(app.db, req.bot_id, req.target_id, "auto", "sent")
    return report
