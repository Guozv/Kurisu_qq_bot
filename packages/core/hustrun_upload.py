"""Explicit end-time parsing for immediate uploads, always confirmed by the user."""

import re
from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")


def parse_end(value, now):
    value = value.strip()
    if not value:
        return None
    try:
        if re.fullmatch(r"\d{2}:\d{2}(?::\d{2})?", value):
            clock = datetime.strptime(value, "%H:%M:%S" if value.count(":") == 2 else "%H:%M")
            stamp = datetime.fromtimestamp(now, TZ).replace(
                hour=clock.hour, minute=clock.minute, second=clock.second, microsecond=0
            )
        elif re.fullmatch(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?", value):
            stamp = datetime.fromisoformat(value).replace(tzinfo=TZ)
        else:
            raise ValueError()
    except ValueError:
        raise ValueError(
            "时间格式：/hustrun 上传 HH:MM[:SS] 或 /hustrun 上传 YYYY-MM-DD HH:MM[:SS]。"
        ) from None
    if stamp.timestamp() > now:
        raise ValueError("运动结束时间不能晚于当前时间；此命令确认后立即上传，不等待未来时刻。")
    if stamp.timestamp() < 0 or not 6 <= stamp.hour < 23:
        raise ValueError("请指定已过去日期中北京时间06:00–22:59内的运动结束时间。")
    return int(stamp.timestamp() * 1000)


def format_end(value):
    return datetime.fromtimestamp(value / 1000, TZ).strftime("%Y-%m-%d %H:%M:%S")
