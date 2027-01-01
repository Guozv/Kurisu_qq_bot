"""Typed chat actions with independent owner, member and public lookup permissions."""

import asyncio
from contextlib import closing
import logging
import re

from jsonschema import Draft202012Validator

from packages.core import bot_management as ledger, bot_management_planner as planner
from packages.core.agent_action_admin import _typed
from packages.core.agent_action_review import veto
from packages.core.agent_registry import parse
from packages.core.bot_management_actions import safe_direct
from packages.core.profile_memory import ProfileError
from packages.core.profile_dialogue import profile_group
from packages.core.private_hybrid import clean
from packages.core.image_search import _public_query
from packages.core.websearch import _secret
from packages.core.quiz_rules import QuizError
from packages.core.search_evidence import network_forbidden
from packages.core.url_auto_summary import normalize_domain
from . import bot_management
from packages.core import agent_quiz as quiz_tool

log = logging.getLogger(__name__)

_ACTIONS = {
    "configuration": "查询本群设置",
    "profile": "私发本条明确指定的成员资料给主人",
    "ui.group.autoreply": "changes{enabled,level(low/normal/high),cooldown,check_interval}",
    "ui.group.stickers": "enabled,level(restrained/default/active)",
    "ui.group.url_auto_summary": "changes{enabled,include_share_cards,cooldown}，域名黑名单用domain和enabled",
    "ui.group.profiles": "enabled",
    "ui.group.learning": "enabled",
    "ui.group.backend": "backend(gpt/deepseek/default)",
    "ui.group.hybrid": "changes{mode,judge,url,sticker}",
    "bot.tier": "changes{mode,fixed}",
    "ui.group.subscription": "service(steam/tibo),enabled",
    "ui.cs.subscribe": "kind(top20/team/event),source(原文网址，top20用空串),enabled",
    "ui.cs.defaults": "enabled",
    "ui.group.backfill": "补发Tibo",
    "ui.group.reset": "重置本群",
    "ui.group.clear_profiles": "删除本群全部画像",
    "ui.member.setting": "setting(blacklist/profile_learning/reset_admin),enabled",
    "ui.sticker.delete": "sticker",
    "ui.sticker.send": "sticker",
    "ui.task.create": "provider(bili/pixiv),source,novel",
    "ui.task.cancel": "provider,task",
    "ui.task.resend": "provider,task",
}


def _tool(name, description, properties, required):
    return dict(
        type="function",
        function=dict(
            name=name,
            description=description,
            strict=False,
            parameters=dict(
                type="object", properties=properties, required=required, additionalProperties=False
            ),
        ),
    )


ADMIN = _tool(
    "manage_group",
    "仅限主人本条明确要求的本群管理，单独调用。闲聊、讨论、转述、引用、假设均不调用。"
    "群和成员由服务器核对，不填编号。只按真实回执报告结果。params 的字段如下。"
    + "；".join(f"{k} {v}" for k, v in _ACTIONS.items()),
    {
        "request": quiz_tool.REQUEST,
        "action": dict(type="string", enum=list(_ACTIONS)),
        "params": dict(type="object", additionalProperties=True),
    },
    ["request", "action"],
)
DRAFT = _tool("draft_quiz", quiz_tool.DESCRIPTION + "仅限本群。", quiz_tool.PROPERTIES, quiz_tool.REQUIRED)
PUBLIC_IMAGE = _tool(
    "search_public_image",
    "用户明确要一张网上的公开图片时单独调用，直接回复图片和来源。query 必须是本条原文中的公开关键词。"
    "群里或私聊发过的图用 view_images，禁止把上下文、私人资料或图片内容拿去搜。",
    {"query": {"type": "string", "minLength": 1, "maxLength": 128}},
    ["query"],
)
PROFILE = _tool(
    "member_profile",
    "明确要求查看或更正群友画像时单独调用。服务器将根据本人本条原话独立复核并回复。普通成员仅能查看自己。",
    {},
    [],
)
FEEDBACK = _tool(
    "review_reply_feedback",
    "用户在明确纠正机器人已送达的回复、引用记忆或回复习惯时单独调用。由服务器对照本条原话和真实回执复核。"
    "只是提问、闲聊或补充新信息时直接回答。",
    {},
    [],
)
TOOLS = {spec["function"]["name"]: spec for spec in (ADMIN, DRAFT, PUBLIC_IMAGE, PROFILE, FEEDBACK)}


