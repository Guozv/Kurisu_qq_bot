"""Chat backend switching and one-shot GPT prompt plugin."""

from apps.qqbot.registry import PluginSpec
from packages.core.chat import ConversationScope
from packages.core.chat_backend import VALID_BACKENDS, label
from packages.core.chatgpt_login import LoginError
from packages.core.qq_commands import split_command

MANAGEMENT_SUBCOMMANDS = frozenset(
    {"", "help", "status", "on", "off", "default", "private", "group", "model", "models"}
)
GROUP_USAGE = (
    "GPT 单次提问：\n"
    "#gpt 你的问题 — 本轮使用 GPT 回复（群内可直接发送，支持附图片或引用消息），不改变当前默认模型。"
)
HELP = (
    "GPT 聊天控制：\n"
    "#gpt 问题 — 单次使用 GPT 回复（群聊/私聊通用，不改默认）\n"
    "以下管理命令仅限主人在私聊中使用：\n"
    "#gpt status — 查看授权状态、当前模型及各会话后端\n"
    "#gpt on | off — 私聊切换为 GPT / DeepSeek\n"
    "#gpt default deepseek|gpt — 设置全局默认后端\n"
    "#gpt private deepseek|gpt|default — 设置私聊后端或恢复默认\n"
    "#gpt group 群号 deepseek|gpt|default — 为指定获准群设置后端\n"
    "#gpt group list — 查看所有获准群的生效后端\n"
    "#gpt models — 查看可用 GPT 模型\n"
    "#gpt model 模型名 — 切换当前使用的 GPT 模型"
)


def parse_gpt_oneshot(text, *, has_media=False):
    command, argument = split_command(text)
    if command != "gpt":
        return False, ""
    stripped = argument.strip()
    if not stripped:
        return bool(has_media), ""
    head = stripped.split(None, 1)[0].lower()
    if head in MANAGEMENT_SUBCOMMANDS:
        return False, ""
    return True, stripped


def _gpt_status(gpt_llm):
    if gpt_llm is None:
        return {"connected": False, "plan": False, "model": "", "models": {}, "email": ""}
    login = getattr(gpt_llm, "login", None)
    if login is not None and hasattr(login, "status"):
        try:
            return login.status()
        except (LoginError, OSError, ValueError):
            return {"connected": False, "plan": False, "model": "", "models": {}, "email": ""}
    return {
        "connected": bool(gpt_llm.configured),
        "plan": bool(gpt_llm.configured),
        "model": getattr(gpt_llm, "model", ""),
        "models": {},
        "email": "",
    }


def _active_model(gpt_llm, status):
    override = getattr(gpt_llm, "model", "") if gpt_llm else ""
    models = status.get("models") or {}
    if override and (not models or override in models):
        return override
    return status.get("model") or ""


