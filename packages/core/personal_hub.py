"""Read one owner's HUB timetable, using only dates evidenced by the authorized view."""

from __future__ import annotations

from datetime import date, datetime
import re

from . import site_reader
from .agent_metrics import ZONE
from .agent_store import offline
from .private_hybrid import clean, owner

_DATE = re.compile(r"(?<!\d)(20\d\d)[年./-](\d{1,2})[月./-](\d{1,2})日?(?!\d)")
_WEEKDAY = re.compile(r"(?:星期|礼拜|(?<!学)周)\s*([一二三四五六日天1-7])(?!\d)")
_WEEKS = re.compile(
    r"(?:^| · )(?:教学周|上课周次|周次)\s+第?(\d{1,2})(?:[-—~至](\d{1,2}))?周?"
    r"(?:[（(]([单双])周?[）)])?(?=$| · )"
)
_EXPIRED = "个人课表登录已失效，请在管理页「账号与连接 → HUB」重新扫码。"
_CHANGED = "本次请求的课表授权已变更。"
_RESTRICTED = re.compile(
    r"成绩|学分(?!析)|绩点|分数|总评|排名|学号|身份证|姓名|邮箱|电话|密码|验证码|"
    r"gpa|grade|score|credit|student[_ -]?id|cookie|token|https?://|@|\[CQ:|U\d{6,}|\d{7,}",
    re.I,
)


def denied(text):
    # A polite question like "能不能查一下" is not an opt-out. Keep the
    # rest of the original message intact for explicit no-network requests.
    return offline(re.sub(r"^\s*(?:你)?(?:能不能|可不可以)(?=\s*(?:帮我|给我|查|看))", "", text))


def _result(day, status, message, *, courses=None, complete=False):
    return dict(
        source="HUB 个人课表",
        date=day.isoformat(),
        status=status,
        message=message,
        courses=courses or [],
        complete=complete,
    )


def _dates(row):
    stamp, text = row.get("date", ""), row.get("text", "")
    if not isinstance(stamp, str) or not isinstance(text, str) or (stamp and not _DATE.fullmatch(stamp)):
        return None
    try:
        return {date(int(y), int(m), int(d)) for y, m, d in _DATE.findall(stamp + " " + text)}
    except ValueError:
        return None


def _teaching_week(rows, day):
    """Do not project week numbers across breaks or terms using a guessed start date."""
    term = rows[0].get("term")
    if not isinstance(term, str) or not term or any(r.get("term") != term for r in rows):
        return None
    weeks = set()
    for row in rows:
        days = _dates(row)
        if not days or len(days) != 1 or next(iter(days)).isocalendar()[:2] != day.isocalendar()[:2]:
            continue
        for start, end, _ in _WEEKS.findall(row.get("text", "")):
            if not end and 1 <= int(start) <= 53:
                weeks.add(int(start))
    return weeks.pop() if len(weeks) == 1 else None


def _matches(row, day, week):
    """A weekday by itself cannot establish which week or term is in scope."""
    days = _dates(row)
    if days is None:
        return False
    text = row.get("text", "")
    weekdays = {
        int(v) if v.isdigit() else "一二三四五六日".index(v.replace("天", "日")) + 1
        for v in _WEEKDAY.findall(text)
    }
    if weekdays and weekdays != {day.isoweekday()}:
        return False
    if days == {day}:
        return True
    # A single explicitly dated teaching week plus an unambiguous weekday.
    if not row.get("date") and len(days) == 2 and weekdays and re.search("教学周|周次", text):
        start, end = sorted(days)
        return start <= day <= end and (end - start).days == 6 and start.weekday() == 0
    if not days and weekdays and week:
        matches = _WEEKS.findall(text)
        if len(matches) == 1:
            start, end, parity = matches[0]
            return int(start) <= week <= int(end or start) and (not parity or parity == "双单"[week % 2])
    return False


def _courses(settings, rows, day):
    unknown = _result(day, "unknown", f"未能核实 {day}（北京时间）的个人课表，不能据此判断没有课。")
    if not rows or any(not isinstance(r, dict) or r.get("column") != "timetable" for r in rows):
        return unknown
    if any(r.get("empty") for r in rows):
        if (
            len(rows) == 1
            and rows[0]["empty"] is True
            and rows[0].get("complete") is True
            and rows[0].get("date") == day.isoformat()
            and not rows[0].get("text")
        ):
            return _result(day, "empty", f"已核实 {day}（北京时间）的 HUB 个人课表为空。", complete=True)
        return unknown
    courses = []
    week = _teaching_week(rows, day)
    for row in rows:
        if not _matches(row, day, week):
            continue
        title = clean(row.get("title"), settings, limit=100)
        text = clean(row.get("text"), settings, limit=500)
        if not title or not text or _RESTRICTED.search(re.sub(r"\s", "", title + text)):
            continue
        courses.append(dict(title=title, text=text))
    if not courses:
        return unknown
    complete = len(courses) == len(rows) and all(r.get("complete") is True for r in rows)
    message = "已核实该日课表。" if complete else "仅列出已核实的课程，可能还有其他安排。"
    return _result(day, "ok", message, courses=courses, complete=complete)


async def timetable(app, req, *, allowed, day: date):
    """Filter the existing grant locally. A date never authorizes a new HUB request URL."""

    def current():
        return (
            owner(app.settings, req)
            and req.message_id
            and not req.forward_ids
            and not req.attachments
            and not req.document_files
            and not req.quoted_text
            and not req.share_cards
            and not req.has_quoted_share_card
            and not req.has_nonchat_segments
            and not denied(req.text)
            and allowed()
        )

    if not current():
        return _result(day, "unavailable", "本次请求没有读取个人课表的权限。")
    grants = [g for g in site_reader.accounts(app.settings, app.db) if "timetable" in g["targets"]]
    active = [g for g in grants if g["status"] == "active"]
    if not active and any(g["status"] == "expired" for g in grants):
        return _result(day, "unavailable", _EXPIRED)
    if len(active) != 1:
        return _result(day, "unavailable", "请在管理页「账号与连接 → HUB」确认唯一有效的个人课表授权。")
    source = dict(kind="site", account=active[0]["account"], target="timetable")
    try:
        rows = await site_reader.collect(app.settings, app.db, source, allowed=current)
    except site_reader.SiteExpired:
        expired = current() and any(
            g["account"] == source["account"] and g["status"] == "expired"
            for g in site_reader.accounts(app.settings, app.db)
        )
        return _result(day, "unavailable", _EXPIRED if expired else _CHANGED)
    except site_reader.SiteUnavailable:
        return _result(day, "unavailable", "暂时无法读取 HUB 个人课表，请稍后重试。")
    if not current() or not site_reader.valid(app.settings, app.db, source):
        return _result(day, "unavailable", _CHANGED)
    result = _courses(app.settings, rows, day)
    if result["status"] in {"ok", "empty"}:
        req._site_grant = source
    return result


async def today(app, req, *, allowed):
    day = datetime.fromtimestamp(app.store.clock(), ZONE).date()
    return await timetable(app, req, allowed=allowed, day=day)
