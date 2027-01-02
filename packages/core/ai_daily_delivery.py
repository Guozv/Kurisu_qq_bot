"""One morning edition per owner. Persist the brief before releasing the detailed forward."""
import asyncio
import hashlib
import json
import time
from contextlib import closing
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from packages.core.model_center import pins
from packages.core.model_center.runtime import Denied, override, track
from packages.core.ai_daily import InvalidIssue, Issue, NoImportantNews, generate
from packages.core.ai_daily_sources import FeedUnavailable, WEEK, collect
from packages.core.search_evidence import canonical_url
from packages.core.personal_delivery import route, state
from packages.core import personal_briefing

FEATURE = "aidaily"
RETRY = 15 * 60
MAX_RESEARCH_ROUNDS = 2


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
    def __init__(self, settings, db, llm, *, clock=time.time, source=collect, fallback_llm=None, llm_getter=None):
        self.settings, self.db, self.llm = settings, db, llm
        self.clock, self.source = clock, source
        self.fallback_llm, self.llm_getter = fallback_llm, llm_getter
        self.zone = ZoneInfo("Asia/Shanghai")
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
        description = getattr(self.source,"description",None)
        if isinstance(description,str):
            lines.append("当前策略 · " + description)
        if issue:
            lines.append(f"最近一期 {issue['day']} · {len(issue['forward']['nodes'])} 条")
            if issue.get("selection"):
                lines.append("选题来源 · " + issue["selection"])
            states = {"sent": "已确认", "pending": "待发送", "sending": "发送中", "uncertain": "回执待确认",
                      "failed": "失败", "cancelled": "已取消", "expired": "已过期"}
            with closing(self.db.connect()) as conn:
                for tag, name in (("brief", "速览"), ("detail", "详细版")):
                    row = conn.execute("SELECT status FROM outbox WHERE dedupe_key=?",
                                       (issue.get("delivery",issue["key"]) + ":" + tag,)).fetchone()
                    status = states.get(row[0], "未知") if row else "未排队"
                    lines.append(f"{name} · {status}")
        else:
            lines.append("尚未生成日报。")
        if job.get("date") == self._now().date().isoformat() and job.get("status"):
            lines.append("本次更新 · " + job["status"])
            if "research_rounds" in job:
                lines.append(f"本日 GPT 检索 · {job['research_rounds']}/{MAX_RESEARCH_ROUNDS} 轮")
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
            cfg = route(conn,self.settings)
            if cfg:
                if (not personal_briefing.enabled(conn,cfg) or issue.day!=stamp or now.hour>=8
                        or state(conn,"morning_news",self.key,{}).get("day")==stamp):
                    return False
                personal_briefing.stage(conn,self.key,issue,previous)
                _save(conn,self.job,{**_get(conn,self.job,{}),"date":stamp,"status":"新闻已就绪，08:00 生成个人早报"})
                return True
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
                                   "forward": forward, "history": history, "receipts": {},
                                   "selection":issue.attribution})
            job = _get(conn,self.job,{})
            job = job if job.get("date") == stamp else {}
            _save(conn, self.job, {**job,"date": stamp, "status": "已生成"})
        return True

    async def tick(self):
        now = self._now()
        if not 7 <= now.hour < 12:
            return "outside"
        day, stamp = now.date(), now.date().isoformat()
        research_ready = getattr(self.source,"research_ready",None)
        with self.db.transaction() as conn:
            if not _enabled(self.settings, conn):
                return "disabled"
            cfg=route(conn,self.settings)
            if cfg:
                if not personal_briefing.enabled(conn,cfg):
                    return "disabled"
                if state(conn,"morning_news",self.key,{}).get("day")==stamp:
                    return "done"
                if now.hour!=7 or now.minute<30 or now.minute>=55:
                    return "outside"
            previous = _get(conn, self.key, {})
            if previous.get("date") == stamp:
                return "done"
            job = _get(conn, self.job, {})
            if job.get("date") == stamp and job.get("next", 0) > now.timestamp():
                return "waiting"
            used = job.get("research_rounds",0) if job.get("date") == stamp else 0
            used = used if type(used) is int and used >= 0 else 0
            allow_research = used < MAX_RESEARCH_ROUNDS
            # One reservation shared across restarts and concurrent workers. It expires
            # after the longest bounded collection and generation attempt.
            revision = job.get("model_revision", 0) if job.get("date") == stamp else pins.current()
            if revision is None:
                revision = pins.freeze(conn, self.settings.bot_qq)
            job = {"date": stamp, "next": now.timestamp() + RETRY, "status": "采集中",
                   "model_revision": revision}
            if isinstance(research_ready,bool):
                job["research_rounds"] = used + int(research_ready and allow_research)
            _save(conn, self.job, job)
        history = [h for h in previous.get("history", []) if h["day"] >= (day - WEEK).isoformat()]
        urls = {url for h in history for url in h["urls"]}
        titles = [title for h in history for title in h["titles"]]

        def allowed():
            with closing(self.db.connect()) as conn:
                return (_enabled(self.settings, conn) and route(conn, self.settings) == cfg
                        and (not cfg or personal_briefing.enabled(conn, cfg)))

        try:
            async with asyncio.timeout(300):
                source_options = {"partial":bool(cfg) or now.hour >= 10,"previous_titles":titles}
                if isinstance(research_ready,bool):
                    source_options["allow_research"] = allow_research and (not cfg or now.minute < 45)
                with pins.pinned(revision):
                    edition = await self.source(day, urls, **source_options)
            if edition.day != day:
                raise FeedUnavailable
            if not edition.stories:
                raise NoImportantNews
            if not allowed():
                return "disabled"
            if cfg and self._now().hour >= 8:
                return "outside"
            writer = self.llm_getter() if self.llm_getter else self.llm
            stats = getattr(self.source,"stats",{})
            fallback_ready = self.fallback_llm is not None and getattr(self.fallback_llm,"configured",True)
            if isinstance(stats,dict) and stats.get("fallback") and fallback_ready:
                writer = self.fallback_llm
            try:
                with pins.pinned(revision):
                    policy = override("daily.write")
                    issue = await generate(writer, edition, titles, allowed=allowed)
            except NoImportantNews:
                raise
            except InvalidIssue:
                # An explicit backup has already been attempted by the router.
                if not fallback_ready:
                    raise
                if policy:
                    if policy.fallback != "original" or policy.provider == "deepseek":
                        raise
                elif writer is self.fallback_llm:
                    raise
                if not allowed():
                    return "disabled"
                with pins.pinned(revision), track(
                    "daily.write", "global", "deepseek", self.settings.llm_model, fallback=True
                ):
                    issue = await generate(self.fallback_llm, edition, titles, attempts=1, original=True)
        except Denied:
            if not allowed():
                return "disabled"
            job["status"] = "模型或权限不可用，等待下一次检查"
        except (FeedUnavailable, TimeoutError):
            job["status"] = "等待当日消息源，上午自动重试"
        except NoImportantNews:
            job["status"] = "暂未发现足够重要的新消息，上午继续检查，不凑数"
        except InvalidIssue:
            job.update(status="生成未通过检查，今日停止重试",
                       next=now.replace(hour=12, minute=0, second=0).timestamp())
        else:
            return "queued" if self.publish(issue) else "skipped"
        with self.db.transaction() as conn:
            if _get(conn, self.key, {}).get("date") != stamp:
                _save(conn, self.job, job)
        return "waiting"
