from apps.qqbot.registry import BackgroundTaskSpec, PluginSpec

GUIDE = """Tibo 推特监控 · 仅限主人私聊管理
#tibo 订阅 群号 [群号...] 添加获准群
#tibo 取消 群号 [群号...] 取消订阅
#tibo 列表 查看订阅群
#tibo 状态 查看数据源和检查状态
#tibo 检查 立即检查一次
#tibo 最近 查看最近识别到的公告
#feature tibo on|off 开启或关闭监控
首次成功检查只建立基线，之后识别额度重置、重置次数发放和新功能上线；同一推文不重复推送。
通知的发布时间和能准确确定的执行时间统一转换为北京时间。"""


async def handle(ctx, command, argument):
    if ctx.kind != "private" or ctx.user_id != ctx.settings.owner_qq or ctx.request.target_id != ctx.user_id:
        return None
    service = ctx.router.tibo
    parts = argument.strip().split()
    if not parts or parts == ["帮助"]:
        return GUIDE
    if parts in (["状态"],["status"],["列表"],["list"]):
        return service.status_text()
    if parts in (["最近"],["latest"]):
        return service.latest()
    if parts in (["检查"],["check"]):
        await service.tick(force=True)
        return service.status_text()
    if parts[0] in {"订阅","添加","subscribe","取消","删除","unsubscribe"}:
        if len(parts) < 2 or any(not value.isascii() or not value.isdigit() or len(value) > 19 for value in parts[1:]):
            return "请填写有效的群号，例如 #tibo 订阅 10001。"
        groups = list(dict.fromkeys(int(value) for value in parts[1:]))
        if any(not 0 < gid < 2 ** 63 for gid in groups):
            return "请填写有效的 QQ 群号。"
        if parts[0] in {"订阅","添加","subscribe"}:
            try:
                added = service.subscribe(groups)
            except ValueError as exc:
                return str(exc)
            reply = f"新增 {added} 个订阅群。首次成功检查只建立基线，不补发旧推文；后续公告时间均为北京时间。"
            if not service.status()["enabled"]:
                reply += "\n当前监控已关闭，发送 #feature tibo on 后开始检查。"
            return reply
        removed = sum(service.unsubscribe_group(gid) for gid in groups)
        return f"已取消 {removed} 个群的 Tibo 订阅，待发送通知一并取消。"
    return GUIDE


async def collect(app):
    state = await app.tibo.tick()
    if state == "waiting":
        state = app.tibo.status()["state"]
    if state in {"source_error","model_error"}:
        raise RuntimeError(state)


PLUGIN = PluginSpec(
    "tibo", "Tibo 额度重置与新功能公告", {"tibo":"管理 Tibo 推特公告订阅"}, handle,
    owner_only=True, private_only=True, manage_when_disabled=True, guide=GUIDE,
    config_keys=("TIBO_ENABLED","TIBO_POLL_SECONDS"),
    background_tasks=(BackgroundTaskSpec("watch",60,collect,run_when_disabled=True),),
)
