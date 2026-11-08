"""Private, scoped campus-run accounts, expiring capabilities and submission ledger."""

import hashlib
import json
import re
import secrets
import time
from datetime import datetime
from zoneinfo import ZoneInfo

SCHEMA = """
CREATE TABLE IF NOT EXISTS hust_users(bot INTEGER,qq INTEGER,active INTEGER DEFAULT 1,revision INTEGER DEFAULT 1,label TEXT DEFAULT '',account TEXT,masked TEXT DEFAULT '',name TEXT DEFAULT '',route TEXT DEFAULT 'track',distance INTEGER DEFAULT 2050,configured INTEGER DEFAULT 0,token_exp REAL DEFAULT 0,auto INTEGER DEFAULT 0,clock TEXT DEFAULT '10:00',PRIMARY KEY(bot,qq));
CREATE UNIQUE INDEX IF NOT EXISTS hust_account ON hust_users(bot,account) WHERE active=1 AND account IS NOT NULL;
CREATE TABLE IF NOT EXISTS hust_caps(hash TEXT PRIMARY KEY,kind TEXT,bot INTEGER,qq INTEGER,revision INTEGER,payload TEXT,expires REAL);
CREATE TABLE IF NOT EXISTS hust_jobs(id INTEGER PRIMARY KEY,bot INTEGER,qq INTEGER,revision INTEGER,account TEXT,day TEXT,source TEXT,state TEXT DEFAULT 'queued',stage TEXT DEFAULT 'queued',payload TEXT,result TEXT DEFAULT '',created REAL,updated REAL);
CREATE UNIQUE INDEX IF NOT EXISTS hust_day ON hust_jobs(bot,account,day) WHERE state IN ('queued','running','accepted','invalid','uncertain','sensor_failed');
CREATE TABLE IF NOT EXISTS hust_schedule(bot INTEGER,qq INTEGER,day TEXT,PRIMARY KEY(bot,qq,day));
"""
ROUTES = {"track": "操场", "stadium": "体育场", "hand": "手绘路线"}
TERMINAL = {
    "accepted": "提交成功，待学校审核",
    "invalid": "记录无效",
    "uncertain": "提交结果待确认，请在校园跑应用检查，当天不会再次提交",
    "sensor_failed": "主记录成功，传感器补传失败",
    "failed": "明确未提交，可重新确认",
    "cancelled": "已取消",
    "queued": "排队中",
    "running": "处理中",
}
HELP = (
    "校园跑命令（仅私聊）：\n/hustrun 登录\n/hustrun 上传 → /hustrun 确认 确认码\n"
    "/hustrun 状态\n/hustrun 日志 [任务号]\n/hustrun 取消 任务号\n/hustrun 自动 on|off [HH:MM]\n"
    "/hustrun 绑定 邀请码\n/hustrun 解绑\n主人：/hustrun 邀请 [备注]、用户、撤销 QQ号"
)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class HustError(ValueError):
    pass


