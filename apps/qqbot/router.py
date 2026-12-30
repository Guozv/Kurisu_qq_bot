import re
from functools import partial
import time
import asyncio
from urllib.parse import urlsplit
import logging
from dataclasses import dataclass, field

from packages.core.chat import ChatService, ConversationScope, PreparedTurn
from packages.core.autoreply import AutoReplyStore, should_auto_reply
from packages.core.hybrid import AuxiliaryModelRouter, Revoked
from packages.core.knowledge import COMPLEX
from packages.core.search_evidence import network_forbidden, observe, turn_deadline
from packages.core.cs_results import CsResults
from packages.core.hltv_mcp_client import hltv_tools
from packages.core import memory_trace
from packages.core.llm import LLMClient, LLMUnavailable
from packages.core.qq_probe import supervisor_status
from packages.core.media import MediaRef, MediaUnavailable
from packages.core.message_images import MessageImageResolver
from packages.core.image_search import ImageSearchClient, extract_image_query
from packages.core.link_intent import LinkIntentError, extract_link_request
from packages.core.share_cards import ShareCard, render_share_cards
from packages.core.tibo import TiboService
from packages.core.link_reader import LinkReader
from packages.core.url_auto_summary import UrlAutoSummaryStore, summarize_url_with_deepseek
from packages.core.outbound_media import StickerHint
from packages.core.stickers import StickerService
from packages.core.group_history import GroupHistoryClient
from packages.core.group_context import revoke_group_summaries
from packages.core.profile_learning import ProfileLearner
from packages.core.bilibili import BiliJobs
from packages.core.pixiv import PixivJobs
from packages.core.reply_blacklist import GroupReplyBlacklist
from packages.core.websearch import SearchClient, SearchUnavailable
from services.ddl_reminder import ReminderService
from services.steam_notifier import SteamService

from apps.qqbot import group_replies, link_summaries, request_media
from apps.qqbot.registry import load_plugins
from packages.platform import usage
from apps.qqbot.plugins import quiz
from packages.core.quiz import QuizStore
from apps.qqbot.memory import GroupResets
from apps.qqbot.transport import send_reply
from apps.qqbot.response_tasks import ReplyTasks
from apps.qqbot.group_turn import GroupTurns
from packages.core import chat_runtime, reasoning_turn, vision_diagnostics
from packages.core.agent_metrics import BudgetExceeded, span
from packages.core.reasoning_policy import NS as TIER_NS, tiering
from apps.qqbot.plugins.gpt import _active_model, _gpt_status
from packages.chat.routing import Selection, TurnBudget, select, timeout_seconds
from packages.core.chat_backend import label as backend_label
from packages.core.qq_commands import retired_search_command
from apps.qqbot.help import guide as usage_guide
from apps.qqbot.plugins.linkreader import reply as read_webpage
from packages.core.hustrun import HustStore


log = logging.getLogger(__name__)
AGENT_UNAVAILABLE = "个人助手暂时不可用，请稍后再试。"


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
    attachments: tuple[MediaRef, ...] = field(default=(), repr=False)
    reply_message_id: int | str | None = None
    forward_ids: tuple[str, ...] = field(default=(), repr=False)
    message_time: int | float | None = None
    has_nonchat_segments: bool = False
    quoted_text: str = field(default="", repr=False)
    share_cards: tuple[ShareCard, ...] = field(default=(), repr=False)
    has_quoted_share_card: bool = False
    sticker_context: dict = field(default_factory=dict, repr=False)
    mentioned_user_ids: tuple[int, ...] = field(default=(), repr=False)
    turn: object = field(default=None, repr=False)
    observed: bool = False
    feedback: str | None = field(default=None, repr=False)
    personal: object = field(default=None, repr=False)
    document_files: tuple[dict,...] = field(default=(),repr=False)
    retry_notice: bool = field(default=False, init=False, repr=False)
    explicit_at: bool = False
    post_refs: tuple = field(default=(),repr=False)
    post_valid: object = field(default=None,init=False,repr=False)
    agent_turn: bool = field(default=False, init=False, repr=False)
    _selection: Selection | None = field(default=None, init=False, repr=False, compare=False)
    management_receipt: str = field(default="", init=False, repr=False)


