"""Owner-bound read capabilities. A model can name an index but cannot supply tool arguments."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime
import hashlib
import re

from . import agent_mode, goal_mail, mail_reader, owner_tools, site_reader
from .agent_metrics import ZONE
from .agent_store import Stale
from .personal_delivery import route, state
from .private_hybrid import clean, configured

# INSERT OR REPLACE and INSERT ... ON CONFLICT DO UPDATE both run BEFORE INSERT.
# Renewing access to the same inbox after an account switch requires a fresh grant.
SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_goal_grants(
 namespace TEXT, key TEXT, generation INTEGER NOT NULL, PRIMARY KEY(namespace,key));
CREATE TRIGGER IF NOT EXISTS goal_revoke_grant BEFORE INSERT ON state
WHEN (NEW.namespace='personal_mailbox' AND EXISTS (
 SELECT 1 FROM state WHERE namespace=NEW.namespace AND key=NEW.key AND
 (json_extract(value,'$.bot') IS NOT json_extract(NEW.value,'$.bot')
  OR json_extract(value,'$.account') IS NOT json_extract(NEW.value,'$.account'))))
 OR (NEW.namespace='personal_delivery' AND NEW.key!='active' AND json_extract(NEW.value,'$.mail_read')=0)
 OR (NEW.namespace='features' AND NEW.key IN ('ddl','linkreader','websearch') AND json_extract(NEW.value,'$')=0)
BEGIN
 INSERT INTO agent_goal_grants VALUES(NEW.namespace,NEW.key,1)
 ON CONFLICT(namespace,key) DO UPDATE SET generation=generation+1;
END;
"""
_FIELDS = {"kind", "target", "account", "keyword", "event", "path"}
_COLUMNS = {"notice", "exam", "timetable"}


def inputs(sources):
    """Editable fields only. Bind account fingerprints and revisions on the server."""
    return [{k: v for k, v in source.items() if k in _FIELDS} for source in sources]


def _generation(c, namespace, key):
    row = c.execute(
        "SELECT generation FROM agent_goal_grants WHERE namespace=? AND key=?", (namespace, str(key))
    ).fetchone()
    return row[0] if row else 0


def _bind(c, s, src):
    if not configured(s) or not route(c, s) or not state(c, "features", "personal_agent", True):
        raise ValueError("请先启用主人个人助手。")
    mode = agent_mode.current(c, s)
    if not mode["enabled"]:
        raise ValueError("请先启用多步执行。")
    if not isinstance(src, dict) or not all(isinstance(v, str) for v in src.values()):
        raise ValueError("请核对目标来源。")
    kind = src.get("kind")
    target = src.get("target", "").strip()
    extra = set(src) - {"kind", "target"}
    if kind == "site" and extra == {"account"} and target in _COLUMNS:
        if not site_reader._valid(c, s, src):
            raise site_reader.SiteExpired("请检查所选教务账号和栏目，必要时重新扫码。")
        item = dict(kind=kind, target=target, account=src["account"])
    elif kind == "gmail" and not extra:
        goal_mail.conditions(s, target)
        box = mail_reader.current(c, s)
        if not box or box[:2] != (s.bot_qq, s.owner_qq) or not box[2]:
            raise ValueError("请先启用 Gmail 只读查询并确认邮箱账号。")
        item = dict(
            kind=kind,
            target=target,
            mailbox=box[2],
            binding=_generation(c, "personal_mailbox", s.owner_qq),
            access=_generation(c, "personal_delivery", f"{s.bot_qq}:{s.owner_qq}"),
        )
    elif kind == "health" and not extra and target in ("", "abnormal"):
        if not owner_tools._enabled(c, s, kind):
            raise ValueError("服务健康检查未启用。")
        item = dict(kind=kind, target=target, revision=owner_tools.policy(c, s)["revision"])
    elif kind == "ddl" and not extra and not target:
        if not state(c, "features", "ddl", s.ddl_enabled):
            raise ValueError("个人 DDL 未启用。")
        item = dict(kind=kind, target="", access=_generation(c, "features", "ddl"))
    else:
        from . import goal_dynamic

        item = goal_dynamic.bind(c, s, src)
    return dict(item, generation=mode["revision"])


def validate(s, db, inputs, now):
    if not isinstance(inputs, list) or not 1 <= len(inputs) <= 8:
        raise ValueError("请选择一至八个只读来源。")
    with closing(db.connect()) as c:
        c.execute("BEGIN")
        sources = []
        for src in inputs:
            bound = _bind(c, s, src)
            if bound in sources:
                raise ValueError("请移除重复的来源。")
            sources.append(bound)
        return sources


def allowed(c, s, source):
    """Also used for queued mail reads and after an asynchronous tool returns."""
    try:
        return _bind(c, s, inputs([source])[0]) == source
    except (AttributeError, TypeError, ValueError, KeyError):
        return False


