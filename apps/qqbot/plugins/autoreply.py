"""Owner-only per-group auto-reply management plugin."""

from __future__ import annotations

import re

from apps.qqbot.registry import PluginSpec
from packages.core.autoreply import (
    DEFAULT_CHECK_INTERVAL,
    DEFAULT_COOLDOWN,
    LEVEL_LABELS,
    MAX_CHECK_INTERVAL,
    MAX_COOLDOWN,
    MIN_CHECK_INTERVAL,
    MIN_COOLDOWN,
)
from packages.core.chat_backend import label as backend_label

USAGE = (
    "群聊智能自动回复管理（仅限主人在私聊使用）\n"
    "#自动回复 [状态] · 查看总开关与各获准群配置（也可写 #autoreply status）\n"
    "#自动回复 开启 群号1 [群号2...] · 开启指定群的智能自动回复\n"
    "#自动回复 关闭 群号1 [群号2...] 或 全部 · 关闭指定群或全部群的自动回复\n"
    f"#自动回复 冷却 群号 秒数 · 设置回复冷却（{MIN_COOLDOWN}-{MAX_COOLDOWN} 秒，默认 {DEFAULT_COOLDOWN}）\n"
    f"#自动回复 间隔 群号 秒数 · 设置判断间隔（{MIN_CHECK_INTERVAL}-{MAX_CHECK_INTERVAL} 秒，默认 {DEFAULT_CHECK_INTERVAL}）\n"
    "#自动回复 频率 群号 低|标准|高 · 设置判断积极度（默认 标准，支持 low/normal/high）\n"
    "全局总开关由 #feature autoreply on|off 控制。"
)

_STATUS_WORDS = frozenset({"", "状态", "列表", "status", "list"})
_HELP_WORDS = frozenset({"help", "帮助"})
_ENABLE_WORDS = frozenset({"开启", "开", "启用", "on", "enable"})
_DISABLE_WORDS = frozenset({"关闭", "关", "停用", "off", "disable"})
_ALL_WORDS = frozenset({"全部", "所有", "所有群", "all"})
_COOLDOWN_WORDS = frozenset({"冷却", "cd", "cooldown"})
_INTERVAL_WORDS = frozenset({"间隔", "检测间隔", "check", "interval"})
_LEVEL_WORDS = frozenset({"频率", "积极度", "概率", "level", "mode"})


def _parse_group_id(token: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]{0,18}", token) or int(token) >= 2**63:
        raise ValueError("请填写有效的 QQ 群号。")
    return int(token)


def _group_list_text(groups: list[int]) -> str:
    return "、".join(str(gid) for gid in groups)


