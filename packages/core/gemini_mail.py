"""Full-text Gemini mail delivery, separate from ordinary Gmail summaries."""

import base64
import hashlib
import json
import re
import time
from contextlib import closing
from datetime import datetime
from email.utils import parseaddr
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from packages.core.profile_memory import ProfileError

SCHEMA = """
CREATE TABLE IF NOT EXISTS gemini_mail_messages (
 owner INTEGER NOT NULL, id TEXT NOT NULL, sender TEXT NOT NULL, subject TEXT NOT NULL,
 stamp REAL NOT NULL, text TEXT NOT NULL, images TEXT NOT NULL, warnings TEXT NOT NULL,
 PRIMARY KEY(owner,id));
CREATE TABLE IF NOT EXISTS gemini_mail_assets (
 owner INTEGER NOT NULL,id TEXT NOT NULL, image BLOB NOT NULL, PRIMARY KEY(owner,id));
CREATE TABLE IF NOT EXISTS gemini_mail_requests (
 owner INTEGER NOT NULL,id TEXT NOT NULL,kind TEXT NOT NULL,state TEXT NOT NULL,
 at REAL NOT NULL,error TEXT NOT NULL DEFAULT '',PRIMARY KEY(owner,id));
CREATE TABLE IF NOT EXISTS gemini_mail_threads (
 owner INTEGER NOT NULL,id TEXT NOT NULL,thread TEXT NOT NULL,PRIMARY KEY(owner,id));
CREATE TABLE IF NOT EXISTS gemini_mail_deliveries (
 owner INTEGER NOT NULL,id TEXT NOT NULL,created REAL NOT NULL,PRIMARY KEY(owner,id));
"""


def config(db, owner):
    return {
        "enabled": False,
        "sender": "",
        "prefix": "[Gemini通知]",
        "since": 0,
        **db.get_state("gemini_mail", str(owner), {}),
    }


def matches(message, rule):
    from services.gmail_notifier.service import header

    payload = message.get("payload", {})
    return bool(
        rule["sender"]
        and parseaddr(header(payload, "From"))[1].lower() == rule["sender"]
        and header(payload, "Subject").startswith(rule["prefix"])
    )


def save_config(db, owner, value):
    if set(value) != {"enabled", "sender", "prefix"} or type(value["enabled"]) is not bool:
        raise ProfileError("设置字段无效。")
    sender, prefix = value["sender"], value["prefix"]
    if not isinstance(sender, str) or not isinstance(prefix, str):
        raise ProfileError("设置无效。")
    sender = sender.strip().lower()
    prefix = prefix.strip()
    if sender and not re.fullmatch(r"[a-z0-9.!#$%&*+/=?^_`{|}~-]+@[a-z0-9.-]+\.[a-z]{2,}", sender):
        raise ProfileError("请输入完整发件邮箱。")
    if not 1 <= len(prefix) <= 80 or any(c in prefix for c in '\r\n"\\'):
        raise ProfileError("请输入有效的主题前缀。")
    if value["enabled"] and not sender:
        raise ProfileError("请先选择样例或填写发件邮箱。")
    with db.transaction() as c:
        row = c.execute(
            "SELECT value FROM state WHERE namespace='gemini_mail' AND key=?", (str(owner),)
        ).fetchone()
        old = json.loads(row[0]) if row else {}
        changed = old.get("sender") != sender or old.get("prefix") != prefix
        since = (
            time.time() if changed or (value["enabled"] and not old.get("enabled")) else old.get("since", 0)
        )
        rule = {**value, "sender": sender, "prefix": prefix, "since": since}
        c.execute("INSERT OR REPLACE INTO state VALUES('gemini_mail',?,?)", (str(owner), json.dumps(rule)))
        if changed or not value["enabled"]:
            c.execute(
                "UPDATE outbox SET status='cancelled' WHERE dedupe_key LIKE ? AND status='pending'",
                (f"geminimail:{owner}:%",),
            )
    return rule


