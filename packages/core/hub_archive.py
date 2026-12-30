"""Encrypted, owner-only snapshots of verified HUB columns. No login or outbound access."""

from __future__ import annotations

from datetime import timedelta
import json
import math
import os
import re
import stat
from tempfile import NamedTemporaryFile

from cryptography.fernet import Fernet, InvalidToken

from .personal_delivery import route, state
from .private_hybrid import clean, configured, private_scope

TARGETS = frozenset({"timetable", "credit", "exam"})
_SCHEMA = """CREATE TABLE IF NOT EXISTS hub_snapshots(
    scope TEXT NOT NULL, account TEXT NOT NULL, target TEXT NOT NULL, day TEXT NOT NULL,
    at REAL NOT NULL, count INTEGER NOT NULL, payload BLOB NOT NULL,
    PRIMARY KEY(scope,account,target,day))"""
_PRIVATE = re.compile(r"成绩|绩点|总评|学号|身份证|姓名|密码|验证码|cookie|https?://|@|\[CQ:", re.I)


def _exists(c):
    return c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='hub_snapshots'").fetchone()


def _permitted(c, s, account, target, *, active=False):
    from . import site_reader

    if not (
        configured(s)
        and isinstance(target, str)
        and target in TARGETS
        and isinstance(account, str)
        and site_reader.KEY.fullmatch(account)
        and route(c, s)
        and state(c, "features", "personal_agent", True)
    ):
        return False
    entry = state(c, site_reader.NS, private_scope(s), {}).get(account, {})
    return (
        entry.get("account") == account
        and target in entry.get("targets", ())
        and (entry.get("status") == "active" or (not active and entry.get("status") == "expired"))
    )


def _box(c, s, *, create=False):
    # The admin service and qqbot use the same data directory. A DB-only backup
    # contains no key. Never rotate a missing key over existing archives.
    path = s.data_dir / ".hub-archive.key"
    if create and not path.exists() and not c.execute("SELECT 1 FROM hub_snapshots LIMIT 1").fetchone():
        with NamedTemporaryFile(dir=path.parent) as temp:
            temp.write(Fernet.generate_key())
            temp.flush()
            os.fsync(temp.fileno())
            os.link(temp.name, path)
    mode = path.lstat().st_mode
    if not stat.S_ISREG(mode) or mode & 0o077:
        raise OSError("Invalid local HUB archive key permissions")
    return Fernet(path.read_bytes())


def _field(s, value, limit):
    if not isinstance(value, str) or len(value) > limit or _PRIVATE.search(value):
        return ""
    return clean(value, s, limit=limit)


def _snapshots(s, target, rows):
    """Project just the visible fields. Failed/incomplete empty reads cannot erase evidence."""
    from . import personal_hub as hub

    if not isinstance(rows, list) or not 1 <= len(rows) <= 500:
        return {}
    if target == "credit":
        # Patrol gets only fingerprints. Only a separate credit read may supply details.
        lines = [_field(s, line, 750) for line in rows]
        if not all(re.search(r" · (?:已修|获得|通过|要求)?学分\s+\S", line) for line in lines):
            return {}
        return {"": lines}

    if any(not isinstance(r, dict) or r.get("column") != target for r in rows):
        return {}
    if any(r.get("empty") for r in rows):
        row = rows[0]
        if (
            len(rows) != 1
            or row.get("empty") is not True
            or row.get("complete") is not True
            or row.get("text")
        ):
            return {}
        if target == "exam":
            return {"": [dict(column=target, title="当前列表为空", text="", empty=True, complete=True)]}
    if target == "exam":
        records = []
        for row in rows:
            title = _field(s, row.get("title"), 100)
            text = _field(s, row.get("text"), 750)
            if not title or not text:
                return {}
            records.append(dict(column=target, title=title, text=text, complete=row.get("complete") is True))
        return {"": records}

    # Derive coverage from the same date/weekday/term evidence as the live
    # answer, never from the wall clock or from a guessed semester start.
    days = set()
    for row in rows:
        dates = hub._dates(row)
        if dates is None:
            return {}
        for day in dates:
            days.add(day)
            if len(dates) == 2 or row.get("term"):
                start = day - timedelta(days=day.weekday())
                days.update(start + timedelta(days=n) for n in range(7))
    if len(days) > 366:
        return {}
    snapshots = {}
    for day in days:
        data = hub._courses(s, rows, day)
        if data["status"] not in {"ok", "empty"}:
            continue
        key = day.isoformat()
        courses = data["courses"] or [dict(title="当前列表为空", text="", empty=True)]
        snapshots[key] = [
            dict(column=target, date=key, complete=data["complete"], **course) for course in courses
        ]
    return snapshots


