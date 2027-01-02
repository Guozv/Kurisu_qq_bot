from apps.qqbot.registry import PluginSpec
from packages.core.model_center.runtime import override
from packages.core.plugin_queries import PreviewField, PreviewSpec
import asyncio
import hashlib
import json
import uuid

from packages.core.chat import ConversationScope
from packages.core.agent_registry import Tool
from packages.core.outbound_media import MediaReply
from services.steam_notifier.operations import preview_query, read
from services.steam_notifier.lookup import cold_lookup
from services.steam_notifier.catalog import SteamDataError
from services.steam_notifier.queries import GENRES, USAGE, parse_query


async def handle(ctx, command, argument):
    parts = argument.split()
    if parts and parts[0] in {"subscribe", "unsubscribe", "订阅", "退订"}:
        if ctx.kind != "private" or ctx.user_id != ctx.settings.owner_qq:
            return "请由主人在私聊中管理订阅。"
        if len(parts) != 2 or not parts[1].isdigit():
            return "用法：#steam subscribe 群号 或 #steam unsubscribe 群号"
        group = int(parts[1])
        if parts[0] in {"subscribe", "订阅"}:
            if group not in ctx.allowed_groups:
                return "请先用 #group allow 群号 将该群加入允许名单。"
            ctx.steam.subscribe("group", group)
            return "已开启该群的Steam提醒。"
        ctx.steam.unsubscribe("group", group)
        return "已关闭该群的Steam提醒。"
    if argument.strip() in {"help", "帮助", "?"}:
        return USAGE
    request = ctx.request
    scope = ConversationScope(request.bot_id, request.kind, request.target_id)
    try:
        query = parse_query(scope, request.user_id, argument)
        deadline = asyncio.get_running_loop().time() + ctx.settings.steam_query_timeout
        result = await read(ctx.steam, query, lookup=cold_lookup)
    except (ValueError, SteamDataError) as exc:
        return str(exc)
    if not ctx.router._permitted(ctx.request):
        return None
    if query.mode != "new" or result is None:
        return result
    if result.games and override("steam.intro"):
        def allowed():
            return (ctx.router._permitted(request) and ctx.steam.queries.permitted(query)
                    and ctx.db.get_state("features", "steam", ctx.settings.steam_enabled))

        try:
            async with asyncio.timeout_at(deadline):
                result.games = await ctx.steam.intros.for_query(result.games, allowed=allowed)
        except TimeoutError:
            pass
        if not allowed():
            return None
    if ctx.kind == "group" and result.games:
        request = ctx.request
        identity = [request.bot_id, request.target_id, request.user_id, request.message_id, request.message_time]
        request_id = (hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:24]
                      if request.message_id is not None else uuid.uuid4().hex)
        ctx.blacklist.remember_notification("steam:query:" + request_id, request.target_id, request.user_id)
        ctx.steam.enqueue_query_result(request.target_id, request_id, result)
        return None
    return result.text(ctx.settings.timezone)


async def preview(router, params):
    settings = router.settings
    scope = ConversationScope(settings.bot_qq, "private", settings.owner_qq)
    query = preview_query(scope, params)
    try:
        result = await read(router.steam, query, lookup=cold_lookup, remember=False)
    except SteamDataError as exc:
        raise ValueError(str(exc)) from None
    if result is not None and query.mode == "new":
        return result.text(settings.timezone)
    if isinstance(result, str):
        return result.partition("\n发送 #steam 详情")[0].partition("\n#steam 详情")[0]
    if isinstance(result, MediaReply):
        from dataclasses import replace
        return replace(result, text=result.text.partition("\n#steam 详情")[0],
                       rejected_text=result.rejected_text.partition("\n#steam 详情")[0])
    return result


async def steam_tool(turn, args):
    # No arbitrary model strings are forwarded to an upstream search.
    params = {"kind": "steam_deals", **args}
    answer = await preview(turn.app.router, params)
    if answer is None:
        return {"ok": False, "error": "Steam 查询不可用。"}
    if isinstance(answer, MediaReply):
        answer = answer.rejected_text or answer.text
    return {"ok": True, "data": str(answer)[:5000]}


DEALS = Tool(
    "steam", "steam_deals", "只读查询国区 Steam 优惠榜，预算单位为元，0 表示不限。",
    {"budget": {"type": "integer", "minimum": 0, "maximum": 100000},
     "players": {"type": "string", "enum": ["单人", "联机"]},
     "language": {"type": "string", "enum": ["zh"]}},
    [], steam_tool, public=True,
)


_FILTERS = (
    PreviewField("budget", "预算上限（元，0 表示不限）", "integer", default=0, minimum=0, maximum=100000),
    PreviewField("language", "语言", "select", options=(("", "不限"), ("zh", "支持中文"))),
    PreviewField("players", "玩法", "select", options=(("", "不限"), ("单人", "单人"), ("联机", "联机"))),
    PreviewField("genre", "类型", "select",
                 options=(("", "不限"), *((g, g) for g in GENRES if not g.isascii())),
                 aliases=tuple(g for g in GENRES if g.isascii())),
)
PREVIEWS = (
    PreviewSpec("steam_price", "Steam 游戏价格", preview,
                (PreviewField("query", "游戏名称或商店链接", required=True, maximum=500),)),
    PreviewSpec("steam_deals", "Steam 优惠推荐", preview, _FILTERS),
    PreviewSpec("steam_new", "Steam 新游", preview, _FILTERS),
)


PLUGIN = PluginSpec("steam", "Steam史低与推荐", {"steam": "史低 游戏名/AppID/链接，优惠，新游；支持预算/类型/单人/联机/中文/页码"}, handle, group_direct=("steam",),
                    previews=PREVIEWS,
                    agent_tools=(DEALS,),
                    config_keys=("ITAD_API_KEY", "STEAM_MIN_DISCOUNT", "STEAM_AUTO_PUSH", "STEAM_DIGEST_HOUR",
                                 "STEAM_NEW_DAYS", "STEAM_RECOMMEND_MIN_POSITIVE", "STEAM_RECOMMEND_MIN_REVIEWS"))
