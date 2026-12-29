"""The Gmail service alone has OAuth credentials. No model access or write APIs."""

from __future__ import annotations

import asyncio
import base64
from contextlib import closing
import hashlib
import json
import logging
from pathlib import PurePath
import re
import time

from packages.core.mail_reader import Queue
from packages.core.mail_queue import bind_account
from packages.core.personal_delivery import put
from .service import clean_body, header
from .client import AuthorizationRequired, GmailError

LIMIT = 20 * 1024 * 1024
LOG = logging.getLogger(__name__)


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch("[a-zA-Z0-9_-]{1,200}", value):
        raise ValueError("Invalid message reference")
    return value


def metadata(message):
    if not message or set(message.get("labelIds", [])) & {"DRAFT", "TRASH", "SPAM"}:
        return None
    payload = message.get("payload", {})
    stamp = int(message.get("internalDate", 0)) / 1000
    if stamp < 0 or stamp > time.time() + 86400 * 366:
        return None
    return dict(
        mid=identifier(message["id"]),
        thread=identifier(message["threadId"]),
        sender=header(payload, "From")[:250],
        subject=header(payload, "Subject")[:300] or "（无主题）",
        stamp=stamp,
    )


def files(payload):
    """Only explicit, named MIME attachments can be selected."""
    queue = [payload]
    for part in queue:
        if len(queue) > 500:
            raise ValueError("Too many parts")
        name = part.get("filename") or ""
        if name:
            body = part.get("body", {})
            if body.get("attachmentId") or body.get("data"):
                safe = PurePath(name.replace("\\", "/")).name
                if not safe or len(safe) > 200 or re.search(r"[\x00-\x1f]", safe):
                    continue
                yield dict(name=safe, size=int(body.get("size", 0)), part=part.get("partId", "")), body
        else:
            queue.extend(part.get("parts", []))