class HustStore:
    def __init__(self, settings, db, clock=time.time):
        self.s, self.db, self.clock = settings, db, clock
        self.bot = getattr(settings, "bot_qq", 0)
        db.execute_script(SCHEMA)
        if settings.owner_qq:
            with db.transaction() as c:
                c.execute(
                    "INSERT OR IGNORE INTO hust_users(bot,qq,label) VALUES(?,?,?)",
                    (self.bot, settings.owner_qq, "主人"),
                )

    def enabled(self):
        return self.db.get_state("features", "hustrun", getattr(self.s, "hustrun_enabled", True))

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
            raise HustError("校园跑未开启或你尚未绑定，请使用 /hustrun 绑定 邀请码。")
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
            user = self.require(row["qq"], c)
            if user["revision"] != row["revision"]:
                raise HustError("授权已失效。")
        if delete:
            c.execute("DELETE FROM hust_caps WHERE hash=?", (digest(token),))
        return dict(row)

    def exchange(self, token):
        with self.db.transaction() as c:
            row = self.consume(token, "web", c)
            return self.capability("session", row["qq"], {"csrf": secrets.token_urlsafe(24)}, 1800, c)

    def session(self, token):
        with self.db.transaction() as c:
            return self.consume(token, "session", c, delete=False)

    def notify(self, c, qq, key, text):
        self.db.enqueue(f"hustrun:{self.bot}:{qq}:{key}", "private", qq, text, self.clock() + 86400, conn=c)

    def notification_allowed(self, row):
        parts = row["dedupe_key"].split(":")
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
        return "已绑定，请发送 /hustrun 登录。定时上传默认关闭。"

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

    def login_saved(self, qq, revision, account, masked, expires):
        with self.db.transaction() as c:
            user = self.require(qq, c)
            if user["revision"] != revision:
                raise HustError("授权已失效，请重新登录。")
            try:
                c.execute(
                    "UPDATE hust_users SET account=?,masked=?,token_exp=? WHERE bot=? AND qq=?",
                    (account, masked, expires, self.bot, qq),
                )
            except Exception as exc:
                if "UNIQUE" in str(exc):
                    raise HustError("该校园账号已绑定其他 QQ，请先解绑。") from None
                raise

    def enqueue(self, qq, source="manual", c=None):
        if c is None:
            with self.db.transaction() as conn:
                return self.enqueue(qq, source, conn)
        user = self.require(qq, c)
        if not user["configured"] or not user["account"] or user["token_exp"] <= self.clock():
            raise HustError("请先网页登录并确认个人参数。")
        day = datetime.fromtimestamp(self.clock(), ZoneInfo("Asia/Shanghai")).date().isoformat()
        try:
            cur = c.execute(
                "INSERT INTO hust_jobs(bot,qq,revision,account,day,source,payload,created,updated) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    self.bot,
                    qq,
                    user["revision"],
                    user["account"],
                    day,
                    source,
                    json.dumps({k: user[k] for k in ("name", "route", "distance")}),
                    self.clock(),
                    self.clock(),
                ),
            )
        except Exception as exc:
            if "UNIQUE" in str(exc):
                raise HustError("今天已有任务、已提交或结果待确认，不会重复上传。") from None
            raise
        return cur.lastrowid

    def schedule(self):
        now = datetime.fromtimestamp(self.clock(), ZoneInfo("Asia/Shanghai"))
        with self.db.transaction() as c:
            users = c.execute(
                "SELECT * FROM hust_users WHERE bot=? AND active=1 AND auto=1", (self.bot,)
            ).fetchall()
            for u in users:
                hour, minute = map(int, u["clock"].split(":"))
                lag = (now - now.replace(hour=hour, minute=minute, second=0, microsecond=0)).total_seconds()
                if lag < 0:
                    continue
                inserted = c.execute(
                    "INSERT OR IGNORE INTO hust_schedule VALUES(?,?,?)",
                    (self.bot, u["qq"], now.date().isoformat()),
                ).rowcount
                if not inserted:
                    continue
                try:
                    if lag > 1800:
                        raise HustError("今日定时已错过超过三十分钟，已跳过。")
                    self.enqueue(u["qq"], "scheduled", c)
                except HustError as exc:
                    self.notify(c, u["qq"], f"schedule:{now.date()}", str(exc))

    def jobs(self, qq, job_id=None):
        self.require(qq)
        with self.db.transaction() as c:
            rows = c.execute(
                "SELECT id,state,result,created FROM hust_jobs WHERE bot=? AND qq=? AND (? IS NULL OR id=?) ORDER BY id DESC LIMIT 8",
                (self.bot, qq, job_id, job_id),
            ).fetchall()
        return [dict(r) for r in rows]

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

    def cancel(self, qq, job_id):
        with self.db.transaction() as c:
            self.require(qq, c)
            changed = c.execute(
                "UPDATE hust_jobs SET state='cancelled' WHERE id=? AND bot=? AND qq=? AND (state='queued' OR (state='running' AND stage NOT IN ('submitting','main_accepted','main_invalid')))",
                (job_id, self.bot, qq),
            ).rowcount
        return "已取消。" if changed else "任务不存在或已进入处理阶段，无法取消。"

    def command(self, qq, argument):
        parts = argument.split(maxsplit=1)
        cmd = parts[0] if parts else "帮助"
        tail = parts[1] if len(parts) > 1 else ""
        if not self.enabled():
            return "校园跑功能已关闭。"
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
            return self.s.hustrun_public_url.rstrip("/") + "/sports/#token=" + self.capability("web", qq)
        if cmd == "邀请":
            return (
                "邀请码（24小时单次有效）：" + self.invite(qq, tail) + "\n对方私聊发送 /hustrun 绑定 邀请码"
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
                raise HustError("用法：/hustrun 撤销 好友QQ号")
            self.revoke(int(tail))
            return "已撤销授权。"
        if cmd == "解绑":
            return "确认移除凭据和定时：/hustrun 确认解绑 " + self.capability("unbind", qq, ttl=120)
        if cmd == "确认解绑":
            with self.db.transaction() as c:
                self.consume(tail, "unbind", c, qq)
            self.revoke(qq)
            return "已解绑，登录凭据将由后台清理。"
        if cmd == "上传":
            if not user["configured"] or user["token_exp"] <= self.clock():
                raise HustError("请先网页登录并确认个人参数。")
            return (
                f"账号 {user['masked']}，北京时间今天，{ROUTES[user['route']]}，{user['distance']}米。\n两分钟内确认：/hustrun 确认 "
                + self.capability(
                    "confirm", qq, {k: user[k] for k in ("route", "distance", "name", "account")}, 120
                )
            )
        if cmd == "确认":
            with self.db.transaction() as c:
                cap = self.consume(tail, "confirm", c, qq)
                if json.loads(cap["payload"]) != {
                    k: self.require(qq, c)[k] for k in ("route", "distance", "name", "account")
                }:
                    raise HustError("参数已更改，请重新发起上传。")
                job_id = self.enqueue(qq, c=c)
            return f"校园跑任务 #{job_id} 已排队。"
        if cmd == "自动":
            values = tail.split()
            if not values or values[0] not in ("on", "off") or len(values) > 2:
                raise HustError("用法：/hustrun 自动 on|off [HH:MM]")
            when = values[1] if len(values) > 1 else user["clock"]
            if not re.fullmatch(r"(?:0[6-9]|1\d|2[0-2]):[0-5]\d", when):
                raise HustError("请选择北京时间 06:00–22:59。")
            if values[0] == "on" and (not user["configured"] or user["token_exp"] <= self.clock()):
                raise HustError("请先网页登录并确认个人参数。")
            with self.db.transaction() as c:
                c.execute(
                    "UPDATE hust_users SET auto=?,clock=? WHERE bot=? AND qq=?",
                    (int(values[0] == "on"), when, self.bot, qq),
                )
            return f"定时 {values[0]}，北京时间 {when}。"
        if cmd == "取消" and tail.isdigit():
            return self.cancel(qq, int(tail))
        if cmd in ("状态", "日志"):
            rows = self.jobs(qq, int(tail) if tail.isdigit() else None)
            text = f"账号：{user['masked'] or '未登录'}；登录态：{'有效' if user['token_exp'] > self.clock() else '需登录'}；定时：{user['clock'] if user['auto'] else '关闭'}\n"
            return text + (
                "\n".join(f"#{r['id']} {TERMINAL[r['state']]} {r['result']}" for r in rows) or "暂无任务。"
            )
        return HELP
