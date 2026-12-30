from apps.qqbot.registry import PluginSpec


async def handle(ctx, command, argument):
    return "pong：扩展模块运行正常。"


PLUGIN = PluginSpec("example", "扩展示例", {"ping": "检查扩展模块"}, handle)
