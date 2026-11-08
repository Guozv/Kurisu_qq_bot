"""Persistent daily random start times; legacy handled-day rows remain compatible."""

import re
from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
SCHEMA = """
CREATE TABLE IF NOT EXISTS hust_random_schedule (
 bot INTEGER, qq INTEGER, day TEXT, config TEXT NOT NULL, revision INTEGER NOT NULL,
 planned_at REAL, window_end REAL NOT NULL, PRIMARY KEY(bot,qq,day)
);
"""


def install(db):
    db.execute_script(SCHEMA)
    with db.transaction() as c:
        columns = {r["name"] for r in c.execute("PRAGMA table_info(hust_jobs)")}
        if "not_after" not in columns:
            c.execute("ALTER TABLE hust_jobs ADD COLUMN not_after REAL")


def parse_window(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"(?:0[6-9]|1\d|2[0-2]):[0-5]\d(?:-(?:0[6-9]|1\d|2[0-2]):[0-5]\d)?", value
    ):
        raise ValueError("请选择北京时间同日06:00–22:59，例如 10:00 或 18:00-20:00。")
    parts = value.split("-")
    minutes = [int(x[:2]) * 60 + int(x[3:]) for x in parts]
    if len(parts) == 2 and minutes[0] >= minutes[1]:
        raise ValueError("随机区间的开始时间必须早于结束时间，暂不支持跨天区间。")
    return minutes[0], minutes[-1], len(parts) == 2


def ensure_plan(c, bot, user, now, randbelow):
    """Caller owns a write transaction; draw only once per day/config/revision."""
    day = now.date().isoformat()
    row = c.execute(
        "SELECT * FROM hust_random_schedule WHERE bot=? AND qq=? AND day=?", (bot, user["qq"], day)
    ).fetchone()
    if row and row["config"] == user["clock"] and row["revision"] == user["revision"]:
        return dict(row)
    low, high, random = parse_window(user["clock"])
    assert random
    next_minute = now.hour * 60 + now.minute + int(bool(now.second or now.microsecond))
    first = max(low, next_minute)
    selected = first + randbelow(high - first + 1) if first <= high else None
    planned = (
        now.replace(hour=selected // 60, minute=selected % 60, second=0, microsecond=0).timestamp()
        if selected is not None
        else None
    )
    end = now.replace(hour=high // 60, minute=high % 60, second=59, microsecond=999999).timestamp()
    c.execute(
        "INSERT INTO hust_random_schedule VALUES(?,?,?,?,?,?,?) ON CONFLICT(bot,qq,day) DO UPDATE SET config=excluded.config,revision=excluded.revision,planned_at=excluded.planned_at,window_end=excluded.window_end",
        (bot, user["qq"], day, user["clock"], user["revision"], planned, end),
    )
    return {"planned_at": planned, "window_end": end, "config": user["clock"], "revision": user["revision"]}


def info(c, bot, user, now):
    _, _, random = parse_window(user["clock"])
    result = {
        "enabled": bool(user["auto"]),
        "mode": "random" if random else "fixed",
        "clock": user["clock"],
        "planned_at": None,
        "today_state": "off" if not user["auto"] else "fixed",
        "timezone": "Asia/Shanghai",
    }
    if not user["auto"] or not random:
        return result
    day = now.date().isoformat()
    row = c.execute(
        "SELECT * FROM hust_random_schedule WHERE bot=? AND qq=? AND day=?", (bot, user["qq"], day)
    ).fetchone()
    matches = bool(row and row["config"] == user["clock"] and row["revision"] == user["revision"])
    if matches:
        result["planned_at"] = row["planned_at"]
    if c.execute(
        "SELECT 1 FROM hust_schedule WHERE bot=? AND qq=? AND day=?", (bot, user["qq"], day)
    ).fetchone():
        job = c.execute(
            "SELECT state FROM hust_jobs WHERE bot=? AND qq=? AND day=? AND source='scheduled' ORDER BY id DESC LIMIT 1",
            (bot, user["qq"], day),
        ).fetchone()
        result["today_state"] = job["state"] if job and job["state"] in {"queued", "running"} else "handled"
    elif matches:
        result["today_state"] = "pending" if row["planned_at"] is not None else "tomorrow"
    else:
        result["today_state"] = "waiting_plan"
    return result


def describe(value):
    if not value["enabled"]:
        return "关闭"
    if value["mode"] == "fixed":
        return value["clock"] + "（北京时间）"
    result = "随机 " + value["clock"] + "（北京时间）"
    if value["planned_at"] is not None:
        result += "；今日计划 " + datetime.fromtimestamp(value["planned_at"], TZ).strftime("%H:%M")
    if value["today_state"] in {"queued", "running"}:
        result += "；今日定时任务" + ("已入队，等待处理" if value["today_state"] == "queued" else "执行中")
    elif value["today_state"] == "handled":
        result += (
            "；今日定时已处理，结果见任务日志"
            if value["planned_at"] is not None
            else "；今日定时已处理，当前设置从明日起执行"
        )
    elif value["today_state"] == "tomorrow":
        result += "；今日无剩余完整分钟，从明日起执行"
    elif value["today_state"] == "waiting_plan":
        result += "；今日计划待生成"
    return result