@dataclass
class Context:
    router: object
    request: Request
    defer_commit: bool = False
    settings: object = field(init=False)
    db: object = field(init=False)
    reminders: object = field(init=False)
    steam: object = field(init=False)
    bili: object = field(init=False)
    pixiv: object = field(init=False)
    blacklist: object = field(init=False)

    def __post_init__(self):
        for name in ("settings", "db", "reminders", "steam", "bili", "pixiv", "blacklist"):
            setattr(self, name, getattr(self.router, name))

    @property
    def web(self): return self.router.web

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
        self.cs = CsResults(settings, db)
        self.autoreply = AutoReplyStore(settings, db)
        self.url_auto_summary = UrlAutoSummaryStore(settings, db)
        self.url_summary_locks = {}
        self.url_summary_semaphore = asyncio.Semaphore(1)
        self.chat = ChatService(settings, db, self.llm, cs=self.cs,
                                hltv_mcp=hltv_tools(settings, self.cs))
        self.tibo = TiboService(settings, db, llm_getter=lambda: (
            self.llm if getattr(self.llm, "configured", False) else self.chat.gpt_llm
            if self.chat.gpt_llm is not None and self.chat.gpt_llm.configured
            and self.db.get_state("features", "gpt", self.settings.chatgpt_chat_enabled) else None
        ))
        self.cs.top20.llm_getter = lambda: (
            self.chat.gpt_llm
            if self.chat.gpt_llm is not None
            and getattr(self.chat.gpt_llm, "configured", False)
            and self.db.get_state("features", "gpt", getattr(self.settings, "chatgpt_chat_enabled", True))
            else self.llm
        )
        self.reminders = ReminderService(settings, db, self.llm)
        self.chat.reminders = self.reminders
        self.steam = SteamService(settings, db)
        self.bili = BiliJobs(settings, db)
        self.pixiv = PixivJobs(settings, db)
        self.blacklist = GroupReplyBlacklist(db, settings.bot_qq)
        self.chat.blacklist = self.blacklist
        self._web = web
        self.hustrun = HustStore(settings, db)
        self.quiz = QuizStore(settings, db)
        self.plugins = load_plugins()
        self.request_locks = {}
        self._auto_checks: dict[str, asyncio.Task | None] = {}
        self.reply_tasks = ReplyTasks(self)
        # Standalone routers can be embedded without the QQ agent runtime.
        # Once started, losing the coordinator must never reopen browser chat.
        self.personal_required = False
        self._personal = None
        db.execute_script(reasoning_turn.SCHEMA)
        self.turns = self.chat.group_turns = GroupTurns(self.chat)
        self.message_images = MessageImageResolver(settings)
        self.stickers = StickerService(settings, db, blacklist=self.blacklist)
        self.image_search = ImageSearchClient(settings.model_copy(update={"imagesearch_enabled": True}))
        self.link_reader = LinkReader(settings)
        self.chat.link_reader = self.link_reader
        self.group_context_archive = self.chat.group_archive
        self.group_history = GroupHistoryClient(settings, db, archive=self.group_context_archive,
                                                hidden=partial(quiz.hidden_from_history, self))
        self.profile_learner = ProfileLearner(self.chat.profiles.memory,self.llm)
        self.resets = GroupResets(self)
        self.hybrid = AuxiliaryModelRouter(settings, db)
        self.group_context_archive.hybrid = self.hybrid
        self.profile_learner.hybrid = self.hybrid
        self.stickers.auto.hybrid = self.hybrid
        self.stickers.interactions = self.chat.interactions
        from packages.core.relay_engine import RelayRuntime
        self.relay = RelayRuntime(self)

    @property
    def personal(self):
        return self._personal

    @personal.setter
    def personal(self, agent):
        self._personal = self.chat.personal = agent
        if agent is not None and hasattr(agent, "answer"):
            self.personal_required = True

    @property
    def agent_private(self):
        return self.personal_required or self.personal is not None

    @property
    def web(self):
        if self._web is None:
            from packages.core.webchat import WebChatClient
            self._web = WebChatClient(self.settings, self.db)
        return self._web

    @web.setter
    def web(self, client):
        self._web = client

    @property
    def web_private(self):
        return not self.agent_private and self.web.enabled

    @property
    def groups(self):
        return self.db.get_state("access", "groups", self.settings.group_ids)

    async def run_admin_command(self, row, params, now):
        from .admin_commands import run
        return await run(self, row, params, now)

    def set_feature(self,name,enabled):
        features = {"chat", "gmail", "ddl", "steam", "refine", "websearch", "group_profile_learning", "url_auto_summary"} | {p.name for p in self.plugins}
        if name not in features or type(enabled) is not bool:
            raise ValueError("功能设置无效。")
        if name == "chat" and not enabled:
            from packages.core.personal_delivery import put
            with self.db.transaction() as c:
                put(c, "features", name, False)
                revoke_group_summaries(c, self.settings.bot_qq, 0)
        else:
            self.db.set_state("features",name,enabled)
        if name in {"chat", "autoreply"} and not enabled:
            for key in tuple(self._auto_checks):
                self._supersede_check(key)
        if name in {"group_profiles","group_profile_learning"}:
            self.chat.profiles.memory.invalidate_pending()
        if name == "websearch" and hasattr(self.chat.search,"invalidate"):
            self.chat.search.invalidate()

    def set_group_access(self,group,enabled):
        if type(group) is not int or not 0<group<2**63 or type(enabled) is not bool:
            raise ValueError("群授权设置无效。")
        groups=self.groups
        if enabled:
            groups=sorted(set(groups+[group]))
        else:
            groups=[g for g in groups if g!=group]
            from packages.core import xhs_reader
            from packages.core.personal_delivery import put
            with self.db.transaction() as c:
                put(c, "access", "groups", groups)
                revoke_group_summaries(c, self.settings.bot_qq, group)
                vision_diagnostics.forget(c, ConversationScope(self.settings.bot_qq, "group", group))
                xhs_reader.forget_group(c,self.settings,group)
                self.quiz.revoke(c, group)
                self.relay.revoke(c, group)
            self.relay.cache.clear(group)
            self.reply_tasks.advance(f"{self.settings.bot_qq}:group:{group}")
            self.turns.clear(ConversationScope(self.settings.bot_qq, "group", group))
            self.resets.remove_group(group)
            self.chat.backends.clear_group(group)
            self.autoreply.clear_group(group)
            self.url_auto_summary.clear_group(group)
            self.hybrid.store.clear_group(group)
            self.chat.profiles.clear_group(group)
            self.group_context_archive.clear_group(group)
            self.chat.interactions.reset(group)
            self.steam.unsubscribe("group",group)
            with self.db.transaction() as conn:
                self.cs.unsubscribe_group(group,conn)
                self.tibo.unsubscribe_group(group,conn)
                conn.execute("DELETE FROM state WHERE namespace='group_image_stats' AND key=?",
                             (f"{self.settings.bot_qq}:group:{group}",))
                conn.execute("UPDATE outbox SET status='cancelled' WHERE target_kind='group' AND target_id=? AND status='pending'",(group,))
                conn.execute("DELETE FROM chat_events WHERE bot=? AND gid=?", (self.settings.bot_qq, group))
                scope_key = f"{self.settings.bot_qq}:group:{group}"
                conn.execute("DELETE FROM state WHERE namespace=? AND key=?", (TIER_NS, scope_key))
                conn.execute("DELETE FROM gpt_tier_turns WHERE bot=? AND scope=?", (self.settings.bot_qq, scope_key))
                conn.execute("DELETE FROM gpt_tier_corrections WHERE bot=? AND scope=?", (self.settings.bot_qq, scope_key))
                conn.execute("DELETE FROM chat_deliveries WHERE scope=?", (f"{self.settings.bot_qq}:group:{group}",))
                conn.execute("DELETE FROM chat_progress WHERE bot=? AND scope=?", (self.settings.bot_qq, f"{self.settings.bot_qq}:group:{group}"))
                conn.execute("DELETE FROM state WHERE namespace='chat_controls' AND key=?", (f"{self.settings.bot_qq}:group:{group}",))
                conn.execute("DELETE FROM state WHERE namespace='admin_workspace' AND key=?",(f"{self.settings.bot_qq}:members:{group}",))
        if enabled:
            self.db.set_state("access","groups",groups)

    def _permitted(self, req):
        if req.bot_id != self.settings.bot_qq or req.user_id == req.bot_id:
            return False
        owner = req.user_id == self.settings.owner_qq
        selection = select(req)
        command = selection.command
        help_requested = selection.help_topic is not None
        if req.kind == "private":
            return req.target_id == req.user_id and (owner or command in {"hustrun", "校园跑"} or help_requested)
        explicit_command = help_requested or any(command in p.group_direct for p in self.plugins)
        return (req.kind == "group" and req.target_id in self.groups
                and (req.addressed or explicit_command or quiz.argument(self, req) is not None)
                and not self.blacklist.blocked(req.target_id, req.user_id))

    def _auto_reply_eligible(self, req: Request) -> bool:
        return group_replies.eligible(self, req)

    def _url_auto_permitted(
        self,
        req: Request,
        *,
        url: str | None = None,
        urls: tuple[str, ...] | list[str] = (),
        from_share_card: bool = False,
    ) -> bool:
        return link_summaries.permitted(self, req, url=url, urls=urls, from_share_card=from_share_card)

    def _url_auto_eligible(self, req: Request) -> bool:
        return link_summaries.eligible(self, req)

    def _can_handle(self, req: Request) -> bool:
        return self._permitted(req) or self._url_auto_eligible(req) or self._auto_reply_eligible(req)

    def _research_budget(self, req):
        selection = select(req)
        if selection.uses_web(req, self.web_private):
            return 0
        if self._direct_gpt(req):
            if self.settings.websearch_auto or self.settings.cs_enabled or self.settings.linkreader_enabled:
                return (
                    self.settings.group_research_seconds
                    if req.kind == "group"
                    else self.settings.private_research_seconds
                )
            return 0
        if not (isinstance(self.chat.search, SearchClient) and self.chat.search.uses_builtin_search
                and self.settings.websearch_auto):
            return 0
        if req.kind == "group" and self.settings.group_chat_thinking == "enabled":
            return self.settings.group_research_seconds
        if req.kind == "private" and self.settings.private_chat_thinking == "enabled" and not self.web_private:
            return self.settings.private_research_seconds
        return 0

    def _direct_gpt(self, req):
        selection = select(req)
        if selection.uses_web(req, self.web_private):
            return False
        backends = getattr(self.chat, "backends", None)
        return selection.oneshot or bool(backends and backends.resolve(req) == "gpt")

    def _turn_timeout(self, req, *, automatic=False):
        if not automatic and self._direct_gpt(req):
            return tiering(self.settings, self.db, req.kind, req.target_id)["seconds"]
        # Public research can follow an independent speaker check. Reserve time
        # for evidence verification and writing even when a second lookup is slow.
        if not automatic and req.kind == "group":
            from packages.core.shared_posts import wants
            if wants(req, req.text.strip()):
                return tiering(self.settings, self.db, req.kind, req.target_id)["seconds"]
        return timeout_seconds(req, self.settings, self._research_budget(req),
                               complex_question=COMPLEX.search(req.text))

    def _supersede_check(self, key):
        return group_replies.supersede(self, key)

    async def _judge_auto_reply(self, req, scope):
        return await group_replies.judge(self, req, scope, decide=should_auto_reply)

    async def _handle_auto_reply(self, req: Request, scope: ConversationScope, lock: asyncio.Lock, *, send=None):
        return await group_replies.handle(self, req, scope, lock, send=send, deliver=send_reply)

    async def _handle_url_auto_summary(self, req: Request, scope: ConversationScope, *, send=None):
        return await link_summaries.handle(
            self, req, scope, send=send, summarize=summarize_url_with_deepseek, deliver=send_reply,
        )

    def observe_group(self, req):
        return group_replies.observe_group(self, req)

    def _personal_current(self, req):
        if req.post_valid is not None and not req.post_valid():
            return False
        if grant := getattr(req, "_site_grant", None):
            from packages.core.site_reader import valid
            if not valid(self.settings, self.db, grant):
                return False
        return req.kind != "private" or req.personal is None or bool(self.personal and self.personal.valid(req))

    async def _handle_quiz(self, req, argument, send):
        # Keep the ledger independent of chat locks, agents, media and memory.
        if not self._permitted(req):
            return None
        scope = ConversationScope(req.bot_id, req.kind, req.target_id)
        if send and self.chat.deliveries.seen(scope, req):
            return None
        self._supersede_check(scope.key)
        plugin = next(p for p in self.plugins if p.name == "quiz")
        if self.db.get_state("features", plugin.name, True):
            with usage.measure(self.db, "plugin", plugin.name):
                answer = await plugin.handler(Context(self, req), "竞猜", argument)
        else:
            answer = "该功能已关闭。"
        if not send or not answer:
            return answer
        return await send_reply(self.chat.deliveries, scope, req, "【竞猜】" + answer, send,
                                lambda: self._permitted(req))

    async def handle(self, req: Request, *, send=None):
        received = time.monotonic()
        req.personal = None
        req.retry_notice = False
        req.agent_turn = False
        req.post_valid = None
        req.management_receipt = ""
        req._autonomous_revision = None
        req._agent_check = None
        req.sticker_context = {}
        req.turn = None
        if (argument := quiz.argument(self, req)) is not None:
            return await self._handle_quiz(req, argument, send)
        self.observe_group(req)
        direct = self._permitted(req)
        if req.feedback:
            if not direct:
                return None
            scope = ConversationScope(req.bot_id, req.kind, req.target_id)
            if send and self.chat.deliveries.seen(scope, req):
                return None
            self._supersede_check(scope.key)
            if not send:
                return req.feedback
            return await send_reply(self.chat.deliveries, scope, req, req.feedback, send, lambda: self._permitted(req))
        if not direct:
            return await group_replies.route(self, req, send=send)
        text = req.text.lstrip()
        if retired_search_command(text):
            return None
        selection = select(req)
        timed = selection.api_turn(self.plugins) and not selection.uses_web(req, self.web_private)
        direct_gpt = timed and self._direct_gpt(req)
        budget = TurnBudget(
            received, self._turn_timeout(req) if timed else None, direct_gpt,
            timed and not direct_gpt and bool(self._research_budget(req)),
        )
        scope = ConversationScope(req.bot_id, req.kind, req.target_id)
        lock = self.request_locks.setdefault(scope.key, asyncio.Lock())
        started = received
        try:
            with span("queue"):
                async with asyncio.timeout(budget.queue(time.monotonic())):
                    await lock.acquire()
        except TimeoutError:
            # Do not initiate a new send while an earlier delivery owns the scope.
            return None if send or not self._permitted(req) else "这次没能在时限内完成，请稍后再试。"
        try:
            observe("queue", time.monotonic() - started)
            if not self._permitted(req) or (send and self.chat.deliveries.seen(scope, req)):
                return None
            self._supersede_check(scope.key)
            # A redelivery after a failed send must not repeat committed writes.
            if req.message_id is not None and str(req.message_id) and (receipt := self._ddl_receipt(req, scope)):
                req.sticker_context = {}
                if not send:
                    return receipt if self._permitted(req) else None
                return await send_reply(
                    self.chat.deliveries, scope, req, receipt, send, lambda: self._permitted(req),
                    metrics={"ddl_replayed": True}, after_text=self._after_text_sticker(req),
                )
            if timed and req.kind == "group":
                self.turns.start(scope, req)
                self.reply_tasks.advance(scope.key)
            queue_ms = round((time.monotonic() - started) * 1000)
            answer = await self._dispatch_budgeted(req, scope, send, budget)
            if not self._personal_current(req):
                return None
            if not send:
                return answer if self._permitted(req) else None
            if not answer:
                return None
            return await self._deliver(req, scope, send, answer, started, queue_ms)
        finally:
            lock.release()

    def _ddl_receipt(self, req, scope):
        if (req.kind != "private" or req.user_id != self.settings.owner_qq
                or not hasattr(getattr(self, "reminders", None), "get_turn_results")):
            return None
        saved = self.reminders.get_turn_results(scope.key, req.user_id, req.message_id)
        if any(item.get("ok") and item.get("action") != "list" for item in saved):
            from packages.core.ddl_tool import format_ddl_receipt
            return format_ddl_receipt(saved)

    async def _dispatch_budgeted(self, req, scope, send, budget):
        kwargs = {"defer_commit": True} if send else {}
        if budget.seconds is None:
            return await self._dispatch(req, **kwargs)
        progress = None
        seconds = budget.generation(time.monotonic())
        try:
            with turn_deadline(seconds), reasoning_turn.track(self.settings, self.db, scope, started=budget.started) as turn:
                if send:
                    needed = turn.confirmed if budget.direct_gpt and turn.config["mode"] == "smart" else None
                    progress = asyncio.create_task(self.reply_tasks.progress(req, scope, send, budget.started, needed=needed))
                async with asyncio.timeout(seconds):
                    return await self._dispatch(req, **kwargs)
        except TimeoutError:
            req.sticker_context = {}
            return self._ddl_receipt(req, scope) or "这次没能在时限内完成，请稍后再试。"
        finally:
            if progress:
                progress.cancel()
                await asyncio.gather(progress, return_exceptions=True)
            observe("turn", time.monotonic() - budget.started)

    async def _deliver(self, req, scope, send, answer, started, queue_ms):
        draft = answer if isinstance(answer, PreparedTurn) else None
        if draft:
            answer = draft.answer
            draft.metrics["elapsed_ms"] = round((time.monotonic() - started) * 1000)
            draft.metrics["queue_ms"] = queue_ms
        delivery = await send_reply(self.chat.deliveries, scope, req, answer, send,
                                lambda: self._permitted(req) and self.turns.valid(req) and self._personal_current(req),
                                metrics=draft.metrics if draft else None,
                                retry_text=bool(draft and not select(req).command),
                                retry_current=lambda: self.db.get_state("features", "chat_preflight_retry", True)
                                and (req.kind == "group" or (getattr(self.personal, "questions", None) is not None
                                     and self.personal.questions.is_current(req))),
                                schedule=self.reply_tasks.scheduler(scope, req),
                                on_confirm=partial(self.chat.confirm, draft) if draft else None,
                                after_text=self._after_text_sticker(req))
        if req.management_receipt and getattr(delivery, "state", "") == "sent" and delivery.receipts:
            from packages.core import bot_management
            bot_management.delivered(self, req.management_receipt, delivery.receipts[0])
        if (req.kind == "private" and req.user_id == self.settings.owner_qq
                and getattr(delivery, "state", "") == "sent" and getattr(delivery,"receipts",None)
                and getattr(self.personal, "memory", None) and self.personal.enabled()):
            try:
                from packages.core import file_context
                file_context.confirm(self.personal, req, delivery)
            except Exception as exc:
                log.warning("Skipped private file receipt (%s)", type(exc).__name__)
        return delivery

    async def _dispatch(self, req, **kwargs):
        try:
            return await self._handle_authorized(req, **kwargs)
        except (TimeoutError, BudgetExceeded, Revoked):
            raise
        except Exception as exc:
            if not (self.agent_private and req.kind == "private" and req.user_id == self.settings.owner_qq):
                raise
            # Do not log private text or ask another backend to repeat a failed action.
            log.warning("Personal agent unavailable (%s)", type(exc).__name__)
            req.personal = None
            req.agent_turn = False
            req.sticker_context = {}
            return AGENT_UNAVAILABLE

    async def _handle_authorized(self, req, *, defer_commit=False):
        owner = req.user_id == self.settings.owner_qq
        text = req.text.strip()
        private_owner = owner and req.kind == "private"
        selection = select(req)
        command, argument = selection.command, selection.argument
        natural = not command and selection.help_topic is None
        if owner and req.kind == "group" and self.personal and natural:
            from apps.qqbot import bot_management
            managed = await bot_management.handle(self, req)
            if managed is not None:
                return managed
        if private_owner and self.agent_private and natural:
            if error := self._input_error(req, selection):
                return error
            return await self._agent_answer(req, text=text, defer_commit=defer_commit)
        if private_owner and not natural and getattr(self.personal, "memory", None):
            # Explicit commands also consume the single-turn file reference.
            from packages.core import file_context
            file_context.begin(self.personal, req)
        if private_owner and req.document_files:
            from apps.qqbot.document_chat import answer as document_answer
            response = await document_answer(self, req)
            if response is not None:
                return response
        if not text and not selection.has_media:
            if req.kind == "group" and req.addressed and self.group_history.configured and not req.has_nonchat_segments:
                return await self._chat_turn(req, text="", defer_commit=defer_commit)
            return "请发送文字、图片或语音。"
        if len(text) > 6000:
            return "消息过长，请控制在 6,000 字符以内。"
        scope = ConversationScope(req.bot_id, req.kind, req.target_id)
        ctx = Context(self, req, defer_commit=defer_commit)
        gpt_oneshot = selection.oneshot
        web_private = private_owner and selection.uses_web(req, self.web_private)
        if selection.help_topic is not None:
            return usage_guide(self, req, selection.help_topic)
        sticker_command = command in {"表情", "sticker"}
        if error := self._input_error(req, selection):
            return error
        if req.attachments and not sticker_command and web_private:
            return "图片和语音目前通过模型 API 处理，请先发送 #web off 切换聊天通道。"
        if command in {"reset", "memory"}:
            args = argument.split()
            if command == "memory":
                if args[:1] != ["reset"]:
                    return ("使用 #memory reset me 清空自己的本群记忆。" if req.kind == "group"
                            else "使用 #memory reset 清空当前会话记忆。")
                args = args[1:]
            if web_private:
                return "当前使用 ChatGPT 网页会话；发送 #web new 开始新对话，原网页对话会保留。"
            try:
                if req.kind == "group":
                    return await self.resets.handle(scope, req, args)
                if args:
                    return "使用 #memory reset 清空当前私聊记忆。"
                await self.chat.clear(scope, message_id=req.message_id)
            except MediaUnavailable as exc:
                return str(exc)
            return "已清空当前会话记忆。"
        if command in {"status", "feature", "group"}:
            if not private_owner:
                return "请由主人在私聊中使用管理命令。"
            if command == "status":
                return self.status(await self.optional_health())
            parts = argument.split()
            if command == "feature":
                features = {"chat", "gmail", "ddl", "steam", "refine", "websearch", "url_auto_summary"} | {p.name for p in self.plugins}
                if len(parts) != 2 or parts[0] not in features or parts[1] not in {"on", "off"}:
                    return "用法：#feature chat|gmail|ddl|steam|refine|插件名 on|off"
                self.set_feature(parts[0],parts[1] == "on")
                return f"{parts[0]} 已{'开启' if parts[1] == 'on' else '关闭'}。"
            groups = self.groups
            if parts[:1] in (["grant-reset"], ["revoke-reset"]):
                return self.resets.manage(parts)
            if argument == "list":
                return "允许的群：" + (", ".join(map(str, groups)) or "无")
            if len(parts) != 2 or parts[0] not in {"allow", "remove"} or not parts[1].isdigit() or int(parts[1]) <= 0:
                return "用法：#group allow|remove 群号，或 #group list"
            group = int(parts[1])
            self.set_group_access(group,parts[0] == "allow")
            return "已更新群允许名单。"
        forbidden = network_forbidden(text)
        if forbidden and web_private:
            return "当前网页通道无法保证关闭检索。可以切到模型 API 通道后再问。"
        for plugin in self.plugins:
            if command not in plugin.commands:
                continue
            if forbidden and not (plugin.name == "gpt" and gpt_oneshot):
                return "本轮按要求不使用外部工具。"
            if plugin.owner_only and not owner or plugin.private_only and req.kind != "private":
                return "这个功能仅供主人在私聊中使用。"
            default = (
                self.settings.chatgpt_chat_enabled
                if plugin.name == "gpt"
                else getattr(self.settings, plugin.name + "_enabled", True)
            )
            if not plugin.manage_when_disabled and not self.db.get_state("features", plugin.name, default):
                return "该功能已关闭。"
            try:
                with usage.measure(self.db, "plugin", plugin.name):
                    return await plugin.handler(ctx, command, argument)
            except (ValueError, KeyError):
                return "参数不正确，请查看 #help。"
            except LLMUnavailable as exc:
                return str(exc)
        return await self._route_chat(req, text=text, defer_commit=defer_commit)

    def _input_error(self, req, selection):
        if len(req.text.strip()) > 6000:
            return "消息过长，请控制在 6,000 字符以内。"
        if (req.attachments and selection.command not in {"表情", "sticker"}
                and not self.db.get_state("features", "multimodal", self.settings.multimodal_enabled)):
            return "图片和语音聊天功能已关闭。"

    async def _route_chat(self, req, **kwargs):
        if req.kind == "private" and self.agent_private:
            return await self._agent_answer(req, **kwargs)
        return await self._chat_turn(req, **kwargs)

    async def _agent_answer(self, req, *, text, defer_commit=False, forced_backend=None):
        app = self.personal
        if app is None:
            return AGENT_UNAVAILABLE
        if not self.personal_required and not hasattr(app, "answer"):
            # Embedders may supply a context-only adapter without running QQ.
            result = await app.handle(req)
            if result is not None:
                return result
            if req.personal is None or not app.valid(req):
                return AGENT_UNAVAILABLE
            return await self._model_turn(req, text=text, defer_commit=defer_commit, forced_backend=forced_backend)
        result = await app.answer(req, text=text, defer_commit=defer_commit, forced_backend=forced_backend)
        if result is None and self._personal_current(req):
            req.agent_turn = False
            req.personal = None
            return AGENT_UNAVAILABLE
        return result

    async def _chat_turn(self, req, **kwargs):
        if req.kind == "private" and self.agent_private:
            return await self._agent_answer(req, **kwargs)
        return await self._model_turn(req, **kwargs)

    async def _chat_shortcut(self, req, scope, text, gpt_turn, defer_commit):
        forbidden = network_forbidden(text)
        literal_chat = text.startswith(("/", "#"))
        from packages.core.profile_dialogue import handle_profile_request
        profile_reply = await handle_profile_request(self,req)
        if profile_reply is not None:
            return True, profile_reply
        if req.kind == "group":
            from packages.core import shared_posts
            handled, result = await shared_posts.handle(
                self, req, scope, text, "gpt" if gpt_turn else "deepseek",
                defer_commit=defer_commit, forbidden=forbidden)
            if handled:
                return True, result
        if req.share_cards and not gpt_turn and not literal_chat and not forbidden:
            urls = tuple(dict.fromkeys(card.url for card in req.share_cards if card.url))
            if len(urls) == 1:
                try:
                    webpage = extract_link_request(urls[0] + "\n" + text, explicit=True)
                except LinkIntentError as exc:
                    return True, str(exc)
                return True, await read_webpage(Context(self, req, defer_commit=defer_commit), webpage)
        image_query = None if literal_chat else extract_image_query(text)
        if image_query is not None and not forbidden:
            if not self.db.get_state("features", "imagesearch", self.settings.imagesearch_enabled):
                return True, "搜图功能已关闭。"
            return True, await self.image_search.reply(scope, image_query)
        if not gpt_turn and not literal_chat and not forbidden and not req.attachments:
            try:
                webpage = extract_link_request(text)
            except LinkIntentError as exc:
                return True, str(exc)
            if webpage is not None:
                return True, await read_webpage(Context(self, req, defer_commit=defer_commit), webpage)
        return False, None

    async def _model_turn(
        self,
        req,
        *,
        text,
        forced_backend=None,
        defer_commit=False,
        auto_reply=False,
        prefetched_group_context=None,
        prefetched_media=None,
    ):
        owner = req.user_id == self.settings.owner_qq
        scope = ConversationScope(req.bot_id, req.kind, req.target_id)
        private_owner = owner and req.kind == "private"
        web_private = private_owner and self.web_private and not forced_backend
        gpt_turn = not web_private and (forced_backend or self.chat.backends.resolve(scope)) == "gpt"
        if req.share_cards and not text.strip():
            text = "看看这条分享卡片。"
        check_perm = (lambda: self._auto_reply_eligible(req)) if auto_reply else (lambda: self._permitted(req))
        if not auto_reply and getattr(req, "_autonomous_revision", None) is None:
            handled, result = await self._chat_shortcut(req, scope, text, gpt_turn, defer_commit)
            if handled:
                return result
        media = await request_media.for_turn(
            self, req, scope, text, auto_reply=auto_reply, prefetched_media=prefetched_media,
            forced_backend=forced_backend,
        )
        if media is None or isinstance(media, str):
            return media
        prepared, attachment_context = media.prepared, media.context
        text, intent_text = media.text, media.intent_text
        if not self.db.get_state("features", "chat", self.settings.chat_enabled):
            return None if auto_reply else "聊天功能已关闭，可以使用 #help 查看其他功能。"
        req.sticker_context = {"has_images":bool(req.attachments or (prepared and prepared.images)),"recent":[]}
        emotes = {}
        if web_private and network_forbidden(intent_text):
            return '当前网页通道无法保证关闭检索。可以切到模型 API 通道后再问。'
        if web_private:
            web_text = text + "\n\n" + render_share_cards(req.share_cards) if req.share_cards else text
            answer = await self.web.reply(web_text, bot_id=req.bot_id, message_id=req.message_id, **emotes)
            return self._decorate_chat(req, answer)
        try:
            image_attachments = tuple(ref for ref in req.attachments if ref.kind == "image") if auto_reply else req.attachments
            kwargs = {"attachments": image_attachments} if ((not auto_reply or prepared is not None) and image_attachments) else {}
            if req.kind == "group":
                if prefetched_group_context is not None:
                    kwargs["group_context"] = prefetched_group_context
                elif self.group_history.configured:
                    kwargs["group_context"] = await self.group_history.fetch(
                        scope, message_id=req.message_id, message_time=req.message_time,
                    )
                    if not check_perm():
                        return None
                context = await self.turns.prepare(scope, req, text, kwargs.get("group_context"))
                if not check_perm() or not self.turns.valid(req):
                    return None
                if context is not None:
                    kwargs["group_context"] = context
            context = kwargs.get("group_context")
            if context is not None:
                req.sticker_context["members"] = [(r.get("speaker_id"), r.get("speaker_name"))
                                                   for r in context.messages[-40:]]
                req.sticker_context["recent"] = [str(item.get("text", ""))[:200] for item in context.messages[-3:]]
            if prepared is not None:
                kwargs["prepared_media"] = prepared
            if attachment_context:
                kwargs["attachment_context"] = attachment_context
            if req.message_id is not None:
                kwargs["message_id"] = req.message_id
            if req.kind == "group" and req.reply_message_id is not None:
                kwargs["reply_message_id"] = req.reply_message_id
            if req.kind == "group" and req.mentioned_user_ids:
                kwargs["mentioned_user_ids"] = req.mentioned_user_ids
            if defer_commit:
                kwargs["defer_commit"] = True
            if getattr(req, "_autonomous_revision", None) is not None:
                kwargs["backend"] = "gpt"
            elif forced_backend:
                kwargs["backend"] = forced_backend
            if auto_reply:
                kwargs["auto_reply"] = True
            if req.share_cards:
                kwargs["share_cards"] = req.share_cards
            measured = time.monotonic()
            outcome = "failed"
            trace_token = memory_trace.bind(req.turn)
            try:
                answer = await self.chat.reply(scope, req.user_id, req.nickname, text,
                                               authorize_tools=lambda: check_perm() and self.turns.valid(req) and self._personal_current(req),
                                               **kwargs, **emotes)
                outcome = "success" if answer else "failed"
            except (TimeoutError, asyncio.CancelledError):
                outcome = "timeout"
                raise
            finally:
                memory_trace.reset(trace_token)
                if req.kind == "group":
                    chat_runtime.event(self.db, req.bot_id, req.target_id, "chat", outcome,
                                       ms=(time.monotonic()-measured)*1000)
            if not self.turns.valid(req) or not self._personal_current(req):
                return None
            if isinstance(answer, PreparedTurn):
                if req.turn:
                    answer.memory_hits = tuple(req.turn.hits)
                    answer.memory_trace = req.turn.trace
                if answer.metrics.get("ddl_calls") or answer.metrics.get("agent_operation"):
                    req.sticker_context = {}
                answer.answer = self._decorate_chat(req, answer.answer) or answer.assistant["content"]
                return answer
            return self._decorate_chat(req, answer)
        except BudgetExceeded:
            # A revoked background reservation must reach its scheduler, never
            # become a chat reply or trigger a provider fallback in this route.
            raise
        except (LLMUnavailable, MediaUnavailable, SearchUnavailable) as exc:
            req.sticker_context = {}
            if auto_reply:
                return None
            if (private_owner and defer_commit and gpt_turn and not forced_backend
                    and getattr(self.personal, "questions", None)
                    and self.personal.questions.offer(req, reasoning_turn.resolve(self.chat, scope, False), exc)):
                from apps.qqbot.question_retry import NOTICE
                return NOTICE
            return str(exc)

    def _after_text_sticker(self, req):
        automatic = getattr(self.stickers,"auto",None)
        return automatic.for_turn(req) if req.sticker_context and automatic is not None else None

    def _decorate_chat(self, req, answer):
        if isinstance(answer, StickerHint) and req.sticker_context:
            return answer.text
        if isinstance(answer, StickerHint):
            if not self._can_handle(req):
                return None
            return self.stickers.decorate(req, answer.text, answer.mood, position=answer.position, inline=answer.inline)
        return answer

    async def _prepare_auto_reply_media(self, req, scope, *, prefetched=None, include_shared=True):
        return await request_media.prepare_automatic(
            self, req, scope, prefetched=prefetched, include_shared=include_shared,
        )

    def _has_image_receipt(self, req, scope):
        return request_media.has_image_receipt(self, req, scope)

    def _quote_allowed(self, scope, context):
        return request_media.quote_allowed(self, scope, context)

    async def prepare_request_media(self, req, scope, *, allow_api=False):
        return await request_media.prepare_request(self, req, scope, allow_api=allow_api)

    async def optional_health(self):
        async def reachable(url):
            endpoint = urlsplit(url)
            try:
                async with asyncio.timeout(0.8):
                    _, writer = await asyncio.open_connection(endpoint.hostname, endpoint.port)
                    writer.close()
                    await writer.wait_closed()
                    return True
            except (TimeoutError, OSError, ValueError):
                return False

        web, speech = await asyncio.gather(reachable(self.settings.chatgpt_web_url),
                                          reachable(self.settings.speech_url))
        return {"chatgpt_web": web, "speech": speech}

    def status(self, optional=None):
        lines = ["服务状态："]
        now = time.time()
        for name in ("qqbot", "dispatcher", "gmail", "ddl", "steam", "steam_catalog", "bilibili", "pixiv", "maintenance", "chatgpt_web", "speech", "hustrun"):
            if optional is not None and name in optional:
                if not optional[name]:
                    lines.append(f"{name}: 按需关闭或服务不可达")
                    continue
                if name == "speech":
                    lines.append("speech: 服务已启动")
                    continue
            row = self.db.get_state("health", name)
            lines.append(f"{name}: {row.get('status', 'unknown')}（{int(now - row['at'])}秒前）" if row else f"{name}: 尚未启动")
        with self.db.transaction() as conn:
            counts = conn.execute("SELECT status,count(*) n FROM outbox GROUP BY status").fetchall()
        lines.append("通知队列：" + ", ".join(f"{r['status']}={r['n']}" for r in counts))
        default_backend = self.chat.backends.default()
        private_backend = (
            self.chat.backends.resolve(ConversationScope(self.settings.bot_qq, "private", self.settings.owner_qq))
            if self.settings.owner_qq
            else default_backend
        )
        gpt_st = _gpt_status(self.chat.gpt_llm)
        gpt_model = _active_model(self.chat.gpt_llm, gpt_st)
        gpt_ready = bool(gpt_st.get("connected") and gpt_st.get("plan") and gpt_model)
        lines.append("聊天默认后端：" + backend_label(default_backend))
        if self.web_private:
            lines.append("私聊通道：ChatGPT 网页")
        else:
            detail = backend_label(private_backend) + (f" / {gpt_model}" if private_backend == "gpt" and gpt_model else "")
            if self.agent_private:
                reason = self.personal.answer_disabled() if self.personal else AGENT_UNAVAILABLE
                lines.append(f"私聊通道：{reason or f'个人助手（{detail}）'}")
            else:
                lines.append(f"私聊通道：模型 API（{detail}）")
        lines.append("GPT 授权：" + (f"已连接（{gpt_model}）" if gpt_ready else "未连接"))
        overrides = self.chat.backends.group_overrides(self.groups)
        if overrides:
            lines.append("群聊后端覆盖：" + ", ".join(f"{gid}={backend_label(val)}" for gid, val in overrides.items()))
        if not self.db.get_state("features", "autoreply", getattr(self.settings, "autoreply_enabled", True)):
            lines.append("群聊自动回复：全局已关闭")
        else:
            enabled_auto = self.autoreply.enabled_groups(self.groups)
            lines.append("群聊自动回复：" + (", ".join(map(str, enabled_auto)) if enabled_auto else "未开启"))
        if not self.chat.profiles.feature_enabled():
            lines.append("群成员画像：全局已关闭")
        else:
            enabled_profiles = self.chat.profiles.enabled_groups(self.groups)
            lines.append("群成员画像：" + (", ".join(map(str, enabled_profiles)) if enabled_profiles else "未开启"))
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
