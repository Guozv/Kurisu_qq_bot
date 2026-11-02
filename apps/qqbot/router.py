import re
import time
from dataclasses import dataclass, field

from packages.core.chat import ChatService, ConversationScope
from packages.core.llm import LLMClient, LLMUnavailable
from packages.core.webchat import WebChatClient
from packages.core.qq_probe import supervisor_status
from services.ddl_reminder import ReminderService
from services.steam_notifier import SteamService

from apps.qqbot.registry import load_plugins


@dataclass
class Request:
    bot_id: int
    user_id: int
    kind: str
    target_id: int
    text: str
    addressed: bool = True
    nickname: str = ""
    message_id: int | str | None = None


@dataclass
class Context:
    router: object
    request: Request
    settings: object = field(init=False)
    db: object = field(init=False)
    reminders: object = field(init=False)
    steam: object = field(init=False)
    web: object = field(init=False)

    def __post_init__(self):
        for name in ("settings", "db", "reminders", "steam", "web"):
            setattr(self, name, getattr(self.router, name))

    @property
    def kind(self): return self.request.kind

    @property
    def user_id(self): return self.request.user_id

    @property
    def allowed_groups(self): return self.router.groups


class Router:
    def __init__(self, settings, db, llm=None, web=None):
        self.settings, self.db = settings, db
        self.llm = llm or LLMClient(settings)
        self.chat = ChatService(settings, db, self.llm)
        self.reminders = ReminderService(settings, db, self.llm)
        self.steam = SteamService(settings, db)
        self.web = web or WebChatClient(settings, db)
        self.plugins = load_plugins()

    @property
    def groups(self):
        return self.db.get_state("access", "groups", self.settings.group_ids)

    async def handle(self, req: Request):
        if req.bot_id != self.settings.bot_qq or req.user_id == req.bot_id:
            return None
        owner = req.user_id == self.settings.owner_qq
        if req.kind == "private":
            if not owner:
                return None
        elif req.kind == "group":
            if req.target_id not in self.groups or not req.addressed:
                return None
        else:
            return None
        text = req.text.strip()
        if not text:
            return "请发送文字消息。"
        if len(text) > 6000:
            return "消息过长，请控制在 6,000 字符以内。"
        scope = ConversationScope(req.bot_id, req.kind, req.target_id)
        ctx = Context(self, req)
        command, _, argument = text.lstrip("/").partition(" ")
        command = {"帮助": "help", "状态": "status", "清空记忆": "reset"}.get(command, command)
        private_owner = owner and req.kind == "private"
        web_private = private_owner and self.web.enabled
        if command in {"help", "帮助"}:
            lines = ["QQ助手命令：", "/reset — 查看网页会话重置方式" if web_private else "/reset — 清空当前会话记忆"]
            for plugin in self.plugins:
                if plugin.owner_only and not owner or plugin.private_only and req.kind != "private":
                    continue
                for cmd, description in plugin.commands.items():
                    lines.append(f"/{cmd} — {description}")
            if private_owner:
                lines += ["/status — 查看服务状态", "/feature 功能名 on|off — 功能开关（chat/gmail/ddl/steam/插件名）",
                          "/group allow|remove 群号 — 管理允许名单", "/group list — 查看允许名单",
                          "网页模式请用 /web new 开始新对话，DDL 请显式使用 /ddl 命令。" if web_private else
                          "也可以直接说：下周五晚上八点交报告，提前一天提醒我。"]
            return "\n".join(lines)
        if command in {"reset", "memory"} and (command == "reset" or argument == "reset"):
            if web_private:
                return "当前使用 ChatGPT 网页会话；发送 /web new 开始新对话，原网页对话会保留。"
            await self.chat.clear(scope)
            return "已清空当前会话记忆。"
        if command in {"status", "feature", "group"}:
            if not private_owner:
                return "请由主人在私聊中使用管理命令。"
            if command == "status":
                return self.status()
            parts = argument.split()
            if command == "feature":
                features = {"chat", "gmail", "ddl", "steam"} | {p.name for p in self.plugins}
                if len(parts) != 2 or parts[0] not in features or parts[1] not in {"on", "off"}:
                    return "用法：/feature chat|gmail|ddl|steam|插件名 on|off"
                self.db.set_state("features", parts[0], parts[1] == "on")
                return f"{parts[0]} 已{'开启' if parts[1] == 'on' else '关闭'}。"
            groups = self.groups
            if argument == "list":
                return "允许的群：" + (", ".join(map(str, groups)) or "无")
            if len(parts) != 2 or parts[0] not in {"allow", "remove"} or not parts[1].isdigit() or int(parts[1]) <= 0:
                return "用法：/group allow|remove 群号，或 /group list"
            group = int(parts[1])
            if parts[0] == "allow":
                groups = sorted(set(groups + [group]))
            else:
                groups = [g for g in groups if g != group]
                self.steam.unsubscribe("group", group)
                with self.db.transaction() as conn:
                    conn.execute("UPDATE outbox SET status='cancelled' WHERE target_kind='group' AND target_id=? AND status='pending'", (group,))
            self.db.set_state("access", "groups", groups)
            return "已更新群允许名单。"
        for plugin in self.plugins:
            if command not in plugin.commands:
                continue
            if plugin.owner_only and not owner or plugin.private_only and req.kind != "private":
                return "这个功能仅供主人在私聊中使用。"
            default = getattr(self.settings, plugin.name + "_enabled", True)
            if not self.db.get_state("features", plugin.name, default):
                return "该功能已关闭。"
            try:
                return await plugin.handler(ctx, command, argument)
            except (ValueError, KeyError):
                return "参数不正确，请查看 /help。"
            except LLMUnavailable as exc:
                return str(exc)
        natural_ddl = ("提醒我" in text or "ddl" in text.lower() or
                       (re.search(r"明天|后天|下周|本周|周[一二三四五六日天]|\d+[月日号]", text)
                        and re.search(r"交|提交|完成|截止|提醒", text)))
        if private_owner and not web_private and natural_ddl and self.db.get_state("features", "ddl", self.settings.ddl_enabled):
            try:
                return await self.reminders.handle(req.user_id, text)
            except LLMUnavailable as exc:
                return str(exc)
        if not self.db.get_state("features", "chat", self.settings.chat_enabled):
            return "聊天功能已关闭，可以使用 /help 查看其他功能。"
        if web_private:
            return await self.web.reply(text, bot_id=req.bot_id, message_id=req.message_id)
        try:
            return await self.chat.reply(scope, req.user_id, req.nickname, text)
        except LLMUnavailable as exc:
            return str(exc)

    def status(self):
        lines = ["服务状态："]
        now = time.time()
        for name in ("qqbot", "dispatcher", "gmail", "ddl", "steam", "maintenance", "chatgpt_web"):
            row = self.db.get_state("health", name)
            lines.append(f"{name}: {row.get('status', 'unknown')}（{int(now - row['at'])}秒前）" if row else f"{name}: 尚未启动")
        with self.db.transaction() as conn:
            counts = conn.execute("SELECT status,count(*) n FROM outbox GROUP BY status").fetchall()
        lines.append("通知队列：" + ", ".join(f"{r['status']}={r['n']}" for r in counts))
        lines.append("私聊通道：" + ("ChatGPT 网页" if self.web.enabled else "模型 API"))
        supervisor = supervisor_status(self.db)
        labels = {"online": "在线", "reconnecting": "恢复中", "transport_down": "消息连接异常",
                  "reauth_required": "需要重新扫码", "core_unhealthy": "QQ 核心异常",
                  "wrong_account": "登录账号不符", "unknown": "原因待确认", "maintenance": "维护中",
                  "not_started": "未运行"}
        lines.append("QQ 监管：" + labels.get(supervisor.get("status"), "状态待确认"))
        reason = supervisor.get("reason")
        if isinstance(reason, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", reason):
            lines.append("最近状态原因：" + reason)
        since = supervisor.get("since")
        if isinstance(since, (int, float)) and since > 0:
            lines.append(f"该状态已持续 {max(0, int(now - since))} 秒")
        recovered = supervisor.get("last_recovered_at")
        if isinstance(recovered, (int, float)) and recovered > 0:
            lines.append(f"最近恢复：{max(0, int(now - recovered))} 秒前")
        mail = supervisor.get("mail_status", "unconfigured")
        if isinstance(mail, dict):
            mail = mail.get("status", "unconfigured")
        mail_labels = {"unconfigured": "未配置", "config_error": "配置错误", "idle": "已配置",
                       "ready": "已配置", "sent": "已发送", "pending": "待发送", "retry": "等待重试",
                       "uncertain": "发送结果待核实", "failed": "发送失败"}
        lines.append("邮件告警：" + mail_labels.get(mail, "状态待确认"))
        counts = supervisor.get("recovery_counts")
        if isinstance(counts, dict):
            values = [f"{name}={counts[name]}" for name in ("qqbot", "napcat")
                      if isinstance(counts.get(name), int) and counts[name] >= 0]
            if values:
                lines.append("自动恢复次数：" + ", ".join(values))
        return "\n".join(lines)
