"""Local usage guides, filtered by the same user/session permissions as commands."""

import re
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

HELP_PATTERN = re.compile(r"^(?:#(?:help|帮助)|-help)(?:\s+(.*))?$", re.I | re.S)
ALIASES = {
    "校园": "hustrun",
    "校园跑": "hustrun",
    "体育": "hustrun",
    "提醒": "ddl",
    "截止日期": "ddl",
    "优惠": "steam",
    "折扣": "steam",
    "史低": "steam",
    "游戏": "steam",
    "cs2": "cs",
    "赛事": "cs",
    "赛果": "cs",
    "赛程": "cs",
    "b站": "bili",
    "bilibili": "bili",
    "p站": "pixiv",
    "pid": "pixiv",
    "小说": "pixiv",
    "搜图": "imagesearch",
    "链接": "linkreader",
    "读链接": "linkreader",
    "表情": "sticker",
    "润色": "refine",
    "图片": "multimodal",
    "语音": "multimodal",
    "media": "multimodal",
    "黑名单": "blacklist",
    "网页": "web",
    "gpt": "gpt",
    "模型": "gpt",
    "龙语": "gptlang",
    "龙语生成器": "gptlang",
    "gptlang": "gptlang",
    "ping": "example",
    "聊天": "chat",
    "记忆": "chat",
    "管理": "admin",
    "邮件": "gmail",
}


def parse_help(text):
    match = HELP_PATTERN.fullmatch(text.strip())
    return (match.group(1) or "").strip() if match else None


def visible(plugin, req, owner):
    if req.kind == "private" and not owner:
        return plugin.name == "hustrun"
    return not (plugin.owner_only and not owner or plugin.private_only and req.kind != "private")


def enabled(router, name):
    default = (
        router.settings.chatgpt_chat_enabled
        if name == "gpt"
        else getattr(router.settings, name + "_enabled", True)
    )
    return router.db.get_state("features", name, default)


def campus_guide(owner):
    lines = [
        "校园跑使用指南（仅私聊）",
        "1. #hustrun 登录 — 获取本人专属网页链接。",
        "2. 网页填写姓名、路线、距离（例如2050米），使用完整学号（保留U前缀）登录并完成验证码。密码只填网页。",
        "3. 登录后可点“只读自检”和“刷新校园跑记录”；记录仅显示学校本学期，包含手机端记录。",
        "4. #hustrun 上传 — 核对参数，再用 #hustrun 确认 确认码 提交；每天最多发起一次提交。",
        "#hustrun 上传 18:30 — 指定今天的运动结束时间后立即上传；也支持 YYYY-MM-DD HH:MM[:SS]。必须为已过去时间，开始时间按记录时长推算。",
        "校园认证每5分钟只读检查一次，失效后本人私聊提醒，同次失效不反复通知；重新登录后取消旧提醒。",
        "#hustrun 自动 on 10:00 — 固定时间；on 18:00-20:00 — 区间内每天随机选一分钟（含起止分钟）；off — 关闭。均为北京时间。",
        "随机计划当天持久保存，重启不重抽；查询 #hustrun 状态 可看今日计划。区间不跨天，错过区间会跳过。",
        "#hustrun 状态；#hustrun 日志 [任务号]；#hustrun 取消 任务号。",
        "#hustrun 解绑 — 按提示确认移除自己的校园登录。",
        "受邀好友先发送 #hustrun 绑定 邀请码；个人网页链接过期后重新发送 #hustrun 登录。",
    ]
    if owner:
        lines.append("主人：#hustrun 邀请 备注；#hustrun 用户；#hustrun 撤销 好友QQ号。")
    return "\n".join(lines)


