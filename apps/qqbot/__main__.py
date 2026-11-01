import asyncio
import time

import nonebot
from nonebot.adapters.onebot.v11 import Adapter, Bot, GroupMessageEvent, Message, MessageEvent, MessageSegment
from nonebot.log import logger

from apps.qqbot.router import Request, Router
from apps.qqbot.background import run_plugin_task
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.napcat import NapCatClient
from packages.core.notifications import Dispatcher


def main():
    settings = Settings()
    db = Database(settings.database_path)
    # Never log full QQ events, prompts, credentials or completion bodies.
    nonebot.init(driver="~fastapi", host=settings.bot_bind_host, port=settings.bot_port, log_level="WARNING",
                 onebot_access_token=settings.onebot_access_token.get_secret_value())
    driver = nonebot.get_driver()
    driver.register_adapter(Adapter)
    router = Router(settings, db)
    dispatcher = Dispatcher(settings, db, NapCatClient(settings))
    tasks = []

    @driver.on_startup
    async def startup():
        async def background():
            while True:
                try:
                    status = await dispatcher.tick()
                    db.set_state("health", "dispatcher", {"at": time.time(), "status": status})
                    db.set_state("health", "qqbot", {"at": time.time(), "status": "running"})
                except Exception as exc:
                    logger.warning("Notification dispatcher error: {}", type(exc).__name__)
                await asyncio.sleep(settings.notification_interval)
        tasks.append(asyncio.create_task(background()))
        for plugin in router.plugins:
            for task in plugin.background_tasks:
                tasks.append(asyncio.create_task(run_plugin_task(router, plugin, task)))

    @driver.on_shutdown
    async def shutdown():
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    matcher = nonebot.on_message(priority=20, block=True)

    @matcher.handle()
    async def message(bot: Bot, event: MessageEvent):
        group = isinstance(event, GroupMessageEvent)
        req = Request(bot_id=int(event.self_id), user_id=event.user_id,
                      kind="group" if group else "private", target_id=event.group_id if group else event.user_id,
                      text=event.get_plaintext(), addressed=event.is_tome(),
                      nickname=event.sender.card or event.sender.nickname or str(event.user_id),
                      message_id=event.message_id)
        try:
            answer = await router.handle(req)
        except Exception as exc:
            logger.warning("Message handler error: {}", type(exc).__name__)
            answer = "处理失败，请稍后重试。" if req.kind == "private" and req.user_id == settings.owner_qq else None
        if answer:
            for i in range(0, len(answer), 3500):
                await bot.send(event, Message(MessageSegment.text(answer[i:i + 3500])))

    app = driver.server_app

    @app.get("/healthz")
    async def health():
        return {"status": "running", "qq_configured": bool(settings.bot_qq and settings.owner_qq)}

    nonebot.run()


if __name__ == "__main__":
    main()
