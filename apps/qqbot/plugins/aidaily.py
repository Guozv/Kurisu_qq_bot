"""AI reports for the configured owner's private conversation only."""
from apps.qqbot.registry import BackgroundTaskSpec, PluginSpec
from packages.core.plugin_queries import PreviewSpec
from packages.core.ai_daily_delivery import DailyDigest, FEATURE
from packages.core.ai_daily_research import ResearchCollector

GUIDE = """AI 日报 · 仅限主人私聊
#AI日报 查看最近一期速览
#AI日报 详细 重新获取同一期合并转发
#AI日报 状态 查看更新与投递状态
#feature aidaily on 开启每日 08:00 个人早报，off 关闭。"""


def _daily_llm(app):
    gpt_llm = getattr(getattr(app, "chat", None), "gpt_llm", None)
    if (
        gpt_llm is not None
        and getattr(gpt_llm, "configured", False)
        and app.db.get_state("features", "gpt", getattr(app.settings, "chatgpt_chat_enabled", True))
    ):
        return gpt_llm
    return app.llm


def _digest(app):
    gpt = getattr(getattr(app,"chat",None),"gpt_llm",None)
    source = ResearchCollector(
        app.settings,gpt,
        allowed=lambda: bool(app.db.get_state("features",FEATURE,app.settings.aidaily_enabled)),
        research_allowed=lambda: bool(
            app.settings.aidaily_research_enabled and app.settings.websearch_auto
            and app.db.get_state("features","gpt",app.settings.chatgpt_chat_enabled)
            and app.db.get_state("features","websearch",app.settings.websearch_enabled)
        ),
    )
    return DailyDigest(app.settings, app.db, _daily_llm(app), source=source,
                       fallback_llm=app.llm, llm_getter=lambda: _daily_llm(app))


def _read(digest, kind):
    if kind == "aidaily_status":
        return digest.status()
    issue = digest.latest()
    if kind == "aidaily_detail":
        forward = issue.get("forward", {})
        if nodes := forward.get("nodes"):
            return "\n\n".join([forward.get("title", "AI 日报"), *nodes])
        return "还没有可用的 AI 日报。"
    return issue.get("brief", "还没有可用的 AI 日报。")


async def preview(app, params):
    return _read(_digest(app), params["kind"])


async def handle(ctx, command, argument):
    if ctx.kind != "private" or ctx.user_id != ctx.settings.owner_qq or ctx.request.target_id != ctx.user_id:
        return None
    digest = _digest(ctx.router)
    action = argument.strip()
    if action == "状态":
        return _read(digest, "aidaily_status")
    if not ctx.db.get_state("features", FEATURE, ctx.settings.aidaily_enabled):
        return "AI 日报已关闭。发送 #feature aidaily on 可开启。"
    if action == "详细":
        if digest.request_detail(ctx.request.message_id):
            return None  # The forward is the reply.
        return "还没有可用的 AI 日报。"
    if not action:
        return _read(digest, "aidaily_brief")
    return GUIDE


async def collect(app):
    if getattr(app,"personal",None) is not None:
        with app.personal.metrics.track("briefing"):
            return await _collect(app)
    return await _collect(app)


async def _collect(app):
    import asyncio
    from contextlib import closing
    from packages.core.personal_delivery import route
    digest = _digest(app)
    with closing(app.db.connect()) as conn:
        active = route(conn,app.settings)
    if active:
        now=digest._now()
        deadline=now.replace(hour=7,minute=55,second=0,microsecond=0)
        if not (now.hour==7 and 30<=now.minute<55):
            return
        try:
            async with asyncio.timeout((deadline-now).total_seconds()):
                await digest.tick()
        except TimeoutError:
            return
    else:
        await digest.tick()


PLUGIN = PluginSpec(FEATURE, "AI 日报", {"AI日报": "查看速览、详细版和状态"}, handle,
                    owner_only=True, private_only=True, manage_when_disabled=True, guide=GUIDE,
                    previews=(PreviewSpec("aidaily_brief", "AI 日报速览", preview),
                              PreviewSpec("aidaily_detail", "AI 日报详细版", preview),
                              PreviewSpec("aidaily_status", "AI 日报状态", preview)),
                    config_keys=("AIDAILY_ENABLED","AIDAILY_RESEARCH_ENABLED"),
                    background_tasks=(BackgroundTaskSpec("digest", 120, collect),))
