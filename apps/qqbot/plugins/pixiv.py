from apps.qqbot.registry import PluginSpec
from packages.core.pixiv import PixivError

USAGE = ("/pixiv PID或作品链接 [页码] [-n]\n"
         "私聊或允许的群可加 -n，仅本次静态作品发送原图、跳过混淆。\n"
         "别名 /pid，单图直发、多图合并转发，默认最多20页。\n"
         "静态插画与漫画。R-18 作品启用审核后，仅发送通过非色情成人体态参考审核的混淆结果。\n"
         "/pixiv 状态 [任务号]\n/pixiv 取消 任务号\n/pixiv 重发 任务号\n"
         "/pixiv 重发 任务号 文件 — 将普通单页插画作为原图附件重发")


async def handle(ctx, command, argument):
    parts = argument.split()
    if not parts or argument in {"help", "帮助"}:
        return USAGE
    req = ctx.request
    scope = f"{req.bot_id}:{req.kind}:{req.target_id}"
    if parts[0] == "状态":
        if len(parts) > 2 or len(parts) == 2 and not parts[1].isdigit():
            return USAGE
        return ctx.pixiv.status(scope, req.user_id, int(parts[1]) if len(parts) == 2 else None)
    if parts[0] in {"取消", "重发"}:
        as_file = parts[0] == "重发" and len(parts) == 3 and parts[2] == "文件"
        if (len(parts) != 2 and not as_file) or not parts[1].isdigit():
            return USAGE
        if parts[0] == "取消":
            return ctx.pixiv.cancel(int(parts[1]), scope, req.user_id)
        return ctx.pixiv.resend(int(parts[1]), scope, req.user_id, as_file=as_file)
    try:
        identifier = ctx.pixiv.submit(req, argument)
    except PixivError as exc:
        return str(exc)
    return f"Pixiv 任务 #{identifier} 已加入队列。使用 /pixiv 状态 {identifier} 查看进度。"


PLUGIN = PluginSpec("pixiv", "Pixiv 普通作品下载",
                    {"pixiv": "PID或作品链接下载图片，查看状态、取消或重发", "pid": "Pixiv 下载命令别名"},
                    handle, config_keys=("PIXIV_ENABLED", "PIXIV_MAX_PAGES", "PIXIV_MAX_IMAGE_BYTES"))
