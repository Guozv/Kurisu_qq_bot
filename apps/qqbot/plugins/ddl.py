from apps.qqbot.registry import PluginSpec


async def handle(ctx, command, argument):
    return await ctx.reminders.handle(ctx.settings.owner_qq, argument or "list")


PLUGIN = PluginSpec("ddl", "私人DDL", {"ddl": "添加、查询、修改、完成或删除DDL"}, handle,
                    owner_only=True, private_only=True, config_keys=("DDL_ENABLED", "DDL_POLL_SECONDS"))
