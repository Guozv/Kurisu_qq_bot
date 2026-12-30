"""Calendar fields derived from supported claims. Store them with the version they describe."""

from __future__ import annotations

import json
import re
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import memory_evidence as evidence

ZONE = ZoneInfo("Asia/Shanghai")
CATEGORIES = frozenset({"event", "decision"})
STATES = ("proposed", "confirmed", "disputed", "cancelled", "completed", "expired")
_SESSION = re.compile(
    r"第[一二三四五六七八九十百零\d]{1,6}(?:届|场|次|轮|期|站)|(?:上|下|本)半场|(?:春|秋)季赛|(?:上午|下午|早|晚)场"
)
_WEEK = re.compile(r"(上上|上|这|本|下下|下)?(?:星期|周|礼拜)([一二三四五六日天])")
_DATE = evidence.CALENDAR_DATE
_RELATIVE = re.compile(r"大后天|前天|昨天|今天|今晚|明天|明早|明晚|后天")
_DAY = {"前天": -2, "昨天": -1, "今天": 0, "今晚": 0, "明天": 1, "明早": 1, "明晚": 1, "后天": 2, "大后天": 3}
_PLACE = re.compile(
    r"(?:地点[是为在：:]?|改在|约在|换到|换成|改到|改为|在|去)([A-Za-z\d\u3400-\u9fff·]{2,24}?(?:广场|咖啡馆|公园|校区|实验室|会议室|教学楼|体育馆|图书馆|大厦|食堂|操场|酒店|餐厅|车站|校门|教室|路口|校区|球场|号厅|大学|礼堂|大门|楼))"
)
_DONE = re.compile(r"已(?:经)?(?:完成|结束|散会|办完|办结)|结束了|散会了")
_CANCEL = re.compile(r"(?<!不)(?<!没)(?<!未)(?<!有)取消|作废|不办了|停办|终止|解散|停课|撤销")
_REVISE = re.compile(r"改(?:成|在|至|为|到|期)|换(?:成|到|为)|更正|调整为|订正|说错|纠正|推迟|延期|以.+为准")
_DATES = {"上上": -2, "上": -1, "这": 0, "本": 0, "下": 1, "下下": 2}


def day(text: str, stamp: float):
    base = datetime.fromtimestamp(stamp, ZONE).date()
    # Never silently infer "next year" from an old month/day in a conversation.
    if match := _DATE.search(text):
        y, m, d = match.groups()
        try:
            return date(int(y) if y else base.year, int(m), int(d))
        except ValueError:
            return None
    if match := _RELATIVE.search(text):
        return base + timedelta(days=_DAY[match[0]])
    if match := _WEEK.search(text):
        period, wd = match.groups()
        delta = "一二三四五六日".index(wd.replace("天", "日")) - base.weekday()
        return base + timedelta(days=delta + 7 * _DATES[period] if period else delta % 7)
    return None


def _last(text):
    return re.split(r"(?:改成|改至|改为|改到|换成|换到|换为|更正为|调整为|以此为准)", text)[-1]


def place(text: str) -> str:
    locations = evidence.values(text)["location"]
    if len(locations) == 1:
        return next(iter(locations))
    match = _PLACE.search(text)
    return match[1] if match else ""


def session(text: str) -> str:
    match = _SESSION.search(text)
    return match[0] if match else ""


def changed(text):
    return bool(_REVISE.search(text) or _CANCEL.search(text) or _DONE.search(text))


def extract(summary, topic, stamp, *, uncertainty="", trusted=False):
    """Only consume text that already passed privacy filtering. No raw utterance is persisted."""
    portion = _last(summary)
    scheduled = day(portion, stamp)
    times = evidence.clock_values(portion)
    # Bare weekdays can describe a recurring practice, especially in old decision records.
    dated = bool(
        _DATE.search(portion)
        or _RELATIVE.search(portion)
        or times
        or re.search(r"[本下这上](?:星期|周|礼拜)", portion)
    )
    if re.search("每周|每星期|每逢", portion):
        scheduled = None
    state = "confirmed"
    if uncertainty == "proposal":
        state = "proposed"
    elif uncertainty:
        state = "disputed"
    elif _CANCEL.search(portion):
        state = "cancelled"
    elif _DONE.search(portion):
        state = "completed"
    return {
        "state": state,
        "date": scheduled.isoformat() if scheduled else "",
        "time": times[-1] if times else "",
        "place": place(portion) or place(summary),
        "session": session(topic + summary),
        "trusted": bool(trusted),
        "dated": dated,
    }


def load(row):
    if "event_json" not in row.keys() or not row["event_json"]:
        return {}
    return json.loads(row["event_json"])


def public(row, status, conflict):
    data = load(row)
    if not data:
        return None
    if status == "invalid":
        state = "expired"
    elif conflict or status == "pending":
        state = "proposed" if data["state"] == "proposed" and not row["parent_id"] else "disputed"
    elif status == "expired":
        state = "completed" if data.get("date") and data["state"] == "confirmed" else "expired"
    else:
        state = data["state"]
    return dict(state=state, **{k: data.get(k, "") for k in ("date", "time", "place", "session")})


