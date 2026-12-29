"""Adaptive boundaries are absolute instants. Calendar operations use Beijing time."""

from datetime import datetime, timedelta

from .agent_metrics import ZONE

WINDOW = 48 * 3600


def morning(now):
    t = datetime.fromtimestamp(now, ZONE)
    eight = t.replace(hour=8, minute=0, second=0, microsecond=0)
    return (eight if eight > t else eight + timedelta(days=1)).timestamp()


def schedule(spec, now, deadlines, *, failures=0):
    slow = spec["normal_minutes"] * 60
    fast = spec["fast_minutes"] * 60
    due = min((d for d in deadlines if d and d > now), default=None)
    interval = slow
    reason = "暂无临近截止事项，按常规间隔巡查"
    if due:
        boundary = due - WINDOW
        if boundary <= now:
            interval, reason = fast, "最近的有效截止已进入 48 小时窗口"
        elif boundary < now + slow:
            # When the boundary is closer than the authorized minimum interval,
            # this check counts as the first fast check. Never poll twice in a burst.
            interval = max(fast, boundary - now)
            reason = (
                "对齐截止前 48 小时窗口" if interval == boundary - now else "已提前进入高频检查，遵守最小间隔"
            )
    if failures:
        interval = min(interval, fast * 2 ** min(failures - 1, 8))
        reason = f"有来源连续 {failures} 次未完成，仅补查缺失部分"
    at = now + interval
    if at >= spec["ends"]:
        return spec["ends"], "目标将先到期，到期时停止，不再请求来源", interval / 60
    return at, reason, interval / 60
