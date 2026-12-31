"""Extract local facts from the cited source, never from generated URLs or proposed actions."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime, timedelta

from .agent_metrics import ZONE
from .goal_tools import safe_text
from .link_intent import normalize_link_url

_TOPICS = (
    {"补选", "退选", "退课", "改选", "重修", "选课"},
    {"考试", "补考"},
    {"调课", "停课", "课表", "课程调整"},
)
_TOPIC = re.compile("|".join(sorted(set.union(*_TOPICS))))
_CLOCK = (
    r"\s*(?:\(?(?:周|星期)[一二三四五六日天]\)?)?\s*(?:北京(?:时间)?)?\s*"
    r"(?P<period>上午|下午|晚上|中午|凌晨)?\s*(?P<hour>\d{1,2})"
    r"(?:\s*:\s*(?P<minute>\d{2})(?::00)?|\s*[点时](?:(?P<min>\d{1,2})分?)?)(?![\d:])"
)
_DATE = (
    r"(?<![\d-])(?:(?P<year>20\d\d)\s*[年./-]\s*)?(?P<month>\d{1,2})\s*[月./-]\s*"
    r"(?P<day>\d{1,2})(?:\s*日|号|T|(?=\s|\())"
)
_TIME = re.compile(rf"(?:{_DATE}|(?P<week>本|这|下)?(?:周|星期)(?P<weekday>[一二三四五六日天])){_CLOCK}")
_CHANGE = re.compile(r"延期|延长|延至|顺延|推迟|提前至|提前到|调整为|调整至|变更为|改至|改为|更正|改期")
_END = re.compile(r"截止|截至|结束|关闭|最晚|最后期限|之前|deadline|\bddl\b", re.I)
_CANCEL = re.compile(
    r"(?<!未)(?<!不)(?<!没有)(?<!申请)(?<!可以)(?<!否则)(?:已|现)?取消(?:本次|本轮|本学期)?"
    r"(?:选课|补选|考试)?(?=通知|公告|[。，,；;!！\s]|$)|撤销公告|公告已?作废"
)
_UNCLEAR = re.compile(r"拟定|预计|暂定|可能|待定|待确认|尚未确定|另行通知|仅供参考|例如|示例|是否|[?？]")
_BATCH = re.compile(r"第[一二三四五六七八九十\d]{1,3}(?:批次?|轮|阶段)|初选|正选")
_TERM = re.compile(r"(?:20\d\d(?:[-—~至]20\d\d)?(?:学年|年)?)?(?:第[一二12]|春季?|秋季?|夏季?|冬季?)学期")
_SCOPE = re.compile(r"(?:20\d\d级)?(?:全体)?(?:本科生|研究生|博士生|硕士生|新生)|20\d\d级")
_NUMBER = re.compile(r"(?:公告|通知)(?:编号|号|文号)\s*[:#]?\s*([A-Za-z\d][\w.-]{0,30})", re.ASCII)
_COURSE = re.compile(r"(?:课程(?:编号|代码|号)|课号)\s*[:#]?\s*([A-Za-z\d][A-Za-z\d_-]{1,23})")
_SUBJECT = re.compile(r"《([^《》]{1,32})》")
_MAIL = re.compile(r"https://mail\.google\.com/mail/u/0/#all/[a-zA-Z0-9_-]{1,200}")
_CONTEXT = re.compile(r"[，,。；;\n](?=[^，,。；;\n]{0,24}(?:补选|退选|退课|改选|选课|调课|考试|补考))")


def fingerprint(*parts):
    return hashlib.sha256(repr(parts).encode()).hexdigest()


def _citation(kind, url):
    if not isinstance(url, str):
        return ""
    if kind == "gmail":
        return url if _MAIL.fullmatch(url) else ""
    if kind == "site" and not url.startswith("https://hubs.hust.edu.cn/"):
        return ""
    if kind in {"link", "project", "health"} or not url.startswith("https://"):
        return ""
    try:
        return normalize_link_url(url)
    except ValueError:
        return ""


def stamp(value):
    return datetime.fromtimestamp(value, ZONE).strftime("%Y-%m-%d %H:%M") if value else ""


def _moment(match, base):
    hour, minute = int(match["hour"]), int(match["minute"] or match["min"] or 0)
    if match["period"] in {"下午", "晚上"} and 0 < hour < 12:
        hour += 12
    if match["period"] == "中午" and 0 < hour < 6:
        hour += 12
    if match["period"] in {"上午", "凌晨"} and hour == 12:
        hour = 0
    if match["weekday"]:
        weekday = "一二三四五六日".index(match["weekday"].replace("天", "日"))
        delta = weekday - base.weekday() + (7 if match["week"] == "下" else 0)
        day = base + timedelta(days=delta)
        return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ZONE).timestamp()
    month, day = int(match["month"]), int(match["day"])
    year = int(match["year"] or base.year)
    # Resolve an omitted year against publication, including the winter break.
    if not match["year"]:
        year += int(month - base.month < -6) - int(month - base.month > 6)
    return datetime(year, month, day, hour, minute, tzinfo=ZONE).timestamp()


def _times(text, base, change):
    """A date without a clock or an unrelated publication date cannot create a reminder."""
    matches = list(_TIME.finditer(text))
    if (
        not matches
        or _UNCLEAR.search(text)
        or _CHANGE.search(text[matches[-1].end() :])
        or re.search(r"美东|美西|当地时间|UTC|GMT|[+-]\d\d:\d\d|:\d\dZ", text)
    ):
        return 0, 0
    try:
        times = [_moment(m, base) for m in matches]
    except (ValueError, OverflowError):
        return 0, 0
    if re.search(r"开始|开放|启动", text) and not _END.search(text):
        if len(times) == 1 or change:
            return times[-1], 0
    due = []
    for i, m in enumerate(matches):
        before = text[matches[i - 1].end() if i else 0 : m.start()][-28:]
        after = text[m.end() : m.end() + 8]
        if re.search(r"发布(?:日期|时间)?\s*:?\s*$", before):
            continue
        if _END.search(before) or _CHANGE.search(before) or re.match(r"\s*(?:前|截止|结束|关闭)", after):
            due.append(times[i])
    if len(matches) == 2:
        mid = text[matches[0].end() : matches[1].start()]
        if "或" in mid:
            return 0, 0
        if change and _CHANGE.search(mid):
            return 0, times[1]
        if (
            re.search(r"至|到|[-—~]|结束|截止", mid)
            and times[0] < times[1]
            and not _END.search(text[: matches[0].start()])
        ):
            return times[0], times[1]
    if len(set(due)) == 1:
        return 0, due[0]
    return 0, 0


def _field(pattern, text, group=0):
    found = pattern.search(text)
    return found[group] if found else ""


def _segments(title, body):
    chunks = _CONTEXT.split(body, maxsplit=19)
    if len(chunks) == 1:
        yield title + " " + body
        return
    for part in chunks:
        if _TOPIC.search(part):
            yield part
        elif _TOPIC.search(title) and (_TIME.search(part) or _UNCLEAR.search(part)):
            yield title + " " + part


def extract(s, goal, item, now):
    spec = goal["spec"]
    index = item.get("source")
    kind = item.get("kind")
    if type(index) is not int or index < 0 or not item.get("key"):
        return
    if index < len(spec["sources"]):
        if kind != spec["sources"][index]["kind"] or kind == "ddl":
            return
    elif kind != "link" or index >= len(spec["sources"]) + len(spec.get("links", [])):
        return
    title = safe_text(item.get("title"), s, 160)
    body = item.get("text")
    if not isinstance(body, str):
        return
    at = item.get("at")
    at = at if type(at) in {int, float} and 0 < at < 4_102_444_800 else 0
    if not at and isinstance(item.get("date"), str):
        try:
            dt = datetime.fromisoformat(item["date"])
            at = (dt if dt.tzinfo else dt.replace(tzinfo=ZONE)).timestamp()
        except (ValueError, OverflowError):
            pass
    base = datetime.fromtimestamp(at or now, ZONE)
    origin = fingerprint(index, item["key"])
    evidence = dict(
        source=index,
        kind=kind,
        title=title,
        url=_citation(kind, item.get("url")),
        date=stamp(at),
        at=at,
        origin=origin,
    )
    objective = spec.get("objective", "")
    if kind in {"search", "web"}:
        from . import goal_contests

        if goal_contests.accepts(spec):
            if not item.get("truncated"):
                yield from goal_contests.extract(s, objective, evidence, body, now)
            return
    body = " ".join(unicodedata.normalize("NFKC", body[:60000]).split())
    # For screened sources only the model decides relevance. Match text below solely to parse dates/events.
    interests = set() if "screening" in spec else set(_TOPIC.findall(objective))
    if item.get("attachment_only"):
        yield dict(
            kind="附件",
            title=title or "Gmail 附件",
            start=0,
            due=0,
            status="unclear",
            identity=origin,
            digest=origin,
            change=False,
            evidence=evidence,
        )
        return
    topic = _TOPIC.search(title + " " + body)
    if interests and not topic and kind != "link":
        return
    if not topic or kind in {"link", "github", "papers", "health", "project"}:
        if not title:
            return
        start, due = _times(body, base, False) if kind in {"site", "gmail", "web"} else (0, 0)
        yield dict(
            kind="进展",
            title=title,
            start=start,
            due=due,
            status="verified",
            identity=origin,
            digest=fingerprint(title, body),
            change=False,
            evidence=evidence,
        )
        return
    for text in _segments(title, body):
        event_kind = _field(_TOPIC, text)
        if not event_kind or (
            interests and not any(event_kind in topics and topics & interests for topics in _TOPICS)
        ):
            continue
        term = _field(_TERM, text) or _field(_TERM, title)
        batch = _field(_BATCH, text) or _field(_BATCH, title)
        scope = _field(_SCOPE, text) or _field(_SCOPE, title)
        notice = safe_text(_field(_NUMBER, text, 1) or _field(_NUMBER, title, 1), s, 32)
        course = safe_text(_field(_COURSE, text, 1) or _field(_SUBJECT, text, 1), s, 32)
        label = safe_text(term + scope + course + batch + event_kind, s, 120)
        if not label:
            continue
        change = bool(_CHANGE.search(text))
        cancelled = bool(_CANCEL.search(text))
        start, due = (0, 0) if cancelled else _times(text, base, change)
        status = "cancelled" if cancelled else "verified" if due else "unclear"
        yield dict(
            kind=event_kind,
            title=label,
            notice=notice,
            course=course,
            term=term,
            batch=batch,
            scope=scope,
            start=start,
            due=due,
            status=status,
            identity=fingerprint(event_kind, term, course, batch, scope, notice),
            digest=fingerprint(start, due, status, label),
            change=change,
            evidence=evidence,
        )
