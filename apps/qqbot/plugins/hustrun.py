from apps.qqbot.registry import PluginSpec
from packages.core.hustrun import HustError


async def handle(ctx, command, argument):
    try:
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
