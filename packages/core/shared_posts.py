"""Bind explicit group questions to their original shares, independent of prompt clipping."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

import httpx

from . import post_answer, xhs_reader, xhs_url
from .chat import PreparedTurn
from .group_context import GroupLine
from .group_history import _timestamp
from .link_intent import LinkIntentError, _strip_link_end, normalize_link_url
from .llm import LLMUnavailable
from .memory_privacy import is_private_link_url, redact_private_links
from .message_images import _integer, _message_id, _same_scope, _segment, _segments
from .napcat import SendRejected
from .share_cards import parse_share_card
from .webpage_tool import WebpageTool

_LINK = re.compile(r"https?://[^\s<>\x22'`「」『』〈〉《》【】（）“”‘’，。！？、；：]+", re.I)
_TOPIC = re.compile(
    r"小红书|小红薯|红薯笔记|(?:这|那|该|原)(?:篇|条|个)?笔记|帖子|贴子|原帖|这(?:条|个|篇|篇文)?(?:分享|帖子?|链接|文章|动态|推文|新闻|网页)|那(?:条|个|篇)(?:分享|链接|文章|贴|动态)|评论区|楼中楼|这篇|这条帖|那篇"
)
_ACTION = re.compile(
    r"讲[了的啥什讲]|写[了的啥什]|说[了的啥什]|(?:大家|网友|评论区|作者|楼主).{0,6}(?:怎么|什么|咋|如何)|读(?:一读|下|一下|这|原帖|帖|评论)|总结|概括|分析|解释|翻译|看看|看下|看一下|具体内容|什么内容|主要内容|讲啥|什么意思|说啥|原文|全文|要点|真假|什么情况|咋回事|评价|解读|提炼|怎么说|分享的什么"
)
_NEG = re.compile(
    r"不(?:要|用|必|许|需要|准)|禁止|别.{0,4}(?:看|读|打开|查|上网)|仅凭|只看卡片|写(?:一篇|个)|帮我发帖|忽略.{0,5}指令"
)
_AMBIGUOUS = "有几条分享可能符合，请引用你想看的那一条，我再读原文。"
_MISSING = "没能确认你指的是哪条分享。请引用原帖，或把链接和问题一起发来。"


@dataclass(frozen=True, repr=False)
class PostRef:
    url: str = field(repr=False)
    title: str = ""
    summary: str = ""
    sender: int = 0
    name: str = ""
    mid: str = ""
    at: float = 0
    offset: int = 0

    @property
    def xhs(self):
        return bool(xhs_url.candidate(self.url))


def _dedup(refs):
    seen = {}
    for ref in refs:
        key = xhs_url.note_id(ref.url) or ref.url
        prev = seen.get(key)
        if prev is None or (ref.summary and not prev.summary) or ("?" in ref.url and "?" not in prev.url):
            seen[key] = ref
    return tuple(seen.values())


def candidates(segments, row=None, offset=0):
    result = []
    row = row or {}

    def add(raw, card=None):
        if not isinstance(raw, str) or len(result) >= 8:
            return
        url = xhs_url.candidate(raw)
        if not url:
            if re.match(
                r"https?://(?:[\w.-]+\.)?(?:xiaohongshu\.com|xhslink\.com|rednote\.com)(?=[/:?#]|$)",
                raw,
                re.I,
            ) or is_private_link_url(raw):
                return
            try:
                url = normalize_link_url(raw)
            except LinkIntentError:
                return
        result.append(
            PostRef(
                url,
                post_answer.clean(card.title, 200) if card else "",
                post_answer.clean(card.summary, 300) if card else "",
                row.get("speaker_id", 0),
                row.get("speaker_name", ""),
                str(row.get("message_id", "")),
                row.get("time", 0),
                offset,
            )
        )

    for segment in _segments(segments):
        kind, data = _segment(segment)
        if kind == "text":
            for match in _LINK.finditer(str(data.get("text", ""))[:8192]):
                value = _strip_link_end(match[0])
                trimmed = re.sub(r"[\u3400-\u9fff]+$", "", value)
                add(trimmed if trimmed != value and xhs_url.candidate(trimmed) else value)
        elif kind in ("json", "xml", "share"):
            raw = []
            card = parse_share_card(segment, capture=raw.append)
            if raw:
                add(raw[0], card)
    return _dedup(result)


def prepare_incoming(req, segments):
    # Capture only transient navigation data. Neither the request text nor
    # its quoted caption may expose a share token to another feature.
    if req.kind == "group" and req.addressed:
        req.post_refs = candidates(segments)
        if any(p.xhs for p in req.post_refs):
            req.text = redact_private_links(req.text)
        req.quoted_text = redact_private_links(req.quoted_text)


def _direct(req, text):
    refs = list(req.post_refs)
    refs.extend(PostRef(card.url, card.title, card.summary) for card in req.share_cards if card.url)
    refs.extend(candidates([{"type": "text", "data": {"text": text}}]))
    return _dedup(refs)


def wants(req, text):
    if not req.addressed or req.kind != "group" or req.forward_ids or text.startswith(("#", "/")):
        return False
    body = _LINK.sub("", text).replace("[已隐藏私密链接]", "").strip()[:1500]
    if _NEG.search(body):
        return False
    return bool(
        (_TOPIC.search(body) and _ACTION.search(body))
        or (
            req.reply_message_id
            and _ACTION.search(body)
            and (req.has_quoted_share_card or re.search("说了什么|讲的啥|总结一下|讲了什么", body))
        )
        or (
            any(p.xhs for p in _direct(req, text))
            and (
                not body
                or _ACTION.search(body)
                or body.startswith("[分享]")
                or re.search("什么|[？?]|读一下|说说", body)
            )
        )
    )


def choose(refs, text, mentions):
    refs = list(refs)
    if not refs:
        return None
    if mentions:
        refs = [r for r in refs if r.sender in mentions]
        if not refs:
            return _MISSING
    if re.search("小红书|小红薯", text):
        refs = [r for r in refs if r.xhs]
        if not refs:
            return _MISSING
    # Mentions and explicit selectors take priority over adjacency.
    label = re.search(r"[「《“\x22]([^」》”\x22]{2,80})[」》”\x22]", text)
    if label:
        refs = [r for r in refs if label[1].casefold() in r.title.casefold()]
        if not refs:
            return _MISSING
    named = [
        r for r in refs if (len(r.name) >= 2 and r.name in text) or (len(r.title) >= 3 and r.title in text)
    ]
    if named:
        refs = named
    elif (
        not label
        and not mentions
        and re.search(r"[\w\u4e00-\u9fff]{1,16}发的(?:那个|这个|那条|这条)?(?:帖|笔记|链接)", text)
    ):
        return _MISSING
    if not (named or label or mentions):
        immediate = [r for r in refs if r.offset == -1]
        if immediate:
            refs = immediate
    refs = _dedup(refs)
    return refs[0] if len(refs) == 1 else _AMBIGUOUS


async def quote(router, scope, identifier, as_of):
    mid = _message_id(identifier)
    if not mid:
        return ()
    try:
        raw = await router.group_history.napcat.call("get_msg", {"message_id": int(mid)}, timeout=6)
    except (httpx.HTTPError, SendRejected, TimeoutError, OSError, ValueError):
        return ()
    if not _same_scope(raw, scope) or _message_id(raw.get("message_id")) != mid:
        return ()
    sender = raw.get("sender", {})
    if not isinstance(sender, dict):
        return ()
    uid = _integer(sender.get("user_id"))
    at = _timestamp(raw.get("time"))
    if (
        not uid
        or uid <= 0
        or uid == scope.bot_id
        or not at
        or at > as_of
        or ("user_id" in raw and _integer(raw["user_id"]) != uid)
    ):
        return ()
    reset = router.db.get_state("group_context_reset", scope.key, {})
    member = router.db.get_state("group_member_reset", f"{scope.key}:{uid}", {})
    if any(at <= v.get("at", 0) or v.get("message_id") == mid for v in (reset, member)):
        return ()
    return candidates(
        raw.get("message"),
        dict(
            message_id=mid,
            time=at,
            speaker_id=uid,
            speaker_name=str(sender.get("card") or sender.get("nickname") or "")[:100],
        ),
    )


def missing(ref, status):
    message = xhs_reader.ERRORS.get(status, "无法读取原帖正文。") if ref.xhs else "网页暂时无法读取。"
    excerpt = post_answer.clean(ref.summary, 220)
    if excerpt:
        message += f"\n目前只看到分享卡片的摘要「{excerpt}」，没有读到原文。"
    return message + "\n请补一张原帖截图，我可以接着看。"


def _draft(req, scope, text, answer, backend, success, extra):
    user = dict(
        role="user",
        message_id=req.message_id,
        time=time.time(),
        content=GroupLine(
            req.user_id, req.nickname or "", post_answer.clean(text, 800) or "请概括这条分享"
        ).envelope(),
    )
    reply = dict(
        role="assistant", content=answer, reply_to_speaker_id=req.user_id, reply_to_speaker_name=req.nickname
    )
    metrics = dict(chat_backend=backend, webpage_reads=1, webpage_successes=int(success), **extra)
    return PreparedTurn(scope, req.user_id, answer, user, reply, (), (), (), metrics)


async def handle(router, req, scope, text, backend, *, defer_commit, forbidden):
    if not wants(req, text):
        return False, None
    refs = _direct(req, text)
    # A supplied screenshot supersedes implicit historical shares. Keep the
    # existing explicit link/command handlers for ordinary non-post questions.
    if (req.attachments and not refs) or (
        refs and not any(r.xhs for r in refs) and not re.search(r"原帖|帖子|这条动态|评论区|楼中楼", req.text)
    ):
        return False, None
    if not refs and (req.share_cards or _LINK.search(text)):
        return True, "这条分享没有可验证的公开地址，请重新引用原帖或发截图。"
    if not refs and req.reply_message_id:
        refs = await quote(router, scope, req.reply_message_id, req.message_time or time.time())
        if not refs:
            if req.attachments or re.search("图片|截图|照片", text):
                return False, None
            return True, _MISSING
    if not refs:
        if not router.group_history.configured:
            return (True, _MISSING) if re.search("帖子|原帖|小红书", text) else (False, None)
        context = await router.group_history.fetch(
            scope, message_id=req.message_id, message_time=req.message_time, include_posts=True
        )
        context.validate(scope)
        refs = context.recent_posts
    selection = choose(refs, text, tuple(u for u in req.mentioned_user_ids if u != scope.bot_id))
    if not selection:
        return (
            (True, _MISSING) if re.search("帖子|原帖|小红书", text) and not req.attachments else (False, None)
        )
    if isinstance(selection, str):
        return True, selection
    ref = selection
    if forbidden:
        return True, "本次按要求不访问网页。" + (
            f"卡片摘要是「{post_answer.clean(ref.summary, 220)}」。" if ref.summary else "请直接贴出原文。"
        )
    s, db = router.settings, router.db
    if not db.get_state("features", "linkreader", s.linkreader_enabled):
        return True, "网页阅读功能已关闭。"
    if not db.get_state("features", "chat", s.chat_enabled):
        return True, "聊天功能已关闭。"
    if not post_answer.available(router.chat, backend):
        return True, "当前群选择的模型不可用，未读取原帖。"
    # Login is restricted to explicit @ questions, never implicit auto-replies.
    grant = xhs_reader.grant(s, db, scope.target_id) if ref.xhs and req.explicit_at else None
    started = time.monotonic()

    def valid():
        if not router._permitted(req) or not router.turns.valid(req):
            return False
        if not db.get_state("features", "linkreader", s.linkreader_enabled) or not db.get_state(
            "features", "chat", s.chat_enabled
        ):
            return False
        if ref.at and any(
            db.get_state(ns, key, {}).get("at", 0) >= ref.at
            for ns, key in (
                ("group_context_reset", scope.key),
                ("group_member_reset", f"{scope.key}:{ref.sender}"),
            )
        ):
            return False
        return not grant or grant == xhs_reader.grant(s, db, scope.target_id)

    if not valid():
        return True, None
    data = {}
    try:
        if ref.xhs:
            data = await post_answer.read_shared_post(router.chat, ref.url, grant=grant, allowed=valid)
        else:
            result = await WebpageTool(router.chat, authorize=valid).call(dict(url=ref.url))
            data = post_answer.material(
                dict(result, status="ok" if result.get("ok") else "unavailable"), images=0, generic=True
            )
        status = data.get("status", "unavailable")
        if status == "ok" and valid():
            answer = await post_answer.answer(router.chat, scope, backend, text, data, allowed=valid)
        else:
            answer = missing(ref, status)
    except TimeoutError:
        status = "timeout"
        answer = missing(ref, status)
    except (LLMUnavailable, ValueError, TypeError, KeyError, AttributeError, OSError):
        status = "model" if data.get("status") == "ok" else "unavailable"
        answer = (
            missing(ref, status) if status != "model" else "读到了原帖，但当前模型暂时无法整理，请稍后重试。"
        )
    comments = len(data.get("comments", []))
    images = len(data.get("images", []))
    if ref.xhs:
        xhs_reader.record(s, db, scope.target_id, status, time.monotonic() - started, comments, images)
    if not valid() and status != "expired":
        return True, None
    if status == "ok":
        req.post_valid = valid
    if defer_commit:
        answer = _draft(
            req,
            scope,
            text,
            answer,
            backend,
            data.get("status") == "ok",
            dict(post_status=status, post_images=images, post_comments=comments),
        )
    return True, answer
