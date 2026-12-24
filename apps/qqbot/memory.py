"""Explicitly scoped group memory commands. QQ roles and display names confer no rights."""
import secrets
import time

from packages.core.chat import ConversationScope


class GroupResets:
    def __init__(self, router):
        self.router = router
        self.pending = {}  # Restart invalidates confirmation codes, never grants.

    def _admins(self, scope):
        return self.router.db.get_state("reset_admins", scope.key, [])

    def _cancel(self, scope):
        self.pending = {key: value for key, value in self.pending.items() if key[0] != scope.key}

    def remove_group(self, group):
        scope = ConversationScope(self.router.settings.bot_qq, "group", group)
        self._cancel(scope)
        self.router.db.set_state("reset_admins", scope.key, [])

    def manage(self, parts):
        # Called only from the private owner management branch.
        if len(parts) != 3 or not all(p.isascii() and p.isdecimal() and 0 < len(p) <= 12 for p in parts[1:]):
            return "用法为 #group grant-reset|revoke-reset 群号 QQ号。"
        group, member = map(int, parts[1:])
        if group not in self.router.groups or member <= 0 or member == self.router.settings.bot_qq:
            return "请指定允许名单内的群和有效成员。"
        scope = ConversationScope(self.router.settings.bot_qq, "group", group)
        admins = set(self._admins(scope))
        if parts[0] == "grant-reset":
            admins.add(member)
            action = "已授予"
        else:
            admins.discard(member)
            action = "已撤销"
        self._cancel(scope)
        self.router.db.set_state("reset_admins", scope.key, sorted(admins))
        return f"{action} {member} 对群 {group} 的整群记忆重置权限。"

    async def handle(self, scope, req, args):
        actor = req.user_id
        is_owner = actor == self.router.settings.owner_qq
        if args == ["me"]:
            await self.router.chat.clear_member(scope, actor, message_id=req.message_id, clear_profiles=is_owner)
            if is_owner:
                return "已清空你在本群的个人摘要、名下问答和动态画像。人工底稿、其他人的记录、他人的引用和 QQ 原消息仍保留。"
            return "已清空你在本群的个人摘要和名下问答。群友画像、其他人的记录、他人的引用和 QQ 原消息仍保留。"

        def permitted():
            return self.router._permitted(req) and (is_owner or actor in self._admins(scope))

        hint = "只清空自己的本群记忆请发 #memory reset me。"
        if not permitted():
            return hint + "整群重置仅限主人或主人为本群授权的管理员。"
        key = (scope.key, actor)
        now = time.monotonic()
        self.pending = {k: v for k, v in self.pending.items() if v[0] > now}
        if not args or args == ["group"]:
            code = secrets.token_hex(5)
            self.pending[key] = (now + 90, code)
            kept = "动态画像和聊天图片缓存，人工底稿保留。" if is_owner else "和聊天图片缓存，群友画像保留。"
            return (hint + f"整群重置将清空群 {scope.target_id} 所有成员的问答、摘要、{kept}"
                    f"确认请本人在本群 90 秒内发送 #memory reset group {code}")
        if len(args) != 2 or args[0] != "group":
            return hint + "整群重置请发 #memory reset group 获取确认码。"

        def confirm():
            item = self.pending.get(key)
            if (not item or item[0] <= time.monotonic() or not permitted()
                    or not secrets.compare_digest(item[1].encode(), args[1].encode())):
                return False
            self._cancel(scope)
            return True

        if not await self.router.chat.clear(scope, message_id=req.message_id, guard=confirm, clear_profiles=is_owner):
            return "确认码无效或已过期。没有清理记录。"
        return f"已清空群 {scope.target_id} 的整群记忆。"