def courses(snapshot, day):
    """The projection already resolved teaching weeks and weekday ranges at capture time."""
    from .personal_hub import _result

    rows = snapshot["rows"]
    stamp = day.isoformat()
    if (
        snapshot["day"] != stamp
        or not rows
        or any(r.get("column") != "timetable" or r.get("date") != stamp for r in rows)
    ):
        return _result(day, "unknown", "没有对应日期的课表留档。")
    complete = all(r.get("complete") is True for r in rows)
    if len(rows) == 1 and rows[0].get("empty") and complete:
        return _result(day, "empty", f"留档显示 {day}（北京时间）的课表为空。", complete=True)
    entries = [dict(title=r["title"], text=r["text"]) for r in rows]
    message = "已读取该日的课表留档。" if complete else "仅列出留档中已核实的课程，可能还有其他安排。"
    return _result(day, "ok", message, courses=entries, complete=complete)


def _count(rows):
    return 0 if len(rows) == 1 and isinstance(rows[0], dict) and rows[0].get("empty") else len(rows)


def save(c, s, account, target, rows, at):
    """Called within the same write transaction that accepts a successful read."""
    if (
        not _permitted(c, s, account, target, active=True)
        or type(at) not in (float, int)
        or not math.isfinite(at)
        or at <= 0
    ):
        return False
    try:
        snapshots = _snapshots(s, target, rows)
        if not snapshots:
            return False
        c.execute(_SCHEMA)
        box = _box(c, s, create=True)
        scope = private_scope(s)
        changed = False
        for day, records in snapshots.items():
            binding = [scope, account, target, day, at]
            sealed = box.encrypt(json.dumps([*binding, records], ensure_ascii=False).encode())
            changed |= bool(
                c.execute(
                    """INSERT INTO hub_snapshots VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(scope,account,target,day) DO UPDATE SET
                    at=excluded.at,count=excluded.count,payload=excluded.payload
                WHERE excluded.at > hub_snapshots.at""",
                    (*binding, _count(records), sealed),
                ).rowcount
            )
        return changed
    except (OSError, ValueError, OverflowError):
        # A local key failure must not prevent the live query or replace a good copy.
        return False


def listing(c, s, account, target):
    if not _permitted(c, s, account, target) or not _exists(c):
        return []
    return [
        dict(day=day, at=at, count=count)
        for day, at, count in c.execute(
            """SELECT day,at,count FROM hub_snapshots WHERE scope=? AND account=? AND target=?
            ORDER BY at DESC, day DESC""",
            (private_scope(s), account, target),
        )
    ]


def load(c, s, account, target, day=""):
    if not _permitted(c, s, account, target) or not _exists(c) or not isinstance(day, str):
        return None
    scope = private_scope(s)
    row = c.execute(
        """SELECT day,at,count,payload FROM hub_snapshots
        WHERE scope=? AND account=? AND target=? AND (?='' OR day=?) ORDER BY at DESC,day DESC LIMIT 1""",
        (scope, account, target, day, day),
    ).fetchone()
    if not row:
        return None
    day, at, count, sealed = row
    try:
        data = json.loads(_box(c, s).decrypt(sealed))
    except (InvalidToken, OSError, ValueError, TypeError):
        return None
    if data[:-1] != [scope, account, target, day, at] or _count(data[-1]) != count:
        return None
    return dict(day=day, at=at, rows=data[-1])


def remove(c, s, account):
    if _exists(c):
        c.execute("DELETE FROM hub_snapshots WHERE scope=? AND account=?", (private_scope(s), account))


def source(account, target, snapshot):
    return dict(kind="hub_archive", account=account, target=target, day=snapshot["day"], at=snapshot["at"])


def valid(c, s, ref):
    """Only an unchanged snapshot can support sending the current answer."""
    account, target, day = ref.get("account"), ref.get("target"), ref.get("day")
    return bool(
        isinstance(day, str)
        and _permitted(c, s, account, target)
        and _exists(c)
        and type(ref.get("at")) in (int, float)
        and c.execute(
            "SELECT 1 FROM hub_snapshots WHERE scope=? AND account=? AND target=? AND day=? AND at=?",
            (private_scope(s), account, target, day, ref["at"]),
        ).fetchone()
    )