def _plan(app, req, args):
    raw = req.text.strip()
    action, params = args["action"], dict(args.get("params", {}))
    if len(raw) > 450 or veto(raw) or "group" in params or "user" in params:
        raise ProfileError("管理范围或授权不明确，未执行。")
    planner.resolve_admin_target(app, req, raw)
    gid = req.target_id
    if action in ("configuration", "profile"):
        if params or req.mentioned_user_ids and action != "profile":
            raise ProfileError("请核对本群查询目标。")
        if action == "profile":
            uid = planner.member(app, req, gid, raw)
            return planner.Plan(answer=planner._profile(app, gid, uid), private=True, remember=gid)
        return planner.Plan(answer=planner.get_bot_configuration(app, gid), remember=gid)
    if planner.DECLINE.search(raw) or planner.DELAY.search(raw) or network_forbidden(raw):
        raise ProfileError("不能核实即时管理授权，未执行。")
    if action == "ui.member.setting":
        params["user"] = str(planner.member(app, req, gid, raw))
    if action == "ui.group.hybrid" and (
        not isinstance(params.get("changes"), dict)
        or params["changes"].keys() - {"mode", "judge", "sticker", "url"}
    ):
        raise ProfileError("涉及额外数据范围，请在管理页确认。")
    if action == "ui.group.url_auto_summary":
        if "domain" in params:
            if set(params) != {"domain", "enabled"} or type(params["enabled"]) is not bool:
                raise ProfileError("请核对域名开关。")
            value = params["domain"]
            if not isinstance(value, str) or value not in raw:
                raise ProfileError("请在本条指定域名。")
            domain = normalize_domain(value)
            domains = set(app.url_auto_summary.config(gid)["blocked_domains"])
            (domains.add if params["enabled"] else domains.discard)(domain)
            params = dict(changes=dict(blocked_domains=sorted(domains)))
        elif "blocked_domains" in params.get("changes", {}):
            raise ProfileError("请指定单个域名。")
    for key in ("sticker", "task", "source"):
        if value := params.get(key):
            if (
                not isinstance(value, str)
                or value not in raw
                or (value.isdecimal() and not re.search(r"(?<!\d)" + value + r"(?!\d)", raw))
            ):
                raise ProfileError("任务、表情编号或来源与本条原文不匹配。")
    for key, value in params.items():
        if key in {"changes", "user"}:
            continue
        if isinstance(value, str) and (not value.isprintable() or "[cq:" in value.casefold()):
            raise ProfileError("操作参数不支持消息标记。")
    step = _typed(action, dict(group=str(gid), **params))
    preview = bot_management.describe(app, step)
    if not preview.isprintable() or "[cq:" in preview.casefold():
        raise ProfileError("无法完整显示操作，请到管理页核对。")
    # The model selects the operation. Direct writes additionally need the
    # existing independent whole-instruction check and exact parameter match.
    immediate = False
    if safe_direct(step) and planner._affirmative(raw):
        verified = (
            planner.model_action(gid, raw)
            if action == "bot.tier"
            else planner._target_action(app, gid, raw, planner._toggle(raw), req)
        )
        immediate = ledger.digest(verified) == ledger.digest(step)
    return planner.Plan([step], remember=gid, confirm=not immediate)


