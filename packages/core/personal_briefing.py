"""One Shanghai morning issue and one transactional owner for due reminder jobs."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from packages.core.personal_delivery import package, preference, put, route, state

ZONE = ZoneInfo("Asia/Shanghai")


def enabled(c, cfg):
    return (
        cfg
        and preference(c, cfg["bot"], cfg["owner"], "briefing")
        and state(c, "features", "aidaily", cfg["news"]) is True
    )


def _scope(cfg):
    return f"{cfg['bot']}:{cfg['owner']}"


def _stamp(at, fmt="%m-%d %H:%M"):
    return datetime.fromtimestamp(at, ZONE).strftime(fmt)


def _label(row):
    title = " ".join(row["title"].split())
    return f"#{row['id']} {_stamp(row['due_at'])}　{title}"


def _summary(rows, current):
    lines = []
    for row in rows:
        gap = row["due_at"] - current
        timing = "已到期" if gap <= 0 else f"剩余 {max(1, int(gap / 60))} 分钟"
        lines.append(f"{_label(row)}（{timing}）")
    return lines


def stage(c, key, issue, latest):
    history = [
        h
        for h in latest.get("history", [])
        if h["day"] >= (datetime.fromisoformat(issue.day) - timedelta(days=7)).date().isoformat()
    ]
    from packages.core.search_evidence import canonical_url

    history.append(
        {
            "day": issue.day,
            "urls": [canonical_url(i.url) for i in issue.items],
            "titles": [i.title for i in issue.items],
        }
    )
    brief, forward = issue.render()
    put(
        c,
        "morning_news",
        key,
        dict(
            date=issue.day,
            day=issue.day,
            key=f"aidaily:{key}:{issue.day}",
            history=history,
            brief=brief,
            forward=forward,
            selection=issue.attribution,
            receipts={},
        ),
    )


def assemble(c, settings, db, current, due):
    """Claim only ready jobs for the 08:00 minute. Return all others to normal DDL processing."""
    cfg = route(c, settings)
    if not cfg:
        return due
    now = datetime.fromtimestamp(current, ZONE)
    stamp = now.date().isoformat()
    scope = _scope(cfg)
    # The independent worker may be restarted during the collection or send window.
    if (
        8 <= now.hour < 12
        and enabled(c, cfg)
        and state(c, "morning", scope, {}).get("day") != stamp
        and state(c, "aidaily", scope, {}).get("date") != stamp
    ):
        source = state(c, "morning_news", scope, {})
        source = source if source.get("day") == stamp else {}
        # A restart may also find several earlier offsets for the very same reminder.
        # Claim them together; the normal DDL queue must not repeat the 08:00 notice.
        morning_ids = {
            r["id"] for r in due if _stamp(r["scheduled_at"], "%Y-%m-%d %H:%M") == stamp + " 08:00"
        }
        morning = [r for r in due if r["id"] in morning_ids]
        expires = now.replace(hour=12, minute=0, second=0, microsecond=0).timestamp()
        token = _claim(c, settings, db, current, morning, "briefing", scope + ":" + stamp, expires=expires)
        if token:
            from packages.core.proactive import collect_morning

            collect_morning(c, settings, cfg, token, current)
            put(c, "morning", scope, dict(day=stamp, token=token))
            if source:
                put(c, "aidaily", scope, {**source, "delivery": "personal:" + token})
            due = [r for r in due if r["id"] not in morning_ids]

    # At a cold start, older offsets of the same reminder are summarized once.
    latest = {r["id"]: r for r in due}
    grouped = {}
    for row in latest.values():
        grouped.setdefault(int(row["scheduled_at"] // 60), []).append(row)
    rest = []
    for rows in grouped.values():
        ids = {r["id"] for r in rows}
        batch = [r for r in due if r["id"] in ids]
        if len(ids) == 1:
            rest.extend(batch)
        else:
            # Keep enough space for full titles and timestamps in each OneBot message.
            for start in range(0, len(rows), 12):
                selected = {r["id"] for r in rows[start : start + 12]}
                jobs = [r for r in batch if r["id"] in selected]
                key = json.dumps([(r["job_id"], r["revision"]) for r in jobs])
                _claim(c, settings, db, current, jobs, "ddl", key)
    return rest


def _claim(c, settings, db, current, jobs, kind, key, *, expires=None):
    source = {"jobs": [[r["job_id"], r["revision"]] for r in jobs], "date": _stamp(current, "%Y-%m-%d")}
    token = package(
        settings,
        db,
        c,
        key=key,
        kind=kind,
        source=json.dumps(source),
        title=("Kurisu 个人早报 · " if kind == "briefing" else "DDL 提醒 · ") + source["date"],
        summary="",
        detail="morning" if kind == "briefing" else "",
        link="管理页 → 个人早报" if kind == "briefing" else "",
        created=current,
        expires=expires,
    )
    if token:
        c.executemany(
            "UPDATE ddl_jobs SET queued_at=? WHERE id=? AND revision=? AND queued_at IS NULL",
            [(current, r["job_id"], r["revision"]) for r in jobs],
        )
    return token


def _due(c, pkg):
    refs = json.loads(pkg["source"])["jobs"]
    rows = {}
    for jid, revision in refs:
        row = c.execute(
            "SELECT r.*,j.id AS job_id FROM ddl_reminders r JOIN ddl_jobs j "
            "ON r.id=j.reminder_id AND r.revision=j.revision WHERE j.id=? AND r.revision=? "
            "AND r.owner_id=? AND r.status='active' AND j.queued_at IS NOT NULL",
            (jid, revision, pkg["owner"]),
        ).fetchone()
        if row:
            rows[row["id"]] = row
    return list(rows.values())


def _news(c, cfg, stamp):
    news = state(c, "aidaily", _scope(cfg), {})
    if news.get("day") != stamp:
        return "", ["AI 快讯尚未准备好，待办已按时发送。"]
    brief = "\n".join(line for line in news["brief"].splitlines()[2:4] if line)
    # Keep the full reference list in the authenticated view of the edition.
    stories, links = [], []
    for item in news["forward"]["nodes"][:8]:
        links.extend(re.findall(r"https?://[^\s]+", item))
        stories.append(re.split(r"\n(?:原文|延伸阅读)", item)[0].rstrip())
    if "🔬" in news["brief"]:
        stories.append("🔬" + news["brief"].split("🔬", 1)[1])
    if links:
        stories.append("主要来源\n" + "\n".join(links[:3]))
    return brief, stories


def render(settings, c, pkg):
    """Render immediately before sending, ignoring cancelled and superseded revisions."""
    cfg = route(c, settings)
    if not cfg:
        return False
    active = state(c, "features", "ddl", cfg["ddl"])
    due = _summary(_due(c, pkg), pkg["created"]) if active else []
    if pkg["kind"] == "ddl" or not enabled(c, cfg):
        pkg.update(brief="DDL 提醒\n" + "\n".join(due), detail="")
        return bool(due)
    day = datetime.fromtimestamp(pkg["created"], ZONE).replace(hour=0, minute=0, second=0, microsecond=0)
    intro, stories = _news(c, cfg, day.date().isoformat())
    sections = {"今日待办": [], "已逾期": [], "未来三天": []}
    if active:
        for row in c.execute(
            "SELECT id,title,due_at FROM ddl_reminders WHERE owner_id=? AND status='active' "
            "AND due_at<? ORDER BY due_at,id",
            (pkg["owner"], (day + timedelta(days=4)).timestamp()),
        ):
            section = (
                "已逾期"
                if row["due_at"] < day.timestamp()
                else "今日待办"
                if row["due_at"] < (day + timedelta(days=1)).timestamp()
                else "未来三天"
            )
            sections[section].append(_label(row))
    summary = [f"☀️ 早安 · {day:%m月%d日}"]
    if due:
        summary.extend(["到点提醒", *due])
    if active:
        summary.append(f"今天 {len(sections['今日待办'])} 项待办，逾期 {len(sections['已逾期'])} 项。")
        if not due:
            summary.extend(r[:44] for r in sections["今日待办"][:3])
    if intro:
        summary.extend(["AI 重点", intro])
    text = "\n".join(summary)
    if len(text) > 250 and not due:
        text = text[:249] + "…"
    if len(text) > 3500:
        text = "\n".join(
            [summary[0], f"有 {len(due)} 条到点提醒，详见个人早报。"] + [v[:60] for v in due[:48]]
        )
    parts = (
        [title + "\n" + ("\n".join(values) or "无") for title, values in sections.items()] if active else []
    )
    from packages.core.proactive import morning_lines

    pkg.update(brief=text, detail="\n\n".join([*parts, *morning_lines(c, settings, cfg, pkg), *stories]))
    return True


def recover_reminders(settings, db, c, row):
    """A known pre-delivery failure releases only the reminders to the normal queue."""
    pkg = c.execute(
        "SELECT * FROM personal_packages WHERE token=? AND bot=? AND owner=?",
        (row["body"], settings.bot_qq, settings.owner_qq),
    ).fetchone()
    if not pkg or pkg["kind"] not in ("briefing", "ddl"):
        return
    if not state(c, "features", "ddl", settings.ddl_enabled):
        return
    for r in _due(c, pkg):
        key = f"ddl:{r['id']}:{r['revision']}:{r['job_id']}"
        db.enqueue(key, "private", settings.owner_qq, "DDL 提醒\n" + _label(r), conn=c)
