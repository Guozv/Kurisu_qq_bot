from apps.qqbot.registry import PluginSpec
import hashlib
import json
import uuid

from packages.core.chat import ConversationScope
from services.steam_notifier.catalog import SteamDataError
from services.steam_notifier.queries import USAGE, parse_query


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
        result = await ctx.steam.queries.query(query)
    except (ValueError, SteamDataError) as exc:
        return str(exc)
    if not ctx.router._permitted(ctx.request):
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


PLUGIN = PluginSpec("steam", "Steam史低与推荐", {"steam": "史低 游戏名/AppID/链接，优惠，新游；支持预算/类型/单人/联机/中文/页码"}, handle,
                    config_keys=("ITAD_API_KEY", "STEAM_MIN_DISCOUNT", "STEAM_AUTO_PUSH", "STEAM_DIGEST_HOUR",
                                 "STEAM_NEW_DAYS", "STEAM_RECOMMEND_MIN_POSITIVE", "STEAM_RECOMMEND_MIN_REVIEWS"))
