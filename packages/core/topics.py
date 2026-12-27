"""Scope-bound, short-lived conversation threads and a last-minute reply check."""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from packages.core.hybrid import _CONTACT, _CREDENTIAL
from packages.core.memory_privacy import redact_privacy
from packages.core.semantic_memory import terms

TTL = 15 * 60
MAX_TOPICS = 8
WINDOW = 40
_FOLLOW = re.compile(
    r"^(?:那[么个]?|这个|他[们]?|她[们]?|它[们]?|所以|然后|后来|接着|还有|继续|再说|刚才|"
    r"为什么|为啥|咋办|怎么办|怎么说|多少钱|几点|哪[个家里]|啥意思|什么意思|结果呢)|^.{1,8}呢[？?！!。 ]*$"
)
_RESOLVED = re.compile(
    r"(?:不用(?:再)?[答回查看找管]|不必回|不用了|算了|撤回|搞定|解决了|弄好了|找到了|"
    r"知道了|明白了|已(?:经)?(?:有人)?回[答复]|别回|问题解决|没事了|搞明白了|有答案了)"
)
_SWITCH = re.compile(r"换(?:个|一个)?(?:话题|问题|主题)|说点别的|不(?:说|聊)这个|聊点别的|扯远了")
_DETAIL = re.compile(r"补充|更正|纠正|说错|打错|忘了说|还有一点|我的意思|我是说|应该是|改成|其实是|具体是|不是.{0,16}是")
_QUESTION = re.compile(r"[?？]|吗[。！! ]*$|怎么|为什么|多少|几点|什么|哪[个里儿天]|能不能|是不是")
_CONFIRMED = re.compile(r"确认(?:了|为|是|在|过|[，,：:])|决定|最终|结论|就定|定在|达成一致|已通过|改为")
_DISPUTED = re.compile(r"待核对|不确定|还没定|未确认|尚未|有分歧|说错|没确认|没解决|不对")
_UNANSWERED = re.compile(
    r"同问|蹲(?:一个|答案|回复)?$|求(?:解|答案|助)|等(?:答案|回复)|想知道|也想问|不(?:知道|懂|清楚|晓得|确定|明白)|"
    r"没(?:有)?(?:答案|解决|搞定|找到|弄好|看懂|听说)|忘了|问我也|别问我|我也是|不了解|不太懂|不太清楚"
)
_ANSWER = re.compile(
    r"答案[是为]|结论[是为]|结果是|应当|可以用|试试|你要|你得|你可以|只需|方法是|在.{1,16}[里处]|是.{1,24}$|"
    r"有售|开售|购买|下单|扫码|点开|打开|输入|搜索|https?://|[一二三四五六七八九十0-9]+[点时元块日号]|"
    r"^\d+(?:[.:：]\d+)?[。！! ]*$"
)
_FILLER = re.compile(r"^(?:哈哈+|嗯+|啊+|哦+|[6]+|\+1|好[的吧]?|对|收到|谢谢|\[图片\])[！。!?？ ]*$")


def _mid(row):
    return str(row.get("message_id") or "")


def _text(row):
    return str(row.get("text") or "").strip()[:500]


def _keywords(text):
    return terms(re.sub(r"图片|语音|是不是|为啥|为什么|[昨今明后]天|周[一二三四五六日末]|最近|哪里|还有|现在|到底|可以|多少|然后|继续", " ", text))


@dataclass(repr=False)
class _Thread:
    key: str
    rows: list = field(default_factory=list)
    words: set = field(default_factory=set)

    def add(self, row, words):
        self.rows.append(row)
        self.words.update(words)

    @property
    def anchor(self):
        return max((_text(r) for r in self.rows[-5:]), key=lambda s: len(_keywords(s)), default="")


@dataclass(frozen=True, repr=False)
class Focus:
    recent: list
    related: list
    topic: str
    sender: int
    message_id: str
    query: str
    summary: str = ""


def _summarize(scope, window, related, sender, now):
    """Extract stated decisions and open questions, never promote a bot draft to a decision."""
    if not related:
        return "", ""
    known = (scope.bot_id, scope.target_id, sender, *(r.get("speaker_id") for r in window))
    names = {r["speaker_name"].strip() for r in window if isinstance(r.get("speaker_name"), str)}
    names = sorted(names - {""}, key=len, reverse=True)
    open_questions = {}
    sources, excerpts = [], []
    conclusion = ""
    status = "讨论中"
    for i, row in enumerate(related):
        stamp = row.get("time") or now
        raw = _CONTACT.sub(" ", _text(row))
        if not now - TTL < stamp <= now or _CREDENTIAL.search(raw):
            continue
        text = redact_privacy(raw, known_ids=known, limit=240)
        for name in names:
            text = text.replace(name, "某成员")
        if not text:
            continue
        speaker = row.get("speaker_id")
        bot = speaker == scope.bot_id or row.get("role") == "assistant"
        label = "机器人" if bot else ("成员1" if speaker == sender else "其他群成员")
        sources.append((stamp, label))
        excerpts.append(text[:96])
        if _QUESTION.search(text):
            open_questions[_mid(row) or i] = text[:72]
        elif _DISPUTED.search(text):
            conclusion, status = "", "待核对"
        elif not bot and (_CONFIRMED.search(text) or _RESOLVED.search(text)):
            conclusion = label + "表达的结论是" + text[:96]
            status = "已解决" if _RESOLVED.search(text) else "已有结论"
            open_questions.clear()
        elif _ANSWER.search(text):
            open_questions.pop(str(row.get("reply_to_message_id") or ""), None)
    if not excerpts:
        return "", ""
    topic = max(excerpts[-5:], key=lambda s: len(_keywords(s)))
    zone = ZoneInfo("Asia/Shanghai")
    first = datetime.fromtimestamp(sources[0][0], zone).strftime("%Y-%m-%d %H:%M")
    last = datetime.fromtimestamp(sources[-1][0], zone).strftime("%H:%M")
    summary = {
        "时间": f"{first} 至 {last}（北京时间）",
        "来源": f"本群近期关联发言 {len(sources)} 条，" + "、".join(dict.fromkeys(s for _, s in sources)),
        "话题": topic,
        "状态": "待回答" if open_questions and status != "待核对" else status,
        "结论": conclusion or "暂无明确结论",
        "未决问题": list(open_questions.values())[-2:],
    }
    return topic, json.dumps(summary, ensure_ascii=False, separators=(",", ":"))


