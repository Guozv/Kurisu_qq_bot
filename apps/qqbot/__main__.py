import asyncio
import time

import nonebot
from nonebot.adapters import Bot as BaseBot, Event as BaseEvent
from nonebot.adapters.onebot.v11 import Adapter, Bot, GroupMessageEvent, MessageEvent
from nonebot.log import logger
from nonebot.message import event_preprocessor
from nonebot.exception import IgnoredException
from starlette.responses import JSONResponse

from apps.qqbot.router import Request, Router
from apps.qqbot.background import run_plugin_task
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.napcat import NapCatClient, SendUncertain
from packages.core.notifications import Dispatcher
from packages.core.qq_diagnostics import is_owner, observe_event, owner_phase
from packages.core.media import extract_media
from packages.core.message_images import CHAT_SEGMENT_TYPES, extract_message_links, plain_quote_text
from packages.core.outbound_media import outbound_plan, rejected_image_fallback
from packages.core.qq_probe import probe


def main():
    settings = Settings()
    db = Database(settings.database_path)
    # Never log full QQ events, prompts, credentials or completion bodies.
    nonebot.init(driver="~fastapi", command_start={"#"}, host=settings.bot_bind_host, port=settings.bot_port, log_level="WARNING",
                 onebot_access_token=settings.onebot_access_token.get_secret_value())
    driver = nonebot.get_driver()
    driver.register_adapter(Adapter)
    router = Router(settings, db)
    dispatcher = Dispatcher(settings, db, NapCatClient(settings), cs_results=router.cs)
    tasks = []

    @driver.on_startup
    async def startup():
        db.set_state("diagnostics", "onebot_connection", {"connected": False, "at": time.time()})
        async def background():
            while True:
                try:
                    status = await dispatcher.tick()
                    db.set_state("health", "dispatcher", {"at": time.time(), "status": status})
                except Exception as exc:
                    logger.warning("Notification dispatcher error: {}", type(exc).__name__)
                await asyncio.sleep(settings.notification_interval)

        async def heartbeat():
            while True:
                db.set_state("health", "qqbot", {"at": time.time(), "status": "running"})
                await asyncio.sleep(5)

        tasks.append(asyncio.create_task(background()))
        tasks.append(asyncio.create_task(heartbeat()))
        for plugin in router.plugins:
            for task in plugin.background_tasks:
                tasks.append(asyncio.create_task(run_plugin_task(router, plugin, task)))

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
        await dispatcher.close()

    matcher = nonebot.on_message(priority=20, block=True)

    @event_preprocessor
    async def diagnostics(bot: BaseBot, event: BaseEvent):
        try:
            observe_event(db, settings, event)
        except Exception as exc:
            logger.warning("QQ diagnostics error: {}", type(exc).__name__)
        if getattr(event, "post_type", None) == "message" and not isinstance(event, MessageEvent):
            # The typed handler cannot process a generic fallback event. Stop
            # before framework command parsing can log its private raw payload.
            raise IgnoredException("Malformed OneBot message event")

    @matcher.handle()
    async def message(bot: Bot, event: MessageEvent):
        handler_error = None
        req = None
        try:
            owner_phase(db, settings, event, "received")
            group = isinstance(event, GroupMessageEvent)
            reply_id, forward_ids = extract_message_links(event.original_message, event.reply)
            req = Request(bot_id=int(event.self_id), user_id=event.user_id,
                          kind="group" if group else "private", target_id=event.group_id if group else event.user_id,
                          text=event.get_plaintext(), addressed=event.is_tome(),
                          nickname=event.sender.card or event.sender.nickname or str(event.user_id),
                          message_id=event.message_id, attachments=extract_media(event.message),
                          reply_message_id=reply_id, forward_ids=forward_ids, message_time=event.time,
                          has_nonchat_segments=any(s.type not in CHAT_SEGMENT_TYPES for s in event.original_message),
                          quoted_text=plain_quote_text(event.reply.message) if event.reply is not None else "")
            if group:
                try:
                    router.stickers.offer(req, event.original_message)
                except Exception as exc:
                    logger.warning("Sticker observation failed: {}", type(exc).__name__)
                # Observation is independent of reply authorization. Do not
                # even enter routing for a learn-only group/event.
                if not router._permitted(req):
                    owner_phase(db, settings, event, "no_reply")
                    return
            answer = await router.handle(req)
        except Exception as exc:
            handler_error = type(exc).__name__
            logger.warning("Message handler error: {}", handler_error)
            owner_phase(db, settings, event, "handler_failed", error_type=handler_error)
            answer = ("处理失败，请稍后重试。" if is_owner(settings, event)
                      and getattr(event, "message_type", None) == "private" else None)
        if not answer:
            owner_phase(db, settings, event, "no_reply", error_type=handler_error)
            return
        owner_phase(db, settings, event, "routed", error_type=handler_error)
        parts_sent = 0
        parts_total = 0
        send_error = None
        try:
            parts = outbound_plan(answer)
            parts_total = len(parts)
            if not parts:
                owner_phase(db, settings, event, "no_reply")
                return
            quoted = False
            has_body = any(part.body for part in parts)
            for part in parts:
                if req is not None and not router._permitted(req):
                    owner_phase(db, settings, event, "no_reply", parts_sent=parts_sent, parts_total=parts_total)
                    return
                quote = isinstance(event, GroupMessageEvent) and not quoted and (part.body or not has_body)
                try:
                    receipt = await bot.send(event, part.message, reply_message=quote, at_sender=quote)
                    if part.media:
                        message_id = receipt.get("message_id") if isinstance(receipt, dict) else None
                        if type(message_id) not in (int, str) or not message_id:
                            raise SendUncertain("QQ media reply receipt was missing")
                    quoted |= quote
                    parts_sent += 1
                except Exception as exc:
                    fallbacks = rejected_image_fallback(answer, part, exc)
                    if fallbacks:
                        for fallback in fallbacks:
                            if not router._permitted(req):
                                return
                            await bot.send(event, fallback.message, reply_message=quote, at_sender=quote)
                            quote = False
                        parts_sent += 1
                        continue
                    if not part.optional:
                        raise
                    # Never retry an uncertain image send. A failed optional
                    # image must not swallow the body of a before-sticker reply.
                    send_error = type(exc).__name__
                    logger.warning("Optional sticker send failed: {}", send_error)
        except Exception as exc:
            # No blind retry: the API response might have been lost after delivery.
            send_error = type(exc).__name__
            logger.warning("QQ reply send failed: {}", send_error)
        owner_phase(db, settings, event, "send_failed" if send_error else "sent",
                    error_type=send_error or handler_error, parts_sent=parts_sent, parts_total=parts_total)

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
