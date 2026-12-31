"""Private activity feed. Store references only; render from current, authorized sources."""

from __future__ import annotations

import hashlib
import re
import json
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from packages.core.personal_delivery import DAY, package, put, route, state
from packages.core.agent_quality import digest_only

ZONE = ZoneInfo("Asia/Shanghai")
SCHEMA = """
CREATE TABLE IF NOT EXISTS personal_events(
 bot INTEGER, owner INTEGER, mark TEXT, priority INTEGER NOT NULL, category TEXT NOT NULL, at REAL NOT NULL,
 token TEXT NOT NULL DEFAULT '', muted INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(bot,owner,mark));
CREATE INDEX IF NOT EXISTS personal_events_date ON personal_events(bot,owner,at);
"""
DEFAULTS = {"proactive": True, "evening": True, "urgent": True, "daytime": True, "daily_limit": 3}


def preferences(c, cfg):
    data = state(c, "personal_delivery", f"{cfg['bot']}:{cfg['owner']}", {})
    return {k: data.get(k, v) for k, v in DEFAULTS.items()}


def _moment(now):
    return datetime.fromtimestamp(now, ZONE)


def _day(now):
    return _moment(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def _line(text):
    return " ".join(text.split())[:90]


def _mark(*parts):
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def _model_samples(c, bot, owner, now):
    for model, name in (("qwen", "Qwen"), ("deepseek", "DeepSeek")):
        rows = c.execute(
            "SELECT at,outcome FROM agent_samples WHERE bot=? AND owner=? AND stage=? "
            "AND at>? AND outcome IN ('ok','success','error','failed','timeout') ORDER BY at DESC LIMIT 3",
            (bot, owner, model, now - DAY),
        ).fetchall()
        yield model, name, rows

    # GPT raw transport samples are useful for diagnostics, but they can all
    # belong to a single job. Only final outcomes can open/close an incident.
    sources = {
        "private": "主人私聊",
        "direct": "直接提问",
        "auto": "主动接话",
        "agent": "后台任务",
        "monitor": "监控",
        "mail": "邮件",
        "briefing": "简报",
        "maintenance": "维护",
        "runtime": "运行时",
        "legacy": "",
    }
    requests = {key: [] for key in sources}
    for row in c.execute(
        """SELECT source,at,outcome FROM agent_samples
        WHERE bot=? AND owner=? AND stage='gpt_request' AND at>? AND at<=?
        ORDER BY at DESC, rowid DESC""",
        (bot, owner, now - 1800, now),
    ):
        source = row["source"]
        if source in requests and len(requests[source]) < 3:
            requests[source].append(row)
    # Uninstrumented producers historically emitted a single aggregate row
    # without a turn or source. Never reinterpret tagged old HTTP attempts.
    requests["legacy"] = c.execute(
        "SELECT at,outcome FROM agent_samples WHERE bot=? AND owner=? AND stage='gpt' "
        "AND source IS NULL AND turn IS NULL AND at>? AND at<=? "
        "AND outcome IN ('ok','success','error','failed','timeout') ORDER BY at DESC,rowid DESC LIMIT 3",
        (bot, owner, now - 1800, now),
    ).fetchall()
    for source, rows in requests.items():
        yield "gpt:v2:" + source, sources[source] + " GPT" if sources[source] else "GPT", rows


def _service_events(c, bot, owner, now, record):
    """Only count observed requests. Silence and missing traffic do not imply recovery."""
    for model, name, rows in _model_samples(c, bot, owner, now):
        key = f"{bot}:{owner}:{model}"
        incident = state(c, "personal_outage", key, {})
        if rows:
            healthy = rows[0]["outcome"] in ("success", "ok")
            down = (
                not healthy
                and len(rows) >= 3
                and rows[0]["at"] >= now - 1800
                and all(r["outcome"] not in ("success", "ok") for r in rows[:3])
            )
            if down and not incident.get("down") and record:
                incident = dict(down=True, at=rows[0]["at"])
                put(c, "personal_outage", key, incident)
            elif healthy and incident.get("down") and record:
                incident = dict(down=False, at=rows[0]["at"])
                put(c, "personal_outage", key, incident)
        if incident.get("at", 0) > now - DAY:
            failed = incident["down"]
            yield (
                (model, incident["at"]),
                1 if failed else 2,
                "service",
                incident["at"],
                name
                + (
                    " 最近三个独立请求均未成功，请检查服务状态。"
                    if failed and model.startswith("gpt:")
                    else " 连续三次请求失败，请检查模型连接。"
                    if failed
                    else " 请求已恢复正常。"
                ),
            )


def _observations(c, settings, cfg, now, record):
    from packages.core.mail_evidence import ACTION
    from packages.core.mail_queue import available
    from types import SimpleNamespace

    bot, owner = cfg["bot"], cfg["owner"]
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    from packages.agent.initiative import clash,conflicts
    today = _day(now)
    if not getattr(settings,"bot_qq",None) and hasattr(settings,"model_copy"):
        settings=settings.model_copy(update={"bot_qq":bot})
    marks=conflicts(c,settings,cfg,now,tables)
    calendar={"hub_snapshots":True} if "hub_snapshots" in tables else {}
    if "ddl_reminders" in tables and state(c, "features", "ddl", cfg["ddl"]):
        rows = c.execute(
            """SELECT * FROM ddl_reminders WHERE owner_id=? AND
            ((status='completed' AND updated_at>=?) OR
             (status='active' AND (due_at<? OR updated_at>=?))) ORDER BY due_at LIMIT 150""",
            (owner, today, today + 2 * DAY, today),
        )
        for r in rows:
            done = r["status"] == "completed"
            stage = (
                "done"
                if done
                else "late"
                if r["due_at"] < now
                else "today"
                if r["due_at"] < today + DAY
                else "tomorrow"
                if r["due_at"] < today + 2 * DAY
                else "later"
            )
            title = {
                "done": "已完成",
                "late": "已逾期",
                "today": "今晚前",
                "tomorrow": "明日截止",
                "later": "日程更新",
            }[stage]
            label = f"{title} · {_moment(r['due_at']):%m-%d %H:%M} {_line(r['title'])}"
            if not done:
                label+=clash(c,settings,now,r["due_at"],marks,calendar,exclude=r["id"])
            # Explicit DDL delivery owns the actual alarm; proactive DDL is digest only.
            yield (r["id"], r["revision"], stage), 2 if stage != "later" else 3, "ddl", r["updated_at"], label
    if "personal_mail" in tables:
        # The DDL worker has no BOT_QQ. Use only the published owner-bound route.
        mailbox = SimpleNamespace(
            bot_qq=bot, owner_qq=owner, gmail_enabled=getattr(settings, "gmail_enabled", False)
        )
        for row in c.execute(
            "SELECT id,stamp,gemini FROM personal_mail WHERE bot=? AND owner=? AND status='ready' AND stamp>=? ORDER BY stamp DESC LIMIT 20",
            (bot, owner, now - DAY),
        ):
            if available(c, mailbox, row["id"]):
                yield (
                    row["id"],
                    3,
                    "mail",
                    row["stamp"],
                    ("Gemini" if row["gemini"] else "Gmail") + " 邮件已整理",
                )
        for d in c.execute(
            """SELECT d.id,d.due,d.title,d.reminder,d.mail,m.stamp,substr(m.body,i.begin+1,i.stop-i.begin) AS evidence
            FROM personal_mail_drafts d JOIN personal_mail m ON m.id=d.mail
            LEFT JOIN personal_draft_evidence i ON i.draft=d.id
            WHERE m.bot=? AND m.owner=? AND d.status='pending'
            AND d.due>? ORDER BY d.due LIMIT 100""",
            (bot, owner, now),
        ):
            if not available(c, mailbox, d["mail"]):
                continue
            # An unconfirmed deadline becomes a new, urgent state only in its last hour.
            proof = d["evidence"] or ""
            urgent = (
                d["due"] <= now + 3600
                and any(
                    int(h) == _moment(d["due"]).hour and int(m) == _moment(d["due"]).minute
                    for h, m in re.findall(r"(?<!\d)(\d{1,2})[:：](\d\d)(?!\d)", proof)
                )
                and not re.search(r"取消|无需|不必|不需要|已完成|cancelled|no longer", proof, re.I)
                and (ACTION.search(proof) or d["title"] in proof or "截止" in proof)
            )
            level = 0 if urgent else 1 if d["reminder"] else 2
            text = (
                "邮件改期待确认" if d["reminder"] else "邮件待办未确认"
            ) + f" · {_moment(d['due']):%m-%d %H:%M} {_line(d['title'])}"
            text+=clash(c,settings,now,d["due"],marks,calendar,exclude=d["reminder"])
            yield (d["id"], level), level, "draft", d["stamp"], text
    if {"agent_goals", "agent_events", "agent_goal_drafts", "agent_goal_grants"} <= tables:
        from packages.core.goal_progress import observations

        yield from observations(c, settings, cfg, now)
    if "agent_jobs" in tables:
        for r in c.execute(
            """SELECT id,version,state,updated,title FROM agent_jobs
            WHERE bot=? AND owner=? AND state IN ('awaiting','failed','paused') AND updated>? ORDER BY updated DESC LIMIT 100""",
            (bot, owner, now - DAY),
        ):
            state_text = {"awaiting": "待确认", "failed": "执行失败", "paused": "已暂停"}[r["state"]]
            yield (
                (r["id"], r["version"], r["state"]),
                2,
                "job",
                r["updated"],
                state_text + " · " + _line(r["title"]),
            )
        for r in c.execute(
            """SELECT a.id,a.created,a.title,j.kind FROM agent_reports a JOIN agent_jobs j ON a.job=j.id
            AND a.owner=j.owner AND a.bot=j.bot AND a.version=j.version WHERE a.bot=? AND a.owner=?
            AND j.state NOT IN ('cancelled','paused','awaiting') AND a.created>? ORDER BY a.created DESC LIMIT 100""",
            (bot, owner, now - DAY),
        ):
            prefix = "监控有变化" if r["kind"] in ("watch", "github") else "研究已完成"
            yield r["id"], 2, "report", r["created"], prefix + " · " + _line(r["title"])
    if "agent_samples" in tables:
        yield from _service_events(c, bot, owner, now, record)


def active(c, settings, cfg, now, *, record=False):
    if not cfg or not preferences(c, cfg)["proactive"] or not state(c, "features", "personal_agent", True):
        return {}
    who = cfg["bot"], cfg["owner"]
    observed = {}
    for ref, priority, kind, stamp, line in _observations(c, settings, cfg, now, record):
        mark = _mark(kind, ref)
        observed[mark] = dict(id=mark, level=priority, category=kind, at=stamp, text=line)
    rows = {
        r["mark"]: r
        for r in c.execute("SELECT mark,token,muted FROM personal_events WHERE bot=? AND owner=?", who)
    }
    if record:
        c.executemany(
            "INSERT OR IGNORE INTO personal_events(bot,owner,mark,priority,category,at) VALUES(?,?,?,?,?,?)",
            [(*who, k, v["level"], v["category"], now) for k, v in observed.items() if k not in rows],
        )
        c.executemany(
            "DELETE FROM personal_events WHERE bot=? AND owner=? AND mark=? AND at<?",
            [(*who, k, now - 30 * DAY) for k in rows.keys() - observed.keys()],
        )
    for mark, row in rows.items():
        if mark in observed:
            observed[mark].update(muted=bool(row["muted"]), token=row["token"])
    return dict(sorted(observed.items(), key=lambda x: (x[1]["level"], -x[1]["at"])))


def claim(c, cfg, marks, token):
    c.executemany(
        "UPDATE personal_events SET token=? WHERE bot=? AND owner=? AND mark=? AND token=''",
        [(token, cfg["bot"], cfg["owner"], key) for key in marks],
    )


def collect_morning(c, settings, cfg, token, now):
    if not c.execute("SELECT 1 FROM sqlite_master WHERE name='personal_events'").fetchone():
        return
    events = active(c, settings, cfg, now, record=True)
    claim(
        c,
        cfg,
        [
            k
            for k, r in events.items()
            if 0 < r["level"] <= 2 and r["category"] != "ddl" and not r.get("muted")
        ],
        token,
    )


def _lines(c, settings, cfg, token, now):
    return [
        r for r in active(c, settings, cfg, now).values() if r.get("token") == token and not r.get("muted")
    ]


def morning_lines(c, settings, cfg, pkg):
    if not c.execute("SELECT 1 FROM sqlite_master WHERE name='personal_events'").fetchone():
        return []
    lines = _lines(c, settings, cfg, pkg["token"], max(time.time(), pkg["created"]))
    return ["个人动态\n" + "\n".join(r["text"] for r in lines[:25])] if lines else []


def _format(rows, evening):
    if not evening:
        return "\n".join([r["text"] for r in rows])
    advice = (
        "建议先确认邮件里的时间变更。"
        if any(r["category"] == "draft" for r in rows)
        else (
            "建议先核对逾期和明日安排。"
            if any(r["category"] == "ddl" and "已完成" not in r["text"] for r in rows)
            else "有空时查看任务中心，确认接下来的安排。"
        )
    )
    return "\n".join(
        [*(r["text"] for r in rows[:24]), *(["更多动态见管理页。"] if len(rows) > 24 else []), advice]
    )


def render(c, settings, pkg, now):
    cfg = route(c, settings)
    if not cfg:
        return False
    prefs = preferences(c, cfg)
    evening = pkg["kind"] == "evening"
    if evening and not prefs["evening"]:
        return False
    lines = _lines(c, settings, cfg, pkg["token"], now)
    if not evening:
        muted = digest_only(c, cfg)
        lines = [
            r
            for r in lines
            if (r["level"] == 0 and prefs["urgent"])
            or (
                r["level"] == 1
                and r["category"] not in muted
                and prefs["daytime"]
                and 8 <= _moment(now).hour < 23
            )
        ]
    if not lines:
        return False
    pkg["brief"] = pkg["title"] + "\n" + _format(lines, evening)
    return True


def tick(settings, db, now=None):
    now = time.time() if now is None else now
    stamp = _moment(now)
    daytime = 8 <= stamp.hour < 23
    with db.transaction() as c:
        cfg = route(c, settings)
        if not cfg:
            return
        prefs = preferences(c, cfg)
        events = active(c, settings, cfg, now, record=True)
        pending = [r for r in events.values() if not r.get("token") and not r.get("muted")]
        if not pending:
            return
        bot, owner = cfg["bot"], cfg["owner"]

        def enqueue(rows, kind, title, key, expires):
            if not rows:
                return
            token = package(
                settings, db, c, key=key, kind=kind, title=title, summary="", created=now, expires=expires
            )
            if token:
                claim(c, cfg, [r["id"] for r in rows], token)

        if prefs["urgent"]:
            rows = [r for r in pending if r["level"] == 0]
            for i in range(0, len(rows), 15):
                subset = rows[i : i + 15]
                enqueue(
                    subset, "urgent", "临近截止，请核实邮箱草稿", _mark([r["id"] for r in subset]), now + 3600
                )

        if 21 <= stamp.hour < 23 and prefs["evening"]:
            rows = [r for r in pending if 0 < r["level"] <= 2]
            enqueue(
                rows,
                "evening",
                f"Kurisu 晚报 · {stamp:%m月%d日}",
                stamp.date().isoformat(),
                _day(now) + 23 * 3600,
            )

        if daytime and prefs["daytime"]:
            muted = digest_only(c, cfg)
            rows = [
                r
                for r in pending
                if r["level"] == 1
                and r["category"] not in muted
                and not c.execute(
                    "SELECT token FROM personal_events WHERE bot=? AND owner=? AND mark=? AND token!=''",
                    (bot, owner, r["id"]),
                ).fetchone()
            ][:10]
            if (
                rows
                and c.execute(
                    "SELECT count(*) FROM personal_packages WHERE bot=? AND owner=? AND kind='alert' AND created>=?",
                    (bot, owner, _day(now)),
                ).fetchone()[0]
                < prefs["daily_limit"]
            ):
                enqueue(
                    rows,
                    "alert",
                    "个人助理 · 重要进展",
                    _mark([r["id"] for r in rows]),
                    min(now + 3600, _day(now) + 23 * 3600),
                )
