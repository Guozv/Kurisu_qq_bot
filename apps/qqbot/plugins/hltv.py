"""Read-only HLTV skill. The group selection never changes the caller's permissions."""

import asyncio
import re

from apps.qqbot.registry import PluginSpec
from packages.core.plugin_queries import PreviewField, PreviewSpec
from packages.core.chat import ConversationScope
from packages.core.cs_hltv import _source_link
from packages.core.hltv_live import RANKING_CACHE, LiveHltv, LiveUnavailable
from packages.core.hltv_news import HltvNews
from packages.core.hltv_skill import query_hltv
from packages.core.profile_memory import ProfileError

HLTV = "https://www.hltv.org"
MAX_TARGET_LENGTH = 330
USAGE = (
    "HLTV 数据助手\n"
    "#hltv 赛程 [战队] — 本群关注的开赛时间\n"
    "#hltv 赛果 [战队] — 本群已收录的比赛结果\n"
    "#hltv 数据 [战队、选手、比赛 ID 或 HLTV 比赛链接] — 战绩与选手数据\n"
    "#hltv BP [战队或比赛 ID] — 本群已收录的地图禁选\n"
    "#hltv 新闻 — HLTV 新闻订阅\n"
    "#hltv 排名 [条数] — HLTV 世界排名（实时）\n"
    "#hltv 选手 名字 — 搜索选手主页\n"
    "#hltv 战队、#hltv 赛事 — 打开 HLTV 官方入口\n"
    "已允许群可直接发命令。主人私聊查群资料时，在项目名后带群号，例如 #hltv 赛程 群号 猎鹰。"
    "赛程、赛果和 BP 只查本群已收录资料；排名和选手搜索走 HLTV 实时页面。"
)
CACHE_MODES = {
    "赛程": "赛程", "开赛": "赛程",
    "赛果": "赛果", "结果": "赛果", "比分": "赛果",
    "数据": "数据", "战绩": "数据", "统计": "数据",
    "bp": "BP", "地图禁选": "BP",
}
NAV_MODES = {
    "排名": ("HLTV 世界排名", "/ranking/teams"),
    "选手": ("HLTV 选手统计", "/stats/players"),
    "战队": ("HLTV 战队统计", "/stats/teams"),
    "赛事": ("HLTV 赛事列表", "/events"),
}
NAV_ALIASES = {"世界排名": "排名", "战队排名": "排名", "队伍": "战队", "选手资料": "选手"}
GROUP_ID = re.compile(r"[1-9][0-9]{0,18}\Z")
BAD_TARGET = re.compile(r"[\x00-\x1f\x7f]|(?:[a-z][a-z0-9+.-]*:)?//", re.I)


def _scope(ctx, argument):
    if ctx.kind == "group":
        group_id = ctx.request.target_id
    else:
        group, *rest = argument.split(maxsplit=1)
        if not GROUP_ID.fullmatch(group) or int(group) >= 2**63:
            raise ValueError("请先填写有效的 QQ 群号。")
        group_id, argument = int(group), rest[0] if rest else ""
    if group_id not in ctx.allowed_groups:
        raise ValueError("群号不在允许名单中。")
    return ConversationScope(ctx.request.bot_id, "group", group_id), argument.strip()


def _target(argument):
    if len(argument) > MAX_TARGET_LENGTH:
        raise ValueError("筛选条件过长，请用战队、选手名、比赛 ID 或 HLTV 比赛链接。")
    if BAD_TARGET.search(argument):
        official = _source_link(argument, "match", relative=False)
        if not official:
            raise ValueError("只接受 HLTV 官方比赛链接，不读取其他网址。")
        return official[1]
    return argument


def _live(router):
    live = getattr(router, "_hltv_live", None)
    if live is None:
        live = router._hltv_live = LiveHltv(router.settings)
    return live


async def _news(router):
    news = getattr(router, "_hltv_news_feed", None)
    if news is None:
        news = router._hltv_news_feed = HltvNews(timezone=router.settings.timezone)
    return await news.reply()


async def _ranking(router, limit):
    try:
        rows = await _live(router).ranking(limit)
    except LiveUnavailable:
        return f"HLTV 世界排名暂时无法获取，请稍后再试。\n{HLTV}/ranking/teams"
    if not rows:
        return f"HLTV 世界排名暂时没有可显示的数据。\n{HLTV}/ranking/teams"
    lines = [f"HLTV 世界排名（实时 · 缓存 {RANKING_CACHE // 60} 分钟）"]
    for row in rows:
        lines.append(f"#{row.position} {row.name}" + (f"  {row.points}" if row.points is not None else ""))
    lines.append(f"{HLTV}/ranking/teams")
    return "\n".join(lines)


