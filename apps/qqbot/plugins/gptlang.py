"""Standalone QQ Bot plugin for GPTLangGenerator (#龙语 / #gptlang)."""
from __future__ import annotations

from apps.qqbot.registry import PluginSpec
from packages.core.chat import ConversationScope
from packages.core.gptlang import (
    BACKEND_LABELS,
    backend_availability,
    default_backend,
    generate,
    parse_args,
)

USAGE = (
    "龙语生成器（独立模块，不影响红莉栖人设与群聊记忆）\n"
    "#龙语 <内容> 或 #龙语 回复 <内容> — 生成龙语回复（默认模式）\n"
    "#龙语 翻译 <内容> — 以原作者口吻改写成龙语\n"
    "可选模型：在前缀加上 ds 或 gpt（顺序不限），如 #龙语 gpt 你好、#龙语 翻译 gpt 这家店真难吃\n"
    "支持引用消息：直接回复某条消息发送 #龙语、#龙语 翻译 或 #龙语 gpt\n"
    "#龙语 状态 — 查看当前默认后端及可用状态（英文别名 #gptlang）\n"
    "主人管理：#龙语 后端 ds|gpt 切换默认后端；#feature gptlang on|off 开关模块"
)


async def _resolve_quoted_text(ctx) -> str:
    quoted = (ctx.request.quoted_text or "").strip()
    if quoted or ctx.request.reply_message_id is None:
        return quoted
    resolver = getattr(ctx.router, "message_images", None)
    if resolver is None or not getattr(ctx.settings, "napcat_http_url", ""):
        return ""
    try:
        scope = ConversationScope(ctx.request.bot_id, ctx.request.kind, ctx.request.target_id)
        resolved = await resolver.resolve(scope, ctx.request.user_id, reply_message_id=ctx.request.reply_message_id)
        return (getattr(resolved, "quoted_text", "") or "").strip()
    except Exception:
        return ""


async def handle(ctx, command, argument):
    parsed = parse_args(argument, (ctx.request.quoted_text or "").strip())
    if parsed.action == "help" and ctx.request.reply_message_id is not None and not (ctx.request.quoted_text or "").strip():
        quoted = await _resolve_quoted_text(ctx)
        if quoted:
            parsed = parse_args(argument, quoted)

    if parsed.action == "help":
        return USAGE

    if parsed.action == "status":
        from packages.core.model_center.runtime import override
        route=override("chat.gptlang")
        current = route.provider if route else default_backend(ctx.db)
        avail = backend_availability(ctx.router)
        return "\n".join(
            [
                "龙语生成器状态",
                f"默认后端：{BACKEND_LABELS[current]}",
                f"DeepSeek (ds)：{'可用' if avail['deepseek'] else '未配置'}",
                f"GPT (gpt)：{'可用' if avail['gpt'] else '未启用或未授权'}",
                "单次指定：#龙语 ds 内容 / #龙语 gpt 内容 / #龙语 翻译 内容",
            ]
        )

    if parsed.action == "set_backend":
        if ctx.user_id != ctx.settings.owner_qq:
            return "切换默认后端仅供主人使用；单次调用可直接写 #龙语 gpt 内容 或 #龙语 ds 内容。"
        if parsed.error:
            return parsed.error
        from packages.core.model_center.legacy import language
        language(ctx.db,ctx.settings.bot_qq,parsed.backend)
        return f"龙语生成器默认后端已切换为：{BACKEND_LABELS[parsed.backend]}。"

    return await generate(ctx.router, mode=parsed.mode, text=parsed.text, backend=parsed.backend)


PLUGIN = PluginSpec(
    "gptlang",
    "龙语生成器（回复/翻译，可选 DeepSeek 或 GPT）",
    {
        "龙语": "生成龙语回复或翻译，如 #龙语 翻译 这家店真难吃",
        "gptlang": "龙语生成器的英文别名",
    },
    handle, group_direct=("gptlang", "龙语"),
    owner_only=False,
    private_only=False,
    config_keys=("GPTLANG_ENABLED",),
    guide=USAGE,
)
