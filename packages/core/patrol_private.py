"""Owner-only, read-only patrol sources. Never open a message body or invoke a model."""

from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime
import hashlib
import json
import re
import time

from packages.core import agent_mode, ai_egress, mail_reader, owner_tools
from packages.core.agent_metrics import ZONE
from packages.core.agent_store import Stale
from packages.core.personal_delivery import route, state
from packages.core.private_hybrid import clean


def _mail_context(c, settings, row):
    """Shared queue fence checked at claim, on each upstream request and on completion."""
    scope = mail_reader.current(c, settings)
    if not scope or (row["bot"], row["owner"], row["account"]) != scope or not scope[2]:
        return False
    if row["kind"] != "search" or row["notify"]:
        return False
    now = time.time()
    s = settings.model_copy(update={"bot_qq": scope[0]})
    mode = agent_mode.current(c, s)
    if not mode["enabled"]:
        return False
    if m := re.fullmatch(r"patrol:([a-f0-9]{10}):(\d+):(\d+):([0-4])", row["nonce"]):
        job = c.execute(
            """SELECT * FROM agent_jobs WHERE bot=? AND owner=? AND kind='patrol'
            AND state='running' AND id=? AND version=? AND run=? AND until_at>?""",
            (*scope[:2], m[1], m[2], m[3], now),
        ).fetchone()
        if not job:
            return False
        spec = json.loads(job["spec"])
        index = int(m[4])
    elif m := re.fullmatch(r"preview:([a-f0-9]+):([0-4])", row["nonce"]):
        request = c.execute(
            """SELECT args,op FROM patrol_requests WHERE bot=? AND owner=? AND id=?
            AND op IN ('trial','simulate') AND status='running' AND expires>?""",
            (*scope[:2], m[1], now),
        ).fetchone()
        if not request:
            return False
        args = json.loads(request["args"])
        spec = args.get("spec", {})
        job = None
        if request["op"] == "simulate":
            from .patrol import simulation_job

            try:
                job = simulation_job(c, s, None, args)
            except ValueError:
                return False
        index = int(m[2])
    else:
        return False
    try:
        until = spec["schedule"].get("until", 0)
        if (
            (until and until <= now)
            or spec.get("revision") != owner_tools.policy(c, s)["revision"]
            or spec.get("generation") != mode["revision"]
        ):
            return False
        source = spec["sources"][index]
        if (
            source["kind"] == "gmail"
            and source.get("mailbox") == scope[2]
            and source["target"].strip() == json.loads(row["args"])["query"]
        ):
            return job, spec, index
    except (KeyError, TypeError, IndexError, ValueError, AttributeError):
        return False


def mail_authorized(c, settings, row):
    return bool(_mail_context(c, settings, row))


def mail_window(c, settings, row):
    context = _mail_context(c, settings, row)
    if not context:
        raise Stale
    job, spec, index = context
    if not job:
        return dict(initial=True, stop=[], token="")
    records = json.loads(job["baseline"] or "{}").get("records", {}).get(str(index))
    watch = spec.get("mode") == "watch"
    prior = c.execute(
        "SELECT payload FROM patrol_pending_events WHERE job=? AND version=? AND source=? AND event='gmail' AND expires>?",
        (job["id"], job["version"], index, time.time()),
    ).fetchone()
    if prior:
        return json.loads(prior[0])
    stop = [key for key in records or {} if not key.startswith("@")] if watch else []
    if watch and records:
        stop = list(dict.fromkeys(records.get("@mail_head", []) + stop))
    if watch and records and "@mail_stop" in records:
        # Safe restart after a cursor expires. The old scan boundary remains valid.
        stop = records["@mail_stop"]
    return dict(initial=watch and records is None, stop=stop, token="")


def mail_fingerprint(box, mid):
    return hashlib.sha256(f"{box}:{mid}".encode()).hexdigest()


class MailRows(list):
    """Only opaque page state crosses from the Gmail queue into the durable checkpoint."""

    def __init__(self, rows, cursor):
        super().__init__(rows)
        self.cursor = cursor


def _stamp(ts):
    return datetime.fromtimestamp(ts, ZONE).strftime("%Y-%m-%d %H:%M")


def _messages(c, s, mailbox, items):
    rows = []
    for item in items:
        mid = item["mid"]
        if not isinstance(mid, str) or not re.fullmatch("[a-zA-Z0-9_-]{1,200}", mid):
            raise ValueError("无效的邮件标识。")
        # Both ordinary and Gemini messages have the same private envelope.
        delivered = c.execute(
            """SELECT 1 FROM personal_mail m JOIN personal_receipts r ON r.token=m.token
            WHERE m.bot=? AND m.owner=? AND m.account=? AND m.mid=? AND r.part='brief'
            UNION ALL SELECT 1 FROM outbox WHERE target_kind='private' AND target_id=? AND status='sent'
            AND dedupe_key=? LIMIT 1""",
            (s.bot_qq, s.owner_qq, mailbox, mid, s.owner_qq, f"gmail:{mailbox}:{mid}:{s.owner_qq}"),
        ).fetchone()
        title = clean(item["subject"], s, limit=180) or "邮件主题已隐藏"
        sender = clean(item["sender"], s, limit=90).strip(" <>") or "发件人已隐藏"
        date = _stamp(item["stamp"])
        rows.append(
            dict(
                key=mail_fingerprint(mailbox, mid),
                title=title,
                text=f"{date} 收到邮件 · {sender}",
                url="",
                date=date,
                notified=bool(delivered),
            )
        )
    return rows


