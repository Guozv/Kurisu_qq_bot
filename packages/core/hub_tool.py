"""One owner turn, one HUB column. Only the owner's original text can select it."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import re
from zoneinfo import ZoneInfo

from . import agent_mode, personal_hub, site_reader
from .private_hybrid import clean, owner

NAME = "read_hub"
LOCAL = {"grade", "credit"}
ZONE = ZoneInfo("Asia/Shanghai")
_DATE = re.compile(
    r"大后天|后天|明天|明日|明早|明晚|明儿|昨天|昨日|今天|今日|今儿|今晚|今早|今下午|今上午|今中午"
)
_OFFSET = {
    "大后天": 3,
    "后天": 2,
    "明天": 1,
    "明日": 1,
    "明早": 1,
    "明晚": 1,
    "明儿": 1,
    "昨天": -1,
    "昨日": -1,
}
_PREFIX = re.compile(
    r"^(?:麻烦|请|你(?=帮我|给我|查|看)|帮我|帮忙|给我|替我|能不能|可不可以|我想知道|我想看|告诉我|看一眼|查一查|看一看|看一下|查一下|查查|看看|查看|查询|打开|查下|看下|查|看|我的?|个人|一下|HUB|教务系统|本学期|这学期|最新)+",
    re.I,
)
_SKIP = re.compile(
    r"https?://|文件|截图|附件|邮件|邮箱|提醒|日程|待办|定时|每[天周日月个]|巡查|监控|追踪|订阅|跟踪|关注|"
    r"别|不要|不用|无需|不允许|禁止|请勿|不准|先不|不想|不查|(?<!能)不能|不需要|不必|如果|假如|假设|举例|示例|比如|"
    r"翻译|改写|模板|代码|程序|他|她|你[的们]|学校的|公开课表|[上下本这]个?[周月]|星期|同学|朋友|转发|发给他|发到群|发群|报名|提交|选课|抢课|退课|改课|[“”「」『』\"'：:]"
)
_COURSE = re.compile(
    r"(?:还有|还要|要|有|是|还|有没有|需不需要|需要|去|得|应该|有几节|接下来|下[一节堂]+){0,3}"
    r"(?:上|去上|上的是|上哪门|有|上几节|上几门)?"
    r"(?:什么|啥|哪些|哪几节|哪几门|哪几堂|哪门|哪节|几节|几门|几堂|多少节|多少门|多少|哪儿|什么时间|几点|什么时候|在哪|在哪里|在哪儿|有没有|有没|有|没|还剩几节)?"
    r"(?:的|要|上|去上|有|节|门|个){0,3}(?:课(?:程|表)?|早八)(?:安排|要上|在哪上|在哪里上|在哪|在哪儿|几点上|几点开始|什么时候上|是什么|有什么|有哪些|有几节|是啥|上什么|还有吗|要上吗|吗|么|呢|没|啊|呀|吧|不|了|来着|多不多){0,3}"
)
_COLUMNS = {
    "exam": re.compile(
        r"(?:有|有没有|什么时候|几点|在哪|啥时候|有哪些|还有什么|有什么)?考试(?:安排|时间|地点|在哪|什么时候|有哪些|在几点|吗|呢|出来了吗)*"
    ),
    "notice": re.compile(
        r"(?:有|有没有|有什么|有哪些)?(?:教务|教学|HUB)通知(?:有哪些|有更新吗|吗|呢)?", re.I
    ),
    "grade": re.compile(r"(?:期末|考试)?成绩(?:单|查询|出来了|出了|多少|是多少|怎么样|吗|呢)*"),
    "credit": re.compile(r"(?:修了多少|有多少|修的)?学分(?:查询|多少|是多少|有多少|情况|呢)*"),
}
_PLAN = re.compile(
    r"^(?:请|麻烦|你帮我|帮我|给我|替我){0,3}"
    r"(?:(?:根据|结合|按照|按|基于|参考|用|对照|查一下|看看|查查|查询|查看|看下|查下|查)(?:我|我的|个人|的|HUB){0,3}|我的?)"
    r"(?:课程?表|有什么课|有哪些课|上什么课|哪几节课|考试安排|教务通知|教学通知)"
    r".{0,48}(?:规划|分析|安排|总结|复习|空闲|空档|空课|有空|冲突|建议|重点|整理|做计划|自习|吃饭|健身|时间段)",
    re.I,
)
_REQUEST = re.compile(
    r"[?？]|查|看看|看下|看一|查看|打开|告诉我|想知道|想看|多少|几|哪|什么|啥|有没有|有没|多不多|吗|么|呢|课[不没]$|课程?表|考试安排|考试时间|教务通知|教学通知|成绩单|我的成绩$|我的学分$"
)


def _last_timetable(app, req):
    """An elliptical follow-up only continues the last delivered timetable lookup."""
    project = app.memory.project_id(req)
    if project is None:
        return False
    with closing(app.db.connect()) as c:
        items = app.dialogue._history(c)
        item = items[-1] if items else {}
        if (item.get("site") or {}).get("target") != "timetable" or not app.dialogue._available(
            c, {"project_id": project}, item
        ):
            return False
        last = c.execute(
            "SELECT incoming FROM chat_deliveries WHERE scope=? AND sender=? AND state='sent' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (app.memory.scope, req.user_id),
        ).fetchone()
        if last and last[0] == item.get("incoming"):
            return item["site"].get("account")


@dataclass(frozen=True)
class Query:
    target: str
    day: date
    direct: bool = True
    account: str | None = None


def bind(app, req):
    if (
        not req.message_id
        or not owner(app.settings, req)
        or req.attachments
        or req.forward_ids
        or req.share_cards
        or req.has_nonchat_segments
        or req.document_files
        or req.has_quoted_share_card
        or req.quoted_text
        or not re.search("课|早八|考试|成绩|学分|通知|今天|昨天|明天|后天", req.text)
    ):
        return None
    text = re.sub(r"\s+", "", req.text).strip("。？?！!，,")
    if not text or len(text) > 120 or _SKIP.search(text) or personal_hub.denied(req.text):
        return None
    # Owner can disambiguate an archived column without the planner.
    if not re.search("成绩|通知", text):
        text = personal_hub.SUFFIX.sub("", text, count=1)
    dates = _DATE.findall(text)
    absolute = re.findall(r"(?<!\d)20\d\d-\d\d-\d\d(?!\d)", text)
    if len(set(dates)) > 1 or not app.enabled() or not agent_mode.enabled(app.settings, app.db):
        return None
    day = datetime.fromtimestamp(app.store.clock(), ZONE).date() + timedelta(
        days=_OFFSET.get(next(iter(dates), ""), 0)
    )
    if absolute:
        if dates or len(absolute) != 1 or not re.search("课|早八", text):
            return None
        try:
            day = date.fromisoformat(absolute[0])
        except ValueError:
            return None
        text = text.replace(absolute[0], "")
    rest = _PREFIX.sub("", _DATE.sub("", text)).lstrip("的").replace("课程表", "课表")
    rest = re.sub(r"^第[一二三四五六七八九十0-9]{1,2}[节堂门]", "", rest)
    rest = re.sub(r"[,，]?(?:都)?(?:在哪|在哪里)(?:上课|上)$", "在哪上", rest).replace("几点下课", "几点上课")
    rest = re.sub(
        r"^(?:早上|早晨|上午|中午|下午|晚上|傍晚|现在|这会儿|接下来|下一节|一会儿|等下|的|我|，|,)+", "", rest
    )
    asking = _REQUEST.search(req.text.strip())
    if asking and _COURSE.fullmatch(rest):
        return Query("timetable", day)
    if (
        dates
        and not req.reply_message_id
        and re.fullmatch("那?(?:呢|怎么样|的呢)?", rest)
        and (account := _last_timetable(app, req))
    ):
        return Query("timetable", day, account=account)
    for key, pattern in _COLUMNS.items():
        if asking and pattern.fullmatch(rest):
            return Query(key, day)
    if not _PLAN.match(_DATE.sub("", text)) or re.search(r"成绩|学分(?!析)", text):
        return None
    targets = [
        key
        for key, pattern in (
            ("timetable", "课程?表|什么课|哪些课|哪几节课"),
            ("exam", "考试安排"),
            ("notice", "教务通知|教学通知"),
        )
        if re.search(pattern, text)
    ]
    if len(targets) == 1:
        return Query(targets[0], day, direct=False)


def _lines(rows):
    lines = []
    for row in rows:
        if isinstance(row, str):
            lines.append(row)
        elif row.get("title") and not row.get("empty"):
            lines.append(" · ".join(filter(None, (row["title"], row.get("text", "")))))
    return "\n".join(lines)


async def _read(app, req, query, allowed):
    from .patrol_dialogue import target_site

    key = query.target
    if key == "timetable":
        data = await personal_hub.timetable(app, req, allowed=allowed, day=query.day, account=query.account)
        if data["status"] == "empty":
            return True, "教务查询 · 个人课表\n" + data["message"]
        if data["status"] != "ok":
            return False, data["message"]
        body = _lines(data["courses"])
        if not body:
            return False, "未能核实个人课表，不能判断是否有课。"
        note = "" if data.get("complete") else "\n只列出已核实的课程，可能不完整。"
        return True, f"教务查询 · 个人课表（HUB，{query.day:%Y-%m-%d}，北京时间）\n{body}{note}"
    if key in {"credit", "exam"}:
        src, rows = await personal_hub.read(app, req, key, allowed=allowed)
    else:
        src = target_site(app, key)
        read = site_reader.local_scores if key in LOCAL else site_reader.collect
        rows = await read(app.settings, app.db, src, allowed=allowed)
    req._site_grant = src
    body = _lines(rows)
    if not body:
        if (
            src["kind"] == "hub_archive"
            and len(rows) == 1
            and isinstance(rows[0], dict)
            and rows[0].get("empty")
        ):
            return True, "教务查询 · 考试安排\n留档时考试安排列表为空。"
        return False, "当前栏目没有可核对的记录。"
    label = "" if src["kind"] == "hub_archive" else "（当前列表）"
    return True, f"教务查询 · {site_reader.TARGETS[key]}{label}\n{body}"


async def invoke(app, req, query, *, allowed=None):
    """Bounded local receipt for straight lookups, sanitized evidence for analysis."""

    def current():
        return (
            owner(app.settings, req)
            and app.enabled()
            and agent_mode.enabled(app.settings, app.db)
            and (allowed is None or allowed())
            and app.valid(req)
        )

    if not current() or not query or bind(app, req) != query:
        return {"ok": False, "error": "本条消息没有对应的教务读取授权。"}
    req._hub_query = True
    try:
        ok, body = await _read(app, req, query, current)
    except personal_hub.HubError as exc:
        ok, body = False, str(exc)
    except ValueError as exc:
        if isinstance(exc, site_reader.SiteExpired):
            body = "教务登录已失效，请在管理页「账号与连接 → HUB」重新扫码。"
        elif type(exc) is ValueError:
            body = "请在管理页「账号与连接 → HUB」核对" + site_reader.TARGETS[query.target] + "授权。"
        else:
            body = "教务栏目暂时读不到，请在管理页「账号与连接 → HUB」检查状态。"
        ok = False
    if not current() or (
        (grant := getattr(req, "_site_grant", None)) and not site_reader.valid(app.settings, app.db, grant)
    ):
        return {"ok": False, "error": "本轮教务授权已变更。"}
    note = personal_hub.archive_note(grant)
    if note and ok:
        body = body.partition("\n")[2]
    if len(body) > 2800:
        body = body[:2800].rsplit("\n", 1)[0] + "\n内容较长，以上仅为部分记录。"
    receipt = query.direct or query.target in LOCAL or not ok
    if not receipt:
        body = clean(body, app.settings, limit=2800)
        if not body:
            return {"ok": False, "receipt": "教务记录含有不宜送模的内容，未交给模型。"}
    if note:
        body = f"教务查询 · {site_reader.TARGETS[query.target]}\n{note}\n{body}"
    return {"ok": ok, "receipt" if receipt else "data": body}


async def direct(app, req):
    query = bind(app, req)
    if not query or (not query.direct and app.router.chat.backends.resolve(req) == "gpt"):
        return None
    if query.target == "timetable" and (project := app.memory.project_id(req)) is not None:
        ctx = dict(scope=app.memory.scope, epoch=app.memory.epoch(), project_id=project)
        if app.memory.valid(ctx):
            req.personal = ctx
    result = await invoke(app, req, query)
    if result.get("data"):
        return result["data"] + "\n当前模型未接入教务分析，以上是核实到的记录。"
    return result.get("receipt") or result.get("error")
