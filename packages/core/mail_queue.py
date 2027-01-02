"""Durable owner-only Gmail handoff. Only the Gmail service can read mailbox credentials."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
import time
from contextlib import closing
from contextvars import ContextVar
from datetime import datetime

from packages.core.model_center import pins
from packages.core.personal_delivery import excerpt, package, preference, route, state, put
from packages.core.personal_briefing import ZONE
from packages.core.mail_evidence import changed, context_match, evidence
from services.ddl_reminder import ReminderService

SCHEMA = """
CREATE TABLE IF NOT EXISTS personal_mail(
 id TEXT PRIMARY KEY,bot INTEGER NOT NULL,owner INTEGER NOT NULL,account TEXT NOT NULL,mid TEXT NOT NULL,
 gemini INTEGER NOT NULL, rule_since REAL NOT NULL, sender TEXT NOT NULL,subject TEXT NOT NULL,
 stamp REAL NOT NULL,body TEXT NOT NULL,images TEXT NOT NULL,notes TEXT NOT NULL,
 status TEXT NOT NULL,lease TEXT NOT NULL DEFAULT '',until_at REAL NOT NULL DEFAULT 0,
 summary TEXT NOT NULL DEFAULT '',token TEXT NOT NULL DEFAULT '',
 UNIQUE(bot,owner,account,mid));
CREATE INDEX IF NOT EXISTS mail_work ON personal_mail(bot,owner,status,stamp);
CREATE TABLE IF NOT EXISTS personal_mail_drafts(
 id TEXT PRIMARY KEY,mail TEXT NOT NULL REFERENCES personal_mail(id) ON DELETE CASCADE,
 title TEXT NOT NULL,due REAL NOT NULL,status TEXT NOT NULL,reminder INTEGER,revision INTEGER,
 UNIQUE(mail,title,due));
