"""Resolve only owner QQ file turns. File handles and signed URLs never leave this adapter."""

from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
from types import SimpleNamespace

import httpx

from packages.core import agent_mode, pdf_delivery
from packages.core.message_images import _integer, _message_id, _same_scope, _segment, _segments
from packages.core.napcat import SendRejected
from packages.core.personal_delivery import route, state
from packages.core.private_hybrid import owner, private_scope
from packages.core.profile_memory import ProfileError

_MISSING = "无法核实这份文件或文件已失效，请在私人知识库核对文件编号。"
_AMBIGUOUS = "这里有多个可能的文件，请单独引用要看的那一份或指定文件编号。"
_CHANGED = "当前项目或文件权限已变化，请重新指定资料。"
_PLACEHOLDER = "[文件]"
_HISTORY = 50

SCHEMA = """
CREATE TABLE IF NOT EXISTS owner_file_replies(
 scope TEXT NOT NULL, mid TEXT NOT NULL,
 artifact TEXT NOT NULL REFERENCES owner_artifacts(id) ON DELETE CASCADE,
 at INTEGER NOT NULL, PRIMARY KEY(scope,mid));
CREATE INDEX IF NOT EXISTS owner_file_reply_origin ON owner_file_replies(artifact);
CREATE TABLE IF NOT EXISTS owner_result_replies(
 scope TEXT NOT NULL, mid TEXT NOT NULL,
 artifact TEXT NOT NULL REFERENCES owner_artifacts(id) ON DELETE CASCADE,
 PRIMARY KEY(scope,mid,artifact));
CREATE INDEX IF NOT EXISTS owner_result_reply_origin ON owner_result_replies(artifact);
"""


def install(db):
    db.execute_script(SCHEMA)


@dataclass(frozen=True)
class _Entry:
    mid: str
    at: int
    sent: bool
    # None = other content; empty string = a placeholder without a file handle.
    digest: str | None


def _entry(record, s, *, history=False):
    if not isinstance(record, dict):
        raise ProfileError(_MISSING)
    sender = record.get("sender")
    sender_id = sender.get("user_id") if isinstance(sender, dict) else None
    who = _integer(record.get("user_id", sender_id))
    if (
        "sender_user_id" in record
        and _integer(record["sender_user_id"]) != who
        or sender_id is not None
        and _integer(sender_id) != who
    ):
        raise ProfileError(_MISSING)
    at = _integer(record.get("time"))
    mid = _message_id(record.get("message_id"))
    if not mid or not at or at <= 0 or who not in (s.owner_qq, s.bot_qq):
        raise ProfileError(_MISSING)
    if record.get("group_id") or any(
        key in record
        and _integer(record[key]) not in ((s.owner_qq,) if who == s.bot_qq else (s.bot_qq, s.owner_qq))
        for key in ("peer_id", "target_id")
    ):
        raise ProfileError(_MISSING)
    # A scoped history response can supply a peer omitted by some adapters.
    if history and who == s.bot_qq and not ("peer_id" in record or "target_id" in record):
        record = dict(record, target_id=s.owner_qq)
    scope = SimpleNamespace(kind="private", bot_id=s.bot_qq, target_id=s.owner_qq)
    if not _same_scope(record, scope):
        raise ProfileError(_MISSING)
    segments = [_segment(x) for x in _segments(record.get("message"))]
    files = [d for kind, d in segments if kind == "file"]
    digest = None
    if len(files) > 1:
        raise ProfileError(_AMBIGUOUS)
    if files:
        fid = files[0].get("file_id") or files[0].get("id")
        if who == s.bot_qq and (not isinstance(fid, str) or not 0 < len(fid.strip()) <= 4096):
            raise ProfileError(_MISSING)
        digest = hashlib.sha256(str(fid).strip().encode()).hexdigest()
    elif len(segments) == 1 and segments[0][0] == "text" and segments[0][1].get("text") == _PLACEHOLDER:
        digest = ""
    return _Entry(mid, at, who == s.bot_qq, digest)


