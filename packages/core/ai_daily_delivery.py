"""One morning edition per owner. Persist the brief before releasing the detailed forward."""
import asyncio
import hashlib
import json
import time
from contextlib import closing
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from packages.core.ai_daily import InvalidIssue, Issue, generate
from packages.core.ai_daily_sources import FeedUnavailable, WEEK, collect
from packages.core.search_evidence import canonical_url

FEATURE = "aidaily"
RETRY = 12 * 60


def _scope(settings):
    return f"{settings.bot_qq}:{settings.owner_qq}"


def _get(conn, key, default=None, *, namespace=FEATURE):
    row = conn.execute("SELECT value FROM state WHERE namespace=? AND key=?", (namespace, key)).fetchone()
    return json.loads(row[0]) if row else default


def _save(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO state(namespace,key,value) VALUES(?,?,?)",
                 (FEATURE, key, json.dumps(value, ensure_ascii=False)))


def _enabled(settings, conn):
    return bool(settings.bot_qq and settings.owner_qq and settings.bot_qq != settings.owner_qq
                and _get(conn, FEATURE, settings.aidaily_enabled, namespace="features") is True)


def _detail(db, conn, owner, issue, expires, suffix=""):
    return db.enqueue(issue["key"] + ":detail" + suffix, "private", owner,
                      json.dumps(issue["forward"], ensure_ascii=False), expires, conn, message_format="forward")


def allowed(settings, db, row):
    if row["target_kind"] != "private" or row["target_id"] != settings.owner_qq:
        return False
    with closing(db.connect()) as conn:
        issue = _get(conn, _scope(settings))
        if not issue or not _enabled(settings, conn):
            return False
    key = row["dedupe_key"]
    if key == issue["key"] + ":brief":
        return row["message_format"] == "text" and row["body"] == issue["brief"]
    detail = issue["key"] + ":detail"
    return (row["message_format"] == "forward"
            and (key == detail and "brief" in issue["receipts"] or key.startswith(detail + ":request:"))
            and row["body"] == json.dumps(issue["forward"], ensure_ascii=False))


def acknowledged(settings, db, conn, row, message_id):
    """Called in the same transaction as the dispatcher's sent transition."""
    scope = _scope(settings)
    issue = _get(conn, scope)
    if not issue:
        return
    key = row["dedupe_key"]
    if key == issue["key"] + ":brief":
        issue["receipts"]["brief"] = message_id
        if _enabled(settings, conn):
            _detail(db, conn, settings.owner_qq, issue, row["expires_at"])
    elif key == issue["key"] + ":detail":
        issue["receipts"]["detail"] = message_id
    else:
        return
    _save(conn, scope, issue)


