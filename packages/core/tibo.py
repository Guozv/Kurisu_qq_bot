"""Persistent Tibo subscriptions, announcement decisions and deduplicated delivery."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import datetime

from packages.core.model_center import pins
from packages.core.model_center.runtime import identity, override
from packages.core import tibo_archive as archive
from packages.core.tibo_archive import MAX_AGE, BATCH_SIZE
from packages.core.tibo_editor import Deferred, TiboEditor, _account, screen
from packages.core.tibo_facts import prior_events
from packages.core.tibo_sections import LABELS, NAMESPACE, selected
from packages.core.tibo_announcements import (
    BEIJING,
    TiboClassificationUnavailable,
    beijing_stamp,
    classify_posts,
    format_notice,
)
from packages.core.tibo_feed import HANDLE, TiboFeed, TiboPost, TiboSourceUnavailable

FEATURE = "tibo"
log = logging.getLogger(__name__)
SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS tibo_subscriptions (
 group_id INTEGER PRIMARY KEY, created_at REAL NOT NULL, baseline_id TEXT
);
CREATE TABLE IF NOT EXISTS tibo_posts (
 post_id TEXT PRIMARY KEY, published_at REAL NOT NULL, text TEXT NOT NULL,
 quoted_text TEXT NOT NULL DEFAULT '', observed_at REAL NOT NULL,
 decision TEXT NOT NULL DEFAULT '', classified_at REAL, truncated INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS tibo_posts_age ON tibo_posts(published_at);
CREATE TABLE IF NOT EXISTS tibo_deliveries (
 post_id TEXT NOT NULL, group_id INTEGER NOT NULL, body TEXT NOT NULL, queued_at REAL NOT NULL,
 PRIMARY KEY(post_id,group_id)
);
CREATE TABLE IF NOT EXISTS tibo_backfills (
 post_id TEXT NOT NULL, group_id INTEGER NOT NULL, requested_at REAL NOT NULL,
 subscription_created_at REAL NOT NULL, PRIMARY KEY(post_id,group_id)
);
"""
    + archive.SCHEMA
)
_KEY = re.compile(r"tibo:([1-9][0-9]{16,19}):group:([1-9][0-9]{0,18})\Z")


def _state(conn, namespace, key, default):
    row = conn.execute("SELECT value FROM state WHERE namespace=? AND key=?", (namespace, key)).fetchone()
    try:
        return json.loads(row[0]) if row else default
    except (TypeError, ValueError):
        return default


def _enabled(settings, conn):
    return _state(conn, "features", FEATURE, getattr(settings, "tibo_enabled", True)) is True


def _allowed(settings, conn):
    raw = _state(conn, "access", "groups", settings.group_ids)
    return (
        {gid for gid in raw if type(gid) is int and 0 < gid < 2**63}
        if isinstance(raw, (list, tuple))
        else set()
    )


def _eligible(post, subscription):
    baseline = subscription["baseline_id"]
    return (
        baseline is not None
        and int(post.id) > int(baseline)
        and post.published_at >= subscription["created_at"]
    )


def _backfill_eligible(saved):
    requested = saved["requested_at"]
    return bool(
        requested is not None
        and saved["subscription_created_at"] == saved["created_at"]
        and saved["created_at"] <= requested
        and saved["published_at"] <= requested
        and datetime.fromtimestamp(saved["published_at"], BEIJING).date()
        == datetime.fromtimestamp(requested, BEIJING).date()
    )


def _still_selected(conn, group, identifier, saved):
    # The subscription can change while an outbox worker is waiting or retrying.
    section = _state(conn, NAMESPACE, str(group), "all")
    if section == "all":
        return True
    decision = selected(json.loads(saved["decision"]), section)
    if not decision:
        return False
    post = TiboPost(identifier, "", saved["published_at"])
    return format_notice(post, decision) == saved["body"]