async def _mail(app, src, allowed, nonce):
    s = app.settings
    box = src["mailbox"]
    if not box or not re.fullmatch(r"(?:patrol:[a-f0-9]{10}:\d+:\d+|preview:[a-f0-9]+):[0-4]", nonce):
        raise Stale
    with closing(app.db.connect()) as c:
        if mail_reader.current(c, s) != (s.bot_qq, s.owner_qq, box):
            raise Stale
    key = mail_reader.new(s, app.db, "search", nonce, query=src["target"], expected_account=box, notify=False)
    async with asyncio.timeout(120):
        while allowed():
            with closing(app.db.connect()) as c:
                c.execute("BEGIN")
                row = mail_reader.read(c, s, key, internal=True)
                if not row or not mail_authorized(c, s, row):
                    raise Stale
                if row["status"] == "failed":
                    raise ValueError("Gmail 只读查询失败。")
                if row["status"] == "ready":
                    data = json.loads(row["result"])
                    return MailRows(_messages(c, s, box, data["items"]), data.get("cursor"))
            await asyncio.sleep(0.6)
    raise Stale


def _deadlines(app):
    now = app.store.clock()
    s = app.settings
    with closing(app.db.connect()) as c:
        c.execute("BEGIN")
        if not state(c, "features", "ddl", s.ddl_enabled):
            raise Stale
        # Some offsets are grouped by DDL, others are merged into the morning brief.
        notified = set()
        for (identifier,) in c.execute(
            """SELECT dedupe_key FROM outbox WHERE target_kind='private'
                AND target_id=? AND status='sent' AND dedupe_key GLOB 'ddl:*'""",
            (s.owner_qq,),
        ):
            if m := re.fullmatch(r"ddl:(\d+):(\d+):\d+", identifier):
                notified.add((int(m[1]), int(m[2])))
        notified.update(
            tuple(r)
            for r in c.execute(
                """SELECT j.reminder_id,j.revision FROM personal_packages p
            JOIN personal_receipts r ON r.token=p.token AND r.part='brief'
            JOIN json_each(CASE WHEN p.kind IN ('ddl','briefing') THEN p.source ELSE '{}' END,'$.jobs') refs
            JOIN ddl_jobs j ON j.id=json_extract(refs.value,'$[0]') AND j.revision=json_extract(refs.value,'$[1]')
            WHERE p.kind IN ('ddl','briefing') AND p.bot=? AND p.owner=?""",
                (s.bot_qq, s.owner_qq),
            )
        )
        rows = []
        for r in c.execute(
            """SELECT id,revision,title,due_at FROM ddl_reminders
            WHERE owner_id=? AND status='active' ORDER BY due_at,id""",
            (s.owner_qq,),
        ):
            due = _stamp(r["due_at"])
            left = r["due_at"] - now
            urgent = 0 < left <= 3600
            label = "已逾期" if left <= 0 else "一小时内截止" if urgent else "待办"
            rows.append(
                dict(
                    key=str(r["id"]),
                    title=clean(r["title"], s, limit=180) or "待办标题已隐藏",
                    date=due,
                    url="",
                    text=f"{label} · 截止 {due}",
                    urgent=urgent,
                    notified=(r["id"], r["revision"]) in notified,
                )
            )
        return rows


async def _health(app):
    if not owner_tools.enabled(app.settings, app.db, "health"):
        raise Stale
    data = await owner_tools.status(app.settings, app.db)
    egress = ai_egress.status(app.db)
    if not owner_tools.enabled(app.settings, app.db, "health"):
        raise Stale
    network = "未启用专线"
    if egress["mode"] == "dedicated":
        network = "已暂停" if egress["paused"] else "正常" if egress["healthy"] else "异常或探测过期"

    def bucket(amount):
        return "严重积压" if amount >= 30 else "有积压" if amount >= 5 else "正常"

    containers = "、".join(f"{k} {v}" for k, v in sorted(data["containers"].items()))
    models = "、".join(f"{k} {'成功' if v['ok'] else '失败'}" for k, v in sorted(data["last_24h"].items()))
    return [
        dict(key=k, title=k, text=value, date="", url="", abnormal=bad)
        for k, value, bad in [
            (
                "应用容器",
                containers or "缺少容器状态，待核对",
                not containers
                or any(status not in ("healthy", "running") for status in data["containers"].values()),
            ),
            ("GPT 线路", network, network in ("已暂停", "异常或探测过期")),
            ("模型最近结果", models or "近一天没有记录", any(not v["ok"] for v in data["last_24h"].values())),
            (
                "消息与任务队列",
                "投递" + bucket(data["backlog"]["delivery"]) + "，调度" + bucket(data["backlog"]["waiting"]),
                max(data["backlog"]["delivery"], data["backlog"]["waiting"]) >= 5,
            ),
        ]
    ]


async def collect(app, source, *, allowed, nonce):
    def require():
        with closing(app.db.connect()) as c:
            if (
                not allowed()
                or not route(c, app.settings)
                or not state(c, "features", "personal_agent", True)
            ):
                raise Stale

    require()
    kind = source["kind"]
    if kind == "gmail":
        rows = await _mail(app, source, allowed, nonce)
    elif kind == "ddl":
        rows = _deadlines(app)
    elif kind == "health":
        rows = await _health(app)
    else:
        raise ValueError("未知的私人巡查来源。")
    require()
    return rows
