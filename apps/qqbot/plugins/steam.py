from apps.qqbot.registry import PluginSpec
import hashlib
import json
import uuid


async def handle(ctx, command, argument):
    parts = argument.split()
    if parts and parts[0] in {"subscribe", "unsubscribe", "订阅", "退订"}:
        if ctx.kind != "private" or ctx.user_id != ctx.settings.owner_qq:
            return "请由主人在私聊中管理订阅。"
        if len(parts) != 2 or not parts[1].isdigit():
            return "用法：/steam subscribe 群号 或 /steam unsubscribe 群号"
        group = int(parts[1])
        if parts[0] in {"subscribe", "订阅"}:
            if group not in ctx.allowed_groups:
                return "请先用 /group allow 群号 将该群加入允许名单。"
            ctx.steam.subscribe("group", group)
            return "已开启该群的Steam提醒。"
        ctx.steam.unsubscribe("group", group)
        return "已关闭该群的Steam提醒。"
    if parts and parts[0] == "查询":
        argument = argument.lstrip()[len("查询"):].strip()
    rows = await ctx.steam.prepare_query(argument)
    if not ctx.router._permitted(ctx.request):
        return None
    if ctx.kind == "group" and rows:
        request = ctx.request
        identity = [request.bot_id, request.target_id, request.user_id, request.message_id, request.message_time]
        request_id = (hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:24]
                      if request.message_id is not None else uuid.uuid4().hex)
        ctx.blacklist.remember_notification("steam:query:" + request_id, request.target_id, request.user_id)
        ctx.steam.enqueue_group_query(request.target_id, request_id, rows)
        return None
    return ctx.steam.query_text(argument, rows=rows)


PLUGIN = PluginSpec("steam", "Steam国区折扣", {"steam": "群内直接查询折扣，主人私聊管理订阅"}, handle,
                    config_keys=("ITAD_API_KEY", "STEAM_MIN_DISCOUNT", "STEAM_DIGEST_HOUR"))
