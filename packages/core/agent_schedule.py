"""Owner scheduling grammar. All wall times are in Asia/Shanghai."""

from datetime import datetime, timedelta
import re
from packages.core.agent_metrics import ZONE

DIGITS = "零一二三四五六七八九"
NUM = r"[0-9零〇一二三四五六七八九十两]{1,5}"
WEEK = "一二三四五六日"
DAYS = r"(?:每周|每星期|每个?礼拜|周|星期)([一二三四五六日天1-7](?:(?:、|和|与|,|，)(?:周|星期)?[一二三四五六日天1-7])*)"
CALENDAR = re.compile(
    r"每日|每天|每个?工作日|工作日|每周|每星期|每个?礼拜|每隔|每小时|每半小时|每月|每年|每\d|每[一二两三四五六七八九十]+(?:分钟|小时|天)"
)


def number(value):
    if value.isdecimal():
        return int(value)
    value = value.replace("两", "二").replace("〇", "零")
    if "十" in value:
        before, _, after = value.partition("十")
        return DIGITS.index(before or "一") * 10 + DIGITS.index(after or "零")
    return int("".join(str(DIGITS.index(c)) for c in value))


def cadence(text):
    """Return canonical schedule fields, resetting stale attributes on a cadence edit."""
    interval = re.search(rf"每(?:隔)?({NUM})?(分钟|小时|天)", text)
    if re.search(r"每周一次|每周末|每月|每年", text) or len(re.findall(rf"{NUM}[:：点时]", text)) > 1:
        raise ValueError("请指定一个执行时刻和具体星期，其他时刻可另建任务。")
    text = re.sub(r"(?:每)?周一(?:至|到|-|~)周?五", "工作日", text)
    if re.search(r"周[一二三四五六日天1-7](?:至|到|-|~)", text):
        raise ValueError("请用顿号列出星期，例如每周二、周四。")
    days = re.search(DAYS, text)
    if re.search("每月|每年|每周末", text):
        raise ValueError("请指定星期几和北京时间，或指定固定间隔。")
    if "每半小时" in text or (interval and (interval[2] != "天" or interval[1])):
        if days or "工作日" in text:
            raise ValueError("请在固定间隔和每周定时中选择一种。")
        minutes = (
            30
            if "每半小时" in text
            else number(interval[1] or "一") * {"分钟": 1, "小时": 60, "天": 1440}[interval[2]]
        )
        if not 5 <= minutes <= 43200:
            raise ValueError("检查间隔应为 5 到 43200 分钟。")
        return dict(minutes=minutes, daily="", weekdays=[])
    if not (days or CALENDAR.search(text)):
        return {}
    week = []
    if "工作日" in text:
        week = list(range(5))
    elif days:
        week = sorted(
            {
                int(v) - 1 if v.isdigit() else WEEK.index(v.replace("天", "日"))
                for v in re.findall("[一二三四五六日天1-7]", days[1])
            }
        )
    body = text[days.end() :] if days else text
    clock = re.search(
        rf"(早晨|早上|上午|下午|晚上|傍晚|中午|凌晨)?\s*({NUM})(?:[:：点时])(?:({NUM})分?|(半))?", body
    )
    if not clock:
        if week or re.search("每日|每天", text):
            return dict(minutes=0, daily="08:00", weekdays=week)
        raise ValueError("请说明检查间隔或具体时间。")
    hour = number(clock[2])
    if clock[1] in ("下午", "晚上", "傍晚", "中午") and hour < 12:
        hour += 12
    if clock[1] == "凌晨" and hour == 12:
        hour = 0
    minute = 30 if clock[4] else number(clock[3] or "0")
    if hour >= 24 or minute >= 60:
        raise ValueError("请检查小时和分钟。")
    return dict(minutes=0, daily=f"{hour:02d}:{minute:02d}", weekdays=week)


def next_time(spec, now, *, initial=False):
    date = datetime.fromtimestamp(now, ZONE)
    if spec.get("daily"):
        h, m = map(int, spec["daily"].split(":"))
        target = date.replace(hour=h, minute=m, second=0, microsecond=0)
        for _ in range(8):
            if target > date and (not spec.get("weekdays") or target.weekday() in spec["weekdays"]):
                return target.timestamp()
            target += timedelta(days=1)
        raise ValueError("未找到有效的执行日。")
    if not initial and spec["minutes"]:
        return now + spec["minutes"] * 60
    return now


def describe_time(spec):
    if not spec["daily"]:
        return f"每 {spec['minutes']} 分钟"
    days = spec.get("weekdays") or []
    prefix = (
        "每天"
        if not days
        else "工作日（周一至周五）"
        if days == list(range(5))
        else "每周" + "、".join(WEEK[d] for d in days)
    )
    return f"{prefix} {spec['daily']}（北京时间）"
