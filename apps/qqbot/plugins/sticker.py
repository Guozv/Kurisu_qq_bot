from apps.qqbot.registry import BackgroundTaskSpec, PluginSpec
from packages.core.chat import ConversationScope
from packages.core.stickers import MOODS, StickerError

USAGE = ("共享图片表情包 + 本会话收藏\n#表情 列表 · #表情 列表 QQ（旧记录） · #表情 发 ID或名称\n"
         "主人：#表情 添加 名称 [标签]（附一张图或引用本会话图片）\n"
         "#表情 标记 ID 标签 · #表情 删除 ID\n"
         "主人可在私聊或允许的群用 #表情 收集 on|off 管理全群静默学习（默认开启）。\n"
         "可选标签：" + "、".join(MOODS))


def _id(value):
    if value.isascii() and value.isdigit() and len(value) <= 19 and 0 < int(value) < 2 ** 63:
        return int(value)
    raise StickerError("请填写有效的表情 ID。")


async def handle(ctx, command, argument):
    parts = argument.split()
    req, service = ctx.request, ctx.router.stickers
    try:
        if parts == ["列表"] or len(parts) == 2 and parts[0] == "列表" and parts[1].lower() == "qq":
            classic = len(parts) == 2
            rows = service.list(req, legacy_faces=classic)
            if not rows:
                if classic:
                    return "暂无旧版 QQ 自带表情记录。"
                return "可用表情包为空。" + ("主人可使用 #表情 添加 名称。" if req.user_id == ctx.settings.owner_qq else "")
            title = "QQ 自带表情（旧记录）" if classic else "图片表情包（本地收藏优先，最多 30 个）"
            return title + "\n" + "\n".join(
                f"#{row['id']} {row['name'] or ('QQ表情 ' + row['face_id'] if row['face_id'] else '自动收集表情')}"
                f" · {row['mood'] or '未标记'} · {'本地' if row['local'] else '共享'}" for row in rows)
        if len(parts) == 2 and parts[0] == "发":
            return service.send(req, parts[1])
        if len(parts) == 2 and parts[0] == "收集" and parts[1] in {"on", "off"}:
            return service.set_collection(req, parts[1] == "on")
        if len(parts) == 2 and parts[0] == "删除":
            return "已删除表情。" if service.delete(req, _id(parts[1])) else "当前表情库找不到该表情。"
        if len(parts) == 3 and parts[0] == "标记":
            return "已更新标签。" if service.mark(req, _id(parts[1]), parts[2]) else "当前表情库找不到该表情。"
        if len(parts) in {2, 3} and parts[0] == "添加":
            service._require(req, owner=True)
            refs = tuple(ref for ref in req.attachments if ref.kind == "image")
            if not refs and req.reply_message_id is not None:
                scope = ConversationScope(req.bot_id, req.kind, req.target_id)
                result = await ctx.router.message_images.resolve(scope, req.user_id, reply_message_id=req.reply_message_id)
                refs = result.refs
            if len(refs) != 1:
                return "请附一张图片，或引用当前聊天中只含一张图片的消息。"
            identifier = await service.add(req, parts[1], parts[2] if len(parts) == 3 else "", refs[0])
            return f"已保存表情 #{identifier}，可用 #表情 发 {identifier}。"
    except StickerError as exc:
        return str(exc)
    return USAGE


async def collect(router):
    await router.stickers.tick()


async def describe(router):
    await router.stickers.description_worker.tick()


PLUGIN = PluginSpec("sticker", "全群静默学习并按语境发送 QQ 表情", {"表情": "收藏、管理或发送表情", "sticker": "表情库"},
                    handle, group_direct=("sticker", "表情"), config_keys=("STICKER_ENABLED",),
                    background_tasks=(
                        BackgroundTaskSpec("collect", 10, collect, run_when_disabled=True,
                                           wait_event=lambda router: router.stickers.collect_event()),
                        BackgroundTaskSpec("describe", 5, describe, run_when_disabled=True,
                                           wait_event=lambda router: router.stickers.description_worker.wake_event()),
                    ), guide=USAGE)
