import asyncio
import time

import nonebot
from nonebot.adapters import Bot as BaseBot, Event as BaseEvent
from nonebot.adapters.onebot.v11 import Adapter, Bot, GroupMessageEvent, MessageEvent
from nonebot.log import logger
from nonebot.message import event_preprocessor
from nonebot.exception import IgnoredException
from starlette.responses import JSONResponse

from apps.qqbot.router import AGENT_UNAVAILABLE, Request, Router
from apps.qqbot.document_chat import file_segments
from apps.qqbot import personal
from apps.qqbot.plugins import quiz
from packages.core import ai_egress, group_image_recall
from packages.platform import usage
from packages.core.agent_metrics import span
from apps.qqbot.transport import send_reply
from apps.qqbot.background import permanent, run_plugin_task
from functools import partial
from packages.core.chat import ConversationScope
from packages.chat.group_summaries import GroupSummaryRunner
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.napcat import NapCatClient
from packages.core.notifications import Dispatcher
from packages.core.qq_diagnostics import flush_diagnostics, is_owner, observe_event, owner_phase
from packages.core.media import extract_media
from packages.core.message_images import CHAT_SEGMENT_TYPES, extract_message_links, plain_quote_text
from packages.core.qq_probe import probe
from packages.core.share_cards import extract_share_cards


def _relay_only(router, event):
    """Enrollment is separate from chat access, even while a source is paused."""
    try:
        if not router.relay.configured(event.group_id):
            return False
        try:
            router.relay.capture.offer(event)
        except Exception as exc:
            logger.warning("Relay queue error: {}", type(exc).__name__)
        return event.group_id not in router.groups
    except Exception as exc:
        logger.warning("Relay lookup error: {}", type(exc).__name__)
        return event.group_id not in router.groups


