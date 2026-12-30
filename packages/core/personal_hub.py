"""Owner-only HUB reads with account-bound, dated local fallback."""

from __future__ import annotations

from contextlib import closing
from datetime import date, datetime
import re

from . import hub_archive as archive, site_reader
from .agent_metrics import ZONE
from .agent_store import offline
from .private_hybrid import clean, owner

_DATE = re.compile(r"(?<!\d)(20\d\d)[年./-](\d{1,2})[月./-](\d{1,2})日?(?!\d)")
_WEEKDAY = re.compile(r"(?:星期|礼拜|(?<!学)周)\s*([一二三四五六日天1-7])(?!\d)")
_WEEKS = re.compile(
    r"(?:^| · )(?:教学周|上课周次|周次)\s+第?(\d{1,2})(?:[-—~至](\d{1,2}))?周?"
    r"(?:[（(]([单双])周?[）)])?(?=$| · )"
)
SUFFIX = re.compile(r"(?:使用|用)?(?:HUB)?尾号\s*([0-9a-f]{5})(?![0-9a-zA-Z])")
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


class HubError(ValueError):
    """An owner-facing message, never a browser or database exception."""


def _select(app, req, target, suffix, bound):
    s, db = app.settings, app.db
    grants = [g for g in site_reader.accounts(s, db) if target in g["targets"]]
    active = [g["account"] for g in grants if g["status"] == "active"]
    expired = [g["account"] for g in grants if g["status"] == "expired"]
    if target in archive.TARGETS and (requested := SUFFIX.search(req.text)):
        if suffix and suffix != requested[1]:
            raise HubError("请核对主人指定的 HUB 授权尾号。")
        suffix = requested[1]
    if bound:
        if suffix and (suffix != bound[-5:] or suffix not in req.text):
            raise HubError("本轮已选定 HUB 账号，切换账号请另发一条查询。")
        if bound not in active and bound not in expired:
            raise HubError("本轮教务授权已变更。")
        return bound, bound in active
    choices = active
    if target in archive.TARGETS and (suffix or not active):
        with closing(db.connect()) as c:
            # Different days must never silently select different owners.
            choices = active + [a for a in expired if archive.listing(c, s, a, target)]
    if not choices:
        if expired:
            raise HubError(_EXPIRED if target == "timetable" else "HUB 登录已失效，请在管理页重新扫码。")
        raise HubError("请在管理页「账号与连接 → HUB」授权" + site_reader.TARGETS[target] + "。")
    if suffix or len(choices) > 1:
        selected = [a for a in choices if suffix and a[-5:] == suffix and suffix in req.text]
        if len(selected) != 1:
            raise HubError(
                "请主人明确指定唯一的 HUB 授权尾号，当前可选 " + "、".join(a[-5:] for a in choices)
            )
        choices = selected
    return choices[0], choices[0] in active


def archive_note(source):
    if not source or source["kind"] != "hub_archive":
        return ""
    stamp = datetime.fromtimestamp(source["at"], ZONE)
    label = site_reader.TARGETS[source["target"]]
    if source["day"]:
        label += " " + source["day"]
    return f"{label} · 本地留档（{stamp:%Y-%m-%d %H:%M:%S} 北京时间，非实时）"


def annotate(data, source):
    if note := archive_note(source):
        stamp = datetime.fromtimestamp(source["at"], ZONE).isoformat(timespec="seconds")
        data.update(source=note, realtime=False, archived_at=stamp)
    return data


def _other_dates(s, rows, day):
    # Unknown can mean contradictory evidence, not merely a different day.
    # Only independently verified rows from other dates allow a dated fallback.
    for row in rows:
        dates = _dates(row) if isinstance(row, dict) else None
        if not dates or len(dates) != 1 or day in dates:
            return False
        if _courses(s, [row], dates.pop())["status"] == "unknown":
            return False
    return bool(rows)


async def read(app, req, target, *, allowed, day=None, suffix=None, binding=None):
    """Return a validated source and filtered daily courses or a column's list."""
    s, db = app.settings, app.db
    key = day.isoformat() if day else ""
    changed = _CHANGED if day else "本轮教务授权已变更。"
    if not allowed():
        raise HubError(changed)
    if binding is None:
        binding = {}
    account, active = _select(app, req, target, suffix, binding.get("account"))
    if target in archive.TARGETS:
        binding["account"] = account
    source = dict(kind="site", account=account, target=target)
    failure = _EXPIRED if day else "HUB 登录已失效，请在管理页重新扫码。"
    unknown = None
    if active:
        reader = site_reader.local_scores if target in {"grade", "credit"} else site_reader.collect
        try:
            # A successful timetable read covers the entire authorized view.
            # Dates are local filters. Reuse its rows within this turn only.
            if "rows" in binding:
                rows = binding["rows"]
            else:
                rows = await reader(s, db, source, allowed=allowed)
        except site_reader.SiteExpired:
            if not any(
                g["account"] == account and g["status"] == "expired" and target in g["targets"]
                for g in site_reader.accounts(s, db)
            ):
                raise HubError(changed) from None
        except site_reader.SiteUnavailable:
            failure = "HUB 栏目暂时无法读取，请稍后重试。"
        else:
            if not allowed() or not site_reader.valid(s, db, source):
                raise HubError(changed)
            if not day:
                return source, rows
            binding["rows"] = rows
            courses = _courses(s, rows, day)
            if courses["status"] != "unknown" or not _other_dates(s, rows, day):
                return source, courses
            unknown = courses
    if not allowed():
        raise HubError(changed)
    if target not in archive.TARGETS:
        raise HubError(failure)
    with closing(db.connect()) as c:
        snapshot = archive.load(c, s, account, target, key)
    if not snapshot:
        if day:
            # The archive inventory is permission-bound too. Keep its dates
            # in the authenticated management view rather than an unbound error.
            hint = f"未能核实 {key}，不能据此判断没有课。可在管理页「账号与连接 → HUB」查看已留档日期。"
            if unknown:
                unknown["message"] = hint
                return source, unknown
            failure += hint
        raise HubError(failure)
    source = archive.source(account, target, snapshot)
    if not allowed() or not site_reader.valid(s, db, source):
        raise HubError(changed)
    return source, archive.courses(snapshot, day) if day else snapshot["rows"]


async def timetable(app, req, *, allowed, day: date, account=None):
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
    try:
        source, result = await read(
            app, req, "timetable", allowed=current, day=day, binding={"account": account}
        )
    except HubError as exc:
        return _result(day, "unavailable", str(exc))
    if result["status"] in {"ok", "empty"}:
        req._site_grant = source
    return annotate(result, source)


async def today(app, req, *, allowed):
    day = datetime.fromtimestamp(app.store.clock(), ZONE).date()
    return await timetable(app, req, allowed=allowed, day=day)
