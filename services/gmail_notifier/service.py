"""Gmail history -> filtered personal notifications, committed atomically."""
from __future__ import annotations

import base64
import hashlib
import re
import time
from email.header import decode_header, make_header
from typing import Any

from bs4 import BeautifulSoup

from .client import AuthorizationRequired, GmailClient, GmailError, HistoryExpired

SCHEMA = """
CREATE TABLE IF NOT EXISTS gmail_sync (
    account TEXT PRIMARY KEY,
    history_id TEXT NOT NULL,
    synced_at REAL NOT NULL,
    baseline_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS gmail_seen (
    account TEXT NOT NULL,
    message_id TEXT NOT NULL,
    processed_at REAL NOT NULL,
    PRIMARY KEY(account, message_id)
);
"""


def header(payload: dict, name: str) -> str:
    for item in payload.get("headers", []):
        if item.get("name", "").lower() == name.lower():
            try:
                value = str(make_header(decode_header(item.get("value", ""))))
            except (LookupError, UnicodeError, ValueError):
                value = item.get("value", "")
            return re.sub(r"[\r\n\x00-\x08\x0b-\x1f]+", " ", value).strip()
    return ""


def clean_body(payload: dict) -> str:
    """Extract text without downloading attachments or following remote URLs."""
    if payload.get("filename"):
        return ""
    mime = payload.get("mimeType", "").lower()
    parts = payload.get("parts", [])
    if parts:
        if mime == "multipart/alternative":
            preferred = next((part for part in parts if part.get("mimeType") == "text/plain"), None)
            if preferred is not None:
                text = clean_body(preferred)
                if text:
                    return text
            preferred = next((part for part in parts if part.get("mimeType") == "text/html"), None)
            if preferred is not None:
                return clean_body(preferred)
        return "\n".join(filter(None, (clean_body(part) for part in parts)))[:200_000]
    if mime not in {"text/plain", "text/html"}:
        return ""
    encoded = payload.get("body", {}).get("data", "")
    if not encoded:
        return ""
    try:
        raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))[:200_000]
    except (ValueError, TypeError):
        return ""
    charset = re.search(r'charset\s*=\s*["\']?([^\s;"\']+)', header(payload, "Content-Type"), re.I)
    try:
        text = raw.decode(charset.group(1) if charset else "utf-8", errors="replace")
    except LookupError:
        text = raw.decode("utf-8", errors="replace")
    if mime == "text/html":
        soup = BeautifulSoup(text, "html.parser")
        for element in soup(["script", "style", "noscript", "head"]):
            element.decompose()
        text = soup.get_text("\n", strip=True)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    return re.sub(r"\n[ \t]*\n(?:[ \t]*\n)+", "\n\n", text).strip()