def guide(router, req, argument):
    owner = req.user_id == router.settings.owner_qq
    private_owner = owner and req.kind == "private"
    allowed = [p for p in router.plugins if visible(p, req, owner)]
    topic = argument.strip().casefold()
    topic = ALIASES.get(topic, topic)
    if topic in ("all", "全部", "总览", "使用指南"):
        topic = ""
    if not topic:
        lines = [
            "Kurisu 使用指南",
            "#help 功能名 — 查看步骤和示例，例如 #help 校园跑、#help Steam。",
            "也可以发送 #帮助 或 -help。",
        ]
        if req.kind == "private" and not owner:
            lines.append("当前私聊开放校园跑功能。首次使用请向主人索取邀请码，再发 #hustrun 绑定 邀请码。")
        else:
            lines.extend(
                [
                    "主人可私聊个人助手，群聊请 @机器人或回复它的消息。",
                    "已允许群内，#help、-help、#gpt、#龙语、#gptlang、#steam、#bili、#pixiv、#pid、#表情、#sticker、#搜图、#imagesearch、#读链接、#read、#cs、#hltv、#竞猜 可直接发送；其他命令请 @机器人。",
                ]
            )
        lines.append("可用功能（按当前会话权限显示）：")
        for plugin in allowed:
            commands = "、".join("#" + c for c in plugin.commands)
            state = "" if enabled(router, plugin.name) else "【已关闭】"
            lines.append(f"{commands} — {plugin.description}{state}；指南 -help {plugin.name}")
        if private_owner:
            lines.extend(
                [
                    "#status — 查看服务状态和QQ连接。",
                    "#feature 功能名 on|off — 开关功能。",
                    "#group allow|remove 群号；#group list — 群允许名单。",
                    "-help 邮件 — Gmail 通知用法。",
                    "-help 管理 — 功能开关、状态和群允许名单。",
                ]
            )
        return "\n".join(lines)
    if req.kind == "private" and not owner and topic != "hustrun":
        return "当前私聊仅开放校园跑指南，请发送 -help 校园跑。"
    if topic == "chat":
        reset = "#web new 开始新对话" if private_owner and router.web_private else "#reset 清空当前会话记忆"
        if req.kind == "group":
            reset = "#memory reset me 仅清空自己的本群记忆。主人或本群获授权者可用 #reset 发起整群重置，需要再次确认"
        return (
            "聊天使用指南\n主人可直接私聊个人助手，群里请 @机器人或回复它的消息。\n"
            "各群和私聊分别保存上下文；图片可以直接发送、引用原消息，或继续询问本会话历史图片。\n"
            f"{reset}。\n时效问题可直接提问，需要来源时请说明。"
            "\n#gpt 你的问题 — 单次使用 GPT 回复（群内可直接发送，不改默认）。"
            "\n#搜图 关键词 — 搜索并发送一张图片；-help 表情 查看表情库；-help 润色 查看复核说明。"
            "\n#读链接 网址 [问题] — 概括公开网页或按问题阅读。"
            "\n-help 图片 查看图片理解和语音识别状态。"
        )
    if topic == "refine":
        status = "已启用" if enabled(router, "refine") else "已关闭"
        return (f"复杂回复复核当前{status}。看图、联网查证、详细问题和较长回复可多复核一次。"
                "复核失败仍使用原回答。主人可用 #feature refine on|off 切换。")
    if topic in {"admin", "gmail"}:
        if not private_owner:
            return "此指南仅供主人在私聊中查看。"
        if topic == "gmail":
            return (
                "Gmail 通知指南\n需先在服务器配置 Google OAuth 并完成本人授权。\n"
                "符合筛选规则的新邮件会推送到主人私聊；首次连接只建立基线。\n"
                "#feature gmail on|off 开关通知；#status 查看服务状态。\n"
                "OAuth 凭据请保存在服务器配置文件中。"
            )
        return (
            "管理指南（主人私聊）\n#status 查看后台服务、通知队列和QQ连接状态。\n"
            "#feature 功能名 on|off 开关功能，例如 #feature steam on。\n"
            "#group allow 群号、#group remove 群号、#group list 管理群允许名单。\n"
            "#group grant-reset|revoke-reset 群号 QQ号 授予或撤销整群记忆重置权限。\n"
            "-help 黑名单 查看屏蔽指定群成员回复的方法。\n"
            "#gpt status|on|off|default|private|group|models|model — 管理各会话 DeepSeek / GPT 聊天后端。\n"
            "#steam subscribe 群号、#steam unsubscribe 群号 管理允许群的Steam订阅。"
        )
    plugin = next(
        (p for p in allowed if p.name.casefold() == topic or topic in {c.casefold() for c in p.commands}),
        None,
    )
    if plugin is None:
        return "未找到此功能的可用指南。发送 -help 查看当前会话可用功能；私人功能请在私聊中查看。"
    prefix = "" if enabled(router, plugin.name) else "该功能当前已关闭；以下为使用指南。\n"
    if plugin.name == "quiz":
        from apps.qqbot.plugins.quiz import guide as quiz_guide
        return prefix + quiz_guide(owner)
    if plugin.name == "hustrun":
        return prefix + campus_guide(owner)
    if plugin.name == "ddl":
        example = (datetime.now(ZoneInfo(router.settings.timezone)) + timedelta(days=1)).strftime("%Y-%m-%d")
        return prefix + (
            "私人DDL指南\n"
            "自然对话（推荐）：在私聊中直接告诉个人助手，例如「明天晚上八点提醒我交报告」「我还有哪些 DDL」「把报告改到周日十点」，她会调用提醒工具自动保存或修改。\n"
            "手动命令：#ddl add 日期 时间 | 任务名 | 提前分钟\n"
            f"例如 #ddl add {example} 20:00 | 交报告 | 1440,60,0\n"
            "草稿模式：#ddl 下周五晚上八点交报告，提前一天提醒；核对日期后按提示确认。\n"
            "#ddl list 查看；#ddl edit 编号 日期 时间 | 任务名 修改；#ddl done 编号 完成；#ddl delete 编号 删除。\n"
            "默认北京时间，提前24小时、1小时和到期时提醒。"
        )
    if plugin.name == "multimodal":
        voice = "语音已启用，可直接发送QQ语音。" if router.settings.speech_enabled else "语音暂未启用。"
        return prefix + (
            "图片与语音指南\n直接发图片并附问题，或回复原图、引用聊天记录中的图片；也可询问本会话历史图片。\n"
            f"每次最多{router.settings.media_max_images}张图片。{voice}\n群里请 @机器人或回复它的消息。"
        )
    custom = getattr(plugin, "guide", "")
    module = sys.modules.get(getattr(plugin.handler, "__module__", ""))
    native = getattr(module, "USAGE", "") or getattr(module, "HELP", "")
    if plugin.name == "steam":
        from services.steam_notifier.queries import USAGE

        native = (
            USAGE
            + "\n示例：#steam 史低 1245620；#steam 优惠 预算100 中文；#steam 新游。\n价格范围为Steam国区人民币，优惠和史低用单张六列图，查单款直接发详情。"
        )
    if plugin.name == "example":
        native = "#ping — 检查机器人是否能正常回复；收到 pong 表示命令入口正常。群内请 @机器人后发送。"
    return prefix + (custom or native or "\n".join("#" + c + " — " + d for c, d in plugin.commands.items()))
