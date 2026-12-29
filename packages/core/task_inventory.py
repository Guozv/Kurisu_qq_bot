"""Read-only, owner-scoped task summaries shared by QQ and the private list tool."""

from __future__ import annotations

from contextlib import closing
import json
import re

from . import goal_store, goal_tools, patrol, patrol_schedule
from .agent_schedule import describe_time
from .agent_store import LABELS
from .memory_privacy import redact_privacy
from .patrol_timing import MAIL_OPERATOR, mask_mail
from .personal_delivery import state
from .private_hybrid import configured, private_scope

_KINDS = {
    "goal": "长期目标",
    "patrol": "定时巡查",
    "github": "GitHub 监控",
    "watch": "变化监控",
    "schedule": "定时研究",
    "read": "网页阅读",
    "research": "调研任务",
    "workflow": "多步任务",
}
_REPEATING = {"watch", "github", "schedule"}


def _title(text, settings, kind):
    # The title may be the entire original instruction, including mail filters and URLs.
    value = goal_tools.safe_text(text, settings, 1000)
    value = MAIL_OPERATOR.sub("", mask_mail(value))
    value = re.sub(r"(?i)\S+://\S+|\b[\w.-]+\.[a-z]{2,}(?:/\S*)?", "", value)
    value = re.sub(r"(?:群(?:号|聊)?|QQ)\s*[:#]?\s*\d+", "", value, flags=re.I)
    return redact_privacy(value, known_ids=settings.group_ids, limit=100).strip(" ，,。:：") or _KINDS[kind]


def _item(settings, row, title, frequency, *, now, valid, ends=0, unknown=False):
    kind = row["kind"]
    status = row["state"]
    reason = ""
    if unknown:
        reason = "上次执行结果待核对"
    elif status == "awaiting" and now - row["updated"] > 86400:
        reason = "审批已过期，请重新核对规则"
    elif not valid:
        reason = "来源或授权已失效，请核对"
    if reason:
        status = "unavailable"
    # A running job's slot is the start of this round. A goal's end boundary
    # can also be the scheduler's next wake-up without being another check.
    next_at = row["next_at"] if status == "queued" else 0
    if kind == "goal" and next_at >= ends:
        next_at = 0
        reason = "到期前不再检查"
    return dict(
        id=row["id"],
        kind=kind,
        version=row["version"],
        state=status,
        title=_title(title, settings, kind),
        frequency=frequency,
        next_at=next_at,
        ends=ends,
        reason=reason,
    )


def _job_authorized(c, app, row, spec):
    s = app.settings
    if row["kind"] == "patrol":
        return patrol.authorized(c, s, app.db, spec)
    if row["kind"] == "workflow":
        from .workflow_state import load

        return load(c, s, row["id"]) is not None
    if (
        spec.get("parent_report")
        and not c.execute(
            "SELECT 1 FROM agent_reports WHERE bot=? AND owner=? AND project_id=? AND id=?",
            (*app.store.scope, row["project_id"], spec["parent_report"]),
        ).fetchone()
    ):
        return False
    return state(c, "features", "linkreader", s.linkreader_enabled) and (
        not spec.get("query") or state(c, "features", "websearch", s.websearch_enabled)
    )


def items(app, *, recurring=False):
    """Return all current items from one snapshot, without source or execution data."""
    s = app.settings
    scope = (s.bot_qq, s.owner_qq)
    if not configured(s) or scope != app.store.scope or scope != app.goals.scope:
        raise ValueError("主人账号已变更，请重新核对。")
    result = []
    with closing(app.db.connect()) as c:
        c.execute("BEGIN")
        patrol.require(c, s)
        if not state(c, "features", "chat", s.chat_enabled):
            raise ValueError("聊天功能已关闭。")
        now = app.goals.clock()
        for row in c.execute(
            """SELECT id,bot,owner,'goal' AS kind,state,version,spec,updated,next_at,ends,unknown
               FROM agent_goals WHERE bot=? AND owner=? AND ends>?
               AND state IN ('queued','running','awaiting','paused') ORDER BY updated DESC,id""",
            (*scope, now),
        ):
            goal = goal_store.decode(row)
            spec = goal["spec"]
            frequency = f"每 {spec['normal_minutes']} 分钟"
            if spec["fast_minutes"] != spec["normal_minutes"]:
                frequency += f"，临近截止每 {spec['fast_minutes']} 分钟"
            result.append(
                _item(
                    s,
                    row,
                    spec["objective"],
                    frequency,
                    now=now,
                    ends=row["ends"],
                    valid=goal_store.authorized(c, s, goal),
                    unknown=row["unknown"],
                )
            )
        now = app.store.clock()
        for row in c.execute(
            """SELECT id,kind,title,state,version,spec,updated,next_at,project_id FROM agent_jobs j
               WHERE bot=? AND owner=? AND kind!='goal' AND state IN ('queued','running','awaiting','paused')
               AND (project_id=0 OR EXISTS (
                   SELECT 1 FROM private_projects p WHERE p.scope=? AND p.id=j.project_id AND p.status='active'
               )) ORDER BY updated DESC,id""",
            (*scope, private_scope(s)),
        ):
            kind, spec = row["kind"], json.loads(row["spec"])
            ends = 0
            if kind == "patrol":
                rule = spec["schedule"]
                ends = rule["until"]
                if (recurring and rule["once"]) or (ends and ends <= now):
                    continue
                frequency = "单次" if rule["once"] else patrol_schedule.describe(rule)
            elif kind in _REPEATING:
                frequency = describe_time(spec)
            elif recurring:
                continue
            else:
                frequency = "单次"
            result.append(
                _item(
                    s,
                    row,
                    row["title"],
                    frequency,
                    now=now,
                    valid=_job_authorized(c, app, row, spec),
                    ends=ends,
                )
            )
    result.sort(key=lambda item: item["state"] not in goal_store.ACTIVE)
    return result


def describe(row):
    """One QQ line. Only confirmed jobs with a scheduled slot have a next time."""
    label = LABELS.get(row["state"], "不可用")
    frequency = row.get("frequency", "")
    if match := re.fullmatch(r"每 (\d+) 分钟", frequency):
        minutes = int(match[1])
        if minutes and minutes % 60 == 0:
            frequency = f"每 {minutes // 60} 小时"
    pieces = [f"#{row['id']} {label}", row["title"], frequency, row.get("reason")]
    if row["next_at"]:
        action = "执行" if row.get("frequency") == "单次" else "下次检查"
        pieces.append(f"{action}（北京时间）{patrol_schedule.stamp(row['next_at'])}")
    return " · ".join(filter(None, pieces))


def render(app, *, recurring=False):
    rows = items(app, recurring=recurring)
    if not rows:
        return "还没有长期任务。" if recurring else "还没有后台任务。"
    lines = [describe(row) for row in rows[:12]]
    if len(rows) > len(lines):
        lines.append(f"另有 {len(rows) - len(lines)} 项，请在「个人助手」查看全部任务。")
    return "\n".join(lines)