CREATE INDEX IF NOT EXISTS mail_proposals ON personal_mail_drafts(status,mail);
CREATE TABLE IF NOT EXISTS personal_mail_threads(
 mail TEXT PRIMARY KEY REFERENCES personal_mail(id) ON DELETE CASCADE,thread TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS personal_draft_evidence(
 draft TEXT PRIMARY KEY REFERENCES personal_mail_drafts(id) ON DELETE CASCADE,project TEXT NOT NULL,
 begin INTEGER NOT NULL,stop INTEGER NOT NULL,old_due REAL);

"""


_ACTIVE_MAIL = ContextVar("personal_mail_work", default=None)


def can_process():
    binding = _ACTIVE_MAIL.get()
    if binding is None:
        return True
    db, s, key, lease = binding
    with closing(db.connect()) as c:
        c.execute("BEGIN")
        return bool(
            c.execute(
                "SELECT 1 FROM personal_mail WHERE id=? AND lease=? AND status='running' AND until_at>?",
                (key, lease, time.time()),
            ).fetchone()
            and available(c, s, key)
            and preference(c, s.bot_qq, s.owner_qq, "mail_analysis")
        )


def bind_account(db, settings, identity):
    """An observed rebind immediately fences the former account, including queued work."""
    with db.transaction() as c:
        cfg = route(c, settings)
        if not cfg:
            return
        incoming = identity[:24]
        prior = state(c, "personal_mailbox", cfg["owner"], {})
        if prior.get("account") != incoming or prior.get("bot") != cfg["bot"]:
            put(c, "personal_mailbox", cfg["owner"], {"bot": cfg["bot"], "account": incoming})
            if c.execute("SELECT 1 FROM sqlite_master WHERE name='mail_reads'").fetchone():
                c.execute(
                    "DELETE FROM mail_reads WHERE owner=? AND (bot!=? OR account!=?)",
                    (cfg["owner"], cfg["bot"], incoming),
                )


def account_for(c, settings):
    current = state(c, "personal_mailbox", settings.owner_qq, {})
    cfg = route(c, settings)
    if current.get("bot") == cfg.get("bot"):
        return current.get("account", "")
    return ""


def _hash(*items):
    return hashlib.sha256(json.dumps(items).encode()).hexdigest()


def capture(
    c,
    settings,
    account,
    mid,
    sender,
    subject,
    stamp,
    body,
    *,
    gemini=False,
    images=(),
    notes=(),
    rule_since=0,
    thread="",
):
    cfg = route(c, settings)
    if not cfg:
        return False
    account = account[:24]
    if not account_for(c, settings):
        put(c, "personal_mailbox", cfg["owner"], {"bot": cfg["bot"], "account": account})
    if account != account_for(c, settings):
        return False
    key = _hash(cfg["bot"], cfg["owner"], account, mid)
    inserted = c.execute(
        "INSERT OR IGNORE INTO personal_mail(id,bot,owner,account,mid,gemini,rule_since,sender,subject,stamp,body,images,notes,status) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'queued')",
        (
            key,
            cfg["bot"],
            cfg["owner"],
            account,
            mid,
            int(gemini),
            rule_since,
            sender,
            subject,
            stamp,
            body,
            json.dumps(list(images)),
            json.dumps(list(notes), ensure_ascii=False),
        ),
    )
    if inserted.rowcount:
        pins.remember(c, cfg["bot"], "mail", key)
    if isinstance(thread, str) and thread:
        c.execute("INSERT OR IGNORE INTO personal_mail_threads VALUES(?,?)", (key, _hash(account, thread)))
    return key


def available(c, settings, key):
    record = c.execute(
        "SELECT * FROM personal_mail WHERE id=? AND bot=? AND owner=?",
        (key, settings.bot_qq, settings.owner_qq),
    ).fetchone()
    if not record or record["status"] == "cancelled" or not route(c, settings):
        return False
    if record["account"] != account_for(c, settings):
        return False
    rule = state(c, "gemini_mail", record["owner"], {})
    from email.utils import parseaddr

    matches = bool(
        rule.get("sender")
        and parseaddr(record["sender"])[1].lower() == rule["sender"]
        and record["subject"].startswith(rule.get("prefix", "[Gemini通知]"))
    )
    if record["gemini"]:
        account = state(c, "gemini_mail_account", record["owner"], "")
        return (
            bool(rule.get("enabled"))
            and matches
            and rule.get("since", 0) == record["rule_since"]
            and account[:24] == record["account"]
        )
    return bool(not matches and state(c, "features", "gmail", settings.gmail_enabled))


def _title_key(name):
    return re.sub(r"\s+", "", name).casefold()


def _propose(c, service, row, drafts, now):
    """A changed deadline becomes a *new* approval. A previous vote is never transferred."""
    if not isinstance(drafts, list):
        return 0
    count = 0
    origin = c.execute("SELECT thread FROM personal_mail_threads WHERE mail=?", (row["id"],)).fetchone()
    thread = origin[0] if origin else ""
    for item in drafts[:40]:
        if not isinstance(item, dict) or not isinstance(item.get("due"), str):
            continue
        try:
            dt = datetime.fromisoformat(item["due"])
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=ZONE)
            if not re.search(r"(?:T| )\d\d:\d\d", item["due"]):
                continue
            data = service._validate(item.get("title"), dt.timestamp(), None, now)
        except (ValueError, OverflowError, OSError):
            continue
        title, due = data["title"], data["due_at"]
        if re.search(r"[\x00-\x1f\ud800-\udfff]|\[CQ:|https?://", title, re.I):
            continue
        start, stop = evidence(item, row)
        quote = row["body"][start:stop]
        project = item.get("project", "")
        if (
            not isinstance(project, str)
            or not 1 < len(project.strip()) <= 50
            or re.search(r"[\x00-\x1f\ud800-\udfff]|\[CQ:|https?://", project, re.I)
            or project.strip() not in row["subject"] + " " + quote
        ):
            project = ""
        else:
            project = project.strip()
            if project not in title:
                try:
                    title = service._validate(f"【{project}】{title}", due, None, now)["title"]
                except ValueError:
                    project = ""
        related = c.execute(
            """SELECT d.*,m.stamp,m.subject,m.body,m.gemini,t.thread,e.project
               FROM personal_mail_drafts d JOIN personal_mail m ON d.mail=m.id
               LEFT JOIN personal_mail_threads t ON t.mail=m.id
               LEFT JOIN personal_draft_evidence e ON e.draft=d.id
               WHERE m.bot=? AND m.owner=? AND m.account=? AND m.sender=? AND m.gemini=?
                 AND m.id!=? AND d.status IN ('pending','approved') ORDER BY m.stamp DESC""",
            (row["bot"], row["owner"], row["account"], row["sender"], row["gemini"], row["id"]),
        )
        matches = [
            r
            for r in related
            if _title_key(r["title"]) == _title_key(title)
            and context_match(row, r, thread, project)
            and available(c, service.settings, r["mail"])
        ]
        if matches and (matches[0]["due"] == due or matches[0]["stamp"] > row["stamp"]):
            continue
        pending = [r for r in matches if r["status"] == "pending"]
        active_ids = {r["reminder"] for r in matches if r["reminder"] is not None}
        previous_id = rev = old_due = None
        if matches and len(pending) <= 1 and len(active_ids) <= 1 and changed(row, quote):
            previous = matches[0]
            previous_id, rev, old_due = previous["reminder"], previous["revision"], previous["due"]
            if previous_id:
                active = c.execute(
                    "SELECT revision,due_at FROM ddl_reminders WHERE owner_id=? AND id=? AND status='active'",
                    (row["owner"], previous_id),
                ).fetchone()
                if not active or active["revision"] != rev:
                    previous_id = rev = old_due = None
                else:
                    old_due = active["due_at"]
            if previous["status"] == "pending":
                c.execute(
                    "UPDATE personal_mail_drafts SET status='superseded' WHERE id=? AND status='pending'",
                    (previous["id"],),
                )
        key = _hash(row["id"], _title_key(title), due)
        inserted = c.execute(
            "INSERT OR IGNORE INTO personal_mail_drafts VALUES(?,?,?,?,'pending',?,?)",
            (key, row["id"], title, due, previous_id, rev),
        ).rowcount
        if inserted:
            c.execute(
                "INSERT INTO personal_draft_evidence VALUES(?,?,?,?,?)", (key, project, start, stop, old_due)
            )
            count += 1
    return count


def review(settings, db, key, action):
    if action not in ("approve", "reject", "create"):
        raise ValueError("无效操作。")
    service = ReminderService(settings, db)
    with db.transaction() as c:
        row = c.execute(
            "SELECT d.* FROM personal_mail_drafts d JOIN personal_mail m ON d.mail=m.id "
            "WHERE m.bot=? AND m.owner=? AND d.id=? AND d.status='pending'",
            (settings.bot_qq, settings.owner_qq, key),
        ).fetchone()
        if not row or not available(c, settings, row["mail"]):
            raise ValueError("此草稿已失效或已处理，请刷新列表。")
        if action == "reject":
            c.execute("UPDATE personal_mail_drafts SET status='rejected' WHERE id=?", (key,))
            return {"status": "rejected"}
        if action == "create":
            row = dict(row, reminder=None, revision=None)
        identifier, rev = service.apply_mail_draft(c, row)
        c.execute(
            "UPDATE personal_mail_drafts SET status='approved',reminder=?,revision=? WHERE id=?",
            (identifier, rev, key),
        )
    return {"status": "approved", "reminder": identifier}


class MailQueue:
    def __init__(self, settings, db):
        self.settings, self.db = settings, db
        self.owner = settings.owner_qq
        self.bot = settings.bot_qq
        self.reminders = ReminderService(settings, db)
        db.execute_script(SCHEMA)

    async def tick(self, process):
        if not self.bot or not self.owner:
            return "disabled"
        pending = (" FROM personal_mail WHERE bot=? AND owner=? AND "
                   "(status='queued' OR (status='running' AND until_at<=?))")
        with closing(self.db.connect()) as c:
            if not c.execute("SELECT 1" + pending + " LIMIT 1", (self.bot, self.owner, time.time())).fetchone():
                return "idle"
        lease = secrets.token_hex(16)
        with self.db.transaction() as c:
            # The unlocked check is only a hint. Another process may hold the lease now.
            now = time.time()
            row = c.execute(
                "SELECT *" + pending + " ORDER BY stamp,id LIMIT 1", (self.bot, self.owner, now)
            ).fetchone()
            if not row:
                return "idle"
            key = row["id"]
            if not available(c, self.settings, key):
                pins.forget(c, self.bot, "mail", key)
                c.execute("UPDATE personal_mail SET status='cancelled' WHERE id=?", (key,))
                return "cancelled"
            c.execute(
                "UPDATE personal_mail SET status='running',lease=?,until_at=? WHERE id=?",
                (lease, now + 180, key),
            )
            analyze = preference(c, self.bot, self.owner, "mail_analysis")
            revision = pins.recall(c, self.bot, "mail", key)
        # Excerpts are for the summary only. The delivery source is the independent full original.
        text = f"邮件时间（北京时间）{datetime.fromtimestamp(row['stamp'], ZONE):%Y-%m-%d %H:%M}\n主题 {row['subject']}\n{row['body']}"
        result = {}
        if analyze:
            binding = _ACTIVE_MAIL.set((self.db, self.settings, key, lease))
            try:
                with pins.pinned(revision):
                    async with asyncio.timeout(100):
                        answer = await process(text, bool(row["gemini"])) if can_process() else {}
                if isinstance(answer, dict):
                    result = answer
            except Exception:
                # This optional transformation must never suppress the underlying message.
                pass
            finally:
                _ACTIVE_MAIL.reset(binding)
        with self.db.transaction() as c:
            if not c.execute(
                "SELECT 1 FROM personal_mail WHERE id=? AND lease=? AND status='running' AND until_at>?",
                (key, lease, time.time()),
            ).fetchone():
                return "stale"
            pins.forget(c, self.bot, "mail", key)
            if not available(c, self.settings, key):
                c.execute("UPDATE personal_mail SET status='cancelled',lease='' WHERE id=?", (key,))
                return "cancelled"
            if not preference(c, self.bot, self.owner, "mail_analysis"):
                result = {}
            summary = result.get("summary", "")
            if not isinstance(summary, str) or not summary.strip() or re.search(r"[\ud800-\udfff]", summary):
                summary = ""
            summary = excerpt(summary or row["body"] or "无文字正文", 160)
            drafts = _propose(c, self.reminders, row, result.get("drafts", []), time.time())
            title = ("Gemini Agent" if row["gemini"] else "Gmail") + " · " + row["subject"][:75]
            original = row["body"] or "（无文字正文）"
            notes = "\n".join(json.loads(row["notes"]))
            source = "https://mail.google.com/mail/u/0/#all/" + re.sub("[^a-zA-Z0-9_-]", "", row["mid"])
            original = "\n".join(filter(None, [row["sender"], row["subject"], original, notes, source]))
            assets = json.loads(row["images"])
            extra = f"\n{drafts} 项提醒草稿待确认，请打开管理页的邮件中心。" if drafts else ""
            long = bool(row["gemini"] or len(original + extra) > 800 or assets)
            detail_summary = excerpt(summary, 249 - len(title) - len(extra))
            brief = f"{title}\n{detail_summary}{extra}" if long else original + extra
            token = package(
                self.settings,
                self.db,
                c,
                key=key,
                kind="mail",
                title=title,
                summary=brief,
                detail=original if long else "",
                assets=assets,
                source=key,
                link=f"管理页 → 邮件中心 → 查看全文\n{source}",
            )
            if not token:
                raise RuntimeError("Duplicate staged mail")
            c.execute(
                "UPDATE personal_mail SET status='ready',lease='',summary=?,token=? WHERE id=?",
                (summary, token, key),
            )
        return "ready"