async def handle(ctx, command, argument):
    if ctx.kind != "private" or ctx.user_id != ctx.settings.owner_qq:
        return "这个功能仅供主人在私聊中使用。"
    parts = argument.strip().split()
    sub = parts[0].casefold() if parts else ""
    if sub in _HELP_WORDS:
        return USAGE

    store = ctx.router.autoreply
    allowed = list(ctx.allowed_groups)
    allowed_set = set(allowed)
    feature_on = bool(ctx.db.get_state("features", "autoreply", getattr(ctx.settings, "autoreply_enabled", True)))
    chat_on = bool(ctx.db.get_state("features", "chat", ctx.settings.chat_enabled))
    backends = ctx.router.chat.backends
    default_backend = backends.default()

    if sub in _STATUS_WORDS and len(parts) == 1 or not parts:
        lines = [
            f"群聊自动回复总开关：{'已开启' if feature_on else '已关闭'}（总聊天：{'已开启' if chat_on else '已关闭'}）"
        ]
        if not allowed:
            lines.append("获准群聊：无")
            return "\n".join(lines)
        lines.append("获准群状态：")
        for gid in allowed:
            cfg = store.config(gid)
            eff = backends.group_override(gid) or default_backend
            state_label = "已开启" if cfg["enabled"] else "未开启"
            level_label = LEVEL_LABELS.get(cfg["level"], cfg["level"])
            lines.append(
                f"群 {gid}：{state_label} · 频率 {level_label} · 冷却 {cfg['cooldown']} 秒 · 判断间隔 {cfg['check_interval']} 秒 · 后端 {backend_label(eff)}"
            )
        return "\n".join(lines)

    if sub in _ENABLE_WORDS:
        if len(parts) < 2:
            return "用法：#自动回复 开启 群号1 [群号2...]"
        targets: list[int] = []
        for tok in parts[1:]:
            try:
                gid = _parse_group_id(tok)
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
            if was_on:
                already_on.append(gid)
            else:
                enabled_now.append(gid)
        lines = []
        if enabled_now:
            lines.append(f"已开启自动回复：{_group_list_text(enabled_now)}")
        if already_on:
            lines.append(f"原本已开启：{_group_list_text(already_on)}")
        if denied:
            lines.append(f"不在允许名单中（请先 #group allow）：{_group_list_text(denied)}")
        if not feature_on:
            lines.append("提示：当前全局开关 autoreply 已关闭，请发送 #feature autoreply on 开启。")
        if not chat_on:
            lines.append("提示：当前总聊天开关 chat 已关闭，请发送 #feature chat on 开启。")
        return "\n".join(lines)

    if sub in _DISABLE_WORDS:
        if len(parts) < 2:
            return "用法：#自动回复 关闭 群号1 [群号2...] 或 全部"
        if len(parts) == 2 and parts[1].casefold() in _ALL_WORDS:
            targets = list(allowed)
            if not targets:
                return "当前没有获准群聊。"
        else:
            targets = []
            for tok in parts[1:]:
                try:
                    gid = _parse_group_id(tok)
                except ValueError as exc:
                    return str(exc)
                if gid not in targets:
                    targets.append(gid)
        disabled_now, already_off = [], []
        for gid in targets:
            was_on = store.enabled(gid)
            store.set_enabled(gid, False)
            if was_on:
                disabled_now.append(gid)
            else:
                already_off.append(gid)
        lines = []
        if disabled_now:
            lines.append(f"已关闭自动回复：{_group_list_text(disabled_now)}")
        if already_off:
            lines.append(f"原本未开启：{_group_list_text(already_off)}")
        return "\n".join(lines)

    if sub in _COOLDOWN_WORDS:
        if len(parts) != 3 or not re.fullmatch(r"[0-9]{1,5}", parts[2]):
            return f"用法：#自动回复 冷却 群号 秒数（{MIN_COOLDOWN}-{MAX_COOLDOWN}）"
        try:
            gid = _parse_group_id(parts[1])
        except ValueError as exc:
            return str(exc)
        if gid not in allowed_set:
            return "该群不在允许名单中。"
        seconds = int(parts[2])
        try:
            cfg = store.set_cooldown(gid, seconds)
        except ValueError as exc:
            return str(exc)
        note = "" if cfg["enabled"] else "（当前该群自动回复尚未开启，可用 #自动回复 开启 群号）"
        return f"群 {gid} 的自动回复冷却已设为 {cfg['cooldown']} 秒。{note}"

    if sub in _INTERVAL_WORDS:
        if len(parts) != 3 or not re.fullmatch(r"[0-9]{1,5}", parts[2]):
            return f"用法：#自动回复 间隔 群号 秒数（{MIN_CHECK_INTERVAL}-{MAX_CHECK_INTERVAL}）"
        try:
            gid = _parse_group_id(parts[1])
        except ValueError as exc:
            return str(exc)
        if gid not in allowed_set:
            return "该群不在允许名单中。"
        seconds = int(parts[2])
        try:
            cfg = store.set_check_interval(gid, seconds)
        except ValueError as exc:
            return str(exc)
        note = "" if cfg["enabled"] else "（当前该群自动回复尚未开启，可用 #自动回复 开启 群号）"
        return f"群 {gid} 的自动回复判断间隔已设为 {cfg['check_interval']} 秒。{note}"

    if sub in _LEVEL_WORDS:
        if len(parts) != 3:
            return "用法：#自动回复 频率 群号 低|标准|高（或 low/normal/high）"
        try:
            gid = _parse_group_id(parts[1])
        except ValueError as exc:
            return str(exc)
        if gid not in allowed_set:
            return "该群不在允许名单中。"
        try:
            cfg = store.set_level(gid, parts[2])
        except ValueError as exc:
            return str(exc)
        note = "" if cfg["enabled"] else "（当前该群自动回复尚未开启，可用 #自动回复 开启 群号）"
        return f"群 {gid} 的自动回复频率已设为「{LEVEL_LABELS[cfg['level']]}」。{note}"

    return USAGE


PLUGIN = PluginSpec(
    "autoreply",
    "群聊智能自动回复",
    {
        "autoreply": "管理群聊自动回复开关与冷却",
        "自动回复": "管理群聊自动回复开关与冷却",
    },
    handle,
    owner_only=True,
    private_only=True,
    config_keys=("AUTOREPLY_ENABLED",),
    guide=USAGE,
    manage_when_disabled=True,
)