def _stamp(ts):
    return datetime.fromtimestamp(ts, ZONE).strftime("%Y-%m-%d %H:%M")


def _publication(value):
    try:
        dt = datetime.fromisoformat(value.strip().replace("/", "-"))
        return (dt if dt.tzinfo else dt.replace(tzinfo=ZONE)).timestamp()
    except (ValueError, AttributeError, OverflowError):
        return 0.0


def _deadlines(app):
    s = app.settings
    with closing(app.db.connect()) as c:
        return [
            dict(
                key=str(r["id"]),
                title=clean(r["title"], s, limit=180) or "私人待办",
                text="截止 " + _stamp(r["due_at"]),
                date=_stamp(r["updated_at"]),
                at=r["updated_at"],
                url="",
            )
            for r in c.execute(
                """SELECT id,title,due_at,updated_at FROM ddl_reminders
                WHERE owner_id=? AND status='active' ORDER BY due_at,id""",
                (s.owner_qq,),
            )
        ]


def safe_text(value, settings, limit):
    if not isinstance(value, str) or re.search(
        r"学号|身份证|成绩(?:单|排名|[:：])|总评成绩|\bU\d{6,}", value, re.I
    ):
        return ""
    # Preserve a school year before numeric contact redaction.
    value = re.sub(r"(20\d\d)[-/](20\d\d)(?=学年)", r"\1至\2", value)
    return clean(value, settings, limit=limit)


def _site_rows(s, target, rows):
    items = []
    for row in rows:
        if target != "notice" and not row.get("complete"):
            raise site_reader.SiteUnavailable("课表或考试数据不完整，请检查栏目。")
        if row.get("empty"):
            continue
        title = safe_text(row["title"], s, 180)
        text = safe_text(row["text"], s, 2000)
        if not title or not text:
            raise site_reader.SiteUnavailable("未能安全提取教务信息。")
        date = row.get("date", "")
        if not date and target == "notice":
            match = re.search(
                r"(?:发布日期|发布时间|日期)\s*[:：]?\s*(20\d\d[-/]\d\d[-/]\d\d(?: \d\d:\d\d)?)", row["text"]
            )
            date = match[1] if match else ""
        at = _publication(date)
        items.append(
            dict(
                key=row["key"],
                title=title,
                text=text,
                url="https://hubs.hust.edu.cn/",
                date=_stamp(at) if at else "",
                at=at,
            )
        )
    return items


def _changed(rows, checkpoint):
    before = (checkpoint or {}).get("seen", {})
    after, items = {}, []
    for row in rows:
        key = hashlib.sha256(row["key"].encode()).hexdigest()
        digest = hashlib.sha256("\n".join(row[k] for k in ("title", "text", "date")).encode()).hexdigest()
        if before.get(key) != digest:
            items.append(row)
        after[key] = digest
    return items, {"seen": after}


def _permitted(app, goal, index, source):
    s = app.settings
    now = app.store.clock()
    sources = goal["spec"]["sources"]
    if (
        (goal["bot"], goal["owner"]) != (s.bot_qq, s.owner_qq)
        or goal["state"] != "running"
        or not goal.get("starts", 0) <= now < goal["ends"]
        or type(index) is not int
        or not 0 <= index < len(sources)
        or source != sources[index]
    ):
        return False
    with closing(app.db.connect()) as c:
        c.execute("BEGIN")
        return allowed(c, s, source)


async def read(app, goal, index, source, checkpoint, allowed, ask, *, preview=False):
    s = app.settings

    def current():
        return not preview and allowed() and _permitted(app, goal, index, source)

    if not current():
        raise Stale
    kind = source["kind"]
    if kind == "gmail":
        rows, progress = await goal_mail.read(app, goal, index, checkpoint, current, preview=preview)
    else:
        if kind == "site":
            data = await site_reader.collect(s, app.db, inputs([source])[0], allowed=current)
            rows = _site_rows(s, source["target"], data)
        elif kind == "ddl":
            rows = _deadlines(app)
        elif kind == "health":
            from . import patrol_private

            data = await patrol_private.collect(app, inputs([source])[0], allowed=current, nonce="")
            rows = [dict(r, at=0.0) for r in data if not source["target"] or r["abnormal"]]
        else:
            from . import goal_dynamic

            rows = await goal_dynamic.collect(app, source, current, ask)
            if kind in {"search", "web"}:
                from . import goal_contests

                if goal_contests.accepts(goal["spec"].get("objective", "")):
                    # An omitted paragraph can contain mandatory finals or team restrictions.
                    # Do not checkpoint a partial read as if it were a complete rules page.
                    rows = [row for row in rows if not row.get("truncated")]
        rows, progress = _changed(rows, checkpoint)
    if not current():
        raise Stale
    return [dict(item, source=index, kind=kind) for item in rows], progress
