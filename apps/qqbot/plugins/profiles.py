"""Owner-only per-group member profiles and alias management plugin."""

from __future__ import annotations

import re

from apps.qqbot.registry import BackgroundTaskSpec, PluginSpec

USAGE = (
    "群友人物画像管理（仅限主人在私聊使用）\n"
    "#画像 [状态] · 查看总开关与各获准群画像状态（也可写 #profile status）\n"
    "#画像 开启 群号1 [群号2...] · 开启指定群的画像注入\n"
    "#画像 关闭 群号1 [群号2...] 或 全部 · 关闭指定群或全部群的画像注入\n"
    "#画像 查 群号 关键词 · 按别名、名片、昵称或 QQ 号查询成员画像\n"
    "#画像 别名增 群号 QQ号 别名 · 为成员添加称呼别名\n"
    "#画像 别名删 群号 QQ号 别名 · 删除成员称呼别名\n"
    "#画像 简介 群号 QQ号 内容 · 更新成员简介（写 清空 可清除简介）\n"
    "#画像 标记 群号 QQ号 bot|human · 标记机器人或真人（也可用 机器人/群友）\n"
    "#画像 清空 群号 · 清空该群已存画像配置\n"
    "全局总开关由 #feature group_profiles on|off 控制。"
)

_STATUS_WORDS = frozenset({"", "状态", "列表", "status", "list"})
_HELP_WORDS = frozenset({"help", "帮助"})
_ENABLE_WORDS = frozenset({"开启", "开", "启用", "on", "enable"})
_DISABLE_WORDS = frozenset({"关闭", "关", "停用", "off", "disable"})
_ALL_WORDS = frozenset({"全部", "所有", "所有群", "all"})
_FIND_WORDS = frozenset({"查", "查询", "找", "find", "search"})
_ADD_ALIAS_WORDS = frozenset({"别名增", "加别名", "add_alias", "addalias"})
_DEL_ALIAS_WORDS = frozenset({"别名删", "删别名", "del_alias", "remove_alias"})
_BIO_WORDS = frozenset({"简介", "bio", "set_bio"})
_KIND_WORDS = frozenset({"标记", "类型", "kind"})
_CLEAR_WORDS = frozenset({"清空", "clear"})


def _parse_id(token: str, label: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]{0,18}", token) or int(token) >= 2**63:
        raise ValueError(f"请填写有效的 {label}。")
    return int(token)


def _format_member(member: dict) -> str:
    kind_text = "机器人" if member.get("kind") == "bot" else "群友"
    card = member.get("card") or ""
    nickname = member.get("nickname") or ""
    name = f"{card} / {nickname}" if card and nickname and card != nickname else (card or nickname or "未设置")
    aliases = "、".join(member.get("aliases") or ()) or "无"
    bio = member.get("bio") or "无"
    return (
        f"QQ {member['user_id']} [{kind_text}]：{name}\n"
        f"  别名：{aliases}\n"
        f"  简介：{bio}"
    )


def _group_list_text(groups: list[int]) -> str:
    return "、".join(str(gid) for gid in groups)


