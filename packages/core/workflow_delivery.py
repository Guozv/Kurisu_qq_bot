"""Bind one validated spreadsheet to the same receipt chain as its task summary."""
from __future__ import annotations

import hashlib
import json
import re
import time
import unicodedata

from packages.core.agent_store import Stale
from packages.core.private_hybrid import private_scope
from packages.core.profile_memory import packed


def valid_file(name, data):
    return (
        isinstance(name, str) and 0 < len(name.encode("utf-8")) <= 220
        and re.fullmatch(r'[^.\\/:*?"<>|\[\]]+[^\\/:*?"<>|\[\]]*\.(?:csv|xlsx)', name, re.I)
        and not any(unicodedata.category(ch).startswith("C") for ch in name)
        and isinstance(data, bytes) and 0 < len(data) <= 20 * 1024**2
        and (data.startswith(b"PK\x03\x04") if name.lower().endswith(".xlsx") else b"\0" not in data)
    )


def _artifact(c, s, plan, result):
    ids = result.get("artifacts", [])
    if not plan.table_delivery or len(ids) != 1 or plan.due > time.time():
        return
    row = c.execute(
        "SELECT name,body,docs,expires FROM owner_artifacts WHERE scope=? AND id=? AND expires>?",
        (private_scope(s), ids[0], time.time()),
    ).fetchone()
    if (row and json.loads(row["docs"]) == plan.docs and row["expires"] <= plan.deadline
            and valid_file(row["name"], row["body"])):
        return row


def _digest(row):
    return hashlib.sha256(row["name"].encode() + b"\0" + row["body"]).hexdigest()


def enqueue(c, s, db, job, plan, result, token):
    row = _artifact(c, s, plan, result)
    if not row:
        raise Stale
    result["table_digest"] = _digest(row)
    c.execute("UPDATE workflow_inputs SET result=? WHERE job=?", (packed(result), job["id"]))
    key = f"personal:{token}:artifact"
    if not db.enqueue(key, "private", s.owner_qq, token, row["expires"], c, message_format="file"):
        raise Stale
    # The receipt for this exact summary will release the attachment. A missed
    # receipt, restart or failed summary cannot cause a second independent upload.
    c.execute("UPDATE outbox SET next_attempt=expires_at WHERE dedupe_key=?", (key,))


def lookup(c, s, pkg):
    from packages.core.workflow_state import load

    if not c.execute(
        "SELECT 1 FROM agent_jobs WHERE id=? AND bot=? AND owner=? AND version=? AND state='done' AND kind='workflow'",
        (pkg["source"], s.bot_qq, s.owner_qq, pkg["version"]),
    ).fetchone():
        return
    data = load(c, s, pkg["source"])
    if data:
        plan, _, result = data
        row = _artifact(c, s, plan, result)
        if row and result.get("table_digest") == _digest(row):
            return row