def _find(threads, query, words, sender, reply_id, now):
    """Resolve actual reply edges before continuation, then lexical similarity."""
    if reply_id:
        return next((t for t in reversed(threads) if any(_mid(r) == reply_id for r in t.rows)), None)
    if _SWITCH.search(query):
        return None
    if _FOLLOW.search(query):
        for thread in reversed(threads):
            if any(
                now - (row.get("time") or now) <= 180
                and sender in (row.get("speaker_id"), row.get("reply_to_speaker_id"))
                for row in thread.rows[-5:]
            ):
                return thread
    best = max(reversed(threads), key=lambda t: len(words & t.words), default=None)
    if best and words & best.words:
        return best
    return None


class TopicTracker:
    """Rebuild from the authorized window. Retain only local message/thread IDs, never chat text."""

    def __init__(self, semantic=None, *, clock=time.time):
        self.semantic = semantic
        self.clock = clock
        self._links = {}

    def clear(self, scope):
        self._links.pop(scope.key, None)

    async def select(self, scope, recent, *, query, sender, message_id=None, reply_id=None):
        mid, reply = str(message_id or ""), str(reply_id or "")
        if scope.kind != "group":
            return Focus([], [], "", sender, mid, query)
        now = self.clock()
        for key, (until, _) in list(self._links.items()):
            if until <= now:
                self._links.pop(key)
        previous = self._links.get(scope.key, (0, {}))[1]
        window = [r for r in recent[-WINDOW:] if not mid or _mid(r) != mid]
        threads = []
        for i, row in enumerate(window):
            rid, text = _mid(row), _text(row)
            stamp = row.get("time") or now
            if not text or (stamp <= now - TTL and not (reply and rid == reply)):
                continue
            edge = str(row.get("reply_to_message_id") or "")
            words = _keywords(text)
            old = previous.get(rid)
            match = next((t for t in threads if t.key == old), None) if not edge else None
            match = match or _find(threads, text, words, row.get("speaker_id"), edge, stamp)
            if match:
                threads.remove(match)
            elif _FILLER.fullmatch(text) and rid != reply and not edge:
                continue
            else:
                match = _Thread(old or rid or f"row-{i}")
            match.add(row, words)
            threads.append(match)
            if len(threads) > MAX_TOPICS:
                # Keep the current explicit parent available even across many unrelated messages.
                victim = next(t for t in threads if not reply or all(_mid(r) != reply for r in t.rows))
                threads.remove(victim)
        chosen = _find(threads, query, _keywords(query), sender, reply, now)
        if (not chosen and not reply and threads and not _SWITCH.search(query)
                and self.semantic and self.semantic.ready and _keywords(query)):
            anchors = [t.anchor for t in threads]
            scores = await self.semantic.similarities(query, anchors)
            top = max(range(len(scores)), key=scores.__getitem__)
            if scores[top] >= .66:
                chosen = threads[top]
        links = {_mid(r): t.key for t in threads for r in t.rows if _mid(r)}
        if mid and chosen:
            links[mid] = chosen.key
        self._links[scope.key] = (now + TTL, links)
        related = chosen.rows if chosen else []
        # Background remains in chronological order. Image offsets use the original GroupContext.
        selected = {id(r) for r in related}
        background = [r for r in window if id(r) not in selected][-3:]
        selected.update(id(r) for r in background)
        visible = [r for r in window if id(r) in selected]
        topic, summary = _summarize(scope, window, related, sender, now)
        return Focus(visible, related, topic, sender, mid, query, summary)

    @staticmethod
    def review(focus, new_messages, *, direct=False, retried=False):
        """Review only messages newer than the trigger. A direct request stays answerable."""
        words = _keywords(focus.query + " " + focus.topic)
        chain = {_mid(r) for r in focus.related if _mid(r)}
        if focus.message_id:
            chain.add(focus.message_id)
        extra, drift = False, 0
        for row in new_messages[-WINDOW:]:
            text = _text(row)
            if not text or (_mid(row) and _mid(row) in chain) or _FILLER.fullmatch(text):
                continue
            edge = str(row.get("reply_to_message_id") or "")
            if edge and edge not in chain:
                continue
            own = row.get("speaker_id") == focus.sender
            relevant = bool(edge or words & _keywords(text) or row.get("reply_to_speaker_id") == focus.sender)
            if _UNANSWERED.search(text) and not _DETAIL.search(text):
                continue
            if (own or relevant) and (_RESOLVED.search(text) or _SWITCH.search(text)):
                if not direct:
                    return "cancel"
                continue
            if (own or relevant) and _DETAIL.search(text):
                extra = True
                drift = 0
            elif relevant:
                drift = 0
                if own and not _QUESTION.search(text):
                    extra = True
                elif not direct and not own and not _QUESTION.search(text) and (
                    row.get("role") == "assistant" or _ANSWER.search(text)
                ):
                    return "cancel"
            elif not direct:
                drift += 1
                if (own and _QUESTION.search(text)) or drift >= 3:
                    return "cancel"
        if extra and not retried:
            return "retry"
        return "keep"
