"""Owner-bound delivery envelopes. Outbox rows refer to an immutable business ID and a part."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from contextlib import closing

from packages.core.napcat import SendRejected, SendUncertain

SCHEMA = """
CREATE TABLE IF NOT EXISTS personal_packages(
 token TEXT PRIMARY KEY,bot INTEGER NOT NULL,owner INTEGER NOT NULL,kind TEXT NOT NULL,
 source TEXT NOT NULL,version INTEGER NOT NULL,title TEXT NOT NULL,brief TEXT NOT NULL,
 detail TEXT NOT NULL,link TEXT NOT NULL,assets TEXT NOT NULL,created REAL NOT NULL,expires REAL NOT NULL);
CREATE INDEX IF NOT EXISTS personal_scope ON personal_packages(bot,owner,kind,created);
CREATE TABLE IF NOT EXISTS personal_receipts(
 token TEXT NOT NULL,part TEXT NOT NULL,mid TEXT NOT NULL,at REAL NOT NULL,
 PRIMARY KEY(token,part),FOREIGN KEY(token) REFERENCES personal_packages(token) ON DELETE CASCADE);
"""
DAY = 86400


def state(c, ns, key, fallback=None):
    row = c.execute("SELECT value FROM state WHERE namespace=? AND key=?", (ns, str(key))).fetchone()
    return json.loads(row[0]) if row else fallback


def put(c, ns, key, value):
    c.execute(
        "INSERT OR REPLACE INTO state VALUES(?,?,?)", (ns, str(key), json.dumps(value, ensure_ascii=False))
    )


def install(settings, db):
    """Only the active qqbot publishes its route. Gmail and DDL have no BOT_QQ environment."""
    from packages.core.mail_queue import SCHEMA as MAIL_SCHEMA

    from packages.core.proactive import SCHEMA as EVENT_SCHEMA
    from packages.core.mail_reader import SCHEMA as READER_SCHEMA

    db.execute_script(SCHEMA + MAIL_SCHEMA + EVENT_SCHEMA + READER_SCHEMA)
    if settings.owner_qq and settings.bot_qq and settings.owner_qq != settings.bot_qq:
        with db.transaction() as c:
            # Legacy dispatchers after a binary rollback must never send opaque references.
            for feature in ("personal", "agentprogress", "agentfailure"):
                put(c, "features", feature, False)
            put(
                c,
                "personal_delivery",
                "active",
                dict(
                    bot=settings.bot_qq,
                    owner=settings.owner_qq,
                    news=settings.aidaily_enabled,
                    ddl=settings.ddl_enabled,
                ),
            )


def route(c, settings):
    cfg = state(c, "personal_delivery", "active", {})
    if (
        cfg.get("owner") == settings.owner_qq
        and cfg.get("bot")
        and (not getattr(settings, "bot_qq", None) or settings.bot_qq == cfg["bot"])
    ):
        return cfg
    return {}


def preference(c, bot, owner, flag):
    return state(c, "personal_delivery", f"{bot}:{owner}", {}).get(flag, True)


def excerpt(text, limit=175):
    """Local extractive fallback. Never invoke another model only to rephrase the same answer."""
    clean = re.sub(r"https?://\S+|[*#\x60]", "", text)
    clean = " ".join(clean.split())
    if len(clean) <= limit:
        return clean or "详见完整内容。"
    snippet = clean[: limit - 1]
    end = max((snippet.rfind(mark) for mark in "。！？"), default=-1)
    return snippet[: end + 1] if end >= limit * 0.6 else snippet + "…"


def nodes(text, *, size=380):
    """Lossless splitting at paragraph/sentence boundaries; keep fenced blocks together when possible."""
    result = []
    while text:
        if len(text) <= size:
            result.append(text)
            break
        end = max(text.rfind(mark, size // 2, size) for mark in "\n。！？")
        end = end + 1 if end > 0 else size
        marker = "\x60\x60\x60"
        if text[:end].count(marker) % 2:
            opening = text.rfind(marker, 0, end)
            closing = text.find(marker, end, 3500)
            if closing >= 0 and closing + 3 <= 3500:
                end = closing + 3
            elif opening > 0:
                end = opening
        result.append(text[:end])
        text = text[end:]
        if len(result) >= 49 and text:
            result.append(text)
            break
    return result


def _part(db, c, pkg, part):
    return db.enqueue(
        f"personal:{pkg['token']}:{part}",
        "private",
        pkg["owner"],
        pkg["token"],
        pkg["expires"],
        c,
        message_format="forward" if part == "detail" else "text",
    )


def package(
    settings,
    db,
    conn,
    *,
    key,
    kind,
    title,
    summary,
    detail="",
    link="",
    source="",
    version=0,
    assets=(),
    expires=None,
    created=None,
):
    cfg = route(conn, settings)
    if not cfg:
        raise ValueError("Personal route unavailable")
    bot, owner = cfg["bot"], cfg["owner"]
    token = hashlib.sha256(json.dumps([bot, owner, kind, key], ensure_ascii=False).encode()).hexdigest()
    now = time.time() if created is None else created
    expiry = expires or now + 7 * DAY
    inserted = conn.execute(
        "INSERT OR IGNORE INTO personal_packages VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            token,
            bot,
            owner,
            kind,
            str(source),
            version,
            title[:300],
            summary[:3500],
            detail,
            link,
            json.dumps(list(assets)),
            now,
            expiry,
        ),
    )
    if inserted.rowcount:
        _part(db, conn, {"owner": owner, "token": token, "expires": expiry}, "brief")
    return token if inserted.rowcount else None


def delivery_token(settings, key):
    return hashlib.sha256(
        json.dumps([settings.bot_qq, settings.owner_qq, "agent", key], ensure_ascii=False).encode()
    ).hexdigest()


def queue_report(
    settings,
    db,
    conn,
    *,
    key: str,
    title: str,
    summary: str,
    body: str,
    job_id: str = "",
    version: int = 0,
    link: str = "",
) -> bool:
    """Call in the same transaction as the task state change; use a stable key per run."""
    brief = excerpt(summary or body, 240)
    return bool(
        package(
            settings,
            db,
            conn,
            key=key,
            kind="agent",
            title=title,
            summary=brief,
            detail=body,
            link=link,
            source=job_id,
            version=version,
        )
    )


def lookup(c, settings, row):
    if row["target_kind"] != "private" or row["target_id"] != settings.owner_qq:
        return None
    key = row["dedupe_key"].split(":")
    if (
        len(key) != 3
        or key[0] != "personal"
        or row["body"] != key[1]
        or key[2] not in ("brief", "detail", "fallback", "artifact")
    ):
        return None
    if row["message_format"] != ("forward" if key[2] == "detail" else "file" if key[2] == "artifact" else "text"):
        return None
    pkg = c.execute(
        "SELECT * FROM personal_packages WHERE token=? AND bot=? AND owner=?",
        (key[1], settings.bot_qq, settings.owner_qq),
    ).fetchone()
    if not pkg or not route(c, settings) or pkg["expires"] <= time.time():
        return None
    receipts = {r[0] for r in c.execute("SELECT part FROM personal_receipts WHERE token=?", (key[1],))}
    if key[2] == "artifact":
        if pkg["kind"] == "workflow":
            from packages.core import workflow_delivery
            if receipts != {"brief"} or not workflow_delivery.lookup(c, settings, pkg):
                return None
            return dict(pkg)
        from packages.core import pdf_delivery
        if pkg["kind"] != "pdf" or receipts or not pdf_delivery.lookup(c, settings, pkg):
            return None
        return dict(pkg)
    if (
        key[2] in receipts
        or (key[2] != "brief" and "brief" not in receipts)
        or (key[2] == "fallback" and "detail" in receipts)
    ):
        return None
    if pkg["kind"] == "agent":
        if not state(c, "features", "personal_agent", True):
            return None
        if (
            pkg["source"]
            and not c.execute(
                "SELECT 1 FROM agent_jobs WHERE id=? AND bot=? AND owner=? AND version=? "
                "AND state IN ('done','failed','running','queued','awaiting')",
                (pkg["source"], pkg["bot"], pkg["owner"], pkg["version"]),
            ).fetchone()
        ):
            return None
    elif pkg["kind"] == "goal":
        from .goal_delivery import render

        return render(c, settings, dict(pkg), time.time()) if key[2] == "brief" else None
    elif pkg["kind"] == "patrol":
        from .patrol import delivery
        if not delivery(c, settings, None, pkg):
            return None
    elif pkg["kind"] == "mail":
        from packages.core.mail_queue import available

        if not available(c, settings, pkg["source"]):
            return None
    elif pkg["kind"] == "briefing" and key[2] == "fallback":
        from packages.core.personal_briefing import enabled

        if not enabled(c, route(c, settings)):
            return None
    elif pkg["kind"] == "file_clarify":
        from packages.core.file_continuation import render
        return render(c, settings, pkg) if key[2] == "brief" else None
    elif pkg["kind"] == "workflow_partial":
        from packages.core.workflow_state import render_partial
        return render_partial(c, settings, pkg) if key[2] == "brief" else None
    elif pkg["kind"] == "reading_status":
        from packages.core.document_workflow import render_status
        return render_status(c, settings, pkg) if key[2] == "brief" else None
    elif pkg["kind"] == "workflow":
        from packages.core.workflow_state import render as render_workflow

        return render_workflow(c, settings, pkg) if key[2]=="brief" else None
    elif pkg["kind"] == "mail_read":
        from packages.core.mail_reader import render

        current = dict(pkg)
        if key[2] != "brief" or not render(c, settings, current):
            return None
        return current
    elif pkg["kind"] in ("urgent", "alert", "evening"):
        from packages.core.proactive import render

        current = dict(pkg)
        if key[2] != "brief" or not render(c, settings, current, time.time()):
            return None
        return current
    elif pkg["kind"] not in ("briefing", "ddl"):
        return None
    return dict(pkg)


def allowed(settings, db, row):
    with closing(db.connect()) as c:
        return bool(lookup(c, settings, row))


def acknowledged(db, c, row, mid):
    _, token, part = row["dedupe_key"].split(":")
    pkg = c.execute("SELECT * FROM personal_packages WHERE token=?", (token,)).fetchone()
    if not pkg:
        return
    if c.execute("INSERT OR IGNORE INTO personal_receipts VALUES(?,?,?,?)", (token, part, str(mid), time.time())).rowcount:
        from packages.core.file_context import delivered
        delivered(c, pkg, part, mid)
    if part == "brief" and pkg["kind"] == "workflow":
        c.execute("UPDATE outbox SET next_attempt=0 WHERE dedupe_key=? AND status='pending' AND attempts=0",
                  (f"personal:{token}:artifact",))
    if part == "brief" and (pkg["detail"] or json.loads(pkg["assets"])):
        _part(db, c, pkg, "detail")


def fallback(db, c, row):
    pkg = c.execute("SELECT * FROM personal_packages WHERE token=?", (row["body"],)).fetchone()
    if pkg and pkg["link"]:
        _part(db, c, pkg, "fallback")


async def transmit(settings, db, client, row):
    with closing(db.connect()) as c:
        pkg = lookup(c, settings, row)
        if not pkg:
            return None
        if pkg["kind"] in {"ddl", "briefing"}:
            from packages.core.personal_briefing import render

            if not render(settings, c, pkg):
                return None
        title, brief, detail, link = pkg["title"], pkg["brief"], pkg["detail"], pkg["link"]
        part = row["dedupe_key"].rsplit(":", 1)[-1]
        images = []
        if part == "artifact":
            from packages.core import pdf_delivery, workflow_delivery
            artifact = (workflow_delivery.lookup(c, settings, pkg) if pkg["kind"] == "workflow"
                        else pdf_delivery.lookup(c, settings, pkg, body=True))
            if not artifact:
                return None
        if part == "detail":
            pieces = nodes(detail)
            ids = json.loads(pkg["assets"])
            if len(pieces) + len(ids) <= 49:
                total = 0
                for asset in ids:
                    blob = c.execute(
                        "SELECT image FROM gemini_mail_assets WHERE id=? AND owner=?", (asset, pkg["owner"])
                    ).fetchone()
                    if not blob or total + len(blob[0]) > 10 * 1024 * 1024:
                        raise SendRejected("Forward requires authenticated attachment preview")
                    total += len(blob[0])
                    images.append(base64.b64encode(blob[0]).decode("ascii"))
            else:
                raise SendRejected("Forward too large")
    if part == "artifact":
        if pkg["kind"] == "workflow":
            return await client.send_owner_table(artifact["name"], artifact["body"])
        return await client.send_owner_pdf(artifact["name"], artifact["body"])
    if part == "detail":
        if not pieces and not images:
            return None
        if images:
            receipt = await client.send_mail_forward(pkg["owner"], title, pieces, images)
        else:
            receipt = await client.send_forward(
                "private", pkg["owner"], title, pieces, name="Kurisu", require_receipt=True
            )
    else:
        text = brief if part == "brief" else "详细内容未能通过 QQ 合并转发，请登录管理页查看全文。\n" + link
        receipt = await client.send("private", pkg["owner"], text)
    mid = receipt.get("message_id") if isinstance(receipt, dict) else None
    if not re.fullmatch(r"-?[1-9][0-9]*", str(mid)):
        raise SendUncertain("Missing personal notification receipt")
    return str(mid)