def _ticket(lib, c, req):
    cfg = lib._require(c)
    mode = agent_mode.current(c, lib.s)
    if not (
        lib.scope == private_scope(lib.s)
        and owner(lib.s, req)
        and route(c, lib.s)
        and mode["enabled"]
        and state(c, "features", "chat", lib.s.chat_enabled)
    ):
        raise ProfileError(_CHANGED)
    return cfg["revision"], cfg["active"], cfg["invalid_before"], mode["revision"]


def _original(lib, c, mid, *, implicit=False):
    rows = c.execute(
        "SELECT id FROM private_documents WHERE scope=? AND reply=? LIMIT 2", (lib.scope, mid)
    ).fetchall()
    if len(rows) > 1:
        raise ProfileError(_AMBIGUOUS)
    if rows:
        src = lib._get(c, rows[0][0])
        if implicit and src["project"] not in (0, lib._require(c)["active"]):
            raise ProfileError(_CHANGED)
        return dict(kind="document", id=src["id"], version=src["version"], at=src["uploaded"])


def _receipt(lib, c, *, digest=None, aid=None):
    # The receipt is SHA256(file_id), not a message_id. Verify the active
    # owner, delivery, artifact, project, source version, and both expiries.
    lookup = "r.mid=?" if digest else "p.source=?"
    rows = c.execute(
        f"""SELECT p.* FROM personal_receipts r
        JOIN personal_packages p ON r.token=p.token
        WHERE r.part='artifact' AND p.kind='pdf' AND p.bot=? AND p.owner=?
        AND p.expires>? AND {lookup} LIMIT 2""",
        (lib.s.bot_qq, lib.s.owner_qq, lib.clock(), digest or aid),
    ).fetchall()
    if len(rows) > 1:
        raise ProfileError(_AMBIGUOUS)
    if rows and (item := pdf_delivery.lookup(c, lib.s, rows[0])):
        source = json.loads(item["docs"])[0]
        doc = lib._get(c, source["id"], source["version"])
        return item["id"], doc
    raise ProfileError(_MISSING)


def _cached(lib, c, mid):
    row = c.execute(
        "SELECT artifact,at FROM owner_file_replies WHERE scope=? AND mid=?", (lib.scope, mid)
    ).fetchone()
    if row:
        aid, _ = _receipt(lib, c, aid=row[0])
        return dict(kind="artifact", id=aid, at=row[1])


def _remember(lib, c, entry, alias=None):
    if not entry.sent:
        if found := _original(lib, c, entry.mid, implicit=True):
            return dict(found, at=entry.at)
        raise ProfileError(_MISSING)
    aid, _ = _receipt(lib, c, digest=entry.digest)
    for mid in {entry.mid, alias or entry.mid}:
        if c.execute(
            "SELECT 1 FROM private_documents WHERE scope=? AND reply=?", (lib.scope, mid)
        ).fetchone():
            raise ProfileError(_AMBIGUOUS)
        c.execute("INSERT OR IGNORE INTO owner_file_replies VALUES(?,?,?,?)", (lib.scope, mid, aid, entry.at))
        old = c.execute(
            "SELECT artifact,at FROM owner_file_replies WHERE scope=? AND mid=?", (lib.scope, mid)
        ).fetchone()
        if tuple(old) != (aid, entry.at):
            raise ProfileError(_AMBIGUOUS)
    return dict(kind="artifact", id=aid, at=entry.at)


async def _read(client, action, params):
    try:
        async with asyncio.timeout(4):
            result = await client.call(action, params, max_response_bytes=3_000_000)
            return result if isinstance(result, dict) else {}
    except (TimeoutError, httpx.HTTPError, SendRejected, ValueError, TypeError, KeyError):
        return {}


async def _history(client, s):
    result = await _read(
        client, "get_friend_msg_history", {"user_id": s.owner_qq, "count": _HISTORY, "parse_mult_msg": False}
    )
    items = result.get("messages")
    return items if isinstance(items, list) and len(items) <= _HISTORY else []