async def handle(ctx, command, argument):
    if ctx.kind != "private" or ctx.user_id != ctx.settings.owner_qq:
        return "这个功能仅供主人在私聊中使用。"

    parts = argument.strip().split()
    sub = parts[0].casefold() if parts else ""
    if sub in _HELP_WORDS:
        return USAGE

    store = ctx.router.chat.profiles
    allowed = list(ctx.allowed_groups)
    allowed_set = set(allowed)
    feature_on = store.feature_enabled()

    if not parts or (sub in _STATUS_WORDS and len(parts) == 1):
        lines = [f"群成员画像总开关：{'已开启' if feature_on else '已关闭'}"]
        if not allowed:
            lines.append("获准群聊：无")
            return "\n".join(lines)
        lines.append("获准群状态：")
        for gid in allowed:
            group = store.get_group(gid)
            members = group["members"]
            bot_count = sum(1 for m in members.values() if m.get("kind") == "bot")
            human_count = len(members) - bot_count
            state_label = "已开启" if group["enabled"] else "未开启"
            name_note = f"（{group['group_name']}）" if group["group_name"] else ""
            lines.append(
                f"群 {gid}{name_note}：{state_label} · 群友 {human_count} 人 · 机器人 {bot_count} 个 · 待确认 {len(group['extra_references'])} 条"
            )
        return "\n".join(lines)

    if sub in _ENABLE_WORDS:
        if len(parts) < 2:
            return "用法：#画像 开启 群号1 [群号2...]"
        targets: list[int] = []
        for tok in parts[1:]:
            try:
                gid = _parse_id(tok, "QQ 群号")
            except ValueError as exc:
                return str(exc)
            if gid not in targets:
                targets.append(gid)
        enabled_now, already_on, denied = [], [], []
        for gid in targets:
            if gid not in allowed_set:
                denied.append(gid)
                continue
            was_on = store.enabled(gid)
            store.set_enabled(gid, True)
            (already_on if was_on else enabled_now).append(gid)
        lines = []
        if enabled_now:
            lines.append(f"已开启画像注入：{_group_list_text(enabled_now)}")
        if already_on:
            lines.append(f"原本已开启：{_group_list_text(already_on)}")
        if denied:
            lines.append(f"不在允许名单中（请先 #group allow）：{_group_list_text(denied)}")
        if not feature_on:
            lines.append("提示：当前全局开关 group_profiles 已关闭，请发送 #feature group_profiles on 开启。")
        return "\n".join(lines)

    if sub in _DISABLE_WORDS:
        if len(parts) < 2:
            return "用法：#画像 关闭 群号1 [群号2...] 或 全部"
        if len(parts) == 2 and parts[1].casefold() in _ALL_WORDS:
            targets = list(allowed)
            if not targets:
                return "当前没有获准群聊。"
        else:
            targets = []
            for tok in parts[1:]:
                try:
                    gid = _parse_id(tok, "QQ 群号")
                except ValueError as exc:
                    return str(exc)
                if gid not in targets:
                    targets.append(gid)
        disabled_now, already_off = [], []
        for gid in targets:
            was_on = store.enabled(gid)
            store.set_enabled(gid, False)
            (disabled_now if was_on else already_off).append(gid)
        lines = []
        if disabled_now:
            lines.append(f"已关闭画像注入：{_group_list_text(disabled_now)}")
        if already_off:
            lines.append(f"原本未开启：{_group_list_text(already_off)}")
        return "\n".join(lines)

    if sub in _FIND_WORDS:
        if len(parts) < 3:
            return "用法：#画像 查 群号 关键词"
        try:
            gid = _parse_id(parts[1], "QQ 群号")
        except ValueError as exc:
            return str(exc)
        query = " ".join(parts[2:])
        matches = store.find_by_alias(gid, query)
        if not matches:
            return f"群 {gid} 中未找到匹配“{query}”的成员画像。"
        blocks = [_format_member(m) for m in matches[:8]]
        if len(matches) > 8:
            blocks.append(f"（仅展示前 8 条，共 {len(matches)} 条匹配）")
        return "\n".join(blocks)

    if sub in _ADD_ALIAS_WORDS:
        if len(parts) < 4:
            return "用法：#画像 别名增 群号 QQ号 别名"
        try:
            gid = _parse_id(parts[1], "QQ 群号")
            uid = _parse_id(parts[2], "QQ 号")
        except ValueError as exc:
            return str(exc)
        alias = " ".join(parts[3:])
        member = store.add_alias(gid, uid, alias)
        return f"已在群 {gid} 更新成员 {uid} 别名：{'、'.join(member['aliases'])}"

    if sub in _DEL_ALIAS_WORDS:
        if len(parts) < 4:
            return "用法：#画像 别名删 群号 QQ号 别名"
        try:
            gid = _parse_id(parts[1], "QQ 群号")
            uid = _parse_id(parts[2], "QQ 号")
        except ValueError as exc:
            return str(exc)
        alias = " ".join(parts[3:])
        removed, member = store.remove_alias(gid, uid, alias)
        if member is None:
            return f"群 {gid} 中还没有成员 {uid} 的记录。"
        if not removed:
            return f"成员 {uid} 当前没有别名“{alias}”。"
        return f"已从群 {gid} 成员 {uid} 删除别名“{alias}”；现有别名：{'、'.join(member['aliases']) or '无'}"

    if sub in _BIO_WORDS:
        if len(parts) < 4:
            return "用法：#画像 简介 群号 QQ号 内容（写 清空 可清除简介）"
        try:
            gid = _parse_id(parts[1], "QQ 群号")
            uid = _parse_id(parts[2], "QQ 号")
        except ValueError as exc:
            return str(exc)
        bio_text = " ".join(parts[3:])
        if bio_text in {"清空", "无", "clear"}:
            bio_text = ""
        member = store.set_bio(gid, uid, bio_text)
        return f"已更新群 {gid} 成员 {uid} 简介：{member['bio'] or '已清空'}"

    if sub in _KIND_WORDS:
        if len(parts) != 4:
            return "用法：#画像 标记 群号 QQ号 bot|human"
        try:
            gid = _parse_id(parts[1], "QQ 群号")
            uid = _parse_id(parts[2], "QQ 号")
        except ValueError as exc:
            return str(exc)
        raw_kind = parts[3].casefold()
        if raw_kind in {"bot", "机器人"}:
            kind = "bot"
        elif raw_kind in {"human", "群友", "真人"}:
            kind = "human"
        else:
            return "类型请填写 bot / 机器人 或 human / 群友。"
        member = store.set_kind(gid, uid, kind)
        label = "机器人" if member["kind"] == "bot" else "群友"
        return f"已将群 {gid} 成员 {uid} 标记为：{label}"

    if sub in _CLEAR_WORDS:
        if len(parts) != 2:
            return "用法：#画像 清空 群号"
        try:
            gid = _parse_id(parts[1], "QQ 群号")
        except ValueError as exc:
            return str(exc)
        store.clear_group(gid)
        return f"已清空群 {gid} 的成员画像数据。"

    return USAGE


async def learn(app):
    await app.profile_learner.tick()


PLUGIN = PluginSpec(
    "group_profiles",
    "群成员人物画像",
    {
        "profile": "管理群友人物画像与别名",
        "画像": "管理群友人物画像与别名",
    },
    handle,
    owner_only=True,
    private_only=True,
    config_keys=("GROUP_PROFILES_ENABLED","GROUP_PROFILE_LEARNING_ENABLED"),
    guide=USAGE,
    manage_when_disabled=True,
    background_tasks=(BackgroundTaskSpec("learn",60,learn,run_when_disabled=True),),
)