class DailyDigest:
    def __init__(self, settings, db, llm, *, clock=time.time, source=collect):
        self.settings, self.db, self.llm = settings, db, llm
        self.clock, self.source = clock, source
        self.zone = ZoneInfo("Asia/Hong_Kong")
        self.key = _scope(settings)
        self.job = self.key + ":job"

    def _now(self):
        return datetime.fromtimestamp(self.clock(), self.zone)

    def latest(self):
        return self.db.get_state(FEATURE, self.key, {})

    def status(self):
        issue = self.latest()
        enabled = self.db.get_state("features", FEATURE, self.settings.aidaily_enabled)
        job = self.db.get_state(FEATURE, self.job, {})
        lines = ["AI 日报 · " + ("已开启，上午更新后发送" if enabled else "已关闭")]
        if issue:
            lines.append(f"最近一期 {issue['day']} · {len(issue['forward']['nodes'])} 条")
            states = {"sent": "已确认", "pending": "待发送", "sending": "发送中", "uncertain": "回执待确认",
                      "failed": "失败", "cancelled": "已取消", "expired": "已过期"}
            with closing(self.db.connect()) as conn:
                for tag, name in (("brief", "速览"), ("detail", "详细版")):
                    row = conn.execute("SELECT status FROM outbox WHERE dedupe_key=?",
                                       (issue["key"] + ":" + tag,)).fetchone()
                    status = states.get(row[0], "未知") if row else "未排队"
                    lines.append(f"{name} · {status}")
        else:
            lines.append("尚未生成日报。")
        if job.get("date") == self._now().date().isoformat() and job.get("status"):
            lines.append("本次更新 · " + job["status"])
        return "\n".join(lines)

    def request_detail(self, message_id):
        with self.db.transaction() as conn:
            issue = _get(conn, self.key)
            if not issue or not _enabled(self.settings, conn):
                return False
            # A redelivered OneBot command has the same ID. Explicit new commands remain possible.
            token = str(message_id if message_id is not None else time.time_ns())
            suffix = ":request:" + hashlib.sha256(token.encode()).hexdigest()[:24]
            _detail(self.db, conn, self.settings.owner_qq, issue, self.clock() + 600, suffix)
            return True

    def publish(self, issue: Issue, *, initial=False):
        """Reserve a complete edition and its two-part delivery. Never hold SQLite while generating."""
        now = self._now()
        day = now.date()
        stamp = day.isoformat()
        if not initial and (not 7 <= now.hour < 12 or issue.day != stamp):
            return False
        if initial and issue.day not in {stamp, (day - timedelta(days=1)).isoformat()}:
            return False
        brief, forward = issue.render()
        with self.db.transaction() as conn:
            previous = _get(conn, self.key, {})
            if (not _enabled(self.settings, conn) or previous.get("date") == stamp
                    or previous.get("day", "") >= issue.day or (initial and previous)):
                return False
            history = [h for h in previous.get("history", []) if h["day"] >= (day - WEEK).isoformat()]
            history.append({"day": issue.day, "urls": [canonical_url(i.url) for i in issue.items],
                            "titles": [i.title for i in issue.items]})
            key = f"{FEATURE}:{self.key}:{issue.day}"
            expires = (now + timedelta(hours=2) if initial else
                       now.replace(hour=12, minute=0, second=0, microsecond=0))
            if not self.db.enqueue(key + ":brief", "private", self.settings.owner_qq, brief,
                                   expires.timestamp(), conn):
                return False
            _save(conn, self.key, {"date": stamp, "day": issue.day, "key": key, "brief": brief,
                                   "forward": forward, "history": history, "receipts": {}})
            _save(conn, self.job, {"date": stamp, "status": "已生成"})
        return True

    async def tick(self):
        now = self._now()
        if not 7 <= now.hour < 12:
            return "outside"
        day, stamp = now.date(), now.date().isoformat()
        with self.db.transaction() as conn:
            if not _enabled(self.settings, conn):
                return "disabled"
            previous = _get(conn, self.key, {})
            if previous.get("date") == stamp:
                return "done"
            job = _get(conn, self.job, {})
            if job.get("date") == stamp and job.get("next", 0) > now.timestamp():
                return "waiting"
            # One reservation shared across restarts and concurrent workers. It expires
            # after the longest bounded collection and generation attempt.
            job = {"date": stamp, "next": now.timestamp() + RETRY, "status": "采集中"}
            _save(conn, self.job, job)
        history = [h for h in previous.get("history", []) if h["day"] >= (day - WEEK).isoformat()]
        urls = {url for h in history for url in h["urls"]}
        titles = [title for h in history for title in h["titles"]]
        try:
            async with asyncio.timeout(90):
                edition = await self.source(day, urls, partial=now.hour >= 10)
            if edition.day != day:
                raise FeedUnavailable
            if (now.hour, now.minute) < (11, 30) and edition.capacity < 12:
                raise FeedUnavailable
            with closing(self.db.connect()) as conn:
                if not _enabled(self.settings, conn):
                    return "disabled"
            issue = await generate(self.llm, edition, titles)
        except (FeedUnavailable, TimeoutError):
            job["status"] = "等待当日消息源，上午自动重试"
        except InvalidIssue:
            job.update(status="生成未通过检查，今日停止重试",
                       next=now.replace(hour=12, minute=0, second=0).timestamp())
        else:
            return "queued" if self.publish(issue) else "skipped"
        with self.db.transaction() as conn:
            if _get(conn, self.key, {}).get("date") != stamp:
                _save(conn, self.job, job)
        return "waiting"
