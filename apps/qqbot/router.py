import re
from functools import partial
import time
import asyncio
from urllib.parse import urlsplit
import json
import logging
from dataclasses import dataclass, field, replace

from packages.core.chat import ChatService, ConversationScope, PreparedTurn
from packages.core.autoreply import AutoReplyStore, should_auto_reply
from packages.core.hybrid import AuxiliaryModelRouter, Revoked
from packages.core.competition import match_map_question
from packages.core.knowledge import COMPLEX
from packages.core.search_evidence import network_forbidden, observe, turn_deadline
from packages.core.cs_results import CsResults
from packages.core.hltv_mcp_client import hltv_tools
from packages.core.llm import LLMClient, LLMUnavailable
from packages.core.webchat import WebChatClient
from packages.core.qq_probe import supervisor_status
from packages.core.media import MediaRef, MediaUnavailable, PreparedMedia
from packages.core.message_images import MessageImageResolver
from packages.core.image_search import ImageSearchClient, extract_image_query
from packages.core.link_intent import LinkIntentError, extract_link_request
from packages.core.share_cards import ShareCard, render_share_cards
from packages.core.tibo import TiboService
from packages.core.link_reader import LinkReader, LinkReadUnavailable
from packages.core.url_auto_summary import (
    BlockedDomainError,
    UrlAutoSummaryStore,
    canonical_dedupe_key,
    check_page_quality,
    domain_blocked,
    extract_auto_url_source,
    format_url_summary,
    has_private_link,
    is_pure_link_message,
    is_video_url,
    summarize_url_with_deepseek,
)
from packages.core.outbound_media import StickerHint, sticker_quote_ok
from packages.core.stickers import StickerService
from packages.core.group_history import GroupHistoryClient
from packages.core.profile_learning import ProfileLearner
from packages.core.bilibili import BiliJobs
from packages.core.pixiv import PixivJobs
from packages.core.reply_blacklist import GroupReplyBlacklist
from packages.core.websearch import SearchClient, SearchUnavailable
from services.ddl_reminder import ReminderService
from services.steam_notifier import SteamService

