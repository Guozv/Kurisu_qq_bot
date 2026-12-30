"""Shared reranking for single and concurrent retrieval. Never bypass the relevance gate."""

import re
from datetime import datetime, timedelta

from . import memory_events, memory_lifecycle

HISTORY = re.compile(
    r"曾经|过去|以前|之前|当时|原来|原本|上次|从前|历史|时间线|记录|改过|变化|更改|变更|最早|前几天|最近|昨天|前天|上周|上个?月|几天前|那天|哪天|还记得|当初|那次|取消了吗|历史版本|回顾|回忆|[0-9一二三四五六七八九十]+天前|\bhistory\b",
    re.I,
)
_AGENDA = re.compile(r"安排|活动|时间|何时|哪天|地点|在哪|哪里|几点|聚餐|会议|出发|定了|决定|计划|约的|取消")
_LAST = re.compile(r"上次|最近|上回|刚才|前一次")
_FUTURE = re.compile(r"本周|今天|明天|后天|下周|接下来|下一次|下次|将要")
_DAY_OFFSET = re.compile(r"(?<!\d)(\d{1,3})天前")


def window(query, now):
    """Half-open time window in Beijing, independent of the host's local timezone."""
    today = datetime.fromtimestamp(now, memory_events.ZONE).replace(hour=0, minute=0, second=0, microsecond=0)
    if m := _DAY_OFFSET.search(query):
        start = today - timedelta(days=int(m[1]))
        return start.timestamp(), (start + timedelta(days=1)).timestamp()
    if day := memory_events.day(query, now):
        start = datetime.combine(day, datetime.min.time(), memory_events.ZONE)
        return start.timestamp(), (start + timedelta(days=1)).timestamp()
    if match := re.search(r"(上|下|这|本)周", query):
        start = today + timedelta(days=7 * {"上": -1, "下": 1, "本": 0, "这": 0}[match[1]] - today.weekday())
        return start.timestamp(), (start + timedelta(days=7)).timestamp()
    if re.search("上个?月", query):
        end = today.replace(day=1)
        return (end - timedelta(days=1)).replace(day=1).timestamp(), end.timestamp()
    return None


def in_window(pub, period, query=""):
    if not period:
        return True
    lo, hi = period
    t = (pub.get("event") or {}).get("date")
    # A question about today's schedule must not retrieve tomorrow's event
    # merely because someone announced it today. Discussion dates stay searchable.
    if t and not re.search(r"说过|讨论|聊过|聊了|宣布|通知|提到|发过|约定的|说的|发布", query):
        return lo <= datetime.fromisoformat(t).replace(tzinfo=memory_events.ZONE).timestamp() < hi
    return lo <= pub["end_at"] < hi


def trust(row, now):
    return memory_lifecycle.effective_trust(row, now)


def intent(query, now):
    target = window(query, now)
    agenda = bool(_AGENDA.search(query))
    latest = bool(_LAST.search(query))
    future = bool(_FUTURE.search(query))

    def adjust(pub):
        event = pub.get("event")
        if target and not in_window(pub, target, query):
            return None
        if future and event and event["state"] in {"completed", "expired"}:
            return None
        score = 0.12 if agenda and event else 0.0
        if pub.get("pinned"):
            score += 0.035
        if latest:
            score += 0.15 / (1 + max(0, now - pub["end_at"]) / 86400)
        if pub.get("conflict"):
            score -= 0.04
        if pub.get("origin") in {"reported", "observed", "uncertain", "suggestion"}:
            score -= 0.07
        return score

    return adjust
