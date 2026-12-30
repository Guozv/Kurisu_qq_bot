from apps.qqbot.registry import PluginSpec
from packages.core.plugin_queries import PreviewField, PreviewSpec
from packages.core.chat import ConversationScope


async def handle(ctx, command, argument):
    req = ctx.request
    scope = ConversationScope(req.bot_id, req.kind, req.target_id)
    return await ctx.router.image_search.reply(scope, argument)


async def preview(app, params):
    scope = ConversationScope(app.settings.bot_qq, "private", app.settings.owner_qq)
    return await app.image_search.reply(scope, params["query"])


PLUGIN = PluginSpec(
    "imagesearch", "搜索并发送一张公开图片",
    {"搜图": "搜索并发送一张公开图片，如 #搜图 小熊猫", "imagesearch": "搜图的英文别名"},
    handle, group_direct=("imagesearch", "搜图"), config_keys=("IMAGESEARCH_ENABLED", "BRAVE_IMAGE_API_KEY", "IMAGESEARCH_TIMEOUT_SECONDS"),
    previews=(PreviewSpec("image_search", "搜索图片", preview,
                          (PreviewField("query", "图片关键词", required=True, maximum=300),)),),
    guide="#搜图 关键词（别名 #imagesearch）\n也可说“帮我找一张小熊猫的照片发来”。每次返回一张公开图片。",
)