async def handle(ctx, command, argument):
    req = ctx.request
    has_media = bool(req.attachments or req.reply_message_id is not None or req.forward_ids or req.share_cards)
    oneshot, oneshot_text = parse_gpt_oneshot(req.text, has_media=has_media)
    if oneshot:
        if not ctx.db.get_state("features", "gpt", ctx.settings.chatgpt_chat_enabled):
            return "GPT 聊天功能已关闭。"
        if req.kind == "private" and ctx.router.agent_private:
            return await ctx.router._agent_answer(
                req, text=oneshot_text, forced_backend="gpt", defer_commit=ctx.defer_commit
            )
        return await ctx.router._chat_turn(
            req, text=oneshot_text, forced_backend="gpt", defer_commit=ctx.defer_commit
        )
    owner_private = ctx.kind == "private" and ctx.user_id == ctx.settings.owner_qq
    parts = argument.strip().split()
    sub = parts[0].lower() if parts else ""
    if sub in {"", "help"}:
        return HELP if owner_private else GROUP_USAGE
    if not owner_private:
        return "切换默认聊天模型仅供主人在私聊中使用；单次提问请直接发送 #gpt 你的问题。"

    chat = ctx.router.chat
    backends = chat.backends
    gpt_llm = chat.gpt_llm
    feature_on = bool(ctx.db.get_state("features", "gpt", ctx.settings.chatgpt_chat_enabled))
    st = _gpt_status(gpt_llm)
    ready = bool(st.get("connected") and st.get("plan") and _active_model(gpt_llm, st))
    web_note = (
        "\n提示：当前 #web 网页通道已开启，私聊仍优先走网页；发送 #web off 后即可切到模型 API 通道。"
        if ctx.router.web_private
        else ""
    )
    auth_note = "" if ready else "\n注意：ChatGPT 尚未完成授权，请先在连接管理页登录。"

    if sub == "status" and len(parts) == 1:
        default_backend = backends.default()
        private_override = backends.private_override()
        private_effective = backends.resolve(
            ConversationScope(ctx.settings.bot_qq, "private", ctx.user_id)
        )
        model_name = _active_model(gpt_llm, st) or "未选择"
        auth_text = (
            f"已连接（{model_name}）"
            if ready
            else ("已登录但缺少套餐权限" if st.get("connected") else "未连接")
        )
        lines = [
            f"GPT 聊天功能：{'已开启' if feature_on else '已关闭'}",
            f"ChatGPT 授权：{auth_text}",
            f"全局默认：{label(default_backend)}",
            (
                f"主人私聊：{label(private_effective)}"
                + ("（独立覆盖）" if private_override else "（跟随默认）")
                + (" [当前被 #web 网页通道接管]" if ctx.router.web_private else "")
            ),
        ]
        if ctx.allowed_groups:
            lines.append("获准群聊：")
            for gid in ctx.allowed_groups:
                ov = backends.group_override(gid)
                eff = ov or default_backend
                lines.append(f"- {gid}：{label(eff)}（{'独立覆盖' if ov else '跟随默认'}）")
        else:
            lines.append("获准群聊：无")
        return "\n".join(lines)

    if sub in {"on", "off"} and len(parts) == 1:
        target = "gpt" if sub == "on" else "deepseek"
        backends.set_private(target)
        reply = f"主人私聊已切换为 {label(target)}。"
        if target == "gpt":
            reply += auth_note + web_note
        return reply

    if sub == "default" and len(parts) == 2 and parts[1].lower() in VALID_BACKENDS:
        target = parts[1].lower()
        backends.set_default(target)
        reply = f"全局默认聊天后端已设置为 {label(target)}。"
        if target == "gpt":
            reply += auth_note
        return reply

    if sub == "private" and len(parts) == 2 and parts[1].lower() in (*VALID_BACKENDS, "default"):
        choice = parts[1].lower()
        backends.set_private(None if choice == "default" else choice)
        if choice == "default":
            eff = backends.default()
            return f"主人私聊已恢复跟随全局默认（当前为 {label(eff)}）。"
        reply = f"主人私聊已设置为 {label(choice)}。"
        if choice == "gpt":
            reply += auth_note + web_note
        return reply

    if sub == "group":
        if len(parts) == 2 and parts[1].lower() == "list":
            if not ctx.allowed_groups:
                return "当前没有获准群聊。"
            default_backend = backends.default()
            rows = []
            for gid in ctx.allowed_groups:
                ov = backends.group_override(gid)
                rows.append(
                    f"- {gid}：{label(ov or default_backend)}（{'独立覆盖' if ov else '跟随默认'}）"
                )
            return "获准群聊后端配置：\n" + "\n".join(rows)
        if len(parts) == 3 and parts[1].isdigit() and parts[2].lower() in (*VALID_BACKENDS, "default"):
            gid = int(parts[1])
            if gid not in ctx.allowed_groups:
                return "该群不在允许名单中，请先用 #group allow 添加。"
            choice = parts[2].lower()
            backends.set_group(gid, None if choice == "default" else choice)
            if choice == "default":
                return f"群 {gid} 已恢复跟随全局默认（当前为 {label(backends.default())}）。"
            reply = f"群 {gid} 已设置为 {label(choice)}。"
            if choice == "gpt":
                reply += auth_note
            return reply

    if sub == "models" and len(parts) == 1:
        if not st.get("connected") or not st.get("plan"):
            return "ChatGPT 尚未完成授权，无法读取模型列表。"
        login = getattr(gpt_llm, "login", None)
        if not st.get("models") and login is not None and hasattr(login, "catalog"):
            try:
                login.catalog()
                st = _gpt_status(gpt_llm)
            except (LoginError, OSError, ValueError):
                return "获取模型列表失败，请稍后重试。"
        models = st.get("models") or {}
        if not models:
            return "当前没有可用的 GPT 模型。"
        current = _active_model(gpt_llm, st)
        rows = [
            f"{'* ' if slug == current else '  '}{slug}"
            + (f"（{display}）" if display and display != slug else "")
            for slug, display in models.items()
        ]
        return "可用 GPT 模型（* 为当前生效）：\n" + "\n".join(rows)

    if sub == "model" and len(parts) == 2:
        slug = parts[1]
        login = getattr(gpt_llm, "login", None)
        if login is None or not hasattr(login, "select"):
            return "当前未接入可切换的 ChatGPT 授权存储。"
        try:
            login.select(slug)
        except (LoginError, OSError, ValueError):
            return "未找到该模型，请先发送 #gpt models 查看可用模型。"
        if gpt_llm is not None:
            gpt_llm.model = ""
        return f"当前 GPT 模型已切换为 {slug}。"

    return HELP


PLUGIN = PluginSpec(
    "gpt",
    "GPT 聊天切换与提问",
    {"gpt": "切换 DeepSeek/GPT 模型或单次用 GPT 回复"},
    handle,
    owner_only=False,
    private_only=False,
    config_keys=("CHAT_BACKEND", "CHATGPT_CHAT_ENABLED", "CHATGPT_CHAT_MODEL", "CHATGPT_CHAT_REASONING_EFFORT"),
    manage_when_disabled=True,
)