class GmailNotifier:
    def __init__(self, settings: Any, db: Any, llm: Any, api: Any = None, clock=time.time):
        self.settings = settings
        self.db = db
        self.llm = llm
        self.api = api or GmailClient(settings.gmail_token_file)
        self.clock = clock
        from packages.core.gemini_mail import GeminiMail
        self.gemini = GeminiMail(settings, db, self.api)
        self.account: str | None = None
        if isinstance(self.api, GmailClient):
            self.api.on_change = self._authorization_changed
        self.db.execute_script(SCHEMA)

    def _authorization_changed(self):
        from packages.core.mail_queue import bind_account
        self.account = None
        bind_account(self.db, self.settings, "")

    def _state(self, account: str) -> dict | None:
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM gmail_sync WHERE account=?", (account,)).fetchone()
            return dict(row) if row else None

    def _seen(self, account: str, message_id: str) -> bool:
        with self.db.transaction() as conn:
            return conn.execute("SELECT 1 FROM gmail_seen WHERE account=? AND message_id=?", (account, message_id)).fetchone() is not None

    async def tick(self) -> str:
        if isinstance(self.api, GmailClient):
            self.api.check_authorization()
        try:
            await self.gemini.tick()
            self.db.set_state('health','gemini_mail',{'status':'ok','at':self.clock()})
        except Exception as exc:
            self.db.set_state('health','gemini_mail',{'status':'error','error':type(exc).__name__,'at':self.clock()})
        if not self.db.get_state("features", "gmail", self.settings.gmail_enabled):
            return "disabled"
        if not self.settings.owner_qq or not self.api.configured():
            return "awaiting_configuration"
        try:
            return await self.sync()
        except AuthorizationRequired:
            self.db.enqueue(
                f"gmail:authorization:{int(self.clock() // 86400)}", "private", self.settings.owner_qq,
                "Gmail 授权已失效，收信提醒已暂停。请在服务器重新运行 Gmail 授权命令。",
                expires_at=self.clock() + 86400,
            )
            return "authorization_required"

    async def sync(self) -> str:
        sync_started = self.clock()
        profile = await self.api.profile()
        address = profile.get("emailAddress", "").strip().lower()
        if not address or not profile.get("historyId"):
            raise GmailError("Gmail incomplete profile")
        observed = hashlib.sha256(address.encode()).hexdigest()[:24]
        if self.account != observed:
            self.account = observed
            from packages.core.mail_queue import bind_account
            bind_account(self.db,self.settings,self.account)
            if self._state(self.account) is None:
                # Profile's history cursor is the boundary. We never fetch a
                # recent-mail list here, which could swallow post-cursor mail.
                with self.db.transaction() as conn:
                    conn.execute(
                        "INSERT OR IGNORE INTO gmail_sync VALUES (?,?,?,?)",
                        (self.account, str(profile["historyId"]), sync_started, sync_started),
                    )
                return "baselined"
        account = self.account
        state = self._state(account)
        if state is None:
            raise GmailError("Gmail checkpoint unavailable")
        recovering = False
        try:
            candidate_ids, next_history = await self.api.history(state["history_id"])
        except HistoryExpired:
            recovering = True
            # Capture the cursor BEFORE listing: arrivals during recovery will
            # be replayed by history on the next pass and safely deduplicated.
            profile = await self.api.profile()
            if profile.get("emailAddress", "").strip().lower() != address:
                raise GmailError("Mailbox changed during history recovery") from None
            next_history = str(profile["historyId"])
            candidate_ids = sorted(await self.api.matching_ids(
                self.settings.gmail_query, max(state["baseline_at"], state["synced_at"] - 120),
            ))
        messages: list[dict] = []
        processed: list[str] = []
        for message_id in dict.fromkeys(candidate_ids):
            if self._seen(account, message_id):
                continue
            message = await self.api.message(message_id)
            processed.append(message_id)
            if not message:
                continue  # Deleted between history retrieval and messages.get.
            if recovering and int(message.get("internalDate", "0")) / 1000 < state["baseline_at"]:
                continue
            messages.append(message)
        if messages and not recovering:
            # One filtered list query for the whole batch honors arbitrary
            # Gmail queries, including delayed mail with an old internalDate.
            oldest = min(int(item.get("internalDate", str(int(sync_started * 1000)))) / 1000 for item in messages)
            matching = await self.api.matching_ids(self.settings.gmail_query, oldest - 1)
            messages = [message for message in messages if message["id"] in matching]
        messages.sort(key=lambda message: int(message.get("internalDate", "0")))
        from packages.core.personal_delivery import route, state as current_state
        from packages.core import mail_queue
        from packages.core.gemini_mail import extract
        with self.db.transaction() as conn:
            routing = route(conn, self.settings)
            routed = bool(routing)
        notifications = []
        for message in messages:
            # Hard privacy boundary: regardless of filter, spam/trash never
            # generates a notification, and every target is the owner private.
            if set(message.get("labelIds", [])) & {"SPAM", "TRASH","DRAFT"}:
                continue
            from packages.core.gemini_mail import config, matches
            if matches(message, config(self.db, self.settings.owner_qq)):
                continue
            if not self.db.get_state("features", "gmail", self.settings.gmail_enabled):
                continue
            if routed:
                payload=message.get("payload",{})
                try:
                    body,_,notes=await extract(payload,self.api,message["id"],include_images=False)
                except (ValueError,UnicodeError,LookupError):
                    body=clean_body(payload)
                    notes=["部分内容未能解码，请查看 Gmail 原邮件。"]
                notifications.append((message["id"],(body or message.get("snippet",""),notes)))
            else:
                if isinstance(self.api, GmailClient):
                    self.api.ensure_current()
                with self.db.transaction() as conn:
                    if route(conn, self.settings) != routing:
                        raise GmailError("Owner routing changed")
                notifications.append((message["id"], await self.render(message)))
        if isinstance(self.api, GmailClient):
            self.api.ensure_current()
        if self.account != account:
            raise GmailError("Mailbox changed during sync")
        committed_at = self.clock()
        with self.db.transaction() as conn:
            # Guard against two accidental workers advancing the same cursor.
            current = conn.execute("SELECT history_id FROM gmail_sync WHERE account=?", (account,)).fetchone()
            if current["history_id"] != state["history_id"]:
                return "checkpoint_changed"
            if notifications and route(conn, self.settings) != routing:
                raise GmailError("Owner routing changed")
            if not current_state(conn, "features", "gmail", self.settings.gmail_enabled):
                return "disabled"
            for message_id, body in notifications:
                from packages.core.gemini_mail import config, matches
                original = next(item for item in messages if item['id'] == message_id)
                if matches(original, config(self.db, self.settings.owner_qq)):
                    continue
                if routed:
                    payload=original.get("payload",{})
                    saved=mail_queue.capture(
                        conn,self.settings,account,message_id,header(payload,"From"),header(payload,"Subject"),
                        int(original.get("internalDate",0))/1000,body[0],notes=body[1],thread=original.get("threadId",""))
                    if not saved:
                        raise GmailError("Owner routing changed")
                    continue
                self.db.enqueue(
                    f"gmail:{account}:{message_id}:{self.settings.owner_qq}", "private", self.settings.owner_qq,
                    body, expires_at=committed_at + 7 * 86400, conn=conn,
                )
            conn.executemany(
                "INSERT OR IGNORE INTO gmail_seen VALUES (?,?,?)",
                [(account, message_id, committed_at) for message_id in processed],
            )
            conn.execute("UPDATE gmail_sync SET history_id=?,synced_at=? WHERE account=?",
                         (next_history, sync_started, account))
        return "ok"

    async def render(self, message: dict) -> str:
        payload = message.get("payload", {})
        sender = header(payload, "From")[:300] or "未知发件人"
        subject = header(payload, "Subject")[:400] or "（无标题）"
        text = clean_body(payload) or message.get("snippet", "") or "（无正文；附件请在 Gmail 中查看）"
        label = "正文"
        if len(text) > self.settings.gmail_summary_threshold:
            try:
                excerpt = text[:20_000]
                from contextlib import closing
                from packages.core.model_center.runtime import bind, router_for
                from packages.core.personal_delivery import route

                client = self.llm
                if models := router_for(client):
                    with closing(self.db.connect()) as c:
                        if route(c, self.settings).get("bot") == models.bot:
                            client = bind(client, "gmail.summary")
                summary = (await client.summarize(excerpt)).strip()
                if not summary:
                    raise ValueError("empty summary")
                text = summary[:2200]
                label = "中文摘要（AI 生成）"
                if len(excerpt) < len(clean_body(payload)):
                    label += "，原文较长，仅摘要前 20,000 字符"
            except Exception:
                text = text[:500] + "\n（摘要暂不可用，以上为正文预览）"
                label = "预览"
        else:
            text = text[:1200]
        message_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(message["id"]))
        return f"📧 Gmail\n发件人：{sender}\n标题：{subject}\n\n{label}：\n{text}\n\nhttps://mail.google.com/mail/u/0/#all/{message_id}"