def delivery_allowed(settings, db, row):
    try:
        match = _KEY.fullmatch(row["dedupe_key"])
        if match is None or row["target_kind"] != "group" or row["message_format"] != "text":
            return False
        identifier, group = match[1], int(match[2])
        if group != row["target_id"]:
            return False
        with closing(db.connect()) as conn:
            if not _enabled(settings, conn) or group not in _allowed(settings, conn):
                return False
            saved = conn.execute(
                "SELECT d.body,p.published_at,p.decision,s.created_at,s.baseline_id,b.requested_at,b.subscription_created_at "
                "FROM tibo_deliveries d "
                "JOIN tibo_posts p ON p.post_id=d.post_id JOIN tibo_subscriptions s ON s.group_id=d.group_id "
                "LEFT JOIN tibo_backfills b ON b.post_id=d.post_id AND b.group_id=d.group_id "
                "WHERE d.post_id=? AND d.group_id=?",
                (identifier, group),
            ).fetchone()
            return bool(
                saved
                and not archive.is_archived(conn, identifier)
                and saved["body"] == row["body"]
                and _still_selected(conn, group, identifier, saved)
                and (
                    _eligible(TiboPost(identifier, "", saved["published_at"]), saved)
                    or _backfill_eligible(saved)
                )
            )
    except (KeyError, TypeError, ValueError, sqlite3.OperationalError):
        return False


