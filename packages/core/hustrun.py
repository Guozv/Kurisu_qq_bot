"""Private, scoped campus-run accounts, expiring capabilities and submission ledger."""

import hashlib
import json
import secrets
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from . import hustrun_schedule as scheduling
from .hustrun_upload import parse_end, format_end

SCHEMA = """
CREATE TABLE IF NOT EXISTS hust_users(bot INTEGER,qq INTEGER,active INTEGER DEFAULT 1,revision INTEGER DEFAULT 1,label TEXT DEFAULT '',account TEXT,masked TEXT DEFAULT '',name TEXT DEFAULT '',route TEXT DEFAULT 'track',distance INTEGER DEFAULT 2050,configured INTEGER DEFAULT 0,token_exp REAL DEFAULT 0,auto INTEGER DEFAULT 0,clock TEXT DEFAULT '10:00',PRIMARY KEY(bot,qq));
CREATE UNIQUE INDEX IF NOT EXISTS hust_account ON hust_users(bot,account) WHERE active=1 AND account IS NOT NULL;
CREATE TABLE IF NOT EXISTS hust_caps(hash TEXT PRIMARY KEY,kind TEXT,bot INTEGER,qq INTEGER,revision INTEGER,payload TEXT,expires REAL);
CREATE TABLE IF NOT EXISTS hust_jobs(id INTEGER PRIMARY KEY,bot INTEGER,qq INTEGER,revision INTEGER,account TEXT,day TEXT,source TEXT,state TEXT DEFAULT 'queued',stage TEXT DEFAULT 'queued',payload TEXT,result TEXT DEFAULT '',created REAL,updated REAL);
CREATE TABLE IF NOT EXISTS hust_schedule(bot INTEGER,qq INTEGER,day TEXT,PRIMARY KEY(bot,qq,day));
CREATE TABLE IF NOT EXISTS hust_web_credentials(bot INTEGER,qq INTEGER,revision INTEGER NOT NULL,password_hash TEXT NOT NULL DEFAULT '',version INTEGER NOT NULL DEFAULT 1,locked INTEGER NOT NULL DEFAULT 1,PRIMARY KEY(bot,qq));
CREATE TABLE IF NOT EXISTS hust_web_failures(bot INTEGER,qq INTEGER,failures INTEGER NOT NULL DEFAULT 0,locked_until REAL NOT NULL DEFAULT 0,updated REAL NOT NULL,PRIMARY KEY(bot,qq));
CREATE TABLE IF NOT EXISTS hust_job_reviews(job_id INTEGER PRIMARY KEY,bot INTEGER NOT NULL,qq INTEGER NOT NULL,revision INTEGER NOT NULL,account TEXT NOT NULL,status TEXT NOT NULL,label TEXT NOT NULL,reason TEXT NOT NULL DEFAULT '',checked_at REAL NOT NULL);
"""
WEST_ROUTE_VERSION = "west-hand-v1"
ROUTES = {"track": "操场", "stadium": "体育场", "hand": "西操手绘路线"}
PENDING_SCHOOL_REVIEW = "提交成功，待学校审核"
TERMINAL = {
    "accepted": PENDING_SCHOOL_REVIEW,
    "invalid": "记录无效",
    "uncertain": "提交结果待确认，请在校园跑应用检查，该运动日期不会再次提交",
    # The main record was accepted. Keep the internal attachment state distinct.
    "sensor_failed": PENDING_SCHOOL_REVIEW,
    "failed": "明确未提交，可重新确认",
    "cancelled": "已取消",
    "queued": "排队中",
    "running": "处理中",
}
HELP = (
    "校园跑命令（仅私聊）：\n#hustrun 登录\n#hustrun 上传 [HH:MM或日期 时间] → #hustrun 确认 确认码\n"
    "#hustrun 路线\n#hustrun 轨迹 任务号\n#hustrun 状态\n#hustrun 日志 [任务号]\n#hustrun 取消 任务号\n#hustrun 自动 on 10:00 或 on 18:00-20:00；off 关闭\n"
    "#hustrun 绑定 邀请码\n#hustrun 解绑\n主人：#hustrun 邀请 [备注]、用户、撤销 QQ号"
)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class HustError(ValueError):
    pass