def _quoted(s, mid, quote, items):
    # Check exact references first. Only an authenticated bot [文件] quote
    # can stand in for the one same-second outgoing file in private history.
    exact = [
        _entry(r, s, history=True)
        for r in items
        if isinstance(r, dict) and _message_id(r.get("message_id")) == mid
    ]
    if len(exact) > 1:
        raise ProfileError(_AMBIGUOUS)
    if exact:
        match = exact[0]
        if quote and (match.at != quote.at or match.sent != quote.sent):
            raise ProfileError(_MISSING)
        if match.digest:
            return match
        if match.digest is None:
            if quote:
                raise ProfileError(_MISSING)
            return None
        quote = match
    if not quote:
        return None
    if not quote.sent or quote.digest != "":
        raise ProfileError(_MISSING)
    nearby = [
        _entry(r, s, history=True)
        for r in items
        if isinstance(r, dict) and _integer(r.get("time")) == quote.at
    ]
    files = [x for x in nearby if x.sent and x.digest]
    if len(files) > 1:
        raise ProfileError(_AMBIGUOUS)
    if len(files) != 1:
        raise ProfileError(_MISSING)
    return files[0]


def _previous(lib, c, req, items):
    if not items:
        return None
    current = _message_id(req.message_id)
    # The inbound message may already be present in either chronological or
    # reverse chronological order. Never skip intervening non-file messages.
    cutoff = int(req.message_time or lib.clock())
    times = [_integer(r.get("time")) if isinstance(r, dict) else None for r in items]
    if any(t is None or t <= 0 for t in times):
        raise ProfileError(_MISSING)
    before = []
    for r, t in zip(items, times, strict=True):
        if _message_id(r.get("message_id")) == current:
            own = _entry(r, lib.s, history=True)
            if own.sent:
                raise ProfileError(_MISSING)
            cutoff = min(cutoff, own.at)
        else:
            before.append((t, r))
    rest = sorted(((t, r) for t, r in before if t <= cutoff), key=lambda pair: -pair[0])
    if not rest:
        return None
    recent = [_entry(r, lib.s, history=True) for t, r in rest if t == rest[0][0]]
    if len(recent) != 1:
        if any(x.digest is not None for x in recent):
            raise ProfileError(_AMBIGUOUS)
        return None
    selected = recent[0]
    if selected.digest is None:
        return None
    if not selected.digest:
        raise ProfileError(_MISSING)
    if len(rest) > 1:
        other = _entry(rest[1][1], lib.s, history=True)
        if other.digest is not None:
            # A newly delivered extract can supersede its own original.
            if not selected.sent or other.sent:
                raise ProfileError(_AMBIGUOUS)
            _, doc = _receipt(lib, c, digest=selected.digest)
            original = _original(lib, c, other.mid)
            if not original or original["id"] != doc["id"]:
                raise ProfileError(_AMBIGUOUS)
            if len(rest) > 2 and _entry(rest[2][1], lib.s, history=True).digest is not None:
                raise ProfileError(_AMBIGUOUS)
    return _remember(lib, c, selected)


async def resolve_qq(lib, client, req, *, implicit=False):
    """Return an existing, owner-scoped reference. Never download or ingest here."""
    if not owner(lib.s, req) or not _message_id(req.message_id):
        return None
    mid = _message_id(req.reply_message_id)
    if implicit and req.reply_message_id is not None:
        return None
    if not implicit and not mid:
        return None
    with closing(lib.db.connect()) as c:
        ticket = _ticket(lib, c, req)
        if mid:
            if found := _original(lib, c, mid) or _cached(lib, c, mid):
                return found
    quote = None
    if mid:
        raw = await _read(client, "get_msg", {"message_id": int(mid)})
        if raw:
            quote = _entry(raw, lib.s)
            if quote.mid != mid:
                raise ProfileError(_MISSING)
            if quote.digest is None:
                return None
    items = []
    if not quote or not quote.digest:
        with closing(lib.db.connect()) as c:
            if ticket != _ticket(lib, c, req):
                raise ProfileError(_CHANGED)
        items = await _history(client, lib.s)
    with lib.db.transaction() as c:
        if ticket != _ticket(lib, c, req):
            raise ProfileError(_CHANGED)
        if implicit:
            return _previous(lib, c, req, items)
        entry = quote if quote and quote.digest else _quoted(lib.s, mid, quote, items)
        if entry:
            return _remember(lib, c, entry, mid)
        if req.quoted_text.strip() == _PLACEHOLDER:
            raise ProfileError(_MISSING)
        return None