class TiboService:
    def __init__(
        self,
        settings,
        db,
        *,
        llm_getter=None,
        gpt_getter=None,
        metrics_getter=None,
        source=None,
        clock=time.time,
    ):
        self.settings, self.db = settings, db
        self.llm_getter, self.clock = llm_getter, clock
        self.source = source or TiboFeed(settings, clock=clock, known_posts=self._known_posts)
        self.metrics_getter = metrics_getter
        self._standalone = None
        self.editor = (
            TiboEditor(llm_getter, gpt_getter, self._metrics, self.source) if gpt_getter is not None else None
        )
        self.lock = asyncio.Lock()
        db.execute_script(SCHEMA)

    def _known_posts(self):
        with closing(self.db.connect()) as conn:
            return dict(
                conn.execute(
                    "SELECT post_id,published_at FROM tibo_posts WHERE published_at<=? "
                    "ORDER BY published_at DESC LIMIT 1",
                    (self.clock() + 300,),
                )
            )

    async def _fetch(self, now):
        timeline = await self.source.fetch()
        if timeline.stale or timeline.detail_ids is None:
            return timeline, None
        with closing(self.db.connect()) as conn:
            subs = self._subscriptions(conn) if _enabled(self.settings, conn) else []
            prior = _state(conn, FEATURE, "detail_retry", {})
            pending, batch = archive.detail_plan(
                conn, timeline, prior, now, lambda p: any(_eligible(p, s) for s in subs)
            )
        if batch:
            responses = await self.source.details(batch)
            posts = archive.merge_details(timeline.posts, pending, batch, responses, now)
            timeline = replace(timeline, posts=posts)
        return timeline, pending if prior or pending else None

    def _subscriptions(self, conn):
        allowed = _allowed(self.settings, conn)
        return [
            dict(row, section=_state(conn, NAMESPACE, str(row["group_id"]), "all"))
            for row in conn.execute("SELECT * FROM tibo_subscriptions ORDER BY group_id")
            if row["group_id"] in allowed
        ]

    def subscribe(self, groups, *, section=None, conn=None):
        if section is not None and (not isinstance(section, str) or section not in LABELS):
            raise ValueError("请选择重置相关、GPT / Codex 动态或全部公告。")
        groups = list(dict.fromkeys(groups))
        if not groups or any(type(gid) is not int or not 0 < gid < 2**63 for gid in groups):
            raise ValueError("请填写有效的 QQ 群号。")
        with nullcontext(conn) if conn is not None else self.db.transaction() as conn:
            if any(gid not in _allowed(self.settings, conn) for gid in groups):
                raise ValueError("存在未获准的群，请先用 #group allow 群号 加入允许名单。")
            added = sum(
                conn.execute(
                    "INSERT OR IGNORE INTO tibo_subscriptions VALUES(?,?,NULL)", (gid, self.clock())
                ).rowcount
                for gid in groups
            )
            if section is not None:
                conn.executemany(
                    "INSERT OR REPLACE INTO state(namespace,key,value) VALUES(?,?,?)",
                    [(NAMESPACE, str(gid), json.dumps(section)) for gid in groups],
                )
            meta = _state(conn, FEATURE, "poll", {})
            meta["next_poll_at"] = 0
            conn.execute("INSERT OR REPLACE INTO state VALUES(?,?,?)", (FEATURE, "poll", json.dumps(meta)))
        return added

    def unsubscribe_group(self, group_id, conn=None):
        if conn is None:
            with self.db.transaction() as transaction:
                return self.unsubscribe_group(group_id, transaction)
        changed = conn.execute("DELETE FROM tibo_subscriptions WHERE group_id=?", (group_id,)).rowcount
        conn.execute("DELETE FROM state WHERE namespace=? AND key=?", (NAMESPACE, str(group_id)))
        conn.execute("DELETE FROM tibo_backfills WHERE group_id=?", (group_id,))
        conn.execute(
            "UPDATE outbox SET status='cancelled' WHERE status='pending' AND target_kind='group' AND target_id=? AND dedupe_key LIKE 'tibo:%'",
            (group_id,),
        )
        return bool(changed)

    def status(self):
        with closing(self.db.connect()) as conn:
            meta = _state(conn, FEATURE, "poll", {})
            groups = self._subscriptions(conn)
            enabled = _enabled(self.settings, conn)
        return {
            **meta,
            "enabled": enabled,
            "groups": groups,
            "state": "disabled"
            if not enabled
            else "idle"
            if not groups
            else meta.get("state", "awaiting_baseline"),
        }

    def status_text(self):
        status = self.status()
        states = {
            "disabled": "已关闭",
            "idle": "未添加订阅群",
            "awaiting_baseline": "等待首次检查建立基线",
            "ready": "正常监控",
            "source_error": "数据源暂不可用，将自动重试",
            "source_stale": "来源滞后，保留上次收录位置，稍后复查",
            "model_error": "有公告暂未处理完成，可在管理页查看原因",
            "polling": "正在检查",
        }
        groups = status["groups"]
        lines = [
            f"Tibo 推特监控：@{HANDLE}",
            "状态：" + states.get(status["state"], status["state"]),
            f"检查间隔：{int(getattr(self.settings, 'tibo_poll_seconds', 300))} 秒",
            "订阅群："
            + (
                "、".join(
                    str(row["group_id"])
                    + " · "
                    + LABELS[row["section"]]
                    + ("（待建基线）" if row["baseline_id"] is None else "")
                    for row in groups
                )
                or "无"
            ),
        ]
        if status.get("pending"):
            lines.append("等待处理：" + str(status["pending"]) + " 条")
        source = status.get("source")
        if source:
            lines.append(
                "数据源：" + source + ("（备用归档，可能滞后）" if source == "codexreset.live" else "")
            )
        labels = {
            "ok": "可用",
            "stale": "滞后",
            "blocked": "访问受限",
            "invalid": "无法解析",
            "empty": "没有可核验的推文",
            "error": "请求失败",
        }
        for reading in status.get("sources", ()):
            if isinstance(reading, dict) and reading.get("name"):
                lines.append(f"  {reading['name']} · {labels.get(reading.get('status'), '未知')}")

        for key, label in (
            ("last_success_at", "上次成功检查"),
            ("source_latest_at", "本次来源最新推文"),
            ("latest_post_at", "库内最新推文"),
            ("last_queued_at", "上次排入推送"),
            ("last_backfill_at", "上次手动补发"),
        ):
            if status.get(key):
                lines.append(label + "：" + beijing_stamp(status[key]))
        return "\n".join(lines)

    def latest(self):
        with closing(self.db.connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM tibo_posts WHERE decision<>'' ORDER BY published_at DESC LIMIT 80"
            ).fetchall()
        for row in rows:
            decision = json.loads(row["decision"])
            if decision.get("notify"):
                return format_notice(
                    TiboPost(
                        row["post_id"],
                        row["text"],
                        row["published_at"],
                        row["quoted_text"],
                        bool(row["truncated"]),
                    ),
                    decision,
                )
        return "暂时没有新的 Tibo 公告。首次检查只建基线，不补发旧推文。"

    def _update_meta(self, **values):
        with self.db.transaction() as conn:
            meta = _state(conn, FEATURE, "poll", {})
            meta.update(values)
            conn.execute("INSERT OR REPLACE INTO state VALUES(?,?,?)", (FEATURE, "poll", json.dumps(meta)))

    def _metrics(self):
        metrics = self.metrics_getter() if self.metrics_getter else None
        if metrics is not None:
            return metrics
        if self._standalone is None:
            from packages.core.agent_metrics import Metrics

            self._standalone = Metrics(self.settings, self.db)
        return self._standalone

    def _still_allowed(self, post=None, requested=None):
        with closing(self.db.connect()) as conn:
            if not _enabled(self.settings, conn):
                return False
            if post is None:  # Owner-only, non-delivering preview
                return True
            for sub in self._subscriptions(conn):
                if requested is not None:
                    if requested.get(sub["group_id"]) == (sub["created_at"], sub["section"]):
                        return True
                elif _eligible(post, sub):
                    return True
        return False

    async def preview(self, post_id):
        """Explicitly re-read one stored item. No cache, baseline, outbox or delivery writes."""
        if not isinstance(post_id, str) or not re.fullmatch(r"[1-9][0-9]{16,19}", post_id):
            return {"state": "not_found", "reason": "找不到该推文"}
        if not self._still_allowed():
            return {"state": "disabled", "reason": "Tibo 监控已关闭"}
        with closing(self.db.connect()) as conn:
            row = archive.by_id(conn, post_id)
            revision = pins.current()
            if revision is None:
                revision = pins.freeze(conn, self.settings.bot_qq)
        if not row:
            return {"state": "not_found", "reason": "找不到该推文"}
        post = archive.load(row)
        history, recent = archive.recent(self.db, post.published_at)
        context = [p for p in history if int(p.id) < int(post.id)]
        prior = [d for d in recent if int(d["id"]) < int(post.id)]
        try:
            if self.editor:
                vote = {"model": "", "urgent": False, "verdict": "review"}
                with pins.pinned(revision):
                    result = await self.editor.review(
                        post, context, prior_events(prior), vote, self._still_allowed, preview=True
                    )
            else:
                with pins.pinned(revision):
                    result = (await self._standalone_classify([post], context, prior))[post_id]
            if not self._still_allowed():
                return {"state": "disabled", "reason": "监控状态已变化"}
            return {
                "state": "ok" if result["notify"] else "skipped",
                "body": format_notice(post, result) if result["notify"] else "",
                "decision": result,
                "reason": result.get("reason", ""),
            }
        except Deferred as exc:
            return {"state": "unavailable", "reason": exc.reason}
        except TiboClassificationUnavailable:
            return {"state": "unavailable", "reason": "公告分析服务暂不可用"}

    async def _standalone_classify(self, posts, history, recent):
        llm = self.llm_getter() if callable(self.llm_getter) else self.llm_getter
        return await classify_posts(
            llm,
            posts,
            context=tuple(p for p in history if int(p.id) < int(posts[0].id))[-4:],
            recent_announcements=[d for d in recent if d.get("notify") and int(d["id"]) < int(posts[0].id)][
                -5:
            ],
        )

    def _batches(self, conn, rows):
        """Keep posts chronological. Old retries retain the model used for their screening."""
        bot = self.settings.bot_qq
        current = pins.current()
        if current is None:
            current = pins.freeze(conn, bot)
        batches = []
        for row in rows:
            version = (pins.recall(conn, bot, "tibo", row["post_id"])
                       if row["status"] in ("pending", "waiting") else current)
            if not batches or batches[-1][0] != version or len(batches[-1][1]) == BATCH_SIZE:
                batches.append((version, []))
            batches[-1][1].append(row)
        return batches

    async def _analyze(self, rows, *, requested=None, staged=()):
        """Yield one checked decision at a time so a bad item can't roll back good ones."""
        if not rows:
            return
        posts = [archive.load(r) for r in rows]
        history, recent = archive.recent(self.db, max(p.published_at for p in posts))
        recent.extend(staged)
        if not self.editor:
            # Compatibility for embedders of the original single-model interface.
            try:
                decisions = await self._standalone_classify(posts, history, recent)
            except TiboClassificationUnavailable:
                for post in posts:
                    yield post, None, Deferred("公告识别暂不可用"), None
            else:
                for post in posts:
                    yield post, decisions[post.id], None, None
            return
        route = identity("tibo.screen")
        cached = {}
        for row in rows:
            if row["screening"]:
                saved = json.loads(row["screening"])
                if saved.get("route", "") == route:
                    cached[row["post_id"]] = saved
        fresh = [
            p for p in posts if p.id not in cached and not p.truncated and self._still_allowed(p, requested)
        ]
        if fresh:
            prior = prior_events([d for d in recent if int(d["id"]) < int(fresh[0].id)])
            # A selected GPT triage model uses the same background accounting as review.
            def allowed():
                return all(self._still_allowed(p, requested) for p in fresh)

            guard = _account(self._metrics(), allowed, False) if override("tibo.screen") else nullcontext()
            with guard:
                fresh_votes = await screen(self.llm_getter, fresh, history, prior)
            if route:
                for vote in fresh_votes.values():
                    vote["route"] = route
            cached.update(fresh_votes)
        for post in posts:
            vote = cached.get(post.id)
            if not self._still_allowed(post, requested):
                yield post, None, Deferred("订阅已变更"), None
                continue
            prior = prior_events(
                sorted((d for d in recent if int(d["id"]) < int(post.id)), key=lambda d: int(d["id"]))
            )
            try:
                if post.truncated:
                    raise Deferred("原文不完整，等待补全")
                if not vote:
                    policy = override("tibo.screen")
                    raise Deferred("初筛未能完成", needs_review=bool(policy and policy.fallback == "stop"))
                result = await self.editor.review(
                    post,
                    tuple(p for p in history if int(p.id) < int(post.id)),
                    prior,
                    vote,
                    lambda post=post: self._still_allowed(post, requested),
                )
                if result["notify"]:
                    if len(format_notice(post, result)) > 3400:
                        raise Deferred("公告长度超过单条安全上限", result.get("model", ""))
                    recent.append(dict(result, id=post.id, published_at=post.published_at))
            except Deferred as exc:
                yield post, None, exc, vote
            except Exception as exc:
                log.warning("Tibo item could not be reviewed (%s)", type(exc).__name__)
                yield (
                    post,
                    None,
                    Deferred("该条解析异常，等待重试", vote.get("model", "") if vote else ""),
                    vote,
                )
            else:
                yield post, result, None, None

    def _queue(self, conn, post, decision, subs, now, *, requested_at=None):
        if not decision["notify"] or archive.is_archived(conn, post.id):
            return 0
        bodies = {}
        count = 0
        for sub in subs:
            gid = sub["group_id"]
            if requested_at is None and not _eligible(post, sub):
                continue
            if conn.execute(
                "SELECT 1 FROM tibo_deliveries WHERE post_id=? AND group_id=?", (post.id, gid)
            ).fetchone():
                continue
            section = sub["section"]
            if section not in bodies:
                filtered = selected(decision, section)
                bodies[section] = format_notice(post, filtered) if filtered else None
            body = bodies[section]
            if not body:
                continue
            key = f"tibo:{post.id}:group:{gid}"
            expires = now + 7200 if requested_at is not None else min(now + 7200, post.published_at + MAX_AGE)
            if expires <= now or not self.db.enqueue(key, "group", gid, body, expires, conn):
                continue
            conn.execute("INSERT INTO tibo_deliveries VALUES(?,?,?,?)", (post.id, gid, body, now))
            if requested_at is not None:
                conn.execute(
                    "INSERT INTO tibo_backfills VALUES(?,?,?,?)",
                    (post.id, gid, requested_at, sub["created_at"]),
                )
            count += 1
        return count

    async def backfill_today(self, *, groups=None):
        """Explicit, all-or-nothing backfill for the originally selected subscriptions."""
        if groups is not None and (
            not isinstance(groups, (list, tuple))
            or not groups
            or any(type(g) is not int or not 0 < g < 2**63 for g in groups)
        ):
            raise ValueError("补发目标群无效。")
        now = self.clock()
        day = datetime.fromtimestamp(now, BEIJING).date()
        with closing(self.db.connect()) as conn:
            if not _enabled(self.settings, conn):
                return {"state": "disabled"}
            requested = {
                s["group_id"]: (s["created_at"], s["section"])
                for s in self._subscriptions(conn)
                if groups is None or s["group_id"] in groups
            }
        if not requested:
            return {"state": "idle"}
        try:
            async with asyncio.timeout(220), self.lock:
                return await self._backfill(requested, now, day)
        except TimeoutError:
            return {"state": "model_error"}

    async def _backfill(self, requested, now, day):
        def active(conn):
            if datetime.fromtimestamp(self.clock(), BEIJING).date() != day:
                return []
            return [
                s
                for s in self._subscriptions(conn)
                if requested.get(s["group_id"]) == (s["created_at"], s["section"])
            ]

        with closing(self.db.connect()) as conn:
            if not _enabled(self.settings, conn):
                return {"state": "disabled"}
            if not active(conn):
                return {"state": "idle"}
        try:
            timeline, detail_retry = await self._fetch(now)
        except TiboSourceUnavailable:
            return {"state": "source_error"}
        if timeline.stale:
            return {"state": "source_error"}
        valid = [
            p
            for p in timeline.posts
            if 0 < p.published_at <= now and datetime.fromtimestamp(p.published_at, BEIJING).date() == day
        ]
        if not valid:
            return {"state": "ok", "posts": 0, "announcements": 0, "queued": 0, "groups": len(requested)}
        with self.db.transaction() as conn:
            if not _enabled(self.settings, conn):
                return {"state": "disabled"}
            if not active(conn):
                return {"state": "idle"}
            normal = self._subscriptions(conn)
            archive.observe(
                conn,
                valid,
                now,
                lambda post: any(_eligible(post, s) for s in normal),
                detail_retry=detail_retry, bot=self.settings.bot_qq,
            )
            rows = [row for p in valid if (row := archive.by_id(conn, p.id)) and row["status"] != "archived"]
        decisions = {r["post_id"]: json.loads(r["decision"]) for r in rows if r["decision"]}
        with closing(self.db.connect()) as conn:
            batches = self._batches(conn, [r for r in rows if not r["decision"]])
        try:
            async with asyncio.timeout(165):
                staged = []
                for revision, batch in batches:
                    with pins.pinned(revision):
                        async for post, decision, error, _ in self._analyze(batch, requested=requested, staged=staged):
                            if error:
                                return {"state": "model_error"}
                            decisions[post.id] = decision
                            if decision["notify"]:
                                staged.append(dict(decision, id=post.id, published_at=post.published_at))
        except TimeoutError:
            return {"state": "model_error"}
        queued = 0
        with self.db.transaction() as conn:
            if not _enabled(self.settings, conn):
                return {"state": "disabled"}
            subs = active(conn)
            if not subs:
                return {"state": "idle"}
            for row in rows:
                post = archive.load(row)
                current = archive.by_id(conn, post.id)
                if not current or archive.load(current) != post:
                    continue
                decision = json.loads(current["decision"]) if current["decision"] else decisions[post.id]
                archive.finish(conn, post, decision, self.clock())
                pins.forget(conn, self.settings.bot_qq, "tibo", post.id)
                queued += self._queue(conn, post, decision, subs, self.clock(), requested_at=now)
        self._update_meta(
            last_backfill_at=now, last_backfill_day=day.isoformat(), last_backfill_queued=queued
        )
        return {
            "state": "queued" if queued else "ok",
            "posts": len(rows),
            "announcements": sum(1 for d in decisions.values() if d.get("notify")),
            "groups": len(subs),
            "queued": queued,
        }

    async def tick(self, *, force=False):
        try:
            async with asyncio.timeout(220), self.lock:
                return await self._poll(force)
        except TimeoutError:
            return "model_error"

    async def _poll(self, force):
        now = self.clock()
        with closing(self.db.connect()) as conn:
            if not _enabled(self.settings, conn):
                return "disabled"
            if not self._subscriptions(conn):
                return "idle"
            meta = _state(conn, FEATURE, "poll", {})
            latest_stored = (
                conn.execute(
                    "SELECT MAX(published_at) FROM tibo_posts WHERE published_at<=?", (now + 300,)
                ).fetchone()[0]
                or 0
            )
        if not force and meta.get("next_poll_at", 0) > now:
            return "waiting"
        self._update_meta(state="polling", last_attempt_at=now)
        fetch_at = meta.get("next_fetch_at", 0)
        problem = meta.get("source_error", "")
        failures = meta.get("failures", 0)
        posts = ()
        update = {}
        if force or now >= fetch_at or meta.get("next_poll_at") == 0:
            try:
                timeline, detail_retry = await self._fetch(now)
                posts = tuple(p for p in timeline.posts if 0 < p.published_at <= now + 300)
                if not posts:
                    raise TiboSourceUnavailable("empty_timeline", sources=timeline.sources)
            except TiboSourceUnavailable as exc:
                failures += 1
                problem = str(exc)
                fetch_at = now + min(1800, 60 * 2 ** min(failures, 5))
                update.update(source="", source_latest_at=None, sources=exc.sources)
            else:
                newest = max(p.published_at for p in posts)
                update.update(source=timeline.source, source_latest_at=newest, sources=timeline.sources)
                fetch_at = now + getattr(self.settings, "tibo_poll_seconds", 300)
                if (
                    timeline.stale
                    or newest < latest_stored
                    or (timeline.source == "codexreset.live" and newest < now - MAX_AGE)
                ):
                    # A cache or a lagging mirror must neither establish a first
                    # subscription baseline nor advance the last success time.
                    problem = "source_stale"
                    failures += 1
                    posts = ()
                else:
                    failures = 0
                    problem = ""
                    update["last_success_at"] = now
        with self.db.transaction() as conn:
            if not _enabled(self.settings, conn):
                return "disabled"
            subs = self._subscriptions(conn)
            if not subs:
                return "idle"
            archive.resume(conn, now, lambda p: any(_eligible(p, s) for s in subs))
            if posts:
                baseline = max(posts, key=lambda p: int(p.id)).id
                for sub in subs:
                    if sub["baseline_id"] is None:
                        conn.execute(
                            "UPDATE tibo_subscriptions SET baseline_id=? WHERE group_id=? AND baseline_id IS NULL",
                            (baseline, sub["group_id"]),
                        )
                subs = self._subscriptions(conn)
                # Switching providers can expose an entire archive. Existing
                # subscriptions need recent gaps, not another historical import.
                incoming = (
                    p
                    for p in posts
                    if not latest_stored or p.published_at >= now - MAX_AGE or p.published_at > latest_stored
                )
                archive.observe(
                    conn,
                    incoming,
                    now,
                    lambda p: any(_eligible(p, s) for s in subs),
                    detail_retry=detail_retry, bot=self.settings.bot_qq,
                )
            queued = 0
            for row in archive.pending_groups(conn, now):
                queued += self._queue(conn, archive.load(row), json.loads(row["decision"]), subs, now)
            targets = []
            for row in archive.due(conn, now, force):
                post = archive.load(row)
                if any(_eligible(post, s) for s in subs):
                    targets.append(row)
                else:
                    conn.execute(
                        "UPDATE tibo_reviews SET status='baseline',next_attempt=0 WHERE post_id=?",
                        (row["post_id"],),
                    )
            batches = self._batches(conn, targets[:BATCH_SIZE])
        failed = 0
        try:
            async with asyncio.timeout(165):
                for revision, batch in batches:
                    with pins.pinned(revision):
                        async for post, decision, error, vote in self._analyze(batch):
                            stamp = self.clock()
                            with self.db.transaction() as conn:
                                if not _enabled(self.settings, conn):
                                    return "disabled"
                                subs = [s for s in self._subscriptions(conn) if _eligible(post, s)]
                                row = archive.by_id(conn, post.id)
                                if (not row or row["decision"] or not subs or stamp - post.published_at >= MAX_AGE
                                        or row["status"] not in ("pending", "waiting") or archive.load(row) != post):
                                    continue
                                if error:
                                    archive.defer(conn, post, error, vote, stamp)
                                    failed += 1
                                else:
                                    archive.finish(conn, post, decision, stamp)
                                    queued += self._queue(conn, post, decision, subs, stamp)
        except TimeoutError:
            # Completed posts were already committed, the rest remain due.
            failed += 1
        with self.db.transaction() as conn:
            waiting, first = archive.maintenance(conn, self.clock())
            conn.execute(
                "DELETE FROM model_pins WHERE bot=? AND kind='tibo' AND NOT EXISTS "
                "(SELECT 1 FROM tibo_reviews WHERE post_id=model_pins.ident AND status IN ('pending','waiting'))",
                (self.settings.bot_qq,),
            )
            latest = conn.execute(
                "SELECT MAX(published_at) FROM tibo_posts WHERE published_at<=?", (self.clock() + 300,)
            ).fetchone()[0]
        next_poll = min(fetch_at, max(first, self.clock() + 1)) if waiting else fetch_at
        state = (
            ("source_stale" if problem == "source_stale" else "source_error")
            if problem
            else ("model_error" if failed else "ready")
        )
        values = dict(
            state=state,
            latest_post_at=latest,
            **update,
            failures=failures,
            error=problem or ("review_deferred" if failed else None),
            source_error=problem,
            next_fetch_at=fetch_at,
            next_poll_at=next_poll,
            pending=waiting,
        )
        if queued:
            values["last_queued_at"] = self.clock()
        self._update_meta(**values)
        return "queued" if queued else "ok" if state == "ready" else state
