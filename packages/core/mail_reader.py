"""Short lived, read-only Gmail requests shared across the owner UI, bot and mail service."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime
import json
import re
import secrets
import time

from packages.core.mail_queue import account_for
from packages.core.personal_briefing import ZONE
from packages.core.personal_delivery import package, preference, route, state

SCHEMA = """
CREATE TABLE IF NOT EXISTS mail_reads(
 id TEXT PRIMARY KEY,bot INTEGER NOT NULL,owner INTEGER NOT NULL,account TEXT NOT NULL,
 nonce TEXT NOT NULL,created REAL NOT NULL,expires REAL NOT NULL,kind TEXT NOT NULL,
 args TEXT NOT NULL,notify INTEGER NOT NULL,status TEXT NOT NULL DEFAULT 'queued',
 lease TEXT NOT NULL DEFAULT '',until_at REAL NOT NULL DEFAULT 0,
 result TEXT NOT NULL DEFAULT '{}',UNIQUE(bot,owner,account,nonce));
CREATE INDEX IF NOT EXISTS mail_read_expiry ON mail_reads(expires);
CREATE INDEX IF NOT EXISTS mail_read_work ON mail_reads(bot,owner,status,created);
"""
SEARCH = re.compile(
    r"^(?:请|麻烦)?(?:帮我|给我)?(?:查找|检索|查询|查一下|搜一下|搜索|搜搜|查|搜)(?:一下)?(?:我的)?(?:Gmail|邮件|邮箱)(?:里的|里|中|关于|有关|[：:\s]+)[：:\s]*([^\r\n]{1,300})$",
    re.I,
)
OPEN = re.compile(r"^(查看|阅读|打开|读)(?:第)?(?:邮件|邮箱)(会话)?\s*#?([0-9a-f]{16})\s*第?(\d{1,2})封?$")
EXPIRE = 3600
NOTICE = "邮件查询已失效或访问权限已变更。"


def current(c, s):
    cfg = route(c, s)
    if (
        not cfg
        or not state(c, "features", "personal_agent", True)
        or not preference(c, cfg["bot"], cfg["owner"], "mail_read")
    ):
        return None
    return cfg["bot"], cfg["owner"], account_for(c, s)


def read(c, s, rid, now=None, *, internal=False):
    scope = current(c, s)
    if not scope:
        return
    row = c.execute(
        "SELECT * FROM mail_reads WHERE bot=? AND owner=? AND account=? AND id=? AND expires>?",
        (*scope, rid, time.time() if now is None else now),
    ).fetchone()
    if row and not internal and row["nonce"].startswith(("patrol:", "preview:", "goal:")):
        return None
    return dict(row) if row else None


def new(s, db, kind, nonce, *, query="", parent="", index=0, notify=False, expected_account=None):
    if not isinstance(kind, str) or kind not in {"search", "open", "thread", "attachment"}:
        raise ValueError("不支持此邮件操作。")
    if (
        not isinstance(nonce, str)
        or nonce.startswith("goal:")
        or not re.fullmatch(r"[a-zA-Z0-9:._-]{6,80}", nonce)
    ):
        raise ValueError("请刷新后重新提交。")
    if kind == "search":
        if (
            not isinstance(query, str)
            or not 1 <= len(query.strip()) <= 300
            or re.search(r"[\x00-\x1f\ud800-\udfff]|\[CQ:|https?://", query, re.I)
        ):
            raise ValueError("请使用 1 到 300 字的搜索词。")
        params = {"query": query.strip()}
    elif type(index) is not int or not 0 <= index < 40 or not isinstance(parent, str):
        raise ValueError("请重新选择原邮件。")
    now = time.time()
    with db.transaction() as c:
        scope = current(c, s)
        if not scope or scope[:2] != (s.bot_qq, s.owner_qq):
            raise ValueError("未启用私人邮件查询。")
        if expected_account is not None and (not expected_account or scope[2] != expected_account):
            raise ValueError(NOTICE)
        prior = c.execute(
            "SELECT id FROM mail_reads WHERE bot=? AND owner=? AND account=? AND nonce=?", (*scope, nonce)
        ).fetchone()
        if prior:
            return prior["id"]
        if (
            c.execute(
                "SELECT count(*) FROM mail_reads WHERE bot=? AND owner=? AND expires>? AND status IN ('queued','running')",
                (*scope[:2], now),
            ).fetchone()[0]
            >= 6
        ):
            raise ValueError("查询队列已满，请稍后再试。")
        if kind != "search":
            row = read(c, s, parent, now)
            if not row or row["status"] != "ready":
                raise ValueError(NOTICE)
            data = json.loads(row["result"])
            if kind == "attachment":
                if row["kind"] != "open" or index >= len(data["files"]):
                    raise ValueError("找不到指定附件。")
                params = {"mid": data["mid"], "file": data["files"][index]}
            else:
                if row["kind"] not in ("search", "thread") or index >= len(data["items"]):
                    raise ValueError("找不到指定邮件。")
                m = data["items"][index]
                params = {"mid": m["mid"], "thread": m["thread"]}
        rid = secrets.token_hex(8)
        c.execute(
            "INSERT INTO mail_reads(id,bot,owner,account,nonce,created,expires,kind,args,notify) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (rid, *scope, nonce, now, now + EXPIRE, kind, json.dumps(params), bool(notify)),
        )
    return rid


def command(s, db, text, mid):
    request = {}
    if found := SEARCH.fullmatch(text):
        kind = "search"
        request = {"query": found.group(1).strip()}
    elif found := OPEN.fullmatch(text):
        kind = "thread" if found[2] else "open"
        request = {"parent": found[3], "index": int(found[4]) - 1}
    else:
        return
    from packages.core.agent_store import offline

    if offline(text):
        return "已按本轮要求跳过 Gmail 查询。"
    task = new(s, db, kind, "qq:" + mid, notify=True, **request)
    return f"正在只读查询 Gmail（#{task}），结果将私聊发回。"


def output(row, *, summary=False):
    item = {k: row[k] for k in ("id", "kind", "created", "expires", "status")}
    if row["kind"] == "search":
        item["query"] = json.loads(row["args"])["query"]
    payload = json.loads(row["result"])
    if row["status"] == "failed":
        item["error"] = payload.get("error")
    if summary or row["status"] != "ready":
        return item
    if row["kind"] in ("search", "thread"):
        item["items"] = [{k: r[k] for k in ("sender", "subject", "stamp")} for r in payload["items"]]
    elif row["kind"] == "open":
        item.update({k: payload[k] for k in ("sender", "subject", "stamp", "text", "url", "truncated")})
        item["files"] = [{"name": f["name"], "size": f["size"]} for f in payload["files"]]
    else:
        item.update(name=payload["name"], document=payload["id"])
    return item


def render(c, s, pkg):
    row = read(c, s, pkg["source"])
    if not row or not row["notify"] or row["status"] not in ("ready", "failed"):
        return False
    data = output(row)
    title = f"Gmail 只读查询 #{row['id']}"
    if "error" in data:
        body = data["error"]
    elif "items" in data:
        lines = [
            f"{i}. {datetime.fromtimestamp(m['stamp'], ZONE):%m-%d %H:%M} {m['subject'][:90]}"
            for i, m in enumerate(data["items"], 1)
        ]
        body = (
            ("\n".join(lines) + f"\n查看邮件 #{row['id']} 1\n查看邮件会话 #{row['id']} 1")
            if lines
            else "没有匹配的邮件。"
        )
    else:
        body = f"{data['subject']}\n{data['sender']}\n{data['text'][:700]}\n{data['url']}\n正文与附件见「邮件中心 → 只读查询」。"
    pkg["brief"] = title + "\n" + body[:3000]
    return True


class Queue:
    def __init__(self, s, db):
        self.settings, self.db = s, db
        db.execute_script(SCHEMA)

    def claim(self):
        now = time.time()
        with closing(self.db.connect()) as c:
            if not c.execute(
                "SELECT 1 FROM mail_reads WHERE expires<=? OR status='queued' OR (status='running' AND until_at<=?) LIMIT 1",
                (now, now),
            ).fetchone():
                return
        with self.db.transaction() as c:
            c.execute("DELETE FROM mail_reads WHERE expires<=?", (now,))
            scope = current(c, self.settings)
            if not scope:
                return
            row = c.execute(
                """SELECT * FROM mail_reads WHERE bot=? AND owner=? AND account=? AND
                (status='queued' OR (status='running' AND until_at<=?)) ORDER BY created LIMIT 1""",
                (*scope, now),
            ).fetchone()
            if not row:
                return
            if re.fullmatch("workflow:[a-f0-9]{10}:[0-9]+:[a-z]+", row["nonce"]):
                from packages.core.workflow_mail import current as active_workflow

                if not active_workflow(c, self.settings, row["nonce"]):
                    c.execute("DELETE FROM mail_reads WHERE id=?", (row["id"],))
                    return
            if row["nonce"].startswith(("patrol:", "preview:")):
                from packages.core.patrol_private import mail_authorized

                if not mail_authorized(c, self.settings, row):
                    c.execute("DELETE FROM mail_reads WHERE id=?", (row["id"],))
                    return
            if row["kind"] == "goal":
                from packages.core.goal_mail import authorized

                if not authorized(c, self.settings, row):
                    c.execute("DELETE FROM mail_reads WHERE id=?", (row["id"],))
                    return
            lease = secrets.token_hex(12)
            c.execute(
                "UPDATE mail_reads SET lease=?,status='running',until_at=? WHERE id=?",
                (lease, now + 120, row["id"]),
            )
            return dict(row, lease=lease)

    def valid(self, c, job):
        if re.fullmatch("workflow:[a-f0-9]{10}:[0-9]+:[a-z]+", job.get("nonce", "")):
            from packages.core.workflow_mail import current as active_workflow

            if not active_workflow(c, self.settings, job["nonce"]):
                return False
        if job.get("nonce", "").startswith(("patrol:", "preview:")):
            from packages.core.patrol_private import mail_authorized

            if not mail_authorized(c, self.settings, job):
                return False
        if job["kind"] == "goal":
            from packages.core.goal_mail import authorized

            if not authorized(c, self.settings, job):
                return False
        current_row = read(c, self.settings, job["id"], internal=True)
        return bool(
            current_row
            and current_row["lease"] == job["lease"]
            and current_row["status"] == "running"
            and current_row["until_at"] > time.time()
        )

    def finish(self, job, data):
        with self.db.transaction() as c:
            if not self.valid(c, job):
                return False
            status = "failed" if "error" in data else "ready"
            c.execute(
                "UPDATE mail_reads SET status=?,lease='',until_at=0,result=? WHERE id=?",
                (status, json.dumps(data, ensure_ascii=False), job["id"]),
            )
            if job["notify"]:
                package(
                    self.settings,
                    self.db,
                    c,
                    key=job["id"],
                    kind="mail_read",
                    title="Gmail 只读查询",
                    source=job["id"],
                    summary="",
                    expires=job["expires"],
                )
        return True
