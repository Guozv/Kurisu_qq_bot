import asyncio

from apps.qqbot.registry import PluginSpec
from packages.core.hustrun import HustError


async def handle(ctx, command, argument):
    try:
        parts = argument.split()
        if parts and parts[0] in ("路线", "轨迹"):
            from packages.core.hustrun_routes import route_view, render_route, caption
            from packages.core.outbound_media import MediaReply
            if (parts[0] == "路线" and len(parts) != 1) or (parts[0] == "轨迹" and (len(parts) != 2 or not parts[1].isdigit() or len(parts[1]) > 12)):
                return "使用 #校园跑 路线 或 #校园跑 轨迹 任务号。"
            job_id = int(parts[1]) if parts[0] == "轨迹" else None
            store = ctx.router.hustrun
            view = await asyncio.to_thread(route_view, store, ctx.user_id, job_id)
            image = await asyncio.to_thread(render_route, view)
            store.require(ctx.user_id)
            # Recheck ownership/revision after rendering, including cached images.
            await asyncio.to_thread(route_view, store, ctx.user_id, job_id)
            return MediaReply(text=caption(view), image=image)
        return ctx.router.hustrun.command(ctx.user_id, argument)
    except HustError as exc:
        return str(exc)


PLUGIN = PluginSpec(
    "hustrun",
    "HUST校园跑",
    {"hustrun": "校园跑登录、上传、定时及邀请", "校园跑": "HUST校园跑命令"},
    handle,
    private_only=True,
)
