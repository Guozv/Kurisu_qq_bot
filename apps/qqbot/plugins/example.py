import time

from apps.qqbot.registry import BackgroundTaskSpec, PluginSpec


async def handle(ctx, command, argument):
    return "pong：扩展模块运行正常。"


async def heartbeat(app):
    app.db.set_state("example", "last_tick", time.time())


PLUGIN = PluginSpec("example", "扩展示例", {"ping": "检查扩展模块"}, handle,
                    background_tasks=(BackgroundTaskSpec("heartbeat", 300, heartbeat),))