class ReadWorker(Queue):
    def __init__(self, s, db, api):
        super().__init__(s, db)
        self.api = api

    async def profile(self, job):
        if job["kind"] == "goal":
            self.check(job)
        address = (await self.api.profile()).get("emailAddress", "").strip().lower()
        if not address:
            raise ValueError("Missing account")
        fingerprint = hashlib.sha256(address.encode()).hexdigest()[:24]
        if not job["account"] and job["kind"] == "search":
            with self.db.transaction() as c:
                if not self.valid(c, job):
                    raise ValueError("Stale request")
                put(c, "personal_mailbox", job["owner"], {"bot": job["bot"], "account": fingerprint})
                c.execute(
                    "UPDATE mail_reads SET account=? WHERE bot=? AND owner=? AND account=''",
                    (fingerprint, job["bot"], job["owner"]),
                )
                job["account"] = fingerprint
        if job["account"] != fingerprint:
            with closing(self.db.connect()) as c:
                if self.valid(c, job):
                    bind_account(self.db, self.settings, fingerprint)
            raise ValueError("Account changed")
        self.check(job)

    def check(self, job):
        with closing(self.db.connect()) as c:
            if not self.valid(c, job):
                raise ValueError("Stale request")

    async def patrol_search(self, job, query):
        from packages.core.patrol_private import mail_fingerprint, mail_window

        with closing(self.db.connect()) as c:
            window = mail_window(c, self.settings, job)
        stop = set(window["stop"])
        token = window["token"]
        items = []
        pages = set()
        seen = set()
        for _ in range(3):
            if token in pages:
                raise ValueError("Invalid Gmail page")
            pages.add(token)
            self.check(job)
            try:
                page = await self.api.patrol_page(query, token)
            except GmailError as exc:
                if not token or str(exc) != "Gmail HTTP 400" or "" in pages:
                    raise
                # A paging token can expire between runs. Revisit the head
                # against the *original* stop set, never the partial result.
                self.check(job)
                pages.add("")
                page = await self.api.patrol_page(query, "")
            for row in page.get("messages", []):
                mid = identifier(row["id"])
                identity = hashlib.sha256(mail_fingerprint(job["account"], mid).encode()).hexdigest()
                if identity in stop:
                    return {"items": items}
                if mid in seen:
                    continue
                self.check(job)
                message = await self.api.metadata(mid)
                if not message or message.get("id") != mid:
                    raise ValueError("Missing message metadata")
                if info := metadata(message):
                    items.append(info)
                seen.add(mid)
            token = page.get("nextPageToken", "")
            if window["initial"] or not token:
                return {"items": items}
            if not isinstance(token, str) or len(token) > 2048 or token in pages:
                raise ValueError("Invalid Gmail cursor")
        # Keep the *original* checkpoint as the stop boundary. Newly
        # processed pages must not be mistaken for the end of this scan.
        return {
            "items": items,
            "cursor": dict(initial=False, token=token, stop=window["stop"], expires=time.time() + 86400),
        }

    async def get(self, job, args):
        kind = job["kind"]
        if kind == "goal":
            from .goal import collect

            return await collect(self, job, args)
        if kind == "search":
            if job.get("nonce", "").startswith(("patrol:", "preview:")):
                return await self.patrol_search(job, args["query"])
            rows = await self.api.search(args["query"])
            items = []
            for item in rows[:10]:
                self.check(job)
                mid = identifier(item["id"])
                data = metadata(await self.api.metadata(mid))
                if data and data["mid"] == mid:
                    items.append(data)
            return {"items": items}
        mid = identifier(args["mid"])
        if kind == "thread":
            thread = identifier(args["thread"])
            records = await self.api.thread(thread)
            values = [r for m in records if (r := metadata(m)) and r["thread"] == thread]
            if not any(r["mid"] == mid for r in values):
                raise ValueError("Stale conversation")
            return {"items": values[-20:]}
        msg = await self.api.message(mid)
        info = metadata(msg)
        if not info or info["mid"] != mid:
            raise ValueError("Message is not available")
        parts = list(files(msg.get("payload", {})))[:40]
        if kind == "open":
            if info["thread"] != args["thread"]:
                raise ValueError("Thread changed")
            body = clean_body(msg.get("payload", {}))
            text = body or msg.get("snippet", "")
            return dict(
                info,
                text=text[:100000],
                truncated=not bool(body) or len(text) > 100000,
                url=f"https://mail.google.com/mail/u/0/#all/{mid}",
                files=[f for f, _ in parts],
            )
        if kind != "attachment":
            raise ValueError("Unsupported operation")
        matches = [body for ref, body in parts if ref == args["file"]]
        if len(matches) != 1 or not 0 < args["file"]["size"] <= LIMIT:
            raise ValueError("Unsafe attachment")
        payload = matches[0]
        if aid := payload.get("attachmentId"):
            self.check(job)
            payload = await self.api.attachment(mid, aid)
        encoded = payload.get("data", "")
        if not isinstance(encoded, str) or len(encoded) > (LIMIT + 2) * 4 // 3:
            raise ValueError("Invalid data")
        raw = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
        if len(raw) != args["file"]["size"]:
            raise ValueError("Attachment changed")
        return raw

    def import_document(self, job, args, raw):
        from packages.core.private_memory import PrivateMemory
        from packages.core.profile_memory import ProfileError

        cfg = self.settings.model_copy(update={"bot_qq": job["bot"]})
        library = PrivateMemory(cfg, self.db).library
        self.check(job)
        receipt = library.add(
            args["file"]["name"],
            raw,
            project=0,
            permanent=False,
            source="mail:" + job["account"] + ":" + args["mid"] + ":" + job["id"],
        )
        if not self.finish(job, {"id": receipt["id"], "name": receipt["name"]}):
            try:
                library.change(receipt["id"], receipt["version"], "delete")
            except ProfileError:
                pass

    async def tick(self):
        job = self.claim()
        if not job:
            return False
        try:
            async with asyncio.timeout(90):
                if not self.api.configured():
                    raise AuthorizationRequired("Mailbox unavailable")
                await self.profile(job)
                args = json.loads(job["args"])
                data = await self.get(job, args)
                await self.profile(job)
                if job["kind"] == "attachment":
                    await asyncio.to_thread(self.import_document, job, args, data)
                else:
                    self.finish(job, data)
        except Exception as exc:
            LOG.warning("Read-only mail request failed (%s)", type(exc).__name__)
            note = "请确认邮箱授权、邮件状态及附件格式后重试。"
            if job["kind"] == "attachment":
                note = "附件未能导入，请检查附件类型、大小和知识库设置。"
            error = {"error": note}
            if job["kind"] == "goal" and isinstance(exc, AuthorizationRequired):
                error["expired"] = True
            self.finish(job, error)
        return True

    async def serve(self):
        while True:
            try:
                if await self.tick():
                    continue
            except Exception as exc:
                LOG.warning("Read-only mail queue unavailable (%s)", type(exc).__name__)
            await asyncio.sleep(3)