def render(event):
    if not event:
        return ""
    label = dict(zip(STATES, ("提议", "已确认", "有分歧", "已取消", "已结束", "已过期"), strict=True))
    return " · ".join(
        x
        for x in (label.get(event["state"]), event["session"], event["date"], event["time"], event["place"])
        if x
    )


def compatible(row, event, correction):
    old = load(row)
    if not old or not event:
        return True
    if old.get("session") and event.get("session") and old["session"] != event["session"]:
        return False
    # Explicitly distinct calendar dates can also be two editions of an activity.
    if (
        not correction
        and old.get("date")
        and event.get("date")
        and old["date"] != event["date"]
        and not old.get("session")
        and not event.get("session")
        and abs((date.fromisoformat(old["date"]) - date.fromisoformat(event["date"])).days) >= 7
    ):
        return False
    return True


def conflict(row, event, summary):
    old = load(row)
    if not event:
        return False
    if old:
        if old.get("state") in {"cancelled", "completed"} and event["state"] != old["state"]:
            return True
        if event["state"] in {"cancelled", "completed"} and event["state"] != old.get("state"):
            return True
        if any(old.get(k) and event.get(k) and old[k] != event[k] for k in ("place", "time", "date")):
            return True
    return evidence.mismatched(row["summary"], summary)


def write(values, event, *, previous=None, replace=False):
    if not event:
        return
    old = load(previous) if previous is not None else {}
    if old:
        event = {**old, **{k: v for k, v in event.items() if v or k == "trusted"}}
    if replace:
        event["revised"] = True
    if event.get("state") in {"confirmed", "cancelled", "completed"} and not values.get("expires_at"):
        if event["date"] and event.get("dated"):
            target = date.fromisoformat(event["date"])
            expiry = datetime.combine(target, datetime.min.time(), ZONE).timestamp() + 86400
            if event["state"] == "cancelled":
                expiry = max(expiry, values["end_at"] + 86400)
            values["expires_at"] = expiry
        elif event["state"] in {"completed", "cancelled"}:
            values["expires_at"] = values["end_at"] + 86400
    values["event_json"] = json.dumps(event, ensure_ascii=False)


def decisions(rows):
    """Suppress stale automatic fragments without editing the human profile or its history."""
    rules = []
    for row in rows:
        data = load(row)
        if not data:
            continue
        if not (
            data.get("revised")
            or row["status"] == "invalid"
            or row["conflict"]
            or data["state"] == "cancelled"
        ):
            continue
        anchors = set()
        for value in (row["topic"], row["event_key"]):
            if len(value.strip()) >= 2:
                anchors.add(value.strip())
                stem = re.sub(r"(?:安排|时间|地点|计划|约定|通知|决定|改期|更正|变更)+$", "", value)
                if len(stem) >= 2:
                    anchors.add(stem)
        if anchors:
            rules.append(
                (tuple(anchors), data, row["summary"], row["status"] == "invalid" or bool(row["conflict"]))
            )
    return rules


def rules(conn, bot, gid, *, now=None):
    if (
        not gid
        or not conn.execute(
            "SELECT 1 FROM pragma_table_info('group_long_term_memories') WHERE name='event_json'"
        ).fetchone()
    ):
        return []
    return decisions(
        conn.execute(
            "SELECT topic,event_key,event_json,summary,status,"
            "(conflict=1 AND (conflict_until IS NULL OR conflict_until>?)) AS conflict FROM group_long_term_memories "
            "WHERE bot=? AND gid=? AND event_json!='' AND parent_id IS NULL "
            "AND (version>1 OR status='invalid' OR conflict=1 OR event_json LIKE '%cancelled%')",
            (time.time() if now is None else now, bot, gid),
        )
    )


def scrub(text, rules):
    if not text or not rules:
        return text

    def stale(part):
        for anchors, data, current, blocked in rules:
            if not any(word in part for word in anchors):
                continue
            if data.get("session") and session(part) and data["session"] != session(part):
                continue
            if blocked:
                return True
            if data.get("state") == "cancelled":
                return not _CANCEL.search(part)
            if part.strip("。； ") in current:
                continue
            if evidence.mismatched(current, part):
                return True
            if place(part) and data.get("place") and place(part) != data["place"]:
                return True
            if evidence.values(part)["weekday"] and data.get("date"):
                wd = "一二三四五六日"[date.fromisoformat(data["date"]).weekday()]
                if wd not in evidence.values(part)["weekday"]:
                    return True
        return False

    return "".join(s for s in re.split(r"(?<=[。；;！!？?\n])", text) if not stale(s)).strip()


def filter_segments(segments, corrections):
    if not corrections:
        return segments
    return [{**s, "text": text} for s in segments if (text := scrub(s["text"], corrections))]
