import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from apps.qqbot.registry import BackgroundTaskSpec, PluginSpec
from packages.core.cs_hltv import HltvError, parse_hltv_subscription_url


USAGE = (
    "CS2 赛果速报、Top 20 追踪与今日赛程\n"
    "#cs 赛程 [群号] · 群里直接发，私聊需带群号（也可写 #cs 今日赛程）\n"
    "#cs top20 [年份] · 查看 HLTV 年度 Top 20 已公布名单（群内与私聊均可用）\n"
    "#cs 关注 群号 赛事|战队 HLTV链接\n"
    "#cs 关注 群号 top20 · 订阅 HLTV 年度 Top 20 实时公布推送\n"
    "#cs 取消 群号 赛事|战队 HLTV链接  或  #cs 取消 群号 top20\n"
    "#cs 列表 [群号] · #cs 状态\n"
    "赛程只显示该群关注的比赛。目标群须先加入允许名单；自动采集由 #feature cs on|off 控制。"
)
KINDS = {"赛事": "event", "战队": "team"}
KIND_LABELS = {value: label for label, value in KINDS.items()}
SCHEDULE_WORDS = {"赛程", "今日"}
SCHEDULE_LIMIT = 20
SOURCE_ERRORS = {
    "blocked": "HLTV 返回验证页，暂时无法查询赛程。",
    "rate_limited": "HLTV 限流，请稍后再试。",
    "network": "HLTV 暂时无法访问。",
    "invalid": "HLTV 页面结构无法确认。",
}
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


def _format_schedule(matches, timezone):
    zone = ZoneInfo(timezone)
    lines = [f"今日赛程（{datetime.now(zone):%m-%d}）"]
    for item in matches[:SCHEDULE_LIMIT]:
        when = (datetime.fromtimestamp(item.start_at, zone).strftime("%H:%M")
                if item.start_at is not None else "时间待定")
        teams = " vs ".join(item.teams) if item.teams else f"比赛 {item.match_id}"
        note = "（进行中）" if item.state == "live" else ""
        lines.append(f"{when}  {teams}{note}")
        stage = (item.stage or "")[:110]
        detail = " · ".join(piece for piece in (item.event_name, stage) if piece)
        lines.append(f"    赛事：{detail or '待确认'}")
    if len(matches) > SCHEDULE_LIMIT:
        lines.append(f"显示前 {SCHEDULE_LIMIT} 场，共 {len(matches)} 场。")
    else:
        lines.append(f"共 {len(matches)} 场。")
    return "\n".join(lines)


async def _schedule(ctx, parts):
    service = ctx.router.cs
    if ctx.kind == "group":
        if len(parts) != 1:
            return "在群里直接发送 #cs 赛程 即可。"
        group = ctx.request.target_id
    else:
        if len(parts) != 2:
            return "用法：#cs 赛程 群号"
        try:
            group = _group_id(parts[1])
        except ValueError as exc:
            return str(exc)
        if group not in ctx.allowed_groups:
            return "群号不在允许名单中。"
    if not service.subscriptions(group):
        return "这个群还没有关注任何赛事或战队，先让主人添加订阅。"
    try:
        matches = await service.schedule(group)
    except ValueError:
        return "群号不在允许名单中。"
    except HltvError as exc:
        return SOURCE_ERRORS.get(exc.code, "HLTV 暂时无法查询赛程。")
    if not matches:
        return "今天没有这个群关注的比赛。"
    return _format_schedule(matches, ctx.settings.timezone)


async def handle(ctx, command, argument):
    service = ctx.router.cs
    parts = argument.split()
    if parts == ["今日赛程"]:
        parts = ["赛程"]
    if parts and parts[0].casefold() == "top20":
        if len(parts) > 2:
            return "用法：#cs top20 [年份，如 2025]"
        year = None
        if len(parts) == 2:
            if not re.fullmatch(r"20[0-9]{2}", parts[1]) or not 2013 <= int(parts[1]) <= 2099:
                return "用法：#cs top20 [年份，如 2025]"
            year = int(parts[1])
        return await service.top20.board(year)
    if parts and parts[0] in SCHEDULE_WORDS:
        if len(parts) > 2:
            return "用法：群里 #cs 赛程，私聊 #cs 赛程 群号。"
        return await _schedule(ctx, parts)
    owner_private = ctx.user_id == ctx.settings.owner_qq and ctx.kind == "private"
    if not owner_private:
        return "这个功能仅供主人在私聊中使用。"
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
        t20 = service.top20.status()
        t20_year = f"（最近收录 {t20['latest_year']} 年 {t20['published_count']}/20）" if t20.get("latest_year") else ""
        lines.append(f"Top 20 追踪：{STATE_LABELS.get(t20['state'], '等待采集')}，订阅群 {t20['subscriptions']} 个{t20_year}。")
        return "\n".join(lines)
    if parts and parts[0] == "列表" and len(parts) <= 2:
        try:
            group = _group_id(parts[1]) if len(parts) == 2 else None
        except ValueError as exc:
            return str(exc)
        rows = service.subscriptions(group)
        t20_subs = service.top20.subscriptions(group)
        if not rows and not t20_subs:
            return "没有 CS2 订阅。"
        entries = [f"群 {row['group_id']} · {KIND_LABELS[row['kind']]} {row['source_id']}" for row in rows[:50]]
        for row in t20_subs[:50]:
            entries.append(f"群 {row['group_id']} · HLTV Top 20 公布追踪")
        return "CS2 群订阅\n" + "\n".join(entries[:50]) + ("\n只显示前 50 条，可按群查询。" if len(entries) > 50 else "")
    if len(parts) == 3 and parts[0] in {"关注", "取消"} and parts[2].casefold() == "top20":
        try:
            group = _group_id(parts[1])
        except ValueError as exc:
            return str(exc)
        if parts[0] == "关注" and group not in ctx.allowed_groups:
            return "目标群尚未加入允许名单。"
        if parts[0] == "取消":
            return "已取消 Top 20 追踪。" if service.top20.unsubscribe(group) else "没有开启 Top 20 追踪。"
        try:
            added = service.top20.subscribe(group)
        except ValueError:
            return "无法添加订阅，请核对群允许名单。"
        return "已开启 HLTV Top 20 追踪。" if added else "该群已开启 HLTV Top 20 追踪。"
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


async def refresh_stages(router):
    await router.cs.refresh_chat_stage()


async def collect_top20(router):
    await router.cs.top20.tick()


PLUGIN = PluginSpec(
    "cs", "CS2 赛果订阅、Top 20 追踪与今日赛程", {"cs": "查看今日赛程、Top 20 榜单，或管理 HLTV 订阅"}, handle,
    owner_only=False, private_only=False, config_keys=("CS_ENABLED",),
    background_tasks=(BackgroundTaskSpec("hltv", 5, collect, run_when_disabled=True),
                      BackgroundTaskSpec("stages", 60, refresh_stages),
                      BackgroundTaskSpec("top20", 120, collect_top20, run_when_disabled=True)),
    guide=USAGE, manage_when_disabled=True,
)
