from apps.qqbot.registry import BackgroundTaskSpec, PluginSpec

from packages.core.tibo_sections import LABELS

SECTIONS = {"重置": "reset", "动态": "product", "全部": "all", "gpt": "product", "codex": "product"}

GUIDE = """Tibo 推特监控 · 仅限主人私聊管理
#tibo 订阅 群号 [群号...] [重置|动态|全部]
重置含手动次数，动态为其他 GPT / Codex 公告。新订阅默认全部。
#tibo 取消 群号 [群号...] 取消订阅
#tibo 列表 查看订阅群
#tibo 状态 查看数据源和检查状态
#tibo 检查 立即检查一次
#tibo 补发今天 补发北京时间今天的公告到现有订阅群
#tibo 最近 查看最近识别到的公告
#feature tibo on|off 开启或关闭监控
首次检查只建立基线。之后推送额度、套餐、功能和重要进度变化，同一推文不重复推送。
能确定的时间统一换算为北京时间，推算日期会标明。在管理页「日报与公告」可核对证据或只做预览。"""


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
    if parts in (["补发今天"],["补发","今天"]):
        result = await service.backfill_today()
        errors = {"disabled":"Tibo 监控已关闭，未补发。","idle":"没有可用的订阅群，未补发。",
                  "source_error":"暂时无法读取推文，未补发，请稍后重试。",
                  "model_error":"公告识别暂不可用，未补发，请稍后重试。"}
        if result["state"] in errors:
            return errors[result["state"]]
        return (f"已检查北京时间今天的 {result['posts']} 条推文，识别到 {result['announcements']} 条公告。"
                f"向 {result['groups']} 个订阅群新增排队 {result['queued']} 条通知，已有记录不重复发送。")
    if parts[0] in {"订阅","添加","subscribe","取消","删除","unsubscribe"}:
        subscribing = parts[0] in {"订阅","添加","subscribe"}
        section = SECTIONS.get(parts[-1].lower()) if subscribing else None
        if section:
            parts.pop()
        if len(parts) < 2 or any(not value.isascii() or not value.isdigit() or len(value) > 19 for value in parts[1:]):
            return "请填写有效的群号，例如 #tibo 订阅 10001。"
        groups = list(dict.fromkeys(int(value) for value in parts[1:]))
        if any(not 0 < gid < 2 ** 63 for gid in groups):
            return "请填写有效的 QQ 群号。"
        if subscribing:
            try:
                added = service.subscribe(groups, section=section)
            except ValueError as exc:
                return str(exc)
            reply = f"新增 {added} 个订阅群。首次成功检查只建立基线，不补发旧推文；后续可确定的时刻均按北京时间展示。"
            if section:
                reply = f"已将 {len(groups)} 个群设为「{LABELS[section]}」。新增 {added} 个订阅群，首次检查不补发旧推文。"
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
    if state in {"source_error","source_stale","model_error"}:
        raise RuntimeError(state)


PLUGIN = PluginSpec(
    "tibo", "Tibo 额度、套餐与新功能公告", {"tibo":"管理 Tibo 推特公告订阅"}, handle,
    owner_only=True, private_only=True, manage_when_disabled=True, guide=GUIDE,
    config_keys=("TIBO_ENABLED","TIBO_POLL_SECONDS"),
    background_tasks=(BackgroundTaskSpec("watch",60,collect,run_when_disabled=True),),
)
