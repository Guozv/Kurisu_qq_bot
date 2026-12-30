import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from apps.qqbot.registry import BackgroundTaskSpec, PluginSpec
from packages.core.plugin_queries import PreviewField, PreviewSpec
from packages.core.cs_hltv import HltvError, parse_hltv_subscription_url


USAGE = (
    "CS2 赛果速报、Top 20 追踪与今日赛程\n"
    "#cs 赛程 [群号] · 群里直接发，私聊需带群号（也可写 #cs 今日赛程）\n"
    "#cs top20 [年份] · 查看 HLTV 年度 Top 20 已公布名单（群内与私聊均可用）\n"
    "#cs 订阅群 [加|删 群号...] · 查看或配置默认 CS 订阅群名单\n"
    "#cs 大赛 [刷新] [数量] · 查看 HLTV 近期大赛编号与订阅状态\n"
    "#cs 一键关注 [订阅群|全部|群号] [编号/1-5/近期 数量] · 一键批量订阅近期大赛（默认订阅群前 5 场）\n"
    "#cs 一键取消 [订阅群|全部|群号] 编号/1-5/近期 数量 · 一键批量退订大赛\n"
    "#cs 关注 群号|订阅群|全部 赛事|战队 HLTV链接（或 top20）\n"
    "#cs 取消 群号|订阅群|全部 赛事|战队 HLTV链接（或 top20）\n"
    "#cs 列表 [群号] · #cs 状态\n"
    "赛程只显示该群关注的比赛。目标群须先加入允许名单；自动采集由 #feature cs on|off 控制。"
)
KINDS = {"赛事": "event", "战队": "team"}
KIND_LABELS = {value: label for label, value in KINDS.items()}
SCHEDULE_WORDS = {"赛程", "今日"}
GROUP_LIST_ALIASES = {"订阅群", "cs群", "默认群"}
ALL_GROUPS_ALIASES = {"全部", "所有群", "all"}
BIG_EVENTS_WORDS = {"大赛", "近期大赛", "大赛列表"}
ONE_CLICK_ADD = {"一键关注", "一键订阅", "一键添加"}
ONE_CLICK_DEL = {"一键取消", "一键退订"}
ADD_WORDS = {"加", "添加", "add"}
REMOVE_WORDS = {"删", "删除", "移除", "del", "remove"}
BIG_EVENTS_DEFAULT = 10
BIG_EVENTS_MAX = 20
ONE_CLICK_DEFAULT_COUNT = 5
ONE_CLICK_MAX_COUNT = 15
SCHEDULE_LIMIT = 20
SOURCE_ERRORS = {
    "blocked": "HLTV 返回验证页，暂时无法查询。",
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


def _group_summary(groups) -> str:
    if len(groups) <= 10:
        return "、".join(str(g) for g in groups)
    head = "、".join(str(g) for g in groups[:10])
    return f"{head} 等 {len(groups)} 个群"


def _resolve_targets(token: str, ctx, service, *, allow_unlisted: bool = False) -> tuple[list[int], str]:
    key = token.casefold()
    if key in GROUP_LIST_ALIASES:
        groups = service.subscriber_groups()
        if not groups:
            raise ValueError("当前还没有配置 CS 订阅群，请先发送 #cs 订阅群 加 群号（或改用 全部）。")
        return groups, f"{len(groups)} 个 CS 订阅群"
    if key in ALL_GROUPS_ALIASES:
        groups = sorted(ctx.allowed_groups)
        if not groups:
            raise ValueError("当前允许名单里没有群。")
        return groups, f"全部 {len(groups)} 个允许群"
    group = _group_id(token)
    if not allow_unlisted and group not in ctx.allowed_groups:
        raise ValueError("目标群尚未加入允许名单。")
    return [group], f"群 {group}"


def _is_target_token(token: str, allowed_groups) -> bool:
    if token.casefold() in GROUP_LIST_ALIASES | ALL_GROUPS_ALIASES:
        return True
    if re.fullmatch(r"[1-9][0-9]{0,18}", token) and int(token) < 2**63:
        num = int(token)
        return num in allowed_groups or num > 50
    return False


def _parse_indices(tokens: list[str], total: int) -> list[int]:
    if total <= 0:
        raise ValueError("当前没有可选的 HLTV 大赛。")
    selected: list[int] = []
    raw_items = [item for tok in tokens for item in re.split(r"[,，]+", tok) if item]
    if not raw_items:
        raise ValueError(f"请填写大赛编号（1-{total}），例如 1 2 3 或 1-5。")
    for item in raw_items:
        range_match = re.fullmatch(r"([1-9][0-9]{0,4})-([1-9][0-9]{0,4})", item)
        if range_match:
            start, end = int(range_match[1]), int(range_match[2])
            if start > end:
                raise ValueError("赛事编号范围格式不对，请使用如 1-5。")
            if start < 1 or end > total:
                raise ValueError(f"大赛编号超出范围，当前共有 {total} 场大赛（有效范围 1-{total}）。")
            for idx in range(start, end + 1):
                if idx not in selected:
                    selected.append(idx)
            continue
        if re.fullmatch(r"[1-9][0-9]{0,4}", item):
            idx = int(item)
            if not 1 <= idx <= total:
                raise ValueError(f"大赛编号超出范围，当前共有 {total} 场大赛（有效范围 1-{total}）。")
            if idx not in selected:
                selected.append(idx)
            continue
        raise ValueError("赛事编号格式不对，请填写数字或范围（如 1 2 3 或 1-5）。")
    return selected[:ONE_CLICK_MAX_COUNT]


def _format_event_dates(ev, zone) -> str:
    if ev.start_at is None:
        return "时间待定"
    start_dt = datetime.fromtimestamp(ev.start_at, zone)
    if ev.end_at is None or ev.end_at == ev.start_at:
        return start_dt.strftime("%Y-%m-%d")
    end_dt = datetime.fromtimestamp(ev.end_at, zone)
    if start_dt.date() == end_dt.date():
        return start_dt.strftime("%Y-%m-%d")
    if start_dt.year == end_dt.year:
        return f"{start_dt:%Y-%m-%d}~{end_dt:%m-%d}"
    return f"{start_dt:%Y-%m-%d}~{end_dt:%Y-%m-%d}"


def _handle_subscriber_groups(ctx, service, args: list[str]) -> str:
    if not args or args == ["列表"]:
        groups = service.subscriber_groups()
        if not groups:
            return "CS 订阅群名单为空。发送 #cs 订阅群 加 群号 添加允许名单内的群。"
        lines = [f"CS 订阅群名单（共 {len(groups)} 个）"]
        for gid in groups:
            rule_count = len(service.subscriptions(gid))
            t20 = " · Top20" if service.top20.subscriptions(gid) else ""
            lines.append(f"群 {gid} · 赛事/战队 {rule_count} 条{t20}")
        lines.append("管理：#cs 订阅群 加 群号1 群号2  或  #cs 订阅群 删 群号")
        return "\n".join(lines)
    action = args[0].casefold()
    raw_ids = args[1:]
    if action not in ADD_WORDS | REMOVE_WORDS or not raw_ids:
        return "用法：#cs 订阅群 [列表] | #cs 订阅群 加 群号1 [群号2...] | #cs 订阅群 删 群号1 [群号2...]"
    parsed: list[int] = []
    for raw in raw_ids:
        try:
            gid = _group_id(raw)
        except ValueError as exc:
            return str(exc)
        if gid not in parsed:
            parsed.append(gid)
    if action in ADD_WORDS:
        added, existing, denied = [], [], []
        for gid in parsed:
            if gid not in ctx.allowed_groups:
                denied.append(gid)
                continue
            if service.add_subscriber_group(gid):
                added.append(gid)
            else:
                existing.append(gid)
        parts = []
        if added:
            parts.append(f"已加入 CS 订阅群：{_group_summary(added)}")
        if existing:
            parts.append(f"已在名单中：{_group_summary(existing)}")
        if denied:
            parts.append(f"未在允许名单中（需先 #group allow）：{_group_summary(denied)}")
        parts.append(f"当前 CS 订阅群共 {len(service.subscriber_groups())} 个。")
        return "\n".join(parts)
    removed, missing = [], []
    for gid in parsed:
        if service.remove_subscriber_group(gid):
            removed.append(gid)
        else:
            missing.append(gid)
    parts = []
    if removed:
        parts.append(f"已移出 CS 订阅群：{_group_summary(removed)}")
    if missing:
        parts.append(f"不在名单中：{_group_summary(missing)}")
    parts.append(f"仅移出 CS 订阅群名单，不取消该群已有订阅。当前共 {len(service.subscriber_groups())} 个。")
    return "\n".join(parts)


async def _handle_big_events(ctx, service, args: list[str]) -> str:
    refresh = False
    limit = BIG_EVENTS_DEFAULT
    seen_limit = False
    for tok in args:
        if tok == "刷新" and not refresh:
            refresh = True
        elif not seen_limit and re.fullmatch(r"[1-9][0-9]{0,2}", tok) and 1 <= int(tok) <= BIG_EVENTS_MAX:
            limit = int(tok)
            seen_limit = True
        else:
            return f"用法：#cs 大赛 [刷新] [数量，1-{BIG_EVENTS_MAX}]"
    try:
        events = await service.big_events(refresh=refresh)
    except HltvError as exc:
        return SOURCE_ERRORS.get(exc.code, "HLTV 暂时无法查询。")
    if not events:
        return "HLTV 近期大赛列表为空，请稍后再试。"
    zone = ZoneInfo(getattr(ctx.settings, "timezone", "Asia/Hong_Kong"))
    sub_groups = service.subscriber_groups()
    sub_set = set(sub_groups)
    counts: dict[int, int] = {}
    if sub_set:
        for row in service.subscriptions():
            if row["kind"] == "event" and row["group_id"] in sub_set:
                counts[row["source_id"]] = counts.get(row["source_id"], 0) + 1
    shown = events[:limit]
    lines = [f"HLTV 近期大赛（共 {len(events)} 场，显示前 {len(shown)} 场）"]
    for idx, ev in enumerate(shown, 1):
        tags = []
        if ev.ongoing:
            tags.append("[进行中]")
        if sub_set:
            done = counts.get(ev.event_id, 0)
            if done == len(sub_set):
                tags.append("[已全群订阅]")
            elif done > 0:
                tags.append(f"[已订 {done}/{len(sub_set)} 群]")
        prefix = f"{''.join(tags)} " if tags else ""
        meta = [_format_event_dates(ev, zone)]
        if ev.location:
            meta.append(ev.location)
        if ev.prize:
            meta.append(ev.prize)
        lines.append(f"{idx}. {prefix}{ev.name} (ID {ev.event_id})")
        lines.append(f"    {' · '.join(meta)}")
    lines.append(f"发送 #cs 一键关注 1 2 3（或 1-5）订阅选中赛事，或直接发 #cs 一键关注 订阅前 {ONE_CLICK_DEFAULT_COUNT} 场大赛。")
    return "\n".join(lines)


def _format_top20_batch(service, groups: list[int], target_label: str, *, is_add: bool) -> str:
    if is_add:
        try:
            res = service.top20.subscribe_groups(groups)
        except ValueError as exc:
            return str(exc)
        return (f"已为 {target_label} 开启 HLTV Top 20 追踪（新增 {res['added']} 群，已存在 {res['existing']} 群）："
                f"{_group_summary(res['groups'])}")
    res = service.top20.unsubscribe_groups(groups)
    return (f"已为 {target_label} 取消 HLTV Top 20 追踪（取消 {res['removed']} 群，原未订阅 {res['missing']} 群）："
            f"{_group_summary(res['groups'])}")


def _format_source_batch(service, groups: list[int], target_label: str, kind: str, source_id: int, *, is_add: bool) -> str:
    kind_label = KIND_LABELS[kind]
    if is_add:
        try:
            res = service.subscribe_groups(groups, kind, [source_id])
        except ValueError as exc:
            return str(exc)
        return (f"已为 {target_label} 添加 CS2 {kind_label}订阅（ID {source_id}，新增 {res['added']} 群，已存在 {res['existing']} 群）："
                f"{_group_summary(res['groups'])}")
    res = service.unsubscribe_groups(groups, kind, [source_id])
    return (f"已为 {target_label} 取消 CS2 {kind_label}订阅（ID {source_id}，取消 {res['removed']} 群，原未订阅 {res['missing']} 群）："
            f"{_group_summary(res['groups'])}")


async def _handle_one_click(ctx, service, parts: list[str]) -> str:
    is_add = parts[0] in ONE_CLICK_ADD
    rest = parts[1:]
    if rest and _is_target_token(rest[0], ctx.allowed_groups):
        target_tok, rest = rest[0], rest[1:]
    else:
        target_tok = "订阅群"
    try:
        groups, target_label = _resolve_targets(target_tok, ctx, service, allow_unlisted=not is_add)
    except ValueError as exc:
        return str(exc)

    if rest and rest[0].casefold() == "top20":
        if len(rest) != 1:
            return f"用法：#cs {parts[0]} [订阅群|全部|群号] top20"
        return _format_top20_batch(service, groups, target_label, is_add=is_add)

    if rest and rest[0] in KINDS:
        if len(rest) != 2:
            return f"用法：#cs {parts[0]} [订阅群|全部|群号] 赛事|战队 HLTV链接"
        kind = KINDS[rest[0]]
        try:
            source_id = parse_hltv_subscription_url(rest[1], kind)
        except (ValueError, HltvError):
            return "请给出与订阅类型相符的 HLTV 赛事或战队链接。"
        return _format_source_batch(service, groups, target_label, kind, source_id, is_add=is_add)

    try:
        events = await service.big_events()
    except HltvError as exc:
        return SOURCE_ERRORS.get(exc.code, "HLTV 暂时无法查询。")
    if not events:
        return "HLTV 近期大赛列表为空，暂时无法一键操作。"

    if not rest:
        if not is_add:
            return "请指定要取消的赛事编号，如 #cs 一键取消 1 2 或 #cs 一键取消 1-5。"
        selected = list(events[:ONE_CLICK_DEFAULT_COUNT])
    elif rest[0] == "近期":
        if len(rest) > 2:
            return f"用法：#cs {parts[0]} [订阅群|全部|群号] 近期 [数量，1-{ONE_CLICK_MAX_COUNT}]"
        if len(rest) == 2:
            if not re.fullmatch(r"[1-9][0-9]{0,2}", rest[1]) or not 1 <= int(rest[1]) <= ONE_CLICK_MAX_COUNT:
                return f"近期数量请填写 1-{ONE_CLICK_MAX_COUNT} 的整数。"
            count = int(rest[1])
        else:
            count = ONE_CLICK_DEFAULT_COUNT
        selected = list(events[:count])
    else:
        try:
            indices = _parse_indices(rest, len(events))
        except ValueError as exc:
            return str(exc)
        selected = [events[idx - 1] for idx in indices]

    event_ids = [ev.event_id for ev in selected]
    if is_add:
        try:
            res = service.subscribe_groups(groups, "event", event_ids)
        except ValueError as exc:
            return str(exc)
        lines = [
            f"已为 {target_label} 一键订阅 {len(selected)} 场 HLTV 大赛（新增 {res['added']} 条，已存在 {res['existing']} 条）",
            f"目标群：{_group_summary(res['groups'])}",
        ]
    else:
        res = service.unsubscribe_groups(groups, "event", event_ids)
        lines = [
            f"已为 {target_label} 一键取消 {len(selected)} 场 HLTV 大赛（取消 {res['removed']} 条，原未订阅 {res['missing']} 条）",
            f"目标群：{_group_summary(res['groups'])}",
        ]
    for ev in selected:
        lines.append(f"赛事 {ev.event_id} · {ev.name}")
    return "\n".join(lines)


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


def _top20_year(year):
    if year and (not re.fullmatch(r"20[0-9]{2}", year) or not 2013 <= int(year) <= 2099):
        raise ValueError("年份无效。")
    return int(year) if year else None


async def preview(app, params):
    return await app.cs.top20.board(_top20_year(params.get("year", "")))


async def handle(ctx, command, argument):
    service = ctx.router.cs
    parts = argument.split()
    if parts == ["今日赛程"]:
        parts = ["赛程"]
    if parts and parts[0].casefold() == "top20":
        if len(parts) > 2:
            return "用法：#cs top20 [年份，如 2025]"
        try:
            year = _top20_year(parts[1] if len(parts) == 2 else "")
        except ValueError:
            return "用法：#cs top20 [年份，如 2025]"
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
        lines.append(f"CS 订阅群 {status['subscriber_groups']} 个。")
        return "\n".join(lines)
    if parts and parts[0].casefold() in GROUP_LIST_ALIASES:
        return _handle_subscriber_groups(ctx, service, parts[1:])
    if parts and parts[0] in BIG_EVENTS_WORDS:
        return await _handle_big_events(ctx, service, parts[1:])
    if parts and parts[0] in ONE_CLICK_ADD | ONE_CLICK_DEL:
        return await _handle_one_click(ctx, service, parts)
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
        is_add = parts[0] == "关注"
        if parts[1].casefold() in GROUP_LIST_ALIASES | ALL_GROUPS_ALIASES:
            try:
                groups, target_label = _resolve_targets(parts[1], ctx, service, allow_unlisted=not is_add)
            except ValueError as exc:
                return str(exc)
            return _format_top20_batch(service, groups, target_label, is_add=is_add)
        try:
            group = _group_id(parts[1])
        except ValueError as exc:
            return str(exc)
        if is_add and group not in ctx.allowed_groups:
            return "目标群尚未加入允许名单。"
        if not is_add:
            return "已取消 Top 20 追踪。" if service.top20.unsubscribe(group) else "没有开启 Top 20 追踪。"
        try:
            added = service.top20.subscribe(group)
        except ValueError:
            return "无法添加订阅，请核对群允许名单。"
        return "已开启 HLTV Top 20 追踪。" if added else "该群已开启 HLTV Top 20 追踪。"
    if len(parts) == 4 and parts[0] in {"关注", "取消"} and parts[2] in KINDS:
        is_add = parts[0] == "关注"
        kind = KINDS[parts[2]]
        if parts[1].casefold() in GROUP_LIST_ALIASES | ALL_GROUPS_ALIASES:
            try:
                groups, target_label = _resolve_targets(parts[1], ctx, service, allow_unlisted=not is_add)
            except ValueError as exc:
                return str(exc)
            try:
                source_id = parse_hltv_subscription_url(parts[3], kind)
            except (ValueError, HltvError):
                return "请给出与订阅类型相符的 HLTV 赛事或战队链接。"
            return _format_source_batch(service, groups, target_label, kind, source_id, is_add=is_add)
        try:
            group = _group_id(parts[1])
        except ValueError as exc:
            return str(exc)
        if is_add and group not in ctx.allowed_groups:
            return "目标群尚未加入允许名单。"
        try:
            source_id = parse_hltv_subscription_url(parts[3], kind)
        except (ValueError, HltvError):
            return "请给出与订阅类型相符的 HLTV 赛事或战队链接。"
        if not is_add:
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


async def collect_posters(router):
    from packages.core.top20_posters import tick
    await tick(router.cs.top20,router.chat.gpt_llm)


async def collect_top20(router):
    await router.cs.top20.tick()


PLUGIN = PluginSpec(
    "cs", "CS2 赛果订阅、Top 20 追踪与今日赛程", {"cs": "查看今日赛程、Top 20 榜单，或管理 HLTV 订阅"}, handle, group_direct=("cs",),
    owner_only=False, private_only=False, config_keys=("CS_ENABLED",),
    previews=(PreviewSpec("hltv_top20", "年度 Top 20", preview, (PreviewField("year", "年份", "year"),)),),
    background_tasks=(BackgroundTaskSpec("hltv", 5, collect, run_when_disabled=True),
                      BackgroundTaskSpec("posters", 10, collect_posters),
                      BackgroundTaskSpec("stages", 60, refresh_stages),
                      BackgroundTaskSpec("top20", 120, collect_top20, run_when_disabled=True)),
    guide=USAGE, manage_when_disabled=True,
)
