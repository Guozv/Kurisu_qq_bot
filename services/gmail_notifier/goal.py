"""A goal reads individual inbox messages only after local verification of their headers."""

from __future__ import annotations

from datetime import datetime
import time

from packages.core.agent_metrics import ZONE
from packages.core.goal_mail import conditions, matches
from packages.core.patrol_private import mail_fingerprint
from packages.core.goal_tools import safe_text
from .client import GmailError
from .reader import identifier, metadata
from .service import clean_body, header


def _body(payload):
    attachments = False

    def keep(part):
        nonlocal attachments
        if (
            part.get("filename")
            or part.get("body", {}).get("attachmentId")
            or header(part, "Content-Disposition").lower().startswith("attachment")
            or part.get("mimeType", "").lower().startswith("message/")
        ):
            attachments = True
            return {}
        return dict(part, parts=[keep(child) for child in part.get("parts", [])])

    text = clean_body(keep(payload))
    return text, not text and attachments


def _info(message, mid, rule):
    if not message or message.get("id") != mid:
        raise ValueError("Missing Gmail metadata")
    if "INBOX" not in message.get("labelIds", []):
        return None
    info = metadata(message)
    payload = message.get("payload", {})
    if not info or (rule["subject"] and not header(payload, "Subject")):
        return None
    if (
        rule["subject"]
        and sum(h.get("name", "").lower() == "subject" for h in payload.get("headers", [])) != 1
    ):
        return None
    if rule["sender"]:
        senders = [h for h in payload.get("headers", []) if h.get("name", "").lower() == "from"]
        if len(senders) != 1 or len(header(payload, "From")) > 250:
            return None
    return info if matches(rule, info) else None


async def _message(worker, job, rule, mid, key):
    worker.check(job)
    info = _info(await worker.api.metadata(mid), mid, rule)
    if not info:
        return
    worker.check(job)
    msg = await worker.api.message(mid)
    if _info(msg, mid, rule) != info:
        raise ValueError("Gmail headers changed")
    worker.check(job)
    text, attachment_only = _body(msg["payload"])
    title = safe_text(info["subject"], worker.settings, 180) or "邮件主题已隐藏"
    if attachment_only:
        text = "仅有附件，请单独确认读取。"
    else:
        text = safe_text(text, worker.settings, 60000) or "正文为空或已按隐私规则隐藏，请核对原文。"
    return dict(
        key=key,
        title=title,
        text=text,
        date=datetime.fromtimestamp(info["stamp"], ZONE).strftime("%Y-%m-%d %H:%M"),
        at=info["stamp"],
        url=f"https://mail.google.com/mail/u/0/#all/{mid}",
        attachment_only=attachment_only,
    )


async def collect(worker, job, args):
    rule = conditions(worker.settings, args["target"])
    prior = args["progress"]
    stop = set(prior.get("stop", []))
    seen = set(prior.get("seen", []))
    token = prior.get("token", "") if prior.get("expires", 0) > time.time() else ""
    worker.check(job)
    try:
        page = await worker.api.patrol_page(rule["query"], token)
    except GmailError as exc:
        if not token or str(exc) != "Gmail HTTP 400":
            raise
        # An expired cursor can replay a page. Keep the previous verified IDs and stop set.
        worker.check(job)
        token = ""
        page = await worker.api.patrol_page(rule["query"], token)
    records = page.get("messages", [])
    if not isinstance(records, list) or len(records) > 10:
        raise ValueError("Invalid Gmail page")
    ids = [identifier(row["id"]) for row in records]
    keys = [mail_fingerprint(job["account"], mid) for mid in ids]
    head = prior["head"] if token else keys
    items = []
    next_page = page.get("nextPageToken", "")
    if not isinstance(next_page, str) or len(next_page) > 2048 or token and next_page == token:
        raise ValueError("Invalid Gmail cursor")
    for mid, key in zip(ids, keys, strict=True):
        if key in stop:
            next_page = ""
            break
        if key not in seen:
            item = await _message(worker, job, rule, mid, key)
            if item:
                items.append(item)
            seen.add(key)
    # The first read is bounded to the most recent page. Further reads catch up to that boundary.
    progress = dict(stop=head)
    if prior and next_page:
        progress = dict(
            stop=sorted(stop),
            seen=sorted(seen),
            head=head,
            token=next_page,
            expires=time.time() + 86400,
        )
    return dict(items=items, progress=progress)
