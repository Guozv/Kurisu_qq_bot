"""At most one unsubmitted, read-only owner question. Never persist a retry prompt."""

from __future__ import annotations

import asyncio
import re
import time
from contextlib import closing
from dataclasses import dataclass, replace

from apps.qqbot.transport import send_reply
from packages.core.model_center import pins
from packages.core import agent_mode, gpt_recovery, private_reliability, reasoning_turn
from packages.core.agent_metrics import GUARD
from packages.core.agent_store import Stale
from packages.core.chat import ConversationScope, PreparedTurn
from packages.core.llm_errors import LLMUnavailable
from packages.core.message_images import _message_id
from packages.core.personal_tools import CURRENT
from packages.core.private_hybrid import clean, options, owner
from packages.core.search_evidence import CURRENT_TIME, turn_deadline

NOTICE = "GPT 暂时连不上。这条问题还没提交，我会在 10 分钟内重试。改问或发送「取消续答」就会停止。"
TTL = 600
_RETRY = object()
_CANCEL = re.compile(
    r"(?:取消(?:续答|重试)?|停止(?:续答|重试)|不用(?:再)?(?:答|回答|重试)了?|算了|cancel)[。！!]*", re.I
)
_QUESTION = re.compile(
    r"[？?]|什么|为啥|怎么|如何|为何|怎样|哪里|哪个|哪些|多少|能否|是否|咋|啥|吗$|呢$|"
    r"解释|分析|证明|推导|讲讲|比较|对比|区别|原理|\b(what|why|how|which|explain|compare)\b",
    re.I,
)
_EXCLUDE = re.compile(
    r"https?://|www\.|提醒|定时|日程|截止|待办|订阅|监控|任务|邮件|邮箱|文件|附件|上传|下载|"
    r"转发|发送|发给|发我|通知|新增|删除|清空|重置|撤销|保存|下单|执行|记住|记下|设置|取消|"
    r"修改|改成|改为|创建|启用|关闭|开启|联网|搜一下|搜索|查一下|帮我查|"
    r"\b(ddl|email|send|delete|create|update|save|schedule|cancel|remind|subscribe|execute|run)\b",
    re.I,
)


@dataclass(repr=False)
class Pending:
    req: object
    scope: ConversationScope
    deadline: float
    revision: tuple
    due: float
    login_revision: str | None
    model_revision: int = 0
    send: object = None
    notice: str = ""
    delay: int = 10
    sending: bool = False


