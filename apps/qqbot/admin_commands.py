"""Legacy admin actions needing QQ request construction or delivery."""

import asyncio
from contextlib import closing

from packages.core.admin_catalog import render
from packages.core.profile_memory import ProfileError
from apps.qqbot.transport import send_reply
from packages.core.chat import ConversationScope
from packages.core.napcat import NapCatClient


async def run(app, row, params, now):
    from apps.qqbot.router import Request

    status = "done"
    action, command, values = render(row["action"], params)
    if row["action"] in {"steam.price", "steam.deals", "steam.new"}:
        from packages.core.outbound_media import MediaReply
        from services.steam_notifier.operations import read
        from services.steam_notifier.queries import parse_query

        # Preserve the legacy free-form filters without touching the owner's QQ result cursor.
        scope = ConversationScope(app.settings.bot_qq, "private", app.settings.owner_qq)
        query = parse_query(scope, app.settings.owner_qq, command.split(maxsplit=1)[1])
        async with asyncio.timeout(240):
            result = await read(app.steam, query, remember=False)
        if result is None or row["owner"] != app.settings.owner_qq:
            raise ProfileError("Steam 查询不可用。", 409)
        if isinstance(result, MediaReply):
            result = result.rejected_text or result.text
        elif query.mode == "new":
            result = result.text(app.settings.timezone)
        return result.partition("\n发送 #steam 详情")[0].partition("\n#steam 详情")[0], status
    if action["mode"] == "upload":
        with closing(app.db.connect()) as conn:
            asset = conn.execute(
                "SELECT image FROM admin_uploads WHERE bot=? AND id=? AND at>?",
                (app.settings.bot_qq, values["asset"], now - 3600),
            ).fetchone()
        if asset is None:
            raise ProfileError("上传图片已过期，请重新选择图片。")
        req = Request(
            app.settings.bot_qq,
            app.settings.owner_qq,
            "private",
            app.settings.owner_qq,
            "",
            message_id="admin:" + row["id"],
        )
        identifier = await app.stickers.add_bytes(
            req, values["name"], values["mood"], asset["image"], shared=values["shared"] == "共享"
        )
        result = f"表情已保存，编号 {identifier}。"
        with app.db.transaction() as conn:
            conn.execute(
                "DELETE FROM admin_uploads WHERE bot=? AND id=?", (app.settings.bot_qq, values["asset"])
            )
    elif action["mode"] == "group_reset":
        group = int(values["group"])
        if group not in app.groups:
            raise ProfileError("此群未获准。", 403)
        await app.chat.clear(
            ConversationScope(app.settings.bot_qq, "group", group),
            guard=lambda: group in app.groups and row["owner"] == app.settings.owner_qq,
        )
        result = "已清空该群聊天记忆和动态画像，人工底稿保留。"
    else:
        group = int(values["group"]) if action["mode"] == "scoped" and values.get("group") else None
        req = Request(
            app.settings.bot_qq,
            app.settings.owner_qq,
            "group" if group else "private",
            group or app.settings.owner_qq,
            command,
            message_id="admin:" + row["id"],
        )
        if not app._permitted(req):
            raise ProfileError("当前操作对象未获准。", 403)
        async with asyncio.timeout(240):
            result = await app.handle(req)
        if result is not None and not isinstance(result, str):
            client = NapCatClient(app.settings)
            try:

                async def send(message, **kwargs):
                    segments = [{"type": segment.type, "data": segment.data} for segment in message]
                    return await client.call(
                        "send_private_msg", {"user_id": app.settings.owner_qq, "message": segments}
                    )

                report = await send_reply(
                    app.chat.deliveries,
                    ConversationScope(app.settings.bot_qq, "private", app.settings.owner_qq),
                    req,
                    result,
                    send,
                    lambda: row["owner"] == app.settings.owner_qq,
                    quote_reply=False,
                )
            finally:
                close_fn = getattr(client, "close", None)
                if callable(close_fn):
                    await close_fn()
            if report and report.state == "sent":
                result = "结果已发送到主人 QQ，发送回执已确认。"
            else:
                status = "uncertain"
                result = "发送结果需核对，不会自动重复发送。"
    return result, status