def main():
    settings = Settings()
    db = Database(settings.database_path)
    ai_egress.configure(db, settings.chatgpt_search_dir)
    # Never log full QQ events, prompts, credentials or completion bodies.
    nonebot.init(driver="~fastapi", command_start={"#"}, host=settings.bot_bind_host, port=settings.bot_port, log_level="WARNING",
                 onebot_access_token=settings.onebot_access_token.get_secret_value())
    driver = nonebot.get_driver()
    driver.register_adapter(Adapter)
    router = Router(settings, db)
    router.reply_tasks.live = True
    dispatcher = Dispatcher(settings, db, NapCatClient(settings), cs_results=router.cs)
    tasks = []

    async def flush_stats():
        await asyncio.to_thread(usage.flush, db)
        if agent := getattr(router, "personal", None):
            await asyncio.to_thread(agent.metrics.timings.flush)

    @driver.on_startup
    async def startup():
        router.models.install()
        personal.start(router,tasks)
        router.hybrid.flush()
        router.chat.deliveries.recover()
        router.chat.group_summaries = GroupSummaryRunner(router.chat)
        router.stickers.auto.recover()
        db.set_state("diagnostics", "onebot_connection", {"connected": False, "at": time.time()})
        async def background():
            last_status = None
            last_health_at = 0.0
            while True:
                try:
                    status = await dispatcher.tick()
                    now_mono = time.monotonic()
                    if status != last_status or now_mono - last_health_at >= 15.0:
                        db.set_state("health", "dispatcher", {"at": time.time(), "status": status})
                        last_status = status
                        last_health_at = now_mono
                except Exception as exc:
                    logger.warning("Notification dispatcher error: {}", type(exc).__name__)
                await asyncio.sleep(settings.notification_interval)

        async def heartbeat():
            while True:
                try:
                    db.set_state("health", "qqbot", {
                        "at": time.time(), "status": "running",
                        "vector_ready": router.turns.vector_ready,
                    })
                except Exception as exc:
                    logger.warning("Heartbeat unavailable: {}", type(exc).__name__)
                await asyncio.sleep(15)

        async def compact_group_context():
            archive = router.group_context_archive
            archive.foreground = lambda: bool(
                getattr(getattr(router.personal, "metrics", None), "foreground", 0) or router.turns.watching)
            while True:
                try:
                    await archive.tick()
                except Exception as exc:
                    logger.warning("Group context archive error: {}", type(exc).__name__)
                await archive.wait_next()

        async def flush_model_stats():
            while True:
                await asyncio.sleep(15)
                await flush_stats()
                try:
                    router.hybrid.flush()
                    await router.hybrid.maintain()
                except Exception as exc:
                    logger.warning("Hybrid stats flush error: {}", type(exc).__name__)
                try:
                    router.url_auto_summary.flush_stats()
                except Exception as exc:
                    logger.warning("URL auto-summary stats flush error: {}", type(exc).__name__)

        tasks.append(asyncio.create_task(router.hybrid.detect_llama(), name="hybrid-probe"))
        for name, factory in (
            ("group-maintenance", router.turns.maintain),
            ("dispatcher", background),
            ("relay-capture", router.relay.capture.run),
            ("relay", router.relay.run),
            ("heartbeat", heartbeat),
            ("group-archive", compact_group_context),
            ("group-summaries", router.chat.group_summaries.run),
            ("model-stats", flush_model_stats),
        ):
            tasks.append(permanent(db, name, factory))
        for plugin in router.plugins:
            for task in plugin.background_tasks:
                name = f"plugin:{plugin.name}:{task.name}"
                tasks.append(permanent(db, name, partial(run_plugin_task, router, plugin, task)))

    @driver.on_bot_connect
    async def qq_connected(bot: BaseBot):
        if str(bot.self_id) == str(settings.bot_qq):
            db.set_state("diagnostics", "onebot_connection", {"connected": True, "at": time.time()})

    @driver.on_bot_disconnect
    async def qq_disconnected(bot: BaseBot):
        if str(bot.self_id) == str(settings.bot_qq):
            db.set_state("diagnostics", "onebot_connection", {"connected": False, "at": time.time()})

    @driver.on_shutdown
    async def shutdown():
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await router.reply_tasks.close()
        router.turns.semantic.close()
        try:
            try:
                await dispatcher.close()
            except Exception as exc:
                logger.warning("Dispatcher close error: {}", type(exc).__name__)
            for client in (router.chat.gpt_llm, router.chat.backup_search):
                if client is not None:
                    try:
                        await client.close()
                    except Exception as exc:
                        logger.warning("GPT client close error: {}", type(exc).__name__)
            seen_clients: set[int] = set()
            for owner_obj in (
                getattr(router, "message_images", None),
                getattr(getattr(router, "stickers", None), "media", None),
                getattr(getattr(router, "chat", None), "media", None),
                getattr(router, "group_history", None),
                router.relay.capture,
            ):
                client = getattr(owner_obj, "napcat", None)
                if client is None or id(client) in seen_clients:
                    continue
                seen_clients.add(id(client))
                close_fn = getattr(client, "close", None)
                if callable(close_fn):
                    try:
                        await close_fn()
                    except Exception as exc:
                        logger.warning("NapCat client close error: {}", type(exc).__name__)
        finally:
            await flush_stats()
            try:
                await router.hybrid.close()
            except Exception as exc:
                logger.warning("Hybrid shutdown error: {}", type(exc).__name__)
            try:
                router.url_auto_summary.flush_stats()
            except Exception as exc:
                logger.warning("URL auto-summary stats flush error: {}", type(exc).__name__)
            try:
                flush_diagnostics(db)
            except Exception as exc:
                logger.warning("Diagnostics flush error: {}", type(exc).__name__)

    matcher = nonebot.on_message(priority=20, block=True)

    @event_preprocessor
    async def diagnostics(bot: BaseBot, event: BaseEvent):
        try:
            observe_event(db, settings, event)
        except Exception as exc:
            logger.warning("QQ diagnostics error: {}", type(exc).__name__)
        if getattr(event, "notice_type", None) == "group_recall":
            try:
                if detached := group_image_recall.record(db, settings, event):
                    scope = ConversationScope(settings.bot_qq, "group", event.group_id)
                    await asyncio.to_thread(router.chat.image_history.unlink_detached, scope, detached)
            except Exception as exc:
                logger.warning("Group image recall error: {}", type(exc).__name__)
            try:
                if router.relay.configured(event.group_id):
                    await router.relay.capture.recall(event, registered=True)
            except Exception as exc:
                logger.warning("Relay recall error: {}", type(exc).__name__)
        if getattr(event, "post_type", None) == "message" and not isinstance(event, MessageEvent):
            # The typed handler cannot process a generic fallback event. Stop
            # before framework command parsing can log its private raw payload.
            raise IgnoredException("Malformed OneBot message event")

    @matcher.handle()
    async def message(bot: Bot, event: MessageEvent):
        attempted = False
        req = None

        async def send(message, **kwargs):
            nonlocal attempted
            if not attempted:
                attempted = True
                owner_phase(db, settings, event, "routed")
            with span("send"):
                return await bot.send(event, message, **kwargs)

        send.forward = bot.call_api
        # Only preflight reverse WebSocket adapters. A configured HTTP API
        # may still be reachable without a reverse connection.
        def available():
            connections = getattr(bot.adapter, "connections", None)
            roots = getattr(getattr(bot.adapter, "onebot_config", None), "onebot_api_roots", {})
            return connections is None or bot.self_id in connections or bool(roots.get(bot.self_id))

        send.available = available

        try:
            owner_phase(db, settings, event, "received")
            group = isinstance(event, GroupMessageEvent)
            if group and _relay_only(router, event):
                return
            reply_id, forward_ids = extract_message_links(event.original_message, event.reply)
            req = Request(bot_id=int(event.self_id), user_id=event.user_id,
                          kind="group" if group else "private", target_id=event.group_id if group else event.user_id,
                          text=event.get_plaintext(), addressed=event.is_tome(),
                          explicit_at=group and any(seg.type == "at" and str(seg.data.get("qq")) == str(event.self_id)
                                                    for seg in event.original_message),
                          mentioned_user_ids=tuple(
                              int(uid) for seg in event.original_message if seg.type == "at"
                              and (uid := str(seg.data.get("qq", ""))).isascii()
                              and uid.isdecimal() and 0 < len(uid) <= 19 and int(uid) != int(event.self_id)
                          ) if group else (),
                          nickname=event.sender.card or event.sender.nickname or str(event.user_id),
                          message_id=event.message_id, attachments=extract_media(event.message, include_market=group),
                          reply_message_id=reply_id, forward_ids=forward_ids, message_time=event.time,
                          document_files=() if group else file_segments(event.original_message),
                          has_nonchat_segments=any(s.type not in CHAT_SEGMENT_TYPES for s in event.original_message),
                          share_cards=extract_share_cards(event.original_message),
                          has_quoted_share_card=bool(event.reply is not None and extract_share_cards(event.reply.message)),
                          quoted_text=plain_quote_text(event.reply.message) if event.reply is not None else "")
            quiz_event = quiz.argument(router, req) is not None
            if group and not quiz_event:
                from packages.core.shared_posts import prepare_incoming
                prepare_incoming(req, event.original_message)
                try:
                    await router.observe_group(req)
                except Exception as exc:
                    logger.warning("Interaction observation failed: {}", type(exc).__name__)

            def collect_observations():
                if req.feedback_unverified:
                    return
                if req.feedback_targets:
                    try:
                        router.chat.interactions.observe(req)
                    except Exception as exc:
                        logger.warning("Interaction observation failed: {}", type(exc).__name__)
                try:
                    router.group_context_archive.offer(req)
                except Exception as exc:
                    logger.warning("Group context observation failed: {}", type(exc).__name__)
                try:
                    router.profile_learner.offer(req)
                except Exception as exc:
                    logger.warning("Profile observation failed: {}", type(exc).__name__)
                try:
                    router.stickers.offer(req, event.original_message)
                except Exception as exc:
                    logger.warning("Sticker observation failed: {}", type(exc).__name__)

            if group and not quiz_event and not req.feedback:
                if not req.feedback_targets:
                    collect_observations()
                # Observation is independent of reply authorization.
                if not router._can_handle(req):
                    owner_phase(db, settings, event, "no_reply")
                    return
            try:
                result = (await router.personal.route(req,send) if router.personal and not quiz_event
                          else await router.handle(req,send=send))
            finally:
                if req.feedback_targets and not req.feedback and router.turns.valid(req) and router._permitted(req):
                    # Keep actual corrections out of the learning queues. An ordinary
                    # reply takes its original QQ timestamp, even after a slow turn.
                    collect_observations()
            if result is None:
                owner_phase(db, settings, event, "no_reply")
                return
            owner_phase(db, settings, event, "send_failed" if result.error else "sent",
                        error_type=result.error or None, parts_sent=result.parts_sent, parts_total=result.parts_total)
            if getattr(result, "decoration", None) and is_owner(settings, event):
                # The session lock has been released. A later user message wins.
                marker = db.get_state("diagnostics", "last_owner_message")
                await result.decoration
                if result.optional_state == "sent" and marker == db.get_state("diagnostics", "last_owner_message"):
                    owner_phase(db, settings, event, "sent", parts_sent=result.parts_sent, parts_total=result.parts_total)
        except Exception as exc:
            error = type(exc).__name__
            logger.warning("Message handler error: {}", error)
            owner_phase(db, settings, event, "handler_failed", error_type=error)
            # Never send a second message if a transport attempt may already have succeeded.
            if not attempted and req is not None and is_owner(settings, event) and req.kind == "private":
                try:
                    scope = ConversationScope(req.bot_id, req.kind, req.target_id)
                    await send_reply(router.chat.deliveries, scope, req, AGENT_UNAVAILABLE,
                                     send, lambda: router._permitted(req))
                    owner_phase(db, settings, event, "handler_failed", error_type=error)
                except Exception as send_exc:
                    logger.warning("Error notice send failed: {}", type(send_exc).__name__)

    app = driver.server_app

    @app.get("/healthz")
    async def health():
        return {"status": "running", "qq_configured": bool(settings.bot_qq and settings.owner_qq)}

    @app.get("/readyz")
    async def readiness():
        result = await probe(settings, db)
        return JSONResponse(result, status_code=200 if result["ready"] else 503)

    nonebot.run()


if __name__ == "__main__":
    main()
