from apps.qqbot.registry import PluginSpec
from packages.core.bilibili import BiliError

USAGE = ("发送 #bili 视频链接或BV号即可下载。\n"
         "链接中的 ?p=2 指定分P，默认P1。画质720p以内，单文件最多300MB。\n"
         "#bili 状态 [任务号]\n#bili 取消 任务号\n#bili 重发 任务号 [文件]")


async def handle(ctx, command, argument):
    parts = argument.split()
    if not parts or argument in {"help", "帮助"}:
        return USAGE
    request = ctx.request
    scope = f"{request.bot_id}:{request.kind}:{request.target_id}"
    if parts[0] == "状态":
        if len(parts) > 2 or len(parts) == 2 and not parts[1].isdigit():
            return USAGE
        return ctx.bili.status(scope, request.user_id, int(parts[1]) if len(parts) == 2 else None)
    if parts[0] in {"取消", "重发"}:
        if (not 2 <= len(parts) <= 3 or not parts[1].isdigit()
                or len(parts) == 3 and (parts[0] != "重发" or parts[2] != "文件")):
            return USAGE
        identifier = int(parts[1])
        if parts[0] == "取消":
            return ctx.bili.cancel(identifier, scope, request.user_id)
        return ctx.bili.resend(identifier, scope, request.user_id, force_file=len(parts) == 3)
    try:
        identifier = ctx.bili.submit(request, argument)
    except BiliError as exc:
        return str(exc)
    return f"任务 #{identifier} 已加入下载队列。发送 #bili 状态 {identifier} 可查看进度。"


PLUGIN = PluginSpec("bili", "B站视频下载", {"bili": "链接或BV号下载视频，查看状态、取消或重发"}, handle, group_direct=("bili",),
                    config_keys=("BILI_ENABLED", "BILI_MAX_FILE_BYTES", "BILI_VIDEO_MAX_BYTES"))
