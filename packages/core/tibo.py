"""Persistent Tibo subscriptions, announcement decisions and deduplicated delivery."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import time
from contextlib import closing

from packages.core.tibo_announcements import (
    TiboClassificationUnavailable, beijing_stamp, classify_posts, format_notice,
)
from packages.core.tibo_feed import HANDLE, TiboFeed, TiboPost, TiboSourceUnavailable

FEATURE = "tibo"
MAX_AGE = 24 * 3600
BATCH_SIZE = 8
SCHEMA = """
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
"""
_KEY = re.compile(r"tibo:([1-9][0-9]{16,19}):group:([1-9][0-9]{0,18})\Z")


def _state(conn, namespace, key, default):
    row = conn.execute("SELECT value FROM state WHERE namespace=? AND key=?", (namespace,key)).fetchone()
    try:
        return json.loads(row[0]) if row else default
    except (TypeError, ValueError):
        return default


def _enabled(settings, conn):
    return _state(conn,"features",FEATURE,getattr(settings,"tibo_enabled",True)) is True


def _allowed(settings, conn):
    raw = _state(conn,"access","groups",settings.group_ids)
    return {gid for gid in raw if type(gid) is int and 0 < gid < 2 ** 63} if isinstance(raw,(list,tuple)) else set()


def _eligible(post, subscription):
    baseline = subscription["baseline_id"]
    return (baseline is not None and int(post.id) > int(baseline)
            and post.published_at >= subscription["created_at"])


def delivery_allowed(settings, db, row):
    try:
        match = _KEY.fullmatch(row["dedupe_key"])
        if match is None or row["target_kind"] != "group" or row["message_format"] != "text":
            return False
        identifier, group = match[1], int(match[2])
        if group != row["target_id"]:
            return False
        with closing(db.connect()) as conn:
            if not _enabled(settings,conn) or group not in _allowed(settings,conn):
                return False
            saved = conn.execute(
                "SELECT d.body,p.published_at,s.created_at,s.baseline_id FROM tibo_deliveries d "
                "JOIN tibo_posts p ON p.post_id=d.post_id JOIN tibo_subscriptions s ON s.group_id=d.group_id "
                "WHERE d.post_id=? AND d.group_id=?", (identifier,group),
            ).fetchone()
            return bool(saved and saved["body"] == row["body"]
                        and _eligible(TiboPost(identifier,"",saved["published_at"]),saved))
    except (KeyError, TypeError, ValueError, sqlite3.OperationalError):
        return False


class TiboService:
    def __init__(self, settings, db, *, llm_getter=None, source=None, clock=time.time):
        self.settings, self.db = settings, db
        self.llm_getter, self.clock = llm_getter, clock
        self.source = source or TiboFeed(settings)
        self.lock = asyncio.Lock()
        db.execute_script(SCHEMA)

    def _subscriptions(self, conn):
        allowed = _allowed(self.settings,conn)
        return [dict(row) for row in conn.execute("SELECT * FROM tibo_subscriptions ORDER BY group_id") if row["group_id"] in allowed]

    def subscribe(self, groups):
        groups = list(dict.fromkeys(groups))
        if not groups or any(type(gid) is not int or not 0 < gid < 2 ** 63 for gid in groups):
            raise ValueError("请填写有效的 QQ 群号。")
        with self.db.transaction() as conn:
            if any(gid not in _allowed(self.settings,conn) for gid in groups):
                raise ValueError("存在未获准的群，请先用 #group allow 群号 加入允许名单。")
            added = sum(conn.execute("INSERT OR IGNORE INTO tibo_subscriptions VALUES(?,?,NULL)", (gid,self.clock())).rowcount for gid in groups)
            meta = _state(conn,FEATURE,"poll",{})
            meta["next_poll_at"] = 0
            conn.execute("INSERT OR REPLACE INTO state VALUES(?,?,?)",(FEATURE,"poll",json.dumps(meta)))
        return added

    def unsubscribe_group(self, group_id, conn=None):
        if conn is None:
            with self.db.transaction() as transaction:
                return self.unsubscribe_group(group_id,transaction)
        changed = conn.execute("DELETE FROM tibo_subscriptions WHERE group_id=?",(group_id,)).rowcount
        conn.execute("UPDATE outbox SET status='cancelled' WHERE status='pending' AND target_kind='group' AND target_id=? AND dedupe_key LIKE 'tibo:%'",(group_id,))
        return bool(changed)

    def status(self):
        with closing(self.db.connect()) as conn:
            meta = _state(conn,FEATURE,"poll",{})
            groups = self._subscriptions(conn)
            enabled = _enabled(self.settings,conn)
        return {**meta,"enabled":enabled,"groups":groups,
                "state":"disabled" if not enabled else "idle" if not groups else meta.get("state","awaiting_baseline")}

    def status_text(self):
        status = self.status()
        states = {"disabled":"已关闭","idle":"未添加订阅群","awaiting_baseline":"等待首次检查建立基线",
                  "ready":"正常监控","source_error":"数据源暂不可用，将自动重试",
                  "model_error":"公告识别暂不可用，将自动重试","polling":"正在检查"}
        groups = status["groups"]
        lines = [f"Tibo 推特监控：@{HANDLE}","状态："+states.get(status["state"],status["state"]),
                 f"检查间隔：{int(getattr(self.settings,'tibo_poll_seconds',300))} 秒",
                 "订阅群："+("、".join(str(row["group_id"])+("（待建基线）" if row["baseline_id"] is None else "") for row in groups) or "无")]
        source = status.get("source")
        if source:
            lines.append("数据源："+source+("（备用归档，可能滞后）" if source == "codexreset.live" else "（公开 RSS）"))
        for key,label in (("last_success_at","上次成功检查"),("latest_post_at","数据源最新推文"),("last_queued_at","上次排入推送")):
            if status.get(key):
                lines.append(label+"："+beijing_stamp(status[key]))
        return "\n".join(lines)

    def latest(self):
        with closing(self.db.connect()) as conn:
            rows = conn.execute("SELECT * FROM tibo_posts WHERE decision<>'' ORDER BY published_at DESC LIMIT 80").fetchall()
        for row in rows:
            decision = json.loads(row["decision"])
            if decision.get("notify"):
                return format_notice(TiboPost(row["post_id"],row["text"],row["published_at"],row["quoted_text"],bool(row["truncated"])),decision)
        return "还没有识别到新的重置或功能上线公告。首次检查只建基线，不补发旧推文。"

    def _update_meta(self, **values):
        with self.db.transaction() as conn:
            meta = _state(conn,FEATURE,"poll",{})
            meta.update(values)
            conn.execute("INSERT OR REPLACE INTO state VALUES(?,?,?)",(FEATURE,"poll",json.dumps(meta)))

    async def tick(self, *, force=False):
        async with self.lock:
            now = self.clock()
            with closing(self.db.connect()) as conn:
                if not _enabled(self.settings,conn):
                    return "disabled"
                subscriptions = self._subscriptions(conn)
                if not subscriptions:
                    return "idle"
                meta = _state(conn,FEATURE,"poll",{})
            if not force and meta.get("next_poll_at",0) > now:
                return "waiting"
            self._update_meta(state="polling",last_attempt_at=now)
            try:
                timeline = await self.source.fetch()
                posts = tuple(post for post in timeline.posts if 0 < post.published_at <= now + 300)
                if not posts:
                    raise TiboSourceUnavailable("empty_timeline")
            except TiboSourceUnavailable as exc:
                failures = int(meta.get("failures",0)) + 1
                self._update_meta(state="source_error",error=str(exc),failures=failures,
                                  next_poll_at=now+min(1800,60 * 2 ** min(failures,5)))
                return "source_error"

            baseline = str(max(int(post.id) for post in posts))
            with self.db.transaction() as conn:
                if not _enabled(self.settings,conn):
                    return "disabled"
                for post in posts:
                    conn.execute("INSERT OR IGNORE INTO tibo_posts(post_id,published_at,text,quoted_text,observed_at,truncated) VALUES(?,?,?,?,?,?)",
                                 (post.id,post.published_at,post.text,post.quoted_text,now,int(post.truncated)))
                for sub in self._subscriptions(conn):
                    if sub["baseline_id"] is None:
                        conn.execute("UPDATE tibo_subscriptions SET baseline_id=? WHERE group_id=? AND baseline_id IS NULL",(baseline,sub["group_id"]))
                subscriptions = self._subscriptions(conn)
                rows = conn.execute("SELECT * FROM tibo_posts WHERE decision='' AND published_at>=? AND published_at<=? ORDER BY published_at,post_id",
                                    (now-MAX_AGE,now+300)).fetchall()
                candidates = [TiboPost(row["post_id"],row["text"],row["published_at"],row["quoted_text"],bool(row["truncated"])) for row in rows]
                targets = [post for post in candidates if any(_eligible(post,sub) for sub in subscriptions)][:BATCH_SIZE]
                recent_rows = conn.execute("SELECT post_id,decision FROM tibo_posts WHERE decision<>'' ORDER BY published_at DESC LIMIT 40").fetchall()
            self._update_meta(last_success_at=now,source=timeline.source,failures=0,latest_post_at=max(post.published_at for post in posts))
            if targets:
                prior = [{"id":row["post_id"],**json.loads(row["decision"])} for row in reversed(recent_rows) if json.loads(row["decision"]).get("notify")][-5:]
                context = tuple(post for post in posts if post.published_at < targets[0].published_at)[-4:]
                llm = self.llm_getter() if callable(self.llm_getter) else self.llm_getter
                try:
                    decisions = await classify_posts(llm,targets,context=context,recent_announcements=prior)
                except TiboClassificationUnavailable as exc:
                    self._update_meta(state="model_error",error=str(exc),next_poll_at=now+120)
                    return "model_error"
                with self.db.transaction() as conn:
                    if not _enabled(self.settings,conn):
                        return "disabled"
                    for identifier,decision in decisions.items():
                        conn.execute("UPDATE tibo_posts SET decision=?,classified_at=? WHERE post_id=? AND decision=''",
                                     (json.dumps(decision,ensure_ascii=False),now,identifier))

            queued = 0
            with self.db.transaction() as conn:
                if not _enabled(self.settings,conn):
                    return "disabled"
                subscriptions = self._subscriptions(conn)
                for row in conn.execute("SELECT * FROM tibo_posts WHERE decision<>'' AND published_at>=? ORDER BY published_at",(now-MAX_AGE,)).fetchall():
                    decision = json.loads(row["decision"])
                    if not decision.get("notify"):
                        continue
                    post = TiboPost(row["post_id"],row["text"],row["published_at"],row["quoted_text"],bool(row["truncated"]))
                    body = format_notice(post,decision)
                    for sub in subscriptions:
                        if not _eligible(post,sub):
                            continue
                        gid = sub["group_id"]
                        if conn.execute("INSERT OR IGNORE INTO tibo_deliveries VALUES(?,?,?,?)",(post.id,gid,body,now)).rowcount:
                            self.db.enqueue(f"tibo:{post.id}:group:{gid}","group",gid,body,now+2*3600,conn)
                            queued += 1
                conn.execute("DELETE FROM tibo_posts WHERE published_at<?",(now-90*86400,))
                conn.execute("DELETE FROM tibo_deliveries WHERE queued_at<?",(now-90*86400,))
            values = {"state":"ready","failures":0,"error":None,
                      "next_poll_at":now+getattr(self.settings,"tibo_poll_seconds",300)}
            if queued:
                values["last_queued_at"] = now
            self._update_meta(**values)
            return "queued" if queued else "ok"