class QuestionRetry:
    def __init__(self, app, clock=time.monotonic):
        self.app, self.clock = app, clock
        self.latest = self.pending = self.running = None

    def begin(self, req):
        """Invalidate before waiting on the request lock, even during a model call."""
        if not owner(self.app.settings, req):
            return
        mid = _message_id(req.message_id)
        if mid and self.latest and mid == self.latest[0]:
            return
        stamp = getattr(req, "message_time", None)
        age = max(0, time.time() - stamp) if stamp else 0
        self.latest = (mid, self.clock() + TTL - age)
        if not self.pending and req.text.strip() == "取消续答":
            req.feedback = "当前没有待续答的问题。"
        if self.pending:
            self.pending = None
            if self.running:
                self.running.cancel()
            if _CANCEL.fullmatch(req.text.strip()):
                req.feedback = "已取消上一条问题的自动续答。"

    def is_current(self, req):
        return bool(self.latest and self.latest[0] and self.latest[0] == _message_id(req.message_id)
                    and self.clock() < self.latest[1])

    def _revision(self, req, scope, notice=None):
        a = self.app
        r, s = a.router, a.settings
        if (
            r.personal is not a
            or getattr(r.chat, "personal", None) is not a
            or not req.agent_turn
            or not a.valid(req)
            or not r._permitted(req)
            or r.chat.backends.resolve(scope) != "gpt"
            or not a.db.get_state("features", "chat", s.chat_enabled)
            or not a.db.get_state("features", "gpt", s.chatgpt_chat_enabled)
        ):
            return None
        with closing(a.db.connect()) as c:
            cfg = private_reliability.policy(c, s)
            mode = agent_mode.current(c, s)
            if not mode["enabled"] or not cfg["connection"] or not cfg["recovery"]:
                return None
            # A private reset deletes the acknowledged notice, even outside QQ.
            if (
                notice
                and not c.execute(
                    "SELECT 1 FROM chat_deliveries WHERE id=? AND scope=? AND sender=? AND state='sent'",
                    (notice, scope.key, req.user_id),
                ).fetchone()
            ):
                return None
            return cfg["revision"], options(c, s)["revision"], mode["revision"]

    def offer(self, req, turn, error):
        text = req.text.strip()
        if (
            not isinstance(error, gpt_recovery.GPTFailure)
            or error.kind != "connect"
            or CURRENT.get() is not req
            or not gpt_recovery.active()
            or not self.latest
            or not self.latest[0]
            or self.latest[0] != _message_id(req.message_id)
            or self.clock() >= self.latest[1]
            or not turn.plain_question
            or turn.requests != 1
            or turn.intent == "operation"
            or req.attachments
            or req.share_cards
            or req.forward_ids
            or req.reply_message_id is not None
            or req.quoted_text
            or req.has_nonchat_segments
            or req.document_files
            or req.has_quoted_share_card
            or text.startswith(("#", "/"))
            or any((req.personal or {}).get(key) for key in ("documents", "artifact", "report"))
            # Autonomous retries run a strictly local, read-only catalog. A noun
            # in a question says nothing about whether a write was attempted.
            or (getattr(req, "_autonomous_revision", None) is None and (
                CURRENT_TIME.search(text) or _EXCLUDE.search(text) or not _QUESTION.search(text)
            ))
            or not clean(text, self.app.settings, limit=6000, for_model=True)
        ):
            return False
        revision = self._revision(req, turn.scope)
        if revision is None:
            return False
        login_revision = getattr(gpt_recovery.active(), "login_revision", None) or None
        if getattr(self.app.router.chat.gpt_llm, "login", None) and not login_revision:
            return False
        model_revision = pins.current()
        if model_revision is None:
            with closing(self.app.db.connect()) as c:
                model_revision = pins.freeze(c, self.app.settings.bot_qq)
        self.pending = Pending(
            req, turn.scope, self.latest[1], revision, self.clock() + 10, login_revision,
            model_revision=model_revision,
        )
        req.retry_notice = True
        return True

    def acknowledge(self, req, delivery, send):
        item = self.pending
        if not item or item.req is not req:
            return
        if getattr(delivery, "state", None) != "sent" or not delivery.receipts:
            self.pending = None
            return
        item.notice, item.send = delivery.id, send

    def _valid(self, item):
        login = getattr(self.app.router.chat.gpt_llm, "login", None)
        return (
            self.pending is item
            and self.clock() < item.deadline
            and (login.current(item.login_revision) if login else item.login_revision is None)
            and self._revision(item.req, item.scope, item.notice) == item.revision
        )

    async def tick(self):
        item = self.pending
        if not item or self.running or item.sending:
            return
        if self.clock() >= item.deadline:
            self.pending = None
            return
        if not item.send or self.clock() < item.due or self.app.metrics.foreground:
            return
        retry = False
        try:
            if not self._valid(item):
                return
            started = time.time()
            self.running = asyncio.create_task(self._answer(item))
            try:
                draft = await self.running
            except (LLMUnavailable, Stale, TimeoutError):
                return
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                return
            finally:
                self.running = None
            if draft is _RETRY:
                item.delay = min(60, item.delay * 2)
                item.due = self.clock() + item.delay
                retry = True
                return
            if isinstance(draft, PreparedTurn) and self._valid(item):
                item.sending = True
                await self._deliver(item, draft, started)
        finally:
            if self.pending is item and not retry:
                self.pending = None

    async def _answer(self, item):
        a, req = self.app, item.req
        limit = min(a.router._turn_timeout(req), item.deadline - self.clock())
        current = CURRENT.set(req)
        guard = GUARD.set(lambda: self._valid(item))
        try:
            with (
                pins.pinned(item.model_revision),
                a.metrics.track("agent"),
                a.recovery_scope("qq:" + str(req.message_id)),
                turn_deadline(limit),
                reasoning_turn.track(a.settings, a.db, item.scope) as turn,
            ):
                turn.read_only_retry = True
                try:
                    async with asyncio.timeout(limit):
                        return await a.router.chat.reply(
                            item.scope,
                            req.user_id,
                            req.nickname,
                            req.text.strip(),
                            backend="gpt",
                            message_id=req.message_id,
                            authorize_tools=lambda: self._valid(item),
                            defer_commit=True,
                        )
                except gpt_recovery.GPTFailure as exc:
                    # A failed second round would replay an already submitted first round.
                    if exc.kind == "connect" and turn.requests == 1:
                        return _RETRY
                    raise
        finally:
            GUARD.reset(guard)
            CURRENT.reset(current)

    async def _deliver(self, item, draft, started):
        a, req = self.app, item.req
        async with a.router.request_locks[item.scope.key]:
            if not self._valid(item):
                return

            # The acknowledged notice already owns the incoming ID. A final send
            # is attempted only once, even if QQ's acknowledgement is lost.
            async def confirm(report):
                if self._valid(item):
                    await a.router.chat.confirm(draft, report)

            result = await send_reply(
                a.router.chat.deliveries,
                item.scope,
                replace(req, message_id=None),
                draft.assistant["content"],
                item.send,
                lambda: self._valid(item),
                metrics={**draft.metrics, "continued": True},
                on_confirm=confirm,
            )
            if result and result.state == "sent" and self._valid(item):
                a.confirm_turn(req, result, started, learn=True)
