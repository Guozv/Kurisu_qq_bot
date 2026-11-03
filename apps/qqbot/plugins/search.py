from apps.qqbot.registry import PluginSpec


async def handle(ctx, command, argument):
    return await ctx.router.search_chat(ctx.request, argument)


PLUGIN = PluginSpec("websearch", "联网搜索并附来源", {
    "search": "联网搜索后回答，附真实来源链接", "搜": "联网搜索关键词", "websearch": "联网搜索关键词",
}, handle, config_keys=("WEBSEARCH_ENABLED", "WEBSEARCH_AUTO", "WEBSEARCH_API_URL"))
