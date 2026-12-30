from apps.qqbot.registry import PluginSpec
from packages.core.pixiv import PixivError

USAGE = ("#pixiv PID或作品链接 [页码] [-n]\n"
         "私聊或允许的群可加 -n，仅本次静态作品发送原图、跳过混淆。\n"
         "别名 #pid，图片和任务结果通知均以合并转发发送，默认最多20页。\n"
         "支持静态插画、漫画和动图；动图会转为 GIF 后发送。\n"
         "#novel 小说ID或链接 — 下载普通分级 Pixiv 小说，作为 TXT 文件发送\n"
         "#pixiv 状态 [任务号]\n#pixiv 取消 任务号\n#pixiv 重发 任务号\n"
         "#pixiv 重发 任务号 文件 — 将普通单页插画作为原图附件重发")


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
        ctx.pixiv.submit(req, argument, default_kind="novel" if command == "novel" else "illust")
    except PixivError as exc:
        return str(exc)
    # Stay silent: the job delivers its own status notification.
    return None


PLUGIN = PluginSpec("pixiv", "Pixiv 图片与小说下载",
                    {"pixiv": "PID或作品链接下载插画、漫画、动图，查看状态、取消或重发",
                     "pid": "Pixiv 下载命令别名",
                     "novel": "Pixiv 小说ID或链接下载为 TXT"},
                    handle, group_direct=("pixiv", "pid"), config_keys=("PIXIV_ENABLED", "PIXIV_MAX_PAGES", "PIXIV_MAX_IMAGE_BYTES"))