async def extract(payload, api, mid, *, include_images=True):
    """Prefer one alternative; never truncate text or fetch remote image URLs."""
    from services.gmail_notifier.service import header
    from packages.core.outbound_media import normalize_image

    images = []
    warnings = []

    async def body(part):
        value = part.get("body", {})
        declared = value.get("size")
        if value.get("attachmentId"):
            value = await api.attachment(mid, value["attachmentId"])
        encoded = value.get("data", "")
        if not encoded and value.get("size", 0):
            raise ValueError("missing_mail_body")
        raw = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
        expected = declared if declared is not None else value.get("size")
        if expected is not None and (type(expected) is not int or expected != len(raw)):
            raise ValueError("incomplete_mail_body")
        return raw

    async def image_parts(part):
        if part.get("mimeType", "").lower().startswith("image/"):
            await walk(part)
        else:
            for child in part.get("parts", []):
                await image_parts(child)

    async def walk(part):
        mime = part.get("mimeType", "").lower()
        name = part.get("filename", "")
        if mime.startswith("image/"):
            if not include_images:
                warnings.append("图片请在原邮件查看：" + (name or "内嵌图片"))
                return ""
            try:
                if part.get("body", {}).get("size", 0) > 8 * 1024 * 1024:
                    raise ValueError("large_image")
                images.append(normalize_image(await body(part), animated=True))
            except Exception:
                warnings.append("图片无法转发，请在原邮件查看：" + (name or "内嵌图片"))
            return ""
        children = part.get("parts", [])
        if children:
            if mime == "multipart/alternative":
                chosen = next((p for p in children if p.get("mimeType") == "text/plain"), None)
                if chosen is None:
                    chosen = next((p for p in children if p.get("mimeType") == "text/html"), children[-1])
                text = await walk(chosen)
                for alternative in children:
                    if alternative is not chosen:
                        await image_parts(alternative)
                return text
            return "\n".join(filter(None, [await walk(p) for p in children]))
        if name:
            warnings.append("附件请在原邮件查看：" + name)
            return ""
        if mime not in {"text/plain", "text/html"}:
            return ""
        raw = await body(part)
        charset = re.search(r'charset\s*=\s*["\']?([^\s;"\']+)', header(part, "Content-Type"), re.I)
        text = raw.decode(charset.group(1) if charset else "utf-8", errors="strict")
        if mime == "text/html":
            soup = BeautifulSoup(text, "html.parser")
            for tag in soup(["script", "style", "noscript", "head"]):
                tag.decompose()
            for link in soup.find_all("a", href=True):
                href = link["href"]
                if href.startswith(("https://", "http://")):
                    link.append(" (" + href + ")")
            if soup.find("img", src=re.compile(r"^https?://")):
                warnings.append("远程图片请在原邮件查看。")
            text = soup.get_text("\n", strip=True)
        return text

    text = await walk(payload)
    return text, images, warnings


