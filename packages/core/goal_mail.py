"""A short-lived, non-interactive Gmail queue entry bound to one running goal lease."""

from __future__ import annotations

import asyncio
from contextlib import closing
from email.utils import getaddresses
import json
import re
import secrets
import time

from . import mail_reader
from .agent_store import Stale, packed
from .private_hybrid import clean

_IDENTIFIER = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,40}")
_INVALID = "请填写收件箱主题关键词、from:完整邮箱，或 from:完整邮箱 subject:主题关键词。"


class MailExpired(ValueError):
    pass


def conditions(s, target):
    """Compile a small positive filter. Never pass arbitrary Gmail syntax upstream."""
    if not 1 <= len(target) <= 300 or re.search(r"[\x00-\x1f\ud800-\udfff]", target):
        raise ValueError(_INVALID)
    text = re.sub(r"^in:inbox(?: +|$)", "", target.strip(), flags=re.I)
    sender = ""
    if match := re.match(r"^from:(\S+)(?: +|$)", text, re.I):
        sender = match[1].casefold()
        text = text[match.end() :]
        if not _IDENTIFIER.fullmatch(sender) or (text and not text.lower().startswith("subject:")):
            raise ValueError(_INVALID)
    subject = re.sub(r"^subject: *", "", text, flags=re.I)
    if subject.startswith('"') and subject.endswith('"'):
        subject = subject[1:-1]
    subject = subject.strip()
    if not subject and (text or not sender):
        raise ValueError(_INVALID)
    if subject and (
        re.search(r'["{}():@\\]|\b(?:OR|AND)\b|^-', subject, re.I)
        or not re.search(r"\w", subject)
        or not clean(subject, s, for_model=True, limit=300)
    ):
        raise ValueError(_INVALID)
    query = "in:inbox"
    if sender:
        query += f" from:{sender}"
    if subject:
        query += f' subject:"{subject}"'
    return dict(query=query, sender=sender, subject=subject.casefold())


def matches(rule, info):
    if rule["subject"] and rule["subject"] not in info["subject"].casefold():
        return False
    if rule["sender"]:
        addresses = [address.casefold() for _, address in getaddresses([info["sender"]])]
        if addresses != [rule["sender"]]:
            return False
    return True


def authorized(c, settings, row):
    """Called on enqueue, claim, each upstream request and completion, including after restart."""
    from . import goal_store, goal_tools

    scope = mail_reader.current(c, settings)
    if (
        row["kind"] != "goal"
        or row["notify"]
        or row["nonce"] != "goal:" + row["id"]
        or scope != (row["bot"], row["owner"], row["account"])
    ):
        return False
    s = settings.model_copy(update={"bot_qq": row["bot"]})
    try:
        data = json.loads(row["args"])
        goal, index = data["goal"], data["index"]
        if not goal["lease"] or not goal_store.current(c, s, goal, time.time()):
            return False
        record = c.execute(
            "SELECT spec FROM agent_goals WHERE id=? AND bot=? AND owner=?",
            (goal["id"], *scope[:2]),
        ).fetchone()
        if not record or type(index) is not int or index < 0:
            return False
        source = json.loads(record[0])["sources"][index]
        return (
            source["kind"] == "gmail"
            and source["mailbox"] == scope[2]
            and source["target"] == data["target"]
            and goal_tools.allowed(c, s, source)
        )
    except (TypeError, ValueError, IndexError, KeyError):
        return False


async def read(app, goal, index, checkpoint, current, *, preview):
    if preview or not current():
        raise Stale
    source = goal["spec"]["sources"][index]
    rid = secrets.token_hex(8)
    now = time.time()
    args = dict(
        goal={k: goal[k] for k in ("id", "version", "epoch", "lease", "run")},
        index=index,
        target=source["target"],
        progress=checkpoint or {},
    )
    with app.db.transaction() as c:
        c.execute(
            """INSERT INTO mail_reads(id,bot,owner,account,nonce,created,expires,kind,args,notify)
            VALUES(?,?,?,?,?,?,?,'goal',?,0)""",
            (rid, goal["bot"], goal["owner"], source["mailbox"], "goal:" + rid, now, now + 180, packed(args)),
        )
        row = c.execute("SELECT * FROM mail_reads WHERE id=?", (rid,)).fetchone()
        if not authorized(c, app.settings, row):
            raise Stale
    try:
        async with asyncio.timeout(120):
            while current():
                with closing(app.db.connect()) as c:
                    c.execute("BEGIN")
                    row = mail_reader.read(c, app.settings, rid, internal=True)
                    if not row or not authorized(c, app.settings, row):
                        raise Stale
                    if row["status"] == "failed":
                        if json.loads(row["result"]).get("expired"):
                            raise MailExpired("Gmail 授权已失效，请重新登录。")
                        raise ValueError("Gmail 读取失败，请检查邮箱授权后重试。")
                    if row["status"] == "ready":
                        result = json.loads(row["result"])
                        return result["items"], result["progress"]
                await asyncio.sleep(0.35)
        raise Stale
    finally:
        # No reusable mail receipt or attachment handle. Expiry also covers a crashed bot.
        with app.db.transaction() as c:
            c.execute("DELETE FROM mail_reads WHERE id=? AND nonce=?", (rid, "goal:" + rid))
