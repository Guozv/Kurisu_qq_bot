"""Shanghai wall-clock schedules. Interval jobs are anchored to their intended slot."""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta

from .agent_metrics import ZONE
from .patrol_timing import mask_mail
from .agent_schedule import number, WEEK, NUM, cadence

CLOCK = re.compile(
    rf"(凌晨|早上|上午|下午|晚上|中午|傍晚|早晨|早|晚)?\s*({NUM})\s*(?:[:：]\s*(\d{{2}})|[点时](?:\s*({NUM})分?|(半))?)"
)
DATE = re.compile(
    r"今天|今晚|明天|明早|明晚|后天|(?:本|下|这)周[一二三四五六日天]|(?:(\d{4})[年/-])?(\d{1,2})[月/-](\d{1,2})[日号]?"
)
INTERVAL = re.compile(rf"每(?:隔)?({NUM}|半)?(?:个)?(分钟|小时|天)")
DELAY = re.compile(rf"({NUM}|半)个?(分钟|小时|天)(?:之|以)?后")


def stamp(ts):
    return datetime.fromtimestamp(ts, ZONE).strftime("%Y-%m-%d %H:%M")


def normalize(data, now):
    if type(data) is not dict or set(data) - {"once", "minutes", "times", "weekdays", "monthdays", "until"}:
        raise ValueError("定时字段无效。")
    spec = {k: data.get(k, 0) for k in ("once", "until", "minutes")}
    for name in ("once", "until"):
        n = spec[name]
        if type(n) not in (float, int) or n and not now < n < 4102444800 or not math.isfinite(n):
            raise ValueError("请指定未来的北京时间。")
    n = spec["minutes"]
    if type(n) is not int or n and not 5 <= n <= 43200:
        raise ValueError("间隔应为 5 至 43200 分钟。")
    for k, lo, hi in (("times", 0, 24), ("weekdays", 0, 6), ("monthdays", 1, 31)):
        values = data.get(k, [])
        if (
            type(values) is not list
            or len(values) > hi + 1
            or any(
                not isinstance(v, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", v)
                if k == "times"
                else type(v) is not int or not lo <= v <= hi
                for v in values
            )
        ):
            raise ValueError("时刻或日期无效。")
        spec[k] = sorted(set(values))
    if sum(bool(spec[k]) for k in ("once", "times", "minutes")) != 1 or (
        (spec["weekdays"] or spec["monthdays"])
        and not spec["times"]
        or spec["weekdays"]
        and spec["monthdays"]
        or spec["once"]
        and spec["until"]
    ):
        raise ValueError("请选择单次、固定间隔或日历定时中的一种。")
    if not upcoming(spec, now):
        raise ValueError("截止前没有可用的运行时间。")
    return spec


def next_slot(spec, now, anchor=None):
    if spec["once"]:
        t = spec["once"]
        return t if t > now and anchor is None else None
    if spec["minutes"]:
        step = 60 * spec["minutes"]
        t = now if anchor is None else anchor + (max(0, (now - anchor) // step) + 1) * step
        return t if not spec["until"] or t <= spec["until"] else None
    start = datetime.fromtimestamp(now, ZONE)
    for i in range(64):
        day = start + timedelta(days=i)
        if spec["weekdays"] and day.weekday() not in spec["weekdays"]:
            continue
        if spec["monthdays"] and day.day not in spec["monthdays"]:
            continue
        for hhmm in spec["times"]:
            h, m = map(int, hhmm.split(":"))
            t = day.replace(hour=h, minute=m, second=0, microsecond=0).timestamp()
            if t > now:
                return t if not spec["until"] or t <= spec["until"] else None


def upcoming(spec, now, first=None):
    out = []
    t = first if first is not None else next_slot(spec, now)
    while t is not None and len(out) < 5:
        out.append(t)
        t = next_slot(spec, t, t)
    return out


def describe(s):
    if s["once"]:
        return stamp(s["once"]) + " 单次（北京时间）"
    if s["minutes"]:
        rule = f"每 {s['minutes']} 分钟"
    else:
        prefix = "每天"
        if s["monthdays"]:
            prefix = "每月" + "、".join(map(str, s["monthdays"])) + "日"
        if s["weekdays"]:
            prefix = "每周" + "、".join(WEEK[d] for d in s["weekdays"])
        rule = prefix + " " + "、".join(s["times"])
    return rule + "（北京时间）" + (" 至 " + stamp(s["until"]) if s["until"] else "")


def _date(m, base):
    token = m[0]
    if "周" in token:
        d = WEEK.index(token[-1].replace("天", "日")) - base.weekday() + 7 * token.startswith("下")
        return base + timedelta(days=d)
    if m[2]:
        return base.replace(year=int(m[1] or base.year), month=int(m[2]), day=int(m[3]))
    return base + timedelta(days={"明天": 1, "明早": 1, "明晚": 1, "后天": 2}.get(token, 0))


def _clock(m, text):
    h = number(m[2])
    period = m[1] or ("晚上" if re.search("今晚|明晚", text[: m.start()]) else "")
    if h < 12 and period in ("下午", "晚上", "中午", "傍晚", "晚"):
        h += 12
    if period == "凌晨" and h == 12:
        h = 0
    minute = 30 if m[5] else number(m[3] or m[4] or "0")
    if h > 23 or minute > 59:
        raise ValueError("时刻无效。")
    return f"{h:02d}:{minute:02d}"


def _minutes(m):
    return int((0.5 if m[1] == "半" else number(m[1] or "一")) * {"分钟": 1, "小时": 60, "天": 1440}[m[2]])


def parse(text, now, default=30):
    """Only accept explicit times. Never silently replace an unparsed time by 08:00."""
    text = re.sub(r"https?://[^\s，。；、]+", " ", mask_mail(text))
    text = re.sub(r"每(?=早|晚)", "每天", text)
    text = re.sub(rf"早晚\s*({NUM}\s*(?:[点时](?:半|{NUM}分?)?|[:：]\d\d))", r"早\1、晚\1", text)
    if "早晚" in text:
        raise ValueError("请指定早晚的执行时间，例如每天早八点和晚六点。")
    # Separate day numbers from adjacent hours before parsing 一9点 or 周四八点.
    text = re.sub(r"((?:周|星期|礼拜)[一二三四五六日天1-7])(?=[0-9零一二三四五六七八九十])", r"\1 ", text)
    base = datetime.fromtimestamp(now, ZONE)
    out = {}
    end = re.search(r"(?:持续到|截止到?|截至|直到|运行到|到期日)\s*(" + DATE.pattern + r")", text)
    if end:
        date = _date(DATE.fullmatch(end[1]), base)
        clock = CLOCK.match(text, end.end())
        hm = _clock(clock, text) if clock else "23:59"
        out["until"] = date.replace(
            hour=int(hm[:2]), minute=int(hm[-2:]), second=59, microsecond=0
        ).timestamp()
        text = text[: end.start()] + text[clock.end() if clock else end.end() :]
    interval = INTERVAL.search(text)
    clocks = [_clock(m, text) for m in CLOCK.finditer(text)]
    if re.search(
        r"每天两次|每天\d+次|每日.{1,3}次|每年|每月末|每周一次|每周末|法定|调休|最后一个工作日", text
    ):
        raise ValueError("请给出具体日期或星期和执行时刻。")
    if interval and (interval[2] != "天" or interval[1]):
        if clocks or re.search("工作日|每周|每月", text):
            raise ValueError("间隔和固定时刻请分开设置。")
        out.update(minutes=_minutes(interval))
    elif re.search("每(?:天|日|周|星期|月|个?礼拜)|工作日|周一至周五", text):
        if "每月" in text:
            day = re.search(rf"每月\s*({NUM})\s*[日号]", text)
            if not day:
                raise ValueError("请指定每月哪一天。")
            out["monthdays"] = [number(day[1])]
        elif re.search("每周|每星期|工作日|每个?礼拜|周一至周五", text):
            week = cadence(CLOCK.sub("", text)).get("weekdays", [])
            if not week:
                raise ValueError("请选择具体星期。")
            out["weekdays"] = week
        if not clocks and re.search("早上|上午|下午|晚上|清晨|早晚|中午|夜里|半夜|点钟|时刻", text):
            raise ValueError("请指定执行时刻。")
        out["times"] = clocks or ["08:00"]
    elif delay := DELAY.search(text):
        out["once"] = now + 60 * _minutes(delay)
    elif (day := DATE.search(text)) and clocks:
        if len(clocks) != 1:
            raise ValueError("请指定单次运行的时刻。")
        h, m = map(int, clocks[0].split(":"))
        out["once"] = _date(day, base).replace(hour=h, minute=m, second=0, microsecond=0).timestamp()
    elif clocks or re.search("每隔|每天|定时执行|明早|明晚", text) or DATE.search(text):
        raise ValueError("请补充执行日期和具体时间。")
    else:
        out["minutes"] = default
    return normalize(out, now)


def ddl_target(text, now, schedule):
    """Only a day qualifying DDL is a filter. A task's execution day is independent."""
    text = re.sub(r"https?://[^\s，。；、]+", " ", mask_mail(text))
    # Strip the actual execution date + time (e.g. 明天早八点查后天的DDL).
    text = re.sub("(?:" + DATE.pattern + r")\s*(?:" + CLOCK.pattern + ")", "", text)
    found = []
    for match in DATE.finditer(text):
        left, right = text[: match.start()], text[match.end() :]
        if re.match(
            r"\s*(?:到期|截止|要做|要交)?的?\s*(?:个人|我的)?\s*(?:DDL|待办|日程|截止事项)", right, re.I
        ) or re.search(r"(?:DDL|待办|日程|截止事项)\s*(?:中|里|在|截止于|仅看|只看|仅限)+\s*$", left, re.I):
            found.append(match)
    if not found:
        return ""
    if len(found) > 1:
        raise ValueError("请为每个 DDL 来源指定一个查询日。")
    day = found[0]
    relative = {"今天": "today", "明天": "tomorrow", "后天": "day_after"}
    if not schedule["once"] and day[0] in relative:
        return relative[day[0]]
    return _date(day, datetime.fromtimestamp(now, ZONE)).date().isoformat()