class HustStore:
    def __init__(self, settings, db, clock=time.time, randbelow=None):
        self.s, self.db, self.clock = settings, db, clock
        self.bot = getattr(settings, "bot_qq", 0)
        db.execute_script(SCHEMA)
        scheduling.install(db)
        with db.transaction() as c:
            if "record_day" not in {r["name"] for r in c.execute("PRAGMA table_info(hust_jobs)")}:
                c.execute("ALTER TABLE hust_jobs ADD COLUMN record_day TEXT")
                for row in c.execute("SELECT id,day,payload FROM hust_jobs").fetchall():
                    payload = json.loads(row['payload'] or '{}')
                    day = datetime.fromtimestamp(payload['end_ms'] / 1000, scheduling.TZ).date().isoformat() if payload.get('end_ms') is not None else row['day']
                    c.execute("UPDATE hust_jobs SET record_day=? WHERE id=?", (day, row['id']))
            index = c.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name='hust_day'").fetchone()
            if index and 'UNIQUE' in index[0].upper():
                c.execute("DROP INDEX hust_day")
            c.execute("CREATE INDEX IF NOT EXISTS hust_day ON hust_jobs(bot,account,day)")
            c.execute("CREATE INDEX IF NOT EXISTS hust_record_day ON hust_jobs(bot,account,record_day,state)")
            if "auth_epoch" not in {r["name"] for r in c.execute("PRAGMA table_info(hust_users)")}:
                c.execute("ALTER TABLE hust_users ADD COLUMN auth_epoch INTEGER NOT NULL DEFAULT 0")
        self.randbelow = randbelow or secrets.randbelow
        if settings.owner_qq:
            with db.transaction() as c:
                c.execute(
                    "INSERT OR IGNORE INTO hust_users(bot,qq,label) VALUES(?,?,?)",
                    (self.bot, settings.owner_qq, "主人"),
                )

    def enabled(self):
        return not self.maintenance() and self.db.get_state("features", "hustrun", getattr(self.s, "hustrun_enabled", True))

    def maintenance(self):
        hold = self.db.get_state("deployment", "hustrun_web_hold", {})
        until = hold.get("until", 0) if isinstance(hold, dict) else 0
        return isinstance(until, (int, float)) and until > self.clock()

    def user(self, qq, conn=None):
        if conn is None:
            c = self.db.connect()
            try:
                return self.user(qq, c)
            finally:
                c.close()
        row = conn.execute(
            "SELECT * FROM hust_users WHERE bot=? AND qq=? AND active=1", (self.bot, qq)
        ).fetchone()
        return dict(row) if row else None

    def require(self, qq, conn=None):
        user = self.user(qq, conn)
        if not self.enabled() or not user:
            raise HustError("校园跑未开启或你尚未绑定，请使用 #hustrun 绑定 邀请码。")
        return user

    def capability(self, kind, qq, payload=None, ttl=600, conn=None):
        if conn is None:
            with self.db.transaction() as c:
                return self.capability(kind, qq, payload, ttl, c)
        token = secrets.token_urlsafe(24)
        user = self.user(qq, conn)
        revision = user["revision"] if user else 0
        conn.execute(
            "INSERT INTO hust_caps VALUES(?,?,?,?,?,?,?)",
            (digest(token), kind, self.bot, qq, revision, json.dumps(payload or {}), self.clock() + ttl),
        )
        return token

    def consume(self, token, kind, c, qq=None, delete=True):
        if not isinstance(token, str) or len(token) > 128:
            raise HustError("凭证无效或已过期。")
        row = c.execute(
            "SELECT * FROM hust_caps WHERE hash=? AND bot=? AND kind=? AND expires>?",
            (digest(token), self.bot, kind, self.clock()),
        ).fetchone()
        if not row or qq is not None and row["qq"] != qq:
            raise HustError("凭证无效或已过期。")
        if kind != "invite":
            user = self.user(row["qq"], c) if kind in {"session", "web_setup"} else self.require(row["qq"], c)
            if not user or user["revision"] != row["revision"]:
                raise HustError("授权已失效。")
        if delete:
            c.execute("DELETE FROM hust_caps WHERE hash=?", (digest(token),))
        return dict(row)

    def exchange(self, token):
        with self.db.transaction() as c:
            row = self.consume(token, "web", c)
            return self.capability("session", row["qq"], {"csrf": secrets.token_urlsafe(24)}, 1800, c)

    def session(self, token, conn=None):
        if conn is None:
            with self.db.transaction() as c:
                return self.session(token, c)
        row = self.consume(token, "session", conn, delete=False)
        payload = json.loads(row["payload"])
        if "web_version" in payload:
            credential = conn.execute("SELECT * FROM hust_web_credentials WHERE bot=? AND qq=?", (self.bot, row["qq"])).fetchone()
            if (not credential or credential["locked"] or credential["revision"] != row["revision"]
                    or credential["version"] != payload["web_version"]):
                raise HustError("网页会话已失效，请重新登录。")
        return row

    def notify(self, c, qq, key, text):
        self.db.enqueue(f"hustrun:{self.bot}:{qq}:{key}", "private", qq, text, self.clock() + 86400, conn=c)

    def notification_allowed(self, row):
        parts = row["dedupe_key"].split(":")
        user = self.user(row["target_id"])
        if len(parts) > 3 and parts[3] == "auth-expired":
            if (
                not user
                or len(parts) != 6
                or parts[4] != str(user["revision"])
                or parts[5] != str(user["auth_epoch"])
                or user["token_exp"] > self.clock()
            ):
                return False
        return (
            len(parts) >= 4
            and parts[0] == "hustrun"
            and parts[1] == str(self.bot)
            and parts[2] == str(row["target_id"])
            and row["target_kind"] == "private"
            and bool(self.user(row["target_id"]))
            and self.enabled()
        )

    def invite(self, owner, label):
        if owner != self.s.owner_qq:
            raise HustError("仅主人可以生成邀请码。")
        return self.capability("invite", owner, {"label": label[:40]}, 86400)

    def bind(self, qq, token):
        with self.db.transaction() as c:
            if self.user(qq, c):
                return "你已绑定。"
            row = self.consume(token, "invite", c)
            c.execute(
                "INSERT INTO hust_users(bot,qq,label) VALUES(?,?,?) ON CONFLICT(bot,qq) DO UPDATE SET active=1,revision=revision+1,account=NULL,configured=0,auto=0,token_exp=0,label=excluded.label",
                (self.bot, qq, json.loads(row["payload"]).get("label", "好友")),
            )
        return "已绑定，请发送 #hustrun 登录。定时上传默认关闭。"

    def revoke(self, qq):
        with self.db.transaction() as c:
            c.execute(
                "UPDATE hust_users SET active=0,auto=0,revision=revision+1,token_exp=0 WHERE bot=? AND qq=?",
                (self.bot, qq),
            )
            c.execute("DELETE FROM hust_caps WHERE bot=? AND qq=?", (self.bot, qq))
            c.execute(
                "UPDATE hust_jobs SET state='cancelled' WHERE bot=? AND qq=? AND state='queued'",
                (self.bot, qq),
            )

    def profile(self, qq, name, route, distance):
        if (
            not isinstance(name, str)
            or not 1 <= len(name.strip()) <= 40
            or route not in ROUTES
            or type(distance) is not int
            or not 2000 <= distance <= 10000
        ):
            raise HustError("请填写姓名、有效路线及 2000–10000 米的距离。")
        with self.db.transaction() as c:
            self.require(qq, c)
            c.execute(
                "UPDATE hust_users SET name=?,route=?,distance=?,configured=1 WHERE bot=? AND qq=?",
                (name.strip(), route, distance, self.bot, qq),
            )

    def login_saved(self, qq, revision, account, masked, expires, *, conn=None, session_token=None):
        if conn is None:
            with self.db.transaction() as c:
                return self.login_saved(qq, revision, account, masked, expires, conn=c, session_token=session_token)
        c = conn
        if session_token is not None and self.session(session_token, c)["qq"] != qq:
            raise HustError("网页会话已失效。")
        user = self.require(qq, c)
        if user["revision"] != revision:
            raise HustError("授权已失效，请重新登录。")
        try:
            c.execute(
                "UPDATE hust_users SET account=?,masked=?,token_exp=?,auth_epoch=auth_epoch+1 WHERE bot=? AND qq=?",
                (account, masked, expires, self.bot, qq),
            )
        except Exception as exc:
            if "UNIQUE" in str(exc):
                raise HustError("该校园账号已绑定其他 QQ，请先解绑。") from None
            raise
        c.execute(
            "UPDATE outbox SET status='cancelled' WHERE dedupe_key LIKE ? AND status='pending'",
            (f"hustrun:{self.bot}:{qq}:auth-expired:%",),
        )

    def invalidate_login(self, snapshot):
        if not self.enabled():
            return False
        with self.db.transaction() as c:
            current = self.user(snapshot["qq"], c)
            if not current or not current["configured"] or not current["account"]:
                return False
            if any(current[k] != snapshot[k] for k in ("revision", "account", "auth_epoch")):
                return False
            c.execute("UPDATE hust_users SET token_exp=0 WHERE bot=? AND qq=?", (self.bot, current["qq"]))
            key = f"hustrun:{self.bot}:{current['qq']}:auth-expired:{current['revision']}:{current['auth_epoch']}"
            return self.db.enqueue(
                key,
                "private",
                current["qq"],
                f"校园跑登录凭据已不可用或到期。请打开 {self.s.hustrun_public_url.rstrip('/')}/sports/，在个人网页重新完成校园认证；QQ离线时也可网页登录。失效期间无法自动上传。",
                conn=c,
            )

    def enqueue(self, qq, source="manual", c=None, *, not_after=None, end_ms=None):
        if c is None:
            with self.db.transaction() as conn:
                return self.enqueue(qq, source, conn, not_after=not_after, end_ms=end_ms)
        user = self.require(qq, c)
        if not user["configured"] or not user["account"] or user["token_exp"] <= self.clock():
            raise HustError("请先网页登录并确认个人参数。")
        if end_ms is not None:
            try:
                parse_end(format_end(end_ms), self.clock())
            except (ValueError, TypeError, OverflowError):
                raise HustError("指定的运动结束时间无效或位于未来。") from None
        payload = {k: user[k] for k in ("name", "route", "distance")}
        if end_ms is not None:
            payload["end_ms"] = end_ms
        day = datetime.fromtimestamp(self.clock(), ZoneInfo("Asia/Shanghai")).date().isoformat()
        record_day = datetime.fromtimestamp(end_ms / 1000, scheduling.TZ).date().isoformat() if end_ms is not None else day
        existing = c.execute("SELECT id FROM hust_jobs WHERE bot=? AND account=? AND COALESCE(record_day,day)=? "
                             "AND state IN ('queued','running','accepted','invalid','uncertain','sensor_failed') LIMIT 1",
                             (self.bot, user['account'], record_day)).fetchone()
        if existing:
            raise HustError(f"运动日期 {record_day} 已有任务 #{existing['id']} 或提交结果待确认，不会重复上传。")
        try:
            cur = c.execute(
                "INSERT INTO hust_jobs(bot,qq,revision,account,day,source,payload,created,updated,not_after,record_day) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    self.bot,
                    qq,
                    user["revision"],
                    user["account"],
                    day,
                    source,
                    json.dumps(payload),
                    self.clock(),
                    self.clock(),
                    not_after,
                    record_day,
                ),
            )
        except Exception as exc:
            if "UNIQUE" in str(exc):
                raise HustError("今天已有任务、已提交或结果待确认，不会重复上传。") from None
            raise
        return cur.lastrowid

    def schedule_info(self, qq, *, allow_disabled=False):
        now = datetime.fromtimestamp(self.clock(), scheduling.TZ)
        with self.db.transaction() as c:
            user = self.user(qq, c) if allow_disabled else self.require(qq, c)
            if not user:
                raise HustError("授权已失效。")
            return scheduling.info(c, self.bot, user, now)

    def schedule(self):
        if not self.enabled():
            return
        now = datetime.fromtimestamp(self.clock(), scheduling.TZ)
        day = now.date().isoformat()
        with self.db.transaction() as c:
            users = c.execute(
                "SELECT * FROM hust_users WHERE bot=? AND active=1 AND auto=1", (self.bot,)
            ).fetchall()
            for user in users:
                if user["token_exp"] <= self.clock():
                    continue
                if c.execute(
                    "SELECT 1 FROM hust_schedule WHERE bot=? AND qq=? AND day=?", (self.bot, user["qq"], day)
                ).fetchone():
                    continue
                low, high, random = scheduling.parse_window(user["clock"])
                deadline = None
                if random:
                    plan = scheduling.ensure_plan(c, self.bot, user, now, self.randbelow)
                    if plan["planned_at"] is None:
                        continue
                    planned = plan["planned_at"]
                    deadline = min(planned + 1800, plan["window_end"])
                else:
                    planned = now.replace(
                        hour=low // 60, minute=low % 60, second=0, microsecond=0
                    ).timestamp()
                lag = now.timestamp() - planned
                if lag < 0:
                    continue
                c.execute(
                    "INSERT OR IGNORE INTO hust_schedule(bot,qq,day) VALUES(?,?,?)",
                    (self.bot, user["qq"], day),
                )
                try:
                    if lag > 1800:
                        raise HustError("今日定时迟到超过三十分钟，已跳过。")
                    if deadline is not None and now.timestamp() > deadline:
                        raise HustError("已错过今日随机开始区间，已跳过。")
                    self.enqueue(user["qq"], "scheduled", c, not_after=deadline)
                except HustError as exc:
                    self.notify(c, user["qq"], f"schedule:{day}", f"校园跑定时 {day}：{exc}")

    def expire_scheduled_jobs(self):
        with self.db.transaction() as c:
            rows = c.execute(
                "SELECT * FROM hust_jobs WHERE bot=? AND source='scheduled' AND state='queued' AND not_after IS NOT NULL AND not_after<?",
                (self.bot, self.clock()),
            ).fetchall()
            for row in rows:
                c.execute(
                    "UPDATE hust_jobs SET state='cancelled',result='已超过随机计划允许的启动时间，已跳过。' WHERE id=? AND state='queued'",
                    (row["id"],),
                )
                if self.user(row["qq"], c):
                    self.notify(
                        c,
                        row["qq"],
                        f"job:{row['id']}:result",
                        f"校园跑任务 #{row['id']} 已超过随机计划允许的启动时间，已跳过。",
                    )

    def configure_auto(self, qq, value):
        values = value.split()
        if not values or len(values) > 2 or values[0] not in {"on", "off", "随机"}:
            raise HustError("用法：#hustrun 自动 on 10:00，或 #hustrun 自动 on 18:00-20:00；关闭用 off。")
        info = self.set_schedule(qq, values[0] != "off", values[1] if len(values) > 1 else None,
                                 require_random=values[0] == "随机")
        return "定时设置：" + scheduling.describe(info) + "。"

    def set_schedule(self, qq, enabled, clock=None, *, require_random=False):
        if type(enabled) is not bool or clock is not None and not isinstance(clock, str):
            raise HustError("请选择有效的定时设置。")
        with self.db.transaction() as c:
            user = self.require(qq, c)
            when = clock if clock is not None else user["clock"]
            try:
                _, _, random = scheduling.parse_window(when)
            except ValueError as exc:
                raise HustError(str(exc)) from None
            if require_random and not random:
                raise HustError("用法：#hustrun 自动 随机 18:00-20:00。")
            on = enabled
            if on and (not user["configured"] or user["token_exp"] <= self.clock()):
                raise HustError("请先网页登录并确认个人参数。")
            changed = bool(user["auto"]) != on or user["clock"] != when
            c.execute(
                "UPDATE hust_users SET auto=?,clock=? WHERE bot=? AND qq=?", (int(on), when, self.bot, qq)
            )
            if changed:
                c.execute(
                    "UPDATE hust_jobs SET state='cancelled',result='定时设置已更改，尚未提交的旧定时任务已取消。' WHERE bot=? AND qq=? AND source='scheduled' AND (state='queued' OR state='running' AND stage NOT IN ('submitting','main_accepted','main_invalid'))",
                    (self.bot, qq),
                )
            user = self.require(qq, c)
            now = datetime.fromtimestamp(self.clock(), scheduling.TZ)
            handled = c.execute(
                "SELECT 1 FROM hust_schedule WHERE bot=? AND qq=? AND day=?",
                (self.bot, qq, now.date().isoformat()),
            ).fetchone()
            if on and random and not handled:
                scheduling.ensure_plan(c, self.bot, user, now, self.randbelow)
            return scheduling.info(c, self.bot, user, now)

    def jobs(self, qq, job_id=None):
        self.require(qq)
        with self.db.transaction() as c:
            rows = c.execute(
                "SELECT id,state,result,created FROM hust_jobs WHERE bot=? AND qq=? AND (? IS NULL OR id=?) ORDER BY id DESC LIMIT 8",
                (self.bot, qq, job_id, job_id),
            ).fetchall()
        return [dict(r) for r in rows]

    def jobs_page(self, qq, page=1):
        if type(page) is not int or page < 1 or page > 100000:
            raise HustError("页码无效。")
        with self.db.transaction() as c:
            if not self.user(qq, c):
                raise HustError("授权已失效。")
            total = c.execute("SELECT count(*) FROM hust_jobs WHERE bot=? AND qq=?", (self.bot, qq)).fetchone()[0]
            rows = c.execute("SELECT id,state,stage,result,created,updated,source,day,record_day FROM hust_jobs WHERE bot=? AND qq=? ORDER BY created DESC,id DESC LIMIT 20 OFFSET ?", (self.bot, qq, (page - 1) * 20)).fetchall()
            jobs = [self._reviewed_job(row, qq, c) for row in rows]
        return {"jobs": jobs, "page": page, "pages": max(1, (total + 19) // 20), "total": total}

    def _reviewed_job(self, row, qq, c):
        job = dict(row)
        review = c.execute("SELECT r.status,r.label,r.reason,r.checked_at FROM hust_job_reviews r "
                           "JOIN hust_jobs j ON j.id=r.job_id AND j.bot=r.bot AND j.qq=r.qq "
                           "AND j.revision=r.revision AND j.account=r.account "
                           "WHERE r.job_id=? AND r.bot=? AND r.qq=?", (job["id"], self.bot, qq)).fetchone()
        job["review"] = dict(review) if review else None
        return job

    def job(self, qq, job_id):
        with self.db.transaction() as c:
            if not self.user(qq, c):
                raise HustError("授权已失效。")
            row = c.execute("SELECT id,state,stage,result,created,updated,source,day,record_day FROM hust_jobs WHERE bot=? AND qq=? AND id=?", (self.bot, qq, job_id)).fetchone()
            return self._reviewed_job(row, qq, c) if row else None

    def preview_upload(self, qq, end="", *, session=None):
        with self.db.transaction() as c:
            if session is not None and self.session(session, c)["qq"] != qq:
                raise HustError("网页会话已失效。")
            user = self.require(qq, c)
            if not user["configured"] or user["token_exp"] <= self.clock():
                raise HustError("请先网页登录并确认个人参数。")
            try:
                end_ms = parse_end(end, self.clock())
            except (ValueError, AttributeError) as exc:
                raise HustError(str(exc)) from None
            snapshot = {k: user[k] for k in ("route", "distance", "name", "account")}
            snapshot["submission_day"] = datetime.fromtimestamp(self.clock(), scheduling.TZ).date().isoformat()
            if end_ms is not None:
                snapshot["end_ms"] = end_ms
            if session is not None:
                snapshot["session_hash"] = digest(session)
            token = self.capability("web_confirm" if session is not None else "confirm", qq, snapshot, 120, c)
            return {"confirmation": token, "account": user["masked"], "submission_day": snapshot["submission_day"],
                    "route": user["route"], "route_label": ROUTES[user["route"]], "distance": user["distance"],
                    "end_time": format_end(end_ms) if end_ms is not None else None, "expires_at": self.clock() + 120}

    def confirm_upload(self, qq, token, *, session=None):
        with self.db.transaction() as c:
            if session is not None and self.session(session, c)["qq"] != qq:
                raise HustError("网页会话已失效。")
            cap = self.consume(token, "web_confirm" if session is not None else "confirm", c, qq)
            payload = json.loads(cap["payload"])
            if session is not None and payload.get("session_hash") != digest(session):
                raise HustError("预览不属于当前网页会话，请重新核对。")
            if payload.get("submission_day") not in (None, datetime.fromtimestamp(self.clock(), scheduling.TZ).date().isoformat()):
                raise HustError("已跨日，请重新发起上传，核对提交日期和运动结束时间。")
            if {k: payload[k] for k in ("route", "distance", "name", "account")} != {
                    k: self.require(qq, c)[k] for k in ("route", "distance", "name", "account")}:
                raise HustError("参数已更改，请重新发起上传。")
            return self.enqueue(qq, c=c, end_ms=payload.get("end_ms"))

    def finish(self, job, state, result=""):
        with self.db.transaction() as c:
            changed = c.execute(
                "UPDATE hust_jobs SET state=?,result=?,updated=? WHERE id=? AND state='running'",
                (state, result[:300], self.clock(), job["id"]),
            ).rowcount
            if changed and self.user(job["qq"], c):
                self.notify(
                    c,
                    job["qq"],
                    f"job:{job['id']}:result",
                    f"校园跑任务 #{job['id']}：{TERMINAL[state]}。" + result[:300],
                )

    def cancel_job(self, qq, job_id):
        with self.db.transaction() as c:
            self.require(qq, c)
            changed = c.execute(
                "UPDATE hust_jobs SET state='cancelled' WHERE id=? AND bot=? AND qq=? AND (state='queued' OR (state='running' AND stage NOT IN ('submitting','main_accepted','main_invalid')))",
                (job_id, self.bot, qq),
            ).rowcount
        return bool(changed)

    def cancel(self, qq, job_id):
        return "已取消。" if self.cancel_job(qq, job_id) else "任务不存在或已进入处理阶段，无法取消。"

    def command(self, qq, argument):
        parts = argument.split(maxsplit=1)
        cmd = parts[0] if parts else "帮助"
        tail = parts[1] if len(parts) > 1 else ""
        if not self.enabled():
            return "校园跑正在更新，请稍后使用。" if self.maintenance() else "校园跑功能已关闭。"
        if cmd == "绑定":
            return self.bind(qq, tail)
        if qq == self.s.owner_qq and cmd == "登录" and not self.user(qq):
            with self.db.transaction() as c:
                c.execute(
                    "UPDATE hust_users SET active=1,account=NULL,configured=0 WHERE bot=? AND qq=?",
                    (self.bot, qq),
                )
        user = self.require(qq)
        if cmd == "登录":
            return (self.s.hustrun_public_url.rstrip("/") + "/sports/#token=" + self.capability("web", qq)
                    + "\n长期入口：" + self.s.hustrun_public_url.rstrip("/") + "/sports/，使用QQ号与独立网页密码登录；首次设置请在个人网页或联系管理员操作。")
        if cmd == "邀请":
            return (
                "邀请码（24小时单次有效）：" + self.invite(qq, tail) + "\n对方私聊发送 #hustrun 绑定 邀请码"
            )
        if cmd == "用户":
            if qq != self.s.owner_qq:
                raise HustError("仅主人可查看用户列表。")
            with self.db.transaction() as c:
                return "\n".join(
                    f"{r['qq']} {r['label']} 定时:{bool(r['auto'])}"
                    for r in c.execute("SELECT * FROM hust_users WHERE bot=? AND active=1", (self.bot,))
                )
        if cmd == "撤销":
            if qq != self.s.owner_qq or not tail.isdigit() or int(tail) == self.s.owner_qq:
                raise HustError("用法：#hustrun 撤销 好友QQ号")
            self.revoke(int(tail))
            return "已撤销授权。"
        if cmd == "解绑":
            return "确认移除凭据和定时：#hustrun 确认解绑 " + self.capability("unbind", qq, ttl=120)
        if cmd == "确认解绑":
            with self.db.transaction() as c:
                self.consume(tail, "unbind", c, qq)
            self.revoke(qq)
            return "已解绑，登录凭据将由后台清理。"
        if cmd == "上传":
            draft = self.preview_upload(qq, tail)
            ending = (f"\n运动结束时间：{draft['end_time']}（北京时间）；确认后立即上传，按运动日期检查已有记录。" if draft["end_time"] else "")
            return (f"账号 {draft['account']}，提交日 {draft['submission_day']}（北京时间），{draft['route_label']}，{draft['distance']}米。"
                    + ending + "\n两分钟内确认：#hustrun 确认 " + draft["confirmation"])
        if cmd == "确认":
            return f"校园跑任务 #{self.confirm_upload(qq, tail)} 已排队。"
        if cmd == "自动":
            return self.configure_auto(qq, tail)
        if cmd == "取消" and tail.isdigit():
            return self.cancel(qq, int(tail))
        if cmd in ("状态", "日志"):
            rows = self.jobs(qq, int(tail) if tail.isdigit() else None)
            text = f"账号：{user['masked'] or '未登录'}；登录态：{'有效' if user['token_exp'] > self.clock() else '需登录'}；定时：{scheduling.describe(self.schedule_info(qq))}\n"
            return text + "路线图：#校园跑 路线；历史轨迹：#校园跑 轨迹 任务号\n" + (
                "\n".join(f"#{r['id']} {TERMINAL[r['state']]} {r['result']}" for r in rows) or "暂无任务。"
            )
        return HELP