class GeminiMail:
    def __init__(self, settings, db, api):
        self.settings, self.db, self.api = settings, db, api
        self.owner = settings.owner_qq
        db.execute_script(SCHEMA)

    async def capture(self, message):
        from services.gmail_notifier.service import header

        mid = message["id"]
        if not re.fullmatch(r"[a-zA-Z0-9-]{1,200}", mid):
            raise ValueError("invalid_message_id")
        text, images, warnings = await extract(message.get("payload", {}), self.api, mid)
        image_ids = []
        with self.db.transaction() as c:
            for image in images:
                aid = hashlib.sha256(image).hexdigest()
                image_ids.append(aid)
                c.execute("INSERT OR IGNORE INTO gemini_mail_assets VALUES(?,?,?)", (self.owner, aid, image))
            p = message.get("payload", {})
            if isinstance(message.get("threadId"),str):
                c.execute("INSERT OR REPLACE INTO gemini_mail_threads VALUES(?,?,?)",(self.owner,mid,message["threadId"]))
            c.execute(
                "INSERT OR REPLACE INTO gemini_mail_messages VALUES(?,?,?,?,?,?,?,?)",
                (
                    self.owner,
                    mid,
                    parseaddr(header(p, "From"))[1].lower(),
                    header(p, "Subject"),
                    int(message.get("internalDate", 0)) / 1000,
                    text,
                    json.dumps(image_ids),
                    json.dumps(warnings, ensure_ascii=False),
                ),
            )
        return mid

    def enqueue(self, mid, *, manual=False):
        with self.db.transaction() as c:
            row = c.execute(
                "SELECT * FROM gemini_mail_messages WHERE owner=? AND id=?", (self.owner, mid)
            ).fetchone()
            if not row:
                raise ProfileError("邮件尚未完整读取。", 404)
            current = config(self.db, self.owner)
            if not current["enabled"]:
                raise ProfileError("请先开启 Gemini 邮件转发。", 409)
            if row["sender"] != current["sender"] or not row["subject"].startswith(current["prefix"]):
                raise ProfileError("邮件不符合当前规则。", 409)
            key = f"geminimail:{self.owner}:{mid}"
            prior = c.execute("SELECT status FROM outbox WHERE dedupe_key LIKE ?", (key + ":%",)).fetchall()
            if prior:
                if manual:
                    c.execute(
                        "UPDATE outbox SET status='pending',attempts=0,next_attempt=0,expires_at=? WHERE dedupe_key LIKE ? AND status IN ('failed','expired','cancelled')",
                        (time.time() + 7 * 86400, key + ":%"),
                    )
                return
            if not manual and row["stamp"] < current["since"]:
                return
            from packages.core import mail_queue
            from packages.core.personal_delivery import route, state
            if route(c,self.settings):
                account=state(c,"gemini_mail_account",self.owner,"")
                thread=c.execute("SELECT thread FROM gemini_mail_threads WHERE owner=? AND id=?",(self.owner,mid)).fetchone()
                key=mail_queue.capture(
                    c,self.settings,account,mid,row["sender"],row["subject"],row["stamp"],row["text"],
                    gemini=True,images=json.loads(row["images"]),notes=json.loads(row["warnings"]),
                    rule_since=current["since"],thread=thread[0] if thread else "")
                if not key:
                    raise ProfileError("邮箱已变更，请重新核对。",409)
                if manual:
                    mail=c.execute("SELECT token FROM personal_mail WHERE id=?",(key,)).fetchone()
                    if mail and mail["token"] and mail_queue.available(c,self.settings,key):
                        c.execute("UPDATE outbox SET status='pending',attempts=0,next_attempt=0 "
                                  "WHERE body=? AND dedupe_key LIKE 'personal:%' AND status='failed' "
                                  "AND NOT EXISTS(SELECT 1 FROM personal_receipts WHERE token=? AND part='fallback')",
                                  (mail["token"],mail["token"]))
                c.execute("INSERT OR IGNORE INTO gemini_mail_deliveries VALUES(?,?,?)",(self.owner,mid,time.time()))
                return
            stamp = datetime.fromtimestamp(row["stamp"], ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M")
            title = f"Gemini Agent · {stamp}（北京时间）\n{row['subject']}\n发件人：{row['sender']}\n"
            body = row["text"] or "（此邮件无文字正文）"
            pieces = [body[i : i + 3000] for i in range(0, len(body), 3000)]
            for i, piece in enumerate(pieces):
                self.db.enqueue(
                    key + f":text:{i}",
                    "private",
                    self.owner,
                    title + f"\n正文 {i + 1}/{len(pieces)}\n" + piece,
                    time.time() + 7 * 86400,
                    c,
                )
            for i, aid in enumerate(json.loads(row["images"])):
                self.db.enqueue(
                    key + f":image:{i}",
                    "private",
                    self.owner,
                    json.dumps({"asset": aid, "message": mid}),
                    time.time() + 7 * 86400,
                    c,
                    message_format="image",
                )
            footer = (
                "\n".join(json.loads(row["warnings"]))
                + "\n原邮件：https://mail.google.com/mail/u/0/#all/"
                + mid
            )
            self.db.enqueue(key + ":source", "private", self.owner, footer, time.time() + 7 * 86400, c)
            c.execute(
                "INSERT OR IGNORE INTO gemini_mail_deliveries VALUES(?,?,?)", (self.owner, mid, time.time())
            )

    async def tick(self):
        rule = config(self.db, self.owner)
        with self.db.transaction() as c:
            c.execute(
                "UPDATE gemini_mail_requests SET state='failed',error='interrupted' WHERE owner=? AND state='running' AND at<?",
                (self.owner, time.time() - 600),
            )
        with closing(self.db.connect()) as c:
            requests = c.execute(
                "SELECT * FROM gemini_mail_requests WHERE owner=? AND state='queued' ORDER BY at",
                (self.owner,),
            ).fetchall()
        if not rule["enabled"] and not requests:
            return
        profile = await self.api.profile()
        identity = hashlib.sha256(profile["emailAddress"].strip().lower().encode()).hexdigest()
        from packages.core.mail_queue import bind_account
        bind_account(self.db,self.settings,identity)
        previous = self.db.get_state("gemini_mail_account", str(self.owner))
        if previous and previous != identity:
            raise ValueError("mailbox_changed")
        self.db.set_state("gemini_mail_account", str(self.owner), identity)
        # Mark before executing; interrupted requests require an explicit new refresh.
        for req in requests:
            with self.db.transaction() as c:
                c.execute(
                    "UPDATE gemini_mail_requests SET state='running' WHERE owner=? AND id=?",
                    (self.owner, req["id"]),
                )
            try:
                ids = await self.api.matching_ids(
                    'to:me subject:"' + rule["prefix"] + '" -in:spam -in:trash', time.time() - 7 * 86400
                )
                messages = []
                for mid in list(ids)[:30]:
                    message = await self.api.message(mid)
                    if message:
                        messages.append(message)
                for message in messages:
                    from services.gmail_notifier.service import header

                    if header(message.get("payload", {}), "Subject").startswith(rule["prefix"]) and not set(
                        message.get("labelIds", [])
                    ) & {"SPAM", "TRASH", "DRAFT"}:
                        await self.capture(message)
                error = ""
                status = "done"
            except Exception as exc:
                error = type(exc).__name__
                status = "failed"
            with self.db.transaction() as c:
                c.execute(
                    "UPDATE gemini_mail_requests SET state=?,error=? WHERE owner=? AND id=?",
                    (status, error, self.owner, req["id"]),
                )
        if not rule["enabled"]:
            return
        ids = await self.api.matching_ids(
            "from:" + rule["sender"] + ' to:me subject:"' + rule["prefix"] + '" -in:spam -in:trash',
            max(rule["since"], time.time() - 7 * 86400) - 1,
        )
        messages = []
        for mid in ids:
            with closing(self.db.connect()) as c:
                if c.execute(
                    "SELECT 1 FROM gemini_mail_deliveries WHERE owner=? AND id=?", (self.owner, mid)
                ).fetchone():
                    continue
            message = await self.api.message(mid)
            if (
                message
                and matches(message, rule)
                and not set(message.get("labelIds", [])) & {"SPAM", "TRASH", "DRAFT"}
            ):
                messages.append(message)
        failed = False
        for message in sorted(messages, key=lambda m: int(m.get("internalDate", 0))):
            try:
                mid = await self.capture(message)
                self.enqueue(mid)
            except Exception:
                failed = True
        if failed:
            raise ValueError("mail_incomplete")


def allowed(settings, db, row):
    rule = config(db, settings.owner_qq)
    return (
        rule["enabled"]
        and row["target_kind"] == "private"
        and row["target_id"] == settings.owner_qq
        and row["dedupe_key"].startswith(f"geminimail:{settings.owner_qq}:")
    )