class Session:
    names = frozenset(TOOLS)

    def __init__(self, app, req, scope, *, spoken=""):
        self.app, self.req, self.scope = app, req, scope
        self.key = ledger.turn_key(req)
        self.text = req.text.strip()
        self.network_blocked = network_forbidden(self.text) or network_forbidden(spoken)
        self.context = (tuple(req.mentioned_user_ids), req.reply_message_id)
        self.backend = app.chat.backends.resolve(scope)

    def _current(self):
        app, req = self.app, self.req
        return (
            req.kind == self.scope.kind
            and req.target_id == self.scope.target_id
            and self.key == ledger.turn_key(req)
            and self.text == req.text.strip()
            and self.context == (tuple(req.mentioned_user_ids), req.reply_message_id)
            and app._personal_current(req)
            and req.addressed
            and app._permitted(req)
            and app.turns.valid(req)
            and self.backend == app.chat.backends.resolve(self.scope)
            and (
                self.backend != "gpt"
                or app.db.get_state("features", "gpt", app.settings.chatgpt_chat_enabled)
            )
            and app.db.get_state("features", "chat", app.settings.chat_enabled)
        )

    def tools(self):
        app, req = self.app, self.req
        if not self.text:
            return []
        specs = [FEEDBACK] if req.kind == "group" and req.feedback_targets else []
        if (
            _secret(app.settings.brave_image_api_key).strip()
            and app.db.get_state("features", "imagesearch", app.settings.imagesearch_enabled)
            and not self.network_blocked
            and clean("资料 " + self.text, app.settings, limit=1, for_model=True)
        ):
            specs.append(PUBLIC_IMAGE)
        if not req.forward_ids and len(self.text) <= 2000 and getattr(app.llm, "configured", False):
            memory = app.chat.profiles.memory
            with closing(memory.db.connect()) as conn:
                if (gid := profile_group(app, req)) and memory.enabled(conn, gid):
                    specs.append(PROFILE)
        if req.kind == "group" and req.explicit_at and quiz_tool.plain(app, req):
            specs.append(ADMIN)
            if not req.mentioned_user_ids and app.db.get_state("features", "quiz", True):
                specs.append(DRAFT)
        return specs if specs and self._current() else []

    def _receipt_only(self):
        # Only the server receipt remains. Changing the very record being
        # corrected must not invalidate the receipt. Keep the group epoch.
        if self.req.turn:
            self.req.turn.hits.clear()
            self.req.turn.trace = None

    async def _reply(self, spec, args):
        if spec not in self.tools():
            return "权限或开关已变化，未执行。"
        if spec is PUBLIC_IMAGE:
            query = args["query"].strip()
            if not query or query not in self.text or not _public_query(query):
                return "请在本条消息提供可公开的图片关键词。"
            result = await self.app.image_search.reply(self.scope, query)
        elif spec is FEEDBACK:
            from packages.core import memory_feedback

            result = self.req.feedback = await memory_feedback.receive(
                self.app.chat, self.req, expected=self.req.feedback_targets, authorize=self._current
            )
            if not result:
                return "未能核实这次反馈，没有修改。请引用要纠正的那条回复并说明具体内容。"
        else:
            from packages.core.profile_dialogue import handle_profile_request

            result = await handle_profile_request(self.app, self.req, authorize=self._current)
        if self.req.feedback or getattr(self.req, "_profile_written", False):
            self._receipt_only()
        if spec not in self.tools():
            return "权限或开关已变化，未返回结果。"
        return result or "未能核对这次画像请求，请明确要查看或更正的内容。"

    async def run(self, call):
        app, req = self.app, self.req
        if not call:
            return "此工具须独立调用，本批未执行。"
        try:
            spec = TOOLS[call["name"]]
            args = parse(call.get("arguments"))
            if (
                not Draft202012Validator(spec["function"]["parameters"]).is_valid(args)
                or (spec in (ADMIN, DRAFT) and args["request"] != self.text)
            ):
                return "工具参数和本条原文无法核对，未执行。"
            owned = req.kind == "group" and req.user_id == app.settings.owner_qq and req.message_id is not None
            if spec is PUBLIC_IMAGE or not owned:
                if spec in (PUBLIC_IMAGE, PROFILE, FEEDBACK):
                    return await self._reply(spec, args)
                return "本次没有管理权限，未执行。"
            if not getattr(app, "bot_admin_lock", None):
                app.bot_admin_lock = asyncio.Lock()
                ledger.install(app)
            async with app.bot_admin_lock:
                if spec not in self.tools():
                    return "授权已变化，未执行。"
                if ledger.seen(app, req) or app.quiz.saved_draft(req.target_id, req.user_id, req.message_id):
                    return "这条请求已经受理，未重复执行。"
                if spec is ADMIN:
                    req._admin_committed = False
                    result = await bot_management.apply_plan(app, req, _plan(app, req, args))
                    if req._admin_committed:
                        self._receipt_only()
                    return result
                ledger.reserve_tool(app, req)
                if spec is DRAFT:
                    return quiz_tool.save(app, req, args)
            # Independent model verification must not hold the global admin lock.
            return await self._reply(spec, args)
        except (ProfileError, QuizError) as exc:
            return str(exc)[:160]
        except Exception as exc:
            log.warning("Chat action failed (%s)", type(exc).__name__)
            return "未能核对工具结果，未自动重试。"
