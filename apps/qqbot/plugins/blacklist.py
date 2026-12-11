import re

from apps.qqbot.registry import PluginSpec

USAGE = ("群聊回复黑名单，由主人私聊管理。\n"
         "#blacklist add QQ号 [群号]\n"
         "#blacklist remove QQ号 [群号]\n"
         "#blacklist list [群号]\n"
         "添加时省略群号作用于全部群。移除时省略群号清除该QQ的全部规则。")


def identifier(text):
    if not re.fullmatch(r"[1-9][0-9]{0,18}", text):
        raise ValueError("Invalid QQ identifier")
    value = int(text)
    if value > 2 ** 63 - 1:
        raise ValueError("QQ identifier is too large")
    return value


async def handle(ctx, command, argument):
    parts = argument.split()
    if not parts or argument in {"help", "帮助"}:
        return USAGE
    action = {"添加": "add", "移除": "remove", "列表": "list"}.get(parts[0], parts[0])
    try:
        if action == "list" and len(parts) in {1, 2}:
            group = identifier(parts[1]) if len(parts) == 2 else None
            entries = ctx.blacklist.entries(group)
            if not entries:
                return "群聊回复黑名单为空。"
            heading = f"群 {group} 生效的回复黑名单" if group else "群聊回复黑名单"
            return heading + "\n" + "\n".join(f"QQ {row['user_id']}（{'全部群' if row['group_id'] == 0 else '群 ' + str(row['group_id'])}）" for row in entries)
        if action not in {"add", "remove"} or len(parts) not in {2, 3}:
            return USAGE
        user = identifier(parts[1])
        group = identifier(parts[2]) if len(parts) == 3 else None
    except ValueError:
        return USAGE
    if action == "add":
        if group is not None and group not in ctx.allowed_groups:
            return "请先用 #group allow 群号 将该群加入允许名单。"
        inserted = ctx.blacklist.add(user, group or 0)
        scope = f"群 {group}" if group else "全部群"
        return f"已在{scope}屏蔽 QQ {user} 的回复。" if inserted else f"QQ {user} 已有对应的黑名单规则。"
    removed = ctx.blacklist.remove(user, group)
    result = f"已移除 QQ {user} 的{('群 ' + str(group)) if group else '全部'}黑名单规则。" if removed else "没有对应的黑名单规则。"
    if group is not None and ctx.blacklist.blocked(group, user):
        result += f"\n该QQ的全群规则仍生效，使用 #blacklist remove {user} 可清除全部规则。"
    return result


PLUGIN = PluginSpec("blacklist", "群聊回复黑名单", {"blacklist": "添加、移除或查询群聊回复黑名单", "黑名单": "群聊回复黑名单"},
                    handle, owner_only=True, private_only=True)
