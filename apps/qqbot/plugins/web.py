from apps.qqbot.registry import PluginSpec


HELP = ("ChatGPT 网页桥接：\n#web status — 检查登录和当前对话\n"
        "#web on — 私聊使用 ChatGPT 网页\n#web off — 私聊切回模型 API\n"
        "#web new — 新建对话，保留原对话\n#web bind https://chatgpt.com/c/… — 绑定已有对话\n"
        "#web result 请求编号 — 查询未取回的回复")


async def handle(ctx, command, argument):
    # Keep this boundary even if the handler is called without Router.
    if ctx.kind != "private" or ctx.user_id != ctx.settings.owner_qq:
        return "网页桥接仅供主人在私聊中使用。"
    action, _, value = argument.strip().partition(" ")
    action = action.lower()
    value = value.strip()
    client = ctx.web
    if action in {"", "help"}:
        return HELP
    if action == "on" and not value:
        if client.set_enabled(True) is False:
            from packages.core.webchat import BRIDGE_BLOCKED
            return BRIDGE_BLOCKED
        return "私聊已切换到 ChatGPT 网页。请用 #web status 检查登录，再用 #web new 或 #web bind 选择对话。"
    if action == "off" and not value:
        client.set_enabled(False)
        return "网页桥接已关闭，私聊已切回模型 API。"
    if action == "status" and not value:
        result = await client.status()
        mode = "已启用" if client.enabled else "已关闭"
        return f"网页桥接{mode}。\n" + client.render(result)
    if action == "new" and not value:
        return client.render(await client.new())
    if action == "bind" and value:
        try:
            return client.render(await client.bind(value))
        except ValueError as exc:
            return str(exc)
    if action == "result" and value:
        try:
            return client.render(await client.result(value), request_id=value)
        except ValueError as exc:
            return str(exc)
    return HELP


PLUGIN = PluginSpec("web", "ChatGPT 网页私聊", {"web": "选择网页对话、登录检查及私聊切换"}, handle,
                    owner_only=True, private_only=True,
                    config_keys=("CHATGPT_WEB_ENABLED", "CHATGPT_WEB_URL", "CHATGPT_WEB_TOKEN"))
