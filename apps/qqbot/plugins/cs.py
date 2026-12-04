import re
import time

from apps.qqbot.registry import BackgroundTaskSpec, PluginSpec
from packages.core.cs_hltv import HltvError, parse_hltv_subscription_url


USAGE = (
    "CS2 赛果速报（仅主人私聊管理）\n"
    "/cs 关注 群号 赛事|战队 HLTV链接\n"
    "/cs 取消 群号 赛事|战队 HLTV链接\n"
    "/cs 列表 [群号] · /cs 状态\n"
    "目标群须先加入允许名单。自动采集默认关闭，由 /feature cs on|off 控制。"
)
KINDS = {"赛事": "event", "战队": "team"}
KIND_LABELS = {value: label for label, value in KINDS.items()}
STATE_LABELS = {
    "disabled": "自动采集已关闭",
    "idle": "没有生效的群订阅",
    "ready": "已连接 HLTV",
    "awaiting_first_poll": "等待首次采集",
    "blocked": "HLTV 返回验证页或拒绝访问，已暂停采集",
    "rate_limited": "HLTV 限流，等待恢复",
    "network_error": "HLTV 暂时无法访问",
    "invalid_feed": "HLTV 页面结构无法确认，未发送战报",
}


def _group_id(value):
    if not re.fullmatch(r"[1-9][0-9]{0,18}", value) or int(value) >= 2**63:
        raise ValueError("请填写有效的 QQ 群号。")
    return int(value)


async def handle(ctx, command, argument):
    service = ctx.router.cs
    parts = argument.split()
    if parts == ["状态"]:
        status = service.status()
        lines = [STATE_LABELS.get(status["state"], "等待采集"),
                 f"订阅规则 {status['subscriptions']} 条，正在追踪 {status['tracked_matches']} 场。"]
        now = time.time()
        if status.get("last_success_at"):
            lines.append(f"上次成功获取在 {max(0, int(now - status['last_success_at']))} 秒前。")
        retry_at = status.get("retry_at") or 0
        if retry_at > now:
            lines.append(f"{int(retry_at - now) + 1} 秒后再检查。")
        return "\n".join(lines)
    if parts and parts[0] == "列表" and len(parts) <= 2:
        try:
            group = _group_id(parts[1]) if len(parts) == 2 else None
        except ValueError as exc:
            return str(exc)
        rows = service.subscriptions(group)
        if not rows:
            return "没有 CS2 订阅。"
        return "CS2 群订阅\n" + "\n".join(
            f"群 {row['group_id']} · {KIND_LABELS[row['kind']]} {row['source_id']}" for row in rows[:50]
        ) + ("\n只显示前 50 条，可按群查询。" if len(rows) > 50 else "")
    if len(parts) == 4 and parts[0] in {"关注", "取消"} and parts[2] in KINDS:
        try:
            group = _group_id(parts[1])
        except ValueError as exc:
            return str(exc)
        if parts[0] == "关注" and group not in ctx.allowed_groups:
            return "目标群尚未加入允许名单。"
        kind = KINDS[parts[2]]
        try:
            source_id = parse_hltv_subscription_url(parts[3], kind)
        except (ValueError, HltvError):
            return "请给出与订阅类型相符的 HLTV 赛事或战队链接。"
        if parts[0] == "取消":
            return "已取消订阅。" if service.unsubscribe(group, kind, source_id) else "没有这条订阅。"
        try:
            added = service.subscribe(group, kind, source_id)
        except ValueError:
            return "无法添加订阅，请核对群允许名单和链接。"
        return "已添加 CS2 订阅。" if added else "这条订阅已存在。"
    return USAGE


async def collect(router):
    await router.cs.tick()


PLUGIN = PluginSpec(
    "cs", "CS2 赛果订阅与群播报", {"cs": "管理 HLTV 赛果订阅"}, handle,
    owner_only=True, private_only=True, config_keys=("CS_ENABLED",),
    background_tasks=(BackgroundTaskSpec("hltv", 5, collect, run_when_disabled=True),),
    guide=USAGE, manage_when_disabled=True,
)