async def _player_lookup(router, target):
    try:
        hits = await _live(router).players(target)
    except LiveUnavailable:
        return f"HLTV 选手搜索暂时不可用，请稍后再试。\n{HLTV}/stats/players"
    if not hits:
        return f"HLTV 没找到选手「{target}」。\n{HLTV}/stats/players"
    lines = [f"HLTV 选手搜索：{target}"]
    for hit in hits:
        lines.append(f"{hit.name}\n{hit.url}")
    return "\n\n".join(lines)


async def handle(ctx, command, argument):
    if ctx.kind not in {"group", "private"} or ctx.kind == "private" and ctx.user_id != ctx.settings.owner_qq:
        return None
    if ctx.kind == "group" and ctx.request.target_id not in ctx.allowed_groups:
        return None
    args = argument.strip().split(maxsplit=1)
    if not args or args[0].casefold() in {"帮助", "help", "-help", "指南"}:
        return USAGE
    key = args[0].casefold()
    target = args[1] if len(args) == 2 else ""
    if key == "今日赛程":
        return "查看本群今日赛程请用 #cs 今日赛程。主人私聊请在命令后加群号。"
    if key in {"新闻", "资讯"}:
        if target:
            return "用法 #hltv 新闻"
        return await _news(ctx.router)

    key = NAV_ALIASES.get(key, key)
    if key == "排名":
        if target and not re.fullmatch(r"[0-9]{1,2}", target):
            return "用法：#hltv 排名 [条数，1-30]"
        return await _ranking(ctx.router, max(1, min(30, int(target or 10))))
    if key in {"选手", "player"} and target:
        return await _player_lookup(ctx.router, target)
    if key in NAV_MODES and not target:
        label, path = NAV_MODES[key]
        return f"{label}\n{HLTV}{path}"

    mode = CACHE_MODES.get(key, key if key in NAV_MODES else None)
    if mode is None and _source_link(args[0], "match", relative=False) and not target:
        if ctx.kind == "private":
            return "私聊查比赛数据时请先指定群号，用法 #hltv 数据 群号 HLTV 比赛链接。"
        mode, target = "数据", args[0]
    if mode is None:
        return USAGE
    if ctx.kind == "private" and not target:
        return f"用法 #hltv {mode} 群号 [筛选条件]"
    try:
        scope, target = _scope(ctx, target)
        target = _target(target)
    except ValueError as exc:
        return str(exc)
    if mode in NAV_MODES and not target:
        return f"用法 #hltv {mode} 群号 名称"
    answer = await asyncio.to_thread(query_hltv, ctx.router.cs, scope, mode, target)
    return answer if scope.target_id in ctx.allowed_groups else None


_GROUP_MODES = {
    "hltv_schedule": ("赛程", "群关注赛程"),
    "hltv_results": ("赛果", "群关注赛果"),
    "hltv_stats": ("数据", "群关注比赛数据"),
    "hltv_veto": ("BP", "群关注比赛 BP"),
}


def _subscriptions(conn, params):
    # Recheck the exact subscriptions, including replacement while a read runs.
    rules = tuple(tuple(row) for row in conn.execute(
        "SELECT kind,source_id,created_at FROM cs_subscriptions WHERE group_id=? ORDER BY kind,source_id",
        (params["group"],)))
    if not rules:
        raise ProfileError("本群尚未关注赛事或战队，请在订阅页添加。", 409)
    return rules


async def preview(app, params):
    kind = params["kind"]
    if kind == "hltv_news":
        return await _news(app)
    if kind == "hltv_ranking":
        return await _ranking(app, params["limit"])
    if kind == "hltv_player":
        return await _player_lookup(app, params["query"])
    scope = ConversationScope(app.settings.bot_qq, "group", params["group"])
    return await asyncio.to_thread(query_hltv, app.cs, scope, _GROUP_MODES[kind][0], _target(params["query"]))


_GROUP_FIELDS = (
    PreviewField("group", "使用哪个群的关注列表", "group", required=True),
    PreviewField("query", "筛选条件（可选）", maximum=MAX_TARGET_LENGTH),
)
PREVIEWS = (
    PreviewSpec("hltv_news", "电竞新闻", preview),
    PreviewSpec("hltv_ranking", "战队排名", preview,
                (PreviewField("limit", "显示数量", "integer", default=10, minimum=1, maximum=30),)),
    PreviewSpec("hltv_player", "选手资料", preview, (PreviewField("query", "选手名称", required=True),)),
    *(PreviewSpec(kind, label, preview, _GROUP_FIELDS, guard=_subscriptions, requires=("cs",))
      for kind, (_, label) in _GROUP_MODES.items()),
)


PLUGIN = PluginSpec("hltv", "查看 HLTV 新闻与本群订阅的赛程、赛果和战绩", {"hltv": "HLTV 数据助手"},
                    handle, group_direct=("hltv",), guide=USAGE, previews=PREVIEWS)