from apps.qqbot.registry import load_plugins
from apps.qqbot.plugins import quiz
from packages.core.quiz import QuizStore
from apps.qqbot.memory import GroupResets
from apps.qqbot.transport import send_reply
from apps.qqbot.response_tasks import ReplyTasks
from apps.qqbot.group_turn import GroupTurns
from packages.core import chat_runtime, reasoning_turn, vision_diagnostics
from packages.core.agent_metrics import BudgetExceeded, span
from packages.core.reasoning_policy import NS as TIER_NS, tiering
from apps.qqbot.plugins.gpt import _active_model, _gpt_status, parse_gpt_oneshot
from packages.core.chat_backend import label as backend_label
from packages.core.qq_commands import retired_search_command, split_command
from apps.qqbot.help import parse_help, guide as usage_guide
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
    goal_checked: bool = field(default=False, init=False, repr=False)
    management_checked: bool = field(default=False, init=False, repr=False)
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
    web: object = field(init=False)
    bili: object = field(init=False)
    pixiv: object = field(init=False)
    blacklist: object = field(init=False)

    def __post_init__(self):
        for name in ("settings", "db", "reminders", "steam", "web", "bili", "pixiv", "blacklist"):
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
        self.web = web or WebChatClient(settings, db)
        self.hustrun = HustStore(settings, db)
        self.quiz = QuizStore(settings, db)
        self.plugins = load_plugins()
        self.request_locks = {}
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
    def web_private(self):
        return not self.agent_private and self.web.enabled

    @property
    def groups(self):
        return self.db.get_state("access", "groups", self.settings.group_ids)

    def set_feature(self,name,enabled):
        features = {"chat", "gmail", "ddl", "steam", "refine", "websearch", "group_profile_learning", "url_auto_summary"} | {p.name for p in self.plugins}
        if name not in features or type(enabled) is not bool:
            raise ValueError("功能设置无效。")
        self.db.set_state("features",name,enabled)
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
        command, _ = split_command(req.text)
        help_requested = parse_help(req.text) is not None
        if req.kind == "private":
            return req.target_id == req.user_id and (owner or command in {"hustrun", "校园跑"} or help_requested)
        explicit_command = help_requested or command in {
            "steam", "bili", "pixiv", "pid", "sticker", "表情", "imagesearch", "搜图",
            "read", "读链接", "cs", "hltv", "gpt", "龙语", "gptlang",
        }
        return (req.kind == "group" and req.target_id in self.groups
                and (req.addressed or explicit_command or quiz.argument(self, req) is not None)
                and not self.blacklist.blocked(req.target_id, req.user_id))

    def _auto_reply_eligible(self, req: Request) -> bool:
        if req.bot_id != self.settings.bot_qq or req.user_id == req.bot_id:
            return False
        if req.kind != "group" or req.addressed or req.target_id not in self.groups:
            return False
        if self.blacklist.blocked(req.target_id, req.user_id):
            return False
        if self.chat.profiles.is_bot(req.target_id, req.user_id):
            return False
        if has_private_link(req):
            return False
        if not self.db.get_state("features", "chat", self.settings.chat_enabled):
            return False
        if not self.db.get_state("features", "autoreply", getattr(self.settings, "autoreply_enabled", True)):
            return False
        if not self.autoreply.enabled(req.target_id):
            return False
        stripped = req.text.strip()
        if len(stripped) > 2000:
            return False
        if not stripped:
            if req.share_cards:
                return True
            has_image = any(ref.kind == "image" for ref in req.attachments)
            vision_on = bool(
                self.settings.vision_enabled
                and self.db.get_state("features", "multimodal", self.settings.multimodal_enabled)
            )
            return has_image and vision_on
        if split_command(stripped)[0] or stripped.startswith("/") or parse_help(stripped) is not None or retired_search_command(stripped):
            return False
        return True

    def _url_auto_permitted(
        self,
        req: Request,
        *,
        url: str | None = None,
        urls: tuple[str, ...] | list[str] = (),
        from_share_card: bool = False,
    ) -> bool:
        if req.bot_id != self.settings.bot_qq or req.user_id == req.bot_id:
            return False
        if req.kind != "group" or req.addressed or req.target_id not in self.groups:
            return False
        if self.blacklist.blocked(req.target_id, req.user_id):
            return False
        if self.chat.profiles.is_bot(req.target_id, req.user_id):
            return False
        if not self.db.get_state("features", "linkreader", self.settings.linkreader_enabled):
            return False
        if not self.db.get_state("features", "url_auto_summary", getattr(self.settings, "url_auto_summary_enabled", True)):
            return False
        cfg = self.url_auto_summary.config(req.target_id)
        if not cfg["enabled"]:
            return False
        if from_share_card and not cfg["include_share_cards"]:
            return False
        candidates = (url, *urls)
        for target in candidates:
            if target and domain_blocked(target, cfg["blocked_domains"]):
                return False
        return True

    def _url_auto_eligible(self, req: Request) -> bool:
        if not self._url_auto_permitted(req):
            return False
        if not getattr(self.llm, "configured", False):
            return False
        cfg = self.url_auto_summary.config(req.target_id)
        return extract_auto_url_source(req, include_share_cards=cfg["include_share_cards"]) is not None

    def _can_handle(self, req: Request) -> bool:
        return self._permitted(req) or self._url_auto_eligible(req) or self._auto_reply_eligible(req)

    def _research_budget(self, req):
        has_media = bool(req.attachments or req.reply_message_id is not None or req.forward_ids or req.share_cards)
        oneshot, _ = parse_gpt_oneshot(req.text, has_media=has_media)
        backends = getattr(self.chat, "backends", None)
        resolved = backends.resolve(ConversationScope(req.bot_id, req.kind, req.target_id)) if backends else "deepseek"
        if oneshot or resolved == "gpt":
            if req.kind == "private" and self.web_private and not oneshot:
                return 0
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
        oneshot, _ = parse_gpt_oneshot(req.text, has_media=bool(req.attachments or req.reply_message_id or req.forward_ids))
        selected = self.chat.backends.resolve(ConversationScope(req.bot_id, req.kind, req.target_id))
        return (oneshot or selected == "gpt") and not (req.kind == "private" and self.web_private and not oneshot)

    def _turn_timeout(self, req, *, automatic=False):
        if not automatic and self._direct_gpt(req):
            return tiering(self.settings, self.db, req.kind, req.target_id)["seconds"]
        # Public research can follow an independent speaker check. Reserve time
        # for evidence verification and writing even when a second lookup is slow.
        if not automatic and req.kind == "group":
            from packages.core.shared_posts import wants
            if wants(req, req.text.strip()):
                return tiering(self.settings, self.db, req.kind, req.target_id)["seconds"]
        research = self._research_budget(req)
        budget = research + 25 if research else 0
        if not (req.attachments or req.reply_message_id is not None or req.forward_ids or COMPLEX.search(req.text)):
            return max(35.0, budget)
        # Downloads and speech recognition precede generation and can run sequentially.
        media = sum(ref.kind in {"image", "audio"} for ref in req.attachments)
        audio = any(ref.kind == "audio" for ref in req.attachments)
        if req.reply_message_id is not None or req.forward_ids:
            media = max(self.settings.media_max_images, media)
        preparation = media * self.settings.media_timeout_seconds
        if audio:
            preparation += self.settings.speech_timeout_seconds
        return max(60.0, preparation + max(20.0, budget))

    async def _handle_auto_reply(self, req: Request, scope: ConversationScope, lock: asyncio.Lock, *, send=None):
        async with lock:
            if not self._auto_reply_eligible(req) or not self.autoreply.can_check(req.target_id):
                return None
            if send and self.chat.deliveries.seen(scope, req):
                return None
            self.autoreply.mark_checked(req.target_id)
            self.turns.start(scope, req)
            group_context = (
                await self.group_history.fetch(scope, message_id=req.message_id, message_time=req.message_time)
                if self.group_history.configured
                else None
            )
            if not self._auto_reply_eligible(req):
                return None
            level = self.autoreply.config(req.target_id)["level"]
            if self.chat.interactions.restrained(req.target_id):
                level = "low"
            prefetched_media = None
            judge_images = ()
            if any(ref.kind == "image" for ref in req.attachments):
                pre_prepared, pre_ctx, pre_refs = await self._prepare_auto_reply_media(
                    req, scope, include_shared=False
                )
                if not req.text.strip() and (pre_prepared is None or not pre_prepared.images):
                    return None
                if pre_prepared and pre_prepared.images:
                    prefetched_media = (pre_prepared, pre_ctx, pre_refs)
                    judge_images = pre_prepared.images
            options = {}
            if self.settings.hybrid_enabled and not judge_images:
                options = {"hybrid": self.hybrid, "allowed": lambda: self._auto_reply_eligible(req)}
            with span("judge"):
                passed = await should_auto_reply(
                    self.chat, scope, req, group_context=group_context, level=level, images=judge_images, **options
                )
            chat_runtime.event(self.db, req.bot_id, req.target_id, "auto", "judge_pass" if passed else "judge_skip")
            if not passed or not self.turns.valid(req):
                return None
            self.reply_tasks.advance(scope.key)
            started = time.monotonic()
            seconds = self._turn_timeout(req, automatic=True)
            try:
                with turn_deadline(seconds), reasoning_turn.track(self.settings, self.db, scope, automatic=True):
                    async with asyncio.timeout(seconds):
                        for attempt in range(2):
                            answer = await self._chat_turn(
                                req, text=req.text.strip(), defer_commit=True, auto_reply=True,
                                prefetched_group_context=group_context, prefetched_media=prefetched_media,
                            )
                            if not answer or not self.turns.valid(req):
                                return None
                            outcome = self.turns.review(req, retried=bool(attempt))
                            if outcome == "keep":
                                break
                            chat_runtime.event(self.db, req.bot_id, req.target_id, "auto", outcome)
                            if outcome == "cancel" or not self._auto_reply_eligible(req):
                                return None
                            group_context = self.turns.updated_context(scope, req, group_context)
            except TimeoutError:
                return None
            finally:
                observe("turn", time.monotonic() - started)
            if not answer or not self._auto_reply_eligible(req):
                return None
            if not send:
                if isinstance(answer, PreparedTurn):
                    async with self.chat.lock(scope):
                        if not self.turns.valid(req) or not self._auto_reply_eligible(req):
                            return None
                        await self.chat._save(answer)
                    answer = answer.answer
                self.autoreply.mark_replied(req.target_id)
                return answer
            draft = answer if isinstance(answer, PreparedTurn) else None
            if draft:
                answer = draft.answer
                draft.metrics["elapsed_ms"] = round((time.monotonic() - started) * 1000)
            report = await send_reply(
                self.chat.deliveries,
                scope,
                req,
                answer,
                send,
                lambda: self._auto_reply_eligible(req) and self.turns.valid(req),
                metrics=draft.metrics if draft else None,
                on_confirm=partial(self.chat.confirm, draft) if draft else None,
                quote_reply=False, schedule=self.reply_tasks.scheduler(scope, req),
                after_text=self._after_text_sticker(req),
            )
            if report is not None and (report.parts_sent > 0 or report.state == "sent"):
                self.autoreply.mark_replied(req.target_id)
                chat_runtime.event(self.db, req.bot_id, req.target_id, "auto", "sent")
            return report

    async def _handle_url_auto_summary(self, req: Request, scope: ConversationScope, *, send=None):
        gid = int(req.target_id)
        cfg = self.url_auto_summary.config(gid)
        found = extract_auto_url_source(req, include_share_cards=cfg["include_share_cards"])
        if not found:
            return None
        url, from_share_card = found
        if domain_blocked(url, cfg["blocked_domains"]):
            self.url_auto_summary.record_stat(gid, "skipped_blocked_domain")
            return None
        lock = self.url_summary_locks.setdefault(gid, asyncio.Lock())
        if lock.locked() or self.url_summary_semaphore.locked():
            self.url_auto_summary.record_stat(gid, "skipped_busy")
            return None
        async with self.url_summary_semaphore:
            async with lock:
                if not self._url_auto_permitted(req, url=url, from_share_card=from_share_card):
                    self.url_auto_summary.record_stat(gid, "skipped_revoked")
                    return None
                if send and self.chat.deliveries.seen(scope, req):
                    return None
                dedupe_key = canonical_dedupe_key(url)
                if self.url_auto_summary.is_duplicate(gid, dedupe_key):
                    self.url_auto_summary.record_stat(gid, "skipped_duplicate")
                    return None
                if self.url_auto_summary.in_cooldown(gid):
                    self.url_auto_summary.record_stat(gid, "skipped_cooldown")
                    return None

                seen_urls: list[str] = [url]

                def _record_url(target_url: str | None) -> None:
                    if target_url and target_url not in seen_urls:
                        seen_urls.append(target_url)

                def _check_hop(target_url: str) -> None:
                    _record_url(target_url)
                    latest_cfg = self.url_auto_summary.config(gid)
                    if domain_blocked(target_url, latest_cfg["blocked_domains"]):
                        raise BlockedDomainError("domain_blocked")

                try:
                    page = await self.link_reader.read(url, url_policy=_check_hop)
                except BlockedDomainError:
                    self.url_auto_summary.record_stat(gid, "skipped_blocked_domain")
                    return None
                except LinkReadUnavailable:
                    self.url_auto_summary.record_stat(gid, "skipped_unreadable")
                    return None
                _record_url(page.url)
                latest_cfg = self.url_auto_summary.config(gid)
                if any(domain_blocked(u, latest_cfg["blocked_domains"]) for u in seen_urls):
                    self.url_auto_summary.record_stat(gid, "skipped_blocked_domain")
                    return None
                if not self._url_auto_permitted(req, urls=seen_urls, from_share_card=from_share_card):
                    self.url_auto_summary.record_stat(gid, "skipped_revoked")
                    return None
                final_dedupe = canonical_dedupe_key(page.url)
                if self.url_auto_summary.is_duplicate(gid, final_dedupe):
                    self.url_auto_summary.record_stat(gid, "skipped_duplicate")
                    return None
                self.url_auto_summary.record_stat(gid, "parsed")
                if not check_page_quality(page):
                    self.url_auto_summary.record_stat(gid, "skipped_low_quality")
                    return None
                self.url_auto_summary.record_stat(gid, "llm_calls")
                known_ids = (gid, self.settings.bot_qq, self.settings.owner_qq, req.user_id)
                item = await summarize_url_with_deepseek(
                    self.llm, self.settings, page, known_ids=known_ids, hybrid=self.hybrid, gid=gid,
                    allowed=lambda: self._url_auto_permitted(req, urls=seen_urls, from_share_card=from_share_card),
                )
                if item is None:
                    self.url_auto_summary.record_stat(gid, "skipped_llm_error")
                    return None
                if not self._url_auto_permitted(req, urls=seen_urls, from_share_card=from_share_card):
                    self.url_auto_summary.record_stat(gid, "skipped_revoked")
                    return None
                video = is_video_url(url) or is_video_url(page.url)
                answer = format_url_summary(item, url=page.url, include_url=False, is_video=video)
                extra_keys = (final_dedupe,) if final_dedupe != dedupe_key else ()
                if not send:
                    self.url_auto_summary.mark_delivered(gid, dedupe_key, extra_keys=extra_keys, uncertain=False)
                    return answer
                report = await send_reply(
                    self.chat.deliveries,
                    scope,
                    req,
                    answer,
                    send,
                    lambda: self._url_auto_permitted(req, urls=seen_urls, from_share_card=from_share_card),
                    quote_reply=True,
                )
                if report is None:
                    return None
                if report.state == "sent" or report.parts_sent > 0:
                    self.url_auto_summary.mark_delivered(gid, dedupe_key, extra_keys=extra_keys, uncertain=False)
                    if report.receipts:
                        self.group_context_archive.offer_bot_reply(scope, report.receipts[0], answer)
                elif report.state == "uncertain":
                    # Keep cooldown and 10-minute dedupe on uncertain delivery so we never replay blindly.
                    self.url_auto_summary.mark_delivered(gid, dedupe_key, extra_keys=extra_keys, uncertain=True)
                elif report.error == "AccessRevoked":
                    self.url_auto_summary.record_stat(gid, "skipped_revoked")
                else:
                    self.url_auto_summary.record_stat(gid, "send_failed")
                return report

    def observe_group(self, req):
        if req.observed or req.kind != "group" or quiz.argument(self, req) is not None:
            return
        req.observed = True
        if (req.bot_id != self.settings.bot_qq or req.user_id == req.bot_id
                or req.target_id not in self.groups or self.blacklist.blocked(req.target_id, req.user_id)
                or has_private_link(req)):
            return
        if req.reply_message_id is not None and self.db.get_state("features", "chat", self.settings.chat_enabled):
            req.feedback = self.chat.interactions.feedback(req)
            if req.feedback:
                # feedback() verified the quoted receipt belongs to this bot and this group.
                req.addressed = True
                return
        self.turns.observe(req)
        self.chat.interactions.observe(req)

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
        plugin = next(p for p in self.plugins if p.name == "quiz")
        if self.db.get_state("features", plugin.name, True):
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
        req.goal_checked = False
        req.management_checked = False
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
            if not send:
                return req.feedback
            scope = ConversationScope(req.bot_id, req.kind, req.target_id)
            return await send_reply(self.chat.deliveries, scope, req, req.feedback, send, lambda: self._permitted(req))
        url_group_active = (not direct) and self._url_auto_permitted(req)
        url_eligible = (not direct) and self._url_auto_eligible(req)
        is_auto = (not direct) and self._auto_reply_eligible(req)
        if not direct and not url_group_active and not is_auto:
            return None
        if not direct:
            scope = ConversationScope(req.bot_id, req.kind, req.target_id)
            if url_eligible:
                try:
                    url_res = await self._handle_url_auto_summary(req, scope, send=send)
                except Revoked:
                    # Mixed text + link must not start an auto-reply after the request was withdrawn.
                    return None
                if url_res is not None:
                    return url_res
            if url_group_active and (is_pure_link_message(req) or has_private_link(req)):
                # Never fall through to ordinary auto-reply / GPT for pure links or private links.
                return None
            if not is_auto:
                return None
            lock = self.request_locks.setdefault(scope.key, asyncio.Lock())
            if lock.locked() or not self.autoreply.can_check(req.target_id):
                return None
            return await self._handle_auto_reply(req, scope, lock, send=send)
        text = req.text.lstrip()
        if retired_search_command(text):
            return None
        command, _ = split_command(text)
        has_media = bool(req.attachments or req.reply_message_id is not None or req.forward_ids or req.share_cards)
        gpt_oneshot, _ = parse_gpt_oneshot(text, has_media=has_media)
        api_turn = (parse_help(text) is None
                    and command not in {"status", "状态", "feature", "group", "reset", "清空记忆", "memory"}
                    and (gpt_oneshot or not any(command in plugin.commands for plugin in self.plugins)))
        timed = api_turn and (gpt_oneshot or not (req.kind == "private" and self.web_private))
        seconds = self._turn_timeout(req) if timed else None
        scope = ConversationScope(req.bot_id, req.kind, req.target_id)
        lock = self.request_locks.setdefault(scope.key, asyncio.Lock())
        started = received
        direct_gpt = timed and self._direct_gpt(req)
        research = timed and not direct_gpt and bool(self._research_budget(req))
        try:
            with span("queue"):
                queue_budget = seconds * 2 if research else seconds
                if direct_gpt:
                    queue_budget = max(.001, seconds - (time.monotonic()-started))
                async with asyncio.timeout(queue_budget):
                    await lock.acquire()
        except TimeoutError:
            # Do not initiate a new send while an earlier delivery owns the scope.
            return None if send or not self._permitted(req) else "这次没能在时限内完成，请稍后再试。"
        try:
            observe("queue", time.monotonic() - started)
            if not self._permitted(req) or (send and self.chat.deliveries.seen(scope, req)):
                return None
            # Short-circuit redelivery of a message that already committed DDL writes
            # before a send failure/cancellation, without re-matching or re-invoking the LLM.
            if (
                req.kind == "private"
                and req.user_id == self.settings.owner_qq
                and req.message_id is not None
                and str(req.message_id) != ""
                and getattr(self, "reminders", None) is not None
                and hasattr(self.reminders, "get_turn_results")
            ):
                prior_saved = self.reminders.get_turn_results(scope.key, req.user_id, req.message_id)
                if any(r.get("ok") and r.get("action") != "list" for r in prior_saved):
                    from packages.core.ddl_tool import format_ddl_receipt

                    req.sticker_context = {}
                    replayed_answer = format_ddl_receipt(prior_saved)
                    if not send:
                        return replayed_answer if self._permitted(req) else None
                    return await send_reply(
                        self.chat.deliveries, scope, req, replayed_answer, send,
                        lambda: self._permitted(req), metrics={"ddl_replayed": True},
                        after_text=self._after_text_sticker(req),
                    )
            if timed and req.kind == "group":
                self.turns.start(scope, req)
                self.reply_tasks.advance(scope.key)
            kwargs = {"defer_commit": True} if send else {}
            queue_ms = round((time.monotonic() - started) * 1000)
            progress = None
            if timed:
                # An independent speaker gets a full research window after queueing.
                budget = seconds if research else max(.001, seconds - (time.monotonic() - started))
                try:
                    with turn_deadline(budget), reasoning_turn.track(self.settings, self.db, scope, started=started) as turn:
                        if send:
                            needed = turn.confirmed if direct_gpt and turn.config["mode"] == "smart" else None
                            progress = asyncio.create_task(self.reply_tasks.progress(req, scope, send, started, needed=needed))
                        async with asyncio.timeout(budget):
                            answer = await self._dispatch(req, **kwargs)
                except TimeoutError:
                    answer = "这次没能在时限内完成，请稍后再试。"
                    if (
                        req.kind == "private"
                        and req.user_id == self.settings.owner_qq
                        and getattr(self, "reminders", None) is not None
                        and hasattr(self.reminders, "get_turn_results")
                    ):
                        saved = self.reminders.get_turn_results(scope.key, req.user_id, req.message_id)
                        if any(r.get("ok") and r.get("action") != "list" for r in saved):
                            from packages.core.ddl_tool import format_ddl_receipt

                            answer = format_ddl_receipt(saved)
                    req.sticker_context = {}
                finally:
                    if progress:
                        progress.cancel()
                        await asyncio.gather(progress, return_exceptions=True)
                    observe("turn", time.monotonic() - started)
            else:
                answer = await self._dispatch(req, **kwargs)
            if not self._personal_current(req):
                return None
            if not send:
                return answer if self._permitted(req) else None
            if not answer:
                return None
            draft = answer if isinstance(answer, PreparedTurn) else None
            if draft:
                answer = draft.answer
                draft.metrics["elapsed_ms"] = round((time.monotonic() - started) * 1000)
                draft.metrics["queue_ms"] = queue_ms
            delivery = await send_reply(self.chat.deliveries, scope, req, answer, send,
                                    lambda: self._permitted(req) and self.turns.valid(req) and self._personal_current(req),
                                    metrics=draft.metrics if draft else None,
                                    retry_text=bool(draft and not split_command(req.text)[0]),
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
                    import logging
                    logging.getLogger(__name__).warning("Skipped private file receipt (%s)", type(exc).__name__)
            return delivery
        finally:
            lock.release()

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
        # Route owner GPT text before the legacy admin, goal and document classifiers.
        if private_owner and self.personal and not split_command(text)[0] and self._direct_gpt(req):
            from packages.core.agent_mode import autonomous_revision
            revision = autonomous_revision(self.settings, self.db)
            if revision is not None:
                if len(text) > 6000:
                    return "消息过长，请控制在 6,000 字符以内。"
                if req.attachments and not self.db.get_state("features", "multimodal", self.settings.multimodal_enabled):
                    return "图片和语音聊天功能已关闭。"
                req._autonomous_revision = revision
                return await self._agent_answer(req, text=text, defer_commit=defer_commit)
        if private_owner and getattr(self.personal, "goals", None):
            from packages.core import goal_dialogue
            req.goal_checked = True
            proposal = await goal_dialogue.handle(self.personal, req)
            if proposal is not None:
                return proposal
        if owner and self.personal and not split_command(text)[0]:
            from apps.qqbot import bot_management
            req.management_checked = True
            managed = await bot_management.handle(self, req)
            if managed is not None:
                return managed
        if private_owner and self.agent_private and not split_command(text)[0] and parse_help(text) is None:
            if self.personal is None:
                return AGENT_UNAVAILABLE
            if getattr(self.personal, "answer_disabled", None) and (reason := self.personal.answer_disabled()):
                return reason
        if private_owner and (req.document_files or getattr(self.personal,"memory",None)):
            if getattr(self.personal, "memory", None) and not split_command(text)[0]:
                from packages.core import workflow_dialogue, patrol_dialogue
                if len(text) > 6000:
                    return "消息过长，请控制在 6,000 字符以内。"
                routed = workflow_dialogue.route(self.personal, req)
                if routed is workflow_dialogue.SCHEDULED:
                    try:
                        response = await patrol_dialogue.safe_handle(self.personal, req, "qq:" + str(req.message_id))
                    except ValueError as exc:
                        from packages.core.profile_memory import ProfileError
                        return str(exc)[:160] if isinstance(exc, ProfileError) or type(exc) is ValueError else "请核对时间和任务范围。"
                    return response or "未能确定定时任务范围，没有立即执行。"
                if routed is not None:
                    return routed
            if getattr(self.personal, "memory", None):
                from packages.core import file_context
                file_context.begin(self.personal, req)
            if getattr(self.personal, "memory", None):
                from packages.core.workflow_private import route as private_workflow
                if response:=private_workflow(self.personal, req):
                    return response
            from apps.qqbot.document_chat import answer as document_answer
            document_response=await document_answer(self,req)
            if document_response is not None:
                return document_response
        if not text and not req.attachments and req.reply_message_id is None and not req.forward_ids and not req.share_cards:
            if req.kind == "group" and req.addressed and self.group_history.configured and not req.has_nonchat_segments:
                return await self._chat_turn(req, text="", defer_commit=defer_commit)
            return "请发送文字、图片或语音。"
        if len(text) > 6000:
            return "消息过长，请控制在 6,000 字符以内。"
        scope = ConversationScope(req.bot_id, req.kind, req.target_id)
        ctx = Context(self, req, defer_commit=defer_commit)
        command, argument = split_command(text)
        command = {"帮助": "help", "状态": "status", "清空记忆": "reset"}.get(command, command)
        has_media = bool(req.attachments or req.reply_message_id is not None or req.forward_ids or req.share_cards)
        gpt_oneshot, _ = parse_gpt_oneshot(text, has_media=has_media)
        web_private = private_owner and self.web_private and not gpt_oneshot
        help_topic = parse_help(text)
        if help_topic is not None:
            return usage_guide(self, req, help_topic)
        sticker_command = command in {"表情", "sticker"}
        if req.attachments and not sticker_command and not self.db.get_state("features", "multimodal", self.settings.multimodal_enabled):
            return "图片和语音聊天功能已关闭。"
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
                return await plugin.handler(ctx, command, argument)
            except (ValueError, KeyError):
                return "参数不正确，请查看 #help。"
            except LLMUnavailable as exc:
                return str(exc)
        if private_owner and self.agent_private:
            return await self._agent_answer(req, text=text, defer_commit=defer_commit)
        return await self._chat_turn(req, text=text, defer_commit=defer_commit)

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
        forbidden = network_forbidden(text)
        literal_chat = text.startswith(("/", "#"))
        check_perm = (lambda: self._auto_reply_eligible(req)) if auto_reply else (lambda: self._permitted(req))
        if not auto_reply and getattr(req, "_autonomous_revision", None) is None:
            from packages.core.profile_dialogue import handle_profile_request
            profile_reply = await handle_profile_request(self,req)
            if profile_reply is not None:
                return profile_reply
            if req.kind == "group":
                from packages.core import shared_posts
                handled, result = await shared_posts.handle(
                    self, req, scope, text, "gpt" if gpt_turn else "deepseek",
                    defer_commit=defer_commit, forbidden=forbidden)
                if handled:
                    return result
            if req.share_cards and not gpt_turn and not literal_chat and not forbidden:
                urls = tuple(dict.fromkeys(card.url for card in req.share_cards if card.url))
                if len(urls) == 1:
                    try:
                        webpage = extract_link_request(urls[0] + "\n" + text, explicit=True)
                    except LinkIntentError as exc:
                        return str(exc)
                    return await read_webpage(Context(self, req, defer_commit=defer_commit), webpage)
            image_query = None if literal_chat else extract_image_query(text)
            if image_query is not None and not forbidden:
                if not self.db.get_state("features", "imagesearch", self.settings.imagesearch_enabled):
                    return "搜图功能已关闭。"
                return await self.image_search.reply(scope, image_query)
            if not gpt_turn and not literal_chat and not forbidden and not req.attachments:
                try:
                    webpage = extract_link_request(text)
                except LinkIntentError as exc:
                    return str(exc)
                if webpage is not None:
                    return await read_webpage(Context(self, req, defer_commit=defer_commit), webpage)
        prepared, attachment_context = None, ""
        intent_text = text
        if auto_reply:
            if not self.db.get_state("features", "chat", self.settings.chat_enabled):
                return None
            prepared, attachment_context, _ = await self._prepare_auto_reply_media(
                req, scope, prefetched=prefetched_media, include_shared=True
            )
            if (not text or any(ref.kind == "image" for ref in req.attachments)) and not (prepared and prepared.images):
                return None
        elif req.attachments or req.reply_message_id is not None or req.forward_ids:
            media_started = time.monotonic()
            try:
                if forced_backend:
                    prepared, attachment_context = await self.prepare_request_media(
                        req, scope, allow_api=True
                    )
                else:
                    prepared, attachment_context = await self.prepare_request_media(req, scope)
            except MediaUnavailable as exc:
                if req.reply_message_id or any(ref.kind == "image" for ref in req.attachments):
                    await vision_diagnostics.failed(
                        self.db, scope, getattr(exc, "reason", "unavailable"),
                        mode="quote" if req.reply_message_id else "current",
                        elapsed_ms=round(1000 * (time.monotonic() - media_started)),
                    )
                return str(exc)
            if prepared.transcript:
                intent_text = (text + "\n\n语音转写：" + prepared.transcript) if text else prepared.transcript
            if not text.strip() and attachment_context:
                records = json.loads(attachment_context).get("shared_message_context", [])
                if any(record.get("share_cards") is True for record in records):
                    text = intent_text = "看看引用或转发的分享卡片。"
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
            if forced_backend:
                kwargs["backend"] = forced_backend
            if auto_reply:
                kwargs["auto_reply"] = True
            if req.share_cards:
                kwargs["share_cards"] = req.share_cards
            measured = time.monotonic()
            outcome = "failed"
            try:
                answer = await self.chat.reply(scope, req.user_id, req.nickname, text,
                                               authorize_tools=lambda: check_perm() and self.turns.valid(req) and self._personal_current(req),
                                               **kwargs, **emotes)
                outcome = "success" if answer else "failed"
            except (TimeoutError, asyncio.CancelledError):
                outcome = "timeout"
                raise
            finally:
                if req.kind == "group":
                    chat_runtime.event(self.db, req.bot_id, req.target_id, "chat", outcome,
                                       ms=(time.monotonic()-measured)*1000)
            if not self.turns.valid(req) or not self._personal_current(req):
                return None
            if isinstance(answer, PreparedTurn):
                if req.turn:
                    answer.memory_hits = tuple(req.turn.hits)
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
        """Only current and quoted media. ChatService selects recent images after the judge."""
        if not (
            self.settings.vision_enabled
            and self.db.get_state("features", "multimodal", self.settings.multimodal_enabled)
        ):
            return None, "", ()

        max_images = max(1, self.settings.media_max_images)

        def _merge(base: PreparedMedia | None, extra: PreparedMedia | None) -> PreparedMedia | None:
            if extra is None or not extra.images:
                return base
            if base is None:
                return extra
            offset = len(base.images)
            return PreparedMedia(
                images=base.images + extra.images,
                transcript=base.transcript,
                notes=base.notes + extra.notes,
                text_quote_only=False,
                sticker_positions=base.sticker_positions + tuple(pos + offset for pos in extra.sticker_positions),
                image_ms=getattr(base, "image_ms", 0) + getattr(extra, "image_ms", 0),
            )

        if prefetched is not None:
            prepared, context, used_refs = prefetched
            seen_refs = list(used_refs)
        else:
            prepared, context = None, ""
            current_refs = tuple(ref for ref in req.attachments if ref.kind == "image")[:max_images]
            seen_refs = list(current_refs)
            if current_refs:
                try:
                    prepared = await self.chat.media.prepare(scope, current_refs)
                except MediaUnavailable:
                    prepared = None
                    seen_refs.clear()

        if include_shared and (req.reply_message_id is not None or req.forward_ids):
            try:
                resolved = await self.message_images.resolve(
                    scope,
                    req.user_id,
                    reply_message_id=req.reply_message_id,
                    forward_ids=req.forward_ids,
                )
            except (MediaUnavailable, TimeoutError):
                resolved = None
            if resolved is not None:
                if not self._quote_allowed(scope, resolved.context):
                    return None, "", ()
                resolved_images = tuple(ref for ref in resolved.refs if ref.kind == "image")
                existing_count = len(prepared.images) if prepared else 0
                room = max(0, max_images - existing_count)
                chosen = tuple(ref for ref in resolved_images if ref not in seen_refs)[:room]
                extra_prepared = None
                if chosen:
                    try:
                        extra_prepared = await self.chat.media.prepare(scope, chosen)
                    except MediaUnavailable:
                        extra_prepared = None
                if extra_prepared:
                    if not self._quote_allowed(scope, resolved.context):
                        return None, "", ()
                    seen_refs.extend(chosen)
                prepared = _merge(prepared, extra_prepared)
                if resolved.context:
                    try:
                        data = json.loads(resolved.context)
                    except (TypeError, ValueError):
                        data = {}
                    prepared_count = len(prepared.images) if prepared else 0
                    ref_to_num = {ref: idx + 1 for idx, ref in enumerate(seen_refs[:prepared_count])}
                    for record in data.get("shared_message_context", []):
                        nums = []
                        for old_n in record.get("image_numbers", []):
                            if 1 <= old_n <= len(resolved.refs):
                                ref = resolved.refs[old_n - 1]
                                mapped = ref_to_num.get(ref)
                                if mapped and mapped not in nums:
                                    nums.append(mapped)
                        record["image_numbers"] = nums
                    context = json.dumps(data, ensure_ascii=False)

        return prepared, context, tuple(seen_refs)

    def _has_image_receipt(self, req, scope):
        if not req.reply_message_id or req.forward_ids:
            return False
        if scope.kind == "private":
            return (req.user_id == self.settings.owner_qq and getattr(req, "_autonomous_revision", None) is not None
                    and self.personal.dialogue.has_image_reply(req))
        from contextlib import closing
        from packages.core.group_focus import receipt_parent
        with closing(self.db.connect()) as c:
            row = c.execute("SELECT messages FROM conversations WHERE scope=?", (scope.key,)).fetchone()
        source = row and receipt_parent(json.loads(row[0]), str(req.reply_message_id))
        # The linked picture will still be checked against the group's current
        # reset markers and sender restrictions in GroupImageTool.select().
        return bool(self.group_history.configured and source and source.get("image_ids"))

    def _quote_allowed(self, scope, context):
        """A reply may predate the last reset, even when QQ still has the file."""
        if scope.kind != "group" or not context:
            return True
        from packages.core.group_focus import shared_records
        for row in shared_records(context):
            if row.get("source") != "quote" or not row.get("image_numbers"):
                continue
            uid = row.get("speaker_id")
            if type(uid) is not int or uid <= 0 or self.blacklist.blocked(scope.target_id, uid):
                return False
            boundary = max(
                self.db.get_state("group_context_reset", scope.key, {}).get("at", 0),
                self.db.get_state("group_member_reset", f"{scope.key}:{uid}", {}).get("at", 0),
            )
            if boundary and (row.get("quoted_at") or 0) <= boundary:
                return False
        return True

    async def prepare_request_media(self, req, scope, *, allow_api=False):
        enabled = self.db.get_state("features", "multimodal", self.settings.multimodal_enabled)
        text_quote = req.reply_message_id is not None and not (
            req.attachments or req.forward_ids or req.has_nonchat_segments)
        web_private = req.kind == "private" and self.web_private and not allow_api
        map_reply = req.kind == "group" and match_map_question(req.text, (req.quoted_text,))
        if (not req.attachments and not (enabled and self.settings.vision_enabled)
                and (req.has_quoted_share_card or req.forward_ids)):
            resolved = await self.message_images.resolve(
                scope, req.user_id, reply_message_id=req.reply_message_id, forward_ids=req.forward_ids,
            )
            data = json.loads(resolved.context) if resolved.context else {}
            records = data.get("shared_message_context", [])
            if resolved.notes and not resolved.refs:
                raise MediaUnavailable("\n".join(resolved.notes))
            if any(record.get("share_cards") is True for record in records):
                for record in records:
                    record["image_numbers"] = []
                return PreparedMedia(text_quote_only=True, notes=resolved.notes), json.dumps(data, ensure_ascii=False)
        if text_quote and (map_reply or not re.search(r"图|照片|截图|那张|这张", req.text)):
            if web_private and req.quoted_text:
                # Browser chat only receives the current user text, as before.
                return PreparedMedia(text_quote_only=sticker_quote_ok(req.quoted_text)), ""
            if not (enabled and self.settings.vision_enabled):
                return PreparedMedia(text_quote_only=sticker_quote_ok(req.quoted_text)), ""
        if not enabled:
            raise MediaUnavailable("图片和语音聊天功能已关闭。", reason="disabled")
        if web_private and not text_quote:
            raise MediaUnavailable("图片和语音目前通过模型 API 处理，请先发送 #web off 切换聊天通道。")
        refs, context, notes = req.attachments, "", ()
        text_quote_only = False
        if req.reply_message_id is not None or req.forward_ids:
            if not self.settings.vision_enabled:
                raise MediaUnavailable("图片理解功能已关闭。", reason="disabled")
            resolved = await self.message_images.resolve(scope, req.user_id,
                reply_message_id=req.reply_message_id, forward_ids=req.forward_ids)
            if resolved.notes and not resolved.refs and not req.attachments:
                if not getattr(resolved, "quote_rejected", False) and self._has_image_receipt(req, scope):
                    # A confirmed local answer can refer to a photo even when
                    # the transport can no longer expand the quoted message.
                    return PreparedMedia(), ""
                raise MediaUnavailable("\n".join(resolved.notes))
            quote = getattr(resolved, "plain_quote", "")
            plain = text_quote and bool(quote) and not (resolved.refs or resolved.notes)
            text_quote_only = plain and sticker_quote_ok(quote)
            if web_private:
                if plain:
                    return PreparedMedia(text_quote_only=text_quote_only), ""
                raise MediaUnavailable("图片和语音目前通过模型 API 处理，请先发送 #web off 切换聊天通道。")
            context, notes = resolved.context, resolved.notes
            if not self._quote_allowed(scope, context):
                raise MediaUnavailable("引用图片已不可用，请重新发图。", reason="blocked")
            extra = tuple(ref for ref in resolved.refs if ref not in refs)
            room = max(0, self.settings.media_max_images - sum(ref.kind == "image" for ref in refs))
            refs += extra[:room]
            if context:
                combined_images = [ref for ref in refs if ref.kind == "image"]
                numbers = {i + 1: combined_images.index(ref) + 1 for i, ref in enumerate(resolved.refs)
                           if ref in combined_images}
                data = json.loads(context)
                for record in data.get("shared_message_context", []):
                    record["image_numbers"] = [numbers[n] for n in record.get("image_numbers", []) if n in numbers]
                context = json.dumps(data, ensure_ascii=False)
            if len(extra) > room:
                notes += ("本轮图片较多，先读取其中四张；其余图片可分次引用询问。",)
        prepared = await self.chat.media.prepare(scope, refs) if refs else PreparedMedia()
        if not self._quote_allowed(scope, context):
            raise MediaUnavailable("引用图片已不可用，请重新发图。", reason="blocked")
        return replace(prepared, notes=prepared.notes + notes, text_quote_only=text_quote_only), context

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
