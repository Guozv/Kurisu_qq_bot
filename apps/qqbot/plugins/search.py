from apps.qqbot.registry import PluginSpec


async def handle(ctx, command, argument):
    return await ctx.router.search_chat(ctx.request, argument)


PLUGIN = PluginSpec("websearch", "按需联网查证并回答", {
    "search": "联网查证后回答，需要链接时可明确说明", "搜": "联网搜索关键词", "websearch": "联网搜索关键词",
}, handle, config_keys=("WEBSEARCH_ENABLED", "WEBSEARCH_AUTO", "WEBSEARCH_SHOW_SOURCES", "WEBSEARCH_API_URL"))
