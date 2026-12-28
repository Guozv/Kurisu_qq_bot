"""Bounded, versioned owner PDF artifacts. No private content in outbox rows."""

from __future__ import annotations
import hashlib
import json
import re
import time
import unicodedata
from contextlib import nullcontext

from packages.core import agent_mode
from packages.core.personal_delivery import state, route
from packages.core.private_hybrid import options, private_scope
from packages.core.profile_memory import ProfileError, packed

SCHEMA = """
CREATE TABLE IF NOT EXISTS owner_pdf_exports(
 artifact TEXT PRIMARY KEY REFERENCES owner_artifacts(id) ON DELETE CASCADE,
 token TEXT NOT NULL UNIQUE, pages TEXT NOT NULL, digest TEXT NOT NULL,
 policy INTEGER NOT NULL, mode INTEGER NOT NULL, pin INTEGER NOT NULL);
"""


def name_for_export(name):
    if (
        not isinstance(name, str)
        or not name.endswith(".pdf")
        or name.startswith(".")
        or len(name.encode()) > 220
        or re.search(r'[/\\:\[\]<>|?*"]', name)
        or any(unicodedata.category(ch).startswith("C") for ch in name)
    ):
        raise ProfileError("导出文件名无效。")
    return name


def enqueue(lib, mid, doc, pages, name, data, *, context, conn=None):
    """Only accepts already validated output from pdf_export.export_pdf."""
    s, db, scope = lib.s, lib.db, lib.scope
    if not mid or not data.startswith(b"%PDF-") or len(data) > 20 * 1024**2:
        raise ProfileError("没有可交付的 PDF。")
    now = lib.clock()
    key = packed(["pdf", scope, str(mid)])
    token = hashlib.sha256(key.encode()).hexdigest()
    aid = token[:24]
    with db.transaction() if conn is None else nullcontext(conn) as c:
        cfg = lib._require(c)
        mode = agent_mode.current(c, s)
        if (
            not route(c, s)
            or not mode["enabled"]
            or not state(c, "features", "chat", s.chat_enabled)
            or not lib.memory._valid(c, context)
            or context.get("documents") != [{"id": doc["id"], "version": doc["version"]}]
            or context.get("mode_revision") != mode["revision"]
        ):
            raise ProfileError("权限或文档已变化，已停止导出。")
        original = lib._get(c, doc["id"], doc["version"])
        if original["status"] != "ready" or not original["name"].lower().endswith(".pdf"):
            raise ProfileError("源文件已不可用。")
        expiry = min(now + 86400, original["expires"] or now + 86400)
        if not c.execute(
            "INSERT OR IGNORE INTO personal_packages VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (token, s.bot_qq, s.owner_qq, "pdf", aid, doc["version"], "", "", "", "", "[]", now, expiry),
        ).rowcount:
            return False
        c.execute(
            "INSERT INTO owner_artifacts VALUES(?,?,?,?,?,?,?)",
            (aid, scope, name_for_export(name), now, expiry, packed(context["documents"]), data),
        )
        c.execute(
            "INSERT INTO owner_pdf_exports VALUES(?,?,?,?,?,?,?)",
            (
                aid,
                token,
                packed(pages),
                hashlib.sha256(data).hexdigest(),
                cfg["revision"],
                mode["revision"],
                cfg["active"],
            ),
        )
        from packages.core.execution_audit import record

        record(c, aid, context)
        if not db.enqueue(
            f"personal:{token}:artifact", "private", s.owner_qq, token, expiry, c, message_format="file"
        ):
            raise ProfileError("原请求已经处理，未再次投递。")
    return token


def lookup(c, s, pkg, *, body=False):
    from packages.core.private_documents import VISIBLE

    if not state(c, "features", "personal_agent", True) or not state(c, "features", "chat", s.chat_enabled):
        return None
    mode = agent_mode.current(c, s)
    options_now = options(c, s)
    if not mode["enabled"] or not options_now["documents"]:
        return None
    row = c.execute(
        "SELECT a.id,a.name,a.docs,e.digest"
        + (",a.body" if body else "")
        + " FROM owner_artifacts a JOIN owner_pdf_exports e ON e.artifact=a.id WHERE e.token=? AND a.scope=? "
        " AND a.id=? AND a.expires>? AND e.policy=? AND e.mode=? AND e.pin=?",
        (
            pkg["token"],
            private_scope(s),
            pkg["source"],
            time.time(),
            options_now["revision"],
            mode["revision"],
            options_now["active"],
        ),
    ).fetchone()
    if not row:
        return None
    src = json.loads(row["docs"])
    if (
        len(src) != 1
        or src[0]["version"] != pkg["version"]
        or not c.execute(
            f"SELECT 1 FROM private_documents d WHERE {VISIBLE} AND id=? AND version=? AND status='ready'",
            (private_scope(s), time.time(), src[0]["id"], pkg["version"]),
        ).fetchone()
    ):
        return None
    if body and hashlib.sha256(row["body"]).hexdigest() != row["digest"]:
        return None
    return row


def status(c, aid):
    row = c.execute(
        "SELECT o.status,e.pages FROM owner_pdf_exports e JOIN outbox o ON o.dedupe_key='personal:'||e.token||':artifact' WHERE e.artifact=?",
        (aid,),
    ).fetchone()
    return dict(status=row[0], pages=json.loads(row[1])) if row else None
